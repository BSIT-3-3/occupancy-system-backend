"""Authenticated node challenge consumption and fenced send permits."""

import hashlib
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyCommandAttempt,
    EmergencyRadioKeyVersion,
)
from services.activity_log.logs import add_log
from services.emergency_command.events import commit_target
from services.emergency_command.transitions import (
    _as_utc,
    attempts_for_command,
    can_retry,
    transition_command,
)
from services.emergency_protocol.authentication import AuthenticationError
from services.emergency_protocol.constants import Opcode
from services.emergency_protocol.frames import (
    Frame,
    FrameError,
    decode_authenticated_frame,
    encode_authenticated_frame,
)
from services.emergency_protocol.validation import encode_command_reference
from services.errors import (
    ConflictError,
    InvalidCredentialsError,
    InvalidReferenceError,
)

from .claims import claim_token_matches, request_nonce
from .codec import frame_from_base64, frame_to_base64
from .config import settings, utc_now
from .locking import lock_command


def _command_frame(context, attempt, cfg):
    command = context.command
    payload = (command.payload_bytes if command.kind == "ALERT"
               else encode_command_reference(command.original_alert_command_id))
    signed = encode_authenticated_frame(
        Frame(opcode=Opcode.ALERT if command.kind == "ALERT" else Opcode.STOP,
              key_id=attempt.radio_key_id,
              radio_address=context.device.radio_address,
              command_id=command.command_id,
              freshness_token=attempt.freshness_token, payload=payload),
        device_id=command.device_id,
        expected_radio_address=context.device.radio_address,
        key_provider=cfg.key_provider,
    )
    return signed


def authorize_send(device_id: str, command_id: int, *, claim_token: str,
                   claim_generation: int, challenge_frame_b64: str):
    if type(claim_generation) is not int or claim_generation <= 0:
        raise InvalidReferenceError("Valid claim generation is required")
    cfg = settings()
    try:
        context = lock_command(device_id, command_id)
        now = utc_now()
        command, target, device = context.command, context.target, context.device
        if device.room_id != target.room_id:
            raise ConflictError("Command is not assigned to the current Room Node room")
        if (command.claim_generation != claim_generation
                or not claim_token_matches(command, claim_token)
                or command.lease_expires_at is None
                or _as_utc(command.lease_expires_at) <= now):
            raise ConflictError("Claim is stale or invalid")
        raw = frame_from_base64(challenge_frame_b64)
        try:
            challenge = decode_authenticated_frame(
                raw, device_id=device_id, expected_radio_address=device.radio_address,
                key_provider=cfg.key_provider,
            )
        except AuthenticationError as error:
            raise InvalidCredentialsError("Invalid radio authentication") from error
        except FrameError as error:
            raise InvalidReferenceError("Invalid challenge frame") from error
        if (challenge.opcode is not Opcode.CHALLENGE
                or challenge.command_id != command_id
                or challenge.payload != request_nonce(claim_token)):
            raise ConflictError("Challenge does not match current claim")
        attempts = attempts_for_command(command)
        existing = next((attempt for attempt in attempts
                         if attempt.claim_generation == claim_generation), None)
        if existing is not None:
            if (target.reservation_state != "UNRESOLVED"
                    or command.transmission_state not in (
                        "PERMITTED", "SENT_UNCONFIRMED"
                    )
                    or (command.kind == "ALERT" and (
                        target.administrative_intent is not None
                        or context.broadcast.schedule_state != "ACTIVE"
                        or _as_utc(command.expires_at) <= now
                    ))):
                raise ConflictError("Command is no longer eligible for send authorization")
            if (existing.freshness_token != challenge.freshness_token
                    or existing.radio_key_id != challenge.key_id
                    or _as_utc(existing.permit_deadline) <= now):
                raise ConflictError("Challenge was consumed or permit expired")
            signed = _command_frame(context, existing, cfg)
            if hashlib.sha256(signed).hexdigest() != existing.signed_frame_sha256:
                raise ConflictError("Persisted command frame identity changed")
            result = {
                "command_id": command_id, "attempt_id": existing.attempt_id,
                "claim_generation": claim_generation,
                "permit_deadline": _as_utc(existing.permit_deadline).isoformat(),
                "server_now": now.isoformat(),
                "command_frame_b64": frame_to_base64(signed), "duplicate": True,
            }
            db.session.rollback()
            return result
        if command.transmission_state != "LEASED" or target.reservation_state != "UNRESOLVED":
            raise ConflictError("Command is not awaiting send authorization")
        if command.kind == "ALERT" and (
            target.administrative_intent is not None
            or context.broadcast.schedule_state != "ACTIVE"
            or _as_utc(command.expires_at) <= now
        ):
            raise ConflictError("ALERT is prohibited by emergency lifecycle")
        if command.kind == "STOP" and target.administrative_intent not in (
            "RESOLVE", "CANCEL"
        ):
            raise ConflictError("STOP lacks administrator termination intent")
        if not can_retry(command, target, now=now, max_attempts=cfg.max_attempts):
            raise ConflictError("Command attempt budget is exhausted")
        version = db.session.get(EmergencyRadioKeyVersion,
                                 (device_id, challenge.key_id))
        if (challenge.key_id != device.radio_key_id or version is None
                or version.state != "ACTIVE"):
            raise ConflictError("Challenge uses an inactive radio key version")
        reused = db.session.execute(
            select(EmergencyCommandAttempt.attempt_id).where(
                EmergencyCommandAttempt.device_id == device_id,
                EmergencyCommandAttempt.freshness_token == challenge.freshness_token,
            )
        ).first()
        if reused:
            raise ConflictError("Node freshness token was already consumed")
        deadline = min(now + timedelta(seconds=cfg.permit_seconds),
                       _as_utc(command.lease_expires_at))
        if command.kind == "ALERT":
            deadline = min(deadline, _as_utc(command.expires_at))
        attempt = EmergencyCommandAttempt(
            command_id=command_id, device_id=device_id, ordinal=len(attempts) + 1,
            claim_generation=claim_generation,
            freshness_token=challenge.freshness_token,
            radio_key_id=challenge.key_id, signed_frame_sha256="0" * 64,
            authorized_at=now, permit_deadline=deadline,
        )
        signed = _command_frame(context, attempt, cfg)
        attempt.signed_frame_sha256 = hashlib.sha256(signed).hexdigest()
        db.session.add(attempt)
        db.session.flush()
        command.last_permit_at = now
        command.last_permit_deadline = deadline
        transition_command(command, target, "PERMITTED", now=now,
                           max_attempts=cfg.max_attempts)
        add_log(category="AUDIT", event_type="EMERGENCY_SEND_PERMITTED",
                source_key=f"em1_permit:{attempt.attempt_id}",
                device_id=device_id, room_id=target.room_id,
                resource_type="emergency_command", resource_id=str(command_id),
                details={"attempt_id": attempt.attempt_id,
                         "generation": claim_generation})
        result = {
            "command_id": command_id, "attempt_id": attempt.attempt_id,
            "claim_generation": claim_generation,
            "permit_deadline": deadline.isoformat(),
            "server_now": now.isoformat(),
            "command_frame_b64": frame_to_base64(signed), "duplicate": False,
        }
        commit_target(target, "PERMITTED")
        return result
    except IntegrityError as error:
        db.session.rollback()
        raise ConflictError("Challenge token or attempt already used") from error
    except Exception:
        db.session.rollback()
        raise

"""Advisory command listing and atomic, fenced simulator claims."""

import base64
import hashlib
import hmac
import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
)
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.emergency_command.events import commit_target
from services.emergency_command.transitions import (
    _as_utc,
    attempts_for_command,
    can_retry,
    fence_alert_claim,
    transition_command,
)
from services.emergency_protocol.constants import Opcode
from services.emergency_protocol.frames import Frame, encode_authenticated_frame
from services.errors import ConflictError, InvalidReferenceError

from .codec import frame_to_base64
from .config import settings, utc_now
from .locking import lock_command
from .timeouts import reconcile_due_device, reconcile_locked_command

_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_BRIDGE_ID = re.compile(r"[A-Za-z0-9_-]{1,50}\Z")
_CLAIM_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")


def _claim_token(secret: bytes, device_id: str, command_id: int,
                 generation: int, request_id: str) -> str:
    body = (b"EM1-CLAIM\x00" + device_id.encode("utf-8") + b"\x00"
            + command_id.to_bytes(8, "big") + generation.to_bytes(4, "big")
            + request_id.encode("ascii"))
    digest = hmac.new(secret, body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def request_nonce(claim_token: str) -> bytes:
    nonce = hashlib.sha256(b"EM1-CHALLENGE\x00" + claim_token.encode("ascii")).digest()[:8]
    if nonce == bytes(8):
        raise ConflictError("Claim cannot produce a valid challenge nonce")
    return nonce


def claim_token_matches(command, token: str) -> bool:
    if (not isinstance(token, str) or not _CLAIM_TOKEN.fullmatch(token)
            or command.claim_token_hash is None):
        return False
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return hmac.compare_digest(digest, command.claim_token_hash)


def _claim_payload(context, token, cfg):
    command = context.command
    frame = Frame(
        opcode=Opcode.CHALLENGE_REQ,
        key_id=context.device.radio_key_id,
        radio_address=context.device.radio_address,
        command_id=command.command_id,
        freshness_token=request_nonce(token), payload=b"",
    )
    signed = encode_authenticated_frame(
        frame, device_id=context.device.device_id,
        expected_radio_address=context.device.radio_address,
        key_provider=cfg.key_provider,
    )
    return {
        "command_id": command.command_id, "kind": command.kind,
        "claim_generation": command.claim_generation,
        "claim_token": token,
        "lease_expires_at": _as_utc(context.command.lease_expires_at).isoformat(),
        "challenge_request_frame_b64": frame_to_base64(signed),
    }


def available_commands(device_id: str, *, limit=5):
    if type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidReferenceError("limit must be between 1 and 5")
    cfg, now = settings(), utc_now()
    reconcile_due_device(device_id)
    device = db.session.get(RoomDevice, device_id)
    if device is None or device.registration_status != "REGISTERED":
        return []
    rows = db.session.execute(
        select(EmergencyCommand)
        .join(EmergencyBroadcastTarget,
              EmergencyCommand.target_id == EmergencyBroadcastTarget.target_id)
        .join(EmergencyBroadcast,
              EmergencyBroadcastTarget.broadcast_id == EmergencyBroadcast.broadcast_id)
        .where(EmergencyCommand.device_id == device_id,
               EmergencyBroadcast.protocol_mode == "EM1",
               EmergencyBroadcastTarget.reservation_state == "UNRESOLVED")
        .order_by(EmergencyCommand.command_id)
    ).scalars().all()
    items = []
    for command in rows:
        target = command.target
        if command.kind == "ALERT" and (
            target.administrative_intent is not None
            or target.broadcast.schedule_state != "ACTIVE"
        ):
            continue
        if command.transmission_state not in ("QUEUED", "RETRY_READY", "LEASED"):
            continue
        if command.transmission_state == "LEASED" and (
            command.lease_expires_at is None or _as_utc(command.lease_expires_at) > now
        ):
            continue
        if not can_retry(command, target, now=now, max_attempts=cfg.max_attempts):
            continue
        items.append({
            "command_id": command.command_id, "kind": command.kind,
            "target_id": target.target_id, "claim_generation": command.claim_generation,
            "expires_at": command.expires_at.isoformat() if command.expires_at else None,
        })
    items.sort(key=lambda item: (item["kind"] != "STOP", item["command_id"]))
    return items[:limit]


def claim_command(device_id: str, command_id: int, *, bridge_id: str,
                  request_id: str, expected_generation: int):
    if (not isinstance(bridge_id, str) or not _BRIDGE_ID.fullmatch(bridge_id)
            or not isinstance(request_id, str)
            or not _REQUEST_ID.fullmatch(request_id)
            or type(expected_generation) is not int or expected_generation < 0):
        raise InvalidReferenceError("Invalid claim identity or expected generation")
    cfg = settings()
    try:
        context = lock_command(device_id, command_id)
        now = utc_now()
        command, target = context.command, context.target
        if context.device.room_id != target.room_id:
            raise ConflictError("Command is not assigned to the current Room Node room")
        if target.reservation_state != "UNRESOLVED":
            raise ConflictError("Emergency target is resolved")
        if (command.transmission_state == "LEASED"
                and command.lease_expires_at is not None
                and _as_utc(command.lease_expires_at) > now):
            retry_token = _claim_token(cfg.claim_secret, device_id, command_id,
                                       command.claim_generation, request_id)
            if (command.lease_owner == bridge_id
                    and claim_token_matches(command, retry_token)
                    and expected_generation == command.claim_generation - 1):
                result = _claim_payload(context, retry_token, cfg)
                db.session.rollback()
                return result
            raise ConflictError("Command already has a current claim")
        if command.claim_generation != expected_generation:
            raise ConflictError("Stale command claim generation")
        # Reconcile all commands for this device under its row lock. The command
        # row lock serializes this with acknowledgments and report processing.
        other_ids = db.session.execute(
            select(EmergencyCommand.command_id)
            .where(EmergencyCommand.device_id == device_id,
                   EmergencyCommand.target.has(reservation_state="UNRESOLVED"))
            .order_by(EmergencyCommand.command_id)
        ).scalars().all()
        for other_id in other_ids:
            other = context if other_id == command_id else lock_command(device_id, other_id)
            reconcile_locked_command(other, now=now, cfg=cfg)
        active = db.session.execute(
            select(EmergencyCommand).where(
                EmergencyCommand.device_id == device_id,
                EmergencyCommand.transmission_state.in_(
                    ("LEASED", "PERMITTED", "SENT_UNCONFIRMED")
                ),
                EmergencyCommand.lease_expires_at > now,
                EmergencyCommand.target.has(reservation_state="UNRESOLVED"),
            )
        ).scalars().all()
        for other in active:
            if other.command_id == command_id:
                raise ConflictError("Command already has a current claim")
            if (command.kind == "STOP" and other.kind == "ALERT"
                    and other.transmission_state == "LEASED"
                    and not any(attempt.claim_generation == other.claim_generation
                                for attempt in attempts_for_command(other))):
                fence_alert_claim(other)
                add_log(category="AUDIT", event_type="EMERGENCY_ALERT_CLAIM_PREEMPTED",
                        source_key=f"em1_preempt:{other.command_id}:{other.claim_generation}",
                        device_id=device_id, room_id=other.target.room_id,
                        resource_type="emergency_command", resource_id=str(other.command_id))
            else:
                raise ConflictError("Device already has an active emergency claim")
        if command.kind == "ALERT":
            pending_stop = db.session.execute(
                select(EmergencyCommand.command_id).where(
                    EmergencyCommand.device_id == device_id,
                    EmergencyCommand.kind == "STOP",
                    EmergencyCommand.transmission_state.in_(("QUEUED", "RETRY_READY", "LEASED")),
                )
            ).first()
            if pending_stop:
                raise ConflictError("STOP command has priority")
        if command.transmission_state == "LEASED":
            raise ConflictError("Command lease has not been reconciled")
        if command.transmission_state not in ("QUEUED", "RETRY_READY"):
            raise ConflictError("Command is not claimable")
        if not can_retry(command, target, now=now, max_attempts=cfg.max_attempts):
            raise ConflictError("Command is not eligible for another attempt")
        command.claim_generation += 1
        token = _claim_token(cfg.claim_secret, device_id, command_id,
                             command.claim_generation, request_id)
        command.claim_token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        command.lease_owner = bridge_id
        command.lease_expires_at = now + timedelta(seconds=cfg.lease_seconds)
        transition_command(command, target, "LEASED", now=now,
                           max_attempts=cfg.max_attempts)
        result = _claim_payload(context, token, cfg)
        add_log(category="AUDIT", event_type="EMERGENCY_COMMAND_CLAIMED",
                source_key=f"em1_claim:{command.command_id}:{command.claim_generation}",
                device_id=device_id, room_id=target.room_id,
                resource_type="emergency_command", resource_id=str(command_id),
                details={"generation": command.claim_generation, "bridge_id": bridge_id})
        commit_target(target, "CLAIMED")
        return result
    except IntegrityError as error:
        db.session.rollback()
        raise ConflictError("Emergency claim conflicted") from error
    except Exception:
        db.session.rollback()
        raise

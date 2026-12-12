"""Radio-authenticated command ACK processing with historical attempt matching."""

import hashlib

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import EmergencyCommandAttempt
from services.activity_log.logs import add_log
from services.emergency_command.events import commit_target
from services.emergency_command.reservations import release_target_reservation
from services.emergency_command.transitions import transition_command
from services.emergency_protocol.authentication import AuthenticationError
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    FrameError,
    decode_authenticated_frame,
    parse_unverified_frame,
)
from services.errors import (
    ConflictError,
    InvalidCredentialsError,
    InvalidReferenceError,
)

from .codec import frame_from_base64
from .config import settings, utc_now
from .locking import lock_command


def process_command_ack(device_id: str, frame_b64: str):
    raw = frame_from_base64(frame_b64)
    try:
        unverified, _ = parse_unverified_frame(raw)
    except FrameError as error:
        raise InvalidReferenceError("Malformed ACK frame") from error
    if unverified.opcode is not Opcode.ACK:
        raise InvalidReferenceError("ACK opcode is required")
    cfg, now = settings(), utc_now()
    try:
        context = lock_command(device_id, unverified.command_id)
        try:
            frame = decode_authenticated_frame(
                raw, device_id=device_id,
                expected_radio_address=context.device.radio_address,
                key_provider=cfg.key_provider,
            )
        except AuthenticationError as error:
            raise InvalidCredentialsError("Invalid radio authentication") from error
        except FrameError as error:
            raise InvalidReferenceError("Malformed ACK frame") from error
        result = AckResult(frame.payload[0]).name
        if ((context.command.kind == "ALERT" and result == "STOPPED")
                or (context.command.kind == "STOP" and result == "ACTIVATED")):
            raise ConflictError("ACK result is incompatible with command kind")
        attempt = db.session.execute(
            select(EmergencyCommandAttempt).where(
                EmergencyCommandAttempt.command_id == frame.command_id,
                EmergencyCommandAttempt.device_id == device_id,
                EmergencyCommandAttempt.freshness_token == frame.freshness_token,
            ).with_for_update()
        ).scalar_one_or_none()
        if attempt is None or attempt.radio_key_id != frame.key_id:
            raise ConflictError("ACK has no matching authorized attempt")
        digest = hashlib.sha256(raw).hexdigest()
        if attempt.ack_result is not None:
            if attempt.ack_result == result and attempt.ack_frame_sha256 == digest:
                response = {"command_id": frame.command_id, "result": result,
                            "duplicate": True, "historical":
                            context.target.reservation_state == "RELEASED"}
                db.session.rollback()
                return response
            add_log(category="AUDIT", event_type="EMERGENCY_ACK_CONFLICT",
                    device_id=device_id, room_id=context.target.room_id,
                    resource_type="emergency_command_attempt",
                    resource_id=str(attempt.attempt_id),
                    details={"prior_result": attempt.ack_result, "new_result": result})
            db.session.commit()
            return {"command_id": frame.command_id, "result": attempt.ack_result,
                    "duplicate": False, "conflict": True}
        previous_delivery = context.target.delivery_status
        prior_command_result = context.command.transmission_state
        if prior_command_result in ("ACK_ACTIVATED", "ACK_STOPPED", "REJECTED"):
            expected = {"ACK_ACTIVATED": "ACTIVATED", "ACK_STOPPED": "STOPPED"}.get(
                prior_command_result
            )
            if result != expected:
                add_log(category="AUDIT", event_type="EMERGENCY_ACK_CONFLICT",
                        device_id=device_id, room_id=context.target.room_id,
                        resource_type="emergency_command",
                        resource_id=str(frame.command_id),
                        details={"prior_state": prior_command_result, "new_result": result})
                db.session.commit()
                return {"command_id": frame.command_id, "result": result,
                        "duplicate": False, "conflict": True}
        attempt.ack_result = result
        attempt.ack_frame_sha256 = digest
        attempt.acknowledged_at = now
        historical = context.target.reservation_state == "RELEASED"
        if not historical and prior_command_result not in (
            "ACK_ACTIVATED", "ACK_STOPPED", "REJECTED"
        ):
            destination = ({"ACTIVATED": "ACK_ACTIVATED",
                            "STOPPED": "ACK_STOPPED"}.get(result, "REJECTED"))
            transition_command(context.command, context.target, destination,
                               now=now, verified_attempt=attempt,
                               max_attempts=cfg.max_attempts)
            if destination == "ACK_ACTIVATED":
                context.target.delivery_status = "ACKNOWLEDGED"
                context.target.acknowledged_at = context.target.acknowledged_at or now
            elif destination == "REJECTED" and context.command.kind == "ALERT":
                context.target.delivery_status = "FAILED"
                context.target.failure_reason = result
            elif destination == "ACK_STOPPED":
                release_target_reservation(context.target.target_id, "STOP_ACK", now=now)
        add_log(category="AUDIT", event_type="EMERGENCY_ACK_VERIFIED",
                source_key=f"em1_ack:{attempt.attempt_id}",
                device_id=device_id, room_id=context.target.room_id,
                resource_type="emergency_command_attempt",
                resource_id=str(attempt.attempt_id),
                details={"result": result, "historical": historical})
        commit_target(context.target, "ACK_VERIFIED", previous_delivery=previous_delivery)
        return {"command_id": frame.command_id, "result": result,
                "duplicate": False, "historical": historical, "conflict": False}
    except Exception:
        db.session.rollback()
        raise

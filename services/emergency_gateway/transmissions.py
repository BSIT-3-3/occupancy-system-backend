"""Device-authenticated gateway TX reports, separate from node ACK evidence."""

import re

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import EmergencyCommandAttempt
from services.activity_log.logs import add_log
from services.emergency_command.events import commit_target
from services.emergency_command.transitions import can_retry, transition_command
from services.emergency_protocol.serial import (
    SerialEnvelopeError,
    parse_serial_envelope,
)
from services.errors import ConflictError, InvalidReferenceError

from .config import settings, utc_now
from .locking import lock_command

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def record_transmission(device_id: str, command_id: int, *, attempt_id: int,
                        claim_generation: int, frame_sha256: str, envelope: str):
    if (type(attempt_id) is not int or attempt_id <= 0
            or type(claim_generation) is not int or claim_generation <= 0
            or not isinstance(frame_sha256, str) or not _DIGEST.fullmatch(frame_sha256)
            or not isinstance(envelope, str) or len(envelope) > 160):
        raise InvalidReferenceError("Invalid transmission report correlation")
    try:
        parsed = parse_serial_envelope(envelope.encode("ascii"))
    except (UnicodeError, SerialEnvelopeError) as error:
        raise InvalidReferenceError("Invalid TX report envelope") from error
    if parsed.kind not in ("TX_DONE", "TX_ERROR") or parsed.command_id != command_id:
        raise ConflictError("TX report command identity does not match")
    cfg, now = settings(), utc_now()
    try:
        context = lock_command(device_id, command_id)
        attempt = db.session.execute(
            select(EmergencyCommandAttempt).where(
                EmergencyCommandAttempt.attempt_id == attempt_id,
                EmergencyCommandAttempt.command_id == command_id,
                EmergencyCommandAttempt.device_id == device_id,
            ).with_for_update()
        ).scalar_one_or_none()
        if (attempt is None or attempt.claim_generation != claim_generation
                or attempt.signed_frame_sha256 != frame_sha256):
            raise ConflictError("TX report has no matching authorized attempt")
        result = "SENT" if parsed.kind == "TX_DONE" else "ERROR"
        if attempt.transmission_result is not None:
            if attempt.transmission_result == result:
                db.session.rollback()
                return {"status": result, "duplicate": True, "conflict": False}
            add_log(category="AUDIT", event_type="EMERGENCY_TX_REPORT_CONFLICT",
                    device_id=device_id, room_id=context.target.room_id,
                    resource_type="emergency_command_attempt",
                    resource_id=str(attempt_id),
                    details={"prior": attempt.transmission_result, "new": result})
            db.session.commit()
            return {"status": attempt.transmission_result,
                    "duplicate": False, "conflict": True}
        attempt.transmission_result = result
        if result == "SENT":
            attempt.transmitted_at = now
            context.command.sent_at = context.command.sent_at or now
            if context.command.transmission_state == "PERMITTED" and (
                context.target.reservation_state == "UNRESOLVED"
            ):
                transition_command(context.command, context.target,
                                   "SENT_UNCONFIRMED", now=now,
                                   max_attempts=cfg.max_attempts)
        elif context.command.transmission_state in ("PERMITTED", "SENT_UNCONFIRMED"):
            if context.target.reservation_state == "UNRESOLVED":
                destination = ("RETRY_READY" if can_retry(
                    context.command, context.target, now=now,
                    max_attempts=cfg.max_attempts, allow_held=True
                ) else "UNKNOWN")
                transition_command(context.command, context.target, destination,
                                   now=now, max_attempts=cfg.max_attempts)
        add_log(category="AUDIT", event_type="EMERGENCY_TX_REPORTED",
                source_key=f"em1_tx:{attempt_id}",
                device_id=device_id, room_id=context.target.room_id,
                resource_type="emergency_command_attempt", resource_id=str(attempt_id),
                details={"result": result, "error_code": parsed.error_code})
        commit_target(context.target, "TX_REPORTED")
        return {"status": result, "duplicate": False, "conflict": False}
    except Exception:
        db.session.rollback()
        raise

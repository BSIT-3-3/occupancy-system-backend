"""Evidence-gated EM1 reservation release; no external report acceptance."""

from datetime import UTC, datetime

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
)
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.errors import ConflictError, InvalidReferenceError

from .transitions import attempts_for_command, transition_command


def release_target_reservation(target_id: int, evidence: str, *, now=None):
    """Release only from persisted trusted evidence within caller transaction."""
    if type(target_id) is not int or target_id <= 0:
        raise InvalidReferenceError("Valid target ID is required")
    if evidence not in ("STOP_ACK", "PHYSICAL_REPORT", "NEVER_PERMITTED"):
        raise InvalidReferenceError("Unknown termination evidence")
    now = now or datetime.now(UTC)
    identity = db.session.get(EmergencyBroadcastTarget, target_id)
    if identity is None or identity.recipient_device_id is None:
        raise InvalidReferenceError("EM1 target not found")
    db.session.execute(
        select(RoomDevice).where(RoomDevice.device_id == identity.recipient_device_id)
        .with_for_update()
    ).scalar_one()
    broadcast = db.session.execute(
        select(EmergencyBroadcast)
        .where(EmergencyBroadcast.broadcast_id == identity.broadcast_id)
        .with_for_update()
    ).scalar_one()
    target = db.session.execute(
        select(EmergencyBroadcastTarget)
        .where(EmergencyBroadcastTarget.target_id == target_id).with_for_update()
    ).scalar_one()
    if (target.recipient_device_id != identity.recipient_device_id
            or target.broadcast_id != broadcast.broadcast_id):
        raise ConflictError("Pinned target identity changed during release")
    if broadcast.protocol_mode != "EM1":
        raise ConflictError("Legacy target cannot use EM1 reservation release")
    if target.reservation_state == "RELEASED":
        if target.termination_evidence == evidence:
            return target
        raise ConflictError("Target was already released with different evidence")
    if target.reservation_state != "UNRESOLVED":
        raise ConflictError("Target has no unresolved reservation")
    commands = db.session.execute(
        select(EmergencyCommand).where(EmergencyCommand.target_id == target_id)
        .order_by(EmergencyCommand.command_id).with_for_update()
    ).scalars().all()
    alert = next((item for item in commands if item.kind == "ALERT"), None)
    stop = next((item for item in commands if item.kind == "STOP"), None)
    if alert is None or alert.device_id != target.recipient_device_id:
        raise ConflictError("Pinned ALERT command is missing")
    if evidence == "NEVER_PERMITTED":
        if (target.administrative_intent not in ("RESOLVE", "CANCEL")
                or target.intent_at is None
                or alert.last_permit_at is not None or attempts_for_command(alert)
                or stop is not None):
            raise ConflictError("Cannot prove ALERT was never permitted")
        if alert.transmission_state in ("QUEUED", "LEASED", "RETRY_READY"):
            transition_command(alert, target, "CANCELLED", now=now)
        elif alert.transmission_state not in ("CANCELLED", "EXPIRED"):
            raise ConflictError("ALERT state does not permit never-sent release")
    elif evidence == "STOP_ACK":
        if (target.administrative_intent not in ("RESOLVE", "CANCEL")
                or target.intent_at is None
                or stop is None or stop.original_alert_command_id != alert.command_id
                or stop.transmission_state != "ACK_STOPPED"
                or stop.acknowledged_at is None
                or not any(attempt.ack_result == "STOPPED"
                           and attempt.ack_frame_sha256
                           and attempt.acknowledged_at
                           for attempt in attempts_for_command(stop))):
            raise ConflictError("Verified STOP acknowledgment evidence is missing")
    else:
        if stop is not None:
            raise ConflictError("Pending administrator STOP still requires STOP ACK")
        report = db.session.execute(
            select(EmergencyAcknowledgment).where(
                EmergencyAcknowledgment.target_id == target_id,
                EmergencyAcknowledgment.method == "PHYSICAL",
            ).with_for_update()
        ).scalar_one_or_none()
        if (report is None or report.device_id != target.recipient_device_id
                or report.alert_command_id != alert.command_id
                or not report.authenticated_frame_sha256
                or (alert.last_permit_at is None and not attempts_for_command(alert))):
            raise ConflictError("Verified physical termination evidence is missing")
        if target.administrative_intent is not None:
            raise ConflictError("Administrator termination intent still requires STOP ACK")
        target.administrative_intent = "RESOLVE"
        target.intent_at = target.intent_at or now

    target.reservation_state = "RELEASED"
    target.termination_evidence = evidence
    target.final_outcome = (
        "CANCELLED" if target.administrative_intent == "CANCEL" else "RESOLVED"
    )
    target.finalized_at = now
    target.version += 1
    add_log(
        category="AUDIT", event_type="EMERGENCY_EM1_RESERVATION_RELEASED",
        source_key=f"em1_release:{target_id}",
        room_id=target.room_id, device_id=target.recipient_device_id,
        resource_type="emergency_broadcast_target", resource_id=str(target_id),
        details={"evidence": evidence, "outcome": target.final_outcome},
    )
    return target

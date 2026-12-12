"""Internal immutable ALERT and unique STOP command creation."""

from datetime import timedelta

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
)
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.errors import ConflictError, InvalidReferenceError

from .eligibility import require_administrator
from .transitions import attempts_for_command


def create_alert_command(target: EmergencyBroadcastTarget, payload: bytes, published_at):
    """Stage the sole ALERT for a new unresolved EM1 target in caller transaction."""
    if (target.broadcast.protocol_mode != "EM1"
            or target.reservation_state != "UNRESOLVED"
            or not target.recipient_device_id
            or target.administrative_intent is not None):
        raise ConflictError("Target is not eligible for an ALERT command")
    if not isinstance(payload, bytes) or not 1 <= len(payload) <= 60:
        raise InvalidReferenceError("ALERT payload must contain 1–60 bytes")
    device = db.session.get(RoomDevice, target.recipient_device_id)
    if (device is None or device.room_id != target.room_id
            or device.registration_status != "REGISTERED"):
        raise ConflictError("ALERT target is not pinned to a registered Room Node")
    try:
        payload.decode("utf-8", errors="strict")
    except UnicodeError as error:
        raise InvalidReferenceError("ALERT payload must be valid UTF-8") from error
    if target.commands:
        raise ConflictError("Target already has a command")
    command = EmergencyCommand(
        target=target, device_id=target.recipient_device_id,
        kind="ALERT", payload_bytes=payload,
        expires_at=published_at + timedelta(minutes=5),
        transmission_state="QUEUED",
    )
    db.session.add(command)
    db.session.flush()
    return command


def ensure_stop_command(target_id: int, *, actor_id: int):
    """Stage/reuse one STOP after intent and prior permit; caller owns commit."""
    if type(target_id) is not int or target_id <= 0:
        raise InvalidReferenceError("Valid target ID is required")
    require_administrator(actor_id)
    identity = db.session.get(EmergencyBroadcastTarget, target_id)
    if identity is None or identity.recipient_device_id is None:
        raise InvalidReferenceError("EM1 target not found")
    db.session.execute(
        select(RoomDevice).where(RoomDevice.device_id == identity.recipient_device_id)
        .with_for_update()
    ).scalar_one()
    db.session.execute(
        select(EmergencyBroadcast)
        .where(EmergencyBroadcast.broadcast_id == identity.broadcast_id)
        .with_for_update()
    ).scalar_one()
    target = db.session.execute(
        select(EmergencyBroadcastTarget)
        .where(EmergencyBroadcastTarget.target_id == target_id).with_for_update()
    ).scalar_one()
    if (target.broadcast.protocol_mode != "EM1"
            or target.reservation_state != "UNRESOLVED"
            or target.administrative_intent not in ("RESOLVE", "CANCEL")):
        raise ConflictError("STOP requires an unresolved EM1 target with administrator intent")
    alert = db.session.execute(
        select(EmergencyCommand).where(
            EmergencyCommand.target_id == target_id,
            EmergencyCommand.kind == "ALERT",
        ).with_for_update()
    ).scalar_one_or_none()
    if alert is None or alert.device_id != target.recipient_device_id:
        raise ConflictError("Pinned ALERT command is missing")
    stop = db.session.execute(
        select(EmergencyCommand).where(
            EmergencyCommand.original_alert_command_id == alert.command_id,
            EmergencyCommand.kind == "STOP",
        ).with_for_update()
    ).scalar_one_or_none()
    if stop is not None:
        if stop.target_id != target_id or stop.device_id != target.recipient_device_id:
            raise ConflictError("Existing STOP has conflicting identity")
        return stop
    if alert.last_permit_at is None and not attempts_for_command(alert):
        raise ConflictError("No send permit exists; use NEVER_PERMITTED release")
    stop = EmergencyCommand(
        target=target, device_id=target.recipient_device_id,
        kind="STOP", original_alert_command_id=alert.command_id,
        transmission_state="QUEUED",
    )
    db.session.add(stop)
    db.session.flush()
    add_log(
        category="AUDIT", event_type="EMERGENCY_STOP_QUEUED",
        source_key=f"em1_stop:{stop.command_id}",
        actor_id=str(actor_id),
        room_id=target.room_id, device_id=target.recipient_device_id,
        resource_type="emergency_command", resource_id=str(stop.command_id),
        details={"target_id": target_id, "original_alert_command_id": alert.command_id},
    )
    return stop

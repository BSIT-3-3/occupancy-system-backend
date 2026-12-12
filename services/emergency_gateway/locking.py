"""Device-first EM1 lock order and identity checks."""

from dataclasses import dataclass

from sqlalchemy import select

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
)
from database.models.room_device import RoomDevice
from services.errors import ConflictError, InactiveDeviceError, NotFoundError


@dataclass
class LockedCommand:
    device: RoomDevice
    broadcast: EmergencyBroadcast
    target: EmergencyBroadcastTarget
    command: EmergencyCommand


def lock_device(device_id: str) -> RoomDevice:
    device = db.session.execute(
        select(RoomDevice).where(RoomDevice.device_id == device_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if device is None or device.registration_status != "REGISTERED":
        raise InactiveDeviceError("Registered Room Node is required")
    if device.room is None or not device.room.is_active:
        raise InactiveDeviceError("Active Room Node assignment is required")
    return device


def lock_command(device_id: str, command_id: int) -> LockedCommand:
    identity = db.session.execute(
        select(EmergencyCommand).where(
            EmergencyCommand.command_id == command_id,
            EmergencyCommand.device_id == device_id,
        )
    ).scalar_one_or_none()
    if identity is None:
        raise NotFoundError("Emergency command not found for device")
    device = lock_device(device_id)
    target_id = identity.target_id
    target_identity = db.session.get(EmergencyBroadcastTarget, target_id)
    if target_identity is None:
        raise NotFoundError("Emergency target not found")
    broadcast = db.session.execute(
        select(EmergencyBroadcast)
        .where(EmergencyBroadcast.broadcast_id == target_identity.broadcast_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one()
    target = db.session.execute(
        select(EmergencyBroadcastTarget)
        .where(EmergencyBroadcastTarget.target_id == target_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one()
    command = db.session.execute(
        select(EmergencyCommand).where(EmergencyCommand.command_id == command_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one()
    if (broadcast.protocol_mode != "EM1" or target.broadcast_id != broadcast.broadcast_id
            or target.recipient_device_id != device_id or command.target_id != target_id
            or command.device_id != device_id):
        raise ConflictError("Emergency command no longer matches pinned device")
    return LockedCommand(device, broadcast, target, command)

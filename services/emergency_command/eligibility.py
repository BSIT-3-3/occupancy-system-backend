"""Device-first locking and all-target EM1 publication eligibility."""

from flask import current_app
from sqlalchemy import select

from database.extensions import db
from database.models.device_provisioning import DeviceProvisioningProfile
from database.models.emergency_broadcast import (
    EmergencyBroadcastTarget,
    EmergencyRadioKeyVersion,
)
from database.models.role import Role
from database.models.room import Room
from database.models.room_device import RoomDevice
from database.models.user import User
from services.emergency_protocol.authentication import AuthenticationError
from services.emergency_protocol.keys import RadioKeyProvider, load_radio_key
from services.errors import ConfigurationError, ConflictError, InvalidReferenceError


def require_administrator(actor_id: int) -> None:
    if type(actor_id) is not int or actor_id <= 0:
        raise InvalidReferenceError("Active administrator identity is required")
    actor = db.session.execute(
        select(User).join(Role).where(User.user_id == actor_id)
    ).scalar_one_or_none()
    if actor is None or actor.status != "ACTIVE" or actor.role.role_name != "ADMIN":
        raise InvalidReferenceError("Active administrator identity is required")


def normalize_room_ids(room_ids) -> tuple[int, ...]:
    if not isinstance(room_ids, (tuple, list)) or not room_ids:
        raise InvalidReferenceError("Select at least one room")
    if any(type(room_id) is not int or room_id <= 0 for room_id in room_ids):
        raise InvalidReferenceError("Room IDs must be positive integers")
    return tuple(sorted(set(room_ids)))


def lock_selected_devices(room_ids: tuple[int, ...]):
    """Acquire device locks before any target or operation write."""
    return db.session.execute(
        select(RoomDevice)
        .where(RoomDevice.room_id.in_(room_ids))
        .order_by(RoomDevice.device_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalars().all()


def check_exposure(room_id, device_id, *, own_target=None):
    if device_id is not None:
        unresolved = select(EmergencyBroadcastTarget.target_id).where(
            EmergencyBroadcastTarget.recipient_device_id == device_id,
            EmergencyBroadcastTarget.reservation_state == "UNRESOLVED",
        )
        if own_target is not None:
            unresolved = unresolved.where(EmergencyBroadcastTarget.target_id != own_target)
        if db.session.execute(unresolved).first():
            raise ConflictError("Selected Room Node has an unresolved emergency")


def validate_locked_devices(
    room_ids: tuple[int, ...], devices: list[RoomDevice],
    key_provider: RadioKeyProvider, *, own_targets=None, lock=True,
):
    """Lock rooms after devices, then validate all EM1 eligibility rules."""
    query = select(Room).where(Room.room_id.in_(room_ids)).order_by(Room.room_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    rooms = db.session.execute(query).scalars().all()
    room_map = {room.room_id: room for room in rooms}
    device_map = {device.room_id: device for device in devices}
    if set(room_map) != set(room_ids) or any(not room.is_active for room in rooms):
        raise InvalidReferenceError("One or more selected rooms do not exist or are inactive")
    if set(device_map) != set(room_ids):
        raise InvalidReferenceError("Every selected room must have a pinned Room Node")

    for device in devices:
        profile = db.session.get(DeviceProvisioningProfile, device.device_id)
        if (profile is not None and profile.device_kind == "PHYSICAL" and
                current_app.config.get("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") is not True):
            raise ConfigurationError("Physical EM1 test transmission is disabled")
        if device.registration_status != "REGISTERED":
            raise InvalidReferenceError("Selected Room Node is not registered")
        if device.radio_address is None or device.radio_key_id is None:
            raise ConfigurationError("Selected Room Node lacks radio provisioning")
        key_version = db.session.get(
            EmergencyRadioKeyVersion, (device.device_id, device.radio_key_id)
        )
        if key_version is None or key_version.state != "ACTIVE":
            raise ConfigurationError("Selected Room Node has no active radio key version")
        try:
            load_radio_key(key_provider, device.device_id, device.radio_key_id)
        except (AuthenticationError, AttributeError) as error:
            raise ConfigurationError("Selected Room Node radio key is unavailable") from error

        check_exposure(device.room_id, device.device_id,
                       own_target=(own_targets or {}).get(device.device_id))
    return devices


def lock_device_row(device_id: str) -> RoomDevice:
    """Refresh the device under lock before comparing requested identity changes."""
    return db.session.execute(
        select(RoomDevice).where(RoomDevice.device_id == device_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one()


def require_no_unresolved_emergency(device: RoomDevice) -> None:
    unresolved = db.session.execute(
        select(EmergencyBroadcastTarget.target_id).where(
            EmergencyBroadcastTarget.recipient_device_id == device.device_id,
            EmergencyBroadcastTarget.reservation_state == "UNRESOLVED",
        )
    ).first()
    if unresolved:
        raise ConflictError("Room Node has an unresolved emergency")


def lock_device_without_unresolved_emergency(device_id: str) -> RoomDevice:
    """Fence reassignment or deactivation of a reserved Room Node."""
    device = lock_device_row(device_id)
    require_no_unresolved_emergency(device)
    return device

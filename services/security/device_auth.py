import hashlib
import hmac

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.room_device import RoomDevice
from services.errors import InactiveDeviceError, InactiveRoomError, NotFoundError


def hash_device_key(credential):
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def authenticate_device_key(device_id, supplied_key, *, room_id=None):
    """Authenticate a registered device using its individual configured key."""
    if not isinstance(device_id, str) or not device_id.strip():
        return None

    configured_hashes = current_app.config.get("DEVICE_API_KEY_HASHES", {})
    expected_hash = configured_hashes.get(device_id.strip()) if isinstance(configured_hashes, dict) else None
    if not isinstance(supplied_key, str) or not isinstance(expected_hash, str):
        return None
    supplied_hash = hash_device_key(supplied_key)
    if not hmac.compare_digest(supplied_hash, expected_hash.lower()):
        return None

    device = db.session.get(RoomDevice, device_id.strip())
    if device is None:
        return None
    if (device.registration_status or "").upper() != "REGISTERED":
        raise InactiveDeviceError("Device is not registered")
    if room_id is not None and device.room_id != room_id:
        raise InactiveDeviceError("Device is not authorized for the specified room")
    if device.room is None or not device.room.is_active:
        raise InactiveRoomError("Device is not registered to an active room")
    return device


def get_registered_device(device_id, *, lock=False):
    """Resolve a device and enforce its registration state after API authentication."""
    try:
        query = db.session.query(RoomDevice).filter_by(device_id=device_id)
        if lock:
            query = query.with_for_update()
        device = query.first()

        if device is None:
            raise NotFoundError("Room device not found")
        if (device.registration_status or "").upper() != "REGISTERED":
            raise InactiveDeviceError("Device is not registered")
        return device
    except SQLAlchemyError:
        db.session.rollback()
        raise

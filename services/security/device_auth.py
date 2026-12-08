from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.room_device import RoomDevice
from services.errors import InactiveDeviceError, NotFoundError


def get_registered_device(device_id, *, lock=False):
    """Resolve a Gateway-reported node and enforce its registration state."""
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

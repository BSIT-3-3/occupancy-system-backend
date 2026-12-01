from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.occupancy_event import OccupancyEvent
from database.models.room import Room
from services.activity_log.logs import add_log
from services.errors import (
    AssociationError,
    InactiveRoomError,
    NotFoundError,
)
from services.notification.notifications import add_notification
from services.security.device_auth import authenticate_device


def create_occupancy_event(data, credential):
    try:
        device_id = data["device_id"].strip()
        device = authenticate_device(device_id, credential)
        room = db.session.get(Room, data["room_id"])
        if room is None:
            raise NotFoundError("Room not found", details={"room_id": data["room_id"]})
        if device.room_id != room.room_id:
            raise AssociationError("The device is not registered to this room")
        if not room.is_active:
            raise InactiveRoomError("Room is inactive")

        now = datetime.now(UTC)
        status_changed = room.occupancy_status != data["occupancy_status"]
        room.occupancy_status = data["occupancy_status"]
        room.last_occupancy_update = now
        event = OccupancyEvent(
            room_id=device.room_id,
            device_id=device.device_id,
            event_type=data["event_type"].strip(),
            occupancy_status=data["occupancy_status"],
        )
        db.session.add(event)
        db.session.flush()
        add_log(
            category="EVENT",
            event_type="OCCUPANCY_RECORDED",
            source_key=f"occupancy:{event.occupancy_event_id}",
            room_id=room.room_id,
            device_id=device.device_id,
            resource_type="occupancy_event",
            resource_id=str(event.occupancy_event_id),
            details={
                "event_type": event.event_type,
                "occupancy_status": event.occupancy_status,
            },
        )
        if status_changed:
            add_notification(
                notification_type="OCCUPANCY_CHANGED",
                source_type="occupancy_event",
                source_id=event.occupancy_event_id,
                room_id=room.room_id,
                message=f"Room {room.room_number} is now {room.occupancy_status}",
            )
        db.session.commit()
        return event
    except SQLAlchemyError:
        db.session.rollback()
        raise

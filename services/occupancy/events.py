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
from services.notification.notifications import (
    add_notification,
    build_notification_created_payload,
    publish_notification_created,
)
from realtime.event_names import OCCUPANCY_CHANGED
from realtime.publisher import publish_admin_event
from services.security.device_auth import get_registered_device


def build_occupancy_changed_payload(
    room, device, event, previous_status, updated_at
):
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    else:
        updated_at = updated_at.astimezone(UTC)
    return {
        "room_id": room.room_id,
        "room_number": room.room_number,
        "device_id": device.device_id,
        "previous_occupancy_status": previous_status,
        "current_occupancy_status": room.occupancy_status,
        "occupancy_event_id": event.occupancy_event_id,
        "last_occupancy_update": updated_at.isoformat(),
    }


def create_occupancy_event(data):
    try:
        device_id = data["device_id"].strip()
        device = get_registered_device(device_id)
        room = db.session.get(Room, data["room_id"])
        if room is None:
            raise NotFoundError("Room not found", details={"room_id": data["room_id"]})
        if device.room_id != room.room_id:
            raise AssociationError("The device is not registered to this room")
        if not room.is_active:
            raise InactiveRoomError("Room is inactive")

        now = datetime.now(UTC)
        previous_status = room.occupancy_status
        status_changed = previous_status != data["occupancy_status"]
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
            notification = add_notification(
                notification_type="OCCUPANCY_CHANGED",
                source_type="occupancy_event",
                source_id=event.occupancy_event_id,
                room_id=room.room_id,
                message=f"Room {room.room_number} is now {room.occupancy_status}",
            )
            notification_event_data = build_notification_created_payload(notification)
            event_data = build_occupancy_changed_payload(
                room, device, event, previous_status, now
            )
        else:
            notification_event_data = None
            event_data = None
        db.session.commit()
        if event_data is not None:
            publish_admin_event(OCCUPANCY_CHANGED, event_data)
        if notification_event_data is not None:
            publish_notification_created(notification_event_data)
        return event
    except SQLAlchemyError:
        db.session.rollback()
        raise

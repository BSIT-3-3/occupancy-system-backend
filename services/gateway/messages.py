from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.device_status_log import DeviceStatusLog
from database.models.occupancy_event import OccupancyEvent
from services.activity_log.logs import add_log
from services.errors import ConflictError, InactiveRoomError, NotFoundError
from services.notification.notifications import (
    add_notification,
    build_notification_created_payload,
    publish_notification_created,
)
from services.occupancy.events import build_occupancy_changed_payload
from services.device.monitoring import build_device_status_changed_payload
from realtime.event_names import DEVICE_STATUS_CHANGED, OCCUPANCY_CHANGED
from realtime.publisher import publish_admin_event
from services.security.device_auth import get_registered_device


def record_gateway_occupancy(data):
    """Store a forwarded event once and keep current room/device state in sync."""
    try:
        device = get_registered_device(data["device_id"], lock=True)
        room = device.room
        if room is None:
            raise NotFoundError("Registered room not found")
        if not room.is_active:
            raise InactiveRoomError("Room is inactive")

        occurred_at = data["occurred_at"]
        existing = (
            db.session.query(OccupancyEvent)
            .filter_by(
                room_id=room.room_id,
                device_id=device.device_id,
                event_type=data["event_type"],
                occupancy_status=data["occupancy_status"],
                occurred_at=occurred_at,
            )
            .first()
        )
        is_duplicate = existing is not None
        last_update = room.last_occupancy_update
        if last_update is not None:
            if last_update.tzinfo is None:
                last_update = last_update.replace(tzinfo=UTC)
            if occurred_at <= last_update and existing is None:
                raise ConflictError("Gateway occupancy message is stale")

        now = datetime.now(UTC)
        previous_status = device.current_status
        device.last_communication_at = now
        device_status_event_data = None
        notification_event_data_list = []
        if previous_status != "ONLINE":
            device.current_status = "ONLINE"
            status_log = DeviceStatusLog(
                device_id=device.device_id,
                previous_status=previous_status,
                new_status="ONLINE",
                changed_at=now,
                reason="GATEWAY_MESSAGE",
            )
            db.session.add(status_log)
            db.session.flush()
            device_status_event_data = build_device_status_changed_payload(
                device, status_log
            )
            add_log(
                category="EVENT",
                event_type="DEVICE_ONLINE",
                source_key=f"device_status:{status_log.device_status_id}",
                room_id=room.room_id,
                device_id=device.device_id,
                resource_type="device_status_log",
                resource_id=str(status_log.device_status_id),
                details={
                    "previous_status": previous_status,
                    "reason": "GATEWAY_MESSAGE",
                },
            )
            notification = add_notification(
                notification_type="DEVICE_ONLINE",
                source_type="device_status_log",
                source_id=status_log.device_status_id,
                room_id=room.room_id,
                message=f"Device {device.device_id} is online",
            )
            notification_event_data_list.append(
                build_notification_created_payload(notification)
            )

        occupancy_event_data = None
        if existing is None:
            status_changed = room.occupancy_status != data["occupancy_status"]
            previous_occupancy_status = room.occupancy_status
            room.occupancy_status = data["occupancy_status"]
            room.last_occupancy_update = occurred_at
            existing = OccupancyEvent(
                room_id=room.room_id,
                device_id=device.device_id,
                event_type=data["event_type"],
                occupancy_status=data["occupancy_status"],
                occurred_at=occurred_at,
            )
            db.session.add(existing)
            db.session.flush()
            add_log(
                category="EVENT",
                event_type="OCCUPANCY_RECORDED",
                source_key=f"occupancy:{existing.occupancy_event_id}",
                room_id=room.room_id,
                device_id=device.device_id,
                resource_type="occupancy_event",
                resource_id=str(existing.occupancy_event_id),
                details={
                    "event_type": existing.event_type,
                    "occupancy_status": existing.occupancy_status,
                },
            )
            add_log(
                category="COMMUNICATION",
                event_type="GATEWAY_OCCUPANCY_ACCEPTED",
                source_key=f"gateway_occupancy:{existing.occupancy_event_id}",
                room_id=room.room_id,
                device_id=device.device_id,
                resource_type="occupancy_event",
                resource_id=str(existing.occupancy_event_id),
                details={"occupancy_status": existing.occupancy_status},
            )
            if status_changed:
                notification = add_notification(
                    notification_type="OCCUPANCY_CHANGED",
                    source_type="occupancy_event",
                    source_id=existing.occupancy_event_id,
                    room_id=room.room_id,
                    message=f"Room {room.room_number} is now {room.occupancy_status}",
                )
                notification_event_data_list.append(
                    build_notification_created_payload(notification)
                )
                occupancy_event_data = build_occupancy_changed_payload(
                    room,
                    device,
                    existing,
                    previous_occupancy_status,
                    occurred_at,
                )
        db.session.commit()
        if occupancy_event_data is not None:
            publish_admin_event(OCCUPANCY_CHANGED, occupancy_event_data)
        if device_status_event_data is not None:
            publish_admin_event(DEVICE_STATUS_CHANGED, device_status_event_data)
        for notification_event_data in notification_event_data_list:
            publish_notification_created(notification_event_data)
        return existing, is_duplicate
    except SQLAlchemyError:
        db.session.rollback()
        raise

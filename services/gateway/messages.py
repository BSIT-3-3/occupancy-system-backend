from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.device_status_log import DeviceStatusLog
from database.models.occupancy_event import OccupancyEvent
from services.errors import ConflictError, InactiveRoomError, NotFoundError
from services.security.device_auth import authenticate_device


def record_gateway_occupancy(data, credential):
    """Store a forwarded event once and keep current room/device state in sync."""
    try:
        device = authenticate_device(data["device_id"], credential, lock=True)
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
        if previous_status != "ONLINE":
            device.current_status = "ONLINE"
            db.session.add(
                DeviceStatusLog(
                    device_id=device.device_id,
                    previous_status=previous_status,
                    new_status="ONLINE",
                    changed_at=now,
                    reason="GATEWAY_MESSAGE",
                )
            )

        if existing is None:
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
        db.session.commit()
        return existing, is_duplicate
    except SQLAlchemyError:
        db.session.rollback()
        raise

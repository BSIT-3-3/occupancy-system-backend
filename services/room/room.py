from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.assistance_request import AssistanceRequest
from database.models.emergency_broadcast import EmergencyBroadcastTarget
from database.models.notification import Notification
from database.models.occupancy_event import OccupancyEvent
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.emergency_command.eligibility import (
    lock_device_without_unresolved_emergency,
)
from services.errors import ConflictError, NotFoundError, ServiceError


def list_rooms():
    return (
        db.session.query(Room)
        .options(joinedload(Room.device))
        .order_by(Room.room_number, Room.room_id)
        .all()
    )


def get_room(room_id):
    return (
        db.session.query(Room)
        .options(joinedload(Room.device))
        .filter_by(room_id=room_id)
        .first()
    )


def create_room(data):
    try:
        if db.session.query(Room).filter_by(room_number=data["room_number"]).first():
            raise ConflictError("Room number already exists")

        room = Room(
            room_number=data["room_number"],
            room_name=data["room_name"],
            is_active=data.get("is_active", True),
        )
        db.session.add(room)
        db.session.commit()
        return room
    except SQLAlchemyError:
        db.session.rollback()
        raise


def update_room(room, data):
    try:
        if data.get("is_active") is False:
            _deactivate_assigned_device(room)
            db.session.execute(
                select(Room).where(Room.room_id == room.room_id).with_for_update()
            ).scalar_one()
        if "room_number" in data:
            duplicate = (
                db.session.query(Room.room_id)
                .filter(
                    Room.room_number == data["room_number"],
                    Room.room_id != room.room_id,
                )
                .first()
            )
            if duplicate:
                raise ConflictError("Room number already exists")
            room.room_number = data["room_number"]

        if "room_name" in data:
            room.room_name = data["room_name"]
        if "is_active" in data:
            room.is_active = data["is_active"]

        db.session.commit()
        return room
    except ServiceError:
        db.session.rollback()
        raise
    except SQLAlchemyError:
        db.session.rollback()
        raise


def deactivate_room(room):
    try:
        _deactivate_assigned_device(room)
        db.session.execute(
            select(Room).where(Room.room_id == room.room_id).with_for_update()
        ).scalar_one()
        room.is_active = False
        db.session.commit()
        return room
    except ServiceError:
        db.session.rollback()
        raise
    except SQLAlchemyError:
        db.session.rollback()
        raise


def permanently_delete_room(room_id, actor_id):
    """Delete only an unassigned room with no operational or historical references."""
    try:
        room = db.session.execute(
            select(Room).where(Room.room_id == room_id).with_for_update()
        ).scalar_one_or_none()
        if room is None:
            raise NotFoundError("Room not found")

        if db.session.query(RoomDevice.device_id).filter_by(room_id=room_id).first():
            raise ConflictError("Remove the assigned device before deleting this room")
        if db.session.query(AssistanceRequest.assistance_request_id).filter_by(
            room_id=room_id
        ).first():
            raise ConflictError("This room has assistance requests that must be preserved")
        if db.session.query(EmergencyBroadcastTarget.target_id).filter_by(
            room_id=room_id
        ).first():
            raise ConflictError("This room has emergency records that must be preserved")
        if db.session.query(OccupancyEvent.occupancy_event_id).filter_by(
            room_id=room_id
        ).first():
            raise ConflictError("This room has occupancy history that must be preserved")
        if db.session.query(Notification.notification_id).filter_by(room_id=room_id).first():
            raise ConflictError("This room has notification history that must be preserved")
        if db.session.query(ActivityLog.log_id).filter(
            ActivityLog.category != "AUDIT",
            or_(ActivityLog.room_id == room_id,
                (ActivityLog.resource_type == "room") &
                (ActivityLog.resource_id == str(room_id))),
        ).first():
            raise ConflictError("This room has activity history that must be preserved")

        details = {"room_id": room.room_id, "room_number": room.room_number}
        db.session.delete(room)
        db.session.add(ActivityLog(
            category="AUDIT", event_type="ROOM_PERMANENTLY_DELETED",
            actor_id=str(actor_id), resource_type="room_deletion",
            resource_id=str(room_id), details=details,
        ))
        db.session.commit()
    except (ServiceError, SQLAlchemyError):
        db.session.rollback()
        raise


def _deactivate_assigned_device(room):
    """Deactivate the device assigned to a room when the room becomes inactive.

    The device record and its room link are preserved (the room_id stays set);
    only its lifecycle status changes so a device never remains actively
    assigned to an inactive room. Reactivating the room does not automatically
    reactivate the device.

    The device is looked up directly by room_id rather than via the Room.device
    backref, which keeps the lookup explicit and independent of relationship
    loading state.
    """
    device = (
        db.session.query(RoomDevice)
        .filter(RoomDevice.room_id == room.room_id)
        .first()
    )
    if device is not None:
        device = lock_device_without_unresolved_emergency(device.device_id)
        device.registration_status = "DEACTIVATED"

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.emergency_command.eligibility import (
    lock_device_row,
    lock_device_without_unresolved_emergency,
    require_no_unresolved_emergency,
)
from services.errors import ConflictError, NotFoundError, ServiceError


def list_devices():
    return db.session.query(RoomDevice).order_by(RoomDevice.device_id).all()


def get_device(device_id):
    return db.session.get(RoomDevice, device_id)


def list_available_rooms():
    """Active rooms that do not yet have a device assigned.

    The schema enforces one device per room, so only rooms without any device
    record are eligible for a new assignment.
    """
    assigned_room_ids = db.session.query(RoomDevice.room_id).scalar_subquery()
    return (
        db.session.query(Room)
        .filter(Room.is_active.is_(True))
        .filter(~Room.room_id.in_(assigned_room_ids))
        .order_by(Room.room_number, Room.room_id)
        .all()
    )


def create_device(data):
    try:
        if (
            db.session.query(RoomDevice.device_id)
            .filter_by(device_id=data["device_id"])
            .first()
            is not None
        ):
            raise ConflictError("Device ID already exists")

        if (
            db.session.query(RoomDevice.device_id)
            .filter_by(device_code=data["device_code"])
            .first()
            is not None
        ):
            raise ConflictError("Device code already exists")

        room = _resolve_room(data["room_id"])

        device = RoomDevice(
            device_id=data["device_id"],
            room_id=room.room_id,
            device_code=data["device_code"],
            device_name=data.get("device_name"),
            registration_status=("PENDING" if current_app.config.get(
                "DEVICE_PROVISIONING_API_ENABLED") is True else "REGISTERED"),
        )
        db.session.add(device)
        if "device_kind" in data:
            from database.models.device_provisioning import DeviceProvisioningProfile

            # The profile references this device, but the models have no mapped
            # relationship for SQLAlchemy to infer their insert order.
            db.session.flush()
            db.session.add(DeviceProvisioningProfile(
                device_id=device.device_id, device_kind=data["device_kind"]))
        db.session.commit()
        return device
    except SQLAlchemyError:
        db.session.rollback()
        raise


def update_device(device, data):
    try:
        if "room_id" in data or "registration_status" in data:
            device = lock_device_row(device.device_id)
            if (current_app.config.get("DEVICE_PROVISIONING_API_ENABLED") is True
                    and data.get("registration_status") == "REGISTERED"
                    and device.registration_status != "REGISTERED"):
                raise ConflictError("Use verified provisioning activation to register a pending device")
            if (current_app.config.get("DEVICE_PROVISIONING_API_ENABLED") is True
                    or current_app.config.get("DEVICE_DYNAMIC_CREDENTIALS_ENABLED") is True):
                from database.models.device_provisioning import (
                    DeviceProvisioningProfile,
                )

                if db.session.get(DeviceProvisioningProfile, device.device_id) is not None:
                    if ("room_id" in data and data["room_id"] != device.room_id):
                        raise ConflictError("Provisioned device assignment requires a reviewed replacement workflow")
                    if ("registration_status" in data and
                            data["registration_status"] != device.registration_status):
                        raise ConflictError("Use provisioning activation or credential revocation to change status")
            if (("room_id" in data and data["room_id"] != device.room_id)
                    or ("registration_status" in data
                        and data["registration_status"] != "REGISTERED")):
                require_no_unresolved_emergency(device)
        if "device_code" in data:
            duplicate = (
                db.session.query(RoomDevice.device_id)
                .filter(
                    RoomDevice.device_code == data["device_code"],
                    RoomDevice.device_id != device.device_id,
                )
                .first()
            )
            if duplicate is not None:
                raise ConflictError("Device code already exists")
            device.device_code = data["device_code"]

        if "device_name" in data:
            device.device_name = data["device_name"]

        if "room_id" in data:
            room = _resolve_room(data["room_id"], exclude_device_id=device.device_id)
            device.room_id = room.room_id

        if "registration_status" in data:
            device.registration_status = data["registration_status"]

        db.session.commit()
        return device
    except ServiceError:
        db.session.rollback()
        raise
    except SQLAlchemyError:
        db.session.rollback()
        raise


def deactivate_device(device):
    try:
        device = lock_device_without_unresolved_emergency(device.device_id)
        device.registration_status = "DEACTIVATED"
        db.session.commit()
        return device
    except ServiceError:
        db.session.rollback()
        raise
    except SQLAlchemyError:
        db.session.rollback()
        raise


def _resolve_room(room_id, *, exclude_device_id=None):
    """Validate a room for device assignment.

    The room must exist, be active, and not already have another device
    assigned to it. ``exclude_device_id`` lets a device keep its own room
    during updates.
    """
    room = db.session.get(Room, room_id)
    if room is None:
        raise NotFoundError("Room not found", details={"room_id": room_id})
    if not room.is_active:
        raise ConflictError("Room is inactive")

    existing = (
        db.session.query(RoomDevice.device_id)
        .filter(
            RoomDevice.room_id == room_id,
            RoomDevice.device_id != exclude_device_id,
        )
        .first()
    )
    if existing is not None:
        raise ConflictError("Room already has a device assigned")

    return room

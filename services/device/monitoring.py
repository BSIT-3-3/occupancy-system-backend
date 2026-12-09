from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from database.extensions import db
from database.models.device_status_log import DeviceStatusLog
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.notification.notifications import (
    add_notification,
    build_notification_created_payload,
    publish_notification_created,
)
from realtime.event_names import DEVICE_STATUS_CHANGED
from realtime.publisher import publish_admin_event


def build_device_status_changed_payload(device, status_log):
    """Serialize one persisted device connectivity transition for realtime clients."""

    def utc_isoformat(value):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()

    return {
        "device_id": device.device_id,
        "room_id": device.room_id,
        "room_number": device.room.room_number,
        "previous_status": status_log.previous_status,
        "current_status": status_log.new_status,
        "last_communication_at": utc_isoformat(device.last_communication_at),
        "changed_at": utc_isoformat(status_log.changed_at),
        "reason": status_log.reason,
        "device_status_id": status_log.device_status_id,
    }


def reconcile_offline_devices(timeout_seconds, *, now=None):
    """Mark registered devices offline after their last heartbeat expires."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=timeout_seconds)
    changed = 0
    event_data_list = []
    notification_event_data_list = []
    try:
        stale_device_ids = (
            db.session.query(RoomDevice)
            .filter(
                RoomDevice.current_status == "ONLINE",
                RoomDevice.last_communication_at.is_not(None),
                RoomDevice.last_communication_at <= cutoff,
                RoomDevice.registration_status == "REGISTERED",
            )
            .filter(RoomDevice.room.has(Room.is_active.is_(True)))
            .with_entities(RoomDevice.device_id)
            .all()
        )
        for (device_id,) in stale_device_ids:
            # Recheck staleness as part of the write. A heartbeat that commits
            # after candidate selection updates last_communication_at and makes
            # this conditional update a no-op instead of being overwritten.
            updated = (
                db.session.query(RoomDevice)
                .filter(
                    RoomDevice.device_id == device_id,
                    RoomDevice.current_status == "ONLINE",
                    RoomDevice.last_communication_at.is_not(None),
                    RoomDevice.last_communication_at <= cutoff,
                    RoomDevice.registration_status == "REGISTERED",
                    RoomDevice.room.has(Room.is_active.is_(True)),
                )
                .update(
                    {RoomDevice.current_status: "OFFLINE"},
                    synchronize_session=False,
                )
            )
            if updated != 1:
                continue
            db.session.expire_all()
            device = db.session.get(RoomDevice, device_id)
            status_log = DeviceStatusLog(
                device_id=device.device_id,
                previous_status="ONLINE",
                new_status="OFFLINE",
                changed_at=now,
                reason="HEARTBEAT_TIMEOUT",
            )
            db.session.add(status_log)
            db.session.flush()
            add_log(
                category="EVENT",
                event_type="DEVICE_OFFLINE",
                source_key=f"device_status:{status_log.device_status_id}",
                room_id=device.room_id,
                device_id=device.device_id,
                resource_type="device_status_log",
                resource_id=str(status_log.device_status_id),
                details={"previous_status": "ONLINE", "reason": "HEARTBEAT_TIMEOUT"},
            )
            notification = add_notification(
                notification_type="DEVICE_OFFLINE",
                source_type="device_status_log",
                source_id=status_log.device_status_id,
                room_id=device.room_id,
                message=f"Device {device.device_id} is offline",
            )
            notification_event_data_list.append(
                build_notification_created_payload(notification)
            )
            event_data_list.append(
                build_device_status_changed_payload(device, status_log)
            )
            changed += 1
        db.session.commit()
        for event_data in event_data_list:
            publish_admin_event(DEVICE_STATUS_CHANGED, event_data)
        for notification_event_data in notification_event_data_list:
            publish_notification_created(notification_event_data)
        return changed
    except SQLAlchemyError:
        db.session.rollback()
        raise


def list_device_statuses():
    return (
        db.session.query(RoomDevice)
        .options(joinedload(RoomDevice.room))
        .order_by(RoomDevice.device_id)
        .all()
    )


def get_device_status(device_id):
    return (
        db.session.query(RoomDevice)
        .options(joinedload(RoomDevice.room))
        .filter_by(device_id=device_id)
        .first()
    )


def list_device_status_history(device_id, *, limit=100):
    return (
        db.session.query(DeviceStatusLog)
        .filter_by(device_id=device_id)
        .order_by(
            DeviceStatusLog.changed_at.desc(), DeviceStatusLog.device_status_id.desc()
        )
        .limit(limit)
        .all()
    )


def get_device_summary():
    """Summarize registered devices on active rooms for the dashboard."""
    registered = db.session.query(RoomDevice).filter(
        RoomDevice.registration_status == "REGISTERED"
    )
    eligible = registered.join(RoomDevice.room).filter(
        Room.is_active.is_(True),
    )
    counts = {
        status: eligible.filter(RoomDevice.current_status == status).count()
        for status in ("ONLINE", "OFFLINE", "UNKNOWN")
    }
    return {
        "registered_count": registered.count(),
        "active_count": sum(counts.values()),
        "online_count": counts["ONLINE"],
        "offline_count": counts["OFFLINE"],
        "unknown_count": counts["UNKNOWN"],
    }


def serialize_device_status(device):
    return {
        "device_id": device.device_id,
        "device_code": device.device_code,
        "device_name": device.device_name,
        "registration_status": device.registration_status,
        "current_status": device.current_status,
        "last_communication_at": (
            device.last_communication_at.isoformat()
            if device.last_communication_at
            else None
        ),
        "room": (
            {
                "room_id": device.room.room_id,
                "room_number": device.room.room_number,
                "room_name": device.room.room_name,
                "is_active": device.room.is_active,
            }
            if device.room
            else None
        ),
    }


def serialize_status_history(entry):
    return {
        "device_status_id": entry.device_status_id,
        "device_id": entry.device_id,
        "previous_status": entry.previous_status,
        "new_status": entry.new_status,
        "changed_at": entry.changed_at.isoformat() if entry.changed_at else None,
        "reason": entry.reason,
    }

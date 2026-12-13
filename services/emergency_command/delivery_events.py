"""Payload preparation and best-effort publishing for emergency deliveries."""

import logging
from datetime import UTC, datetime

from sqlalchemy import func

from database.extensions import db
from database.models.emergency_broadcast import EmergencyBroadcastTarget
from realtime.event_names import EMERGENCY_BROADCAST_UPDATED
from realtime.publisher import publish_admin_event

_logger = logging.getLogger(__name__)
def build_delivery_event_payload(
    *,
    target_id,
    broadcast_id,
    room_id,
    device_id,
    previous_status,
    current_status,
    dispatched_at,
    acknowledged_at,
    changed_at=None,
    delivery_progress=None,
):
    """Build a JSON-safe snapshot for one persisted target delivery change."""
    progress = delivery_progress or get_delivery_progress(broadcast_id)
    return {
        "broadcast_id": broadcast_id,
        "target_id": target_id,
        "room_id": room_id,
        "device_id": device_id,
        "previous_status": previous_status,
        "current_status": current_status,
        "dispatched_at": _to_utc_iso(dispatched_at),
        "acknowledged_at": _to_utc_iso(acknowledged_at),
        "changed_at": _to_utc_iso(changed_at or datetime.now(UTC)),
        "delivery_progress": progress,
    }


def get_delivery_progress(broadcast_id):
    counts = dict(
        db.session.query(
            EmergencyBroadcastTarget.delivery_status,
            func.count(EmergencyBroadcastTarget.target_id),
        )
        .filter(EmergencyBroadcastTarget.broadcast_id == broadcast_id)
        .group_by(EmergencyBroadcastTarget.delivery_status)
        .all()
    )
    return {
        "total_targets": sum(counts.values()),
        "pending": counts.get("PENDING", 0),
        "dispatched": counts.get("DISPATCHED", 0),
        "acknowledged": counts.get("ACKNOWLEDGED", 0),
        "failed": counts.get("FAILED", 0),
    }


def publish_delivery_event(event_data):
    """Publish committed emergency delivery state without affecting its owner."""
    try:
        return publish_admin_event(EMERGENCY_BROADCAST_UPDATED, event_data)
    except Exception as error:  # noqa: BLE001 -- event delivery is best effort after commit
        _logger.warning(
            "Emergency broadcast event publishing failed: error=%s",
            type(error).__name__,
        )
        return False


def _to_utc_iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    return value.isoformat().replace("+00:00", "Z")

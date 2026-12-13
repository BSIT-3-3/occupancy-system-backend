"""Small refresh hints. Capture identifiers before commit, emit only afterwards."""

from database.extensions import db
from realtime.event_names import EMERGENCY_LIFECYCLE_UPDATED
from realtime.publisher import publish_admin_event
from services.emergency_command.delivery_events import (
    build_delivery_event_payload,
    publish_delivery_event,
)


def delivery_snapshot(target, previous):
    return build_delivery_event_payload(
        target_id=target.target_id, broadcast_id=target.broadcast_id,
        room_id=target.room_id, device_id=target.recipient_device_id,
        previous_status=previous, current_status=target.delivery_status,
        dispatched_at=target.dispatched_at, acknowledged_at=target.acknowledged_at,
    )


def lifecycle_hint(broadcast_id, change, target_ids=()):
    return {"broadcast_id": broadcast_id, "change": change, "target_ids": list(target_ids)}


def commit_events(hints, deliveries=()):
    db.session.commit()
    for data in deliveries:
        publish_delivery_event(data)
    for data in hints:
        publish_admin_event(EMERGENCY_LIFECYCLE_UPDATED, data)


def commit_target(target, change, *, previous_delivery=None):
    deliveries = []
    if previous_delivery is not None and previous_delivery != target.delivery_status:
        deliveries.append(delivery_snapshot(target, previous_delivery))
    commit_events([lifecycle_hint(target.broadcast_id, change, [target.target_id])], deliveries)

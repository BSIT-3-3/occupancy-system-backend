from datetime import UTC, datetime

from flask import current_app

from database.extensions import db
from database.models.assistance_request import AssistanceRequest
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
)
from services.device.monitoring import get_device_summary
from services.room.room import list_rooms


def get_dashboard_summary():
    rooms = list_rooms()
    active_rooms = [room for room in rooms if room.is_active]
    available = sum(room.occupancy_status == "AVAILABLE" for room in active_rooms)
    occupied = sum(room.occupancy_status == "OCCUPIED" for room in active_rooms)

    pending_assistance = (
        db.session.query(AssistanceRequest).filter_by(status="PENDING", deleted_at=None).count()
    )
    acknowledged_assistance = (
        db.session.query(AssistanceRequest).filter_by(status="ACKNOWLEDGED", deleted_at=None).count()
    )

    in_delivery = EmergencyBroadcast.query.filter(
        EmergencyBroadcast.targets.any(
            EmergencyBroadcastTarget.delivery_status.in_(("PENDING", "DISPATCHED"))
        )
    )
    broadcasts = (
        in_delivery.order_by(
            EmergencyBroadcast.created_at.desc(), EmergencyBroadcast.broadcast_id.desc()
        )
        .limit(10)
        .all()
    )

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "heartbeat_timeout_seconds": current_app.config[
            "DEVICE_HEARTBEAT_TIMEOUT_SECONDS"
        ],
        "rooms": [room.to_dict() for room in rooms],
        "room_counts": {
            "total_count": len(rooms),
            "active_count": len(active_rooms),
            "available_count": available,
            "occupied_count": occupied,
            "unknown_count": len(active_rooms) - available - occupied,
            "inactive_count": len(rooms) - len(active_rooms),
        },
        "assistance_counts": {
            "pending_count": pending_assistance,
            "acknowledged_count": acknowledged_assistance,
            "active_count": pending_assistance + acknowledged_assistance,
        },
        "active_emergency_count": in_delivery.count(),
        "emergency_alerts": [
            {
                "broadcast_id": broadcast.broadcast_id,
                "message_text": broadcast.message_text,
                "created_at": broadcast.created_at.isoformat(),
                "targets": [
                    {
                        "room_id": target.room_id,
                        "delivery_status": target.delivery_status,
                    }
                    for target in broadcast.targets
                ],
            }
            for broadcast in broadcasts
        ],
        "device_counts": get_device_summary(),
    }

from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from database.models.assistance_request import AssistanceRequest
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
)
from database.models.room import Room
from database.models.room_device import RoomDevice


def test_dashboard_summary_uses_current_database_state(
    app, client, unauthenticated_client
):
    assert unauthenticated_client.get("/api/dashboard/summary").status_code == 401

    empty = client.get("/api/dashboard/summary")
    assert empty.status_code == 200
    assert empty.json["rooms"] == []
    assert empty.json["emergency_alerts"] == []
    assert empty.json["room_counts"]["total_count"] == 0
    assert empty.json["heartbeat_timeout_seconds"] == app.config[
        "DEVICE_HEARTBEAT_TIMEOUT_SECONDS"
    ]

    with app.app_context():
        available = Room(room_number="101", room_name="Room 101")
        occupied = Room(
            room_number="102", room_name="Room 102", occupancy_status="OCCUPIED"
        )
        inactive = Room(room_number="103", room_name="Room 103", is_active=False)
        db.session.add_all((available, occupied, inactive))
        db.session.flush()
        device = RoomDevice(
            device_id="DEV101",
            room_id=available.room_id,
            device_code="CODE101",
            registration_status="REGISTERED",
            current_status="ONLINE",
            last_communication_at=datetime.now(UTC).replace(tzinfo=None),
        )
        emergency_device = RoomDevice(
            device_id="DEV102", room_id=occupied.room_id,
            device_code="CODE102", registration_status="REGISTERED",
        )
        db.session.add_all((device, emergency_device))
        db.session.flush()
        db.session.add(
            AssistanceRequest(
                room_id=available.room_id, device_id=device.device_id, status="PENDING"
            )
        )
        broadcast = EmergencyBroadcast(
            message_text="Evacuate", created_by=app.config["TEST_ADMIN_ID"],
            schedule_state="ACTIVE",
        )
        broadcast.targets.append(
            EmergencyBroadcastTarget(
                room_id=occupied.room_id, recipient_device_id=emergency_device.device_id,
                reservation_state="UNRESOLVED", delivery_status="PENDING"
            )
        )
        db.session.add(broadcast)
        db.session.commit()
        available_id = available.room_id
        broadcast_id = broadcast.broadcast_id

    response = client.get("/api/dashboard/summary")
    assert response.status_code == 200
    body = response.json
    assert body["room_counts"] == {
        "total_count": 3,
        "active_count": 2,
        "available_count": 1,
        "occupied_count": 1,
        "unknown_count": 0,
        "inactive_count": 1,
    }
    assert body["assistance_counts"]["active_count"] == 1
    assert body["active_emergency_count"] == 1
    assert body["emergency_alerts"][0]["message_text"] == "Evacuate"
    assert body["device_counts"]["registered_count"] == 2
    assert body["heartbeat_timeout_seconds"] == app.config[
        "DEVICE_HEARTBEAT_TIMEOUT_SECONDS"
    ]
    assert body["generated_at"].endswith("+00:00")
    assert (
        next(room for room in body["rooms"] if room["room_id"] == available_id)[
            "device"
        ]["device_id"]
        == "DEV101"
    )
    assert next(room for room in body["rooms"] if room["room_id"] == available_id)[
        "device"
    ]["last_communication_at"].endswith("+00:00")

    with app.app_context():
        db.session.get(Room, available_id).occupancy_status = "OCCUPIED"
        db.session.get(EmergencyBroadcast, broadcast_id).targets[
            0
        ].delivery_status = "ACKNOWLEDGED"
        db.session.commit()

    refreshed = client.get("/api/dashboard/summary").json
    assert refreshed["room_counts"]["occupied_count"] == 2
    assert refreshed["active_emergency_count"] == 0
    assert refreshed["emergency_alerts"] == []


def test_dashboard_returns_safe_error_when_query_fails(client, monkeypatch):
    import api.dashboard.routes as dashboard_routes

    def fail():
        raise SQLAlchemyError("database unavailable")

    monkeypatch.setattr(dashboard_routes, "get_dashboard_summary", fail)
    response = client.get("/api/dashboard/summary")
    assert response.status_code == 500
    assert response.json == {"error": "Database operation failed"}

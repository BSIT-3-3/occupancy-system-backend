from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
)
from database.models.notification import Notification
from database.models.room import Room


def _create_room(client, number):
    response = client.post(
        "/rooms", json={"room_number": number, "room_name": f"Room {number}"}
    )
    assert response.status_code == 201
    return response.json["room_id"]


def test_permanent_delete_removes_only_empty_room_and_updates_dashboard(client, app):
    room_id = _create_room(client, "DEL-EMPTY")
    before = client.get("/api/dashboard/summary").json["room_counts"]["total_count"]

    response = client.delete(f"/rooms/{room_id}/permanent")

    assert response.status_code == 200, response.json
    assert response.json == {"message": "Room permanently deleted", "room_id": room_id}
    assert client.get(f"/rooms/{room_id}").status_code == 404
    assert client.get("/api/dashboard/summary").json["room_counts"]["total_count"] == before - 1
    assert client.delete(f"/rooms/{room_id}/permanent").status_code == 404
    with app.app_context():
        audit = db.session.query(ActivityLog).filter_by(
            event_type="ROOM_PERMANENTLY_DELETED", resource_id=str(room_id)
        ).one()
        assert audit.category == "AUDIT"
        assert audit.actor_id == str(app.config["TEST_ADMIN_ID"])
        assert db.session.query(ActivityLog).filter_by(
            event_type="CREATE_ROOM", resource_id=str(room_id)
        ).count() == 1


def test_permanent_delete_requires_admin(unauthenticated_client):
    assert unauthenticated_client.delete("/rooms/1/permanent").status_code == 401
    assert unauthenticated_client.delete("/api/rooms/1/permanent").status_code == 401


def test_permanent_delete_rejects_assigned_device_and_preserves_room(client, app):
    room_id = _create_room(client, "DEL-DEVICE")
    device = client.post("/devices", json={
        "device_id": "DEL-DEVICE", "device_code": "DEL-CODE", "room_id": room_id,
    })
    assert device.status_code == 201

    response = client.delete(f"/rooms/{room_id}/permanent")

    assert response.status_code == 409
    assert "assigned device" in response.json["error"]
    with app.app_context():
        assert db.session.get(Room, room_id) is not None


def test_permanent_delete_rejects_notification_and_activity_history(client, app):
    notification_room = _create_room(client, "DEL-NOTIFY")
    audit_room = _create_room(client, "DEL-AUDIT")
    with app.app_context():
        db.session.add(Notification(
            notification_type="DEVICE_OFFLINE", source_type="test", source_id=1,
            room_id=notification_room, message="Historical notice",
        ))
        db.session.add(ActivityLog(
            category="EVENT", event_type="ROOM_ACTIVITY", room_id=audit_room,
            details={},
        ))
        db.session.commit()

    assert client.delete(f"/rooms/{notification_room}/permanent").status_code == 409
    assert client.delete(f"/rooms/{audit_room}/permanent").status_code == 409
    with app.app_context():
        assert db.session.get(Room, notification_room) is not None
        assert db.session.get(Room, audit_room) is not None


def test_permanent_delete_rejects_emergency_history(client, app):
    room_id = _create_room(client, "DEL-EMERGENCY")
    with app.app_context():
        broadcast = EmergencyBroadcast(
            message_text="Historical test alert", created_by=app.config["TEST_ADMIN_ID"],
            schedule_state="CLOSED",
        )
        db.session.add(broadcast)
        db.session.flush()
        db.session.add(EmergencyBroadcastTarget(
            broadcast_id=broadcast.broadcast_id, room_id=room_id,
            delivery_status="PENDING",
        ))
        db.session.commit()

    response = client.delete(f"/api/rooms/{room_id}/permanent")
    assert response.status_code == 409
    assert "emergency records" in response.json["error"]
    with app.app_context():
        assert db.session.get(Room, room_id) is not None

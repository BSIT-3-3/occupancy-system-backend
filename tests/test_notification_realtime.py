from datetime import UTC, datetime, timedelta

from flask_jwt_extended import create_access_token
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db, socketio
from database.models.notification import Notification
from database.models.room_device import RoomDevice
from database.models.user_session import UserSession
from realtime.event_names import (
    ASSISTANCE_CREATED,
    DEVICE_STATUS_CHANGED,
    NOTIFICATION_CREATED,
    OCCUPANCY_CHANGED,
)
from services.device.monitoring import reconcile_offline_devices
from services.emergency_notification.broadcast import create_broadcast, record_failure


def _admin_socket(app, client):
    token = client.environ_base["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
    socket_client = socketio.test_client(app, auth={"access_token": token})
    assert socket_client.is_connected()
    return socket_client


def _notification_events(socket_client):
    return [
        item for item in socket_client.get_received()
        if item["name"] == NOTIFICATION_CREATED
    ]


def _assert_notification_payload(app, event, expected_type):
    envelope = event["args"][0]
    assert envelope["event_id"]
    assert envelope["schema_version"] == 1
    assert datetime.fromisoformat(envelope["timestamp"]).utcoffset() == timedelta(0)
    data = envelope["data"]
    assert set(data) == {
        "notification_id",
        "notification_type",
        "room_id",
        "message",
        "created_at",
        "source_type",
        "source_id",
    }
    assert data["notification_type"] == expected_type
    assert data["notification_id"] > 0
    assert data["source_id"] > 0
    assert datetime.fromisoformat(data["created_at"]).utcoffset() == timedelta(0)
    with app.app_context():
        notification = db.session.get(Notification, data["notification_id"])
        assert notification is not None
        assert notification.notification_type == data["notification_type"]
        assert notification.source_type == data["source_type"]
        assert notification.source_id == data["source_id"]
        assert notification.room_id == data["room_id"]
        assert notification.message == data["message"]
    return data


def test_occupancy_and_notification_events_are_delivered_after_commit(
    app, client, unauthenticated_client, occupancy_data
):
    socket_client = _admin_socket(app, client)
    response = unauthenticated_client.post(
        "/api/occupancy/events",
        json={
            "room_id": occupancy_data["room_id"],
            "device_id": occupancy_data["device_id"],
            "event_type": "MOTION_DETECTED",
            "occupancy_status": "OCCUPIED",
        },
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )

    assert response.status_code == 201
    received = socket_client.get_received()
    assert OCCUPANCY_CHANGED in [item["name"] for item in received]
    notification_event = next(item for item in received if item["name"] == NOTIFICATION_CREATED)
    data = _assert_notification_payload(app, notification_event, "OCCUPANCY_CHANGED")
    assert data["room_id"] == occupancy_data["room_id"]
    socket_client.disconnect()


def test_assistance_notification_event_is_sent_to_authorized_admin(
    app, client, unauthenticated_client, occupancy_data
):
    socket_client = _admin_socket(app, client)
    response = unauthenticated_client.post(
        "/assistance-requests",
        json={
            "room_id": occupancy_data["room_id"],
            "device_id": occupancy_data["device_id"],
            "remarks": "Please assist",
        },
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )

    assert response.status_code == 201
    received = socket_client.get_received()
    assert ASSISTANCE_CREATED in [item["name"] for item in received]
    notification_event = next(item for item in received if item["name"] == NOTIFICATION_CREATED)
    _assert_notification_payload(app, notification_event, "ASSISTANCE_REQUESTED")
    socket_client.disconnect()


def test_device_connectivity_notifications_publish_for_actual_transitions(
    app, client, unauthenticated_client, occupancy_data
):
    socket_client = _admin_socket(app, client)
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    response = unauthenticated_client.post(
        "/api/device-monitoring/heartbeat",
        json={"device_id": occupancy_data["device_id"]},
        headers=headers,
    )
    assert response.status_code == 200
    received = socket_client.get_received()
    assert DEVICE_STATUS_CHANGED in [item["name"] for item in received]
    notification_event = next(item for item in received if item["name"] == NOTIFICATION_CREATED)
    _assert_notification_payload(app, notification_event, "DEVICE_ONLINE")

    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.last_communication_at = datetime.now(UTC) - timedelta(minutes=10)
        db.session.commit()
        assert reconcile_offline_devices(120) == 1
    received = socket_client.get_received()
    assert DEVICE_STATUS_CHANGED in [item["name"] for item in received]
    notification_event = next(item for item in received if item["name"] == NOTIFICATION_CREATED)
    _assert_notification_payload(app, notification_event, "DEVICE_OFFLINE")
    socket_client.disconnect()


def test_emergency_notifications_publish_after_their_commits(app, client, occupancy_data):
    socket_client = _admin_socket(app, client)
    with app.app_context():
        broadcast = create_broadcast(
            message_text="Evacuate",
            target_room_ids=[occupancy_data["room_id"]],
            created_by=app.config["TEST_ADMIN_ID"],
        )
        created_event = _notification_events(socket_client)[0]
        _assert_notification_payload(app, created_event, "EMERGENCY_BROADCAST")
        target = record_failure(
            broadcast_id=broadcast.broadcast_id,
            room_id=occupancy_data["room_id"],
            reason="Radio unavailable",
        )
        assert target.delivery_status == "FAILED"

    failure_event = _notification_events(socket_client)[0]
    _assert_notification_payload(app, failure_event, "GATEWAY_COMMAND_FAILED")
    socket_client.disconnect()


def test_repeated_unchanged_operation_does_not_duplicate_notification_event(
    app, client, unauthenticated_client, occupancy_data
):
    socket_client = _admin_socket(app, client)
    payload = {
        "room_id": occupancy_data["room_id"],
        "device_id": occupancy_data["device_id"],
        "event_type": "MOTION_DETECTED",
        "occupancy_status": "OCCUPIED",
    }
    headers = {"X-Device-Key": occupancy_data["device_key"]}
    assert unauthenticated_client.post("/api/occupancy/events", json=payload, headers=headers).status_code == 201
    assert len(_notification_events(socket_client)) == 1
    assert unauthenticated_client.post("/api/occupancy/events", json=payload, headers=headers).status_code == 201
    assert _notification_events(socket_client) == []
    with app.app_context():
        assert db.session.query(Notification).filter_by(notification_type="OCCUPANCY_CHANGED").count() == 1
    socket_client.disconnect()


def test_failed_commit_emits_no_notification_and_publish_failure_is_isolated(
    app, client, unauthenticated_client, occupancy_data, monkeypatch
):
    from api.assistance import routes as assistance_routes

    socket_client = _admin_socket(app, client)
    monkeypatch.setattr(db.session, "commit", lambda: (_ for _ in ()).throw(SQLAlchemyError("failed commit")))
    response = unauthenticated_client.post(
        "/assistance-requests",
        json={"room_id": occupancy_data["room_id"], "device_id": occupancy_data["device_id"]},
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )
    assert response.status_code == 500
    assert _notification_events(socket_client) == []
    monkeypatch.undo()

    from services.notification import notifications

    monkeypatch.setattr(notifications, "publish_admin_event", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("publish failure")))
    monkeypatch.setattr(assistance_routes, "publish_admin_event", lambda *_args, **_kwargs: None)
    response = unauthenticated_client.post(
        "/assistance-requests",
        json={"room_id": occupancy_data["room_id"], "device_id": occupancy_data["device_id"]},
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )
    assert response.status_code == 201
    with app.app_context():
        assert db.session.query(Notification).filter_by(notification_type="ASSISTANCE_REQUESTED").count() == 1
    socket_client.disconnect()

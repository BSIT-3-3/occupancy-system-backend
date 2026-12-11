from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db, socketio
from database.models.emergency_broadcast import EmergencyBroadcastTarget
from realtime.event_names import EMERGENCY_BROADCAST_UPDATED, NOTIFICATION_CREATED
from services.emergency_notification.broadcast import (
    create_broadcast,
    record_acknowledgment,
    record_dispatch,
    record_failure,
)


def _admin_socket(app, client):
    token = client.environ_base["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
    socket_client = socketio.test_client(app, auth={"access_token": token})
    assert socket_client.is_connected()
    return socket_client


def _events(socket_client):
    return [
        item
        for item in socket_client.get_received()
        if item["name"] == EMERGENCY_BROADCAST_UPDATED
    ]


def _assert_delivery_event(app, event, *, broadcast_id, room_id, previous, current):
    envelope = event["args"][0]
    assert envelope["event_id"]
    assert envelope["schema_version"] == 1
    assert datetime.fromisoformat(envelope["timestamp"].replace("Z", "+00:00")).utcoffset() == timedelta(0)
    data = envelope["data"]
    assert set(data) == {
        "broadcast_id",
        "target_id",
        "room_id",
        "device_id",
        "previous_status",
        "current_status",
        "dispatched_at",
        "acknowledged_at",
        "changed_at",
        "delivery_progress",
    }
    assert data["broadcast_id"] == broadcast_id
    assert data["room_id"] == room_id
    assert data["target_id"] > 0
    assert data["previous_status"] == previous
    assert data["current_status"] == current
    assert data["changed_at"]
    assert data["delivery_progress"]["total_targets"] == 1
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, data["target_id"])
        assert target.broadcast_id == broadcast_id
        assert target.delivery_status == current
    return data


def _create(client, room_id):
    response = client.post(
        "/api/admin/emergency-broadcasts",
        json={
            "message_text": "Evacuate now",
            "confirmed": True,
            "target_room_ids": [room_id],
        },
    )
    assert response.status_code == 201
    return response.json["broadcast_id"]


def test_create_dispatch_and_acknowledgment_publish_only_transitions(
    app, client, occupancy_data
):
    admin_socket = _admin_socket(app, client)
    try:
        broadcast_id = _create(client, occupancy_data["room_id"])
        received = admin_socket.get_received()
        assert NOTIFICATION_CREATED in [item["name"] for item in received]
        created_event = next(item for item in received if item["name"] == EMERGENCY_BROADCAST_UPDATED)
        _assert_delivery_event(
            app,
            created_event,
            broadcast_id=broadcast_id,
            room_id=occupancy_data["room_id"],
            previous=None,
            current="PENDING",
        )

        headers = {"X-Device-Key": occupancy_data["device_key"]}
        dispatch = client.post(
            f"/api/gateway/devices/{occupancy_data['device_id']}/emergency-broadcasts/{broadcast_id}/dispatch",
            headers=headers,
        )
        assert dispatch.status_code == 200
        assert dispatch.json["delivery_status"] == "DISPATCHED"
        dispatch_events = _events(admin_socket)
        assert len(dispatch_events) == 1
        _assert_delivery_event(
            app,
            dispatch_events[0],
            broadcast_id=broadcast_id,
            room_id=occupancy_data["room_id"],
            previous="PENDING",
            current="DISPATCHED",
        )

        repeated_dispatch = client.post(
            f"/api/gateway/devices/{occupancy_data['device_id']}/emergency-broadcasts/{broadcast_id}/dispatch",
            headers=headers,
        )
        assert repeated_dispatch.status_code == 200
        assert _events(admin_socket) == []

        acknowledgment = client.post(
            f"/api/gateway/emergency-broadcasts/{broadcast_id}/acknowledgments",
            json={"device_id": occupancy_data["device_id"]},
            headers=headers,
        )
        assert acknowledgment.status_code == 200
        assert acknowledgment.json["delivery_status"] == "ACKNOWLEDGED"
        ack_events = _events(admin_socket)
        assert len(ack_events) == 1
        _assert_delivery_event(
            app,
            ack_events[0],
            broadcast_id=broadcast_id,
            room_id=occupancy_data["room_id"],
            previous="DISPATCHED",
            current="ACKNOWLEDGED",
        )

        repeated_ack = client.post(
            f"/api/gateway/emergency-broadcasts/{broadcast_id}/acknowledgments",
            json={"device_id": occupancy_data["device_id"]},
            headers=headers,
        )
        assert repeated_ack.status_code == 200
        assert _events(admin_socket) == []
    finally:
        admin_socket.disconnect()


def test_failure_transition_publishes_with_existing_failure_notification(
    app, client, occupancy_data
):
    admin_socket = _admin_socket(app, client)
    try:
        broadcast_id = _create(client, occupancy_data["room_id"])
        admin_socket.get_received()
        with app.app_context():
            target = record_failure(
                broadcast_id=broadcast_id,
                room_id=occupancy_data["room_id"],
                reason="Radio unavailable",
                device_id=occupancy_data["device_id"],
            )
            assert target.delivery_status == "FAILED"
        received = admin_socket.get_received()
        assert NOTIFICATION_CREATED in [item["name"] for item in received]
        events = [item for item in received if item["name"] == EMERGENCY_BROADCAST_UPDATED]
        assert len(events) == 1
        _assert_delivery_event(
            app,
            events[0],
            broadcast_id=broadcast_id,
            room_id=occupancy_data["room_id"],
            previous="PENDING",
            current="FAILED",
        )

        with app.app_context():
            record_failure(
                broadcast_id=broadcast_id,
                room_id=occupancy_data["room_id"],
                reason="Repeated report",
                device_id=occupancy_data["device_id"],
            )
        assert _events(admin_socket) == []
    finally:
        admin_socket.disconnect()


def test_failed_transition_commit_emits_no_event(app, client, occupancy_data, monkeypatch):
    admin_socket = _admin_socket(app, client)
    broadcast_id = _create(client, occupancy_data["room_id"])
    admin_socket.get_received()
    try:
        with app.app_context():
            def fail_commit():
                raise SQLAlchemyError("simulated emergency transition commit failure")

            monkeypatch.setattr(db.session, "commit", fail_commit)
            try:
                record_dispatch(
                    broadcast_id=broadcast_id,
                    room_id=occupancy_data["room_id"],
                    device_id=occupancy_data["device_id"],
                )
            except SQLAlchemyError:
                pass
            else:
                raise AssertionError("Expected the simulated commit failure")
            assert _events(admin_socket) == []
            db.session.rollback()
        with app.app_context():
            target = db.session.query(EmergencyBroadcastTarget).one()
            assert target.delivery_status == "PENDING"
    finally:
        admin_socket.disconnect()


def test_broadcast_creation_commit_failure_emits_no_events(
    app, client, occupancy_data, monkeypatch
):
    admin_socket = _admin_socket(app, client)

    def fail_commit():
        raise SQLAlchemyError("simulated broadcast creation commit failure")

    monkeypatch.setattr(db.session, "commit", fail_commit)
    response = client.post(
        "/api/admin/emergency-broadcasts",
        json={
            "message_text": "Evacuate now",
            "confirmed": True,
            "target_room_ids": [occupancy_data["room_id"]],
        },
    )
    assert response.status_code == 500
    assert admin_socket.get_received() == []
    monkeypatch.undo()
    with app.app_context():
        assert db.session.query(EmergencyBroadcastTarget).count() == 0
    admin_socket.disconnect()


def test_publisher_failure_does_not_invalidate_committed_broadcast(
    app, occupancy_data, monkeypatch
):
    import services.emergency_notification.events as event_service

    monkeypatch.setattr(
        event_service,
        "publish_admin_event",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("simulated publish failure")),
    )
    with app.app_context():
        broadcast = create_broadcast(
            message_text="Evacuate now",
            target_room_ids=[occupancy_data["room_id"]],
            created_by=app.config["TEST_ADMIN_ID"],
        )
        assert broadcast.broadcast_id > 0
        target = db.session.query(EmergencyBroadcastTarget).one()
        assert target.delivery_status == "PENDING"

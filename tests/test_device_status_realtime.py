from datetime import UTC, datetime, timedelta

from flask_jwt_extended import create_access_token
import pytest
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db, socketio
from database.models.device_status_log import DeviceStatusLog
from database.models.room_device import RoomDevice
from database.models.user_session import UserSession
from realtime.event_names import DEVICE_STATUS_CHANGED, OCCUPANCY_CHANGED


def _admin_socket(app):
    with app.app_context():
        session = UserSession(
            user_id=app.config["TEST_ADMIN_ID"],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        db.session.add(session)
        db.session.flush()
        token = create_access_token(
            identity=str(app.config["TEST_ADMIN_ID"]),
            additional_claims={"sid": session.session_id},
        )
        db.session.commit()
    return socketio.test_client(app, auth={"access_token": token})


def _device_event(client):
    received = client.get_received()
    events = [item for item in received if item["name"] == DEVICE_STATUS_CHANGED]
    assert len(events) == 1
    return events[0]["args"][0]


def _assert_event_data(data, *, device_id, previous, current, reason, room_id):
    assert set(data) == {
        "device_id",
        "room_id",
        "room_number",
        "previous_status",
        "current_status",
        "last_communication_at",
        "changed_at",
        "reason",
        "device_status_id",
    }
    assert data["device_id"] == device_id
    assert data["room_id"] == room_id
    assert data["previous_status"] == previous
    assert data["current_status"] == current
    assert data["reason"] == reason
    assert data["device_status_id"]
    assert datetime.fromisoformat(data["last_communication_at"]).tzinfo is not None
    assert datetime.fromisoformat(data["changed_at"]).tzinfo is not None


def test_first_heartbeat_publishes_unknown_to_online_and_repeated_heartbeat_is_silent(
    app, unauthenticated_client, occupancy_data
):
    admin_socket = _admin_socket(app)
    try:
        response = unauthenticated_client.post(
            "/api/device-monitoring/heartbeat",
            json={"device_id": occupancy_data["device_id"]},
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert response.status_code == 200
        event = _device_event(admin_socket)
        data = event["data"]
        _assert_event_data(
            data,
            device_id=occupancy_data["device_id"],
            previous="UNKNOWN",
            current="ONLINE",
            reason="HEARTBEAT",
            room_id=occupancy_data["room_id"],
        )
        with app.app_context():
            history = db.session.get(DeviceStatusLog, data["device_status_id"])
            room = db.session.get(RoomDevice, occupancy_data["device_id"]).room
            assert history is not None
            assert data["room_number"] == room.room_number

        repeated = unauthenticated_client.post(
            "/api/device-monitoring/heartbeat",
            json={"device_id": occupancy_data["device_id"]},
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert repeated.status_code == 200
        assert admin_socket.get_received() == []
    finally:
        admin_socket.disconnect()


def test_offline_heartbeat_publishes_offline_to_online(
    app, unauthenticated_client, occupancy_data
):
    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.current_status = "OFFLINE"
        db.session.commit()
        room_id = device.room_id
    admin_socket = _admin_socket(app)
    try:
        response = unauthenticated_client.post(
            "/api/device-monitoring/heartbeat",
            json={"device_id": occupancy_data["device_id"]},
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert response.status_code == 200
        _assert_event_data(
            _device_event(admin_socket)["data"],
            device_id=occupancy_data["device_id"],
            previous="OFFLINE",
            current="ONLINE",
            reason="HEARTBEAT",
            room_id=room_id,
        )
    finally:
        admin_socket.disconnect()


def test_reconciliation_publishes_online_to_offline_once(app, occupancy_data):
    from services.device.monitoring import reconcile_offline_devices

    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.current_status = "ONLINE"
        device.last_communication_at = datetime.now(UTC) - timedelta(seconds=300)
        db.session.commit()
        room_id = device.room_id
    admin_socket = _admin_socket(app)
    try:
        now = datetime.now(UTC)
        assert reconcile_offline_devices(120, now=now) == 1
        event = _device_event(admin_socket)
        _assert_event_data(
            event["data"],
            device_id=occupancy_data["device_id"],
            previous="ONLINE",
            current="OFFLINE",
            reason="HEARTBEAT_TIMEOUT",
            room_id=room_id,
        )
        assert reconcile_offline_devices(120, now=now + timedelta(seconds=1)) == 0
        assert admin_socket.get_received() == []
    finally:
        admin_socket.disconnect()


def test_reconciliation_commit_failure_does_not_publish_or_persist_transition(
    app, occupancy_data, monkeypatch
):
    import services.device.monitoring as monitoring_service

    with app.app_context():
        device = db.session.get(RoomDevice, occupancy_data["device_id"])
        device.current_status = "ONLINE"
        device.last_communication_at = datetime.now(UTC) - timedelta(seconds=300)
        db.session.commit()
    admin_socket = _admin_socket(app)

    def fail_commit():
        raise SQLAlchemyError("simulated reconciliation commit failure")

    monkeypatch.setattr(monitoring_service.db.session, "commit", fail_commit)
    try:
        with pytest.raises(SQLAlchemyError):
            monitoring_service.reconcile_offline_devices(120)
        assert admin_socket.get_received() == []
        with app.app_context():
            device = db.session.get(RoomDevice, occupancy_data["device_id"])
            assert device.current_status == "ONLINE"
            assert db.session.query(DeviceStatusLog).filter_by(
                device_id=device.device_id
            ).count() == 0
    finally:
        admin_socket.disconnect()


def test_gateway_message_publishes_connectivity_and_occupancy_events(
    app, unauthenticated_client, occupancy_data
):
    admin_socket = _admin_socket(app)
    try:
        response = unauthenticated_client.post(
            "/api/gateway/messages",
            json={
                "gateway_id": "GW-REALTIME",
                "device_id": occupancy_data["device_id"],
                "event_type": "MOTION_DETECTED",
                "occupancy_status": "OCCUPIED",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert response.status_code == 201
        events = admin_socket.get_received()
        names = [item["name"] for item in events]
        assert DEVICE_STATUS_CHANGED in names
        assert OCCUPANCY_CHANGED in names
        device_event = next(item for item in events if item["name"] == DEVICE_STATUS_CHANGED)
        _assert_event_data(
            device_event["args"][0]["data"],
            device_id=occupancy_data["device_id"],
            previous="UNKNOWN",
            current="ONLINE",
            reason="GATEWAY_MESSAGE",
            room_id=occupancy_data["room_id"],
        )
    finally:
        admin_socket.disconnect()


def test_gateway_message_commit_failure_publishes_neither_event(
    app, unauthenticated_client, occupancy_data, monkeypatch
):
    import services.gateway.messages as gateway_message_service

    admin_socket = _admin_socket(app)

    def fail_commit():
        raise SQLAlchemyError("simulated gateway commit failure")

    monkeypatch.setattr(gateway_message_service.db.session, "commit", fail_commit)
    try:
        response = unauthenticated_client.post(
            "/api/gateway/messages",
            json={
                "gateway_id": "GW-REALTIME-FAIL",
                "device_id": occupancy_data["device_id"],
                "event_type": "MOTION_DETECTED",
                "occupancy_status": "OCCUPIED",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert response.status_code == 500
        assert admin_socket.get_received() == []
        with app.app_context():
            device = db.session.get(RoomDevice, occupancy_data["device_id"])
            assert device.current_status == "UNKNOWN"
            assert db.session.query(DeviceStatusLog).filter_by(
                device_id=device.device_id
            ).count() == 0
    finally:
        admin_socket.disconnect()


def test_invalid_device_key_does_not_publish_connectivity_event(
    app, unauthenticated_client, occupancy_data
):
    admin_socket = _admin_socket(app)
    try:
        response = unauthenticated_client.post(
            "/api/device-monitoring/heartbeat",
            json={"device_id": occupancy_data["device_id"]},
            headers={"X-Device-Key": "invalid-test-key"},
        )
        assert response.status_code == 401
        assert admin_socket.get_received() == []
    finally:
        admin_socket.disconnect()


def test_heartbeat_commit_failure_does_not_publish_event(
    app, unauthenticated_client, occupancy_data, monkeypatch
):
    import services.device.heartbeat as heartbeat_service

    admin_socket = _admin_socket(app)

    def fail_commit():
        raise SQLAlchemyError("simulated commit failure")

    monkeypatch.setattr(heartbeat_service.db.session, "commit", fail_commit)
    try:
        response = unauthenticated_client.post(
            "/api/device-monitoring/heartbeat",
            json={"device_id": occupancy_data["device_id"]},
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert response.status_code == 500
        assert admin_socket.get_received() == []
        with app.app_context():
            device = db.session.get(RoomDevice, occupancy_data["device_id"])
            assert device.current_status == "UNKNOWN"
            assert db.session.query(DeviceStatusLog).filter_by(
                device_id=device.device_id
            ).count() == 0
    finally:
        admin_socket.disconnect()


def test_publisher_failure_does_not_fail_committed_heartbeat(
    app, unauthenticated_client, occupancy_data, monkeypatch
):
    def fail_emit(*_args, **_kwargs):
        raise RuntimeError("simulated transport failure")

    admin_socket = _admin_socket(app)
    monkeypatch.setattr(socketio, "emit", fail_emit)
    try:
        response = unauthenticated_client.post(
            "/api/device-monitoring/heartbeat",
            json={"device_id": occupancy_data["device_id"]},
            headers={"X-Device-Key": occupancy_data["device_key"]},
        )
        assert response.status_code == 200
        with app.app_context():
            assert db.session.get(
                RoomDevice, occupancy_data["device_id"]
            ).current_status == "ONLINE"
            assert db.session.query(DeviceStatusLog).filter_by(
                device_id=occupancy_data["device_id"]
            ).count() == 1
    finally:
        admin_socket.disconnect()

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db, socketio
from database.models.occupancy_event import OccupancyEvent
from database.models.room import Room
from realtime.event_names import DEVICE_STATUS_CHANGED, OCCUPANCY_CHANGED
from services.security.device_auth import hash_device_key


def _connect_admin(app, client):
    token = client.environ_base["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
    socket_client = socketio.test_client(app, auth={"access_token": token})
    assert socket_client.is_connected()
    return socket_client


def _post_direct(client, occupancy_data, status):
    return client.post(
        "/api/occupancy/events",
        json={
            "room_id": occupancy_data["room_id"],
            "device_id": occupancy_data["device_id"],
            "event_type": "MOTION_DETECTED",
            "occupancy_status": status,
        },
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )


def _gateway_message(client, occupancy_data, status, timestamp=None):
    timestamp = timestamp or datetime.now(UTC)
    return client.post(
        "/api/gateway/messages",
        json={
            "gateway_id": "GW-REALTIME-TEST",
            "device_id": occupancy_data["device_id"],
            "event_type": "MOTION_DETECTED",
            "occupancy_status": status,
            "timestamp": timestamp.isoformat(),
        },
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )


def _submit(source, client, occupancy_data, status, timestamp=None):
    if source == "direct":
        return _post_direct(client, occupancy_data, status)
    return _gateway_message(client, occupancy_data, status, timestamp)


def _assert_occupancy_event(
    socket_client, occupancy_data, previous, current, expected_event_id
):
    received = socket_client.get_received()
    occupancy_events = [item for item in received if item["name"] == OCCUPANCY_CHANGED]
    device_events = [item for item in received if item["name"] == DEVICE_STATUS_CHANGED]
    assert len(occupancy_events) == 1
    assert len(device_events) <= 1
    if device_events:
        status_data = device_events[0]["args"][0]["data"]
        assert status_data["device_id"] == occupancy_data["device_id"]
        assert status_data["previous_status"] == "UNKNOWN"
        assert status_data["current_status"] == "ONLINE"
        assert status_data["reason"] == "GATEWAY_MESSAGE"
    payload = occupancy_events[0]["args"][0]
    assert payload["schema_version"] == 1
    assert payload["data"] == {
        "room_id": occupancy_data["room_id"],
        "room_number": "TEST-ROOM-001",
        "device_id": occupancy_data["device_id"],
        "previous_occupancy_status": previous,
        "current_occupancy_status": current,
        "occupancy_event_id": expected_event_id,
        "last_occupancy_update": payload["data"]["last_occupancy_update"],
    }
    assert isinstance(payload["data"]["occupancy_event_id"], int)
    assert datetime.fromisoformat(
        payload["data"]["last_occupancy_update"]
    ).utcoffset() == timedelta(0)


@pytest.mark.parametrize("source", ["direct", "gateway"])
def test_both_occupancy_paths_publish_only_real_status_transitions(
    app, client, occupancy_data, source
):
    socket_client = _connect_admin(app, client)
    first_time = datetime.now(UTC)

    first = _submit(source, client, occupancy_data, "OCCUPIED", first_time)
    assert first.status_code == 201
    _assert_occupancy_event(
        socket_client,
        occupancy_data,
        "AVAILABLE",
        "OCCUPIED",
        first.get_json()["event"]["occupancy_event_id"],
    )

    second = _submit(
        source,
        client,
        occupancy_data,
        "AVAILABLE",
        first_time + timedelta(seconds=1),
    )
    assert second.status_code == 201
    _assert_occupancy_event(
        socket_client,
        occupancy_data,
        "OCCUPIED",
        "AVAILABLE",
        second.get_json()["event"]["occupancy_event_id"],
    )
    socket_client.disconnect()


@pytest.mark.parametrize("source", ["direct", "gateway"])
def test_unchanged_or_duplicate_occupancy_reports_do_not_publish(
    app, client, occupancy_data, source
):
    socket_client = _connect_admin(app, client)
    report_time = datetime.now(UTC)

    first = _submit(source, client, occupancy_data, "OCCUPIED", report_time)
    assert first.status_code == 201
    first_events = socket_client.get_received()
    assert sum(item["name"] == OCCUPANCY_CHANGED for item in first_events) == 1
    assert sum(item["name"] == DEVICE_STATUS_CHANGED for item in first_events) == (
        0 if source == "direct" else 1
    )

    repeated = _submit(source, client, occupancy_data, "OCCUPIED", report_time)
    assert repeated.status_code == (201 if source == "direct" else 200)
    assert socket_client.get_received() == []
    socket_client.disconnect()


@pytest.mark.parametrize("source", ["direct", "gateway"])
def test_failed_occupancy_commit_does_not_publish(
    app, client, occupancy_data, source, monkeypatch
):
    calls = []
    module = (
        "services.occupancy.events"
        if source == "direct"
        else "services.gateway.messages"
    )
    import importlib

    service_module = importlib.import_module(module)
    monkeypatch.setattr(
        service_module,
        "publish_admin_event",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    def fail_commit():
        raise SQLAlchemyError("simulated commit failure")

    monkeypatch.setattr(db.session, "commit", fail_commit)
    response = _submit(source, client, occupancy_data, "OCCUPIED")

    assert response.status_code == 500
    assert calls == []
    with app.app_context():
        assert db.session.query(OccupancyEvent).count() == 0
        assert (
            db.session.get(Room, occupancy_data["room_id"]).occupancy_status
            == "AVAILABLE"
        )


@pytest.mark.parametrize("source", ["direct", "gateway"])
def test_unauthorized_device_request_does_not_publish(
    app, unauthenticated_client, occupancy_data, source, monkeypatch
):
    calls = []
    module = (
        "services.occupancy.events"
        if source == "direct"
        else "services.gateway.messages"
    )
    import importlib

    service_module = importlib.import_module(module)
    monkeypatch.setattr(
        service_module,
        "publish_admin_event",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    response = (
        unauthenticated_client.post(
            "/api/occupancy/events",
            json={
                "room_id": occupancy_data["room_id"],
                "device_id": occupancy_data["device_id"],
                "event_type": "MOTION_DETECTED",
                "occupancy_status": "OCCUPIED",
            },
        )
        if source == "direct"
        else unauthenticated_client.post(
            "/api/gateway/messages",
            json={
                "gateway_id": "GW-REALTIME-TEST",
                "device_id": occupancy_data["device_id"],
                "event_type": "MOTION_DETECTED",
                "occupancy_status": "OCCUPIED",
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )
    )

    assert response.status_code == 401
    assert calls == []


@pytest.mark.parametrize("source", ["direct", "gateway"])
def test_committed_occupancy_change_succeeds_without_connected_admins(
    app, client, occupancy_data, source
):
    response = _submit(source, client, occupancy_data, "OCCUPIED")

    assert response.status_code == 201
    with app.app_context():
        assert (
            db.session.get(Room, occupancy_data["room_id"]).occupancy_status
            == "OCCUPIED"
        )


@pytest.mark.parametrize("source", ["direct", "gateway"])
def test_publisher_failure_after_commit_does_not_fail_occupancy_request(
    app, client, occupancy_data, source, monkeypatch
):
    socket_client = _connect_admin(app, client)

    def fail_emit(*_args, **_kwargs):
        raise RuntimeError("simulated transport failure")

    monkeypatch.setattr(socketio, "emit", fail_emit)
    response = _submit(source, client, occupancy_data, "OCCUPIED")

    assert response.status_code == 201
    with app.app_context():
        assert (
            db.session.get(Room, occupancy_data["room_id"]).occupancy_status
            == "OCCUPIED"
        )
        assert db.session.query(OccupancyEvent).count() == 1
    socket_client.disconnect()

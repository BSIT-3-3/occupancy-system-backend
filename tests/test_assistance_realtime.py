from datetime import UTC, datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import generate_password_hash

from database.extensions import db, socketio
from database.models.assistance_request import AssistanceRequest
from database.models.role import Role
from database.models.room import Room
from database.models.user import User
from database.models.user_session import UserSession
from realtime.event_names import ASSISTANCE_CREATED, ASSISTANCE_UPDATED


def _create_request(device_client, occupancy_data):
    return device_client.post(
        "/assistance-requests",
        json={
            "room_id": occupancy_data["room_id"],
            "device_id": occupancy_data["device_id"],
            "remarks": "Device requested assistance",
        },
        headers={"X-Device-Key": occupancy_data["device_key"]},
    )


def _connect_admin(app, client):
    token = client.environ_base["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
    socket_client = socketio.test_client(app, auth={"access_token": token})
    assert socket_client.is_connected()
    return socket_client


def _assert_payload(event, event_name, request_data, *, previous_status=None):
    assert event["name"] == event_name
    payload = event["args"][0]
    assert payload["schema_version"] == 1
    assert payload["event_id"]
    assert payload["data"]["assistance_request_id"] == request_data[
        "assistance_request_id"
    ]
    assert payload["data"]["room_id"] == request_data["room_id"]
    assert payload["data"]["room_number"] == "TEST-ROOM-001"
    assert payload["data"]["device_id"] == request_data["device_id"]
    assert payload["data"]["status"] == request_data["status"]
    assert payload["data"]["previous_status"] == previous_status
    request_time = datetime.fromisoformat(request_data["requested_at"])
    payload_request_time = datetime.fromisoformat(payload["data"]["requested_at"])
    if request_time.tzinfo is None:
        request_time = request_time.replace(tzinfo=UTC)
    assert payload_request_time == request_time.astimezone(UTC)
    assert "remarks" not in payload["data"]
    assert "admin_notes" not in payload["data"]
    for field in ("requested_at", "acknowledged_at", "resolved_at"):
        value = payload["data"][field]
        if value is not None:
            assert datetime.fromisoformat(value).utcoffset() == timedelta(0)
    if payload["data"]["updated_at"] is not None:
        assert datetime.fromisoformat(
            payload["data"]["updated_at"]
        ).utcoffset() == timedelta(0)
    return payload["data"]


def _staff_token(app):
    with app.app_context():
        role = Role(role_name="STAFF", description="Regular user")
        db.session.add(role)
        db.session.flush()
        user = User(
            username="realtime-assistance-staff",
            password=generate_password_hash("staff-password-123"),
            role_id=role.role_id,
            status="ACTIVE",
        )
        db.session.add(user)
        db.session.flush()
        session = UserSession(
            user_id=user.user_id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        db.session.add(session)
        db.session.flush()
        token = create_access_token(
            identity=str(user.user_id),
            additional_claims={"sid": session.session_id},
        )
        db.session.commit()
        return token


def test_assistance_creation_publishes_after_commit_and_delivers_to_admin(
    app, client, unauthenticated_client, occupancy_data
):
    socket_client = _connect_admin(app, client)

    response = _create_request(unauthenticated_client, occupancy_data)

    assert response.status_code == 201
    event_data = _assert_payload(
        socket_client.get_received()[0],
        ASSISTANCE_CREATED,
        response.get_json(),
    )
    assert event_data["status"] == "PENDING"
    assert event_data["previous_status"] is None
    assert event_data["updated_at"] is None
    socket_client.disconnect()


def test_assistance_status_and_notes_updates_publish_only_when_changed(
    app, client, unauthenticated_client, occupancy_data
):
    created = _create_request(unauthenticated_client, occupancy_data).get_json()
    socket_client = _connect_admin(app, client)
    path = f"/assistance-requests/{created['assistance_request_id']}"

    notes_response = client.put(path, json={"admin_notes": "Care team contacted"})
    assert notes_response.status_code == 200
    notes_event = socket_client.get_received()[0]
    notes_data = _assert_payload(
        notes_event,
        ASSISTANCE_UPDATED,
        notes_response.get_json(),
        previous_status="PENDING",
    )
    assert notes_data["updated_at"] is not None

    unchanged_notes = client.put(path, json={"admin_notes": "Care team contacted"})
    assert unchanged_notes.status_code == 200
    assert socket_client.get_received() == []

    acknowledged = client.put(path, json={"status": "ACKNOWLEDGED"})
    assert acknowledged.status_code == 200
    ack_data = _assert_payload(
        socket_client.get_received()[0],
        ASSISTANCE_UPDATED,
        acknowledged.get_json(),
        previous_status="PENDING",
    )
    assert ack_data["acknowledged_at"] is not None

    repeated_status = client.put(path, json={"status": "ACKNOWLEDGED"})
    assert repeated_status.status_code == 200
    assert socket_client.get_received() == []

    resolved = client.put(path, json={"status": "RESOLVED"})
    assert resolved.status_code == 200
    resolved_data = _assert_payload(
        socket_client.get_received()[0],
        ASSISTANCE_UPDATED,
        resolved.get_json(),
        previous_status="ACKNOWLEDGED",
    )
    assert resolved_data["resolved_at"] is not None
    socket_client.disconnect()


def test_unauthorized_device_request_does_not_publish(
    app, unauthenticated_client, occupancy_data, monkeypatch
):
    from api.assistance import routes

    calls = []
    monkeypatch.setattr(
        routes,
        "publish_admin_event",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    response = unauthenticated_client.post(
        "/assistance-requests",
        json={"room_id": occupancy_data["room_id"], "device_id": occupancy_data["device_id"]},
    )

    assert response.status_code == 401
    assert calls == []


def test_unauthorized_administrator_update_does_not_publish(
    app, client, unauthenticated_client, occupancy_data
):
    created = _create_request(unauthenticated_client, occupancy_data).get_json()
    socket_client = _connect_admin(app, client)
    socket_client.get_received()
    path = f"/assistance-requests/{created['assistance_request_id']}"
    staff_headers = {"Authorization": f"Bearer {_staff_token(app)}"}

    assert unauthenticated_client.put(path, json={"status": "ACKNOWLEDGED"}).status_code == 401
    assert unauthenticated_client.put(
        path,
        json={"status": "ACKNOWLEDGED"},
        headers=staff_headers,
    ).status_code == 403
    assert socket_client.get_received() == []
    socket_client.disconnect()


@pytest.mark.parametrize("operation", ["create", "update"])
def test_failed_database_commit_does_not_publish(
    app,
    client,
    unauthenticated_client,
    occupancy_data,
    operation,
    monkeypatch,
):
    from api.assistance import routes

    calls = []
    created = None
    if operation == "update":
        created = _create_request(unauthenticated_client, occupancy_data).get_json()
    monkeypatch.setattr(
        routes,
        "publish_admin_event",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    def fail_commit():
        raise SQLAlchemyError("simulated commit failure")

    monkeypatch.setattr(db.session, "commit", fail_commit)
    if operation == "create":
        response = _create_request(unauthenticated_client, occupancy_data)
    else:
        response = client.put(
            f"/assistance-requests/{created['assistance_request_id']}",
            json={"status": "ACKNOWLEDGED"},
        )

    assert response.status_code == 500
    assert calls == []
    if created is not None:
        with app.app_context():
            item = db.session.get(
                AssistanceRequest, created["assistance_request_id"]
            )
            assert item.status == "PENDING"


@pytest.mark.parametrize("operation", ["create", "update"])
def test_publisher_failure_after_commit_does_not_fail_assistance_operation(
    app,
    client,
    unauthenticated_client,
    occupancy_data,
    operation,
    monkeypatch,
):
    socket_client = _connect_admin(app, client)

    def fail_emit(*_args, **_kwargs):
        raise RuntimeError("simulated transport failure")

    monkeypatch.setattr(socketio, "emit", fail_emit)
    if operation == "create":
        response = _create_request(unauthenticated_client, occupancy_data)
    else:
        created = _create_request(unauthenticated_client, occupancy_data).get_json()
        response = client.put(
            f"/assistance-requests/{created['assistance_request_id']}",
            json={"status": "ACKNOWLEDGED"},
        )

    assert response.status_code == (201 if operation == "create" else 200)
    socket_client.disconnect()


@pytest.mark.parametrize("operation", ["create", "update"])
def test_assistance_operation_succeeds_without_connected_administrators(
    app, client, unauthenticated_client, occupancy_data, operation
):
    if operation == "create":
        response = _create_request(unauthenticated_client, occupancy_data)
        expected_status = "PENDING"
    else:
        created = _create_request(unauthenticated_client, occupancy_data).get_json()
        response = client.put(
            f"/assistance-requests/{created['assistance_request_id']}",
            json={"status": "ACKNOWLEDGED"},
        )
        expected_status = "ACKNOWLEDGED"

    assert response.status_code == (201 if operation == "create" else 200)
    with app.app_context():
        item = db.session.query(AssistanceRequest).one()
        assert item.status == expected_status


def test_assistance_soft_delete_does_not_misuse_updated_event(
    app, client, unauthenticated_client, occupancy_data
):
    created = _create_request(unauthenticated_client, occupancy_data).get_json()
    socket_client = _connect_admin(app, client)
    socket_client.get_received()

    response = client.delete(
        f"/assistance-requests/{created['assistance_request_id']}"
    )

    assert response.status_code == 200
    assert socket_client.get_received() == []
    socket_client.disconnect()


def test_gateway_bridge_suppresses_repeated_assistance_status_frames(monkeypatch):
    from api.gateway import bridge

    class Response:
        status_code = 201

        def raise_for_status(self):
            pass

    forwarded = []
    monkeypatch.setattr(
        bridge,
        "DEVICES",
        {
            "101": {
                "room_id": 1,
                "device_id": "TEST-DEV-001",
                "device_key": "test-device-key",
            }
        },
    )
    monkeypatch.setattr(bridge, "last_assistance_status", {})
    monkeypatch.setattr(bridge, "last_occupancy_status", {})
    monkeypatch.setattr(
        bridge,
        "ASSISTANCE_API_URL",
        "http://localhost/assistance-requests",
    )
    monkeypatch.setattr(bridge, "OCCUPANCY_API_URL", "http://localhost/api/occupancy/events")
    monkeypatch.setattr(
        bridge.requests,
        "post",
        lambda url, **kwargs: forwarded.append((url, kwargs)) or Response(),
    )

    bridge.process_message("RX|STATUS|101|AVAILABLE|REQUESTED|0")
    bridge.process_message("RX|STATUS|101|AVAILABLE|REQUESTED|0")

    assistance_posts = [
        request for request in forwarded if request[0] == bridge.ASSISTANCE_API_URL
    ]
    assert len(assistance_posts) == 1

import time
from datetime import UTC, datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token
from flask_jwt_extended.utils import decode_token

from database.extensions import db, socketio
from database.models.user_session import UserSession
from realtime.connections import is_connection_registered
from realtime.event_names import OCCUPANCY_CHANGED
from realtime import ADMIN_ROOM, SOCKET_NAMESPACE
from realtime.publisher import publish_admin_event


def _admin_token(app, *, expires_delta=timedelta(minutes=5)):
    with app.app_context():
        user_id = app.config["TEST_ADMIN_ID"]
        session = UserSession(
            user_id=user_id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        db.session.add(session)
        db.session.flush()
        token = create_access_token(
            identity=str(user_id),
            additional_claims={"sid": session.session_id},
            expires_delta=expires_delta,
        )
        db.session.commit()
        return token


def _connect(app, token):
    return socketio.test_client(app, auth={"access_token": token})


def _sid(client):
    return socketio.server.manager.sid_from_eio_sid(client.eio_sid, "/")


def test_publisher_delivers_standard_envelope_to_admin_room(app):
    client = _connect(app, _admin_token(app))
    assert client.is_connected()
    sid = _sid(client)
    assert ADMIN_ROOM in socketio.server.manager.get_rooms(sid, SOCKET_NAMESPACE)

    assert publish_admin_event(OCCUPANCY_CHANGED, {"room_id": 41, "status": "OCCUPIED"})

    received = client.get_received()
    assert len(received) == 1
    assert received[0]["name"] == OCCUPANCY_CHANGED
    payload = received[0]["args"][0]
    assert set(payload) == {"event_id", "schema_version", "timestamp", "data"}
    assert payload["schema_version"] == 1
    assert payload["event_id"]
    timestamp = datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00"))
    assert timestamp.utcoffset() == timedelta(0)
    assert payload["data"] == {"room_id": 41, "status": "OCCUPIED"}

    client.disconnect()


def test_publisher_delivers_to_multiple_authorized_clients(app):
    first = _connect(app, _admin_token(app))
    second = _connect(app, _admin_token(app))
    assert first.is_connected() and second.is_connected()

    assert publish_admin_event(OCCUPANCY_CHANGED, {"room_id": 7})

    assert len(first.get_received()) == 1
    assert len(second.get_received()) == 1
    first.disconnect()
    second.disconnect()


@pytest.mark.parametrize("session_state", ["expired", "revoked"])
def test_expired_or_revoked_socket_is_removed_before_protected_event_delivery(
    app, session_state
):
    token = _admin_token(
        app,
        expires_delta=(timedelta(seconds=1) if session_state == "expired" else timedelta(minutes=5)),
    )
    client = _connect(app, token)
    sid = _sid(client)
    assert sid is not None

    if session_state == "expired":
        time.sleep(1.1)
    else:
        with app.app_context():
            session_id = int(decode_token(token)["sid"])
            session = db.session.get(UserSession, session_id)
            session.revoked_at = datetime.now(UTC)
            db.session.commit()

    assert not publish_admin_event(OCCUPANCY_CHANGED, {"private": "status"})

    assert _sid(client) is None
    assert not is_connection_registered(sid)


def test_unauthorized_connection_cannot_receive_admin_event(app):
    client = socketio.test_client(app, auth=None)

    assert _sid(client) is None
    assert not publish_admin_event(OCCUPANCY_CHANGED, {"room_id": 2})


def test_publishing_failure_is_logged_and_does_not_raise(app, monkeypatch, caplog):
    client = _connect(app, _admin_token(app))

    def fail_emit(*_args, **_kwargs):
        raise RuntimeError("transport failed")

    monkeypatch.setattr(socketio, "emit", fail_emit)
    assert not publish_admin_event(
        OCCUPANCY_CHANGED,
        {"sensitive_value": "do-not-log-this"},
    )
    assert "do-not-log-this" not in caplog.text
    assert "RuntimeError" in caplog.text
    client.disconnect()


def test_publishing_with_no_connected_clients_returns_false(app):
    assert publish_admin_event(OCCUPANCY_CHANGED, {"room_id": 9}) is False


def test_unknown_event_and_non_object_payload_are_rejected(app):
    assert publish_admin_event("occupancy.changed", []) is False
    assert publish_admin_event("unregistered.event", {}) is False

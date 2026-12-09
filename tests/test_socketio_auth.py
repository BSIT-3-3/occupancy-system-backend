import time
from datetime import UTC, datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token
from flask_jwt_extended.utils import decode_token
from werkzeug.security import generate_password_hash

from database.extensions import db, socketio
from database import create_app
from database.models.role import Role
from database.models.user import User
from database.models.user_session import UserSession
from realtime.connections import is_connection_registered


def _token(app, *, user_id=None, expires_delta=timedelta(minutes=5), revoked=False):
    with app.app_context():
        user_id = user_id or app.config["TEST_ADMIN_ID"]
        session = UserSession(
            user_id=user_id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
            revoked_at=datetime.now(UTC) if revoked else None,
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


def _socket(app, token=None, headers=None):
    auth = {"access_token": token} if token is not None else None
    return socketio.test_client(app, auth=auth, headers=headers)


def _sid(client):
    return socketio.server.manager.sid_from_eio_sid(client.eio_sid, "/")


def test_admin_access_token_connects_to_admin_room_and_disconnect_cleans_registry(app):
    token = _token(app)
    client = _socket(app, token)

    assert client.is_connected()
    sid = _sid(client)
    assert "administrators" in socketio.server.manager.get_rooms(sid, "/")
    assert is_connection_registered(sid)

    client.disconnect()

    assert _sid(client) is None
    assert not is_connection_registered(sid)


@pytest.mark.parametrize("auth", [None, {}, {"access_token": "not-a-jwt"}])
def test_missing_or_invalid_token_is_rejected(app, auth):
    client = socketio.test_client(app, auth=auth)

    assert _sid(client) is None


def test_expired_token_is_rejected(app):
    token = _token(app, expires_delta=timedelta(seconds=-1))

    assert _sid(_socket(app, token)) is None


def test_revoked_session_is_rejected(app):
    token = _token(app, revoked=True)

    assert _sid(_socket(app, token)) is None


def test_inactive_account_is_rejected(app):
    with app.app_context():
        admin = db.session.get(User, app.config["TEST_ADMIN_ID"])
        admin.status = "INACTIVE"
        db.session.commit()
        assert db.session.get(User, app.config["TEST_ADMIN_ID"]).status == "INACTIVE"
    token = _token(app)

    assert _sid(_socket(app, token)) is None


def test_non_admin_account_is_rejected(app):
    with app.app_context():
        resident_role = Role(role_name="RESIDENT", description="Resident")
        db.session.add(resident_role)
        db.session.flush()
        resident = User(
            username="test-resident",
            password=generate_password_hash("test-resident-password"),
            role_id=resident_role.role_id,
            status="ACTIVE",
        )
        db.session.add(resident)
        db.session.commit()
        resident_id = resident.user_id
    token = _token(app, user_id=resident_id)

    assert _sid(_socket(app, token)) is None


def test_connected_socket_is_closed_after_token_expiration(app):
    app.config["SOCKETIO_AUTH_CHECK_INTERVAL"] = 0.05
    # Leave enough time for test-database setup and the connect handshake before
    # exercising expiration; a one-second token could expire before connection.
    token = _token(app, expires_delta=timedelta(seconds=5))
    client = _socket(app, token)
    assert client.is_connected()

    deadline = time.monotonic() + 7
    while _sid(client) is not None and time.monotonic() < deadline:
        time.sleep(0.05)

    assert _sid(client) is None


def test_connected_socket_is_closed_after_session_revocation(app):
    app.config["SOCKETIO_AUTH_CHECK_INTERVAL"] = 0.05
    token = _token(app)
    client = _socket(app, token)
    sid = _sid(client)
    assert sid is not None

    with app.app_context():
        session = db.session.get(UserSession, int(decode_token(token)["sid"]))
        session.revoked_at = datetime.now(UTC)
        db.session.commit()

    deadline = time.monotonic() + 2
    while _sid(client) is not None and time.monotonic() < deadline:
        time.sleep(0.05)

    assert _sid(client) is None
    assert not is_connection_registered(sid)


def test_default_origin_policy_is_same_origin(app):
    allowed = socketio.server.eio._cors_allowed_origins(
        {
            "wsgi.url_scheme": "http",
            "HTTP_HOST": "localhost:5000",
            "HTTP_ORIGIN": "https://untrusted.example",
        }
    )

    assert allowed == ["http://localhost:5000"]
    assert "https://untrusted.example" not in allowed


def test_wildcard_origin_configuration_is_rejected():
    with pytest.raises(RuntimeError, match="wildcard is not allowed"):
        create_app(
            {
                "JWT_SECRET_KEY": "test-only-secret-key-material-at-least-32-characters",
                "SOCKETIO_ALLOWED_ORIGINS": ["*"],
            }
        )


def test_logout_endpoint_disconnects_current_session(app, client):
    token = client.environ_base["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
    socket_client = _socket(app, token)
    assert socket_client.is_connected()
    sid = _sid(socket_client)

    response = client.post("/api/auth/logout")

    assert response.status_code == 200
    assert _sid(socket_client) is None
    assert not is_connection_registered(sid)

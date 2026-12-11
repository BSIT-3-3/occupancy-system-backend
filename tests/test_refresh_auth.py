from datetime import UTC, datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token, create_refresh_token
from flask_jwt_extended.utils import decode_token

from database.extensions import db, socketio
from database.models.refresh_token import RefreshToken
from database.models.role import Role
from database.models.user import User
from database.models.user_session import UserSession
from realtime.connections import authorize_connection


def _login(client):
    response = client.post(
        "/api/auth/login",
        json={"username": "test-admin", "password": "test-admin-password-123"},
    )
    assert response.status_code == 200
    return response.json


def test_login_creates_session_and_refresh_token(unauthenticated_client, app):
    tokens = _login(unauthenticated_client)

    assert tokens["access_token"]
    assert tokens["refresh_token"]
    assert tokens["access_token_expires_in"] == 900
    assert isinstance(tokens["message"], str)
    assert isinstance(tokens["user"], dict)
    assert isinstance(tokens["refresh_token_expires_at"], str)
    assert isinstance(tokens["session_expires_at"], str)
    assert datetime.fromisoformat(tokens["refresh_token_expires_at"]).tzinfo
    assert datetime.fromisoformat(tokens["session_expires_at"]).tzinfo
    assert "session_id" not in tokens

    with app.app_context():
        session = db.session.query(UserSession).one()
        refresh_token = db.session.query(RefreshToken).one()
        assert session.user_id == app.config["TEST_ADMIN_ID"]
        assert session.revoked_at is None
        assert session.expires_at is not None
        assert refresh_token.session_id == session.session_id
        assert refresh_token.consumed_at is None
        assert session.expires_at - session.created_at == timedelta(days=30)


def test_refresh_rotates_token_and_links_its_successor(unauthenticated_client, app):
    original = _login(unauthenticated_client)
    rotated = unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {original['refresh_token']}"},
    )

    assert rotated.status_code == 200
    assert rotated.json["access_token"] != original["access_token"]
    assert rotated.json["refresh_token"] != original["refresh_token"]
    assert rotated.json["access_token_expires_in"] == 900
    assert isinstance(rotated.json["refresh_token_expires_at"], str)
    assert isinstance(rotated.json["session_expires_at"], str)
    assert rotated.json["session_expires_at"] == original["session_expires_at"]

    with app.app_context():
        records = db.session.query(RefreshToken).order_by(
            RefreshToken.refresh_token_id
        ).all()
        assert len(records) == 2
        assert records[0].consumed_at is not None
        assert records[0].replaced_by_token_id == records[1].refresh_token_id
        assert records[1].consumed_at is None

    protected = unauthenticated_client.get(
        "/users",
        headers={"Authorization": f"Bearer {rotated.json['access_token']}"},
    )
    assert protected.status_code == 200


def test_refresh_token_reuse_revokes_the_session(unauthenticated_client, app):
    original = _login(unauthenticated_client)
    rotated = unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {original['refresh_token']}"},
    )
    assert rotated.status_code == 200

    replay = unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {original['refresh_token']}"},
    )
    assert replay.status_code == 401
    assert replay.json == {"error": "Invalid refresh token"}

    with app.app_context():
        session = db.session.query(UserSession).one()
        assert session.revoked_at is not None
        assert session.revoke_reason == "refresh_reuse"
        assert all(
            token.revoked_at is not None
            for token in db.session.query(RefreshToken).all()
        )

    protected = unauthenticated_client.get(
        "/users",
        headers={"Authorization": f"Bearer {rotated.json['access_token']}"},
    )
    assert protected.status_code == 401

    latest_refresh = unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {rotated.json['refresh_token']}"},
    )
    assert latest_refresh.status_code == 401


def test_logout_revokes_current_access_and_refresh_tokens(unauthenticated_client):
    tokens = _login(unauthenticated_client)
    logout = unauthenticated_client.post(
        "/api/auth/logout",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert logout.status_code == 200

    protected = unauthenticated_client.get(
        "/users", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert protected.status_code == 401

    refresh = unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    )
    assert refresh.status_code == 401


def test_logout_all_revokes_every_session_for_the_user(unauthenticated_client, app):
    first = _login(unauthenticated_client)
    second = _login(unauthenticated_client)

    logout_all = unauthenticated_client.post(
        "/api/auth/logout-all",
        headers={"Authorization": f"Bearer {first['access_token']}"},
    )
    assert logout_all.status_code == 200
    assert logout_all.json["revoked_sessions"] == 2

    with app.app_context():
        sessions = db.session.query(UserSession).all()
        assert len(sessions) == 2
        assert all(session.revoked_at is not None for session in sessions)

    for token in (first["access_token"], second["access_token"]):
        response = unauthenticated_client.get(
            "/users", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401

    for token in (first["refresh_token"], second["refresh_token"]):
        response = unauthenticated_client.post(
            "/api/auth/refresh", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401


def test_access_and_refresh_tokens_are_not_interchangeable(unauthenticated_client):
    tokens = _login(unauthenticated_client)
    assert unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    ).status_code == 401
    assert unauthenticated_client.get(
        "/users",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    ).status_code == 401


def test_expired_access_token_cannot_logout_but_refresh_remains_valid(
    unauthenticated_client, app,
):
    tokens = _login(unauthenticated_client)
    with app.app_context():
        claims = decode_token(tokens["access_token"])
        expired_access = create_access_token(
            identity=claims["sub"],
            additional_claims={"sid": claims["sid"]},
            expires_delta=timedelta(seconds=-1),
        )
    headers = {"Authorization": f"Bearer {expired_access}"}
    assert unauthenticated_client.get("/users", headers=headers).status_code == 401
    assert unauthenticated_client.post("/api/auth/logout", headers=headers).status_code == 401
    assert unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    ).status_code == 200


def test_expired_refresh_token_is_rejected(unauthenticated_client, app):
    tokens = _login(unauthenticated_client)
    with app.app_context():
        claims = decode_token(tokens["refresh_token"])
        expired_refresh = create_refresh_token(
            identity=claims["sub"],
            additional_claims={"sid": claims["sid"]},
            expires_delta=timedelta(seconds=-1),
        )
    assert unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {expired_refresh}"},
    ).status_code == 401


def test_expired_session_rejects_access_and_refresh(unauthenticated_client, app):
    tokens = _login(unauthenticated_client)
    with app.app_context():
        session = db.session.query(UserSession).one()
        session.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.session.commit()
    assert unauthenticated_client.get(
        "/users", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    ).status_code == 401
    assert unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    ).status_code == 401


@pytest.mark.parametrize("account_change", ["inactive", "non_admin"])
def test_account_change_blocks_refresh_and_revokes_session(
    unauthenticated_client, app, account_change,
):
    tokens = _login(unauthenticated_client)
    with app.app_context():
        user = db.session.get(User, app.config["TEST_ADMIN_ID"])
        if account_change == "inactive":
            user.status = "INACTIVE"
        else:
            role = Role(role_name="USER", description="Test non-administrator")
            db.session.add(role)
            db.session.flush()
            user.role_id = role.role_id
        db.session.commit()
    assert unauthenticated_client.get(
        "/users", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    ).status_code == 403
    assert unauthenticated_client.post(
        "/api/auth/refresh",
        headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
    ).status_code == 401
    with app.app_context():
        session = db.session.query(UserSession).one()
        assert session.revoked_at is not None
        assert session.revoke_reason == "account_unavailable"


def test_refresh_reuse_disconnects_socket_after_session_revocation(
    unauthenticated_client, app,
):
    tokens = _login(unauthenticated_client)
    socket_client = socketio.test_client(
        app, auth={"access_token": tokens["access_token"]}
    )
    assert socket_client.is_connected()
    sid = socketio.server.manager.sid_from_eio_sid(socket_client.eio_sid, "/")
    headers = {"Authorization": f"Bearer {tokens['refresh_token']}"}
    assert unauthenticated_client.post("/api/auth/refresh", headers=headers).status_code == 200
    assert unauthenticated_client.post("/api/auth/refresh", headers=headers).status_code == 401
    assert authorize_connection(sid) is False
    assert not socket_client.is_connected()

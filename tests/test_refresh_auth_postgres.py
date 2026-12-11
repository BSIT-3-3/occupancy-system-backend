"""Opt-in row-lock tests against a disposable PostgreSQL test database."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy.engine import make_url
from werkzeug.security import generate_password_hash

from api import register_blueprints
from database import create_app
from database.extensions import db
from database.models.refresh_token import RefreshToken
from database.models.role import Role
from database.models.user import User
from database.models.user_session import UserSession


@pytest.fixture
def postgres_app():
    database_url = os.getenv("AUTH_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("AUTH_TEST_POSTGRES_URL is required for PostgreSQL row-lock tests")
    parsed_url = make_url(database_url)
    if (
        parsed_url.get_backend_name() != "postgresql"
        or not parsed_url.database.startswith("phase7832_races")
        or os.getenv("AUTH_TEST_POSTGRES_ISOLATED") != "1"
    ):
        pytest.fail("PostgreSQL race tests require an explicitly isolated phase7832_races database")

    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": database_url,
            "JWT_SECRET_KEY": "phase-7-8-3-2-isolated-test-secret-at-least-32-characters",
            "DEVICE_API_KEY_HASHES": {},
            "RATELIMIT_ENABLED": False,
        }
    )
    register_blueprints(app)
    with app.app_context():
        db.create_all()
        role = Role(role_name="ADMIN", description="Race-test administrator")
        db.session.add(role)
        db.session.flush()
        db.session.add(
            User(
                username="phase7832-admin",
                password=generate_password_hash("phase7832-test-password"),
                role_id=role.role_id,
                status="ACTIVE",
            )
        )
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def _login(app):
    with app.test_client() as client:
        response = client.post(
            "/api/auth/login",
            json={"username": "phase7832-admin", "password": "phase7832-test-password"},
        )
        assert response.status_code == 200
        return response.json


def _race(app, first, second):
    barrier = Barrier(2)

    def send(path, token):
        with app.test_client() as client:
            barrier.wait(timeout=10)
            return client.post(
                path, headers={"Authorization": f"Bearer {token}"}
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(send, *first)
        second_result = pool.submit(send, *second)
        return first_result.result(timeout=20), second_result.result(timeout=20)


def _assert_revoked_without_active_successors(app):
    with app.app_context():
        sessions = db.session.query(UserSession).all()
        assert sessions and all(session.revoked_at is not None for session in sessions)
        assert not db.session.query(RefreshToken).filter(
            RefreshToken.consumed_at.is_(None),
            RefreshToken.revoked_at.is_(None),
        ).first()


def test_successful_rotation_has_one_active_refresh_token(postgres_app):
    tokens = _login(postgres_app)
    with postgres_app.test_client() as client:
        response = client.post(
            "/api/auth/refresh",
            headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
        )
    assert response.status_code == 200
    with postgres_app.app_context():
        assert db.session.query(RefreshToken).filter(
            RefreshToken.consumed_at.is_(None),
            RefreshToken.revoked_at.is_(None),
        ).count() == 1


def test_concurrent_refresh_strict_reuse_revokes_session(postgres_app):
    tokens = _login(postgres_app)
    results = _race(
        postgres_app,
        ("/api/auth/refresh", tokens["refresh_token"]),
        ("/api/auth/refresh", tokens["refresh_token"]),
    )
    assert sorted(results) == [200, 401]
    _assert_revoked_without_active_successors(postgres_app)


@pytest.mark.parametrize("logout_path", ["/api/auth/logout", "/api/auth/logout-all"])
def test_refresh_racing_logout_leaves_no_active_successor(postgres_app, logout_path):
    tokens = _login(postgres_app)
    if logout_path.endswith("logout-all"):
        _login(postgres_app)
    refresh_status, logout_status = _race(
        postgres_app,
        ("/api/auth/refresh", tokens["refresh_token"]),
        (logout_path, tokens["access_token"]),
    )
    assert refresh_status in (200, 401)
    assert logout_status == 200
    _assert_revoked_without_active_successors(postgres_app)

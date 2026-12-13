from datetime import UTC, datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token
from werkzeug.security import generate_password_hash

from api import register_blueprints
from cli import register_cli_commands
from database import create_app
from database.extensions import db
from database.models.role import Role
from database.models.room import Room
from database.models.room_device import RoomDevice
from database.models.user import User
from database.models.user_session import UserSession
from services.security.device_auth import hash_device_key


@pytest.fixture
def app():
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "JWT_SECRET_KEY": "test-only-secret-key-material-at-least-32-characters",
            "DEVICE_API_KEY_HASHES": {},
            "DEVICE_PROVISIONING_API_ENABLED": False,
            "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": False,
            "DEVICE_PROVISIONING_SECRET_DIR": "",
            "RATELIMIT_ENABLED": False,
        }
    )

    register_blueprints(app)
    register_cli_commands(app)

    with app.app_context():
        db.create_all()

        admin_role = Role(
            role_name="ADMIN",
            description="System administrator",
        )
        db.session.add(admin_role)
        db.session.flush()

        admin = User(
            username="test-admin",
            password=generate_password_hash("test-admin-password-123"),
            role_id=admin_role.role_id,
            status="ACTIVE",
        )
        db.session.add(admin)
        db.session.commit()

        app.config["TEST_ADMIN_ID"] = admin.user_id

        yield app

        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    client = app.test_client()

    with app.app_context():
        session = UserSession(
            user_id=app.config["TEST_ADMIN_ID"],
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
        db.session.add(session)
        db.session.flush()
        token = create_access_token(
            identity=str(app.config["TEST_ADMIN_ID"]),
            additional_claims={"sid": session.session_id},
        )
        db.session.commit()

    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return client


@pytest.fixture
def unauthenticated_client(app):
    return app.test_client()


@pytest.fixture
def occupancy_data(app):
    device_key = "test-device-key-TEST-DEV-001"

    with app.app_context():
        room = Room(
            room_number="TEST-ROOM-001",
            room_name="Test Room",
            occupancy_status="AVAILABLE",
            is_active=True,
        )

        db.session.add(room)
        db.session.flush()

        device = RoomDevice(
            device_id="TEST-DEV-001",
            room_id=room.room_id,
            device_code="TEST-CODE-001",
            device_name="Test Device",
            registration_status="REGISTERED",
        )

        db.session.add(device)
        db.session.commit()
        app.config["DEVICE_API_KEY_HASHES"][device.device_id] = hash_device_key(device_key)

        return {
            "room_id": room.room_id,
            "device_id": device.device_id,
            "device_key": device_key,
        }


@pytest.fixture
def historical_legacy_target(app):
    """Seed overlapping history that publication now rejects."""
    from database.models.emergency_broadcast import (
        EmergencyBroadcast,
        EmergencyBroadcastTarget,
    )

    def seed(room_id):
        with app.app_context():
            row = EmergencyBroadcast(message_text="Historical", created_by=app.config["TEST_ADMIN_ID"])
            row.targets = [EmergencyBroadcastTarget(room_id=room_id)]
            db.session.add(row)
            db.session.commit()
            return row.broadcast_id
    return seed

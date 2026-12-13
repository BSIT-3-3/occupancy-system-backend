"""PostgreSQL-only EM1 publication race in a disposable schema."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from flask_migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from api import register_blueprints
from database import create_app
from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyOperation,
)
from services.emergency_command.publication import publish_em1
from services.errors import ConflictError
from services.security.device_auth import hash_device_key


class RadioKeys:
    def get_key(self, device_id, key_id):
        return b"K" * 32 if device_id == "EM-PG-RACE" and key_id == 1 else None


@pytest.fixture
def migrated_postgres_app():
    raw_url = os.getenv("EMERGENCY_TEST_POSTGRES_URL")
    if not raw_url or os.getenv("EMERGENCY_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("An explicitly isolated emergency PostgreSQL test database is required")
    url = make_url(raw_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("EMERGENCY_TEST_POSTGRES_URL must use PostgreSQL")
    schema = "em_fix_" + uuid4().hex
    administrator_engine = create_engine(url)
    with administrator_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    schema_url = url.update_query_dict({"options": f"-csearch_path={schema}"})
    try:
        app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": schema_url,
            "JWT_SECRET_KEY": "isolated-emergency-test-secret-at-least-32-chars",
            "DEVICE_API_KEY_HASHES": {},
            "DEVICE_PROVISIONING_API_ENABLED": False,
            "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": False,
            "DEVICE_PROVISIONING_SECRET_DIR": "",
            "RATELIMIT_ENABLED": False,
        })
        with app.app_context():
            upgrade(directory="migrations", revision="head")
        yield app, schema_url
    finally:
        with administrator_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        administrator_engine.dispose()


@pytest.mark.parametrize("keys,expect_conflict", [
    (("request-a", "request-b"), True),
    (("same-request", "same-request"), False),
])
def test_postgres_concurrent_publication_reserves_device_once(
    migrated_postgres_app, keys, expect_conflict,
):
    app, schema_url = migrated_postgres_app
    engine = create_engine(schema_url)
    with engine.begin() as connection:
        role_id = connection.execute(text(
            "SELECT role_id FROM role WHERE role_name='ADMIN'"
        )).scalar_one()
        user_id = connection.execute(text(
            "INSERT INTO users (username, password, role_id, status) "
            "VALUES ('em-race-admin', 'test-only', :role_id, 'ACTIVE') RETURNING user_id"
        ), {"role_id": role_id}).scalar_one()
        second_user_id = connection.execute(text(
            "INSERT INTO users (username, password, role_id, status) "
            "VALUES ('em-race-admin-2', 'test-only', :role_id, 'ACTIVE') RETURNING user_id"
        ), {"role_id": role_id}).scalar_one()
        room_id = connection.execute(text(
            "INSERT INTO room (room_number, room_name, occupancy_status, is_active) "
            "VALUES ('EM-RACE', 'Race Room', 'AVAILABLE', true) RETURNING room_id"
        )).scalar_one()
        connection.execute(text(
            "INSERT INTO room_device "
            "(device_id, room_id, device_code, registration_status, radio_address, radio_key_id) "
            "VALUES ('EM-PG-RACE', :room_id, 'EM-RACE-CODE', 'REGISTERED', 91, 1)"
        ), {"room_id": room_id})
        connection.execute(text(
            "INSERT INTO emergency_radio_key_version (device_id, key_id, state) "
            "VALUES ('EM-PG-RACE', 1, 'ACTIVE')"
        ))
    engine.dispose()

    start = threading.Barrier(2)

    def publish(request):
        key, actor_id = request
        with app.app_context():
            start.wait(timeout=10)
            try:
                return publish_em1(
                    message_text="Evacuate", target_room_ids=[room_id],
                    actor_id=actor_id, idempotency_key=key,
                    key_provider=RadioKeys(),
                ).broadcast_id
            except ConflictError:
                return "CONFLICT"
            finally:
                db.session.remove()

    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = ((keys[0], user_id),
                    (keys[1], second_user_id if expect_conflict else user_id))
        results = list(executor.map(publish, requests))
    if expect_conflict:
        assert sum(isinstance(result, int) for result in results) == 1
        assert results.count("CONFLICT") == 1
    else:
        assert len(set(results)) == 1
        assert isinstance(results[0], int)
    with app.app_context():
        assert db.session.query(EmergencyBroadcast).filter_by(protocol_mode="EM1").count() == 1
        assert db.session.query(EmergencyBroadcastTarget).filter_by(
            reservation_state="UNRESOLVED"
        ).count() == 1
        assert db.session.query(EmergencyCommand).filter_by(kind="ALERT").count() == 1
        assert db.session.query(EmergencyOperation).filter_by(scope="PUBLISH").count() == 1


def test_postgres_concurrent_bridge_claims_are_fenced(migrated_postgres_app):
    app, schema_url = migrated_postgres_app
    register_blueprints(app)
    app.config.update({
        "EM1_SIMULATION_API_ENABLED": True,
        "EM1_RADIO_KEY_PROVIDER": RadioKeys(),
        "EM1_CLAIM_DERIVATION_KEY": b"C" * 32,
    })
    app.config["DEVICE_API_KEY_HASHES"]["EM-PG-RACE"] = hash_device_key("http-key")
    engine = create_engine(schema_url)
    with engine.begin() as connection:
        role_id = connection.execute(text(
            "SELECT role_id FROM role WHERE role_name='ADMIN'"
        )).scalar_one()
        user_id = connection.execute(text(
            "INSERT INTO users (username, password, role_id, status) "
            "VALUES ('em-claim-admin', 'test-only', :role_id, 'ACTIVE') RETURNING user_id"
        ), {"role_id": role_id}).scalar_one()
        room_id = connection.execute(text(
            "INSERT INTO room (room_number, room_name, occupancy_status, is_active) "
            "VALUES ('EM-CLAIM', 'Claim Room', 'AVAILABLE', true) RETURNING room_id"
        )).scalar_one()
        connection.execute(text(
            "INSERT INTO room_device "
            "(device_id, room_id, device_code, registration_status, radio_address, radio_key_id) "
            "VALUES ('EM-PG-RACE', :room_id, 'EM-CLAIM-CODE', 'REGISTERED', 91, 1)"
        ), {"room_id": room_id})
        connection.execute(text(
            "INSERT INTO emergency_radio_key_version (device_id, key_id, state) "
            "VALUES ('EM-PG-RACE', 1, 'ACTIVE')"
        ))
    engine.dispose()
    with app.app_context():
        broadcast = publish_em1(
            message_text="Evacuate", target_room_ids=[room_id], actor_id=user_id,
            idempotency_key="claim-test", key_provider=RadioKeys(),
        )
        command_id = broadcast.targets[0].commands[0].command_id

    barrier = threading.Barrier(2)

    def claim_from_bridge(name):
        client = app.test_client()
        barrier.wait(timeout=10)
        response = client.post(
            f"/api/gateway/devices/EM-PG-RACE/emergency-commands/{command_id}/claim",
            json={"bridge_id": name, "request_id": name,
                  "expected_generation": 0},
            headers={"X-Device-Key": "http-key"},
        )
        return response.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim_from_bridge, ("bridge-a", "bridge-b")))
    assert sorted(results) == [200, 409]
    with app.app_context():
        command = db.session.get(EmergencyCommand, command_id)
        assert command.claim_generation == 1
        assert command.transmission_state == "LEASED"

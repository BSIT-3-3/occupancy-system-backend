"""PostgreSQL migration and concurrent-index checks in a disposable test schema.

Run only with EMERGENCY_TEST_POSTGRES_URL and EMERGENCY_TEST_POSTGRES_ISOLATED=1.
The fixture creates and drops its own randomly named schema in that test DB.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from flask_migrate import upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from database import create_app


def _expect_integrity(engine, statement, parameters=None):
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text(statement), parameters or {})


@pytest.fixture
def isolated_postgres_schema():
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
        yield schema_url
    finally:
        # The validated, generated name is the only destructive target.
        with administrator_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        administrator_engine.dispose()


def test_fresh_migration_through_previous_head_preserves_legacy_records(
    isolated_postgres_schema,
):
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": isolated_postgres_schema,
        "JWT_SECRET_KEY": "isolated-emergency-test-secret-at-least-32-chars",
        "DEVICE_API_KEY_HASHES": {},
        "RATELIMIT_ENABLED": False,
    })
    with app.app_context():
        upgrade(directory="migrations", revision="6e4b2a9c1d73")
        engine = app.extensions["sqlalchemy"].engine
        with engine.begin() as connection:
            room_id = connection.execute(text(
                "INSERT INTO room (room_number, room_name, occupancy_status, is_active) "
                "VALUES ('EM-PG-1', 'Legacy Room', 'AVAILABLE', true) RETURNING room_id"
            )).scalar_one()
            broadcast_id = connection.execute(text(
                "INSERT INTO emergency_broadcast (message_text, created_by) "
                "VALUES ('Historical alert', 1) RETURNING broadcast_id"
            )).scalar_one()
            target_id = connection.execute(text(
                "INSERT INTO emergency_broadcast_target (broadcast_id, room_id, delivery_status) "
                "VALUES (:broadcast_id, :room_id, 'ACKNOWLEDGED') RETURNING target_id"
            ), {"broadcast_id": broadcast_id, "room_id": room_id}).scalar_one()
        upgrade(directory="migrations", revision="e5f1a1b2c3d4")
        with engine.connect() as connection:
            row = connection.execute(text(
                "SELECT b.protocol_mode, t.delivery_status, t.reservation_state, "
                "l.state, l.device_id, l.room_id "
                "FROM emergency_broadcast b JOIN emergency_broadcast_target t "
                "ON t.broadcast_id=b.broadcast_id JOIN emergency_legacy_blocker l "
                "ON l.target_id=t.target_id WHERE t.target_id=:target_id"
            ), {"target_id": target_id}).one()
            assert tuple(row) == ("LEGACY", "ACKNOWLEDGED", None, "OPEN", None, room_id)


def test_postgres_partial_unique_index_serializes_competing_publications(
    isolated_postgres_schema,
):
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": isolated_postgres_schema,
        "JWT_SECRET_KEY": "isolated-emergency-test-secret-at-least-32-chars",
        "DEVICE_API_KEY_HASHES": {},
        "RATELIMIT_ENABLED": False,
    })
    with app.app_context():
        upgrade(directory="migrations", revision="e5f1a1b2c3d4")
    engine = create_engine(isolated_postgres_schema)
    with engine.begin() as connection:
        room_id = connection.execute(text(
            "INSERT INTO room (room_number, room_name, occupancy_status, is_active) "
            "VALUES ('EM-PG-2', 'New Room', 'AVAILABLE', true) RETURNING room_id"
        )).scalar_one()
        connection.execute(text(
            "INSERT INTO room_device (device_id, room_id, device_code, registration_status) "
            "VALUES ('EM-PG-DEVICE', :room_id, 'EM-PG-CODE', 'REGISTERED')"
        ), {"room_id": room_id})
        broadcasts = [connection.execute(text(
            "INSERT INTO emergency_broadcast "
            "(message_text, created_by, protocol_mode, schedule_state) "
            "VALUES ('Alert', 1, 'EM1', 'ACTIVE') RETURNING broadcast_id"
        )).scalar_one() for _ in range(2)]

    first_inserted = threading.Event()
    release_first = threading.Event()

    def first_writer():
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO emergency_broadcast_target "
                "(broadcast_id, room_id, recipient_device_id, reservation_state) "
                "VALUES (:broadcast_id, :room_id, 'EM-PG-DEVICE', 'UNRESOLVED')"
            ), {"broadcast_id": broadcasts[0], "room_id": room_id})
            first_inserted.set()
            assert release_first.wait(5)

    def second_writer():
        assert first_inserted.wait(5)
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            connection.execute(text(
                "INSERT INTO emergency_broadcast_target "
                "(broadcast_id, room_id, recipient_device_id, reservation_state) "
                "VALUES (:broadcast_id, :room_id, 'EM-PG-DEVICE', 'UNRESOLVED')"
            ), {"broadcast_id": broadcasts[1], "room_id": room_id})

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(first_writer)
        second = executor.submit(second_writer)
        assert first_inserted.wait(5)
        release_first.set()
        first.result(timeout=10)
        with pytest.raises(IntegrityError):
            second.result(timeout=10)
    engine.dispose()


def test_postgres_command_acknowledgment_and_legacy_constraints(isolated_postgres_schema):
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": isolated_postgres_schema,
        "JWT_SECRET_KEY": "isolated-emergency-test-secret-at-least-32-chars",
        "DEVICE_API_KEY_HASHES": {},
        "RATELIMIT_ENABLED": False,
    })
    with app.app_context():
        upgrade(directory="migrations", revision="e5f1a1b2c3d4")
    engine = create_engine(isolated_postgres_schema)
    with engine.begin() as connection:
        role_id = connection.execute(text(
            "SELECT role_id FROM role WHERE role_name = 'ADMIN'"
        )).scalar_one()
        user_id = connection.execute(text(
            "INSERT INTO users (username, password, role_id, status) "
            "VALUES ('em-pg-admin', 'test-only-hash', :role_id, 'ACTIVE') RETURNING user_id"
        ), {"role_id": role_id}).scalar_one()
        room_ids = [connection.execute(text(
            "INSERT INTO room (room_number, room_name, occupancy_status, is_active) "
            "VALUES (:number, :name, 'AVAILABLE', true) RETURNING room_id"
        ), {"number": f"EM-CONSTRAINT-{number}", "name": f"Room {number}"}).scalar_one()
            for number in (1, 2)]
        for number, room_id in enumerate(room_ids, start=1):
            connection.execute(text(
                "INSERT INTO room_device (device_id, room_id, device_code, registration_status, "
                "radio_address, radio_key_id) "
                "VALUES (:device_id, :room_id, :code, 'REGISTERED', :address, 1)"
            ), {"device_id": f"EM-PG-D{number}", "room_id": room_id,
                "code": f"EM-PG-C{number}", "address": number})
            connection.execute(text(
                "INSERT INTO emergency_radio_key_version (device_id, key_id, state) "
                "VALUES (:device_id, 1, 'ACTIVE')"
            ), {"device_id": f"EM-PG-D{number}"})
        broadcast_id = connection.execute(text(
            "INSERT INTO emergency_broadcast "
            "(message_text, created_by, protocol_mode, schedule_state) "
            "VALUES ('Evacuate', :user_id, 'EM1', 'ACTIVE') RETURNING broadcast_id"
        ), {"user_id": user_id}).scalar_one()
        targets = [connection.execute(text(
            "INSERT INTO emergency_broadcast_target "
            "(broadcast_id, room_id, recipient_device_id, reservation_state) "
            "VALUES (:broadcast_id, :room_id, :device_id, 'UNRESOLVED') RETURNING target_id"
        ), {"broadcast_id": broadcast_id, "room_id": room_id,
            "device_id": f"EM-PG-D{number}"}).scalar_one()
            for number, room_id in enumerate(room_ids, start=1)]
        alert_id = connection.execute(text(
            "INSERT INTO emergency_command "
            "(target_id, device_id, kind, payload_bytes, expires_at) "
            "VALUES (:target_id, 'EM-PG-D1', 'ALERT', :payload, "
            "now() + interval '5 minutes') RETURNING command_id"
        ), {"target_id": targets[0], "payload": b"A" * 60}).scalar_one()
        stop_id = connection.execute(text(
            "INSERT INTO emergency_command "
            "(target_id, device_id, kind, original_alert_command_id) "
            "VALUES (:target_id, 'EM-PG-D1', 'STOP', :alert_id) RETURNING command_id"
        ), {"target_id": targets[0], "alert_id": alert_id}).scalar_one()
        connection.execute(text(
            "INSERT INTO emergency_command_attempt "
            "(command_id, device_id, ordinal, claim_generation, freshness_token, "
            "radio_key_id, signed_frame_sha256, authorized_at, permit_deadline) "
            "VALUES (:command_id, 'EM-PG-D1', 1, 1, :token, 1, :digest, now(), "
            "now() + interval '2 seconds')"
        ), {"command_id": alert_id, "token": b"12345678", "digest": "a" * 64})
        connection.execute(text(
            "INSERT INTO emergency_acknowledgment "
            "(target_id, method, administrator_id, administrator_at, reason) "
            "VALUES (:target_id, 'ADMIN', :user_id, now(), 'Situation addressed')"
        ), {"target_id": targets[0], "user_id": user_id})
        connection.execute(text(
            "INSERT INTO emergency_acknowledgment "
            "(target_id, method, device_id, alert_command_id, boot_epoch, "
            "local_event_seq, radio_key_id, authenticated_frame_sha256) "
            "VALUES (:target_id, 'PHYSICAL', 'EM-PG-D1', :alert_id, 1, 1, 1, :digest)"
        ), {"target_id": targets[0], "alert_id": alert_id, "digest": "b" * 64})

    _expect_integrity(engine,
        "INSERT INTO emergency_command (target_id, device_id, kind, payload_bytes, expires_at) "
        "VALUES (:target_id, 'EM-PG-D1', 'ALERT', :payload, now() + interval '5 minutes')",
        {"target_id": targets[0], "payload": b"duplicate"})
    _expect_integrity(engine,
        "INSERT INTO emergency_command (target_id, device_id, kind, original_alert_command_id) "
        "VALUES (:target_id, 'EM-PG-D1', 'STOP', :alert_id)",
        {"target_id": targets[0], "alert_id": alert_id})
    _expect_integrity(engine,
        "INSERT INTO emergency_command (target_id, device_id, kind, original_alert_command_id) "
        "VALUES (:target_id, 'EM-PG-D2', 'STOP', :alert_id)",
        {"target_id": targets[1], "alert_id": alert_id})
    _expect_integrity(engine,
        "INSERT INTO emergency_command (target_id, device_id, kind, payload_bytes, expires_at) "
        "VALUES (:target_id, 'EM-PG-D2', 'ALERT', :payload, now() + interval '5 minutes')",
        {"target_id": targets[1], "payload": b"B" * 61})
    _expect_integrity(engine,
        "INSERT INTO emergency_command_attempt "
        "(command_id, device_id, ordinal, claim_generation, freshness_token, "
        "radio_key_id, signed_frame_sha256, authorized_at, permit_deadline) "
        "VALUES (:command_id, 'EM-PG-D1', 2, 1, :token, 1, :digest, now(), "
        "now() + interval '2 seconds')",
        {"command_id": stop_id, "token": b"12345678", "digest": "c" * 64})
    _expect_integrity(engine,
        "INSERT INTO emergency_acknowledgment "
        "(target_id, method, administrator_id, administrator_at, reason) "
        "VALUES (:target_id, 'ADMIN', :user_id, now(), 'Duplicate action')",
        {"target_id": targets[0], "user_id": user_id})
    _expect_integrity(engine,
        "INSERT INTO emergency_acknowledgment "
        "(target_id, method, device_id, alert_command_id, boot_epoch, "
        "local_event_seq, radio_key_id, authenticated_frame_sha256) "
        "VALUES (:target_id, 'PHYSICAL', 'EM-PG-D1', :alert_id, 1, 1, 1, :digest)",
        {"target_id": targets[0], "alert_id": alert_id, "digest": "b" * 64})
    _expect_integrity(engine,
        "INSERT INTO emergency_acknowledgment "
        "(target_id, method, administrator_id, administrator_at, reason) "
        "VALUES (:target_id, 'ADMIN', :user_id, now(), '')",
        {"target_id": targets[1], "user_id": user_id})
    _expect_integrity(engine,
        "INSERT INTO emergency_acknowledgment "
        "(target_id, method, device_id, alert_command_id, boot_epoch, "
        "local_event_seq, radio_key_id, authenticated_frame_sha256) "
        "VALUES (:target_id, 'PHYSICAL', 'EM-PG-D1', :alert_id, 1, 1, 1, :digest)",
        {"target_id": targets[1], "alert_id": alert_id, "digest": "b" * 64})
    _expect_integrity(engine,
        "UPDATE room_device SET radio_address = 0 WHERE device_id = 'EM-PG-D1'")

    with engine.begin() as connection:
        legacy_id = connection.execute(text(
            "INSERT INTO emergency_broadcast (message_text, created_by) "
            "VALUES ('Legacy', :user_id) RETURNING broadcast_id"
        ), {"user_id": user_id}).scalar_one()
        legacy_target = connection.execute(text(
            "INSERT INTO emergency_broadcast_target (broadcast_id, room_id) "
            "VALUES (:broadcast_id, :room_id) RETURNING target_id"
        ), {"broadcast_id": legacy_id, "room_id": room_ids[0]}).scalar_one()
        blocker_id = connection.execute(text(
            "INSERT INTO emergency_legacy_blocker (target_id, room_id) "
            "VALUES (:target_id, :room_id) RETURNING blocker_id"
        ), {"target_id": legacy_target, "room_id": room_ids[0]}).scalar_one()
    _expect_integrity(engine,
        "UPDATE emergency_legacy_blocker SET state='CLEARED' WHERE blocker_id=:blocker_id",
        {"blocker_id": blocker_id})
    with engine.begin() as connection:
        connection.execute(text(
            "UPDATE emergency_legacy_blocker SET state='CLEARED', evidence_kind='NEVER_SENT', "
            "evidence_reference='test-proof', reason='Reviewed evidence', "
            "cleared_by=:user_id, cleared_at=now() WHERE blocker_id=:blocker_id"
        ), {"user_id": user_id, "blocker_id": blocker_id})
        assert connection.execute(text(
            "SELECT state FROM emergency_legacy_blocker WHERE blocker_id=:blocker_id"
        ), {"blocker_id": blocker_id}).scalar_one() == "CLEARED"
    engine.dispose()

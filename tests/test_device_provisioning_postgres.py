"""DEV-PROV-02 migration and concurrent allocation in a disposable PostgreSQL DB."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from flask_jwt_extended import create_access_token
from flask_migrate import upgrade
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError

from api import register_blueprints
from database import create_app
from database.extensions import db
from database.models.assistance_request import AssistanceRequest
from database.models.device_provisioning import (
    DeviceEnrollment,
    DeviceProvisioningProfile,
)
from database.models.occupancy_event import OccupancyEvent
from database.models.role import Role
from database.models.room import Room
from database.models.room_device import RoomDevice
from database.models.user import User
from database.models.user_session import UserSession
from services.device.provisioning import start_enrollment
from services.device.provisioning_secrets import (
    DirectoryEnrollmentSecrets,
    EnrollmentRadioKeyProvider,
)
from services.device.provisioning_verification import proof_for_testing
from services.errors import ConflictError


@pytest.mark.skipif(os.getenv("DEV_PROV_TEST_POSTGRES") != "1",
                    reason="Explicit disposable PostgreSQL verification required")
def test_device_management_registration_creates_profile_and_preserves_uniqueness(tmp_path):
    """The desktop Add payload must register a PENDING device and its profile."""
    from datetime import UTC, datetime, timedelta

    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.host not in ("localhost", "127.0.0.1"):
        pytest.skip("Disposable PostgreSQL requires a local source instance")
    name = "dev_prov_test_" + uuid4().hex
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    app = None
    try:
        app = create_app({"TESTING": True,
                          "SQLALCHEMY_DATABASE_URI": source.set(database=name),
                          "JWT_SECRET_KEY": "disposable-provisioning-secret-at-least-32-characters",
                          "DEVICE_API_KEY_HASHES": {}, "RATELIMIT_ENABLED": False,
                          "DEVICE_PROVISIONING_API_ENABLED": True,
                          "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": True,
                          "DEVICE_PROVISIONING_SECRET_DIR": str(tmp_path / "private")})
        register_blueprints(app)
        with app.app_context():
            upgrade(directory="migrations", revision="head")
            role = db.session.scalar(select(Role).where(Role.role_name == "ADMIN"))
            admin = User(username="registration-admin", password="test-only",
                         role_id=role.role_id, status="ACTIVE")
            room = Room(room_number="REG-1", room_name="Available room",
                        occupancy_status="AVAILABLE", is_active=True)
            other_room = Room(room_number="REG-2", room_name="Another room",
                              occupancy_status="AVAILABLE", is_active=True)
            db.session.add_all([admin, room, other_room])
            db.session.flush()
            session = UserSession(user_id=admin.user_id,
                                  expires_at=datetime.now(UTC) + timedelta(days=1))
            db.session.add(session)
            db.session.flush()
            token = create_access_token(identity=str(admin.user_id),
                                        additional_claims={"sid": session.session_id})
            room_id, other_room_id = room.room_id, other_room.room_id
            db.session.commit()
        client = app.test_client()
        client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        payload = {"device_id": "REG-PG-1", "device_code": "REG-CODE-1",
                   "device_name": "Simulated node", "room_id": room_id,
                   "device_kind": "SIMULATED"}
        created = client.post("/devices", json=payload)
        assert created.status_code == 201, created.json
        assert created.json["registration_status"] == "PENDING"
        with app.app_context():
            assert db.session.get(DeviceProvisioningProfile, "REG-PG-1").device_kind == "SIMULATED"
            assert db.session.get(RoomDevice, "REG-PG-1").room_id == room_id
            db.session.remove()
        status = client.get("/devices/REG-PG-1/provisioning")
        assert status.status_code == 200, status.json
        assert "ENROLL" in status.json["available_actions"]
        assert not status.json["conflict_reasons"]
        assert client.post("/devices", json={**payload, "room_id": other_room_id}).status_code == 409
        assert client.post("/devices", json={**payload, "device_id": "REG-PG-2",
                                             "room_id": other_room_id}).status_code == 409
        assert client.post("/devices", json={**payload, "device_id": "REG-PG-2",
                                             "device_code": "REG-CODE-2"}).status_code == 409
        with app.app_context():
            assert db.session.scalar(select(db.func.count()).select_from(RoomDevice)) == 1
            assert db.session.scalar(select(db.func.count()).select_from(DeviceProvisioningProfile)) == 1
    finally:
        if app is not None:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        maintenance.dispose()


@pytest.mark.skipif(os.getenv("DEV_PROV_TEST_POSTGRES") != "1",
                    reason="Explicit disposable PostgreSQL verification required")
def test_migration_preserves_history_and_serializes_allocation(tmp_path):
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.host not in ("localhost", "127.0.0.1"):
        pytest.skip("Disposable PostgreSQL requires a local source instance")
    name = "dev_prov_test_" + uuid4().hex
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    app = None
    try:
        app = create_app({"TESTING": True,
                          "SQLALCHEMY_DATABASE_URI": source.set(database=name),
                          "JWT_SECRET_KEY": "disposable-provisioning-secret-at-least-32-characters",
                          "DEVICE_API_KEY_HASHES": {}, "RATELIMIT_ENABLED": False,
                          "DEVICE_PROVISIONING_API_ENABLED": True,
                          "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": True,
                          "DEVICE_PROVISIONING_SECRET_DIR": str(tmp_path / "private")})
        register_blueprints(app)
        with app.app_context():
            upgrade(directory="migrations", revision="e5f1a1b2c3d4")
            role = db.session.scalar(select(Role).where(Role.role_name == "ADMIN"))
            admin = User(username="dev-prov-admin", password="test-only",
                         role_id=role.role_id, status="ACTIVE")
            db.session.add(admin)
            rooms = [Room(room_number=f"P{n}", room_name=f"Test {n}",
                          occupancy_status="AVAILABLE", is_active=True)
                     for n in range(1, 4)]
            db.session.add_all(rooms)
            db.session.flush()
            devices = [RoomDevice(device_id=f"PROV-P{n}", room_id=rooms[n - 1].room_id,
                                  device_code=f"PROV-PC{n}", registration_status="PENDING")
                       for n in range(1, 4)]
            db.session.add_all(devices)
            db.session.flush()
            db.session.add(OccupancyEvent(room_id=rooms[2].room_id, device_id="PROV-P3",
                                          event_type="STATUS_REPORTED",
                                          occupancy_status="AVAILABLE"))
            db.session.add(AssistanceRequest(room_id=rooms[2].room_id,
                                             device_id="PROV-P3", status="PENDING"))
            db.session.commit()
            actor = admin.user_id
            original = {table: db.session.scalar(text(f"SELECT count(*) FROM {table}"))
                        for table in ("room", "room_device", "users", "occupancy_event",
                                      "assistance_request", "emergency_broadcast",
                                      "emergency_broadcast_target")}
            db.session.remove()  # release read locks before the new DDL migration
            upgrade(directory="migrations", revision="head")
            assert db.session.scalar(text("SELECT version_num FROM alembic_version")) \
                == "f4e8c2a19b67"
            for table, count in original.items():
                assert db.session.scalar(text(f"SELECT count(*) FROM {table}")) == count
            with db.engine.connect() as connection:
                drift = compare_metadata(MigrationContext.configure(connection), db.metadata)
            assert drift == [], drift
            db.session.remove()

        store = DirectoryEnrollmentSecrets(tmp_path / "private")
        app.config["EM1_RADIO_KEY_PROVIDER"] = EnrollmentRadioKeyProvider(store)

        def enroll(device_id):
            with app.app_context():
                result = start_enrollment(device_id, actor_id=actor,
                                          idempotency_key=f"concurrent-{device_id}",
                                          device_kind="SIMULATED", secret_store=store)
                db.session.remove()
                return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(enroll, "PROV-P1")
            second = pool.submit(enroll, "PROV-P2")
            results = (first.result(timeout=15), second.result(timeout=15))
        assert results[0]["radio_address"] != results[1]["radio_address"]
        with app.app_context():
            assert db.session.scalar(select(db.func.count()).select_from(DeviceEnrollment)) == 2
            room = Room(room_number="P4", room_name="Race room",
                        occupancy_status="AVAILABLE", is_active=True)
            db.session.add(room)
            db.session.flush()
            db.session.add(RoomDevice(device_id="PROV-P4", room_id=room.room_id,
                                      device_code="PROV-PC4", registration_status="PENDING"))
            db.session.commit()
            db.session.remove()

        def race(key):
            with app.app_context():
                try:
                    start_enrollment("PROV-P4", actor_id=actor,
                                     idempotency_key=key, device_kind="SIMULATED",
                                     secret_store=store)
                    return "created"
                except ConflictError:
                    return "conflict"
                finally:
                    db.session.remove()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = (pool.submit(race, "race-one"), pool.submit(race, "race-two"))
            assert {item.result(timeout=15) for item in outcomes} == {"created", "conflict"}

        with app.app_context():
            from datetime import UTC, datetime, timedelta

            user_role = db.session.scalar(select(Role).where(Role.role_name == "USER"))
            non_admin = User(username="dev-prov-user", password="test-only",
                             role_id=user_role.role_id, status="ACTIVE")
            db.session.add(non_admin)
            session = UserSession(user_id=actor,
                                  expires_at=datetime.now(UTC) + timedelta(days=1))
            db.session.add(session)
            db.session.flush()
            token = create_access_token(identity=str(actor),
                                        additional_claims={"sid": session.session_id})
            user_session = UserSession(user_id=non_admin.user_id,
                                       expires_at=datetime.now(UTC) + timedelta(days=1))
            db.session.add(user_session)
            db.session.flush()
            user_token = create_access_token(identity=str(non_admin.user_id),
                                             additional_claims={"sid": user_session.session_id})
            db.session.commit()
            db.session.remove()
        client = app.test_client()
        assert client.get("/devices/PROV-P1/provisioning").status_code == 401
        client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {user_token}"
        assert client.get("/devices/PROV-P1/provisioning").status_code == 403
        client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        assert client.get("/devices/PROV-P1/provisioning").status_code == 200
        replay = client.post("/devices/PROV-P1/enrollments",
                             json={"device_kind": "SIMULATED"},
                             headers={"Idempotency-Key": "concurrent-PROV-P1"})
        assert replay.status_code == 200
        enrollment_id = replay.json["enrollment_id"]
        base = f"/devices/PROV-P1/enrollments/{enrollment_id}"
        assert client.post(base + "/activate", json={}).status_code == 409
        assert client.patch("/devices/PROV-P1",
                            json={"registration_status": "REGISTERED"}).status_code == 409
        assert client.post(base + "/configuration",
                           json={"reference": "pg-simulator"}).status_code == 200
        for purpose in ("HTTP", "RADIO"):
            challenge = client.post(base + "/challenges", json={"purpose": purpose})
            assert challenge.status_code == 200
            with app.app_context():
                enrollment = db.session.get(DeviceEnrollment, enrollment_id)
                material = store.get(enrollment.secret_ref)
                db.session.remove()
            body = {"challenge_id": challenge.json["challenge_id"],
                    "nonce_hex": challenge.json["nonce_hex"],
                    "proof_hex": proof_for_testing(material, device_id="PROV-P1",
                                                   enrollment_id=enrollment_id,
                                                   purpose=purpose,
                                                   nonce_hex=challenge.json["nonce_hex"])}
            assert client.post(f"/devices/PROV-P2/enrollments/{enrollment_id}/proofs",
                               json=body).status_code == 404
            assert client.post(base + "/proofs", json=body).json["verified"] is True
            assert client.post(base + "/proofs", json=body).status_code == 409
        assert client.post(base + "/activate", json={}).status_code == 200
        assert client.get("/devices/PROV-P1/provisioning").json["em1_eligible"] is True

        engine = create_engine(source.set(database=name))
        with engine.begin() as connection:
            connection.execute(text(
                "UPDATE device_http_credential SET state='ACTIVE' "
                "WHERE device_id='PROV-P1' AND version=1"))
            connection.execute(text(
                "UPDATE emergency_radio_key_version SET state='ACTIVE' "
                "WHERE device_id='PROV-P1' AND key_id=1"))
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO device_http_credential "
                "(device_id, version, credential_hash, state) "
                "VALUES ('PROV-P1', 2, :digest, 'ACTIVE')"), {"digest": "a" * 64})
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO device_http_credential "
                "(device_id, version, credential_hash, state) "
                "VALUES ('PROV-P1', 1, :digest, 'STAGED')"), {"digest": "c" * 64})
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO emergency_radio_key_version (device_id, key_id, state) "
                "VALUES ('PROV-P1', 2, 'ACTIVE')"))
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO device_enrollment "
                "(device_id, actor_id, action, device_kind, stage, idempotency_key, "
                "request_fingerprint, radio_address, radio_key_id, http_version, secret_ref) "
                "VALUES ('PROV-P2', :actor, 'ROTATE', 'SIMULATED', 'REQUESTED', "
                "'duplicate-open', :fingerprint, 2, 2, 2, :ref)"),
                {"actor": actor, "fingerprint": "b" * 64, "ref": str(uuid4())})
        engine.dispose()
    finally:
        if app is not None:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        maintenance.dispose()

"""Dynamic onboarding and EM1 traffic on a disposable PostgreSQL instance."""

import hashlib
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import requests
from flask_jwt_extended import create_access_token
from flask_migrate import upgrade
from sqlalchemy import create_engine, select, text
from werkzeug.serving import make_server

from api import register_blueprints
from database import create_app
from database.extensions import db
from database.models.assistance_request import AssistanceRequest
from database.models.device_provisioning import DeviceEnrollment
from database.models.occupancy_event import OccupancyEvent
from database.models.role import Role
from database.models.room import Room
from database.models.room_device import RoomDevice
from database.models.user import User
from database.models.user_session import UserSession
from node_simulator import NodeSimulator
from services.device.provisioning import (
    activate_enrollment,
    issue_configuration,
    start_enrollment,
)
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from simulation import development, dynamic, dynamic_runtime


def _until(check, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    assert check()


@pytest.mark.skipif(os.getenv("DEV_PROV_TEST_POSTGRES") != "1",
                    reason="Explicit disposable PostgreSQL verification required")
def test_dynamic_onboarding_emergency_rotation_and_restart(tmp_path, monkeypatch):
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.host not in ("localhost", "127.0.0.1"):
        pytest.skip("Disposable PostgreSQL requires a local source instance")
    name = "dev_prov_dynamic_" + uuid4().hex
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    app = None
    server = None
    thread = None
    runtime = None
    try:
        identity = {"database": name, "host": source.host,
                    "port": source.port or 5432}
        secret_dir = tmp_path / "secrets"
        agent_file = tmp_path / "agent" / "pairing.json"
        monkeypatch.setattr(dynamic, "agent_path", lambda: agent_file)
        monkeypatch.setenv("EM1_DEV_STATE_PATH", str(tmp_path / "node-state"))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        app = create_app({"TESTING": False,
                          "SQLALCHEMY_DATABASE_URI": source.set(database=name),
                          "JWT_SECRET_KEY": "dynamic-pg-test-secret-at-least-32-characters",
                          "DEVICE_API_KEY_HASHES": {}, "RATELIMIT_ENABLED": False,
                          "DEVICE_PROVISIONING_API_ENABLED": True,
                          "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": True,
                          "DEVICE_PROVISIONING_SECRET_DIR": str(secret_dir)})
        register_blueprints(app)
        with app.app_context():
            upgrade(directory="migrations", revision="head")
            role = db.session.scalar(select(Role).where(Role.role_name == "ADMIN"))
            admin = User(username="dynamic-pg-admin", password="test-only",
                         role_id=role.role_id, status="ACTIVE")
            db.session.add(admin)
            rooms = [Room(room_number=str(101 + n), room_name=f"Dynamic {n}",
                          occupancy_status="AVAILABLE", is_active=True)
                     for n in range(2)]
            db.session.add_all(rooms)
            db.session.flush()
            for n, room in enumerate(rooms, 1):
                db.session.add(RoomDevice(device_id=f"DYNAMIC-{n}", room_id=room.room_id,
                                          device_code=f"DYNAMIC-CODE-{n}",
                                          registration_status="PENDING"))
            db.session.commit()
            actor = admin.user_id
            selected_room = rooms[0].room_id
            login_session = UserSession(user_id=actor,
                expires_at=datetime.now(UTC) + timedelta(days=1))
            db.session.add(login_session)
            db.session.flush()
            token = create_access_token(identity=str(actor),
                                        additional_claims={"sid": login_session.session_id})
            db.session.commit()
            db.session.remove()
        monkeypatch.setenv("EM1_DEV_DYNAMIC_ENABLED", "1")
        monkeypatch.setattr(development, "enabled", lambda: True)
        monkeypatch.setattr(development, "_database_identity", lambda: identity)
        assert development.configure_app(app) is True
        fingerprint = hashlib.sha256(bytes.fromhex(
            dynamic.load_agent(identity)["agent_secret"])).hexdigest()

        store = DirectoryEnrollmentSecrets(secret_dir)

        def prepare(device_id, key, action="ENROLL"):
            with app.app_context():
                enrollment = start_enrollment(device_id, actor_id=actor,
                    idempotency_key=key, device_kind="SIMULATED", action=action,
                    secret_store=store)
                issue_configuration(enrollment["enrollment_id"], actor_id=actor,
                    reference=f"simulated-install-{key}", secret_store=store)
                db.session.remove()
                return enrollment["enrollment_id"]

        first_enrollment = prepare("DYNAMIC-1", "first")
        server = make_server("127.0.0.1", 0, app, threaded=True)
        base = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever,
                                  name="dynamic-pg-http", daemon=True)
        thread.start()
        monkeypatch.setattr(dynamic_runtime, "create_app", lambda: app)
        monkeypatch.setattr(dynamic_runtime, "_database_identity", lambda: identity)
        monkeypatch.setattr(dynamic_runtime, "_base_url", lambda: base)
        runtime = dynamic_runtime.DynamicDevelopmentRuntime(NodeSimulator, 1).start()
        with app.app_context():
            assert db.session.get(DeviceEnrollment, first_enrollment).stage == "VERIFIED"
            activate_enrollment(first_enrollment, actor_id=actor, secret_store=store)
            db.session.remove()
        runtime.refresh_once()
        first_node = runtime.nodes["101"]
        first_epoch = first_node.state["epoch"]

        def reporting_ready():
            with app.app_context():
                device = db.session.get(RoomDevice, "DYNAMIC-1")
                ready = device.current_status == "ONLINE" and db.session.scalar(
                    select(db.func.count()).select_from(OccupancyEvent).where(
                        OccupancyEvent.device_id == "DYNAMIC-1")) > 0
                db.session.remove()
                return ready

        _until(reporting_ready, seconds=5)
        runtime.upstream.update_node("101", "occupancy", "OCCUPIED")
        runtime.upstream.update_node("101", "assistance", "REQUESTED")

        def occupancy_and_help_ready():
            with app.app_context():
                room = db.session.get(Room, selected_room)
                help_count = db.session.scalar(select(db.func.count()).select_from(
                    AssistanceRequest).where(AssistanceRequest.device_id == "DYNAMIC-1"))
                ready = room.occupancy_status == "OCCUPIED" and help_count == 1
                db.session.remove()
                return ready

        _until(occupancy_and_help_ready, seconds=5)
        second_enrollment = prepare("DYNAMIC-2", "second")
        runtime.refresh_once()
        assert runtime.nodes["101"] is first_node
        assert first_node.state["epoch"] == first_epoch
        with app.app_context():
            assert db.session.get(DeviceEnrollment, second_enrollment).stage == "VERIFIED"
            activate_enrollment(second_enrollment, actor_id=actor, secret_store=store)
            db.session.remove()
        runtime.refresh_once()
        assert len(runtime.nodes) == 2
        headers = {"Authorization": "Bearer " + token,
                   "Idempotency-Key": "dynamic-publish"}
        created = requests.post(base + "/api/admin/em1/simulator/broadcasts",
            json={"message_text": "Evacuate", "target_room_ids": [selected_room]},
            headers=headers, timeout=3)
        assert created.status_code == 201, created.text
        broadcast_id = created.json()["broadcast_id"]

        def detail():
            response = requests.get(base + f"/api/admin/em1/broadcasts/{broadcast_id}",
                                    headers={"Authorization": "Bearer " + token}, timeout=3)
            return response.json() if response.status_code == 200 else {}

        _until(lambda: first_node.alarm and detail().get("targets", [{}])[0].get(
            "delivery_status") == "ACKNOWLEDGED")
        runtime.upstream.update_node("101", "assistance", first_node.press_button())
        assert first_node.alarm
        assert detail()["targets"][0]["reservation_state"] == "UNRESOLVED"
        resolved = requests.post(
            base + f"/api/admin/em1/broadcasts/{broadcast_id}/resolve-all",
            json={"reason": "dynamic acceptance"},
            headers={"Authorization": "Bearer " + token,
                     "Idempotency-Key": "dynamic-resolve"}, timeout=3)
        assert resolved.status_code == 200, resolved.text
        _until(lambda: not first_node.alarm and detail().get("targets", [{}])[0].get(
            "reservation_state") == "RELEASED")
        assert detail()["targets"][0]["termination_evidence"] == "STOP_ACK"
        assert first_node.state["tombstones"]
        runtime.restart_node("101")
        assert runtime.nodes["101"].state["epoch"] == first_epoch + 1
        assert runtime.nodes["101"].state["tombstones"] == first_node.state["tombstones"]
        rotation = prepare("DYNAMIC-1", "rotation", action="ROTATE")
        runtime.refresh_once()
        with app.app_context():
            assert db.session.get(DeviceEnrollment, rotation).stage == "VERIFIED"
            activate_enrollment(rotation, actor_id=actor, secret_store=store)
            db.session.remove()
        runtime.refresh_once()
        assert runtime.nodes["101"].key_id == 2
        assert runtime.runtime.devices["DYNAMIC-1"].device_key != ""
        assert runtime.nodes["102"].state["epoch"] == 1
        with app.app_context():
            assert db.session.scalar(text("SELECT count(*) FROM room_device")) == 2
            assert db.session.scalar(text(
                "SELECT count(*) FROM emergency_broadcast WHERE protocol_mode <> 'EM1'")) == 0
            db.session.remove()
        assert hashlib.sha256(bytes.fromhex(dynamic.load_agent(identity)["agent_secret"])).hexdigest() \
            == fingerprint
    finally:
        if runtime is not None:
            runtime.stop()
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        if app is not None:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        maintenance.dispose()

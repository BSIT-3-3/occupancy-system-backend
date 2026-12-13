"""Development provisioning checks on disposable in-memory database state."""

import json
import os
from uuid import uuid4

import pytest
from flask_migrate import upgrade
from sqlalchemy import create_engine, text

from api import register_blueprints
from database import create_app
from database.extensions import db
from database.models.emergency_broadcast import EmergencyRadioKeyVersion
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.security.device_auth import hash_device_key
from simulation import dev_runtime, development
from simulation.access import simulation_enabled


@pytest.fixture
def development_app(monkeypatch, tmp_path):
    app = create_app({"TESTING": False, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                      "JWT_SECRET_KEY": "isolated-development-test-secret-at-least-32-chars",
                      "DEVICE_API_KEY_HASHES": {"D1": hash_device_key("test-http-key")},
                      "RATELIMIT_ENABLED": False})
    monkeypatch.setenv("EM1_DEV_DYNAMIC_ENABLED", "0")
    with app.app_context():
        db.create_all()
        room = Room(room_number="101", room_name="Test room",
                    occupancy_status="AVAILABLE", is_active=True)
        db.session.add(room)
        db.session.flush()
        db.session.add(RoomDevice(device_id="D1", device_code="D1-CODE", room_id=room.room_id,
                                  registration_status="REGISTERED"))
        db.session.commit()
        yield app
        db.session.remove()
        db.drop_all()
    monkeypatch.setattr(development, "manifest_path", lambda: tmp_path / "private.json")


def _configured(monkeypatch, app, tmp_path):
    monkeypatch.setattr(development, "create_app", lambda: app)
    monkeypatch.setattr(development, "_database_identity", lambda: {
        "database": "em1_dev_test_disposable", "host": "localhost", "port": 5432})
    monkeypatch.setattr(development, "manifest_path", lambda: tmp_path / "private.json")
    monkeypatch.setenv("DEVICE_KEY_101", "test-http-key")


def test_explicit_mode_and_no_ordinary_publication_route(development_app, monkeypatch):
    monkeypatch.setenv("EM1_DEV_SIMULATION_ENABLED", "0")
    assert development.configure_app(development_app) is False
    assert not any(rule.rule == "/api/admin/em1/simulator/broadcasts"
                   for rule in development_app.url_map.iter_rules())
    with development_app.app_context():
        development_app.config["EM1_SIMULATION_API_ENABLED"] = True
        assert not simulation_enabled(publication=True)
        development_app.config["EM1_DEV_SIMULATION_ACTIVE"] = True
        development_app.config["EM1_DEV_PROVISIONED_DEVICE_IDS"] = frozenset({"D1"})
        assert simulation_enabled(publication=True)
        assert development_app.testing is False


def test_inspection_rejects_address_collision_credential_and_registration(
        development_app, monkeypatch):
    monkeypatch.setenv("DEVICE_KEY_101", "test-http-key")
    with development_app.app_context():
        other = Room(room_number="102", room_name="Other room",
                     occupancy_status="AVAILABLE", is_active=True)
        db.session.add(other)
        db.session.flush()
        db.session.add(RoomDevice(device_id="D2", device_code="D2-CODE", room_id=other.room_id,
                                  registration_status="REGISTERED", radio_address=101))
        db.session.commit()
    with pytest.raises(ValueError, match="assigned to another device"):
        development.inspect_devices(development_app, ["D1"])
    with development_app.app_context():
        other_device = db.session.get(RoomDevice, "D2")
        other_device.radio_address = None
        db.session.commit()
    assert development.inspect_devices(development_app, ["D1"])[0]["radio_address"] == 101
    monkeypatch.delenv("DEVICE_KEY_101")
    with pytest.raises(ValueError, match="credential"):
        development.inspect_devices(development_app, ["D1"])
    monkeypatch.setenv("DEVICE_KEY_101", "test-http-key")
    with development_app.app_context():
        db.session.get(RoomDevice, "D1").registration_status = "PENDING"
        db.session.commit()
    with pytest.raises(ValueError, match="registered"):
        development.inspect_devices(development_app, ["D1"])


def test_apply_is_audited_private_and_repeated_without_new_write(
        development_app, monkeypatch, tmp_path, capsys):
    _configured(monkeypatch, development_app, tmp_path)
    report = development.provision(["D1"], apply=False)
    assert report[0]["already_provisioned"] is False
    assert not development.manifest_path().exists()
    development.provision(["D1"], apply=True)
    manifest = json.loads(development.manifest_path().read_text(encoding="utf-8"))
    assert len(bytes.fromhex(manifest["nodes"][0]["radio_key"])) == 32
    assert manifest["nodes"][0]["radio_key"] not in capsys.readouterr().out
    with development_app.app_context():
        device = db.session.get(RoomDevice, "D1")
        assert (device.radio_address, device.radio_key_id) == (101, 1)
        assert db.session.get(EmergencyRadioKeyVersion, ("D1", 1)).state == "ACTIVE"
    development.provision(["D1"], apply=True)
    assert json.loads(development.manifest_path().read_text(encoding="utf-8")) == manifest


def test_failed_commit_keeps_manifest_and_fails_closed(
        development_app, monkeypatch, tmp_path):
    _configured(monkeypatch, development_app, tmp_path)
    original_commit = db.session.commit

    def failed_commit():
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(db.session, "commit", failed_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        development.provision(["D1"], apply=True)
    monkeypatch.setattr(db.session, "commit", original_commit)
    assert development.manifest_path().exists()
    with development_app.app_context():
        assert db.session.get(RoomDevice, "D1").radio_address is None
    with pytest.raises(ValueError, match="pairing changed"):
        development.provision(["D1"], apply=True)


def test_interrupted_or_mismatched_manifest_fails_closed(
        development_app, monkeypatch, tmp_path):
    _configured(monkeypatch, development_app, tmp_path)
    path = development.manifest_path()
    path.write_text('{"version":1,"database_identity":{"database":"wrong"}}',
                    encoding="utf-8")
    with pytest.raises(ValueError, match="identity"):
        development.provision(["D1"], apply=True)
    with development_app.app_context():
        assert db.session.get(RoomDevice, "D1").radio_address is None


def test_existing_radio_identity_cannot_receive_new_dummy_key(
        development_app, monkeypatch, tmp_path):
    _configured(monkeypatch, development_app, tmp_path)
    with development_app.app_context():
        device = db.session.get(RoomDevice, "D1")
        device.radio_address = 101
        device.radio_key_id = 1
        db.session.add(EmergencyRadioKeyVersion(device_id="D1", key_id=1, state="ACTIVE"))
        db.session.commit()
    with pytest.raises(ValueError, match="matching manifest"):
        development.provision(["D1"], apply=True)
    assert not development.manifest_path().exists()


def test_configured_server_registers_only_simulation_and_fences_other_devices(
        development_app, monkeypatch, tmp_path):
    _configured(monkeypatch, development_app, tmp_path)
    development.provision(["D1"], apply=True)
    register_blueprints(development_app)
    monkeypatch.setattr(development, "enabled", lambda: True)
    assert development.configure_app(development_app) is True
    assert development_app.testing is False
    paths = {rule.rule for rule in development_app.url_map.iter_rules()}
    assert "/api/admin/em1/simulator/broadcasts" in paths
    assert "/api/admin/em1/broadcasts" in paths
    client = development_app.test_client()
    assert client.post("/api/admin/em1/simulator/broadcasts").status_code == 401
    assert client.get("/api/gateway/devices/D2/emergency-commands/available").status_code == 404


def test_loopback_and_database_pairing_must_match(development_app, monkeypatch, tmp_path):
    _configured(monkeypatch, development_app, tmp_path)
    development.provision(["D1"], apply=True)
    monkeypatch.setenv("BACKEND_URL", "http://example.org:5000")
    with pytest.raises(ValueError, match="loopback"):
        dev_runtime._base_url()
    monkeypatch.setenv("BACKEND_URL", "http://127.0.0.1:5000")
    assert dev_runtime._base_url() == "http://127.0.0.1:5000"
    monkeypatch.setattr(development, "_database_identity", lambda: {
        "database": "different_database", "host": "localhost", "port": 5432})
    with pytest.raises(ValueError, match="identity"):
        development.load_manifest(development_app)


@pytest.mark.skipif(os.getenv("DEV_EM1_TEST_POSTGRES") != "1",
                    reason="Explicit disposable PostgreSQL test database required")
def test_postgres_disposable_provisioning_transaction(monkeypatch, tmp_path):
    source_app = create_app()
    source_url = source_app.config["SQLALCHEMY_DATABASE_URI"]
    if source_url.host not in ("localhost", "127.0.0.1"):
        pytest.skip("Disposable PostgreSQL test requires local database host")
    database_name = "em1_dev_test_" + uuid4().hex
    maintenance = create_engine(source_url.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    test_app = None
    try:
        test_app = create_app({"TESTING": False,
                               "SQLALCHEMY_DATABASE_URI": source_url.set(database=database_name),
                               "DEVICE_API_KEY_HASHES": {"D1": hash_device_key("pg-http-key")},
                               "RATELIMIT_ENABLED": False})
        with test_app.app_context():
            upgrade(directory="migrations", revision="head")
            room = Room(room_number="909", room_name="Disposable room",
                        occupancy_status="OCCUPIED", is_active=True)
            db.session.add(room)
            db.session.flush()
            db.session.add(RoomDevice(device_id="D1", device_code="PG-D1", room_id=room.room_id,
                                      registration_status="REGISTERED"))
            db.session.commit()
        monkeypatch.setattr(development, "create_app", lambda: test_app)
        monkeypatch.setattr(development, "_database_identity", lambda: {
            "database": database_name, "host": "localhost", "port": source_url.port or 5432})
        monkeypatch.setattr(development, "manifest_path", lambda: tmp_path / "private.json")
        monkeypatch.setenv("DEVICE_KEY_909", "pg-http-key")
        assert development.provision(["D1"], apply=False)[0]["already_provisioned"] is False
        development.provision(["D1"], apply=True)
        development.provision(["D1"], apply=True)
        with test_app.app_context():
            row = db.session.get(RoomDevice, "D1")
            assert (row.radio_address, row.radio_key_id) == (909, 1)
            assert row.room.occupancy_status == "OCCUPIED"
            assert db.session.scalar(text(
                "SELECT count(*) FROM activity_log WHERE event_type='EM1_DEV_DEVICE_PROVISIONED'")) == 1
            db.session.remove()
    finally:
        if test_app is not None:
            with test_app.app_context():
                db.session.remove()
                db.engine.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
        maintenance.dispose()

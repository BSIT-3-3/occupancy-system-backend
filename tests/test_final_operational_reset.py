"""Reset gates and disposable PostgreSQL execution; never use the live database."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from flask_migrate import upgrade
from sqlalchemy import create_engine, text

from database import create_app
from tools import final_operational_reset as reset


def test_reset_requires_no_unresolved_emergency_or_outstanding_command():
    snapshot = {"database": {"unresolved_targets": 0,
                             "blocking_commands": [],
                             "active_administrators": 1}}
    reset._require_safe(snapshot)
    snapshot["database"]["unresolved_targets"] = 1
    with pytest.raises(RuntimeError, match="Unresolved emergency"):
        reset._require_safe(snapshot)
    snapshot["database"]["unresolved_targets"] = 0
    snapshot["database"]["blocking_commands"] = [{"command_id": 1}]
    with pytest.raises(RuntimeError, match="outstanding command"):
        reset._require_safe(snapshot)
    snapshot["database"]["blocking_commands"] = []
    snapshot["database"]["active_administrators"] = 0
    with pytest.raises(RuntimeError, match="administrator"):
        reset._require_safe(snapshot)


def test_verified_backup_rejects_wrong_database_or_checksum(tmp_path):
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "database.dump").write_bytes(b"database")
    (backup / "private.zip").write_bytes(b"private")
    (backup / "backup.json").write_text(json.dumps({
        "database_name": "test", "database_host": "localhost",
        "database_port": 5432, "revision": reset.REVISION,
        "restore_verified": True, "database_sha256": "bad",
        "private_sha256": "bad"}), encoding="utf-8")
    from sqlalchemy.engine import URL

    url = URL.create("postgresql+psycopg", username="test", host="localhost",
                     port=5432, database="test")
    with pytest.raises(RuntimeError, match="checksum"):
        reset._verified_backup(backup, url)
    with pytest.raises(RuntimeError, match="identity"):
        reset._verified_backup(backup, url.set(database="another"))


@pytest.mark.skipif(os.getenv("FINAL_RESET_TEST_POSTGRES_ISOLATED") != "1",
                    reason="Explicit disposable PostgreSQL testing was not enabled")
def test_reset_and_restore_verification_on_disposable_postgres(tmp_path, monkeypatch):
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.host not in ("localhost", "127.0.0.1"):
        pytest.skip("A local PostgreSQL instance is required")
    name = "final_reset_test_" + uuid4().hex[:16]
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    test_engine = None
    try:
        with maintenance.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        test_url = source.set(database=name)
        app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": test_url})
        with app.app_context():
            upgrade(directory="migrations", revision=reset.REVISION)
        test_engine = create_engine(test_url)
        with test_engine.begin() as connection:
            role = connection.scalar(text(
                "SELECT role_id FROM role WHERE role_name = 'ADMIN'"))
            connection.execute(text(
                "INSERT INTO users (username, password, role_id, status) "
                "VALUES ('reset-test-admin', 'hash-preserved', :role, 'ACTIVE')"),
                {"role": role})
            room = connection.execute(text(
                "INSERT INTO room (room_number, room_name, occupancy_status, is_active) "
                "VALUES ('R-1', 'Reset test room', 'AVAILABLE', true) RETURNING room_id"
            )).scalar_one()
            connection.execute(text(
                "INSERT INTO room_device (device_id, room_id, device_code, "
                "registration_status) VALUES ('RESET-DEV', :room, 'RESET-CODE', 'REGISTERED')"
            ), {"room": room})
            connection.execute(text(
                "INSERT INTO activity_log (category, event_type, resource_type, details) "
                "VALUES ('AUDIT', 'BEFORE_RESET', 'database', '{}'::json)"))
        secret_dir = tmp_path / "secrets"
        manifest_dir = tmp_path / "manifests"
        secret_dir.mkdir()
        manifest_dir.mkdir()
        secret = secret_dir / "orphan.json"
        manifest = manifest_dir / "physical-gateway-RESET-DEV.json"
        secret.write_text("{}", encoding="utf-8")
        manifest.write_text(json.dumps({"device_id": "RESET-DEV"}), encoding="utf-8")
        env_file = tmp_path / "backend.env"
        agent = tmp_path / "agent.json"
        env_file.write_text("test only", encoding="utf-8")
        agent.write_text("{}", encoding="utf-8")
        private_files = {"backend.env": env_file, "agent/em1-dynamic-agent.json": agent,
                         "enrollment-secrets/orphan.json": secret,
                         "gateway-manifests/physical-gateway-RESET-DEV.json": manifest}
        app.config["DEVICE_PROVISIONING_SECRET_DIR"] = str(secret_dir)
        app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"] = str(manifest_dir)
        monkeypatch.setattr(reset, "_private_inventory", lambda _app: private_files)
        with test_engine.connect() as connection:
            snapshot = reset._snapshot(connection, private_files)
        reset._require_safe(snapshot)
        pg_bin = Path(r"C:\Program Files\PostgreSQL\18\bin") if os.name == "nt" else None
        backup = reset._backup(app, test_url, snapshot, private_files,
                               tmp_path / "backups", pg_bin)
        assert reset._verified_backup(backup, test_url)["restore_verified"] is True
        real_text = reset.text

        def fail_after_file_staging(statement):
            return real_text("SELECT 1 / 0") if statement.startswith("TRUNCATE TABLE ") \
                else real_text(statement)

        monkeypatch.setattr(reset, "text", fail_after_file_staging)
        with pytest.raises(Exception, match="division by zero"):
            reset._apply(test_engine, app, snapshot["fingerprint"], backup)
        monkeypatch.setattr(reset, "text", real_text)
        assert secret.exists() and manifest.exists()
        assert not (backup / "quarantine").exists()
        with test_engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM room_device")) == 1
        result = reset._apply(test_engine, app, snapshot["fingerprint"], backup)
        assert result["quarantined_private_files"] == 2
        assert not secret.exists() and not manifest.exists()
        assert env_file.exists() and agent.exists()
        with test_engine.connect() as connection:
            after = reset._database_snapshot(connection)
            assert after["counts"]["room"] == 0
            assert after["counts"]["room_device"] == 0
            assert after["counts"]["users"] == 1
            assert after["counts"]["activity_log"] == 1
            assert connection.scalar(text("SELECT password FROM users")) == "hash-preserved"
        with pytest.raises(RuntimeError, match="already has a reset quarantine"):
            reset._apply(test_engine, app, snapshot["fingerprint"], backup)
    finally:
        if test_engine is not None:
            test_engine.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        maintenance.dispose()

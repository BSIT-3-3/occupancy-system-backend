"""One-time, backup-gated cleanup of non-activated local development devices."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from sqlalchemy import bindparam, create_engine, text

from database import create_app
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from tools.phase7_backup import EXPECTED_REVISION, POSTGRES_BIN

# Reviewed on 2026-12-14. Abort if the device lifecycle inventory changes.
EXPECTED_REMOVE = frozenset({
    "DEV001", "DEV002", "DEV003", "DEV004", "DEV005", "DEV006", "DEV007",
    "DEV012", "DEV014", "DEV15",
})
EXPECTED_KEEP = frozenset({
    "DEV008", "DEV009", "DEV010", "DEV011", "DEV13", "DEV500",
})


def _in(sql):
    return text(sql).bindparams(bindparam("ids", expanding=True))


def _fetch_devices(connection):
    rows = connection.execute(text(
        "SELECT d.device_id, d.registration_status, p.device_kind, "
        "count(e.enrollment_id) FILTER (WHERE e.stage='ACTIVE' "
        "AND e.activated_at IS NOT NULL) AS active_enrollments "
        "FROM room_device d LEFT JOIN device_provisioning_profile p "
        "ON p.device_id=d.device_id LEFT JOIN device_enrollment e "
        "ON e.device_id=d.device_id GROUP BY d.device_id, d.registration_status, "
        "p.device_kind ORDER BY d.device_id"
    )).all()
    keep = {row.device_id for row in rows if row.registration_status == "REGISTERED"
            and row.active_enrollments == 1 and row.device_kind in ("PHYSICAL", "SIMULATED")}
    remove = {row.device_id for row in rows} - keep
    if keep != EXPECTED_KEEP or remove != EXPECTED_REMOVE:
        raise RuntimeError("Device lifecycle inventory changed; cleanup stopped")
    return sorted(keep), sorted(remove)


def _guard_dependencies(connection, remove):
    params = {"ids": remove}
    for table, column in (
        ("emergency_broadcast_target", "recipient_device_id"),
        ("emergency_command", "device_id"),
        ("emergency_command_attempt", "device_id"),
        ("emergency_acknowledgment", "device_id"),
    ):
        count = connection.scalar(_in(
            f"SELECT count(*) FROM {table} WHERE {column} IN :ids"), params)
        if count:
            raise RuntimeError(f"Emergency evidence references a removal candidate in {table}")
    pending = connection.scalar(_in(
        "SELECT count(*) FROM assistance_request WHERE device_id IN :ids "
        "AND status <> 'RESOLVED'"), params)
    if pending:
        raise RuntimeError("Unresolved assistance references a removal candidate")


def _legacy_mapping_update(app, remove):
    path = Path(__file__).resolve().parents[1] / ".env"
    original = path.read_bytes()
    file_mapping = json.loads(dotenv_values(path).get("DEVICE_API_KEY_HASHES") or "{}")
    runtime_mapping = app.config.get("DEVICE_API_KEY_HASHES", {})
    if set(file_mapping) != set(runtime_mapping) or set(file_mapping) - set(remove):
        raise RuntimeError("Legacy credential mapping changed or includes a retained device")
    if not file_mapping:
        return path, original, original
    text_env = original.decode("utf-8")
    pattern = re.compile(r"(?m)^DEVICE_API_KEY_HASHES=[^\r\n]*(\r?\n|$)")
    matches = list(pattern.finditer(text_env))
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one legacy credential mapping line")
    updated = pattern.sub(lambda match: "DEVICE_API_KEY_HASHES={}" + match.group(1),
                          text_env).encode("utf-8")
    return path, original, updated


def _file_pairs(app, connection, keep, remove):
    secret_root = Path(app.config["DEVICE_PROVISIONING_SECRET_DIR"]).resolve()
    manifest_root = Path(app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"]).resolve()
    if not secret_root.is_dir() or not manifest_root.is_dir():
        raise RuntimeError("Private provisioning directories are unavailable")
    rows = connection.execute(text(
        "SELECT e.device_id, e.enrollment_id, e.secret_ref, e.stage, e.activated_at, "
        "e.http_verified_at, e.radio_verified_at, e.http_version, e.radio_key_id, "
        "e.radio_address, d.room_id, d.registration_status, p.device_kind "
        "FROM device_enrollment e JOIN room_device d ON d.device_id=e.device_id "
        "JOIN device_provisioning_profile p ON p.device_id=d.device_id"
    )).all()
    private = {}
    retained = {}
    manifests = {}
    for path in manifest_root.glob("physical-gateway-*.json"):
        if path.is_symlink():
            raise RuntimeError("Symlinked Gateway manifest is forbidden")
        data = json.loads(path.read_text(encoding="utf-8"))
        device_id = data.get("device_id")
        if device_id in manifests:
            raise RuntimeError("Duplicate Gateway manifest identity")
        manifests[device_id] = (path, data)
    physical_keep = {row.device_id for row in rows if row.device_id in keep
                     and row.device_kind == "PHYSICAL"}
    if set(manifests) != physical_keep:
        raise RuntimeError("Gateway manifest inventory does not match retained physical devices")
    for row in rows:
        path = secret_root / f"{row.secret_ref}.json"
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Enrollment secret file is missing or symlinked")
        if row.device_id in remove:
            private[f"enrollment-secrets/{path.name}"] = path
            continue
        if row.device_id not in keep or row.stage != "ACTIVE" or row.activated_at is None \
                or row.http_verified_at is None or row.radio_verified_at is None:
            raise RuntimeError("Retained activation evidence is incomplete")
        http = connection.execute(text(
            "SELECT state FROM device_http_credential WHERE device_id=:id AND version=:version"
        ), {"id": row.device_id, "version": row.http_version}).scalar_one_or_none()
        radio = connection.execute(text(
            "SELECT state FROM emergency_radio_key_version WHERE device_id=:id AND key_id=:key"
        ), {"id": row.device_id, "key": row.radio_key_id}).scalar_one_or_none()
        if http != "ACTIVE" or radio != "ACTIVE":
            raise RuntimeError("Retained credential metadata is not active")
        material = DirectoryEnrollmentSecrets(secret_root).get(row.secret_ref)
        if material is None:
            raise RuntimeError("Retained credential material is unavailable")
        if row.device_kind == "PHYSICAL":
            manifest = manifests.get(row.device_id)
            if manifest is None or manifest[1].get("enrollment_id") != row.enrollment_id \
                    or manifest[1].get("room_id") != row.room_id \
                    or manifest[1].get("radio_address") != row.radio_address \
                    or manifest[1].get("http_key") != material.http_key:
                raise RuntimeError("Retained physical Gateway pairing is inconsistent")
            retained[manifest[0]] = hashlib.sha256(manifest[0].read_bytes()).hexdigest()
        retained[path] = hashlib.sha256(path.read_bytes()).hexdigest()
    for device_id, (path, _data) in manifests.items():
        if device_id in remove:
            private[f"gateway-manifests/{path.name}"] = path
    expected_secrets = {f"{row.secret_ref}.json" for row in rows}
    actual_secrets = {path.name for path in secret_root.glob("*.json")}
    if actual_secrets != expected_secrets:
        raise RuntimeError("Enrollment secret inventory does not match database")
    return private, retained


def _delete(connection, statement, params=None):
    result = connection.execute(statement, params or {})
    return result.rowcount


def cleanup_database(engine, app, *, stage_files=None):
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '5s'"))
        revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != EXPECTED_REVISION:
            raise RuntimeError("Migration revision changed; cleanup stopped")
        keep, remove = _fetch_devices(connection)
        connection.execute(_in(
            "SELECT device_id FROM room_device WHERE device_id IN :ids "
            "ORDER BY device_id FOR UPDATE"), {"ids": remove}).all()
        _guard_dependencies(connection, remove)
        candidate_files, retained_hashes = _file_pairs(app, connection, keep, remove)
        env_path, original_env, updated_env = _legacy_mapping_update(app, remove)
        if stage_files is not None:
            stage_files(candidate_files, env_path, original_env, updated_env)
        params = {"ids": remove}
        enrollment_ids = connection.scalars(_in(
            "SELECT enrollment_id FROM device_enrollment WHERE device_id IN :ids"), params).all()
        changes = {}
        changes["notification_read"] = _delete(connection, text("DELETE FROM notification_read"))
        changes["notification"] = _delete(connection, text("DELETE FROM notification"))
        changes["resolved_assistance"] = _delete(connection, text(
            "DELETE FROM assistance_request WHERE status='RESOLVED'"))
        changes["occupancy_event"] = _delete(connection, text("DELETE FROM occupancy_event"))
        changes["candidate_device_status_log"] = _delete(connection, _in(
            "DELETE FROM device_status_log WHERE device_id IN :ids"), params)
        changes["candidate_event_log"] = _delete(connection, _in(
            "DELETE FROM activity_log WHERE category='EVENT' AND device_id IN :ids"), params)
        changes["candidate_challenges"] = (_delete(connection, _in(
            "DELETE FROM device_enrollment_challenge WHERE enrollment_id IN :ids"),
            {"ids": enrollment_ids}) if enrollment_ids else 0)
        for table in ("device_enrollment", "device_http_credential",
                      "emergency_radio_key_version", "device_provisioning_profile"):
            changes[table] = _delete(connection, _in(
                f"DELETE FROM {table} WHERE device_id IN :ids"), params)
        changes["room_device"] = _delete(connection, _in(
            "DELETE FROM room_device WHERE device_id IN :ids"), params)
        if changes["room_device"] != len(remove):
            raise RuntimeError("Candidate device deletion count differs from inventory")
        connection.execute(text(
            "INSERT INTO activity_log (category, event_type, actor_id, resource_type, "
            "details, source_key) VALUES ('AUDIT', 'PHASE7_DEVELOPMENT_CLEANUP', "
            "'PROJECT_OWNER', 'database', CAST(:details AS json), :source_key)"
        ), {"details": json.dumps({"retained_devices": keep, "removed_devices": remove,
                                    "deleted_counts": changes}),
            "source_key": "phase7-cleanup-" + uuid4().hex})
    return ({"retained": keep, "removed": remove, "counts": changes,
             "candidate_files": sorted(candidate_files),
             "legacy_credential_mappings_removed": len(app.config.get(
                 "DEVICE_API_KEY_HASHES", {}))}, retained_hashes)


def _verify_retained_hashes(hashes):
    for path, expected in hashes.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError("A retained private file changed during cleanup")


def _verified_prebackup(path):
    path = path.resolve()
    if not re.fullmatch(r"phase7-pre-\d{8}T\d{6}Z-[0-9a-f]{8}", path.name):
        raise RuntimeError("A Phase 7 pre-cleanup backup is required")
    meta = json.loads((path / "verification.json").read_text(encoding="utf-8"))
    if meta.get("revision") != EXPECTED_REVISION:
        raise RuntimeError("Pre-cleanup backup revision differs")
    for name, key in (("dbrooms.dump", "db_sha256"), ("private.zip", "private_sha256")):
        if hashlib.sha256((path / name).read_bytes()).hexdigest() != meta.get(key):
            raise RuntimeError("Pre-cleanup backup hash differs")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pre-backup", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--test-disposable", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    backup = _verified_prebackup(args.pre_backup)
    app = create_app()
    source = app.config["SQLALCHEMY_DATABASE_URI"]
    if source.database != "dbrooms" or source.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Cleanup requires the configured local development dbrooms")
    if args.test_disposable:
        test_name = "phase7_cleanup_test_" + uuid4().hex[:16]
        env = os.environ.copy()
        env["PGPASSWORD"] = source.password or ""
        maintenance = create_engine(source.set(database="postgres"),
                                    isolation_level="AUTOCOMMIT")
        restored = None
        try:
            with maintenance.connect() as connection:
                connection.execute(text(f'CREATE DATABASE "{test_name}"'))
            subprocess.run([str(POSTGRES_BIN / "pg_restore.exe"), "--host", source.host,
                            "--port", str(source.port or 5432), "--username", source.username,
                            "--no-owner", "--no-acl", "--exit-on-error", "--dbname",
                            test_name, str(backup / "dbrooms.dump")],
                           env=env, capture_output=True, check=True)
            restored = create_engine(source.set(database=test_name))
            with app.app_context():
                result, retained_hashes = cleanup_database(restored, app)
            _verify_retained_hashes(retained_hashes)
            print("disposable_cleanup_verified", test_name, result)
        finally:
            if restored is not None:
                restored.dispose()
            with maintenance.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{test_name}" WITH (FORCE)'))
            maintenance.dispose()
        return

    quarantine = backup / "cleanup-quarantine"
    quarantine.mkdir(mode=0o700, exist_ok=False)
    DirectoryEnrollmentSecrets(quarantine)._protect_directory()
    moved = []
    env_change = []

    def stage_files(files, env_path, original_env, updated_env):
        for label, original in sorted(files.items()):
            target = quarantine / label
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(original, target)
            moved.append((original, target))
        if original_env != updated_env:
            archived_env = quarantine / "backend.env.before"
            archived_env.write_bytes(original_env)
            replacement = env_path.with_name(env_path.name + ".phase7.tmp")
            replacement.write_bytes(updated_env)
            shutil.copymode(env_path, replacement)
            os.replace(replacement, env_path)
            env_change.append((env_path, original_env))

    engine = create_engine(source)
    committed = False
    try:
        with app.app_context():
            result, retained_hashes = cleanup_database(engine, app, stage_files=stage_files)
        committed = True
        _verify_retained_hashes(retained_hashes)
        if env_change and json.loads(dotenv_values(env_change[0][0]).get(
                "DEVICE_API_KEY_HASHES") or "{}"): 
            raise RuntimeError("Legacy credential mapping remains after cleanup")
        print("development_cleanup_committed", result)
        print("quarantined_private_files", len(moved), quarantine)
    except Exception:
        if not committed:
            for env_path, original_env in env_change:
                env_path.write_bytes(original_env)
            for original, target in reversed(moved):
                os.replace(target, original)
        raise
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

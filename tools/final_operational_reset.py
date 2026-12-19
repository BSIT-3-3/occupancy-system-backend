"""Preview, archive, and explicitly reset test rooms and devices on a stopped local system.

The full database and private configuration are archived before any reset.
Nothing in this module runs as part of ordinary backend or Gateway startup.
"""

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import create_engine, text

from database import create_app
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets

REVISION = "c9d5e7f1a203"
RESET_TABLES = (
    "emergency_operation", "emergency_acknowledgment", "emergency_command_attempt",
    "emergency_command", "emergency_broadcast_target", "emergency_broadcast",
    "emergency_radio_key_version", "device_enrollment_challenge", "device_enrollment",
    "device_http_credential", "device_provisioning_profile", "notification_read",
    "notification", "occupancy_event", "device_status_log", "assistance_request",
    "room_device", "room", "activity_log",
)
KEEP_TABLES = ("users", "user_profile", "role", "user_sessions", "refresh_tokens")
_TABLE_LIST = ", ".join(RESET_TABLES)
def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _private_inventory(app):
    backend = Path(__file__).resolve().parents[1]
    secret_root = Path(app.config["DEVICE_PROVISIONING_SECRET_DIR"])
    manifest_root = Path(app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"])
    agent = Path(os.getenv("EM1_DEV_AGENT_PATH", backend / ".simulator/em1-dynamic-agent.json"))
    state = Path(os.getenv("EM1_DEV_STATE_PATH", backend / ".simulator/em1-dynamic-state"))
    paths = {"backend.env": backend / ".env", "agent/em1-dynamic-agent.json": agent}
    for directory in (secret_root, manifest_root):
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError("A configured private directory is unavailable or symlinked")
    if secret_root.resolve() == manifest_root.resolve():
        raise RuntimeError("Enrollment secrets and Gateway manifests must have separate directories")
    for path in sorted(secret_root.iterdir()):
        if path.is_symlink() or not path.is_file() or path.suffix != ".json":
            raise RuntimeError("Unexpected file in the enrollment secret directory")
        paths[f"enrollment-secrets/{path.name}"] = path
    for path in sorted(manifest_root.glob("physical-gateway-*.json")):
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Untrusted Gateway manifest path")
        paths[f"gateway-manifests/{path.name}"] = path
    if state.exists():
        if state.is_symlink() or not state.is_dir():
            raise RuntimeError("Untrusted simulator state directory")
        for path in sorted(state.rglob("*")):
            if path.is_symlink():
                raise RuntimeError("Untrusted simulator state path")
            if path.is_file():
                paths[f"simulator-state/{path.relative_to(state).as_posix()}"] = path
    for path in paths.values():
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Required private configuration is unavailable or symlinked")
    return paths


def _database_snapshot(connection):
    revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    if revision != REVISION:
        raise RuntimeError("Database migration revision differs from this update")
    counts = {name: connection.scalar(text(f"SELECT count(*) FROM {name}"))
              for name in (*RESET_TABLES, *KEEP_TABLES)}
    unresolved = connection.scalar(text(
        "SELECT count(*) FROM emergency_broadcast_target "
        "WHERE reservation_state = 'UNRESOLVED'"))
    nonterminal_rows = connection.execute(text(
        "SELECT c.command_id, c.kind, c.transmission_state, t.reservation_state, "
        "t.broadcast_id, t.termination_evidence, t.final_outcome, t.finalized_at "
        "FROM emergency_command c JOIN emergency_broadcast_target t "
        "ON t.target_id = c.target_id WHERE c.transmission_state "
        "IN ('QUEUED','LEASED','PERMITTED','SENT_UNCONFIRMED',"
        "'RETRY_READY','UNKNOWN','REJECTED') ORDER BY c.command_id")).all()
    nonterminal = [{"command_id": row.command_id, "kind": row.kind,
                    "state": row.transmission_state,
                    "reservation_state": row.reservation_state,
                    "broadcast_id": row.broadcast_id,
                    "termination_evidence": row.termination_evidence,
                    "final_outcome": row.final_outcome,
                    "finalized": row.finalized_at is not None} for row in nonterminal_rows]
    blocking = [item for item in nonterminal if (
        item["reservation_state"] != "RELEASED"
        or item["state"] in ("LEASED", "PERMITTED", "SENT_UNCONFIRMED")
        or item["termination_evidence"] not in (
            "STOP_ACK", "PHYSICAL_REPORT", "NEVER_PERMITTED")
        or not item["finalized"])]
    room_ids = connection.scalars(text("SELECT room_id FROM room ORDER BY room_id")).all()
    device_ids = connection.scalars(text(
        "SELECT device_id FROM room_device ORDER BY device_id")).all()
    secret_refs = set(connection.scalars(text(
        "SELECT secret_ref FROM device_enrollment")).all())
    active_admins = connection.scalar(text(
        "SELECT count(*) FROM users u JOIN role r ON r.role_id = u.role_id "
        "WHERE u.status = 'ACTIVE' AND r.role_name = 'ADMIN'"))
    return {"revision": revision, "counts": counts,
            "unresolved_targets": unresolved, "blocking_commands": blocking,
            "historical_nonterminal_commands": nonterminal,
            "room_ids": room_ids, "device_ids": device_ids,
            "secret_refs": sorted(secret_refs), "active_administrators": active_admins}


def _snapshot(connection, private_files):
    database = _database_snapshot(connection)
    files = {name: _hash(path) for name, path in sorted(private_files.items())}
    known_secrets = {f"enrollment-secrets/{ref}.json"
                     for ref in database["secret_refs"]}
    actual_secrets = {name for name in files if name.startswith("enrollment-secrets/")}
    manifest_ids = []
    for name, path in private_files.items():
        if name.startswith("gateway-manifests/"):
            item = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(item, dict) or not isinstance(item.get("device_id"), str):
                raise RuntimeError("Gateway manifest identity is invalid")
            manifest_ids.append(item["device_id"])
    if len(manifest_ids) != len(set(manifest_ids)):
        raise RuntimeError("Duplicate Gateway manifest identities must be reviewed")
    fingerprint = hashlib.sha256(json.dumps(
        {"database": database, "files": files}, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    # Secret references and file hashes are used for fencing, never printed.
    return {"fingerprint": fingerprint, "database": database,
            "private_file_count": len(files),
            "missing_secret_files": len(known_secrets - actual_secrets),
            "orphan_secret_files": len(actual_secrets - known_secrets),
            "manifest_device_ids": sorted(manifest_ids)}


def _public_preview(snapshot):
    database = snapshot["database"]
    return {"fingerprint": snapshot["fingerprint"],
            "revision": database["revision"], "reset_table_counts": {
                key: database["counts"][key] for key in RESET_TABLES},
            "retained_table_counts": {key: database["counts"][key]
                                      for key in KEEP_TABLES},
            "room_ids": database["room_ids"], "device_ids": database["device_ids"],
            "active_administrators": database["active_administrators"],
            "unresolved_targets": database["unresolved_targets"],
            "blocking_commands": database["blocking_commands"],
            "historical_nonterminal_commands": database["historical_nonterminal_commands"],
            "private_file_count": snapshot["private_file_count"],
            "missing_secret_files": snapshot["missing_secret_files"],
            "orphan_secret_files": snapshot["orphan_secret_files"],
            "manifest_device_ids": snapshot["manifest_device_ids"],
            "evidence_policy": "Full database and private files archived; operational tables cleared"}


def _require_safe(snapshot):
    database = snapshot["database"]
    if database["unresolved_targets"] or database["blocking_commands"]:
        raise RuntimeError("Unresolved emergency or outstanding command blocks reset")
    if database["active_administrators"] < 1:
        raise RuntimeError("No active administrator account is available")


def _require_stopped():
    with socket.socket() as probe:
        probe.settimeout(0.3)
        if probe.connect_ex(("127.0.0.1", 5000)) == 0:
            raise RuntimeError("Backend is running on port 5000; use Stop System first")


def _pg_tools(directory):
    root = Path(directory) if directory else None
    names = ("pg_dump.exe", "pg_restore.exe") if os.name == "nt" else (
        "pg_dump", "pg_restore")
    result = [str(root / name) if root else shutil.which(name) for name in names]
    if any(path is None or not Path(path).is_file() for path in result):
        raise RuntimeError("PostgreSQL pg_dump and pg_restore are required; set --pg-bin")
    return result


def _pg_env(url):
    env = os.environ.copy()
    env["PGPASSWORD"] = url.password or ""
    return env


def _pg_connection_args(url):
    return ["--host", url.host, "--port", str(url.port or 5432),
            "--username", url.username]


def _verify_restore(url, dump_path, pg_restore, expected):
    name = "room_reset_verify_" + uuid4().hex[:16]
    maintenance = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    restored = None
    try:
        with maintenance.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        subprocess.run([pg_restore, *_pg_connection_args(url), "--no-owner", "--no-acl",
                        "--exit-on-error", "--dbname", name, str(dump_path)],
                       env=_pg_env(url), capture_output=True, check=True)
        restored = create_engine(url.set(database=name))
        with restored.connect() as connection:
            actual = _database_snapshot(connection)
        if actual != expected:
            raise RuntimeError("Disposable database restore differs from the source inventory")
    finally:
        if restored is not None:
            restored.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        maintenance.dispose()


def _backup(app, url, snapshot, private_files, root, pg_bin):
    pg_dump, pg_restore = _pg_tools(pg_bin)
    resolved_root = root.resolve()
    for directory in (app.config["DEVICE_PROVISIONING_SECRET_DIR"],
                      app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"],
                      os.getenv("EM1_DEV_STATE_PATH", Path(__file__).resolve().parents[1]
                                / ".simulator/em1-dynamic-state")):
        if resolved_root.is_relative_to(Path(directory).resolve()):
            raise RuntimeError("Backup directory must be outside active private stores")
    if root.is_symlink():
        raise RuntimeError("Backup directory must not be symlinked")
    root.mkdir(parents=True, exist_ok=True)
    DirectoryEnrollmentSecrets(root)._protect_directory()
    bundle = root / ("final-reset-pre-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                     + "-" + uuid4().hex[:8])
    bundle.mkdir(mode=0o700)
    DirectoryEnrollmentSecrets(bundle)._protect_directory()
    dump = bundle / "database.dump"
    private_zip = bundle / "private.zip"
    subprocess.run([pg_dump, *_pg_connection_args(url), "--format=custom",
                    "--no-owner", "--no-acl", "--file", str(dump), url.database],
                   env=_pg_env(url), capture_output=True, check=True)
    with ZipFile(private_zip, "w", compression=ZIP_DEFLATED) as archive:
        for name, path in sorted(private_files.items()):
            archive.write(path, name)
    with ZipFile(private_zip) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != set(private_files):
            raise RuntimeError("Private archive verification failed")
    listing = subprocess.run([pg_restore, "--list", str(dump)],
                             capture_output=True, check=True)
    if b"TABLE DATA" not in listing.stdout or dump.stat().st_size < 1024:
        raise RuntimeError("Database backup has no verifiable table data")
    _verify_restore(url, dump, pg_restore, snapshot["database"])
    metadata = {"database_name": url.database, "database_host": url.host,
                "database_port": url.port or 5432, "revision": REVISION,
                "fingerprint": snapshot["fingerprint"],
                "database_sha256": _hash(dump), "private_sha256": _hash(private_zip),
                "restore_verified": True,
                "preview": _public_preview(snapshot)}
    (bundle / "backup.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")
    return bundle


def _verified_backup(path, url):
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError("Backup directory is unavailable or symlinked")
    data = json.loads((path / "backup.json").read_text(encoding="utf-8"))
    if (data.get("database_name") != url.database or data.get("database_host") != url.host
            or data.get("database_port") != (url.port or 5432)
            or data.get("revision") != REVISION or data.get("restore_verified") is not True):
        raise RuntimeError("Backup identity or verification does not match")
    for filename, key in (("database.dump", "database_sha256"),
                          ("private.zip", "private_sha256")):
        if _hash(path / filename) != data.get(key):
            raise RuntimeError("Backup checksum verification failed")
    return data


def _apply(engine, app, expected, backup):
    if app.config.get("DEVICE_API_KEY_HASHES"):
        raise RuntimeError("Legacy device credential mappings must be reviewed before reset")
    private_files = _private_inventory(app)
    quarantine = backup / "quarantine"
    if quarantine.exists():
        raise RuntimeError("This backup already has a reset quarantine")
    quarantine.mkdir(mode=0o700)
    DirectoryEnrollmentSecrets(quarantine)._protect_directory()
    moved = []
    committed = False
    try:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            connection.execute(text(f"LOCK TABLE {_TABLE_LIST} IN ACCESS EXCLUSIVE MODE"))
            snapshot = _snapshot(connection, private_files)
            _require_safe(snapshot)
            if snapshot["fingerprint"] != expected:
                raise RuntimeError("Database or private files changed since the verified backup")
            retained = {name: snapshot["database"]["counts"][name]
                        for name in KEEP_TABLES}
            for name, original in sorted(private_files.items()):
                if not name.startswith(("enrollment-secrets/", "gateway-manifests/",
                                        "simulator-state/")):
                    continue
                target = quarantine / name
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(original, target)
                moved.append((original, target))
            connection.execute(text(f"TRUNCATE TABLE {_TABLE_LIST} RESTRICT"))
            connection.execute(text(
                "INSERT INTO activity_log (category, event_type, actor_id, "
                "resource_type, details, source_key) VALUES "
                "('AUDIT', 'FINAL_OPERATIONAL_RESET', 'PROJECT_OWNER', 'database', "
                "CAST(:details AS json), :source_key)"), {
                    "details": json.dumps({"backup": backup.name,
                                           "previous_fingerprint": expected}),
                    "source_key": "final-reset-" + uuid4().hex,
                })
            for name in RESET_TABLES:
                expected_count = 1 if name == "activity_log" else 0
                if connection.scalar(text(f"SELECT count(*) FROM {name}")) != expected_count:
                    raise RuntimeError("Post-reset operational table verification failed")
            if any(connection.scalar(text(f"SELECT count(*) FROM {name}")) != count
                   for name, count in retained.items()):
                raise RuntimeError("Retained account inventory changed")
            if connection.scalar(text("SELECT version_num FROM alembic_version")) != REVISION:
                raise RuntimeError("Migration revision changed during reset")
        committed = True
    finally:
        if not committed:
            for original, target in reversed(moved):
                os.replace(target, original)
            for directory in sorted((path for path in quarantine.rglob("*")
                                     if path.is_dir()), reverse=True):
                directory.rmdir()
            quarantine.rmdir()
    return {"retained": retained, "quarantined_private_files": len(moved)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preview", "backup", "apply", "verify"))
    parser.add_argument("--database-name", required=True)
    parser.add_argument("--backup-root", type=Path)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--confirm")
    parser.add_argument("--confirm-stopped", action="store_true")
    parser.add_argument("--confirm-physical-reprovisioning", action="store_true")
    args = parser.parse_args(argv)
    if Path.cwd().resolve() != Path(__file__).resolve().parents[1]:
        raise SystemExit("Run this tool from the installed backend directory")
    app = create_app()
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if (url.database != args.database_name or url.host not in ("localhost", "127.0.0.1")
            or not url.username):
        raise SystemExit("Configured local database identity does not match --database-name")
    if args.mode in ("backup", "apply"):
        if not args.confirm_stopped:
            raise SystemExit("Stop System and pass --confirm-stopped after checking the Gateway")
        _require_stopped()
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            snapshot = _snapshot(connection, _private_inventory(app))
        if args.mode == "preview":
            preview = _public_preview(snapshot)
            preview["legacy_credential_mappings"] = len(
                app.config.get("DEVICE_API_KEY_HASHES", {}))
            print(json.dumps(preview, indent=2, sort_keys=True))
            return
        if args.mode == "backup":
            if args.backup_root is None:
                raise SystemExit("--backup-root is required")
            _require_safe(snapshot)
            if app.config.get("DEVICE_API_KEY_HASHES"):
                raise RuntimeError("Legacy device credential mappings must be reviewed")
            bundle = _backup(app, url, snapshot, _private_inventory(app),
                             args.backup_root, args.pg_bin)
            print("verified_backup", bundle)
            print("confirmation_fingerprint", snapshot["fingerprint"])
            return
        if args.mode == "apply":
            if args.backup is None or args.confirm is None:
                raise SystemExit("--backup and --confirm are required for apply")
            metadata = _verified_backup(args.backup, url)
            if args.confirm != metadata["fingerprint"]:
                raise SystemExit("Explicit confirmation fingerprint differs from backup")
            if (snapshot["manifest_device_ids"] and
                    not args.confirm_physical_reprovisioning):
                raise SystemExit("Existing physical nodes need a reviewed EEPROM "
                                 "reconfiguration plan; pass --confirm-physical-reprovisioning")
            result = _apply(engine, app, args.confirm, args.backup)
            print("operational_reset_completed", json.dumps(result, sort_keys=True))
            return
        if args.mode == "verify":
            if args.backup is None:
                raise SystemExit("--backup is required for verification")
            metadata = _verified_backup(args.backup, url)
            if (any(snapshot["database"]["counts"][name]
                    for name in RESET_TABLES if name != "activity_log")
                    or snapshot["database"]["counts"]["activity_log"] != 1
                    or any(snapshot["database"]["counts"][name] != count
                           for name, count in metadata["preview"]["retained_table_counts"].items())
                    or any(name.startswith(("enrollment-secrets/", "gateway-manifests/",
                                            "simulator-state/"))
                           for name in _private_inventory(app))):
                raise RuntimeError("Operational reset postconditions are not satisfied")
            with engine.connect() as connection:
                audit = connection.scalar(text(
                    "SELECT details FROM activity_log "
                    "WHERE event_type = 'FINAL_OPERATIONAL_RESET'"))
            if (not isinstance(audit, dict) or audit.get("backup") != args.backup.name
                    or audit.get("previous_fingerprint") != metadata["fingerprint"]):
                raise RuntimeError("Reset audit does not match the verified archive")
            print("operational_reset_verified", snapshot["database"]["revision"])
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

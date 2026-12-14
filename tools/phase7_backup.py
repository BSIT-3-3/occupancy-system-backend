"""Back up local Phase 7 database and private files; restore-test the archive."""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import create_engine, text

from database import create_app
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets

POSTGRES_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
EXPECTED_REVISION = "c9d5e7f1a203"


def _private_files(app):
    root = Path(__file__).resolve().parents[1]
    paths = {"backend.env": root / ".env"}
    agent = Path(os.getenv("EM1_DEV_AGENT_PATH", root / ".simulator/em1-dynamic-agent.json"))
    state = Path(os.getenv("EM1_DEV_STATE_PATH", root / ".simulator/em1-dynamic-state"))
    store = Path(app.config["DEVICE_PROVISIONING_SECRET_DIR"])
    gateway = Path(app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"])
    paths["agent/em1-dynamic-agent.json"] = agent
    for label, directory, pattern in (
        ("enrollment-secrets", store, "*.json"),
        ("gateway-manifests", gateway, "physical-gateway-*.json"),
        ("simulator-state", state, "**/*"),
    ):
        if directory.exists():
            if directory.is_symlink() or not directory.is_dir():
                raise RuntimeError(f"Invalid private {label} directory")
            for path in sorted(directory.glob(pattern)):
                if path.is_symlink():
                    raise RuntimeError(f"Symlink in private {label} directory")
                if path.is_file():
                    paths[f"{label}/{path.relative_to(directory).as_posix()}"] = path
    if not paths["backend.env"].is_file() or not agent.is_file() or not store.is_dir():
        raise RuntimeError("Required private environment, agent, or secret store is missing")
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("pre", "post"), required=True)
    args = parser.parse_args()
    app = create_app()
    source = app.config["SQLALCHEMY_DATABASE_URI"]
    if source.database != "dbrooms" or source.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Phase 7 backup requires local development dbrooms")
    with app.app_context():
        private_files = _private_files(app)
    engine = create_engine(source)
    with engine.connect() as connection:
        revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    engine.dispose()
    if revision != EXPECTED_REVISION:
        raise SystemExit("Unexpected migration revision; no backup was created")

    root = Path(__file__).resolve().parents[1] / ".simulator" / "backups"
    root.mkdir(parents=True, exist_ok=True)
    DirectoryEnrollmentSecrets(root)._protect_directory()
    name = f"phase7-{args.stage}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    bundle = root / name
    bundle.mkdir(mode=0o700)
    DirectoryEnrollmentSecrets(bundle)._protect_directory()
    dump_path = bundle / "dbrooms.dump"
    private_path = bundle / "private.zip"
    env = os.environ.copy()
    env["PGPASSWORD"] = source.password or ""
    common = ["--host", source.host, "--port", str(source.port or 5432),
              "--username", source.username]
    subprocess.run([str(POSTGRES_BIN / "pg_dump.exe"), *common,
                    "--format=custom", "--no-owner", "--no-acl",
                    "--file", str(dump_path), source.database],
                   env=env, capture_output=True, check=True)
    with ZipFile(private_path, "w", compression=ZIP_DEFLATED) as archive:
        for label, path in sorted(private_files.items()):
            archive.write(path, label)
    with ZipFile(private_path) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != set(private_files):
            raise RuntimeError("Private backup archive failed verification")
    listing = subprocess.run([str(POSTGRES_BIN / "pg_restore.exe"), "--list",
                              str(dump_path)], capture_output=True, check=True)
    if b"TABLE DATA" not in listing.stdout or dump_path.stat().st_size < 1024:
        raise RuntimeError("Database archive does not contain table data")

    verify_name = "phase7_restore_" + uuid4().hex[:16]
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    restored = None
    try:
        with maintenance.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{verify_name}"'))
        subprocess.run([str(POSTGRES_BIN / "pg_restore.exe"), *common,
                        "--no-owner", "--no-acl", "--exit-on-error",
                        "--dbname", verify_name, str(dump_path)],
                       env=env, capture_output=True, check=True)
        restored = create_engine(source.set(database=verify_name))
        with restored.connect() as connection:
            if connection.scalar(text("SELECT version_num FROM alembic_version")) != revision:
                raise RuntimeError("Restored migration revision differs")
            table_count = connection.scalar(text(
                "SELECT count(*) FROM pg_tables WHERE schemaname='public'"))
            counts = {table: connection.scalar(text(f"SELECT count(*) FROM {table}"))
                      for table in ("room", "room_device", "users", "role",
                                    "emergency_broadcast", "emergency_broadcast_target")}
    finally:
        if restored is not None:
            restored.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{verify_name}" WITH (FORCE)'))
        maintenance.dispose()
    result = {
        "stage": args.stage, "revision": revision, "restored_tables": table_count,
        "restored_counts": counts, "private_file_count": len(private_files),
        "db_sha256": hashlib.sha256(dump_path.read_bytes()).hexdigest(),
        "private_sha256": hashlib.sha256(private_path.read_bytes()).hexdigest(),
    }
    (bundle / "verification.json").write_text(
        json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    print("verified_backup", bundle)
    print("revision", revision, "restored_tables", table_count,
          "private_files", len(private_files), "restored_counts", counts)
    print("db_sha256", result["db_sha256"])
    print("private_sha256", result["private_sha256"])


if __name__ == "__main__":
    main()

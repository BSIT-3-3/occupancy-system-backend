"""Create and restore-verify a private backup of the local dbrooms database."""

import hashlib
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text

from database import create_app
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets

POSTGRES_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
BACKUP_DIR = Path(".simulator/backups")


def _counts(engine):
    with engine.connect() as connection:
        tables = connection.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"))
        names = [row[0] for row in tables]
        if any(not re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names):
            raise RuntimeError("Unexpected table name in backup verification")
        return {name: connection.scalar(text(f"SELECT count(*) FROM {name}"))
                for name in names}


def main():
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.database != "dbrooms" or source.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Backup requires the configured local dbrooms database")
    dump = POSTGRES_BIN / "pg_dump.exe"
    restore = POSTGRES_BIN / "pg_restore.exe"
    if not dump.is_file() or not restore.is_file():
        raise SystemExit("PostgreSQL backup and restore tools are unavailable")
    engine = create_engine(source)
    with engine.connect() as connection:
        revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    if revision != "f4e8c2a19b67":
        raise SystemExit("Main database revision changed; re-review before backup/migration")
    before = _counts(engine)
    directory = BACKUP_DIR.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    DirectoryEnrollmentSecrets(directory)._protect_directory()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"dbrooms-pre-provision-{stamp}-{uuid4().hex[:8]}.dump"
    if path.exists():
        raise RuntimeError("Backup path unexpectedly exists")
    env = os.environ.copy()
    env["PGPASSWORD"] = source.password or ""
    common = ["--host", source.host, "--port", str(source.port or 5432),
              "--username", source.username]
    verify_name = "dev_backup_verify_" + uuid4().hex
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    restored = None
    try:
        subprocess.run([str(dump), *common, "--format=custom", "--no-owner",
                        "--no-acl", "--file", str(path), "dbrooms"],
                       env=env, capture_output=True, check=True)
        listing = subprocess.run([str(restore), "--list", str(path)],
                                 env=env, capture_output=True, check=True)
        if b"TABLE DATA" not in listing.stdout or path.stat().st_size < 1024:
            raise RuntimeError("Backup archive did not contain expected table data")
        with maintenance.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{verify_name}"'))
        subprocess.run([str(restore), *common, "--no-owner", "--no-acl",
                        "--dbname", verify_name, str(path)],
                       env=env, capture_output=True, check=True)
        restored = create_engine(source.set(database=verify_name))
        after = _counts(restored)
        if before != after:
            raise RuntimeError("Restored table counts do not match the main database")
        with restored.connect() as connection:
            restored_revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
        if restored_revision != revision:
            raise RuntimeError("Restored migration revision does not match")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print("Verified backup:", path)
        print("SHA-256:", digest)
        print("Bytes:", path.stat().st_size)
        print("Revision:", revision)
        print("Restored public tables:", len(after))
        print("All restored table counts matched the source database")
    finally:
        if restored is not None:
            restored.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{verify_name}" WITH (FORCE)'))
        maintenance.dispose()
        engine.dispose()


if __name__ == "__main__":
    main()

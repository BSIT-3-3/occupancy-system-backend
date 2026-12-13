"""Compare the local EM1-only database with its restored pre-cleanup backup."""

import argparse
import hashlib
import os
import subprocess
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text

from database import create_app
from tools.backup_development_database import POSTGRES_BIN, _counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.database != "dbrooms" or source.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Verification requires the local dbrooms database")
    archive = args.backup.resolve(strict=True)
    if archive.parent != Path(".simulator/backups").resolve() \
            or hashlib.sha256(archive.read_bytes()).hexdigest() != args.sha256:
        raise SystemExit("Backup identity or checksum mismatch")
    name = "dev_em1_verify_" + uuid4().hex
    maintenance = create_engine(source.set(database="postgres"),
                                isolation_level="AUTOCOMMIT")
    current = create_engine(source)
    restored = None
    try:
        with maintenance.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        env = os.environ.copy()
        env["PGPASSWORD"] = source.password or ""
        subprocess.run([str(POSTGRES_BIN / "pg_restore.exe"),
                        "--host", source.host, "--port", str(source.port or 5432),
                        "--username", source.username, "--no-owner", "--no-acl",
                        "--dbname", name, str(archive)],
                       env=env, capture_output=True, check=True)
        restored = create_engine(source.set(database=name))
        before = _counts(restored)
        after = _counts(current)
        expected = {**before, "emergency_broadcast": before["emergency_broadcast"] - 5,
                    "emergency_broadcast_target": before["emergency_broadcast_target"] - 15,
                    "activity_log": before["activity_log"] - 10,
                    "notification": before["notification"] - 3}
        expected.pop("emergency_legacy_blocker")
        if after != expected:
            changes = {table: {"expected": count, "actual": after.get(table)}
                       for table, count in expected.items()
                       if after.get(table) != count}
            raise RuntimeError(f"Table counts changed since backup: {changes}")
        with current.connect() as connection:
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            admin_count = connection.scalar(text("SELECT count(*) FROM users u "
                "JOIN role r ON r.role_id=u.role_id "
                "WHERE u.status='ACTIVE' AND r.role_name='ADMIN'"))
            if revision != "f4e8c2a19b67" or admin_count < 1:
                raise RuntimeError("Migration or administrator login is unavailable")
            if connection.scalar(text("SELECT count(*) FROM emergency_broadcast "
                                      "WHERE protocol_mode <> 'EM1'")):
                raise RuntimeError("Non-EM1 broadcast remains")
        print("EM1-only migration:", revision)
        print("Active administrator accounts:", admin_count)
        print("Restored backup comparison: only the five reviewed deletion sets changed")
        print("Rooms, devices, users, occupancy, assistance, and other tables match")
    finally:
        if restored is not None:
            restored.dispose()
        with maintenance.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        maintenance.dispose()
        current.dispose()


if __name__ == "__main__":
    main()

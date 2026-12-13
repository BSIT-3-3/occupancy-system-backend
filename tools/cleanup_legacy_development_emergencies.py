"""Delete the reviewed local LEGACY emergency test data after a verified backup.

This is test-data deletion, never delivery reconciliation. The backup contains
the original rows and is required explicitly on every invocation.
"""

import argparse
import hashlib
from pathlib import Path

from sqlalchemy import create_engine, text

from database import create_app

EXPECTED_BROADCASTS = {1, 2, 3, 4, 5}
EXPECTED_TARGETS = set(range(1, 16))
EXPECTED_ACTIVITY = {14, 15, 31, 32, 216, 217, 218, 219, 243, 244}
EXPECTED_NOTIFICATIONS = {67, 68, 76}


def _ids(connection, query):
    return set(connection.scalars(text(query)).all())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verified-backup", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.database != "dbrooms" or source.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Only the verified local dbrooms development database may be cleaned")
    archive = args.verified_backup.resolve(strict=True)
    if archive.suffix != ".dump" or archive.parent != Path(".simulator/backups").resolve():
        raise SystemExit("A private development backup is required")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != args.sha256:
        raise SystemExit("Backup checksum mismatch")

    engine = create_engine(source)
    try:
        with engine.begin() as connection:
            connection.execute(text("LOCK TABLE emergency_broadcast, emergency_broadcast_target, "
                "emergency_legacy_blocker, emergency_command, emergency_acknowledgment, "
                "emergency_operation, activity_log, notification IN ACCESS EXCLUSIVE MODE"))
            if connection.scalar(text("SELECT version_num FROM alembic_version")) != "d2a7c1e9f405":
                raise RuntimeError("Migration revision changed")
            if _ids(connection, "SELECT broadcast_id FROM emergency_broadcast "
                    "WHERE protocol_mode='LEGACY'") != EXPECTED_BROADCASTS:
                raise RuntimeError("LEGACY broadcast set changed")
            if _ids(connection, "SELECT t.target_id FROM emergency_broadcast_target t "
                    "JOIN emergency_broadcast b ON b.broadcast_id=t.broadcast_id "
                    "WHERE b.protocol_mode='LEGACY'") != EXPECTED_TARGETS:
                raise RuntimeError("LEGACY target set changed")
            if _ids(connection, "SELECT blocker_id FROM emergency_legacy_blocker") != EXPECTED_TARGETS:
                raise RuntimeError("LEGACY blocker set changed")
            if connection.scalar(text("SELECT count(*) FROM emergency_broadcast_target t "
                    "JOIN emergency_broadcast b ON b.broadcast_id=t.broadcast_id "
                    "WHERE b.protocol_mode='LEGACY' AND (t.delivery_status<>'PENDING' "
                    "OR t.dispatched_at IS NOT NULL OR t.acknowledged_at IS NOT NULL "
                    "OR t.failure_reason IS NOT NULL OR t.recipient_device_id IS NOT NULL)")):
                raise RuntimeError("LEGACY delivery evidence changed")
            if connection.scalar(text("SELECT count(*) FROM emergency_legacy_blocker "
                    "WHERE state<>'OPEN' OR evidence_kind IS NOT NULL")):
                raise RuntimeError("LEGACY blocker evidence changed")
            for table in ("emergency_command", "emergency_acknowledgment", "emergency_operation"):
                if connection.scalar(text(f"SELECT count(*) FROM {table}")):
                    raise RuntimeError(f"{table} contains emergency history; re-review required")
            if _ids(connection, "SELECT log_id FROM activity_log WHERE "
                    "resource_type='emergency_broadcast' AND resource_id IN ('1','2','3','4','5')") != EXPECTED_ACTIVITY:
                raise RuntimeError("Linked activity set changed")
            if _ids(connection, "SELECT notification_id FROM notification WHERE "
                    "source_type='emergency_broadcast' AND source_id IN (1,2,3,4,5)") != EXPECTED_NOTIFICATIONS:
                raise RuntimeError("Linked notification set changed")
            if connection.scalar(text("SELECT count(*) FROM notification_read "
                    "WHERE notification_id IN (67,68,76)")):
                raise RuntimeError("Notification reads exist; re-review required")
            for table, column, ids in (
                ("activity_log", "log_id", EXPECTED_ACTIVITY),
                ("notification", "notification_id", EXPECTED_NOTIFICATIONS),
                ("emergency_legacy_blocker", "blocker_id", EXPECTED_TARGETS),
                ("emergency_broadcast_target", "target_id", EXPECTED_TARGETS),
                ("emergency_broadcast", "broadcast_id", EXPECTED_BROADCASTS),
            ):
                removed = set(connection.scalars(text(
                    f"DELETE FROM {table} WHERE {column} = ANY(:ids) RETURNING {column}"),
                    {"ids": sorted(ids)}).all())
                if removed != ids:
                    raise RuntimeError(f"Unexpected {table} deletion; transaction rolled back")
        with engine.connect() as connection:
            if connection.scalar(text("SELECT count(*) FROM emergency_broadcast")) != 0:
                raise RuntimeError("Emergency records remain after cleanup")
        print("Deleted reviewed test data: 5 broadcasts, 15 targets, 15 blockers, "
              "10 linked activity rows, 3 linked notifications")
        print("Backup preserved:", archive)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

"""Read-only Phase 7 cleanup inventory; never prints private credentials."""

import json
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import text

from database import create_app
from database.extensions import db
from tools.phase7_cleanup import _file_pairs


def main():
    app = create_app()
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if url.database != "dbrooms" or url.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Inventory requires the configured local dbrooms database")
    with app.app_context(), db.engine.connect() as connection:
        revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
        print("database", url.database, "revision", revision)
        print("legacy_credential_mapping_device_ids",
              sorted(app.config.get("DEVICE_API_KEY_HASHES", {})))
        print("legacy_credential_mapping_file_device_ids", sorted(json.loads(
            dotenv_values(Path(__file__).resolve().parents[1] / ".env").get(
                "DEVICE_API_KEY_HASHES") or "{}")))
        print("notification_categories", connection.execute(text(
            "SELECT notification_type, count(*) FROM notification "
            "GROUP BY notification_type ORDER BY notification_type"
        )).all())
        devices = connection.execute(text(
            "SELECT d.device_id, d.room_id, r.room_number, d.registration_status, "
            "d.current_status, p.device_kind FROM room_device d "
            "JOIN room r ON r.room_id=d.room_id "
            "LEFT JOIN device_provisioning_profile p ON p.device_id=d.device_id "
            "ORDER BY d.device_id"
        )).all()
        manifests = {}
        manifest_root = Path(app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"]).resolve()
        if manifest_root.is_dir():
            for path in sorted(manifest_root.glob("physical-gateway-*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    manifests.setdefault(data.get("device_id"), []).append(path.name)
                except (OSError, ValueError, TypeError):
                    print("invalid_manifest", path.name)
        secret_root = Path(app.config["DEVICE_PROVISIONING_SECRET_DIR"]).resolve()
        retained_ids = []
        candidate_ids = []
        for device_id, room_id, room_number, registration, connectivity, kind in devices:
            enrollments = connection.execute(text(
                "SELECT enrollment_id, stage, secret_ref, activated_at "
                "FROM device_enrollment WHERE device_id=:device ORDER BY enrollment_id"
            ), {"device": device_id}).all()
            active = [row for row in enrollments if row.stage == "ACTIVE"
                      and row.activated_at is not None]
            keep = registration == "REGISTERED" and bool(active)
            (retained_ids if keep else candidate_ids).append(device_id)
            counts = {}
            for table, column in (
                ("device_enrollment", "device_id"),
                ("device_http_credential", "device_id"),
                ("emergency_radio_key_version", "device_id"),
                ("device_status_log", "device_id"),
                ("occupancy_event", "device_id"),
                ("assistance_request", "device_id"),
                ("emergency_broadcast_target", "recipient_device_id"),
                ("emergency_command", "device_id"),
                ("emergency_acknowledgment", "device_id"),
            ):
                counts[table] = connection.scalar(text(
                    f"SELECT count(*) FROM {table} WHERE {column}=:device"
                ), {"device": device_id})
            unresolved = connection.scalar(text(
                "SELECT count(*) FROM emergency_broadcast_target "
                "WHERE recipient_device_id=:device AND reservation_state='UNRESOLVED'"
            ), {"device": device_id})
            secret_count = sum((secret_root / f"{row.secret_ref}.json").is_file()
                               for row in enrollments)
            assistance = connection.execute(text(
                "SELECT status, count(*) FROM assistance_request "
                "WHERE device_id=:device GROUP BY status ORDER BY status"
            ), {"device": device_id}).all()
            logs = connection.execute(text(
                "SELECT category, count(*) FROM activity_log "
                "WHERE device_id=:device GROUP BY category ORDER BY category"
            ), {"device": device_id}).all()
            print("device", device_id, "room", room_number, "room_id", room_id,
                  "registration", registration, "connectivity", connectivity,
                  "kind", kind, "retention", "KEEP" if keep else "REMOVE_CANDIDATE",
                  "enrollments", [(row.enrollment_id, row.stage) for row in enrollments],
                  "secret_files", secret_count, "manifests", manifests.get(device_id, []),
                  "unresolved", unresolved, "assistance", assistance,
                  "activity_logs", logs, "refs", counts)
        print("manifest_without_device", sorted(set(manifests) - {row.device_id for row in devices}))
        candidate_private, retained_hashes = _file_pairs(
            app, connection, retained_ids, candidate_ids)
        print("private_pairings_verified", len(retained_hashes),
              "candidate_private_files", len(candidate_private))
        dependencies = connection.execute(text(
            "SELECT conrelid::regclass::text, confrelid::regclass::text, conname "
            "FROM pg_constraint WHERE contype='f' AND confrelid::regclass::text "
            "IN ('room_device', 'device_enrollment', 'occupancy_event', "
            "'assistance_request', 'notification') ORDER BY 2, 1, 3"
        )).all()
        for child, parent, constraint in dependencies:
            print("foreign_key", child, "references", parent, constraint)
        for table in ("room", "users", "role", "notification", "occupancy_event",
                      "assistance_request", "activity_log", "emergency_broadcast",
                      "emergency_broadcast_target"):
            print("table_count", table, connection.scalar(text(f"SELECT count(*) FROM {table}")))


if __name__ == "__main__":
    main()

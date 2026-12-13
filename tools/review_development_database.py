"""Read-only, secret-free inventory before an approved development migration."""

import json

from sqlalchemy import inspect, text

from database import create_app
from database.extensions import db
from simulation.development import report_legacy_blockers


def main():
    app = create_app()
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if url.database != "dbrooms" or url.host not in ("127.0.0.1", "localhost"):
        raise SystemExit("Review requires the existing local dbrooms development database")
    with app.app_context():
        revision = db.session.scalar(text("SELECT version_num FROM alembic_version"))
        tables = inspect(db.engine).get_table_names()
        names = ("room", "room_device", "users", "occupancy_event",
                 "assistance_request", "emergency_broadcast",
                 "emergency_broadcast_target", "emergency_legacy_blocker",
                 "emergency_command", "emergency_command_attempt",
                 "emergency_acknowledgment", "emergency_operation",
                 "emergency_radio_key_version", "activity_log",
                 "device_provisioning_profile", "device_http_credential",
                 "device_enrollment", "device_enrollment_challenge")
        counts = {name: db.session.scalar(text(f"SELECT count(*) FROM {name}"))
                  for name in names if name in tables}
        devices = [dict(row._mapping) for row in db.session.execute(text(
            "SELECT d.device_id, d.room_id, r.room_number, d.registration_status, "
            "d.current_status, d.radio_address, d.radio_key_id "
            "FROM room_device d JOIN room r ON r.room_id=d.room_id "
            "ORDER BY d.device_id"))]
        for row in devices:
            row["legacy_http_hash_configured"] = row["device_id"] in app.config[
                "DEVICE_API_KEY_HASHES"]
        result = {"database": url.database, "host": url.host,
                  "port": url.port or 5432, "revision": revision,
                  "counts": counts, "devices": devices,
                  "provisioning_tables_present": all(name in tables for name in (
                      "device_provisioning_profile", "device_http_credential",
                      "device_enrollment", "device_enrollment_challenge"))}
        result["duplicate_active_radio_key_devices"] = [row[0] for row in
            db.session.execute(text("SELECT device_id FROM emergency_radio_key_version "
                                    "WHERE state='ACTIVE' GROUP BY device_id HAVING count(*)>1"))]
        db.session.rollback()
    blockers = report_legacy_blockers(app)
    with app.app_context():
        for row in blockers:
            target_id = row["target_id"]
            broadcast_id = row["broadcast_id"]
            row["dependent_command_count"] = db.session.scalar(text(
                "SELECT count(*) FROM emergency_command WHERE target_id=:id"),
                {"id": target_id})
            row["dependent_acknowledgment_count"] = db.session.scalar(text(
                "SELECT count(*) FROM emergency_acknowledgment WHERE target_id=:id"),
                {"id": target_id})
            row["dependent_operation_count"] = db.session.scalar(text(
                "SELECT count(*) FROM emergency_operation WHERE target_id=:id"),
                {"id": target_id})
            row["broadcast_target_count"] = db.session.scalar(text(
                "SELECT count(*) FROM emergency_broadcast_target WHERE broadcast_id=:id"),
                {"id": broadcast_id})
        db.session.rollback()
    result["legacy_blockers"] = blockers
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()

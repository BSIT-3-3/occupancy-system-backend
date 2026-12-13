"""Read-only inventory for an owner-reviewed development test-data cleanup."""

import json

from sqlalchemy import inspect, text

from database import create_app
from database.extensions import db


def main():
    app = create_app()
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if url.database != "dbrooms" or url.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Review requires the local dbrooms development database")
    with app.app_context():
        revision = db.session.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != "d2a7c1e9f405":
            raise SystemExit("Unexpected database revision")
        broadcasts = [dict(row._mapping) for row in db.session.execute(text(
            "SELECT broadcast_id, protocol_mode, created_at, created_by "
            "FROM emergency_broadcast WHERE protocol_mode='LEGACY' "
            "ORDER BY broadcast_id"))]
        targets = [dict(row._mapping) for row in db.session.execute(text(
            "SELECT t.target_id, t.broadcast_id, t.room_id, r.room_number, "
            "t.recipient_device_id, t.delivery_status, t.dispatched_at, "
            "t.acknowledged_at, t.failure_reason, b.blocker_id, b.state "
            "FROM emergency_broadcast_target t "
            "JOIN emergency_broadcast e ON e.broadcast_id=t.broadcast_id "
            "JOIN room r ON r.room_id=t.room_id "
            "LEFT JOIN emergency_legacy_blocker b ON b.target_id=t.target_id "
            "WHERE e.protocol_mode='LEGACY' ORDER BY t.target_id"))]
        activity = [dict(row._mapping) for row in db.session.execute(text(
            "SELECT log_id, event_type, resource_type, resource_id, source_key "
            "FROM activity_log WHERE lower(coalesce(resource_type,'')) LIKE '%emerg%' "
            "OR lower(coalesce(event_type,'')) LIKE '%emerg%' "
            "ORDER BY log_id"))]
        notifications = [dict(row._mapping) for row in db.session.execute(text(
            "SELECT notification_id, notification_type, source_type, source_id "
            "FROM notification WHERE lower(coalesce(source_type,'')) LIKE '%emerg%' "
            "OR lower(coalesce(notification_type,'')) LIKE '%emerg%' "
            "ORDER BY notification_id"))]
        notification_reads = [dict(row._mapping) for row in db.session.execute(text(
            "SELECT user_id, notification_id FROM notification_read "
            "WHERE notification_id IN (SELECT notification_id FROM notification "
            "WHERE lower(coalesce(source_type,'')) LIKE '%emerg%' "
            "OR lower(coalesce(notification_type,'')) LIKE '%emerg%') "
            "ORDER BY notification_id, user_id"))]
        dependencies = []
        for table in inspect(db.engine).get_table_names():
            for fk in inspect(db.engine).get_foreign_keys(table):
                if fk["referred_table"].startswith("emergency_"):
                    count = db.session.scalar(text(f"SELECT count(*) FROM {table}"))
                    dependencies.append({"table": table, "references": fk["referred_table"],
                                         "constraint": fk["name"], "table_rows": count})
        db.session.rollback()
    print(json.dumps({"revision": revision, "broadcasts": broadcasts,
                      "targets": targets, "activity": activity,
                      "notifications": notifications,
                      "notification_reads": notification_reads,
                      "foreign_keys": dependencies},
                     indent=2, default=str))


if __name__ == "__main__":
    main()

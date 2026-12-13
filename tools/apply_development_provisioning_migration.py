"""Apply only the reviewed additive migration after a verified private backup."""

import argparse
import hashlib
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from flask_migrate import upgrade
from sqlalchemy import text

from database import create_app
from database.extensions import db
from tools.backup_development_database import BACKUP_DIR, _counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backup", required=True)
    parser.add_argument("--sha256", required=True)
    arguments = parser.parse_args()
    backup = Path(arguments.backup).resolve()
    if (BACKUP_DIR.resolve() not in backup.parents or not backup.is_file()
            or backup.suffix != ".dump"
            or hashlib.sha256(backup.read_bytes()).hexdigest() != arguments.sha256):
        raise SystemExit("Verified private backup path and SHA-256 are required")
    app = create_app()
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if url.database != "dbrooms" or url.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Migration requires the configured local dbrooms database")
    with app.app_context():
        revision = db.session.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != "e5f1a1b2c3d4":
            raise SystemExit("Database revision changed since migration review")
        if db.session.scalar(text("SELECT count(*) FROM emergency_radio_key_version")) != 0:
            raise SystemExit("Unexpected existing radio versions require re-review")
        before = _counts(db.engine)
        db.session.rollback()
        upgrade(directory="migrations", revision="d2a7c1e9f405")
        after = _counts(db.engine)
        if any(after.get(name) != count for name, count in before.items()):
            raise RuntimeError("Historical table counts changed during additive migration")
        current = db.session.scalar(text("SELECT version_num FROM alembic_version"))
        if current != "d2a7c1e9f405":
            raise RuntimeError("Unexpected migration revision after upgrade")
        for name in ("device_provisioning_profile", "device_http_credential",
                     "device_enrollment", "device_enrollment_challenge"):
            if after.get(name) != 0:
                raise RuntimeError("New provisioning table was not empty after upgrade")
        with db.engine.connect() as connection:
            drift = compare_metadata(MigrationContext.configure(connection), db.metadata)
        if drift:
            raise RuntimeError("Post-migration schema drift detected")
        db.session.rollback()
        print("Applied revision:", current)
        print("Historical tables preserved:", len(before))
        print("Provisioning tables added: 4; all empty")
        print("Post-migration schema drift: none")


if __name__ == "__main__":
    main()

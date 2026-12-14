"""Read-only local database checks used by the offline launchers."""

import argparse
import sys

from sqlalchemy import text

from database import create_app
from database.extensions import db


def snapshot(connection):
    revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    unresolved = connection.scalar(text(
        "SELECT count(*) FROM emergency_broadcast_target "
        "WHERE reservation_state = 'UNRESOLVED'"
    ))
    in_flight = connection.scalar(text(
        "SELECT count(*) FROM emergency_command "
        "WHERE transmission_state IN ('LEASED', 'PERMITTED', 'SENT_UNCONFIRMED')"
    ))
    return revision, unresolved, in_flight


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("database-ready", "safe-to-stop"))
    args = parser.parse_args(argv)
    try:
        app = create_app()
        url = app.config["SQLALCHEMY_DATABASE_URI"]
        if url.database != "dbrooms" or url.host not in ("localhost", "127.0.0.1") \
                or url.port not in (None, 5432):
            raise RuntimeError("Database identity differs from the paired local migration")
        with app.app_context(), db.engine.connect() as connection:
            revision, unresolved, in_flight = snapshot(connection)
        if revision != "c9d5e7f1a203":
            raise RuntimeError("Database migration revision is not the packaged revision")
        if args.mode == "safe-to-stop" and (unresolved or in_flight):
            print(f"shutdown_blocked unresolved_targets={unresolved} "
                  f"in_flight_commands={in_flight}")
            return 2
        print("database_ready" if args.mode == "database-ready" else "shutdown_safe")
        return 0
    except Exception as error:  # noqa: BLE001 -- never expose connection details to logs
        print(f"database_check_failed reason={type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

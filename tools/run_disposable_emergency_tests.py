"""Run PostgreSQL EM1 tests only inside a generated disposable database."""

import os
import subprocess
import sys
from uuid import uuid4

from sqlalchemy import create_engine

from database import create_app


def main():
    harness = len(sys.argv) == 2 and sys.argv[1] == "--harness"
    auth = len(sys.argv) == 2 and sys.argv[1] == "--auth"
    if len(sys.argv) > 1 and not (harness or auth):
        raise SystemExit("Use --harness, --auth, or no argument")
    source = create_app().config["SQLALCHEMY_DATABASE_URI"]
    if source.database != "dbrooms" or source.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Disposable test creation requires local development dbrooms")
    prefix = "em1_sim_test_" if harness else "phase7832_races_" if auth else "em1_sim_acceptance_"
    database = prefix + uuid4().hex[:16]
    admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
    admin_connect = admin.connect()
    try:
        admin_connect.exec_driver_sql(f'CREATE DATABASE "{database}"')
        test_url = source.set(database=database)
        environment = os.environ.copy()
        environment.update(EMERGENCY_TEST_POSTGRES_URL=test_url.render_as_string(
            hide_password=False), EMERGENCY_TEST_POSTGRES_ISOLATED="1")
        if harness:
            environment["EM1_HARNESS_TEST_POSTGRES_URL"] = test_url.render_as_string(
                hide_password=False)
        if auth:
            environment["AUTH_TEST_POSTGRES_URL"] = test_url.render_as_string(
                hide_password=False)
            environment["AUTH_TEST_POSTGRES_ISOLATED"] = "1"
        print("Running emergency PostgreSQL tests in disposable database", database,
              flush=True)
        paths = (["tests/test_emergency_desktop_harness_postgres.py"] if harness else
                 ["tests/test_refresh_auth_postgres.py"] if auth else [
            "tests/test_emergency_command_postgres.py",
            "tests/test_emergency_administration_postgres.py",
            "tests/test_emergency_e2e_postgres.py",
            "tests/test_emergency_database_foundation_postgres.py",
            "tests/test_emergency_integration_postgres.py"])
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", *paths],
                                env=environment, check=False)
        return result.returncode
    finally:
        admin_connect.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        admin_connect.close()
        admin.dispose()


if __name__ == "__main__":
    raise SystemExit(main())

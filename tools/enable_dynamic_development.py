"""One-time, non-secret configuration for the approved local EM1 simulator."""

from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import text

from simulation.dynamic import has_provisioning_revision

SETTINGS = {
    "EM1_DEV_SIMULATION_ENABLED": "1",
    "EM1_DEV_DYNAMIC_ENABLED": "1",
    "EM1_DEV_DATABASE_NAME": "dbrooms",
    "DEVICE_PROVISIONING_API_ENABLED": "1",
    "DEVICE_DYNAMIC_CREDENTIALS_ENABLED": "1",
    "DEVICE_PROVISIONING_SECRET_DIR": ".simulator/enrollment-secrets",
}


def main():
    path = Path(".env")
    if not path.is_file():
        raise SystemExit("Existing .env was not found")
    values = dotenv_values(path)
    if (values.get("DB_NAME") != "dbrooms"
            or values.get("DB_HOST") not in ("localhost", "127.0.0.1")
            or values.get("DB_PORT", "5432") != "5432"):
        raise SystemExit("The configured database is not local dbrooms")
    if any(key in values and values[key] != value for key, value in SETTINGS.items()):
        raise SystemExit("A dynamic development setting conflicts with the approved configuration")
    if values.get("TESTING") == "1":
        raise SystemExit("Normal development server must not enable Flask TESTING")
    # The migration is checked before modifying the local configuration.
    from database import create_app
    from database.extensions import db

    app = create_app()
    with app.app_context():
        if not has_provisioning_revision(db.session.scalar(
                text("SELECT version_num FROM alembic_version"))):
            raise SystemExit("The approved provisioning migration is required")
        db.session.rollback()
    missing = {key: value for key, value in SETTINGS.items() if key not in values}
    if missing:
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write("\n# Explicit local dynamic EM1 simulation (no physical serial transport)\n")
            for key, value in missing.items():
                stream.write(f"{key}={value}\n")
            stream.flush()
    print("Local dynamic simulation settings verified; added", len(missing),
          "non-secret settings to the existing .env")


if __name__ == "__main__":
    main()

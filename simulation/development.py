"""Explicit, database-paired dynamic EM1 development simulation."""

import os

from dotenv import load_dotenv
from flask import jsonify


def enabled():
    load_dotenv(override=False)
    return os.getenv("EM1_DEV_SIMULATION_ENABLED") == "1"


def _base_url():
    url = (os.getenv("BACKEND_URL") or os.getenv("BACKEND_API_URL") or "").rstrip("/")
    if url not in ("http://127.0.0.1:5000", "http://localhost:5000"):
        raise ValueError("Development EM1 simulator requires the loopback backend on port 5000")
    return url


def _database_identity():
    load_dotenv(override=False)
    name = os.getenv("DB_NAME", "")
    host = os.getenv("DB_HOST", "")
    if (not name or os.getenv("EM1_DEV_DATABASE_NAME") != name
            or host not in ("localhost", "127.0.0.1")
            or os.getenv("EM1_DEV_SIMULATION_ENABLED") != "1"):
        raise ValueError("Explicit local EM1 development mode and exact database name are required")
    return {"database": name, "host": host,
            "port": int(os.getenv("DB_PORT", "5432"))}


def configure_app(app):
    if app.config.get("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") is True and not enabled():
        raise ValueError("Controlled physical EM1 test requires explicit local development mode")
    if app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is True and not enabled():
        raise ValueError("Physical preparation requires explicit local development mode")
    if (app.config.get("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") is True
            and app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
        raise ValueError("Physical preparation must precede controlled transmission")
    if not enabled():
        return False
    if app.testing:
        raise ValueError("Normal development simulation must keep Flask TESTING disabled")
    if os.getenv("EM1_DEV_DYNAMIC_ENABLED") != "1":
        raise ValueError("Dynamic EM1 provisioning must be enabled for development simulation")

    from simulation.dynamic import configure_dynamic_app
    from simulation.routes import simulator_publication_bp

    identity = _database_identity()
    fingerprint = configure_dynamic_app(app, identity)
    app.register_blueprint(simulator_publication_bp)

    @app.get("/api/em1/development-health")
    def dynamic_development_health():
        return jsonify({"mode": "development_simulation_dynamic",
                        "database_identity": identity,
                        "agent_sha256": fingerprint,
                        "physical_test_prep_enabled":
                            app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is True,
                        "physical_test_transmit_enabled":
                            app.config.get("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") is True})

    return True

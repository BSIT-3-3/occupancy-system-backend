"""Non-mutating startup check for the normal local development server."""

from server import app, development_simulation
from simulation.development import _base_url


def main():
    if not development_simulation or app.testing:
        raise SystemExit("Dynamic development mode is not active with TESTING disabled")
    if app.config.get("EM1_DEV_DYNAMIC_ACTIVE") is not True:
        raise SystemExit("Dynamic simulator was not selected")
    if app.config.get("EM1_SIMULATION_API_ENABLED") is not True:
        raise SystemExit("Simulator publication is unavailable")
    if _base_url() not in ("http://127.0.0.1:5000", "http://localhost:5000"):
        raise SystemExit("Simulator backend URL is not the approved loopback port 5000")
    client = app.test_client()
    health = client.get("/api/em1/development-health")
    if health.status_code != 200 or health.json.get("mode") != "development_simulation_dynamic":
        raise SystemExit("Development backend health check failed")
    if client.get("/api/em1/development/devices").status_code != 401:
        raise SystemExit("Simulator discovery did not require agent authentication")
    print("Normal startup: dynamic simulation active, TESTING false, agent auth enforced")


if __name__ == "__main__":
    main()

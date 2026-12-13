"""One simulation capability check shared by publication and gateway routes."""

from flask import current_app


def simulation_enabled(*, publication=False):
    config = current_app.config
    isolated = (config.get("TESTING") is True
                and config.get("EM1_DESKTOP_HARNESS_ACTIVE") is True
                and config.get("EM1_DESKTOP_HARNESS_OWNER_VERIFIED") is True)
    test_gateway = config.get("TESTING") is True and not publication
    development = (config.get("TESTING") is False
                   and config.get("EM1_DEV_SIMULATION_ACTIVE") is True)
    return config.get("EM1_SIMULATION_API_ENABLED") is True and (
        isolated or test_gateway or development)

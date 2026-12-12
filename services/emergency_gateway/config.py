"""Validated simulator settings and injected key/clock dependencies."""

import math
from dataclasses import dataclass
from datetime import UTC, datetime

from flask import current_app

from services.errors import ConfigurationError


@dataclass(frozen=True)
class GatewaySettings:
    lease_seconds: float
    permit_seconds: float
    ack_seconds: float
    max_attempts: int
    key_provider: object
    claim_secret: bytes


def settings() -> GatewaySettings:
    values = []
    for key, default in (
        ("EM1_LEASE_SECONDS", 30),
        ("EM1_PERMIT_SECONDS", 2),
        ("EM1_ACK_SECONDS", 4),
    ):
        try:
            value = float(current_app.config.get(key, default))
        except (TypeError, ValueError) as error:
            raise ConfigurationError(f"Invalid {key}") from error
        if not math.isfinite(value) or value <= 0:
            raise ConfigurationError(f"Invalid {key}")
        values.append(value)
    attempts = current_app.config.get("EM1_MAX_ATTEMPTS", 3)
    if type(attempts) is not int or attempts < 1:
        raise ConfigurationError("Invalid EM1_MAX_ATTEMPTS")
    provider = current_app.config.get("EM1_RADIO_KEY_PROVIDER")
    secret = current_app.config.get("EM1_CLAIM_DERIVATION_KEY")
    if provider is None or not callable(getattr(provider, "get_key", None)):
        raise ConfigurationError("EM1 radio key provider is unavailable")
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ConfigurationError("EM1 claim derivation key is unavailable")
    return GatewaySettings(*values, attempts, provider, secret)


def utc_now():
    clock = current_app.config.get("EM1_CLOCK")
    value = clock() if clock is not None else datetime.now(UTC)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ConfigurationError("EM1 clock must return an aware datetime")
    return value.astimezone(UTC)

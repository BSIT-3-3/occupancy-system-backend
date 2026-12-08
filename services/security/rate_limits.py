import hashlib
import hmac
import os

from flask import current_app, request
from flask_limiter.util import get_remote_address


def _limit(env_key, default):
    return os.getenv(env_key, default)


# Public authentication endpoints — strict limits to blunt brute-force attempts.
AUTH_LOGIN = _limit("RATE_LIMIT_AUTH_LOGIN", "10/minute")
AUTH_REGISTER = _limit("RATE_LIMIT_AUTH_REGISTER", "5/minute")
AUTH_REFRESH = _limit("RATE_LIMIT_AUTH_REFRESH", "30/minute")

# Authenticated administrator endpoints.
READ = _limit("RATE_LIMIT_READ", "240/minute")
WRITE = _limit("RATE_LIMIT_WRITE", "60/minute")

# Device-facing endpoints. Generous so periodic monitoring and event reporting
# are never blocked.
DEVICE = _limit("RATE_LIMIT_DEVICE", "600/minute")
ASSISTANCE = _limit("RATE_LIMIT_ASSISTANCE", "120/minute")


def gateway_key_func():
    """Rate-limit Gateway traffic by its credential or the client address."""
    credential = request.headers.get("X-Gateway-Key")
    configured = current_app.config.get("GATEWAY_API_KEY")
    if credential and isinstance(configured, str) and hmac.compare_digest(credential, configured):
        return "gateway:" + hashlib.sha256(credential.encode("utf-8")).hexdigest()
    return "addr:" + get_remote_address()

import hmac
from functools import wraps

from flask import current_app, request

from api.responses import error_response


def gateway_required(fn):
    """Require the configured shared Gateway credential on node-facing HTTP routes."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        configured = current_app.config.get("GATEWAY_API_KEY")
        if not isinstance(configured, str) or not configured:
            current_app.logger.error("Gateway API key is not configured")
            return error_response("Gateway authentication is not configured", 503)
        supplied = request.headers.get("X-Gateway-Key", "")
        if not hmac.compare_digest(supplied, configured):
            return error_response("Invalid Gateway credentials", 401)
        return fn(*args, **kwargs)

    return wrapper

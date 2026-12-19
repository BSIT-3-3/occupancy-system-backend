from flask import current_app, request
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db
from services.activity_log.logs import add_log

_AUDITED_BLUEPRINTS = {
    "users": "user",
    "roles": "role",
    "user_profiles": "user_profile",
    "room_management": "room",
    "device_management": "device",
    "assistance": "assistance_request",
    "occupancy": "occupancy_event",
}
_RESOURCE_IDS = (
    "user_id",
    "role_id",
    "room_id",
    "device_id",
    "request_id",
    "event_id",
    "broadcast_id",
)


def _safe_id(value, maximum=50):
    if value is None:
        return None
    value = str(value)
    return value if len(value) <= maximum else None


def _actor_id():
    try:
        return _safe_id(get_jwt_identity())
    except RuntimeError:
        return None


def _response_data(response):
    value = response.get_json(silent=True) if response.is_json else None
    return value if isinstance(value, dict) else {}


def _resource_id(data):
    path_values = request.view_args or {}
    for key in _RESOURCE_IDS:
        if key in path_values:
            return _safe_id(path_values[key])
    for key in _RESOURCE_IDS:
        if key in data:
            return _safe_id(data[key])
    for key in ("user", "room", "device", "event"):
        nested = data.get(key)
        if isinstance(nested, dict):
            for id_key in _RESOURCE_IDS:
                if id_key in nested:
                    return _safe_id(nested[id_key])
    return None


def _entry_for_response(response):
    endpoint = request.endpoint or "unknown"
    blueprint, _, action = endpoint.partition(".")
    status = response.status_code
    data = _response_data(response)
    details = {"endpoint": endpoint, "http_status": status}

    if status >= 500:
        return {
            "category": "SYSTEM",
            "event_type": "REQUEST_FAILED",
            "details": details,
        }

    if endpoint == "authentication.login":
        if status == 200:
            user = data.get("user")
            actor_id = _safe_id(user.get("user_id")) if isinstance(user, dict) else None
            return {
                "category": "AUDIT",
                "event_type": "AUTH_LOGIN_SUCCEEDED",
                "actor_id": actor_id,
                "resource_type": "session",
                "details": details,
            }
        if status in (401, 403):
            return {
                "category": "AUDIT",
                "event_type": "AUTH_LOGIN_REJECTED",
                "resource_type": "session",
                "details": details,
            }

    if (
        endpoint
        in {
            "authentication.refresh",
            "authentication.logout",
            "authentication.logout_all",
            "authentication.register",
        }
        and 200 <= status < 300
    ):
        return {
            "category": "AUDIT",
            "event_type": f"AUTH_{action.upper()}",
            "actor_id": _actor_id(),
            "resource_type": "session" if action != "register" else "user",
            "resource_id": _resource_id(data),
            "details": details,
        }

    if endpoint == "device_management.physical_gateway_presence":
        # The service audits only first reports, routing changes, and recovery
        # after a reporting gap. Routine successful reports are monitoring data.
        if status in (400, 401, 403, 409, 429):
            return {
                "category": "AUDIT",
                "event_type": "GATEWAY_PRESENCE_REJECTED",
                "actor_id": _actor_id(),
                "resource_type": "physical_gateway",
                "details": details,
            }
        return None

    if (
        blueprint in _AUDITED_BLUEPRINTS
        and request.method
        in {
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }
        and 200 <= status < 300
    ):
        # The device-created occupancy and assistance records are event logs;
        # only administrator mutations are audit records.
        if endpoint in {
            "assistance.create_assistance_request",
            "occupancy.create_occupancy_event",
        }:
            return None
        return {
            "category": "AUDIT",
            "event_type": action.upper(),
            "actor_id": _actor_id(),
            "resource_type": _AUDITED_BLUEPRINTS[blueprint],
            "resource_id": _resource_id(data),
            "details": {**details, "method": request.method},
        }

    if (
        blueprint == "gateway"
    ) and status in (400, 401, 403, 404, 409):
        path_device = (request.view_args or {}).get("device_id")
        return {
            "category": "COMMUNICATION",
            "event_type": "GATEWAY_REQUEST_REJECTED",
            "device_id": _safe_id(path_device, 20),
            "details": details,
        }
    return None


def register_request_logging(app):
    @app.after_request
    def record_request_activity(response):
        entry = _entry_for_response(response)
        if entry is None:
            return response
        try:
            add_log(**entry)
            db.session.commit()
        except SQLAlchemyError as error:
            db.session.rollback()
            current_app.logger.error(
                "Activity log write failed (%s)", type(error).__name__
            )
        return response

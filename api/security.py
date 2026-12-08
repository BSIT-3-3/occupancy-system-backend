from datetime import UTC, datetime
from functools import wraps

from flask import request
from flask_jwt_extended import get_jwt, get_jwt_identity, jwt_required
from flask_jwt_extended.utils import decode_token
from sqlalchemy.exc import SQLAlchemyError

from api.responses import database_error_response, error_response, service_error_response
from database.extensions import db, jwt
from database.models.refresh_token import RefreshToken
from database.models.user_session import UserSession
from services.errors import ServiceError
from services.security.device_auth import authenticate_device_key
from services.authentication.user import get_user


@jwt.unauthorized_loader
def _missing_token(_reason):
    return error_response("Authentication required", 401)


@jwt.invalid_token_loader
def _invalid_token(_reason):
    return error_response("Invalid access token", 401)


@jwt.expired_token_loader
def _expired_token(_jwt_header, jwt_payload):
    if jwt_payload.get("type") == "refresh":
        return error_response("Refresh token has expired", 401)
    return error_response("Access token has expired", 401)


@jwt.revoked_token_loader
def _revoked_token(_jwt_header, jwt_payload):
    if jwt_payload.get("type") == "refresh":
        return error_response("Refresh token has been revoked", 401)
    return error_response("Access token has been revoked", 401)


@jwt.token_in_blocklist_loader
def _token_is_revoked(_jwt_header, jwt_payload):
    """Reject tokens whose backing session or refresh-token record is inactive."""
    try:
        session_id = int(jwt_payload.get("sid"))
        user_id = int(jwt_payload.get("sub"))
    except (TypeError, ValueError):
        return True

    session = db.session.get(UserSession, session_id)
    now = datetime.now(UTC)
    if (
        session is None
        or session.user_id != user_id
        or session.revoked_at is not None
        or _as_utc(session.expires_at) <= now
    ):
        return True

    if jwt_payload.get("type") == "access":
        return False
    if jwt_payload.get("type") != "refresh":
        return True

    token_record = db.session.query(RefreshToken).filter_by(
        jti=jwt_payload.get("jti")
    ).first()
    # Consumed refresh tokens reach the refresh route so reuse can revoke the
    # complete session. All other revoked states are rejected here.
    return (
        token_record is None
        or token_record.session_id != session_id
        or token_record.revoked_at is not None
    )




def admin_required(view):
    @wraps(view)
    @jwt_required()
    def wrapped(*args, **kwargs):
        claims = get_jwt()
        identity = get_jwt_identity()
        try:
            user_id = int(identity)
        except (TypeError, ValueError):
            return error_response("Invalid access token", 401)

        try:
            user, status = validate_admin_claims(claims)
            if user is None:
                return error_response(
                    "Authentication required" if status == 401 else "Admin access required",
                    status,
                )
        except SQLAlchemyError as error:
            return database_error_response("authorization.admin", error)

        return view(*args, **kwargs)

    return wrapped


def validate_admin_claims(claims):
    """Return (active admin, None) or (None, HTTP status) for verified JWT claims.

    REST callers still use @jwt_required, which verifies signatures, expiry, and
    the registered blocklist callback. Socket transports can decode a token and
    call this same function to apply the session and administrator checks.
    """
    if not isinstance(claims, dict) or claims.get("type") != "access":
        return None, 401
    try:
        user_id = int(claims.get("sub"))
        session_id = int(claims.get("sid"))
    except (TypeError, ValueError):
        return None, 401

    session = db.session.get(UserSession, session_id)
    if (
        session is None
        or session.user_id != user_id
        or session.revoked_at is not None
        or _as_utc(session.expires_at) <= datetime.now(UTC)
    ):
        return None, 401

    user = get_user(user_id)
    if user is None:
        return None, 401
    if (user.status or "").upper() != "ACTIVE" or user.role is None:
        return None, 403
    if user.role.role_name != "ADMIN":
        return None, 403
    return user, None


def validate_admin_access_token(token):
    """Decode and authorize an access token for a future non-HTTP transport."""
    if not isinstance(token, str) or not token:
        return None, 401
    try:
        claims = decode_token(token)
    except Exception:
        return None, 401
    return validate_admin_claims(claims)


def device_required(view):
    """Require the request's X-Device-Key to match its device and room."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        device_id = kwargs.get("device_id") or data.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            # Let endpoint validation return its established 400 for malformed
            # payloads that cannot yet identify a credential principal.
            return view(*args, **kwargs)
        room_id = data.get("room_id")
        if room_id is not None and (type(room_id) is not int or room_id <= 0):
            return error_response("room_id must be a positive integer", 400)

        try:
            device = authenticate_device_key(
                device_id, request.headers.get("X-Device-Key"), room_id=room_id
            )
        except ServiceError as error:
            return service_error_response(error)
        except SQLAlchemyError as error:
            return database_error_response("device.authentication", error)
        if device is None:
            return error_response("Invalid device credentials", 401)
        return view(*args, **kwargs)

    return wrapped


def _as_utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)

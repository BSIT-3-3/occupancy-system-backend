from flask import Blueprint
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from api.authentication.validation import (
    validate_integer_field,
    validate_json_request,
    validate_optional_string_field,
    validate_string_field,
)
from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
    unexpected_error_response,
)
from api.security import admin_required
from database.extensions import db, limiter
from services.authentication import user as user_service
from services.errors import ServiceError
from services.security.rate_limits import READ, WRITE

users_bp = Blueprint("users", __name__)


def _validate_user_payload(*, creating):
    required = ["username", "role_id"]
    if creating:
        required.append("password")
    data, error = validate_json_request(required)
    if error:
        return None, error

    data["username"], error = validate_string_field(data, "username")
    if error:
        return None, error
    if len(data["username"]) > 50:
        return None, error_response("username must not exceed 50 characters", 400)

    data["role_id"], error = validate_integer_field(data, "role_id")
    if error:
        return None, error

    if creating or "password" in data:
        password = data.get("password")
        if not isinstance(password, str) or (creating and not password):
            return None, error_response("password must be a non-empty string", 400)
        if password and len(password) < 8:
            return None, error_response(
                "Admin passwords must be at least 8 characters", 400
            )

    for field, limit in (("full_name", 100), ("status", 20)):
        if field not in data:
            continue
        data[field], error = validate_optional_string_field(data, field, limit)
        if error:
            return None, error
        if field == "status" and data[field] is None:
            return None, error_response("status must be a string", 400)

    return data, None


@users_bp.post("/users")
@limiter.limit(WRITE)
@admin_required
def create_user():
    data, error = _validate_user_payload(creating=True)
    if error:
        return error
    try:
        user = user_service.create_user(data)
    except ServiceError as error:
        return service_error_response(error)
    except IntegrityError as error:
        return database_error_response(
            "user.create", error, conflict_message="Username already exists"
        )
    except SQLAlchemyError as error:
        return database_error_response("user.create", error)
    except (AttributeError, TypeError, ValueError) as error:
        return unexpected_error_response("user.create", error)

    return success_response(user.to_dict(), 201)


@users_bp.get("/users")
@limiter.limit(READ)
@admin_required
def get_users():
    try:
        users = user_service.list_users()
        return success_response([user.to_dict() for user in users])
    except SQLAlchemyError as error:
        return database_error_response("user.list", error)
    except (AttributeError, TypeError, ValueError) as error:
        return unexpected_error_response("user.list", error)


@users_bp.get("/users/<int:user_id>")
@limiter.limit(READ)
@admin_required
def get_user(user_id):
    try:
        user = user_service.get_user(user_id)
        if user is None:
            return error_response("User not found", 404)
        return success_response(user.to_dict())
    except SQLAlchemyError as error:
        return database_error_response("user.get", error)
    except (AttributeError, TypeError, ValueError) as error:
        return unexpected_error_response("user.get", error)


@users_bp.put("/users/<int:user_id>")
@limiter.limit(WRITE)
@admin_required
def update_user(user_id):
    try:
        existing_user = user_service.get_user(user_id)
    except SQLAlchemyError as error:
        return database_error_response("user.get", error)
    if existing_user is None:
        return error_response("User not found", 404)

    data, error = _validate_user_payload(creating=False)
    if error:
        return error
    try:
        user = user_service.update_user(existing_user, data)
    except ServiceError as error:
        db.session.rollback()
        return service_error_response(error)
    except IntegrityError as error:
        return database_error_response(
            "user.update", error, conflict_message="Username already exists"
        )
    except SQLAlchemyError as error:
        return database_error_response("user.update", error)
    except (AttributeError, TypeError, ValueError) as error:
        return unexpected_error_response("user.update", error)

    return success_response(user.to_dict())


@users_bp.delete("/users/<int:user_id>")
@limiter.limit(WRITE)
@admin_required
def delete_user(user_id):
    try:
        user_service.delete_user(user_id, get_jwt_identity())
    except ServiceError as error:
        db.session.rollback()
        return service_error_response(error)
    except IntegrityError as error:
        return database_error_response(
            "user.delete", error, conflict_message="User cannot be deleted"
        )
    except SQLAlchemyError as error:
        return database_error_response("user.delete", error)

    return success_response({"message": "User archived"}, 200)


def _transition_account(user_id, action):
    try:
        user = user_service.transition_account(user_id, action, get_jwt_identity())
        return success_response(user.to_dict())
    except ServiceError as error:
        db.session.rollback()
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("user." + action, error)


@users_bp.post("/users/<int:user_id>/approve")
@limiter.limit(WRITE)
@admin_required
def approve_user(user_id):
    """Approve a pending registration and grant ADMIN access.
    ---
    tags: [Users]
    responses:
      200: {description: Account approved}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: User not found}
      409: {description: Account is no longer pending}
    """
    return _transition_account(user_id, "approve")


@users_bp.post("/users/<int:user_id>/reject")
@limiter.limit(WRITE)
@admin_required
def reject_user(user_id):
    """Reject a pending registration.
    ---
    tags: [Users]
    responses:
      200: {description: Registration rejected}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: User not found}
      409: {description: Account is no longer pending}
    """
    return _transition_account(user_id, "reject")


@users_bp.post("/users/<int:user_id>/activate")
@limiter.limit(WRITE)
@admin_required
def activate_user(user_id):
    """Reactivate an inactive administrator.
    ---
    tags: [Users]
    responses:
      200: {description: Account activated}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: User not found}
      409: {description: Account is not an inactive administrator}
    """
    return _transition_account(user_id, "activate")


@users_bp.post("/users/<int:user_id>/deactivate")
@limiter.limit(WRITE)
@admin_required
def deactivate_user(user_id):
    """Deactivate an administrator and revoke sessions.
    ---
    tags: [Users]
    responses:
      200: {description: Account deactivated}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: User not found}
      409: {description: Account is ineligible or is the last active administrator}
    """
    return _transition_account(user_id, "deactivate")

"""Administrator-only EM1 termination APIs."""
from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import SQLAlchemyError

from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
)
from api.security import admin_required
from services.emergency_command.administration import (
    read_broadcast,
    recover_stop,
    terminate,
)
from services.errors import ServiceError

em1_admin_bp = Blueprint("em1_admin", __name__, url_prefix="/api/admin/em1")


def _run(work):
    try:
        return success_response(work())
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("em1.administration", error)


def _action(work):
    request.max_content_length = 1025
    if len(request.get_data(cache=True)) > 1024:
        return error_response("EM1 request body exceeds 1024 bytes", 413)
    request.max_content_length = 1024
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"reason"}:
        return error_response("A reason is required", 400)
    return _run(lambda: work(
        actor_id=int(get_jwt_identity()), reason=data["reason"],
        idempotency_key=request.headers.get("Idempotency-Key"),
    ))


@em1_admin_bp.get("/broadcasts/<int:broadcast_id>")
@admin_required
def detail(broadcast_id):
    """Read independent emergency lifecycle projections.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: broadcast_id, required: true, type: integer}
    responses:
      200: {description: Current target and acknowledgment projections}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: EM1 broadcast not found}
    """
    return _run(lambda: read_broadcast(broadcast_id, actor_id=int(get_jwt_identity())))


@em1_admin_bp.post("/broadcasts/<int:broadcast_id>/targets/<int:target_id>/resolve")
@admin_required
def resolve(broadcast_id, target_id):
    """Resolve one emergency target.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: broadcast_id, required: true, type: integer}
      - {in: path, name: target_id, required: true, type: integer}
      - {in: header, name: Idempotency-Key, required: true, type: string, maxLength: 100}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
    responses:
      200: {description: Accepted operation snapshot; termination may remain pending}
      400: {description: Invalid reason or idempotency key}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: EM1 resource not found}
      409: {description: Conflicting intent, request key or recovery state}
      413: {description: Body exceeds 1024 bytes}
    """
    return _action(lambda **kwargs: terminate(
        broadcast_id, target_id=target_id, intent="RESOLVE", **kwargs))


@em1_admin_bp.post("/broadcasts/<int:broadcast_id>/resolve-all")
@admin_required
def resolve_all(broadcast_id):
    """Accept resolution for eligible broadcast targets.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: broadcast_id, required: true, type: integer}
      - {in: header, name: Idempotency-Key, required: true, type: string, maxLength: 100}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
    responses:
      200: {description: Accepted operation snapshot; termination may remain pending}
      400: {description: Invalid reason or idempotency key}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: EM1 resource not found}
      409: {description: Conflicting intent, request key or recovery state}
      413: {description: Body exceeds 1024 bytes}
    """
    return _action(lambda **kwargs: terminate(broadcast_id, intent="RESOLVE", **kwargs))


@em1_admin_bp.post("/broadcasts/<int:broadcast_id>/targets/<int:target_id>/cancel")
@admin_required
def cancel(broadcast_id, target_id):
    """Cancel one emergency target.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: broadcast_id, required: true, type: integer}
      - {in: path, name: target_id, required: true, type: integer}
      - {in: header, name: Idempotency-Key, required: true, type: string, maxLength: 100}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
    responses:
      200: {description: Accepted operation snapshot; termination may remain pending}
      400: {description: Invalid reason or idempotency key}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: EM1 resource not found}
      409: {description: Conflicting intent, request key or recovery state}
      413: {description: Body exceeds 1024 bytes}
    """
    return _action(lambda **kwargs: terminate(
        broadcast_id, target_id=target_id, intent="CANCEL", **kwargs))


@em1_admin_bp.post("/commands/<int:command_id>/recover")
@admin_required
def recover(command_id):
    """Authorize one additional STOP attempt.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: command_id, required: true, type: integer}
      - {in: header, name: Idempotency-Key, required: true, type: string, maxLength: 100}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
    responses:
      200: {description: Accepted operation snapshot; termination may remain pending}
      400: {description: Invalid reason or idempotency key}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: EM1 resource not found}
      409: {description: Conflicting intent, request key or recovery state}
      413: {description: Body exceeds 1024 bytes}
    """
    return _action(lambda **kwargs: recover_stop(command_id, **kwargs))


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
    list_broadcasts,
    read_broadcast,
    recover_stop,
    terminate,
)
from services.emergency_command.operations import schedule, send_eligibility
from services.emergency_command.reconciliation import list_exposures, reconcile
from services.errors import ServiceError

em1_admin_bp = Blueprint("em1_admin", __name__, url_prefix="/api/admin/em1")


def _run(work):
    try:
        return success_response(work())
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("em1.administration", error)


def _action(work, *fields):
    request.max_content_length = 1025
    if len(request.get_data(cache=True)) > 1024:
        return error_response("EM1 request body exceeds 1024 bytes", 413)
    request.max_content_length = 1024
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"reason", *fields}:
        return error_response("Invalid operation fields or missing reason", 400)
    return _run(lambda: work(
        actor_id=int(get_jwt_identity()), reason=data["reason"],
        idempotency_key=request.headers.get("Idempotency-Key"),
        **{field: data[field] for field in fields},
    ))


@em1_admin_bp.get("/broadcasts")
@admin_required
def list_em1_broadcasts():
    """List bounded EM1 history, excluding legacy records and sensitive evidence.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: query, name: limit, type: integer, default: 25, minimum: 1, maximum: 100}
      - {in: query, name: offset, type: integer, default: 0, minimum: 0, maximum: 100000}
      - {in: query, name: schedule_state, type: string, enum: [ACTIVE, HELD, CLOSED]}
    responses:
      200: {description: EM1 history items, counts, total and pagination metadata}
      400: {description: Invalid pagination or filter}
      401: {description: Authentication required}
      403: {description: Active administrator required}
    """
    try:
        limit = int(request.args.get("limit", "25"))
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        return error_response("Invalid EM1 history pagination", 400)
    if set(request.args) - {"limit", "offset", "schedule_state"}:
        return error_response("Unsupported EM1 history query field", 400)
    if any(len(request.args.getlist(name)) != 1 for name in request.args):
        return error_response("Repeated EM1 history query field", 400)
    return _run(lambda: list_broadcasts(
        actor_id=int(get_jwt_identity()), limit=limit, offset=offset,
        schedule_state=request.args.get("schedule_state")))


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


@em1_admin_bp.get("/rooms/<int:room_id>/eligibility")
@admin_required
def eligibility(room_id):
    """Check advisory EM1 publication eligibility.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: room_id, required: true, type: integer}
    responses:
      200: {description: Current projection}
      400: {description: Invalid request}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Resource not found}
      409: {description: Conflicting state or unverified evidence}
    """
    return _run(lambda: send_eligibility(room_id, actor_id=int(get_jwt_identity())))


@em1_admin_bp.post("/broadcasts/<int:broadcast_id>/hold")
@admin_required
def hold(broadcast_id):
    """Hold new ALERT authorizations.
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
          required: [reason, expected_version]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
            expected_version: {type: integer, minimum: 1}
    responses:
      200: {description: Persisted result snapshot}
      400: {description: Invalid request}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Resource not found}
      409: {description: Conflicting state or unverified evidence}
    """
    return _action(lambda **kw: schedule(broadcast_id, action="HOLD", **kw), "expected_version")


@em1_admin_bp.post("/broadcasts/<int:broadcast_id>/resume")
@admin_required
def resume(broadcast_id):
    """Revalidate and resume eligible ALERTs.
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
          required: [reason, expected_version]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
            expected_version: {type: integer, minimum: 1}
    responses:
      200: {description: Persisted result snapshot}
      400: {description: Invalid request}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Resource not found}
      409: {description: Conflicting state or unverified evidence}
    """
    return _action(lambda **kw: schedule(broadcast_id, action="RESUME", **kw), "expected_version")


@em1_admin_bp.post("/broadcasts/<int:broadcast_id>/prepare-correction")
@admin_required
def prepare_correction(broadcast_id):
    """Request termination before a linked correction.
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
          required: [reason, expected_version]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
            expected_version: {type: integer, minimum: 1}
    responses:
      200: {description: Persisted result snapshot}
      400: {description: Invalid request}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Resource not found}
      409: {description: Conflicting state or unverified evidence}
    """
    return _action(lambda **kw: terminate(broadcast_id, intent="CANCEL", correction=True, **kw),
                   "expected_version")


@em1_admin_bp.get("/legacy-blockers")
@admin_required
def legacy_blockers():
    """List unresolved legacy exposures by original target.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    responses:
      200: {description: Current projection}
      400: {description: Invalid request}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Resource not found}
      409: {description: Conflicting state or unverified evidence}
    """
    return _run(lambda: list_exposures(actor_id=int(get_jwt_identity())))


@em1_admin_bp.post("/legacy-targets/<int:target_id>/reconcile")
@admin_required
def reconcile_legacy(target_id):
    """Verify external evidence and clear one legacy exposure.
    ---
    tags: [EM1 Administration]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: target_id, required: true, type: integer}
      - {in: header, name: Idempotency-Key, required: true, type: string, maxLength: 100}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason, evidence_kind, evidence_reference]
          properties:
            reason: {type: string, minLength: 1, maxLength: 500}
            evidence_kind: {type: string, enum: [NEVER_SENT, STOP_ACK, LOCAL_REPORT]}
            evidence_reference: {type: string, maxLength: 120}
    responses:
      200: {description: Persisted result snapshot}
      400: {description: Invalid request}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Resource not found}
      409: {description: Conflicting state or unverified evidence}
    """
    return _action(lambda **kw: reconcile(target_id, **kw), "evidence_kind", "evidence_reference")


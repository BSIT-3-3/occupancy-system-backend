"""Simulator publication route for isolated harness or explicit development mode."""

from flask import Blueprint, current_app, request
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import SQLAlchemyError

from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
)
from api.security import admin_required
from services.emergency_command.administration import read_broadcast
from services.emergency_command.publication import publish_em1
from services.errors import ServiceError
from simulation.access import simulation_enabled

simulator_publication_bp = Blueprint(
    "em1_simulator_publication", __name__, url_prefix="/api/admin/em1/simulator"
)


@simulator_publication_bp.post("/broadcasts")
@admin_required
def publish_simulated_broadcast():
    """Publish only inside an approved loopback simulator mode.
    ---
    tags: [EM1 Simulator]
    security: [{Bearer: []}]
    parameters:
      - {in: header, name: Idempotency-Key, required: true, type: string, maxLength: 100}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [message_text, target_room_ids]
          properties:
            message_text: {type: string, description: 1-60 UTF-8 bytes}
            target_room_ids: {type: array, items: {type: integer}}
            supersedes_broadcast_id: {type: integer, description: Prepared original broadcast}
    responses:
      201: {description: Persisted EM1 broadcast detail; identical replay returns the same ID}
      400: {description: Invalid request, message, recipient or key}
      401: {description: Authentication required}
      403: {description: Active administrator required}
      404: {description: Simulator route unavailable outside the isolated harness}
      409: {description: Reservation, legacy exposure, idempotency or correction conflict}
      413: {description: Request body exceeds 1024 bytes}
    """
    if not simulation_enabled(publication=True):
        return error_response("Simulator publication is unavailable", 404)
    request.max_content_length = 1025
    if len(request.get_data(cache=True)) > 1024:
        return error_response("EM1 request body exceeds 1024 bytes", 413)
    request.max_content_length = 1024
    data = request.get_json(silent=True)
    if (not isinstance(data, dict)
            or not {"message_text", "target_room_ids"}.issubset(data)
            or set(data) - {"message_text", "target_room_ids", "supersedes_broadcast_id"}):
        return error_response("Invalid simulator publication fields", 400)
    try:
        broadcast = publish_em1(
            message_text=data["message_text"], target_room_ids=data["target_room_ids"],
            actor_id=int(get_jwt_identity()),
            idempotency_key=request.headers.get("Idempotency-Key"),
            key_provider=current_app.config["EM1_RADIO_KEY_PROVIDER"],
            supersedes_broadcast_id=data.get("supersedes_broadcast_id"),
        )
        return success_response(read_broadcast(broadcast.broadcast_id,
                                               actor_id=int(get_jwt_identity())), 201)
    except ServiceError as error:
        return service_error_response(error)
    except SQLAlchemyError as error:
        return database_error_response("em1.simulator.publish", error)

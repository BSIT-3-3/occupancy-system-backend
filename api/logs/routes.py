from flask import Blueprint, request
from sqlalchemy.exc import SQLAlchemyError

from api.responses import database_error_response, error_response, success_response
from api.security import admin_required
from database.extensions import db, limiter
from database.models.activity_log import ActivityLog
from services.activity_log.logs import list_logs
from services.security.rate_limits import READ

logs_bp = Blueprint("logs", __name__, url_prefix="/api/logs")
_CATEGORIES = {
    "events": "EVENT",
    "system": "SYSTEM",
    "communication": "COMMUNICATION",
    "audit": "AUDIT",
}


@logs_bp.get("/<category>")
@limiter.limit(READ)
@admin_required
def get_logs(category):
    """List a category of logs with bounded filtering and pagination.
    ---
    tags: [Logs]
    security:
      - Bearer: []
    parameters:
      - {in: path, name: category, required: true, type: string, enum: [events, system, communication, audit]}
      - {in: query, name: before_id, type: integer}
      - {in: query, name: limit, type: integer, default: 50}
      - {in: query, name: event_type, type: string}
      - {in: query, name: room_id, type: integer}
      - {in: query, name: device_id, type: string}
      - {in: query, name: actor_id, type: string}
    responses:
      200: {description: Log page and next cursor}
      400: {description: Invalid query parameter}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: Unknown log category}
    """
    if category not in _CATEGORIES:
        return error_response("Log category not found", 404)
    try:
        limit = int(request.args.get("limit", "50"))
        before_id = request.args.get("before_id")
        before_id = int(before_id) if before_id is not None else None
        room_id = request.args.get("room_id")
        room_id = int(room_id) if room_id is not None else None
    except ValueError:
        return error_response("limit, before_id, and room_id must be integers", 400)
    if (
        not 1 <= limit <= 100
        or (before_id is not None and before_id <= 0)
        or (room_id is not None and room_id <= 0)
    ):
        return error_response("Invalid pagination or room_id value", 400)
    event_type = request.args.get("event_type")
    device_id = request.args.get("device_id")
    actor_id = request.args.get("actor_id")
    if any(
        value is not None and (not value.strip() or len(value) > maximum)
        for value, maximum in ((event_type, 80), (device_id, 20), (actor_id, 50))
    ):
        return error_response("Invalid log filter value", 400)
    try:
        items = list_logs(
            _CATEGORIES[category],
            before_id=before_id,
            event_type=event_type,
            room_id=room_id,
            device_id=device_id,
            actor_id=actor_id,
            limit=limit,
        )
        return success_response(
            {
                "items": [item.to_dict() for item in items],
                "next_cursor": items[-1].log_id if items else None,
            }
        )
    except SQLAlchemyError as error:
        return database_error_response("logs.list", error)


@logs_bp.get("/<category>/<int:log_id>")
@limiter.limit(READ)
@admin_required
def get_log(category, log_id):
    """Read one log in its category.
    ---
    tags: [Logs]
    security:
      - Bearer: []
    parameters:
      - {in: path, name: category, required: true, type: string}
      - {in: path, name: log_id, required: true, type: integer}
    responses:
      200: {description: Log record}
      401: {description: Authentication required}
      403: {description: Administrator access required}
      404: {description: Log not found}
    """
    if category not in _CATEGORIES:
        return error_response("Log category not found", 404)
    try:
        item = db.session.get(ActivityLog, log_id)
        if item is None or item.category != _CATEGORIES[category]:
            return error_response("Log not found", 404)
        return success_response(item.to_dict())
    except SQLAlchemyError as error:
        return database_error_response("logs.get", error)

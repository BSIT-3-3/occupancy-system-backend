from flask import Blueprint, request
from sqlalchemy.exc import SQLAlchemyError

from api.responses import database_error_response, error_response, success_response
from api.security import admin_required
from database.extensions import limiter
from services.notification.notifications import list_notifications
from services.security.rate_limits import READ

notifications_bp = Blueprint("notifications", __name__, url_prefix="/api/notifications")


@notifications_bp.get("")
@limiter.limit(READ)
@admin_required
def get_notifications():
    """List recent administrator notifications for desktop polling.
    ---
    tags:
      - Notifications
    security:
      - Bearer: []
    parameters:
      - in: query
        name: after_id
        type: integer
        description: Return notifications newer than this ID
      - in: query
        name: limit
        type: integer
        default: 50
    responses:
      200:
        description: Notifications and next polling cursor
      400:
        description: Invalid query parameters
      401:
        description: Authentication required
      403:
        description: Administrator access required
    """
    try:
        limit = int(request.args.get("limit", "50"))
        raw_after_id = request.args.get("after_id")
        after_id = int(raw_after_id) if raw_after_id is not None else None
    except ValueError:
        return error_response("limit and after_id must be integers", 400)
    if not 1 <= limit <= 100 or (after_id is not None and after_id < 0):
        return error_response(
            "limit must be 1-100 and after_id must be non-negative", 400
        )
    try:
        items = list_notifications(after_id=after_id, limit=limit)
        return success_response(
            {
                "items": [item.to_dict() for item in items],
                "next_cursor": max(
                    (item.notification_id for item in items), default=after_id
                ),
            }
        )
    except SQLAlchemyError as error:
        return database_error_response("notifications.list", error)

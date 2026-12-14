from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import SQLAlchemyError

from api.responses import database_error_response, error_response, success_response
from api.security import admin_required
from database.extensions import limiter
from services.notification.notifications import (
    clear_notifications,
    count_unread_notifications,
    delete_notification,
    get_notification_api,
    list_notifications,
    mark_notification_read,
    read_notification_ids,
)
from services.security.rate_limits import READ, WRITE

notifications_bp = Blueprint("notifications", __name__, url_prefix="/api/notifications")


@notifications_bp.delete("")
@limiter.limit(WRITE)
@admin_required
def clear_all_notifications():
    """Clear notification rows for all administrators, preserving source events.
    ---
    tags:
      - Notifications
    security:
      - Bearer: []
    responses:
      200:
        description: Number of notifications cleared and the last cleared ID
      401:
        description: Authentication required
      403:
        description: Administrator access required
    """
    try:
        count, through_id = clear_notifications(user_id=int(get_jwt_identity()))
        return success_response(
            {"cleared_count": count, "cleared_through_id": through_id}
        )
    except SQLAlchemyError as error:
        return database_error_response("notifications.clear_all", error)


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
        description: Notifications, read status, unread count, and next polling cursor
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
        user_id = int(get_jwt_identity())
        read_ids = read_notification_ids(
            user_id=user_id,
            notification_ids=[item.notification_id for item in items],
        )
        payload = []
        for item in items:
            record = item.to_dict()
            record["is_read"] = item.notification_id in read_ids
            payload.append(record)
        return success_response(
            {
                "items": payload,
                "next_cursor": max(
                    (item.notification_id for item in items), default=after_id
                ),
                "unread_count": count_unread_notifications(user_id=user_id),
            }
        )
    except SQLAlchemyError as error:
        return database_error_response("notifications.list", error)


@notifications_bp.post("/<int:notification_id>/read")
@limiter.limit(WRITE)
@admin_required
def read_notification(notification_id):
    """Persist the current administrator's read status for one notification.
    ---
    tags:
      - Notifications
    security:
      - Bearer: []
    parameters:
      - in: path
        name: notification_id
        type: integer
        required: true
    responses:
      200:
        description: Read state saved and unread count returned
      401:
        description: Authentication required
      403:
        description: Administrator access required
      404:
        description: Notification not found
    """
    try:
        user_id = int(get_jwt_identity())
        item = mark_notification_read(
            user_id=user_id, notification_id=notification_id
        )
        if item is None:
            return error_response("Notification not found", 404)
        return success_response(
            {
                "notification_id": item.notification_id,
                "is_read": True,
                "unread_count": count_unread_notifications(user_id=user_id),
            }
        )
    except SQLAlchemyError as error:
        return database_error_response("notifications.read", error)

@notifications_bp.get("/<int:notification_id>")
@limiter.limit(READ)
@admin_required
def get_notification(notification_id):
    """Return one notification with the current administrator's read status.
    ---
    tags:
      - Notifications
    security:
      - Bearer: []
    parameters:
      - in: path
        name: notification_id
        type: integer
        required: true
    responses:
      200:
        description: Notification and read status
      401:
        description: Authentication required
      403:
        description: Administrator access required
      404:
        description: Notification not found
    """
    try:
        notification = get_notification_api(notification_id)
        if notification is None:
            return error_response("Notification not found", 404)
        user_id = int(get_jwt_identity())
        payload = notification.to_dict()
        payload["is_read"] = notification_id in read_notification_ids(
            user_id=user_id, notification_ids=[notification_id]
        )
        return success_response(payload)
    except SQLAlchemyError as error:
        return database_error_response("notifications.get", error)


@notifications_bp.delete("/<int:notification_id>")
@limiter.limit(WRITE)
@admin_required
def remove_notification(notification_id):
    """Delete a notification for all administrators.
    ---
    tags:
      - Notifications
    security:
      - Bearer: []
    parameters:
      - in: path
        name: notification_id
        type: integer
        required: true
    responses:
      200:
        description: Notification deleted
      401:
        description: Authentication required
      403:
        description: Administrator access required
      404:
        description: Notification not found
    """
    try:
        if not delete_notification(notification_id):
            return error_response("Notification not found", 404)
        return success_response({"message": "Notification deleted"})
    except SQLAlchemyError as error:
        return database_error_response("notifications.delete", error)

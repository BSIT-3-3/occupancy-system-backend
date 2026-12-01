from database.extensions import db
from database.models.notification import Notification


def add_notification(
    *, notification_type, source_type, source_id, message, room_id=None
):
    """Stage a notification in the caller's transaction."""
    notification = Notification(
        notification_type=notification_type,
        source_type=source_type,
        source_id=source_id,
        message=message,
        room_id=room_id,
    )
    db.session.add(notification)
    return notification


def list_notifications(*, after_id=None, limit=50):
    query = db.session.query(Notification)
    if after_id is not None:
        query = query.filter(Notification.notification_id > after_id)
        return query.order_by(Notification.notification_id.asc()).limit(limit).all()
    return query.order_by(Notification.notification_id.desc()).limit(limit).all()

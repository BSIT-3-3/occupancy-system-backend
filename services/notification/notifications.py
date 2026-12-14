import logging
from datetime import UTC

from sqlalchemy import and_
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.notification import Notification
from database.models.notification_read import NotificationRead
from realtime.event_names import NOTIFICATION_CREATED
from realtime.publisher import publish_admin_event
from services.activity_log.logs import add_log

_logger = logging.getLogger(__name__)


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


def build_notification_created_payload(notification):
    """Prepare the API-shaped notification data before its owning commit."""
    db.session.flush()
    created_at = notification.created_at
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        else:
            created_at = created_at.astimezone(UTC)

    return {
        "notification_id": notification.notification_id,
        "notification_type": notification.notification_type,
        "room_id": notification.room_id,
        "message": notification.message,
        "created_at": created_at.isoformat() if created_at is not None else None,
        "source_type": notification.source_type,
        "source_id": notification.source_id,
    }


def publish_notification_created(event_data):
    """Publish one committed notification without affecting its transaction owner."""
    try:
        return publish_admin_event(NOTIFICATION_CREATED, event_data)
    except Exception as error:
        _logger.warning(
            "Notification real-time publishing failed: error=%s",
            type(error).__name__,
        )
        return False

def delete_notification(notification_id):
    notification = db.session.get(Notification, notification_id)
    if notification is None:
        return False
    db.session.query(NotificationRead).filter_by(
        notification_id=notification_id
    ).delete(synchronize_session=False)
    db.session.delete(notification)
    db.session.commit()
    return True


def clear_notifications(*, user_id):
    """Remove current notification rows while retaining their source records."""
    through_id = db.session.query(db.func.max(Notification.notification_id)).scalar() or 0
    if through_id:
        db.session.query(NotificationRead).filter(
            NotificationRead.notification_id <= through_id
        ).delete(synchronize_session=False)
        deleted_count = db.session.query(Notification).filter(
            Notification.notification_id <= through_id
        ).delete(synchronize_session=False)
    else:
        deleted_count = 0
    add_log(
        category="AUDIT",
        event_type="NOTIFICATIONS_CLEARED",
        actor_id=str(user_id),
        resource_type="notification",
        details={"deleted_count": deleted_count, "through_id": through_id},
    )
    db.session.commit()
    return deleted_count, through_id


def get_notification_api(notification_id):
    return db.session.get(Notification, notification_id)

def list_notifications(*, after_id=None, limit=50):
    query = db.session.query(Notification)
    if after_id is not None:
        query = query.filter(Notification.notification_id > after_id)
        return query.order_by(Notification.notification_id.asc()).limit(limit).all()
    return query.order_by(Notification.notification_id.desc()).limit(limit).all()


def read_notification_ids(*, user_id, notification_ids):
    if not notification_ids:
        return set()
    rows = (
        db.session.query(NotificationRead.notification_id)
        .filter(NotificationRead.user_id == user_id)
        .filter(NotificationRead.notification_id.in_(notification_ids))
        .all()
    )
    return {row.notification_id for row in rows}


def count_unread_notifications(*, user_id):
    return (
        db.session.query(db.func.count(Notification.notification_id))
        .outerjoin(
            NotificationRead,
            and_(
                NotificationRead.notification_id == Notification.notification_id,
                NotificationRead.user_id == user_id,
            ),
        )
        .filter(NotificationRead.notification_id.is_(None))
        .scalar()
    )


def mark_notification_read(*, user_id, notification_id):
    notification = db.session.get(Notification, notification_id)
    if notification is None:
        return None
    key = (user_id, notification_id)
    if db.session.get(NotificationRead, key) is None:
        db.session.add(
            NotificationRead(user_id=user_id, notification_id=notification_id)
        )
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            # A concurrent request may have committed the same read state.
            if db.session.get(NotificationRead, key) is None:
                raise
    return notification

from sqlalchemy import and_
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.notification import Notification
from database.models.notification_read import NotificationRead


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

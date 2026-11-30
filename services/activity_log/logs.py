from database.extensions import db
from database.models.activity_log import ActivityLog


def add_log(*, category, event_type, details=None, **fields):
    """Stage a controlled log record in the caller's transaction."""
    item = ActivityLog(
        category=category,
        event_type=event_type,
        details=details or {},
        **fields,
    )
    db.session.add(item)
    return item


def list_logs(
    category,
    *,
    before_id=None,
    event_type=None,
    room_id=None,
    device_id=None,
    actor_id=None,
    limit=50,
):
    query = db.session.query(ActivityLog).filter_by(category=category)
    if before_id is not None:
        query = query.filter(ActivityLog.log_id < before_id)
    if event_type is not None:
        query = query.filter(ActivityLog.event_type == event_type)
    if room_id is not None:
        query = query.filter(ActivityLog.room_id == room_id)
    if device_id is not None:
        query = query.filter(ActivityLog.device_id == device_id)
    if actor_id is not None:
        query = query.filter(ActivityLog.actor_id == actor_id)
    return query.order_by(ActivityLog.log_id.desc()).limit(limit).all()

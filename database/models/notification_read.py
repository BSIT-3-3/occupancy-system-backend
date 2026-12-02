from database.extensions import db


class NotificationRead(db.Model):
    __tablename__ = "notification_read"

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    notification_id = db.Column(
        db.Integer,
        db.ForeignKey("notification.notification_id", ondelete="CASCADE"),
        primary_key=True,
    )
    read_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )

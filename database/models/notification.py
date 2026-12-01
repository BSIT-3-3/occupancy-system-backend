from database.extensions import db


class Notification(db.Model):
    __tablename__ = "notification"

    notification_id = db.Column(db.Integer, primary_key=True)
    notification_type = db.Column(db.String(40), nullable=False)
    source_type = db.Column(db.String(40), nullable=False)
    source_id = db.Column(db.Integer, nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("room.room_id"), nullable=True)
    message = db.Column(db.String(500), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )

    __table_args__ = (
        db.UniqueConstraint(
            "notification_type",
            "source_type",
            "source_id",
            name="uq_notification_source_event",
        ),
        db.Index("ix_notification_created_at", "created_at"),
    )

    def to_dict(self):
        return {
            "notification_id": self.notification_id,
            "notification_type": self.notification_type,
            "room_id": self.room_id,
            "message": self.message,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "source_type": self.source_type,
            "source_id": self.source_id,
        }

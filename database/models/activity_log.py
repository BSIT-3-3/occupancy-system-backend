from database.extensions import db


class ActivityLog(db.Model):
    __tablename__ = "activity_log"

    log_id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(20), nullable=False)
    event_type = db.Column(db.String(80), nullable=False)
    actor_id = db.Column(db.String(50))
    room_id = db.Column(db.Integer)
    device_id = db.Column(db.String(20))
    resource_type = db.Column(db.String(50))
    resource_id = db.Column(db.String(50))
    details = db.Column(db.JSON, nullable=False, default=dict)
    source_key = db.Column(db.String(100), unique=True)
    created_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )

    __table_args__ = (
        db.CheckConstraint(
            "category IN ('EVENT', 'SYSTEM', 'COMMUNICATION', 'AUDIT')",
            name="ck_activity_log_category",
        ),
        db.Index("ix_activity_log_category_id", "category", "log_id"),
        db.Index("ix_activity_log_event_type", "event_type"),
    )

    def to_dict(self):
        return {
            "log_id": self.log_id,
            "category": self.category,
            "event_type": self.event_type,
            "actor_id": self.actor_id,
            "room_id": self.room_id,
            "device_id": self.device_id,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "details": self.details,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

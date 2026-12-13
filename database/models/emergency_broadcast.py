from database.extensions import db


class EmergencyBroadcast(db.Model):
    __tablename__ = "emergency_broadcast"

    broadcast_id = db.Column(db.Integer, primary_key=True)
    message_text = db.Column(db.String(500), nullable=False)
    created_by = db.Column(db.Integer, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), server_default=db.func.now(), nullable=False
    )
    protocol_mode = db.Column(
        db.String(10), nullable=False, default="LEGACY", server_default="LEGACY"
    )
    schedule_state = db.Column(db.String(20))
    version = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    supersedes_broadcast_id = db.Column(
        db.Integer, db.ForeignKey("emergency_broadcast.broadcast_id")
    )
    published_at = db.Column(db.DateTime(timezone=True))
    held_at = db.Column(db.DateTime(timezone=True))
    resumed_at = db.Column(db.DateTime(timezone=True))
    closed_at = db.Column(db.DateTime(timezone=True))

    targets = db.relationship(
        "EmergencyBroadcastTarget",
        back_populates="broadcast",
        cascade="all, delete-orphan",
    )
    __table_args__ = (
        db.CheckConstraint("protocol_mode IN ('LEGACY', 'EM1')", name="ck_emergency_protocol_mode"),
        db.CheckConstraint(
            "(protocol_mode = 'LEGACY' AND schedule_state IS NULL) OR "
            "(protocol_mode = 'EM1' AND schedule_state IN ('ACTIVE', 'HELD', 'CLOSED'))",
            name="ck_emergency_schedule_mode",
        ),
        db.CheckConstraint("version > 0", name="ck_emergency_broadcast_version"),
        db.Index("ix_emergency_broadcast_mode_state", "protocol_mode", "schedule_state"),
    )


class EmergencyBroadcastTarget(db.Model):
    __tablename__ = "emergency_broadcast_target"

    target_id = db.Column(db.Integer, primary_key=True)
    broadcast_id = db.Column(
        db.Integer,
        db.ForeignKey("emergency_broadcast.broadcast_id"),
        nullable=False,
        index=True,
    )
    room_id = db.Column(
        db.Integer, db.ForeignKey("room.room_id"), nullable=False, index=True
    )
    recipient_device_id = db.Column(
        db.String(20), db.ForeignKey("room_device.device_id"), nullable=True
    )
    delivery_status = db.Column(
        db.String(20), nullable=False, default="PENDING", server_default="PENDING"
    )
    dispatched_at = db.Column(db.DateTime(timezone=True))
    acknowledged_at = db.Column(db.DateTime(timezone=True))
    failure_reason = db.Column(db.String(250))
    reservation_state = db.Column(db.String(20))
    administrative_intent = db.Column(db.String(10))
    termination_evidence = db.Column(db.String(20))
    final_outcome = db.Column(db.String(10))
    version = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    intent_at = db.Column(db.DateTime(timezone=True))
    finalized_at = db.Column(db.DateTime(timezone=True))

    broadcast = db.relationship("EmergencyBroadcast", back_populates="targets")
    room = db.relationship("Room")
    commands = db.relationship("EmergencyCommand", back_populates="target")
    acknowledgments = db.relationship("EmergencyAcknowledgment", back_populates="target")

    __table_args__ = (
        db.UniqueConstraint("broadcast_id", "room_id", name="uq_broadcast_target_room"),
        db.UniqueConstraint("target_id", "recipient_device_id", name="uq_emergency_target_device_identity"),
        db.CheckConstraint(
            "delivery_status IN ('PENDING', 'DISPATCHED', 'ACKNOWLEDGED', 'FAILED')",
            name="ck_broadcast_target_status",
        ),
        db.CheckConstraint(
            "reservation_state IS NULL OR reservation_state IN ('UNRESOLVED', 'RELEASED')",
            name="ck_emergency_target_reservation",
        ),
        db.CheckConstraint(
            "reservation_state <> 'UNRESOLVED' OR recipient_device_id IS NOT NULL",
            name="ck_emergency_target_unresolved_device",
        ),
        db.CheckConstraint(
            "administrative_intent IS NULL OR administrative_intent IN ('RESOLVE', 'CANCEL')",
            name="ck_emergency_target_intent",
        ),
        db.CheckConstraint(
            "termination_evidence IS NULL OR termination_evidence IN "
            "('STOP_ACK', 'PHYSICAL_REPORT', 'NEVER_PERMITTED')",
            name="ck_emergency_target_evidence",
        ),
        db.CheckConstraint(
            "final_outcome IS NULL OR final_outcome IN ('RESOLVED', 'CANCELLED')",
            name="ck_emergency_target_outcome",
        ),
        db.CheckConstraint(
            "reservation_state IS NULL OR reservation_state <> 'RELEASED' OR "
            "(termination_evidence IS NOT NULL AND finalized_at IS NOT NULL AND "
            "((administrative_intent = 'RESOLVE' AND final_outcome = 'RESOLVED') OR "
            "(administrative_intent = 'CANCEL' AND final_outcome = 'CANCELLED')))",
            name="ck_emergency_target_release_evidence",
        ),
        db.CheckConstraint(
            "reservation_state IS NULL OR reservation_state <> 'UNRESOLVED' OR "
            "(final_outcome IS NULL AND finalized_at IS NULL)",
            name="ck_emergency_target_unresolved_outcome",
        ),
        db.CheckConstraint("version > 0", name="ck_emergency_target_version"),
        db.Index(
            "uq_emergency_target_unresolved_device",
            "recipient_device_id",
            unique=True,
            postgresql_where=db.text("reservation_state = 'UNRESOLVED'"),
            sqlite_where=db.text("reservation_state = 'UNRESOLVED'"),
        ),
        db.Index("ix_emergency_target_device_reservation", "recipient_device_id", "reservation_state"),
    )


_command_id_type = db.BigInteger().with_variant(db.Integer, "sqlite")


class EmergencyRadioKeyVersion(db.Model):
    """Non-secret identity of a provisioned radio key version."""

    __tablename__ = "emergency_radio_key_version"

    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"), primary_key=True)
    key_id = db.Column(db.Integer, primary_key=True)
    state = db.Column(db.String(10), nullable=False, default="STAGED", server_default="STAGED")
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)
    retired_at = db.Column(db.DateTime(timezone=True))

    __table_args__ = (
        db.CheckConstraint("key_id BETWEEN 1 AND 255", name="ck_emergency_radio_key_id"),
        db.CheckConstraint("state IN ('STAGED', 'ACTIVE', 'RETIRED')", name="ck_emergency_radio_key_state"),
        db.Index("uq_emergency_radio_active", "device_id", unique=True,
                 postgresql_where=db.text("state = 'ACTIVE'"),
                 sqlite_where=db.text("state = 'ACTIVE'")),
    )


class EmergencyCommand(db.Model):
    __tablename__ = "emergency_command"

    command_id = db.Column(_command_id_type, primary_key=True, autoincrement=True)
    target_id = db.Column(db.Integer, nullable=False)
    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"), nullable=False)
    kind = db.Column(db.String(5), nullable=False)
    original_alert_command_id = db.Column(_command_id_type)
    payload_bytes = db.Column(db.LargeBinary(60))
    transmission_state = db.Column(db.String(20), nullable=False, default="QUEUED", server_default="QUEUED")
    expires_at = db.Column(db.DateTime(timezone=True))
    claim_generation = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    claim_token_hash = db.Column(db.String(64))
    lease_owner = db.Column(db.String(50))
    lease_expires_at = db.Column(db.DateTime(timezone=True))
    last_permit_at = db.Column(db.DateTime(timezone=True))
    last_permit_deadline = db.Column(db.DateTime(timezone=True))
    sent_at = db.Column(db.DateTime(timezone=True))
    acknowledged_at = db.Column(db.DateTime(timezone=True))
    version = db.Column(db.Integer, nullable=False, default=1, server_default="1")

    target = db.relationship("EmergencyBroadcastTarget", back_populates="commands")
    attempts = db.relationship("EmergencyCommandAttempt", back_populates="command")

    __table_args__ = (
        db.UniqueConstraint("command_id", "target_id", name="uq_emergency_command_target_identity"),
        db.UniqueConstraint("command_id", "device_id", name="uq_emergency_command_device_identity"),
        db.UniqueConstraint("command_id", "target_id", "device_id",
                            name="uq_emergency_command_evidence_identity"),
        db.ForeignKeyConstraint(
            ["target_id", "device_id"],
            ["emergency_broadcast_target.target_id", "emergency_broadcast_target.recipient_device_id"],
            name="fk_emergency_command_pinned_target",
        ),
        db.ForeignKeyConstraint(
            ["original_alert_command_id", "target_id"],
            ["emergency_command.command_id", "emergency_command.target_id"],
            name="fk_emergency_stop_same_target",
        ),
        db.UniqueConstraint("original_alert_command_id", name="uq_emergency_stop_original_alert"),
        db.CheckConstraint("command_id > 0", name="ck_emergency_command_positive_id"),
        db.CheckConstraint(
            "(kind = 'ALERT' AND original_alert_command_id IS NULL AND payload_bytes IS NOT NULL "
            "AND length(payload_bytes) BETWEEN 1 AND 60 AND expires_at IS NOT NULL) OR "
            "(kind = 'STOP' AND original_alert_command_id IS NOT NULL AND payload_bytes IS NULL "
            "AND expires_at IS NULL)",
            name="ck_emergency_command_kind_payload",
        ),
        db.CheckConstraint(
            "transmission_state IN ('QUEUED', 'LEASED', 'PERMITTED', 'SENT_UNCONFIRMED', "
            "'RETRY_READY', 'UNKNOWN', 'ACK_ACTIVATED', 'ACK_STOPPED', 'REJECTED', 'CANCELLED', 'EXPIRED')",
            name="ck_emergency_command_transmission_state",
        ),
        db.CheckConstraint("claim_generation >= 0 AND version > 0", name="ck_emergency_command_versions"),
        db.Index("uq_emergency_alert_target", "target_id", unique=True,
                 postgresql_where=db.text("kind = 'ALERT'"), sqlite_where=db.text("kind = 'ALERT'")),
        db.Index("ix_emergency_command_claimable", "device_id", "transmission_state", "expires_at"),
        db.Index("ix_emergency_command_lease", "lease_expires_at", "transmission_state"),
    )


class EmergencyCommandAttempt(db.Model):
    __tablename__ = "emergency_command_attempt"

    attempt_id = db.Column(_command_id_type, primary_key=True, autoincrement=True)
    command_id = db.Column(_command_id_type, nullable=False)
    device_id = db.Column(db.String(20), nullable=False)
    ordinal = db.Column(db.Integer, nullable=False)
    claim_generation = db.Column(db.Integer, nullable=False)
    freshness_token = db.Column(db.LargeBinary(8), nullable=False)
    radio_key_id = db.Column(db.Integer, nullable=False)
    signed_frame_sha256 = db.Column(db.String(64), nullable=False)
    authorized_at = db.Column(db.DateTime(timezone=True), nullable=False)
    permit_deadline = db.Column(db.DateTime(timezone=True), nullable=False)
    transmission_result = db.Column(db.String(10))
    transmitted_at = db.Column(db.DateTime(timezone=True))
    ack_frame_sha256 = db.Column(db.String(64))
    ack_result = db.Column(db.String(20))
    acknowledged_at = db.Column(db.DateTime(timezone=True))
    timed_out_at = db.Column(db.DateTime(timezone=True))

    command = db.relationship("EmergencyCommand", back_populates="attempts")

    __table_args__ = (
        db.ForeignKeyConstraint(["command_id", "device_id"],
                                ["emergency_command.command_id", "emergency_command.device_id"],
                                name="fk_emergency_attempt_command_device"),
        db.ForeignKeyConstraint(["device_id", "radio_key_id"],
                                ["emergency_radio_key_version.device_id", "emergency_radio_key_version.key_id"],
                                name="fk_emergency_attempt_key_version"),
        db.UniqueConstraint("command_id", "ordinal", name="uq_emergency_attempt_ordinal"),
        db.UniqueConstraint("device_id", "freshness_token", name="uq_emergency_attempt_device_token"),
        db.CheckConstraint("attempt_id > 0 AND ordinal > 0 AND claim_generation > 0",
                           name="ck_emergency_attempt_identity"),
        db.CheckConstraint("length(freshness_token) = 8", name="ck_emergency_attempt_token_size"),
        db.CheckConstraint("radio_key_id BETWEEN 1 AND 255", name="ck_emergency_attempt_key_id"),
        db.CheckConstraint("length(signed_frame_sha256) = 64", name="ck_emergency_attempt_frame_hash"),
        db.CheckConstraint("transmission_result IS NULL OR transmission_result IN ('SENT', 'ERROR')",
                           name="ck_emergency_attempt_tx_result"),
        db.Index("ix_emergency_attempt_command_time", "command_id", "authorized_at"),
    )


class EmergencyAcknowledgment(db.Model):
    __tablename__ = "emergency_acknowledgment"

    acknowledgment_id = db.Column(_command_id_type, primary_key=True, autoincrement=True)
    target_id = db.Column(db.Integer, db.ForeignKey("emergency_broadcast_target.target_id"), nullable=False)
    method = db.Column(db.String(8), nullable=False)
    administrator_id = db.Column(db.Integer, db.ForeignKey("users.user_id"))
    administrator_at = db.Column(db.DateTime(timezone=True))
    reason = db.Column(db.String(500))
    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"))
    alert_command_id = db.Column(_command_id_type)
    boot_epoch = db.Column(db.BigInteger)
    local_event_seq = db.Column(db.BigInteger)
    radio_key_id = db.Column(db.Integer)
    authenticated_frame_sha256 = db.Column(db.String(64))
    received_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)

    target = db.relationship("EmergencyBroadcastTarget", back_populates="acknowledgments")

    __table_args__ = (
        db.ForeignKeyConstraint(
            ["alert_command_id", "target_id", "device_id"],
            ["emergency_command.command_id", "emergency_command.target_id", "emergency_command.device_id"],
            name="fk_emergency_physical_alert_identity",
        ),
        db.ForeignKeyConstraint(["device_id", "radio_key_id"],
                                ["emergency_radio_key_version.device_id", "emergency_radio_key_version.key_id"],
                                name="fk_emergency_ack_key_version"),
        db.UniqueConstraint("target_id", "method", name="uq_emergency_ack_target_method"),
        db.Index("uq_emergency_physical_event", "device_id", "boot_epoch", "local_event_seq",
                 unique=True, postgresql_where=db.text("method = 'PHYSICAL'"),
                 sqlite_where=db.text("method = 'PHYSICAL'")),
        db.CheckConstraint(
            "(method = 'ADMIN' AND administrator_id IS NOT NULL AND administrator_at IS NOT NULL "
            "AND reason IS NOT NULL AND length(trim(reason)) > 0 AND device_id IS NULL "
            "AND alert_command_id IS NULL AND boot_epoch IS NULL AND local_event_seq IS NULL "
            "AND radio_key_id IS NULL AND authenticated_frame_sha256 IS NULL) OR "
            "(method = 'PHYSICAL' AND administrator_id IS NULL AND administrator_at IS NULL "
            "AND reason IS NULL AND device_id IS NOT NULL AND alert_command_id IS NOT NULL "
            "AND boot_epoch IS NOT NULL AND local_event_seq IS NOT NULL AND radio_key_id IS NOT NULL "
            "AND authenticated_frame_sha256 IS NOT NULL AND length(authenticated_frame_sha256) = 64)",
            name="ck_emergency_ack_method_fields",
        ),
        db.CheckConstraint(
            "(boot_epoch IS NULL AND local_event_seq IS NULL) OR "
            "(boot_epoch BETWEEN 1 AND 4294967295 AND local_event_seq BETWEEN 1 AND 4294967295)",
            name="ck_emergency_ack_event_identity",
        ),
    )


class EmergencyOperation(db.Model):
    """Request deduplication; activity_log remains the audit history."""

    __tablename__ = "emergency_operation"

    operation_id = db.Column(_command_id_type, primary_key=True, autoincrement=True)
    scope = db.Column(db.String(30), nullable=False)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.user_id"), nullable=False)
    idempotency_key = db.Column(db.String(100), nullable=False)
    request_fingerprint = db.Column(db.String(64), nullable=False)
    broadcast_id = db.Column(db.Integer, db.ForeignKey("emergency_broadcast.broadcast_id"))
    target_id = db.Column(db.Integer, db.ForeignKey("emergency_broadcast_target.target_id"))
    result_command_id = db.Column(_command_id_type, db.ForeignKey("emergency_command.command_id"))
    result_summary = db.Column(db.JSON)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("scope", "actor_id", "idempotency_key", name="uq_emergency_operation_request"),
        db.CheckConstraint(
            "scope IN ('PUBLISH', 'RESOLVE_TARGET', 'RESOLVE_ALL', 'CANCEL_TARGET', "
            "'CANCEL_BROADCAST', 'COMMAND_RECOVERY')",
            name="ck_emergency_operation_scope",
        ),
        db.CheckConstraint("length(request_fingerprint) = 64", name="ck_emergency_operation_fingerprint"),
        db.CheckConstraint("length(trim(idempotency_key)) > 0", name="ck_emergency_operation_key"),
    )


class EmergencyLegacyBlocker(db.Model):
    """Conservative, durable hold on historical delivery ambiguity."""

    __tablename__ = "emergency_legacy_blocker"

    blocker_id = db.Column(db.Integer, primary_key=True)
    target_id = db.Column(db.Integer, db.ForeignKey("emergency_broadcast_target.target_id"),
                          nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("room.room_id"), nullable=False)
    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"))
    state = db.Column(db.String(10), nullable=False, default="OPEN", server_default="OPEN")
    evidence_kind = db.Column(db.String(20))
    evidence_reference = db.Column(db.String(120))
    reason = db.Column(db.String(500))
    cleared_by = db.Column(db.Integer, db.ForeignKey("users.user_id"))
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)
    cleared_at = db.Column(db.DateTime(timezone=True))

    __table_args__ = (
        db.UniqueConstraint("target_id", name="uq_emergency_legacy_blocker_target"),
        db.CheckConstraint("state IN ('OPEN', 'CLEARED')", name="ck_emergency_legacy_blocker_state"),
        db.CheckConstraint(
            "(state = 'OPEN' AND evidence_kind IS NULL AND evidence_reference IS NULL "
            "AND reason IS NULL AND cleared_by IS NULL AND cleared_at IS NULL) OR "
            "(state = 'CLEARED' AND evidence_kind IN ('NEVER_SENT', 'STOP_ACK', 'LOCAL_REPORT') "
            "AND evidence_reference IS NOT NULL AND length(trim(evidence_reference)) > 0 "
            "AND reason IS NOT NULL AND length(trim(reason)) > 0 AND cleared_by IS NOT NULL "
            "AND cleared_at IS NOT NULL)",
            name="ck_emergency_legacy_blocker_clearance",
        ),
        db.Index("ix_emergency_legacy_blocker_device", "device_id", "state"),
        db.Index("ix_emergency_legacy_blocker_room", "room_id", "state"),
    )

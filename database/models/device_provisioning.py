"""Durable, non-secret device enrollment and credential metadata."""

from database.extensions import db


class DeviceProvisioningProfile(db.Model):
    __tablename__ = "device_provisioning_profile"

    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"), primary_key=True)
    device_kind = db.Column(db.String(10), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())

    __table_args__ = (
        db.CheckConstraint("device_kind IN ('SIMULATED', 'PHYSICAL')",
                           name="ck_device_provisioning_kind"),
    )


class DeviceHttpCredential(db.Model):
    __tablename__ = "device_http_credential"

    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"), primary_key=True)
    version = db.Column(db.Integer, primary_key=True)
    credential_hash = db.Column(db.String(64), nullable=False)
    state = db.Column(db.String(10), nullable=False, server_default="STAGED")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
    activated_at = db.Column(db.DateTime(timezone=True))
    revoked_at = db.Column(db.DateTime(timezone=True))

    __table_args__ = (
        db.UniqueConstraint("credential_hash", name="uq_device_http_hash"),
        db.CheckConstraint("version BETWEEN 1 AND 255", name="ck_device_http_version"),
        db.CheckConstraint("state IN ('STAGED', 'ACTIVE', 'REVOKED')",
                           name="ck_device_http_state"),
        db.Index("uq_device_http_active", "device_id", unique=True,
                 postgresql_where=db.text("state = 'ACTIVE'"),
                 sqlite_where=db.text("state = 'ACTIVE'")),
    )


class DeviceEnrollment(db.Model):
    __tablename__ = "device_enrollment"

    enrollment_id = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"),
                              primary_key=True, autoincrement=True)
    device_id = db.Column(db.String(20), db.ForeignKey("room_device.device_id"), nullable=False)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.user_id"), nullable=False)
    action = db.Column(db.String(10), nullable=False)
    device_kind = db.Column(db.String(10), nullable=False)
    stage = db.Column(db.String(24), nullable=False, server_default="REQUESTED")
    idempotency_key = db.Column(db.String(100), nullable=False)
    request_fingerprint = db.Column(db.String(64), nullable=False)
    radio_address = db.Column(db.Integer, nullable=False)
    radio_key_id = db.Column(db.Integer, nullable=False)
    http_version = db.Column(db.Integer, nullable=False)
    secret_ref = db.Column(db.String(36), nullable=False)
    configuration_reference = db.Column(db.String(120))
    configuration_issued_at = db.Column(db.DateTime(timezone=True))
    http_verified_at = db.Column(db.DateTime(timezone=True))
    radio_verified_at = db.Column(db.DateTime(timezone=True))
    verified_at = db.Column(db.DateTime(timezone=True))
    activated_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
    audit_log_id = db.Column(db.Integer, db.ForeignKey("activity_log.log_id"))

    __table_args__ = (
        db.UniqueConstraint("actor_id", "idempotency_key", name="uq_device_enrollment_request"),
        db.UniqueConstraint("secret_ref", name="uq_device_enrollment_secret_ref"),
        db.UniqueConstraint("device_id", "radio_key_id", name="uq_device_enrollment_radio_version"),
        db.UniqueConstraint("device_id", "http_version", name="uq_device_enrollment_http_version"),
        db.CheckConstraint("action IN ('ENROLL', 'ROTATE')", name="ck_device_enrollment_action"),
        db.CheckConstraint("device_kind IN ('SIMULATED', 'PHYSICAL')",
                           name="ck_device_enrollment_kind"),
        db.CheckConstraint("stage IN ('REQUESTED', 'STAGED', 'CONFIGURATION_ISSUED', "
                           "'VERIFIED', 'ACTIVE', 'FAILED', 'CANCELLED')",
                           name="ck_device_enrollment_stage"),
        db.CheckConstraint("radio_address BETWEEN 1 AND 65534 AND radio_key_id BETWEEN 1 AND 255 "
                           "AND http_version BETWEEN 1 AND 255", name="ck_device_enrollment_versions"),
        db.CheckConstraint("length(request_fingerprint) = 64 AND length(trim(idempotency_key)) > 0",
                           name="ck_device_enrollment_idempotency"),
        db.Index("uq_device_enrollment_open", "device_id", unique=True,
                 postgresql_where=db.text("stage IN ('REQUESTED', 'STAGED', "
                                          "'CONFIGURATION_ISSUED', 'VERIFIED')"),
                 sqlite_where=db.text("stage IN ('REQUESTED', 'STAGED', "
                                      "'CONFIGURATION_ISSUED', 'VERIFIED')")),
        db.Index("ix_device_enrollment_device_stage", "device_id", "stage"),
    )


class DeviceEnrollmentChallenge(db.Model):
    __tablename__ = "device_enrollment_challenge"

    challenge_id = db.Column(db.String(36), primary_key=True)
    enrollment_id = db.Column(db.BigInteger, db.ForeignKey("device_enrollment.enrollment_id"),
                              nullable=False)
    purpose = db.Column(db.String(5), nullable=False)
    nonce_hash = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    attempts = db.Column(db.Integer, nullable=False, server_default="0")
    used_at = db.Column(db.DateTime(timezone=True))
    invalidated_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())

    __table_args__ = (
        db.CheckConstraint("purpose IN ('HTTP', 'RADIO')", name="ck_device_challenge_purpose"),
        db.CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_device_challenge_attempts"),
        db.CheckConstraint("length(nonce_hash) = 64", name="ck_device_challenge_nonce_hash"),
        db.CheckConstraint("used_at IS NULL OR invalidated_at IS NULL",
                           name="ck_device_challenge_terminal"),
        db.Index("uq_device_challenge_open", "enrollment_id", "purpose", unique=True,
                 postgresql_where=db.text("used_at IS NULL AND invalidated_at IS NULL"),
                 sqlite_where=db.text("used_at IS NULL AND invalidated_at IS NULL")),
    )

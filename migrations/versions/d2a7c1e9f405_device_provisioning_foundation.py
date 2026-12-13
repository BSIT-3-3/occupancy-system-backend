"""Add dynamic device enrollment and versioned HTTP credentials.

Revision ID: d2a7c1e9f405
Revises: e5f1a1b2c3d4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2a7c1e9f405"
down_revision: str | Sequence[str] | None = "e5f1a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("uq_emergency_radio_active", "emergency_radio_key_version",
                    ["device_id"], unique=True,
                    postgresql_where=sa.text("state = 'ACTIVE'"),
                    sqlite_where=sa.text("state = 'ACTIVE'"))

    op.create_table(
        "device_provisioning_profile",
        sa.Column("device_id", sa.String(20), primary_key=True),
        sa.Column("device_kind", sa.String(10), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.CheckConstraint("device_kind IN ('SIMULATED', 'PHYSICAL')",
                           name="ck_device_provisioning_kind"),
    )

    op.create_table(
        "device_http_credential",
        sa.Column("device_id", sa.String(20), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("credential_hash", sa.String(64), nullable=False),
        sa.Column("state", sa.String(10), server_default="STAGED", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("device_id", "version"),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.UniqueConstraint("credential_hash", name="uq_device_http_hash"),
        sa.CheckConstraint("version BETWEEN 1 AND 255", name="ck_device_http_version"),
        sa.CheckConstraint("state IN ('STAGED', 'ACTIVE', 'REVOKED')", name="ck_device_http_state"),
    )
    op.create_index("uq_device_http_active", "device_http_credential", ["device_id"],
                    unique=True, postgresql_where=sa.text("state = 'ACTIVE'"),
                    sqlite_where=sa.text("state = 'ACTIVE'"))

    op.create_table(
        "device_enrollment",
        sa.Column("enrollment_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("device_id", sa.String(20), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("device_kind", sa.String(10), nullable=False),
        sa.Column("stage", sa.String(24), server_default="REQUESTED", nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("radio_address", sa.Integer(), nullable=False),
        sa.Column("radio_key_id", sa.Integer(), nullable=False),
        sa.Column("http_version", sa.Integer(), nullable=False),
        sa.Column("secret_ref", sa.String(36), nullable=False),
        sa.Column("configuration_reference", sa.String(120)),
        sa.Column("configuration_issued_at", sa.DateTime(timezone=True)),
        sa.Column("http_verified_at", sa.DateTime(timezone=True)),
        sa.Column("radio_verified_at", sa.DateTime(timezone=True)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("activated_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("audit_log_id", sa.Integer()),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.ForeignKeyConstraint(["actor_id"], ["users.user_id"]),
        sa.ForeignKeyConstraint(["audit_log_id"], ["activity_log.log_id"]),
        sa.UniqueConstraint("actor_id", "idempotency_key", name="uq_device_enrollment_request"),
        sa.UniqueConstraint("secret_ref", name="uq_device_enrollment_secret_ref"),
        sa.UniqueConstraint("device_id", "radio_key_id", name="uq_device_enrollment_radio_version"),
        sa.UniqueConstraint("device_id", "http_version", name="uq_device_enrollment_http_version"),
        sa.CheckConstraint("action IN ('ENROLL', 'ROTATE')", name="ck_device_enrollment_action"),
        sa.CheckConstraint("device_kind IN ('SIMULATED', 'PHYSICAL')",
                           name="ck_device_enrollment_kind"),
        sa.CheckConstraint("stage IN ('REQUESTED', 'STAGED', 'CONFIGURATION_ISSUED', "
                           "'VERIFIED', 'ACTIVE', 'FAILED', 'CANCELLED')",
                           name="ck_device_enrollment_stage"),
        sa.CheckConstraint("radio_address BETWEEN 1 AND 65534 AND radio_key_id BETWEEN 1 AND 255 "
                           "AND http_version BETWEEN 1 AND 255", name="ck_device_enrollment_versions"),
        sa.CheckConstraint("length(request_fingerprint) = 64 AND length(trim(idempotency_key)) > 0",
                           name="ck_device_enrollment_idempotency"),
    )
    op.create_index("uq_device_enrollment_open", "device_enrollment", ["device_id"],
                    unique=True, postgresql_where=sa.text("stage IN ('REQUESTED', 'STAGED', "
                                                          "'CONFIGURATION_ISSUED', 'VERIFIED')"),
                    sqlite_where=sa.text("stage IN ('REQUESTED', 'STAGED', "
                                                      "'CONFIGURATION_ISSUED', 'VERIFIED')"))
    op.create_index("ix_device_enrollment_device_stage", "device_enrollment",
                    ["device_id", "stage"])

    op.create_table(
        "device_enrollment_challenge",
        sa.Column("challenge_id", sa.String(36), primary_key=True),
        sa.Column("enrollment_id", sa.BigInteger(), nullable=False),
        sa.Column("purpose", sa.String(5), nullable=False),
        sa.Column("nonce_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("invalidated_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["enrollment_id"], ["device_enrollment.enrollment_id"]),
        sa.CheckConstraint("purpose IN ('HTTP', 'RADIO')", name="ck_device_challenge_purpose"),
        sa.CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_device_challenge_attempts"),
        sa.CheckConstraint("length(nonce_hash) = 64", name="ck_device_challenge_nonce_hash"),
        sa.CheckConstraint("used_at IS NULL OR invalidated_at IS NULL",
                           name="ck_device_challenge_terminal"),
    )
    op.create_index("uq_device_challenge_open", "device_enrollment_challenge",
                    ["enrollment_id", "purpose"], unique=True,
                    postgresql_where=sa.text("used_at IS NULL AND invalidated_at IS NULL"),
                    sqlite_where=sa.text("used_at IS NULL AND invalidated_at IS NULL"))


def downgrade() -> None:
    op.drop_index("uq_device_challenge_open", table_name="device_enrollment_challenge")
    op.drop_table("device_enrollment_challenge")
    op.drop_index("ix_device_enrollment_device_stage", table_name="device_enrollment")
    op.drop_index("uq_device_enrollment_open", table_name="device_enrollment")
    op.drop_table("device_enrollment")
    op.drop_index("uq_device_http_active", table_name="device_http_credential")
    op.drop_table("device_http_credential")
    op.drop_index("uq_emergency_radio_active", table_name="emergency_radio_key_version")
    op.drop_table("device_provisioning_profile")

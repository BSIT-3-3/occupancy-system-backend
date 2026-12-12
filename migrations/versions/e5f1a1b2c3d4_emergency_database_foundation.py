"""Add the EM1 emergency database foundation without enabling EM1 traffic.

Revision ID: e5f1a1b2c3d4
Revises: 6e4b2a9c1d73
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f1a1b2c3d4"
down_revision: str | Sequence[str] | None = "6e4b2a9c1d73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("room_device", sa.Column("radio_address", sa.Integer(), nullable=True))
    op.add_column("room_device", sa.Column("radio_key_id", sa.Integer(), nullable=True))
    op.create_unique_constraint("uq_room_device_radio_address", "room_device", ["radio_address"])
    op.create_check_constraint("ck_room_device_radio_address", "room_device",
                               "radio_address IS NULL OR radio_address BETWEEN 1 AND 65534")
    op.create_check_constraint("ck_room_device_radio_key_id", "room_device",
                               "radio_key_id IS NULL OR radio_key_id BETWEEN 1 AND 255")

    op.add_column("emergency_broadcast", sa.Column("protocol_mode", sa.String(10),
                                                    server_default="LEGACY", nullable=False))
    op.add_column("emergency_broadcast", sa.Column("schedule_state", sa.String(20)))
    op.add_column("emergency_broadcast", sa.Column("version", sa.Integer(),
                                                    server_default="1", nullable=False))
    op.add_column("emergency_broadcast", sa.Column("supersedes_broadcast_id", sa.Integer()))
    for name in ("published_at", "held_at", "resumed_at", "closed_at"):
        op.add_column("emergency_broadcast", sa.Column(name, sa.DateTime(timezone=True)))
    op.create_foreign_key("fk_emergency_supersedes", "emergency_broadcast",
                          "emergency_broadcast", ["supersedes_broadcast_id"], ["broadcast_id"])
    op.create_check_constraint("ck_emergency_protocol_mode", "emergency_broadcast",
                               "protocol_mode IN ('LEGACY', 'EM1')")
    op.create_check_constraint("ck_emergency_schedule_mode", "emergency_broadcast",
                               "(protocol_mode = 'LEGACY' AND schedule_state IS NULL) OR "
                               "(protocol_mode = 'EM1' AND schedule_state IN ('ACTIVE', 'HELD', 'CLOSED'))")
    op.create_check_constraint("ck_emergency_broadcast_version", "emergency_broadcast", "version > 0")
    op.create_index("ix_emergency_broadcast_mode_state", "emergency_broadcast",
                    ["protocol_mode", "schedule_state"])

    for column in (
        sa.Column("reservation_state", sa.String(20)),
        sa.Column("administrative_intent", sa.String(10)),
        sa.Column("termination_evidence", sa.String(20)),
        sa.Column("final_outcome", sa.String(10)),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("intent_at", sa.DateTime(timezone=True)),
        sa.Column("finalized_at", sa.DateTime(timezone=True)),
    ):
        op.add_column("emergency_broadcast_target", column)
    for name, expression in (
        ("ck_emergency_target_reservation", "reservation_state IS NULL OR reservation_state IN ('UNRESOLVED', 'RELEASED')"),
        ("ck_emergency_target_unresolved_device", "reservation_state <> 'UNRESOLVED' OR recipient_device_id IS NOT NULL"),
        ("ck_emergency_target_intent", "administrative_intent IS NULL OR administrative_intent IN ('RESOLVE', 'CANCEL')"),
        ("ck_emergency_target_evidence", "termination_evidence IS NULL OR termination_evidence IN ('STOP_ACK', 'PHYSICAL_REPORT', 'NEVER_PERMITTED')"),
        ("ck_emergency_target_outcome", "final_outcome IS NULL OR final_outcome IN ('RESOLVED', 'CANCELLED')"),
        ("ck_emergency_target_release_evidence", "reservation_state IS NULL OR reservation_state <> 'RELEASED' OR (termination_evidence IS NOT NULL AND finalized_at IS NOT NULL AND ((administrative_intent = 'RESOLVE' AND final_outcome = 'RESOLVED') OR (administrative_intent = 'CANCEL' AND final_outcome = 'CANCELLED')))"),
        ("ck_emergency_target_unresolved_outcome", "reservation_state IS NULL OR reservation_state <> 'UNRESOLVED' OR (final_outcome IS NULL AND finalized_at IS NULL)"),
        ("ck_emergency_target_version", "version > 0"),
    ):
        op.create_check_constraint(name, "emergency_broadcast_target", expression)
    op.create_unique_constraint("uq_emergency_target_device_identity", "emergency_broadcast_target",
                                ["target_id", "recipient_device_id"])
    op.create_index("uq_emergency_target_unresolved_device", "emergency_broadcast_target",
                    ["recipient_device_id"], unique=True,
                    postgresql_where=sa.text("reservation_state = 'UNRESOLVED'"),
                    sqlite_where=sa.text("reservation_state = 'UNRESOLVED'"))
    op.create_index("ix_emergency_target_device_reservation", "emergency_broadcast_target",
                    ["recipient_device_id", "reservation_state"])

    op.create_table(
        "emergency_radio_key_version",
        sa.Column("device_id", sa.String(20), nullable=False),
        sa.Column("key_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(10), server_default="STAGED", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("device_id", "key_id"),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.CheckConstraint("key_id BETWEEN 1 AND 255", name="ck_emergency_radio_key_id"),
        sa.CheckConstraint("state IN ('STAGED', 'ACTIVE', 'RETIRED')", name="ck_emergency_radio_key_state"),
    )

    op.create_table(
        "emergency_command",
        sa.Column("command_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("device_id", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(5), nullable=False),
        sa.Column("original_alert_command_id", sa.BigInteger()),
        sa.Column("payload_bytes", sa.LargeBinary(60)),
        sa.Column("transmission_state", sa.String(20), server_default="QUEUED", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("claim_generation", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claim_token_hash", sa.String(64)),
        sa.Column("lease_owner", sa.String(50)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_permit_at", sa.DateTime(timezone=True)),
        sa.Column("last_permit_deadline", sa.DateTime(timezone=True)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.ForeignKeyConstraint(["target_id", "device_id"],
                                ["emergency_broadcast_target.target_id",
                                 "emergency_broadcast_target.recipient_device_id"],
                                name="fk_emergency_command_pinned_target"),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.UniqueConstraint("command_id", "target_id", name="uq_emergency_command_target_identity"),
        sa.UniqueConstraint("command_id", "device_id", name="uq_emergency_command_device_identity"),
        sa.UniqueConstraint("command_id", "target_id", "device_id",
                            name="uq_emergency_command_evidence_identity"),
        sa.ForeignKeyConstraint(["original_alert_command_id", "target_id"],
                                ["emergency_command.command_id", "emergency_command.target_id"],
                                name="fk_emergency_stop_same_target"),
        sa.UniqueConstraint("original_alert_command_id", name="uq_emergency_stop_original_alert"),
        sa.CheckConstraint("command_id > 0", name="ck_emergency_command_positive_id"),
        sa.CheckConstraint(
            "(kind = 'ALERT' AND original_alert_command_id IS NULL AND payload_bytes IS NOT NULL "
            "AND length(payload_bytes) BETWEEN 1 AND 60 AND expires_at IS NOT NULL) OR "
            "(kind = 'STOP' AND original_alert_command_id IS NOT NULL AND payload_bytes IS NULL "
            "AND expires_at IS NULL)", name="ck_emergency_command_kind_payload"),
        sa.CheckConstraint(
            "transmission_state IN ('QUEUED', 'LEASED', 'PERMITTED', 'SENT_UNCONFIRMED', "
            "'RETRY_READY', 'UNKNOWN', 'ACK_ACTIVATED', 'ACK_STOPPED', 'REJECTED', 'CANCELLED', 'EXPIRED')",
            name="ck_emergency_command_transmission_state"),
        sa.CheckConstraint("claim_generation >= 0 AND version > 0", name="ck_emergency_command_versions"),
    )
    op.create_index("uq_emergency_alert_target", "emergency_command", ["target_id"], unique=True,
                    postgresql_where=sa.text("kind = 'ALERT'"), sqlite_where=sa.text("kind = 'ALERT'"))
    op.create_index("ix_emergency_command_claimable", "emergency_command",
                    ["device_id", "transmission_state", "expires_at"])
    op.create_index("ix_emergency_command_lease", "emergency_command",
                    ["lease_expires_at", "transmission_state"])

    op.create_table(
        "emergency_command_attempt",
        sa.Column("attempt_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("command_id", sa.BigInteger(), nullable=False),
        sa.Column("device_id", sa.String(20), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("claim_generation", sa.Integer(), nullable=False),
        sa.Column("freshness_token", sa.LargeBinary(8), nullable=False),
        sa.Column("radio_key_id", sa.Integer(), nullable=False),
        sa.Column("signed_frame_sha256", sa.String(64), nullable=False),
        sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("permit_deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("transmission_result", sa.String(10)),
        sa.Column("transmitted_at", sa.DateTime(timezone=True)),
        sa.Column("ack_frame_sha256", sa.String(64)),
        sa.Column("ack_result", sa.String(20)),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("timed_out_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["command_id", "device_id"],
                                ["emergency_command.command_id", "emergency_command.device_id"],
                                name="fk_emergency_attempt_command_device"),
        sa.ForeignKeyConstraint(["device_id", "radio_key_id"],
                                ["emergency_radio_key_version.device_id", "emergency_radio_key_version.key_id"],
                                name="fk_emergency_attempt_key_version"),
        sa.UniqueConstraint("command_id", "ordinal", name="uq_emergency_attempt_ordinal"),
        sa.UniqueConstraint("device_id", "freshness_token", name="uq_emergency_attempt_device_token"),
        sa.CheckConstraint("attempt_id > 0 AND ordinal > 0 AND claim_generation > 0",
                           name="ck_emergency_attempt_identity"),
        sa.CheckConstraint("length(freshness_token) = 8", name="ck_emergency_attempt_token_size"),
        sa.CheckConstraint("radio_key_id BETWEEN 1 AND 255", name="ck_emergency_attempt_key_id"),
        sa.CheckConstraint("length(signed_frame_sha256) = 64", name="ck_emergency_attempt_frame_hash"),
        sa.CheckConstraint("transmission_result IS NULL OR transmission_result IN ('SENT', 'ERROR')",
                           name="ck_emergency_attempt_tx_result"),
    )
    op.create_index("ix_emergency_attempt_command_time", "emergency_command_attempt",
                    ["command_id", "authorized_at"])

    op.create_table(
        "emergency_acknowledgment",
        sa.Column("acknowledgment_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("method", sa.String(8), nullable=False),
        sa.Column("administrator_id", sa.Integer()),
        sa.Column("administrator_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(500)),
        sa.Column("device_id", sa.String(20)),
        sa.Column("alert_command_id", sa.BigInteger()),
        sa.Column("boot_epoch", sa.BigInteger()),
        sa.Column("local_event_seq", sa.BigInteger()),
        sa.Column("radio_key_id", sa.Integer()),
        sa.Column("authenticated_frame_sha256", sa.String(64)),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["target_id"], ["emergency_broadcast_target.target_id"]),
        sa.ForeignKeyConstraint(["administrator_id"], ["users.user_id"]),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.ForeignKeyConstraint(["alert_command_id", "target_id", "device_id"],
                                ["emergency_command.command_id", "emergency_command.target_id",
                                 "emergency_command.device_id"],
                                name="fk_emergency_physical_alert_identity"),
        sa.ForeignKeyConstraint(["device_id", "radio_key_id"],
                                ["emergency_radio_key_version.device_id", "emergency_radio_key_version.key_id"],
                                name="fk_emergency_ack_key_version"),
        sa.UniqueConstraint("target_id", "method", name="uq_emergency_ack_target_method"),
        sa.CheckConstraint(
            "(method = 'ADMIN' AND administrator_id IS NOT NULL AND administrator_at IS NOT NULL "
            "AND reason IS NOT NULL AND length(trim(reason)) > 0 AND device_id IS NULL "
            "AND alert_command_id IS NULL AND boot_epoch IS NULL AND local_event_seq IS NULL "
            "AND radio_key_id IS NULL AND authenticated_frame_sha256 IS NULL) OR "
            "(method = 'PHYSICAL' AND administrator_id IS NULL AND administrator_at IS NULL "
            "AND reason IS NULL AND device_id IS NOT NULL AND alert_command_id IS NOT NULL "
            "AND boot_epoch IS NOT NULL AND local_event_seq IS NOT NULL AND radio_key_id IS NOT NULL "
            "AND authenticated_frame_sha256 IS NOT NULL AND length(authenticated_frame_sha256) = 64)",
            name="ck_emergency_ack_method_fields"),
        sa.CheckConstraint(
            "(boot_epoch IS NULL AND local_event_seq IS NULL) OR "
            "(boot_epoch BETWEEN 1 AND 4294967295 AND local_event_seq BETWEEN 1 AND 4294967295)",
            name="ck_emergency_ack_event_identity"),
    )
    op.create_index("uq_emergency_physical_event", "emergency_acknowledgment",
                    ["device_id", "boot_epoch", "local_event_seq"], unique=True,
                    postgresql_where=sa.text("method = 'PHYSICAL'"),
                    sqlite_where=sa.text("method = 'PHYSICAL'"))

    op.create_table(
        "emergency_operation",
        sa.Column("operation_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("scope", sa.String(30), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("broadcast_id", sa.Integer()),
        sa.Column("target_id", sa.Integer()),
        sa.Column("result_command_id", sa.BigInteger()),
        sa.Column("result_summary", sa.JSON()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.user_id"]),
        sa.ForeignKeyConstraint(["broadcast_id"], ["emergency_broadcast.broadcast_id"]),
        sa.ForeignKeyConstraint(["target_id"], ["emergency_broadcast_target.target_id"]),
        sa.ForeignKeyConstraint(["result_command_id"], ["emergency_command.command_id"]),
        sa.UniqueConstraint("scope", "actor_id", "idempotency_key", name="uq_emergency_operation_request"),
        sa.CheckConstraint(
            "scope IN ('PUBLISH', 'RESOLVE_TARGET', 'RESOLVE_ALL', 'CANCEL_TARGET', "
            "'CANCEL_BROADCAST', 'COMMAND_RECOVERY')", name="ck_emergency_operation_scope"),
        sa.CheckConstraint("length(request_fingerprint) = 64", name="ck_emergency_operation_fingerprint"),
        sa.CheckConstraint("length(trim(idempotency_key)) > 0", name="ck_emergency_operation_key"),
    )

    op.create_table(
        "emergency_legacy_blocker",
        sa.Column("blocker_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("room_id", sa.Integer(), nullable=False),
        sa.Column("device_id", sa.String(20)),
        sa.Column("state", sa.String(10), server_default="OPEN", nullable=False),
        sa.Column("evidence_kind", sa.String(20)),
        sa.Column("evidence_reference", sa.String(120)),
        sa.Column("reason", sa.String(500)),
        sa.Column("cleared_by", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["target_id"], ["emergency_broadcast_target.target_id"]),
        sa.ForeignKeyConstraint(["room_id"], ["room.room_id"]),
        sa.ForeignKeyConstraint(["device_id"], ["room_device.device_id"]),
        sa.ForeignKeyConstraint(["cleared_by"], ["users.user_id"]),
        sa.UniqueConstraint("target_id", name="uq_emergency_legacy_blocker_target"),
        sa.CheckConstraint("state IN ('OPEN', 'CLEARED')", name="ck_emergency_legacy_blocker_state"),
        sa.CheckConstraint(
            "(state = 'OPEN' AND evidence_kind IS NULL AND evidence_reference IS NULL "
            "AND reason IS NULL AND cleared_by IS NULL AND cleared_at IS NULL) OR "
            "(state = 'CLEARED' AND evidence_kind IN ('NEVER_SENT', 'STOP_ACK', 'LOCAL_REPORT') "
            "AND evidence_reference IS NOT NULL AND length(trim(evidence_reference)) > 0 "
            "AND reason IS NOT NULL AND length(trim(reason)) > 0 AND cleared_by IS NOT NULL "
            "AND cleared_at IS NOT NULL)", name="ck_emergency_legacy_blocker_clearance"),
    )
    op.create_index("ix_emergency_legacy_blocker_device", "emergency_legacy_blocker",
                    ["device_id", "state"])
    op.create_index("ix_emergency_legacy_blocker_room", "emergency_legacy_blocker",
                    ["room_id", "state"])
    # One blocker per historical target. A NULL recipient stays room-scoped.
    op.execute(sa.text(
        "INSERT INTO emergency_legacy_blocker (target_id, room_id, device_id, state) "
        "SELECT target_id, room_id, recipient_device_id, 'OPEN' "
        "FROM emergency_broadcast_target"
    ))


def downgrade() -> None:
    # Destructive for any EM1 or cleared legacy evidence created after upgrade.
    op.drop_index("ix_emergency_legacy_blocker_room", table_name="emergency_legacy_blocker")
    op.drop_index("ix_emergency_legacy_blocker_device", table_name="emergency_legacy_blocker")
    op.drop_table("emergency_legacy_blocker")
    op.drop_table("emergency_operation")
    op.drop_index("uq_emergency_physical_event", table_name="emergency_acknowledgment")
    op.drop_table("emergency_acknowledgment")
    op.drop_index("ix_emergency_attempt_command_time", table_name="emergency_command_attempt")
    op.drop_table("emergency_command_attempt")
    op.drop_index("ix_emergency_command_lease", table_name="emergency_command")
    op.drop_index("ix_emergency_command_claimable", table_name="emergency_command")
    op.drop_index("uq_emergency_alert_target", table_name="emergency_command")
    op.drop_table("emergency_command")
    op.drop_table("emergency_radio_key_version")

    op.drop_index("ix_emergency_target_device_reservation", table_name="emergency_broadcast_target")
    op.drop_index("uq_emergency_target_unresolved_device", table_name="emergency_broadcast_target")
    for name in (
        "ck_emergency_target_version", "ck_emergency_target_unresolved_outcome",
        "ck_emergency_target_release_evidence",
        "ck_emergency_target_outcome", "ck_emergency_target_evidence",
        "ck_emergency_target_intent", "ck_emergency_target_unresolved_device",
        "ck_emergency_target_reservation",
    ):
        op.drop_constraint(name, "emergency_broadcast_target", type_="check")
    op.drop_constraint("uq_emergency_target_device_identity", "emergency_broadcast_target", type_="unique")
    for name in (
        "finalized_at", "intent_at", "version", "final_outcome",
        "termination_evidence", "administrative_intent", "reservation_state",
    ):
        op.drop_column("emergency_broadcast_target", name)

    op.drop_index("ix_emergency_broadcast_mode_state", table_name="emergency_broadcast")
    for name in ("ck_emergency_broadcast_version", "ck_emergency_schedule_mode", "ck_emergency_protocol_mode"):
        op.drop_constraint(name, "emergency_broadcast", type_="check")
    op.drop_constraint("fk_emergency_supersedes", "emergency_broadcast", type_="foreignkey")
    for name in (
        "closed_at", "resumed_at", "held_at", "published_at",
        "supersedes_broadcast_id", "version", "schedule_state", "protocol_mode",
    ):
        op.drop_column("emergency_broadcast", name)

    op.drop_constraint("ck_room_device_radio_key_id", "room_device", type_="check")
    op.drop_constraint("ck_room_device_radio_address", "room_device", type_="check")
    op.drop_constraint("uq_room_device_radio_address", "room_device", type_="unique")
    op.drop_column("room_device", "radio_key_id")
    op.drop_column("room_device", "radio_address")

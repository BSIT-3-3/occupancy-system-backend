"""Retire LEGACY emergency storage after reviewed test-data cleanup.

Revision ID: f4e8c2a19b67
Revises: d2a7c1e9f405
"""

import sqlalchemy as sa
from alembic import op

revision = "f4e8c2a19b67"
down_revision = "d2a7c1e9f405"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT count(*) FROM emergency_broadcast "
                                 "WHERE protocol_mode <> 'EM1'")):
        raise RuntimeError("Remove reviewed LEGACY emergency data before EM1-only migration")
    if connection.scalar(sa.text("SELECT count(*) FROM emergency_legacy_blocker")):
        raise RuntimeError("Legacy blocker history requires reviewed cleanup")
    op.drop_table("emergency_legacy_blocker")
    with op.batch_alter_table("emergency_broadcast") as batch:
        batch.drop_constraint("ck_emergency_protocol_mode", type_="check")
        batch.drop_constraint("ck_emergency_schedule_mode", type_="check")
        batch.alter_column("protocol_mode", existing_type=sa.String(10),
                           existing_nullable=False, server_default="EM1")
        batch.create_check_constraint("ck_emergency_protocol_mode",
                                      "protocol_mode = 'EM1'")
        batch.create_check_constraint("ck_emergency_schedule_mode",
            "schedule_state IS NOT NULL AND schedule_state IN ('ACTIVE', 'HELD', 'CLOSED')")


def downgrade():
    raise RuntimeError("Restore the verified pre-cleanup database backup to revert this migration")

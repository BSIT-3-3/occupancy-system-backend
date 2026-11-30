"""Add administrator activity logs.

Revision ID: c5e8a7b2d491
Revises: b4d2e7f0a913
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5e8a7b2d491"
down_revision: str | Sequence[str] | None = "b4d2e7f0a913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "activity_log",
        sa.Column("log_id", sa.Integer(), primary_key=True),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("actor_id", sa.String(length=50)),
        sa.Column("room_id", sa.Integer()),
        sa.Column("device_id", sa.String(length=20)),
        sa.Column("resource_type", sa.String(length=50)),
        sa.Column("resource_id", sa.String(length=50)),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("source_key", sa.String(length=100), unique=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "category IN ('EVENT', 'SYSTEM', 'COMMUNICATION', 'AUDIT')",
            name="ck_activity_log_category",
        ),
    )
    op.create_index(
        "ix_activity_log_category_id", "activity_log", ["category", "log_id"]
    )
    op.create_index("ix_activity_log_event_type", "activity_log", ["event_type"])


def downgrade() -> None:
    op.drop_index("ix_activity_log_event_type", table_name="activity_log")
    op.drop_index("ix_activity_log_category_id", table_name="activity_log")
    op.drop_table("activity_log")

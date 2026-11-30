"""Add administrator notification history.

Revision ID: b4d2e7f0a913
Revises: a3c7d9e1f204
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d2e7f0a913"
down_revision: str | Sequence[str] | None = "a3c7d9e1f204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification",
        sa.Column("notification_id", sa.Integer(), primary_key=True),
        sa.Column("notification_type", sa.String(length=40), nullable=False),
        sa.Column("source_type", sa.String(length=40), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column(
            "room_id", sa.Integer(), sa.ForeignKey("room.room_id"), nullable=True
        ),
        sa.Column("message", sa.String(length=500), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "notification_type",
            "source_type",
            "source_id",
            name="uq_notification_source_event",
        ),
    )
    op.create_index("ix_notification_created_at", "notification", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_notification_created_at", table_name="notification")
    op.drop_table("notification")

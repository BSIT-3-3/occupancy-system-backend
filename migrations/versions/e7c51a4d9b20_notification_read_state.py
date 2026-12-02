"""Track read status separately for each administrator.

Revision ID: e7c51a4d9b20
Revises: c5e8a7b2d491
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7c51a4d9b20"
down_revision: str | Sequence[str] | None = "c5e8a7b2d491"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_read",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "notification_id",
            sa.Integer(),
            sa.ForeignKey("notification.notification_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "read_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("notification_read")

"""Soft-delete assistance requests without losing event history.

Revision ID: f8a91c3d7e20
Revises: e7c51a4d9b20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f8a91c3d7e20"
down_revision: str | Sequence[str] | None = "e7c51a4d9b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "assistance_request",
        sa.Column("admin_notes", sa.Text(), nullable=True),
    )
    op.add_column(
        "assistance_request",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("assistance_request", "deleted_at")
    op.drop_column("assistance_request", "admin_notes")

"""Pin explicitly selected emergency recipient devices.

Revision ID: a3c7d9e1f204
Revises: f2b9a4c8e6d1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3c7d9e1f204"
down_revision: str | Sequence[str] | None = "f2b9a4c8e6d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "emergency_broadcast_target",
        sa.Column("recipient_device_id", sa.String(length=20), nullable=True),
    )
    op.create_foreign_key(
        "fk_emergency_target_recipient_device",
        "emergency_broadcast_target",
        "room_device",
        ["recipient_device_id"],
        ["device_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_emergency_target_recipient_device",
        "emergency_broadcast_target",
        type_="foreignkey",
    )
    op.drop_column("emergency_broadcast_target", "recipient_device_id")

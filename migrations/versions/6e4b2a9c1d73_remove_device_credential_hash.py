"""Remove obsolete per-node credential storage.

Revision ID: 6e4b2a9c1d73
Revises: f8a91c3d7e20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6e4b2a9c1d73"
down_revision: str | Sequence[str] | None = "f8a91c3d7e20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_room_device_credential_hash", "room_device", type_="unique")
    op.drop_column("room_device", "credential_hash")


def downgrade() -> None:
    op.add_column("room_device", sa.Column("credential_hash", sa.String(64), nullable=True))
    op.create_unique_constraint(
        "uq_room_device_credential_hash", "room_device", ["credential_hash"]
    )

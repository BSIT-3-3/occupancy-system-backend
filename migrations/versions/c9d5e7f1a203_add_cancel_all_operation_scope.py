"""Allow audited bulk emergency cancellation operations.

Revision ID: c9d5e7f1a203
Revises: f4e8c2a19b67
"""

import sqlalchemy as sa
from alembic import op

revision = "c9d5e7f1a203"
down_revision = "f4e8c2a19b67"
branch_labels = None
depends_on = None

_OLD_SCOPES = (
    "scope IN ('PUBLISH', 'RESOLVE_TARGET', 'RESOLVE_ALL', 'CANCEL_TARGET', "
    "'CANCEL_BROADCAST', 'COMMAND_RECOVERY')"
)
_NEW_SCOPES = (
    "scope IN ('PUBLISH', 'RESOLVE_TARGET', 'RESOLVE_ALL', 'CANCEL_TARGET', "
    "'CANCEL_ALL', 'CANCEL_BROADCAST', 'COMMAND_RECOVERY')"
)


def upgrade():
    with op.batch_alter_table("emergency_operation") as batch:
        batch.drop_constraint("ck_emergency_operation_scope", type_="check")
        batch.create_check_constraint("ck_emergency_operation_scope", _NEW_SCOPES)


def downgrade():
    if op.get_bind().scalar(sa.text(
            "SELECT count(*) FROM emergency_operation WHERE scope = 'CANCEL_ALL'")):
        raise RuntimeError("Cancel All audit operations must be retained; restore a backup")
    with op.batch_alter_table("emergency_operation") as batch:
        batch.drop_constraint("ck_emergency_operation_scope", type_="check")
        batch.create_check_constraint("ck_emergency_operation_scope", _OLD_SCOPES)

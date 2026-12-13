"""The Cancel All scope migration must preserve existing operation records."""

import importlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError


def test_cancel_all_operation_scope_migration_on_disposable_database(monkeypatch):
    migration = importlib.import_module(
        "migrations.versions.c9d5e7f1a203_add_cancel_all_operation_scope")
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    operations = sa.Table("emergency_operation", metadata,
        sa.Column("operation_id", sa.Integer, primary_key=True),
        sa.Column("scope", sa.String(30), nullable=False),
        sa.CheckConstraint(migration._OLD_SCOPES, name="ck_emergency_operation_scope"))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(operations.insert().values(operation_id=1, scope="CANCEL_TARGET"))
        context = MigrationContext.configure(connection)
        monkeypatch.setattr(migration, "op", Operations(context))
        migration.upgrade()
        connection.execute(sa.text(
            "INSERT INTO emergency_operation (operation_id, scope) VALUES (2, 'CANCEL_ALL')"))
        assert connection.scalar(sa.text(
            "SELECT count(*) FROM emergency_operation WHERE scope = 'CANCEL_TARGET'")) == 1
        with pytest.raises(RuntimeError, match="retained"):
            migration.downgrade()
        connection.execute(sa.text("DELETE FROM emergency_operation WHERE operation_id = 2"))
        migration.downgrade()
        with pytest.raises(IntegrityError):
            connection.execute(sa.text(
                "INSERT INTO emergency_operation (operation_id, scope) VALUES (3, 'CANCEL_ALL')"))

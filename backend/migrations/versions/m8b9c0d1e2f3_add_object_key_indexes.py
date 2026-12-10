"""add_object_key_indexes

Revision ID: m8b9c0d1e2f3
Revises: l7a8b9c0d1e2
Create Date: 2026-12-10 11:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "m8b9c0d1e2f3"
down_revision: Union[str, Sequence[str], None] = "l7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX_SPECS = (
    ("repository_snapshots", "ix_repository_snapshots_object_key", ["object_key"]),
    ("storage_cleanup_tasks", "ix_storage_cleanup_tasks_object_key", ["object_key"]),
)


def upgrade() -> None:
    """Create missing object_key indexes on repository_snapshots and storage_cleanup_tasks."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_postgres = bind.dialect.name == "postgresql"

    for table_name, index_name, columns in _INDEX_SPECS:
        if table_name not in existing_tables:
            continue
        existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
        if index_name in existing_indexes:
            continue
        if is_postgres:
            with op.get_context().autocommit_block():
                op.create_index(
                    index_name,
                    table_name,
                    columns,
                    unique=False,
                    postgresql_concurrently=True,
                )
        else:
            op.create_index(index_name, table_name, columns, unique=False)


def downgrade() -> None:
    """Drop object_key indexes created by this migration."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_postgres = bind.dialect.name == "postgresql"

    for table_name, index_name, _ in reversed(_INDEX_SPECS):
        if table_name not in existing_tables:
            continue
        existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
        if index_name not in existing_indexes:
            continue
        if is_postgres:
            with op.get_context().autocommit_block():
                op.drop_index(
                    index_name,
                    table_name=table_name,
                    postgresql_concurrently=True,
                )
        else:
            op.drop_index(index_name, table_name=table_name)

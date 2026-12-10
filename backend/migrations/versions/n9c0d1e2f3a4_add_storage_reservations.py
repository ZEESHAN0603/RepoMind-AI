"""add_storage_reservations

Revision ID: n9c0d1e2f3a4
Revises: m8b9c0d1e2f3
Create Date: 2026-12-10 14:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "n9c0d1e2f3a4"
down_revision: Union[str, Sequence[str], None] = "m8b9c0d1e2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "storage_reservations" not in inspector.get_table_names():
        op.create_table(
            "storage_reservations",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=False),
            sa.Column("repository_id", sa.String(length=36), nullable=False),
            sa.Column("object_key", sa.String(length=500), nullable=False),
            sa.Column("reserved_bytes", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_storage_reservations_id", "storage_reservations", ["id"], unique=False)
        op.create_index("ix_storage_reservations_user_id", "storage_reservations", ["user_id"], unique=False)
        op.create_index("ix_storage_reservations_repository_id", "storage_reservations", ["repository_id"], unique=False)
        op.create_index("ix_storage_reservations_object_key", "storage_reservations", ["object_key"], unique=False)
        op.create_index("ix_storage_reservations_status", "storage_reservations", ["status"], unique=False)
        op.create_index("ix_storage_reservations_expires_at", "storage_reservations", ["expires_at"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "storage_reservations" in inspector.get_table_names():
        op.drop_table("storage_reservations")

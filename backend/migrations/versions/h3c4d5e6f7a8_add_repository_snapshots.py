"""add_repository_snapshots

Revision ID: h3c4d5e6f7a8
Revises: g2b3c4d5e6f7
Create Date: 2026-12-08 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "h3c4d5e6f7a8"
down_revision: Union[str, Sequence[str], None] = "g2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add repository_snapshots table for Backblaze B2 snapshot metadata."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "repository_snapshots" not in existing_tables:
        op.create_table(
            "repository_snapshots",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("repository_id", sa.String(length=36), nullable=False),
            sa.Column("owner_id", sa.String(length=36), nullable=False),
            sa.Column("commit_sha", sa.String(length=64), nullable=True),
            sa.Column("snapshot_tag", sa.String(length=120), nullable=False),
            sa.Column("storage_provider", sa.String(length=30), nullable=False, server_default="backblaze_b2"),
            sa.Column("bucket_name", sa.String(length=255), nullable=True),
            sa.Column("object_key", sa.String(length=500), nullable=False),
            sa.Column("checksum_sha256", sa.String(length=64), nullable=True),
            sa.Column("archive_size_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("source_size_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("file_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("excluded_file_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="uploading"),
            sa.Column("error_message", sa.String(length=500), nullable=True),
            sa.Column("manifest_json", sa.Text(), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_repository_snapshots_id", "repository_snapshots", ["id"], unique=False)
        op.create_index("ix_repository_snapshots_repository_id", "repository_snapshots", ["repository_id"], unique=False)
        op.create_index("ix_repository_snapshots_owner_id", "repository_snapshots", ["owner_id"], unique=False)
        op.create_index("ix_repository_snapshots_commit_sha", "repository_snapshots", ["commit_sha"], unique=False)
        op.create_index(
            "ix_repository_snapshots_repo_status",
            "repository_snapshots",
            ["repository_id", "status"],
            unique=False,
        )
        op.create_index(
            "ix_repository_snapshots_repo_commit",
            "repository_snapshots",
            ["repository_id", "commit_sha"],
            unique=False,
        )


def downgrade() -> None:
    """Drop repository_snapshots table."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "repository_snapshots" in set(inspector.get_table_names()):
        op.drop_table("repository_snapshots")

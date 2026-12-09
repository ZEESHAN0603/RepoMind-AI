"""add_snapshot_history_and_retention

Revision ID: k6f7a8b9c0d1
Revises: j5e6f7a8b9c0
Create Date: 2026-12-09 12:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "k6f7a8b9c0d1"
down_revision: Union[str, Sequence[str], None] = "j5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add commit metadata/file hashes to snapshots, active_snapshot_id to repositories, and snapshot_id to jobs."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    snap_cols = {c["name"] for c in inspector.get_columns("repository_snapshots")}
    for col_name, col_def in (
        ("commit_message", sa.Column("commit_message", sa.String(length=500), nullable=True)),
        ("commit_author", sa.Column("commit_author", sa.String(length=150), nullable=True)),
        ("commit_timestamp", sa.Column("commit_timestamp", sa.DateTime(timezone=True), nullable=True)),
        ("file_hashes_json", sa.Column("file_hashes_json", sa.Text(), nullable=True)),
    ):
        if col_name not in snap_cols:
            op.add_column("repository_snapshots", col_def)

    repo_cols = {c["name"] for c in inspector.get_columns("repositories")}
    if "active_snapshot_id" not in repo_cols:
        op.add_column("repositories", sa.Column("active_snapshot_id", sa.String(length=36), nullable=True))

    job_cols = {c["name"] for c in inspector.get_columns("repository_ingestion_jobs")}
    if "snapshot_id" not in job_cols:
        op.add_column("repository_ingestion_jobs", sa.Column("snapshot_id", sa.String(length=36), nullable=True))
        op.create_index("ix_repository_ingestion_jobs_snapshot_id", "repository_ingestion_jobs", ["snapshot_id"])


def downgrade() -> None:
    """Remove snapshot history and retention columns."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    job_cols = {c["name"] for c in inspector.get_columns("repository_ingestion_jobs")}
    if "snapshot_id" in job_cols:
        op.drop_index("ix_repository_ingestion_jobs_snapshot_id", table_name="repository_ingestion_jobs")
        op.drop_column("repository_ingestion_jobs", "snapshot_id")

    repo_cols = {c["name"] for c in inspector.get_columns("repositories")}
    if "active_snapshot_id" in repo_cols:
        op.drop_column("repositories", "active_snapshot_id")

    snap_cols = {c["name"] for c in inspector.get_columns("repository_snapshots")}
    for col_name in ("file_hashes_json", "commit_timestamp", "commit_author", "commit_message"):
        if col_name in snap_cols:
            op.drop_column("repository_snapshots", col_name)

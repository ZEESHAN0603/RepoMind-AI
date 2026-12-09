"""add_durable_ingestion_queue

Revision ID: i4d5e6f7a8b9
Revises: h3c4d5e6f7a8
Create Date: 2026-12-09 10:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "i4d5e6f7a8b9"
down_revision: Union[str, Sequence[str], None] = "h3c4d5e6f7a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add durable queue columns and partial unique index on repository_ingestion_jobs."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("repository_ingestion_jobs")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("repository_ingestion_jobs")}

    columns_to_add = [
        ("user_id", sa.Column("user_id", sa.String(length=36), nullable=True)),
        ("operation_type", sa.Column("operation_type", sa.String(length=40), nullable=False, server_default="ingest")),
        ("zip_file_path", sa.Column("zip_file_path", sa.String(length=500), nullable=True)),
        ("max_retries", sa.Column("max_retries", sa.Integer(), nullable=False, server_default=sa.text("3"))),
        ("next_retry_at", sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True)),
        ("worker_id", sa.Column("worker_id", sa.String(length=120), nullable=True)),
        ("claimed_at", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True)),
        ("heartbeat_at", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True)),
    ]

    for col_name, col_def in columns_to_add:
        if col_name not in existing_cols:
            op.add_column("repository_ingestion_jobs", col_def)

    if "ix_repository_ingestion_jobs_user_id" not in existing_indexes:
        op.create_index("ix_repository_ingestion_jobs_user_id", "repository_ingestion_jobs", ["user_id"])
    if "ix_repository_ingestion_jobs_status" not in existing_indexes:
        op.create_index("ix_repository_ingestion_jobs_status", "repository_ingestion_jobs", ["status"])
    if "ix_repository_ingestion_jobs_next_retry_at" not in existing_indexes:
        op.create_index("ix_repository_ingestion_jobs_next_retry_at", "repository_ingestion_jobs", ["next_retry_at"])

    if "uq_active_repo_ingestion_job" not in existing_indexes:
        op.create_index(
            "uq_active_repo_ingestion_job",
            "repository_ingestion_jobs",
            ["repository_id", "operation_type"],
            unique=True,
            postgresql_where=sa.text(
                "status IN ('pending', 'queued', 'processing', 'cloning', 'extracting', 'discovering', 'analyzing', 'retry_wait')"
            ),
            sqlite_where=sa.text(
                "status IN ('pending', 'queued', 'processing', 'cloning', 'extracting', 'discovering', 'analyzing', 'retry_wait')"
            ),
        )


def downgrade() -> None:
    """Remove durable queue index and columns from repository_ingestion_jobs."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("repository_ingestion_jobs")}
    existing_cols = {col["name"] for col in inspector.get_columns("repository_ingestion_jobs")}

    for idx_name in (
        "uq_active_repo_ingestion_job",
        "ix_repository_ingestion_jobs_next_retry_at",
        "ix_repository_ingestion_jobs_status",
        "ix_repository_ingestion_jobs_user_id",
    ):
        if idx_name in existing_indexes:
            op.drop_index(idx_name, table_name="repository_ingestion_jobs")

    for col_name in (
        "heartbeat_at",
        "claimed_at",
        "worker_id",
        "next_retry_at",
        "max_retries",
        "zip_file_path",
        "operation_type",
        "user_id",
    ):
        if col_name in existing_cols:
            op.drop_column("repository_ingestion_jobs", col_name)

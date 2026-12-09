"""add_b8_monitoring_rate_limits_shared_state

Revision ID: l7a8b9c0d1e2
Revises: k6f7a8b9c0d1
Create Date: 2026-12-09 16:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "l7a8b9c0d1e2"
down_revision: Union[str, Sequence[str], None] = "k6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create shared operational tables and add correlation/retry columns for B8."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "rate_limit_buckets" not in existing_tables:
        op.create_table(
            "rate_limit_buckets",
            sa.Column("bucket_key", sa.String(length=255), nullable=False),
            sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("request_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("bucket_key"),
        )
        op.create_index("ix_rate_limit_buckets_updated_at", "rate_limit_buckets", ["updated_at"])

    if "github_oauth_nonces" not in existing_tables:
        op.create_table(
            "github_oauth_nonces",
            sa.Column("nonce", sa.String(length=128), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("nonce"),
        )
        op.create_index("ix_github_oauth_nonces_user_id", "github_oauth_nonces", ["user_id"])
        op.create_index("ix_github_oauth_nonces_expires_at", "github_oauth_nonces", ["expires_at"])

    if "github_webhook_deliveries" not in existing_tables:
        op.create_table(
            "github_webhook_deliveries",
            sa.Column("delivery_id", sa.String(length=128), nullable=False),
            sa.Column("event_type", sa.String(length=64), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("delivery_id"),
        )
        op.create_index(
            "ix_github_webhook_deliveries_expires_at",
            "github_webhook_deliveries",
            ["expires_at"],
        )

    if "worker_heartbeats" not in existing_tables:
        op.create_table(
            "worker_heartbeats",
            sa.Column("worker_id", sa.String(length=120), nullable=False),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="running"),
            sa.Column("active_job_id", sa.String(length=36), nullable=True),
            sa.Column("processed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("worker_id"),
        )
        op.create_index("ix_worker_heartbeats_status", "worker_heartbeats", ["status"])
        op.create_index(
            "ix_worker_heartbeats_last_heartbeat_at",
            "worker_heartbeats",
            ["last_heartbeat_at"],
        )
        op.create_index(
            "ix_worker_heartbeats_status_heartbeat",
            "worker_heartbeats",
            ["status", "last_heartbeat_at"],
        )

    job_cols = {c["name"] for c in inspector.get_columns("repository_ingestion_jobs")}
    if "correlation_id" not in job_cols:
        op.add_column(
            "repository_ingestion_jobs",
            sa.Column("correlation_id", sa.String(length=64), nullable=True),
        )
        op.create_index(
            "ix_repository_ingestion_jobs_correlation_id",
            "repository_ingestion_jobs",
            ["correlation_id"],
        )

    cleanup_cols = {c["name"] for c in inspector.get_columns("storage_cleanup_tasks")}
    if "max_retries" not in cleanup_cols:
        op.add_column(
            "storage_cleanup_tasks",
            sa.Column("max_retries", sa.Integer(), nullable=False, server_default="5"),
        )
    if "next_retry_at" not in cleanup_cols:
        op.add_column(
            "storage_cleanup_tasks",
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_storage_cleanup_tasks_next_retry_at",
            "storage_cleanup_tasks",
            ["next_retry_at"],
        )
    if "bytes_reclaimed" not in cleanup_cols:
        op.add_column(
            "storage_cleanup_tasks",
            sa.Column("bytes_reclaimed", sa.BigInteger(), nullable=False, server_default="0"),
        )
    if "usage_adjusted" not in cleanup_cols:
        op.add_column(
            "storage_cleanup_tasks",
            sa.Column("usage_adjusted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )


def downgrade() -> None:
    """Revert B8 operational tables and columns."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "storage_cleanup_tasks" in existing_tables:
        cleanup_cols = {c["name"] for c in inspector.get_columns("storage_cleanup_tasks")}
        for col_name in ("usage_adjusted", "bytes_reclaimed", "next_retry_at", "max_retries"):
            if col_name in cleanup_cols:
                op.drop_column("storage_cleanup_tasks", col_name)

    if "repository_ingestion_jobs" in existing_tables:
        job_cols = {c["name"] for c in inspector.get_columns("repository_ingestion_jobs")}
        if "correlation_id" in job_cols:
            op.drop_column("repository_ingestion_jobs", "correlation_id")

    for tbl in (
        "worker_heartbeats",
        "github_webhook_deliveries",
        "github_oauth_nonces",
        "rate_limit_buckets",
    ):
        if tbl in existing_tables:
            op.drop_table(tbl)

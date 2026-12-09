"""add_usage_quotas_and_cleanup_tasks

Revision ID: j5e6f7a8b9c0
Revises: i4d5e6f7a8b9
Create Date: 2026-12-09 11:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "j5e6f7a8b9c0"
down_revision: Union[str, Sequence[str], None] = "i4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add user_usage_summaries, user_usage_periods, storage_cleanup_tasks, and outcome_counted."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    job_cols = {c["name"] for c in inspector.get_columns("repository_ingestion_jobs")}
    if "outcome_counted" not in job_cols:
        op.add_column(
            "repository_ingestion_jobs",
            sa.Column("outcome_counted", sa.String(length=30), nullable=True),
        )

    if "user_usage_summaries" not in existing_tables:
        op.create_table(
            "user_usage_summaries",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=False),
            sa.Column("repository_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("snapshot_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("stored_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_reconciled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_id"),
        )
        op.create_index("ix_user_usage_summaries_user_id", "user_usage_summaries", ["user_id"])

    if "user_usage_periods" not in existing_tables:
        op.create_table(
            "user_usage_periods",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=False),
            sa.Column("period_month", sa.String(length=7), nullable=False),
            sa.Column("ingestion_operations", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("successful_ingestions", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("failed_ingestions", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_user_usage_periods_user_id", "user_usage_periods", ["user_id"])
        op.create_index(
            "uq_user_usage_period_month",
            "user_usage_periods",
            ["user_id", "period_month"],
            unique=True,
        )

    if "storage_cleanup_tasks" not in existing_tables:
        op.create_table(
            "storage_cleanup_tasks",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=True),
            sa.Column("repository_id", sa.String(length=36), nullable=True),
            sa.Column("object_key", sa.String(length=500), nullable=False),
            sa.Column("resource_type", sa.String(length=50), nullable=False, server_default="snapshot"),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="pending"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_error", sa.String(length=500), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_storage_cleanup_tasks_user_id", "storage_cleanup_tasks", ["user_id"])
        op.create_index("ix_storage_cleanup_tasks_repository_id", "storage_cleanup_tasks", ["repository_id"])
        op.create_index("ix_storage_cleanup_tasks_status", "storage_cleanup_tasks", ["status"])


def downgrade() -> None:
    """Drop usage tracking and cleanup tables."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    for tbl in ("storage_cleanup_tasks", "user_usage_periods", "user_usage_summaries"):
        if tbl in existing_tables:
            op.drop_table(tbl)

    job_cols = {c["name"] for c in inspector.get_columns("repository_ingestion_jobs")}
    if "outcome_counted" in job_cols:
        op.drop_column("repository_ingestion_jobs", "outcome_counted")

"""add_github_app_integration

Revision ID: g2b3c4d5e6f7
Revises: f1a2b3c4d5e6
Create Date: 2026-12-08 11:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "g2b3c4d5e6f7"
down_revision: Union[str, Sequence[str], None] = "f1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Non-destructively extend github_connections and add github_authorized_repositories."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "github_connections" in existing_tables:
        existing_cols = {col["name"] for col in inspector.get_columns("github_connections")}

        new_columns = [
            ("auth_type", sa.Column("auth_type", sa.String(length=30), nullable=False, server_default="oauth")),
            ("installation_id", sa.Column("installation_id", sa.String(length=100), nullable=True)),
            ("account_type", sa.Column("account_type", sa.String(length=50), nullable=True)),
            ("account_avatar_url", sa.Column("account_avatar_url", sa.String(length=500), nullable=True)),
            ("repository_selection", sa.Column("repository_selection", sa.String(length=30), nullable=True)),
            ("permissions_json", sa.Column("permissions_json", sa.Text(), nullable=True)),
            ("connection_status", sa.Column("connection_status", sa.String(length=30), nullable=False, server_default="connected")),
            ("last_error", sa.Column("last_error", sa.String(length=500), nullable=True)),
            ("last_synced_at", sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True)),
        ]
        for col_name, col_def in new_columns:
            if col_name not in existing_cols:
                op.add_column("github_connections", col_def)

        existing_indexes = {idx["name"] for idx in inspector.get_indexes("github_connections")}
        if "ix_github_connections_installation_id" not in existing_indexes:
            op.create_index(
                "ix_github_connections_installation_id",
                "github_connections",
                ["installation_id"],
                unique=False,
            )

    if "github_authorized_repositories" not in existing_tables:
        op.create_table(
            "github_authorized_repositories",
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=False),
            sa.Column("github_connection_id", sa.String(length=36), nullable=False),
            sa.Column("github_repo_id", sa.String(length=100), nullable=False),
            sa.Column("owner", sa.String(length=100), nullable=False),
            sa.Column("name", sa.String(length=150), nullable=False),
            sa.Column("full_name", sa.String(length=255), nullable=False),
            sa.Column("html_url", sa.String(length=500), nullable=False),
            sa.Column("default_branch", sa.String(length=100), nullable=False, server_default="main"),
            sa.Column("is_private", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("permissions_json", sa.Text(), nullable=True),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["github_connection_id"], ["github_connections.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_github_authorized_repositories_id",
            "github_authorized_repositories",
            ["id"],
            unique=False,
        )
        op.create_index(
            "ix_github_authorized_repositories_user_id",
            "github_authorized_repositories",
            ["user_id"],
            unique=False,
        )
        op.create_index(
            "ix_github_authorized_repositories_github_connection_id",
            "github_authorized_repositories",
            ["github_connection_id"],
            unique=False,
        )
        op.create_index(
            "ix_github_authorized_repositories_full_name",
            "github_authorized_repositories",
            ["full_name"],
            unique=False,
        )


def downgrade() -> None:
    """Revert GitHub App integration schema additions."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "github_authorized_repositories" in existing_tables:
        op.drop_table("github_authorized_repositories")

    if "github_connections" in existing_tables:
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("github_connections")}
        if "ix_github_connections_installation_id" in existing_indexes:
            op.drop_index("ix_github_connections_installation_id", table_name="github_connections")

        existing_cols = {col["name"] for col in inspector.get_columns("github_connections")}
        for col_name in [
            "last_synced_at",
            "last_error",
            "connection_status",
            "permissions_json",
            "repository_selection",
            "account_avatar_url",
            "account_type",
            "installation_id",
            "auth_type",
        ]:
            if col_name in existing_cols:
                op.drop_column("github_connections", col_name)

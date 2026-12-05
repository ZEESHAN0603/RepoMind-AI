"""migrate_embeddings_to_nvidia_nim

Revision ID: f1a2b3c4d5e6
Revises: e5f6a7b8c9d0
Create Date: 2026-12-05 18:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "postgresql":
        # 1. Widen model columns for NVIDIA NIM identifiers and update column defaults
        op.alter_column(
            "code_chunks",
            "embedding_model",
            existing_type=sa.String(length=100),
            type_=sa.String(length=150),
            existing_nullable=False,
            server_default="nvidia/nemotron-3.5-embed-1b",
        )
        op.alter_column(
            "code_chunks",
            "dimension",
            existing_type=sa.Integer(),
            existing_nullable=False,
            server_default="2048",
        )
        op.alter_column(
            "chat_messages",
            "provider",
            existing_type=sa.String(length=50),
            existing_nullable=False,
            server_default="nvidia",
        )
        op.alter_column(
            "chat_messages",
            "model",
            existing_type=sa.String(length=100),
            type_=sa.String(length=150),
            existing_nullable=False,
            server_default="nvidia/nemotron-3.5-super-vl-120b-a12b",
        )

        # 2. Safely handle an optional pgvector column if previously added in Supabase.
        # Preserves existing rows in a backup table before altering vector dimensions
        # so 768-dim Nomic vectors and 2048-dim NVIDIA vectors are never mixed.
        op.execute(
            sa.text(
                """
                DO $$
                DECLARE
                    has_vector_col boolean;
                    idx_rec record;
                BEGIN
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND table_name = 'code_chunks'
                          AND column_name = 'embedding'
                          AND udt_name = 'vector'
                    ) INTO has_vector_col;

                    IF has_vector_col THEN
                        CREATE TABLE IF NOT EXISTS code_chunks_legacy_768_backup AS
                        SELECT * FROM code_chunks WHERE dimension <> 2048;

                        FOR idx_rec IN
                            SELECT indexname
                            FROM pg_indexes
                            WHERE schemaname = 'public'
                              AND tablename = 'code_chunks'
                              AND indexdef ILIKE '%(embedding%'
                        LOOP
                            EXECUTE format('DROP INDEX IF EXISTS %I', idx_rec.indexname);
                        END LOOP;

                        UPDATE code_chunks SET embedding = NULL WHERE dimension <> 2048;
                        ALTER TABLE code_chunks
                            ALTER COLUMN embedding TYPE vector(2048)
                            USING NULL::vector(2048);
                    END IF;
                END $$;
                """
            )
        )
    else:
        with op.batch_alter_table("code_chunks") as batch_op:
            batch_op.alter_column(
                "embedding_model",
                existing_type=sa.String(length=100),
                type_=sa.String(length=150),
                existing_nullable=False,
            )
        with op.batch_alter_table("chat_messages") as batch_op:
            batch_op.alter_column(
                "model",
                existing_type=sa.String(length=100),
                type_=sa.String(length=150),
                existing_nullable=False,
            )

    op.create_index(
        "ix_code_chunks_repo_model_dim",
        "code_chunks",
        ["repository_id", "embedding_model", "dimension"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_code_chunks_repo_model_dim", table_name="code_chunks")

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "chat_messages",
            "model",
            existing_type=sa.String(length=150),
            type_=sa.String(length=100),
            existing_nullable=False,
            server_default=None,
        )
        op.alter_column(
            "chat_messages",
            "provider",
            existing_type=sa.String(length=50),
            existing_nullable=False,
            server_default=None,
        )
        op.alter_column(
            "code_chunks",
            "dimension",
            existing_type=sa.Integer(),
            existing_nullable=False,
            server_default=None,
        )
        op.alter_column(
            "code_chunks",
            "embedding_model",
            existing_type=sa.String(length=150),
            type_=sa.String(length=100),
            existing_nullable=False,
            server_default=None,
        )
    else:
        with op.batch_alter_table("chat_messages") as batch_op:
            batch_op.alter_column(
                "model",
                existing_type=sa.String(length=150),
                type_=sa.String(length=100),
                existing_nullable=False,
            )
        with op.batch_alter_table("code_chunks") as batch_op:
            batch_op.alter_column(
                "embedding_model",
                existing_type=sa.String(length=150),
                type_=sa.String(length=100),
                existing_nullable=False,
            )

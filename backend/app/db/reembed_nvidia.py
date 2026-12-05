import argparse
import asyncio
import sys
from typing import Any, Dict, List, Optional

from app.ai.provider_manager import ProviderManager
from app.core.config import settings
from app.core.logging import logger
from app.db.session import async_session_maker
from app.repositories.chunk_repository import ChunkRepository
from app.services.embedding_service import EmbeddingService


async def migrate_repository_embeddings(
    repository_id: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Audits code_chunks for legacy/non-NVIDIA embeddings and safely re-embeds them
    using the configured NVIDIA embedding model without discarding metadata or IDs.
    """
    db_url = settings.effective_database_url
    if "[YOUR-PROJECT-REF]" in db_url or "[YOUR-PASSWORD]" in db_url:
        return {
            "status": "failed",
            "error": (
                "DATABASE_URL in backend/.env still contains placeholder values "
                "([YOUR-PROJECT-REF] or [YOUR-PASSWORD]). Set your real Supabase URI first."
            ),
            "repositories": [],
        }
    target_model = settings.NVIDIA_EMBEDDING_MODEL
    expected_dim = settings.NVIDIA_EMBEDDING_DIMENSION

    provider_manager = ProviderManager()
    embedding_service = EmbeddingService(provider_manager=provider_manager)
    migrated: List[Dict[str, Any]] = []

    try:
        async with async_session_maker() as session:
            chunk_repo = ChunkRepository(session)
            repo_ids = (
                [repository_id]
                if repository_id
                else await chunk_repo.list_repo_ids_needing_reembedding(
                    expected_model=target_model,
                    expected_dimension=expected_dim,
                )
            )

            if dry_run:
                plan = []
                for rid in repo_ids:
                    stale_count = await chunk_repo.count_incompatible_chunks(
                        repo_id=rid,
                        expected_model=target_model,
                        expected_dimension=expected_dim,
                    )
                    total_count = await chunk_repo.count_chunks_by_repo(rid)
                    plan.append(
                        {
                            "repository_id": rid,
                            "total_chunks": total_count,
                            "stale_chunks": stale_count,
                        }
                    )
                return {
                    "status": "dry_run",
                    "target_model": target_model,
                    "target_dimension": expected_dim,
                    "repositories": plan,
                }

            for rid in repo_ids:
                res = await embedding_service.reembed_existing_chunks(session=session, repository_id=rid)
                migrated.append(res)

        return {
            "status": "completed",
            "target_model": target_model,
            "target_dimension": expected_dim,
            "repositories": migrated,
        }
    except Exception as ex:
        logger.error("Embedding migration failed: %s", ex)
        return {
            "status": "failed",
            "error": str(ex),
            "repositories": migrated,
        }
    finally:
        await provider_manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Safely migrate RepoMind code_chunks embeddings to NVIDIA NIM")
    parser.add_argument("--repo-id", default=None, help="Optional single repository ID to re-embed")
    parser.add_argument("--dry-run", action="store_true", help="Inspect repositories needing re-embedding without writing")
    args = parser.parse_args()

    result = asyncio.run(migrate_repository_embeddings(repository_id=args.repo_id, dry_run=args.dry_run))
    print(result)
    if result.get("status") == "failed":
        sys.exit(1)

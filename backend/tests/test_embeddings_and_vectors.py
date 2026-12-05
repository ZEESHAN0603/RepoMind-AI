import json
import pytest
from unittest.mock import AsyncMock, MagicMock

from app.ai.exceptions import ContentSafetyRejectedError, ProviderServerError
from app.ai.provider_manager import ProviderManager
from app.ai.schemas import EmbeddingResult
from app.models.code_chunk import CodeChunk
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.user import User
from app.repositories.chunk_repository import ChunkRepository, cosine_similarity
from app.services.chunking_service import ChunkingService, CodeChunkData
from app.services.embedding_service import EmbeddingService


def test_cosine_similarity_math():
    """Verifies cosine similarity calculations across vectors."""
    v1 = [1.0, 0.0, 0.0]
    v2 = [1.0, 0.0, 0.0]
    v3 = [0.0, 1.0, 0.0]
    v4 = [-1.0, 0.0, 0.0]

    assert pytest.approx(cosine_similarity(v1, v2)) == 1.0
    assert pytest.approx(cosine_similarity(v1, v3)) == 0.0
    assert pytest.approx(cosine_similarity(v1, v4)) == -1.0
    assert cosine_similarity([], v1) == 0.0
    assert cosine_similarity([0.0, 0.0], [0.0, 0.0]) == 0.0


@pytest.mark.asyncio
async def test_chunk_repository_vector_search_and_isolation(db_session):
    """Verifies repository boundary isolation and mismatched-dimension exclusion during vector search."""
    user = User(email="vector_test@repomind.dev", password_hash="pw", full_name="Vector Tester")
    db_session.add(user)
    await db_session.flush()

    repo_a = Repository(
        id="repo-a",
        owner_id=user.id,
        name="RepoA",
        owner="tester",
        repository_url="https://github.com/tester/a",
    )
    repo_b = Repository(
        id="repo-b",
        owner_id=user.id,
        name="RepoB",
        owner="tester",
        repository_url="https://github.com/tester/b",
    )
    db_session.add_all([repo_a, repo_b])
    await db_session.flush()

    file_a = RepositoryFile(id="file-a", repository_id="repo-a", path="main.py", name="main.py", file_type="file")
    file_b = RepositoryFile(id="file-b", repository_id="repo-b", path="main.py", name="main.py", file_type="file")
    db_session.add_all([file_a, file_b])
    await db_session.flush()

    target_vec = [1.0, 0.5, 0.0]
    legacy_vec = [1.0, 0.5]  # Different dimension (must be skipped safely)

    chunk_repo = ChunkRepository(db_session)
    chunk_a = CodeChunk(
        id="chunk-a1",
        repository_id="repo-a",
        file_id="file-a",
        chunk_index=0,
        content="def calculate(): pass",
        start_line=1,
        end_line=5,
        token_count=10,
        embedding_json=json.dumps(target_vec),
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=3,
    )
    chunk_legacy = CodeChunk(
        id="chunk-a-legacy",
        repository_id="repo-a",
        file_id="file-a",
        chunk_index=1,
        content="def legacy(): pass",
        start_line=6,
        end_line=10,
        token_count=10,
        embedding_json=json.dumps(legacy_vec),
        embedding_model="legacy-768",
        dimension=2,
    )
    chunk_b = CodeChunk(
        id="chunk-b1",
        repository_id="repo-b",
        file_id="file-b",
        chunk_index=0,
        content="secret data in repo B",
        start_line=1,
        end_line=5,
        token_count=10,
        embedding_json=json.dumps(target_vec),
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=3,
    )
    await chunk_repo.save_chunks_batch([chunk_a, chunk_legacy, chunk_b])
    await db_session.commit()

    results = await chunk_repo.search_similar_chunks(
        repo_id="repo-a",
        query_embedding=target_vec,
        top_k=5,
        min_similarity=0.5,
        expected_model="nvidia/nemotron-3.5-embed-1b",
    )

    assert len(results) == 1
    found_chunk, score = results[0]
    assert found_chunk.id == "chunk-a1"
    assert found_chunk.repository_id == "repo-a"
    assert score >= 0.99
    assert not any(c.id == "chunk-b1" for c, _ in results)
    assert not any(c.id == "chunk-a-legacy" for c, _ in results)


@pytest.mark.asyncio
async def test_embedding_service_indexing_flow_nvidia(db_session):
    """Verifies embedding service orchestrates chunking, 2048-dim NVIDIA generation, and persistence."""
    user = User(email="embed_svc@repomind.dev", password_hash="pw", full_name="Embedder")
    db_session.add(user)
    await db_session.flush()

    repo = Repository(
        id="repo-embed",
        owner_id=user.id,
        name="RepoEmbed",
        owner="tester",
        repository_url="https://github.com/tester/embed",
    )
    db_session.add(repo)
    await db_session.flush()

    file_ent = RepositoryFile(id="f1", repository_id="repo-embed", path="auth.py", name="auth.py", file_type="file")
    db_session.add(file_ent)
    await db_session.flush()

    mock_chunker = MagicMock(spec=ChunkingService)
    mock_chunker.generate_chunks_for_repository = AsyncMock(
        return_value=[
            CodeChunkData(
                chunk_index=0,
                file_id="f1",
                file_path="auth.py",
                symbol_id=None,
                symbol_name="login",
                symbol_type="function",
                scope=None,
                chunk_type="symbol",
                content="def login(): pass",
                start_line=1,
                end_line=10,
                token_count=15,
                language="Python",
            )
        ]
    )

    mock_pm = MagicMock(spec=ProviderManager)
    mock_pm.generate_embeddings_batch = AsyncMock(
        return_value=[
            EmbeddingResult(
                embedding=[0.1] * 2048,
                provider="nvidia",
                model="nvidia/nemotron-3.5-embed-1b",
                dimension=2048,
            )
        ]
    )

    service = EmbeddingService(provider_manager=mock_pm, chunking_service=mock_chunker)
    res = await service.index_repository_embeddings(db_session, "repo-embed", user.id)

    assert res["chunks_indexed"] == 1
    assert res["dimension"] == 2048
    assert res["model"] == "nvidia/nemotron-3.5-embed-1b"
    assert mock_pm.generate_embeddings_batch.call_args.kwargs["input_type"] == "passage"

    chunk_repo = ChunkRepository(db_session)
    count = await chunk_repo.count_chunks_by_repo("repo-embed")
    assert count == 1


@pytest.mark.asyncio
async def test_safe_reembedding_preserves_chunks_on_failure_and_migrates_on_success(db_session):
    """Verifies reembed_existing_chunks preserves IDs/metadata and does not delete data on API error."""
    user = User(email="reembed@repomind.dev", password_hash="pw", full_name="Reembedder")
    db_session.add(user)
    await db_session.flush()

    repo = Repository(
        id="repo-reembed",
        owner_id=user.id,
        name="ReembedRepo",
        owner="tester",
        repository_url="https://github.com/tester/reembed",
    )
    db_session.add(repo)
    await db_session.flush()

    file_ent = RepositoryFile(id="f-re", repository_id="repo-reembed", path="app.py", name="app.py", file_type="file")
    db_session.add(file_ent)
    await db_session.flush()

    legacy_chunk = CodeChunk(
        id="chunk-keep-id",
        repository_id="repo-reembed",
        file_id="f-re",
        chunk_index=0,
        content="def serve(): return True",
        start_line=1,
        end_line=4,
        token_count=8,
        embedding_json=json.dumps([0.2] * 768),
        embedding_model="legacy-768",
        dimension=768,
        metadata_json=json.dumps({"symbol_name": "serve"}),
    )
    db_session.add(legacy_chunk)
    await db_session.commit()

    # 1. Failure during embedding must leave legacy chunk untouched
    failing_pm = MagicMock(spec=ProviderManager)
    failing_pm.generate_embeddings_batch = AsyncMock(
        side_effect=ProviderServerError("NVIDIA temporary 503", provider="nvidia", status_code=503)
    )
    failing_svc = EmbeddingService(provider_manager=failing_pm)
    with pytest.raises(ProviderServerError):
        await failing_svc.reembed_existing_chunks(db_session, "repo-reembed")

    chunk_repo = ChunkRepository(db_session)
    unchanged = (await chunk_repo.list_chunks_by_repo("repo-reembed"))[0]
    assert unchanged.id == "chunk-keep-id"
    assert unchanged.dimension == 768

    # 2. Successful re-embedding updates vector & dimension while preserving ID and metadata
    ok_pm = MagicMock(spec=ProviderManager)
    ok_pm.generate_embeddings_batch = AsyncMock(
        return_value=[
            EmbeddingResult(
                embedding=[0.25] * 2048,
                provider="nvidia",
                model="nvidia/nemotron-3.5-embed-1b",
                dimension=2048,
            )
        ]
    )
    ok_svc = EmbeddingService(provider_manager=ok_pm)
    res = await ok_svc.reembed_existing_chunks(db_session, "repo-reembed")
    assert res["chunks_reembedded"] == 1
    assert res["dimension"] == 2048

    migrated = (await chunk_repo.list_chunks_by_repo("repo-reembed"))[0]
    assert migrated.id == "chunk-keep-id"
    assert migrated.file_id == "f-re"
    assert migrated.dimension == 2048
    assert migrated.embedding_model == "nvidia/nemotron-3.5-embed-1b"
    assert json.loads(migrated.metadata_json) == {"symbol_name": "serve"}


@pytest.mark.asyncio
async def test_reembed_bisects_and_skips_content_safety_rejected_chunk(db_session):
    """Verifies HTTP 422 content-safety rejections isolate only the flagged chunk without aborting valid chunks."""
    from app.ai.exceptions import ContentSafetyRejectedError

    user = User(email="safety_reembed@repomind.dev", password_hash="pw", full_name="Safety Tester")
    db_session.add(user)
    await db_session.flush()

    repo = Repository(
        id="repo-safety",
        owner_id=user.id,
        name="SafetyRepo",
        owner="tester",
        repository_url="https://github.com/tester/safety",
    )
    db_session.add(repo)
    await db_session.flush()

    file_ent = RepositoryFile(id="f-safety", repository_id="repo-safety", path="app.py", name="app.py", file_type="file")
    db_session.add(file_ent)
    await db_session.flush()

    c_ok_1 = CodeChunk(
        id="chunk-ok-1",
        repository_id="repo-safety",
        file_id="f-safety",
        chunk_index=0,
        content="def safe_one(): return 1",
        start_line=1,
        end_line=2,
        token_count=6,
        embedding_json=json.dumps([0.1] * 768),
        embedding_model="legacy-768",
        dimension=768,
    )
    c_bad = CodeChunk(
        id="chunk-bad",
        repository_id="repo-safety",
        file_id="f-safety",
        chunk_index=1,
        content="TRIGGER_CONTENT_SAFETY",
        start_line=3,
        end_line=4,
        token_count=6,
        embedding_json=json.dumps([0.1] * 768),
        embedding_model="legacy-768",
        dimension=768,
    )
    c_ok_2 = CodeChunk(
        id="chunk-ok-2",
        repository_id="repo-safety",
        file_id="f-safety",
        chunk_index=2,
        content="def safe_two(): return 2",
        start_line=5,
        end_line=6,
        token_count=6,
        embedding_json=json.dumps([0.1] * 768),
        embedding_model="legacy-768",
        dimension=768,
    )
    db_session.add_all([c_ok_1, c_bad, c_ok_2])
    await db_session.commit()

    async def fake_batch(texts, model=None, input_type="passage"):
        if any("TRIGGER_CONTENT_SAFETY" in t for t in texts):
            raise ContentSafetyRejectedError("input rejected by content safety screening", provider="nvidia")
        return [
            EmbeddingResult(
                embedding=[0.5] * 2048,
                provider="nvidia",
                model="nvidia/nemotron-3.5-embed-1b",
                dimension=2048,
            )
            for _ in texts
        ]

    mock_pm = MagicMock(spec=ProviderManager)
    mock_pm.generate_embeddings_batch = AsyncMock(side_effect=fake_batch)

    svc = EmbeddingService(provider_manager=mock_pm)
    res = await svc.reembed_existing_chunks(db_session, "repo-safety", batch_size=16)

    assert res["chunks_reembedded"] == 2
    assert res["chunks_skipped_safety"] == 1
    assert res["dimension"] == 2048

    chunk_repo = ChunkRepository(db_session)
    remaining = await chunk_repo.list_chunks_by_repo("repo-safety")
    assert [c.id for c in remaining] == ["chunk-ok-1", "chunk-ok-2"]
    assert all(c.dimension == 2048 for c in remaining)


@pytest.mark.asyncio
async def test_reembed_isolates_and_skips_content_safety_rejected_chunk(db_session):
    """Verifies HTTP 422 content safety rejection bisects batch and skips only the flagged chunk."""
    user = User(email="safety_reembed@repomind.dev", password_hash="pw", full_name="Safety Tester")
    db_session.add(user)
    await db_session.flush()

    repo = Repository(
        id="repo-safety",
        owner_id=user.id,
        name="SafetyRepo",
        owner="tester",
        repository_url="https://github.com/tester/safety",
    )
    db_session.add(repo)
    await db_session.flush()

    file_ent = RepositoryFile(id="f-safe", repository_id="repo-safety", path="app.py", name="app.py", file_type="file")
    db_session.add(file_ent)
    await db_session.flush()

    c1 = CodeChunk(
        id="chunk-ok-1",
        repository_id="repo-safety",
        file_id="f-safe",
        chunk_index=0,
        content="def safe_one(): return 1",
        start_line=1,
        end_line=2,
        token_count=5,
        embedding_json=json.dumps([0.1] * 768),
        embedding_model="legacy-768",
        dimension=768,
    )
    c2 = CodeChunk(
        id="chunk-flagged",
        repository_id="repo-safety",
        file_id="f-safe",
        chunk_index=1,
        content="FLAGGED_SAFETY_INPUT",
        start_line=3,
        end_line=4,
        token_count=5,
        embedding_json=json.dumps([0.2] * 768),
        embedding_model="legacy-768",
        dimension=768,
    )
    c3 = CodeChunk(
        id="chunk-ok-2",
        repository_id="repo-safety",
        file_id="f-safe",
        chunk_index=2,
        content="def safe_two(): return 2",
        start_line=5,
        end_line=6,
        token_count=5,
        embedding_json=json.dumps([0.3] * 768),
        embedding_model="legacy-768",
        dimension=768,
    )
    db_session.add_all([c1, c2, c3])
    await db_session.commit()

    async def selective_embed(texts, model=None, input_type="passage"):
        if any("FLAGGED_SAFETY_INPUT" in t for t in texts):
            raise ContentSafetyRejectedError("input rejected by content safety screening", provider="nvidia")
        return [
            EmbeddingResult(
                embedding=[0.5] * 2048,
                provider="nvidia",
                model="nvidia/nemotron-3.5-embed-1b",
                dimension=2048,
            )
            for _ in texts
        ]

    pm = MagicMock(spec=ProviderManager)
    pm.generate_embeddings_batch = AsyncMock(side_effect=selective_embed)

    svc = EmbeddingService(provider_manager=pm)
    res = await svc.reembed_existing_chunks(db_session, "repo-safety", batch_size=16)

    assert res["chunks_reembedded"] == 2
    assert res["chunks_skipped_safety"] == 1
    assert res["dimension"] == 2048

    chunk_repo = ChunkRepository(db_session)
    remaining = await chunk_repo.list_chunks_by_repo("repo-safety")
    assert [c.id for c in remaining] == ["chunk-ok-1", "chunk-ok-2"]
    assert all(c.dimension == 2048 for c in remaining)

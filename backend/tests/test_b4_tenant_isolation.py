import json
from unittest.mock import AsyncMock
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.schemas import EmbeddingResult
from app.core.security import create_access_token, hash_password
from app.models.code_chunk import CodeChunk
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_update_run import RepositoryUpdateRun
from app.models.repository_version import RepositoryVersion
from app.models.user import User
from app.models.version_file_change import VersionFileChange
from app.models.version_impact_record import VersionImpactRecord
from app.models.version_symbol_change import VersionSymbolChange


async def _create_user_and_headers(
    db_session: AsyncSession,
    email: str,
    full_name: str,
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        password_hash=hash_password("StrongPass123!"),
        full_name=full_name,
    )
    db_session.add(user)
    await db_session.flush()
    token = create_access_token(user.id)
    return user, {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_embedding_indexing_idor_blocked_and_victim_chunks_preserved(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    """User A cannot index embeddings for User B's repo, and User B's CodeChunk records remain intact."""
    _, headers_a = await _create_user_and_headers(db_session, "attacker_b4@repomind.ai", "User A")
    user_b, headers_b = await _create_user_and_headers(db_session, "victim_b4@repomind.ai", "User B")

    repo_b = Repository(
        owner_id=user_b.id,
        name="VictimRepo",
        owner="victim",
        repository_url="https://github.com/victim/repo",
        status="completed",
    )
    db_session.add(repo_b)
    await db_session.flush()

    file_b = RepositoryFile(
        repository_id=repo_b.id,
        path="app/secret.py",
        name="secret.py",
        file_type="file",
        language="python",
    )
    db_session.add(file_b)
    await db_session.flush()

    victim_chunk = CodeChunk(
        repository_id=repo_b.id,
        file_id=file_b.id,
        chunk_index=0,
        chunk_type="file_section",
        content="def victim_secret_logic():\n    return 42\n",
        start_line=1,
        end_line=2,
        token_count=10,
        embedding_json=json.dumps([0.1, 0.2, 0.3]),
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=3,
        metadata_json="{}",
    )
    db_session.add(victim_chunk)
    await db_session.commit()

    # Spy on chunking_service to ensure no processing runs before ownership check
    import app.api.v1.endpoints.chat as chat_endpoint_module

    generate_spy = AsyncMock(return_value=[])
    monkeypatch.setattr(
        chat_endpoint_module.embedding_service.chunking_service,
        "generate_chunks_for_repository",
        generate_spy,
    )

    # User A attempts to trigger embedding indexing on User B's repository
    res = await client.post(
        f"/api/v1/repositories/{repo_b.id}/index-embeddings",
        headers=headers_a,
    )
    assert res.status_code == 403
    assert generate_spy.await_count == 0

    # Verify User B's CodeChunk record still exists untouched
    db_res = await db_session.execute(
        select(CodeChunk).where(CodeChunk.repository_id == repo_b.id)
    )
    chunks_after = list(db_res.scalars().all())
    assert len(chunks_after) == 1
    assert chunks_after[0].id == victim_chunk.id
    assert chunks_after[0].content == "def victim_secret_logic():\n    return 42\n"

    # Verify authorized owner (User B) can still use the endpoint
    from app.services.chunking_service import CodeChunkData

    monkeypatch.setattr(
        chat_endpoint_module.embedding_service.chunking_service,
        "generate_chunks_for_repository",
        AsyncMock(
            return_value=[
                CodeChunkData(
                    chunk_index=0,
                    file_id=file_b.id,
                    file_path="app/secret.py",
                    symbol_id=None,
                    symbol_name=None,
                    symbol_type=None,
                    scope=None,
                    chunk_type="file_section",
                    content="def victim_secret_logic():\n    return 42\n",
                    start_line=1,
                    end_line=2,
                    token_count=10,
                    language="python",
                    metadata={},
                )
            ]
        ),
    )
    monkeypatch.setattr(
        chat_endpoint_module.embedding_service.provider_manager,
        "generate_embeddings_batch",
        AsyncMock(
            return_value=[
                EmbeddingResult(
                    embedding=[0.5, 0.5, 0.5],
                    model="nvidia/nemotron-3.5-embed-1b",
                    dimension=3,
                    provider="nvidia",
                )
            ]
        ),
    )

    owner_res = await client.post(
        f"/api/v1/repositories/{repo_b.id}/index-embeddings",
        headers=headers_b,
    )
    assert owner_res.status_code == 200
    assert owner_res.json()["chunks_indexed"] == 1


@pytest.mark.asyncio
async def test_updates_subresource_idor_and_mismatched_run_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
):
    """User A cannot read User B's update files/symbols/impact via own repo or victim repo; owners succeed."""
    user_a, headers_a = await _create_user_and_headers(db_session, "usera_upd@repomind.ai", "User A")
    user_b, headers_b = await _create_user_and_headers(db_session, "userb_upd@repomind.ai", "User B")

    repo_a = Repository(
        owner_id=user_a.id,
        name="RepoA",
        owner="usera",
        repository_url="https://github.com/usera/repoa",
        status="completed",
    )
    repo_b = Repository(
        owner_id=user_b.id,
        name="RepoB",
        owner="userb",
        repository_url="https://github.com/userb/repob",
        status="completed",
    )
    db_session.add_all([repo_a, repo_b])
    await db_session.flush()

    ver_a = RepositoryVersion(
        repository_id=repo_a.id,
        version_tag="v1.0.0",
        commit_sha="1111111111111111111111111111111111111111",
    )
    ver_b = RepositoryVersion(
        repository_id=repo_b.id,
        version_tag="v1.0.0",
        commit_sha="2222222222222222222222222222222222222222",
    )
    db_session.add_all([ver_a, ver_b])
    await db_session.flush()

    run_a = RepositoryUpdateRun(
        repository_id=repo_a.id,
        target_version_id=ver_a.id,
        status="completed",
        total_files_changed=1,
        total_symbols_changed=1,
    )
    run_b = RepositoryUpdateRun(
        repository_id=repo_b.id,
        target_version_id=ver_b.id,
        status="completed",
        total_files_changed=1,
        total_symbols_changed=1,
    )
    db_session.add_all([run_a, run_b])
    await db_session.flush()

    fc_a = VersionFileChange(
        update_run_id=run_a.id,
        path="a_file.py",
        change_type="modified",
        file_category="source",
    )
    fc_b = VersionFileChange(
        update_run_id=run_b.id,
        path="b_secret_file.py",
        change_type="modified",
        file_category="source",
    )
    db_session.add_all([fc_a, fc_b])
    await db_session.flush()

    sc_a = VersionSymbolChange(
        update_run_id=run_a.id,
        file_change_id=fc_a.id,
        symbol_name="func_a",
        symbol_type="function",
        change_type="modified",
        evidence_json="{}",
    )
    sc_b = VersionSymbolChange(
        update_run_id=run_b.id,
        file_change_id=fc_b.id,
        symbol_name="secret_func_b",
        symbol_type="function",
        change_type="modified",
        evidence_json="{}",
    )
    db_session.add_all([sc_a, sc_b])

    imp_a = VersionImpactRecord(
        update_run_id=run_a.id,
        affected_type="file",
        affected_identifier="a_file.py",
        affected_path="a_file.py",
        impact_level="directly_changed",
        evidence_reason="Modified directly",
        depth=0,
    )
    imp_b = VersionImpactRecord(
        update_run_id=run_b.id,
        affected_type="file",
        affected_identifier="b_secret_file.py",
        affected_path="b_secret_file.py",
        impact_level="directly_changed",
        evidence_reason="Modified directly",
        depth=0,
    )
    db_session.add_all([imp_a, imp_b])
    await db_session.commit()

    # 1. Mismatched repository_id (User A's repo) + User B's update_run_id -> 404
    for subresource in ("files", "symbols", "impact"):
        res = await client.get(
            f"/api/v1/repositories/{repo_a.id}/updates/{run_b.id}/{subresource}",
            headers=headers_a,
        )
        assert res.status_code == 404, f"Expected 404 for mismatched {subresource}, got {res.status_code}"

    # 2. Cross-tenant access to User B's repository + User B's update_run_id -> 403
    for subresource in ("files", "symbols", "impact"):
        res = await client.get(
            f"/api/v1/repositories/{repo_b.id}/updates/{run_b.id}/{subresource}",
            headers=headers_a,
        )
        assert res.status_code == 403, f"Expected 403 for cross-tenant {subresource}, got {res.status_code}"

    # 3. Nonexistent update_run_id on User A's repo -> 404
    for subresource in ("files", "symbols", "impact"):
        res = await client.get(
            f"/api/v1/repositories/{repo_a.id}/updates/nonexistent-run-id/{subresource}",
            headers=headers_a,
        )
        assert res.status_code == 404

    # 4. Authorized owner (User B) can access their own update subresources -> 200
    files_b = await client.get(
        f"/api/v1/repositories/{repo_b.id}/updates/{run_b.id}/files",
        headers=headers_b,
    )
    assert files_b.status_code == 200
    assert [f["path"] for f in files_b.json()] == ["b_secret_file.py"]

    symbols_b = await client.get(
        f"/api/v1/repositories/{repo_b.id}/updates/{run_b.id}/symbols",
        headers=headers_b,
    )
    assert symbols_b.status_code == 200
    assert [s["symbol_name"] for s in symbols_b.json()] == ["secret_func_b"]

    impact_b = await client.get(
        f"/api/v1/repositories/{repo_b.id}/updates/{run_b.id}/impact",
        headers=headers_b,
    )
    assert impact_b.status_code == 200
    assert [r["affected_identifier"] for r in impact_b.json()] == ["b_secret_file.py"]

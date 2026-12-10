import json
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from app.models.api_route_endpoint import ApiRouteEndpoint
from app.models.architecture_snapshot import ArchitectureSnapshot
from app.models.code_import_export import CodeImportExport
from app.models.code_symbol import CodeSymbol
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.repositories.architecture_repository import ArchitectureRepository
from app.services.architecture_graph_builder import ArchitectureGraphBuilder
from app.services.architecture_service import ArchitectureService
from app.services.static_analysis_service import StaticAnalysisService
from tests.conftest import TestingSessionLocal


def test_architecture_graph_uniqueness_no_dangling_edges_and_all_views():
    """Graph builder produces unique node/edge IDs, zero dangling/self-loop edges, and all canonical views."""
    f_fe = RepositoryFile(
        id="f-fe",
        repository_id="arch-r1",
        path="src/pages/UsersPage.tsx",
        name="UsersPage.tsx",
        file_type="file",
        language="typescript",
        size_bytes=200,
    )
    f_fe_dup = RepositoryFile(
        id="f-fe-dup",
        repository_id="arch-r1",
        path="src\\pages\\UsersPage.tsx",
        name="UsersPage.tsx",
        file_type="file",
        language="typescript",
        size_bytes=200,
    )
    f_api = RepositoryFile(
        id="f-api",
        repository_id="arch-r1",
        path="backend/app/api/users.py",
        name="users.py",
        file_type="file",
        language="python",
        size_bytes=300,
    )
    f_db = RepositoryFile(
        id="f-db",
        repository_id="arch-r1",
        path="backend/app/models/user.py",
        name="user.py",
        file_type="file",
        language="python",
        size_bytes=250,
    )

    sym_db = CodeSymbol(
        id="s-db",
        repository_id="arch-r1",
        file_id="f-db",
        name="User",
        symbol_type="class",
        signature="class User:",
        start_line=1,
        end_line=20,
        is_exported=True,
    )
    ep_users = ApiRouteEndpoint(
        id="ep-1",
        repository_id="arch-r1",
        file_id="f-api",
        http_method="GET",
        path="/api/v1/users",
        handler_name="list_users",
        framework="fastapi",
        start_line=10,
    )
    imp_api_to_db = CodeImportExport(
        id="imp-1",
        repository_id="arch-r1",
        file_id="f-api",
        statement_type="import",
        source_module="backend.app.models.user",
        symbol_name="User",
        line_number=1,
    )

    builder = ArchitectureGraphBuilder(
        repository_id="arch-r1",
        files=[f_fe, f_fe_dup, f_api, f_db],
        symbols=[sym_db],
        imports_exports=[imp_api_to_db],
        endpoints=[ep_users],
    )
    graph = builder.build_graph()

    # Serializable JSON
    serialized = json.dumps(graph)
    assert '"repositoryId": "arch-r1"' in serialized

    # Unique node IDs and edge IDs, zero dangling/self-loop edges
    node_ids = [n["id"] for n in graph["nodes"]]
    assert len(node_ids) == len(set(node_ids))
    assert len(node_ids) == 3  # deduplicated f_fe / f_fe_dup

    node_id_set = set(node_ids)
    edge_ids = [e["id"] for e in graph["edges"]]
    assert len(edge_ids) == len(set(edge_ids))
    for edge in graph["edges"]:
        assert edge["source"] in node_id_set
        assert edge["target"] in node_id_set
        assert edge["source"] != edge["target"]

    # All 5 UI views + modules slice are valid and free of dangling edges
    for vm in ("system", "frontend", "backend", "api", "database"):
        assert vm in graph["views"]
        v_slice = graph["views"][vm]
        v_node_ids = {n["id"] for n in v_slice["nodes"]}
        for edge in v_slice["edges"]:
            assert edge["source"] in v_node_ids
            assert edge["target"] in v_node_ids


@pytest.mark.asyncio
async def test_architecture_cache_invalidation_on_reanalysis_and_empty_repo(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Cached ArchitectureSnapshot is invalidated on reanalysis and when files are removed."""
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Arch User", "email": "p4_arch@repomind.ai", "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "p4_arch@repomind.ai", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    user_id = (await client.get("/api/v1/users/me", headers=headers)).json()["id"]

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="p4-arch-repo",
            owner_id=user_id,
            name="arch-repo",
            owner="arch",
            repository_url="https://github.com/arch/repo",
            source_type="github_public",
            status="completed",
        )
        f1 = RepositoryFile(
            id="p4-f1",
            repository_id=repo.id,
            path="backend/app/main.py",
            name="main.py",
            file_type="file",
            language="python",
            size_bytes=100,
        )
        session.add_all([repo, f1])
        await session.commit()

    # 1. Build and cache initial graph via API
    g1 = await client.get(f"/api/v1/repositories/{repo.id}/architecture/graph", headers=headers)
    assert g1.status_code == 200
    assert len(g1.json()["nodes"]) == 1

    async with TestingSessionLocal() as session:
        snap = await ArchitectureRepository(session).get_snapshot_by_repo(repo.id)
        assert snap is not None

        # 2. Run StaticAnalysisService.analyze_repository -> must invalidate ArchitectureSnapshot
        monkeypatch.setattr(
            "app.services.static_analysis_service.WorkspaceService.get_repository_workspace_path",
            lambda self, uid, rid: None,
        )
        svc = StaticAnalysisService()
        # Add a second file before reanalysis
        session.add(
            RepositoryFile(
                id="p4-f2",
                repository_id=repo.id,
                path="src/App.tsx",
                name="App.tsx",
                file_type="file",
                language="typescript",
                size_bytes=100,
            )
        )
        await session.commit()

        # Simulate reanalysis completing (bypassing disk read by mocking workspace path check)
        monkeypatch.setattr(
            svc,
            "_parse_single_file",
            AsyncMock(return_value=([], [], [], "parsed")),
            raising=False,
        )
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            monkeypatch.setattr(
                svc.workspace_service,
                "get_repository_workspace_path",
                lambda uid, rid: Path(tmpdir),
            )
            await svc.analyze_repository(session=session, repository_id=repo.id, user_id=user_id)

        snap_after_reanalysis = await ArchitectureRepository(session).get_snapshot_by_repo(repo.id)
        assert snap_after_reanalysis is None

    # 3. Fetching graph again rebuilds with both files
    g2 = await client.get(f"/api/v1/repositories/{repo.id}/architecture/graph", headers=headers)
    assert g2.status_code == 200
    assert len(g2.json()["nodes"]) == 2

    # 4. Clearing files and calling get_or_build_graph clears stale snapshot
    async with TestingSessionLocal() as session:
        await session.execute(
            RepositoryFile.__table__.delete().where(RepositoryFile.repository_id == repo.id)
        )
        await session.commit()
        empty_graph = await ArchitectureService().get_or_build_graph(
            session, repo.id, force_refresh=True
        )
        assert empty_graph["nodes"] == []
        assert await ArchitectureRepository(session).get_snapshot_by_repo(repo.id) is None

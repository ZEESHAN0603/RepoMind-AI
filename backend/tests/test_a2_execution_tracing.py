from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict

import pytest
from httpx import AsyncClient

from app.api.v1.endpoints import code_intelligence as code_intelligence_ep
from app.api.v1.endpoints import execution as execution_ep
from app.core.config import settings
from app.models.code_call import CodeCall
from app.models.code_symbol import CodeSymbol
from app.models.execution_entry_point import ExecutionEntryPoint
from app.models.execution_snapshot import ExecutionSnapshot
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.services.execution_graph_builder import ExecutionFlowGraphBuilder
from app.services.workspace_service import WorkspaceService
from tests.conftest import TestingSessionLocal


async def _register_and_login(
    client: AsyncClient, email: str, name: str
) -> tuple[str, Dict[str, str]]:
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": name, "email": email, "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    me = await client.get("/api/v1/users/me", headers=headers)
    return me.json()["id"], headers


@pytest.mark.asyncio
async def test_a2_call_graph_patterns_cycles_limits_and_missing_sources(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    - Same-file calls, cross-file calls, multiple callers and callees
    - Recursive calls (self-recursion) and circular call chains (A -> B -> A)
    - Unresolved & external calls
    - Isolated symbols
    - Missing source locations
    - Graph depth and node limits with truncation flags
    """
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    ws = WorkspaceService()
    monkeypatch.setattr(code_intelligence_ep.static_analysis_service, "workspace_service", ws)
    monkeypatch.setattr(execution_ep.execution_service, "workspace_service", ws)

    owner_id, headers = await _register_and_login(
        client, "a2_graph@repomind.ai", "A2 Graph Owner"
    )
    _, other_headers = await _register_and_login(
        client, "a2_other@repomind.ai", "A2 Other User"
    )

    ws_dir = ws.get_repository_workspace_path(owner_id, "a2-repo-1")
    (ws_dir / "app").mkdir(parents=True, exist_ok=True)
    (ws_dir / "app" / "main.py").write_text(
        "import json\n"
        "from app.worker import step_a, helper_shared\n\n"
        "def main(payload):\n"
        "    same_file_helper(payload)\n"
        "    step_a(payload)\n"
        "    helper_shared(payload)\n"
        "    json.dumps(payload)\n"
        "    unknown_dynamic_cb(payload)\n\n"
        "def same_file_helper(x):\n"
        "    return helper_shared(x)\n\n"
        "def isolated_fn():\n"
        "    return 42\n",
        encoding="utf-8",
    )
    (ws_dir / "app" / "worker.py").write_text(
        "def step_a(n):\n"
        "    if n <= 0:\n"
        "        return 0\n"
        "    step_b(n - 1)\n"
        "    return step_a(n - 1)\n\n"
        "def step_b(n):\n"
        "    return step_a(n)\n\n"
        "def helper_shared(v):\n"
        "    return v\n",
        encoding="utf-8",
    )

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="a2-repo-1",
            owner_id=owner_id,
            name="A2Repo",
            owner="a2",
            repository_url="https://github.com/a2/repo",
            source_type="zip_upload",
            default_branch="main",
            current_commit_sha="sha-v1",
            visibility="private",
            status="completed",
        )
        session.add(repo)
        await session.commit()

    # Seed files in DB (including a symbol with missing file_id / missing file on disk)
    async with TestingSessionLocal() as session:
        f_main = RepositoryFile(
            id="f-main",
            repository_id="a2-repo-1",
            path="app/main.py",
            name="main.py",
            extension=".py",
            file_type="file",
            size_bytes=200,
            is_binary=False,
            language="Python",
        )
        f_worker = RepositoryFile(
            id="f-worker",
            repository_id="a2-repo-1",
            path="app/worker.py",
            name="worker.py",
            extension=".py",
            file_type="file",
            size_bytes=200,
            is_binary=False,
            language="Python",
        )
        session.add_all([f_main, f_worker])
        await session.commit()

    # Run static analysis + execution analysis
    ci_res = await client.post("/api/v1/repositories/a2-repo-1/analyze", headers=headers)
    assert ci_res.status_code == 200

    exec_res = await client.post(
        "/api/v1/repositories/a2-repo-1/execution/analyze", headers=headers
    )
    assert exec_res.status_code == 200

    ws_res = await client.get(
        "/api/v1/repositories/a2-repo-1/execution/workspace", headers=headers
    )
    assert ws_res.status_code == 200
    ws_data = ws_res.json()

    fn_by_name = {f["name"]: f for f in ws_data["functions"]}
    assert "main" in fn_by_name
    assert "same_file_helper" in fn_by_name
    assert "step_a" in fn_by_name
    assert "step_b" in fn_by_name
    assert "helper_shared" in fn_by_name
    assert "isolated_fn" in fn_by_name

    # Isolated symbol has 0 callers and 0 callees
    assert fn_by_name["isolated_fn"]["callers"] == []
    assert fn_by_name["isolated_fn"]["callees"] == []

    # Multiple callers for helper_shared (main and same_file_helper)
    assert len(fn_by_name["helper_shared"]["callers"]) >= 2

    # Multiple callees for main (same_file_helper, step_a, helper_shared, json.dumps, unknown_dynamic_cb)
    assert len(fn_by_name["main"]["callees"]) >= 4

    # Trace includes cross-file steps with filePath and lineNumber preserved by schema
    assert len(ws_data["traces"]) >= 1
    trace = ws_data["traces"][0]
    steps = trace["flow"]["steps"]
    assert any(s["filePath"] == "app/worker.py" and s["lineNumber"] > 0 for s in steps)

    # Unresolved & external nodes are present in trace
    node_statuses = {n["status"] for n in trace["nodes"]}
    node_types = {n["nodeType"] for n in trace["nodes"]}
    assert "unresolved" in node_statuses
    assert "external" in node_types

    # Recursive & circular edges exist without infinite loop
    step_a_id = fn_by_name["step_a"]["id"]
    step_b_id = fn_by_name["step_b"]["id"]
    assert any(
        e["source"] == step_a_id and e["target"] == step_a_id for e in trace["edges"]
    )
    assert any(
        e["source"] == step_b_id and e["target"] == step_a_id for e in trace["edges"]
    )

    # Tenant isolation on all execution endpoints
    for endpoint in (
        "/api/v1/repositories/a2-repo-1/execution/workspace",
        "/api/v1/repositories/a2-repo-1/execution/entry-points",
        f"/api/v1/repositories/a2-repo-1/execution/nodes/{step_a_id}/calls",
        f"/api/v1/repositories/a2-repo-1/execution/trace-path?source_symbol_id={fn_by_name['main']['id']}&target_symbol_id={step_b_id}",
    ):
        forb = await client.get(endpoint, headers=other_headers)
        assert forb.status_code == 403

    # Depth/node limits & missing source location unit verification via ExecutionFlowGraphBuilder
    f_missing = RepositoryFile(
        id="f-missing",
        repository_id="a2-repo-1",
        path="unknown",
        name="unknown",
        extension="",
        file_type="file",
        size_bytes=0,
        is_binary=False,
    )
    chain_syms = [
        CodeSymbol(
            id=f"sym-{i}",
            repository_id="a2-repo-1",
            file_id="f-missing" if i == 0 else "f-main",
            name=f"fn_{i}",
            symbol_type="function",
            start_line=i + 1,
            end_line=i + 2,
            signature=f"def fn_{i}()",
        )
        for i in range(60)
    ]
    fanout_calls = [
        CodeCall(
            id=f"call-fan-{i}",
            repository_id="a2-repo-1",
            caller_symbol_id="sym-0",
            callee_symbol_id=f"sym-{i}",
            caller_name="fn_0",
            callee_name=f"fn_{i}",
            caller_file_path="unknown",
            callee_file_path="app/main.py",
            line_number=i + 1,
            call_type="function_call",
            resolution_status="resolved_internal",
            confidence="verified",
        )
        for i in range(1, 60)
    ]
    ep_root = ExecutionEntryPoint(
        id="ep-limit",
        repository_id="a2-repo-1",
        symbol_id="sym-0",
        file_path="unknown",
        entry_type="function",
        display_name="fn_0",
        symbol_name="fn_0",
        line_number=1,
        confidence="verified",
        description="Limit test root",
    )
    builder = ExecutionFlowGraphBuilder(
        repository_id="a2-repo-1",
        repository_name="A2Repo",
        files=[f_missing, f_main],
        symbols=chain_syms,
        endpoints=[],
        calls=fanout_calls,
        entry_points=[ep_root],
        workspace_path=None,
    )
    bounded_ws = builder.build_workspace()
    assert bounded_ws["isTruncated"] is True
    assert len(bounded_ws["traces"][0]["nodes"]) <= ExecutionFlowGraphBuilder.MAX_NODES_PER_TRACE
    assert bounded_ws["traces"][0]["isTruncated"] is True


@pytest.mark.asyncio
async def test_a2_stale_cache_invalidation_and_historical_snapshot_consistency(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    ws = WorkspaceService()
    monkeypatch.setattr(code_intelligence_ep.static_analysis_service, "workspace_service", ws)
    monkeypatch.setattr(execution_ep.execution_service, "workspace_service", ws)

    owner_id, headers = await _register_and_login(
        client, "a2_stale@repomind.ai", "A2 Stale Owner"
    )

    ws_dir = ws.get_repository_workspace_path(owner_id, "a2-repo-stale")
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "app.py").write_text(
        "def run_v1():\n    return helper_v1()\n\ndef helper_v1():\n    return 1\n",
        encoding="utf-8",
    )

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="a2-repo-stale",
            owner_id=owner_id,
            name="A2StaleRepo",
            owner="a2",
            repository_url="https://github.com/a2/stale",
            source_type="zip_upload",
            default_branch="main",
            current_commit_sha="commit-1",
            visibility="private",
            status="completed",
        )
        f_app = RepositoryFile(
            id="f-stale-app",
            repository_id=repo.id,
            path="app.py",
            name="app.py",
            extension=".py",
            file_type="file",
            size_bytes=80,
            is_binary=False,
            language="Python",
        )
        hist_snap = RepositorySnapshot(
            id="snap-hist-a2",
            repository_id=repo.id,
            owner_id=owner_id,
            commit_sha="commit-0",
            snapshot_tag="v0",
            storage_provider="b2",
            object_key=f"repomind/snapshots/{owner_id}/{repo.id}/v0.zip",
            status="completed",
            completed_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        repo.active_snapshot_id = hist_snap.id
        session.add_all([repo, f_app, hist_snap])
        await session.commit()

    await client.post("/api/v1/repositories/a2-repo-stale/analyze", headers=headers)
    ws_v1 = await client.get(
        "/api/v1/repositories/a2-repo-stale/execution/workspace", headers=headers
    )
    assert ws_v1.status_code == 200
    assert ws_v1.json()["commitSha"] == "commit-1"
    # Even when a historical snapshot preview is active, execution workspace stays scoped to latest
    assert ws_v1.json()["snapshotContext"] == "latest"
    assert any(f["name"] == "run_v1" for f in ws_v1.json()["functions"])

    # Simulate repository update on disk + static reanalysis
    (ws_dir / "app.py").write_text(
        "def run_v2():\n    return helper_v2()\n\ndef helper_v2():\n    return 2\n",
        encoding="utf-8",
    )
    async with TestingSessionLocal() as session:
        repo = await session.get(Repository, "a2-repo-stale")
        repo.current_commit_sha = "commit-2"
        await session.commit()

    # Re-running static analysis invalidates the stale ExecutionSnapshot
    await client.post("/api/v1/repositories/a2-repo-stale/analyze", headers=headers)
    async with TestingSessionLocal() as session:
        from sqlalchemy import select

        snap_after = (
            await session.execute(
                select(ExecutionSnapshot).where(
                    ExecutionSnapshot.repository_id == "a2-repo-stale"
                )
            )
        ).scalar_one_or_none()
        assert snap_after is None

    # Fetching execution workspace rebuilds fresh v2 graph automatically
    ws_v2 = await client.get(
        "/api/v1/repositories/a2-repo-stale/execution/workspace", headers=headers
    )
    assert ws_v2.status_code == 200
    assert ws_v2.json()["commitSha"] == "commit-2"
    fn_names_v2 = {f["name"] for f in ws_v2.json()["functions"]}
    assert "run_v2" in fn_names_v2
    assert "run_v1" not in fn_names_v2

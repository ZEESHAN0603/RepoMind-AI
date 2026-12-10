from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.repositories.architecture_repository import ArchitectureRepository
from app.repositories.documentation_repository import DocumentationRepository
from app.services.static_analysis_service import StaticAnalysisService
from tests.conftest import TestingSessionLocal


@pytest.mark.asyncio
async def test_auth_profile_update_refresh_and_logout_lifecycle(client: AsyncClient):
    """Verifies register, login, /auth/me, profile update without re-login, token refresh, and logout."""
    reg = await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Phase8 User", "email": "p8_auth@repomind.ai", "password": "Password123!"},
    )
    assert reg.status_code == 201

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "p8_auth@repomind.ai", "password": "Password123!"},
    )
    assert login.status_code == 200
    tokens = login.json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    me1 = await client.get("/api/v1/auth/me", headers=headers)
    assert me1.status_code == 200
    assert me1.json()["full_name"] == "Phase8 User"

    # Profile update reflects immediately in /auth/me and /users/me without re-login
    upd = await client.patch(
        "/api/v1/users/me",
        headers=headers,
        json={"full_name": "Phase8 Updated"},
    )
    assert upd.status_code == 200
    me2 = await client.get("/api/v1/auth/me", headers=headers)
    assert me2.status_code == 200
    assert me2.json()["full_name"] == "Phase8 Updated"

    # Refresh rotates tokens
    ref = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert ref.status_code == 200
    new_tokens = ref.json()
    assert new_tokens["access_token"]
    assert new_tokens["refresh_token"]

    # Logout revokes refresh token
    out = await client.post("/api/v1/auth/logout", json={"refresh_token": new_tokens["refresh_token"]})
    assert out.status_code == 200

    ref_after_logout = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": new_tokens["refresh_token"]}
    )
    assert ref_after_logout.status_code == 401


@pytest.mark.asyncio
async def test_cross_phase_tenant_isolation_and_e2e_pipeline(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    End-to-end integration across tenant isolation, ZIP vs GitHub distinction,
    Architecture, Dependencies, Documentation, staleness on reanalysis, and deletion.
    """
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Tenant A", "email": "p8_a@repomind.ai", "password": "Password123!"},
    )
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Tenant B", "email": "p8_b@repomind.ai", "password": "Password123!"},
    )
    tok_a = (
        await client.post("/api/v1/auth/login", json={"email": "p8_a@repomind.ai", "password": "Password123!"})
    ).json()["access_token"]
    tok_b = (
        await client.post("/api/v1/auth/login", json={"email": "p8_b@repomind.ai", "password": "Password123!"})
    ).json()["access_token"]
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}
    user_a = (await client.get("/api/v1/users/me", headers=h_a)).json()["id"]

    # Create workspace files on disk for static analysis
    ws_dir = tmp_path / "p8-ws"
    (ws_dir / "src").mkdir(parents=True)
    (ws_dir / "src" / "App.tsx").write_text(
        "import { helper } from './utils';\nexport function App() { return helper(); }\n",
        encoding="utf-8",
    )
    (ws_dir / "src" / "utils.ts").write_text(
        "export function helper(): string { return 'ok'; }\n",
        encoding="utf-8",
    )

    async with TestingSessionLocal() as session:
        zip_repo = Repository(
            id="p8-zip-repo",
            owner_id=user_a,
            name="zip-proj",
            owner="tenanta",
            repository_url="upload://zip-proj.zip",
            source_type="zip_upload",
            status="completed",
        )
        gh_repo = Repository(
            id="p8-gh-repo",
            owner_id=user_a,
            name="gh-proj",
            owner="tenanta",
            repository_url="https://github.com/tenanta/gh-proj",
            source_type="github_public",
            current_commit_sha="abcdef1234567890abcdef1234567890abcdef12",
            status="completed",
        )
        f1 = RepositoryFile(
            id="p8-f1",
            repository_id=zip_repo.id,
            path="src/App.tsx",
            name="App.tsx",
            file_type="file",
            language="TypeScript",
            size_bytes=80,
        )
        f2 = RepositoryFile(
            id="p8-f2",
            repository_id=zip_repo.id,
            path="src/utils.ts",
            name="utils.ts",
            file_type="file",
            language="TypeScript",
            size_bytes=55,
        )
        session.add_all([zip_repo, gh_repo, f1, f2])
        await session.commit()

    # 1. Verify ZIP vs GitHub distinction
    r_zip = await client.get(f"/api/v1/repositories/{zip_repo.id}", headers=h_a)
    r_gh = await client.get(f"/api/v1/repositories/{gh_repo.id}", headers=h_a)
    assert r_zip.status_code == 200 and r_zip.json()["source_type"] == "zip_upload"
    assert r_gh.status_code == 200 and r_gh.json()["source_type"] == "github_public"
    assert r_gh.json()["current_commit_sha"] == "abcdef1234567890abcdef1234567890abcdef12"

    # 2. Tenant B is blocked across all endpoints
    for method, path in (
        ("GET", f"/api/v1/repositories/{zip_repo.id}"),
        ("GET", f"/api/v1/repositories/{zip_repo.id}/files"),
        ("GET", f"/api/v1/repositories/{zip_repo.id}/snapshots"),
        ("GET", f"/api/v1/repositories/{zip_repo.id}/architecture/graph"),
        ("GET", f"/api/v1/repositories/{zip_repo.id}/dependencies/graph"),
        ("GET", f"/api/v1/repositories/{zip_repo.id}/documentation"),
        ("GET", f"/api/v1/repositories/{zip_repo.id}/conversations"),
        ("DELETE", f"/api/v1/repositories/{zip_repo.id}"),
    ):
        res = await client.request(method, path, headers=h_b)
        assert res.status_code == 403, f"Expected 403 for {method} {path}, got {res.status_code}"

    # 3. Analyze -> Architecture -> Dependencies -> Documentation
    monkeypatch.setattr(
        "app.api.v1.endpoints.code_intelligence.static_analysis_service.workspace_service.get_repository_workspace_path",
        lambda uid, rid: ws_dir,
    )
    an_res = await client.post(f"/api/v1/repositories/{zip_repo.id}/analyze", headers=h_a)
    assert an_res.status_code == 200
    assert an_res.json()["files_analyzed"] == 2

    arch_res = await client.get(f"/api/v1/repositories/{zip_repo.id}/architecture/graph", headers=h_a)
    assert arch_res.status_code == 200
    arch_data = arch_res.json()
    assert len(arch_data["nodes"]) == 2
    for vm in ("system", "frontend", "backend", "api", "database"):
        assert vm in arch_data["views"]

    dep_res = await client.get(f"/api/v1/repositories/{zip_repo.id}/dependencies/graph", headers=h_a)
    assert dep_res.status_code == 200
    assert dep_res.json()["totalModules"] == 2

    doc_res = await client.post(
        f"/api/v1/repositories/{zip_repo.id}/documentation/generate",
        headers=h_a,
        json={"doc_types": ["readme"], "force_refresh": True},
    )
    assert doc_res.status_code == 200
    readme_detail = await client.get(f"/api/v1/repositories/{zip_repo.id}/documentation/readme", headers=h_a)
    assert readme_detail.status_code == 200
    assert "TypeScript" in readme_detail.json()["content"]

    # 4. Reanalysis invalidates architecture snapshot and marks documentation stale
    an_res2 = await client.post(f"/api/v1/repositories/{zip_repo.id}/analyze", headers=h_a)
    assert an_res2.status_code == 200

    async with TestingSessionLocal() as session:
        assert await ArchitectureRepository(session).get_snapshot_by_repo(zip_repo.id) is None
        doc = await DocumentationRepository(session).get_document_by_type(zip_repo.id, "readme")
        assert doc is not None and doc.status == "stale"

    # 5. Repository deletion succeeds for owner and returns 404 afterward
    del_res = await client.delete(f"/api/v1/repositories/{zip_repo.id}", headers=h_a)
    assert del_res.status_code in (200, 204)
    assert (await client.get(f"/api/v1/repositories/{zip_repo.id}", headers=h_a)).status_code == 404

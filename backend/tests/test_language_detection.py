from typing import Dict, List

import pytest
from httpx import AsyncClient

from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_language import RepositoryLanguage
from app.services.detection_service import TechnologyDetectionService
from app.services.github_service import GitHubService
from tests.conftest import TestingSessionLocal


def _make_file(repo_id: str, path: str, language: str | None, size_bytes: int, is_binary: bool = False) -> RepositoryFile:
    name = path.split("/")[-1]
    ext = "." + name.split(".")[-1] if "." in name else ""
    return RepositoryFile(
        repository_id=repo_id,
        path=path,
        name=name,
        extension=ext,
        file_type="file",
        size_bytes=size_bytes,
        is_binary=is_binary,
        language=language,
    )


def test_language_detection_cases():
    repo_id = "repo-1"

    # 1. TypeScript-only repository
    ts_files = [
        _make_file(repo_id, "src/index.ts", "TypeScript", 4000),
        _make_file(repo_id, "src/app.tsx", "TypeScript", 6000),
    ]
    ts_langs = TechnologyDetectionService.calculate_language_distribution(ts_files, repo_id)
    assert len(ts_langs) == 1
    assert ts_langs[0].language == "TypeScript"
    assert ts_langs[0].percentage == 100.0
    assert TechnologyDetectionService.determine_primary_language(ts_langs) == "TypeScript"

    # 2. Python-only repository
    py_files = [
        _make_file(repo_id, "app/main.py", "Python", 3500),
        _make_file(repo_id, "app/models.py", "Python", 1500),
    ]
    py_langs = TechnologyDetectionService.calculate_language_distribution(py_files, repo_id)
    assert len(py_langs) == 1
    assert py_langs[0].language == "Python"
    assert TechnologyDetectionService.determine_primary_language(py_langs) == "Python"

    # 3. Mixed-language repo with lockfiles, generated files, and huge docs/JSON
    mixed_files = [
        _make_file(repo_id, "src/server.ts", "TypeScript", 12000),
        _make_file(repo_id, "scripts/helper.py", "Python", 800),
        _make_file(repo_id, "package-lock.json", "JSON", 350000),
        _make_file(repo_id, "README.md", "Markdown", 90000),
        _make_file(repo_id, "node_modules/pkg/index.js", "JavaScript", 500000),
        _make_file(repo_id, "dist/bundle.min.js", "JavaScript", 250000),
        _make_file(repo_id, "src/types.d.ts", "TypeScript", 40000),
    ]
    mixed_langs = TechnologyDetectionService.calculate_language_distribution(mixed_files, repo_id)
    lang_names = [l.language for l in mixed_langs]
    assert "JSON" not in lang_names
    assert "Markdown" not in lang_names
    assert "JavaScript" not in lang_names
    assert lang_names == ["TypeScript", "Python"]
    assert TechnologyDetectionService.determine_primary_language(mixed_langs) == "TypeScript"

    # 4. Empty repository
    empty_langs = TechnologyDetectionService.calculate_language_distribution([], repo_id)
    assert empty_langs == []
    assert TechnologyDetectionService.determine_primary_language(empty_langs) is None

    # 5. Documentation-only repository
    docs_files = [
        _make_file(repo_id, "README.md", "Markdown", 2000),
        _make_file(repo_id, "docs/guide.md", "Markdown", 3000),
    ]
    docs_langs = TechnologyDetectionService.calculate_language_distribution(docs_files, repo_id)
    assert len(docs_langs) == 1
    assert docs_langs[0].language == "Markdown"
    assert TechnologyDetectionService.determine_primary_language(docs_langs) == "Markdown"


@pytest.mark.asyncio
async def test_list_repositories_returns_primary_language_and_refresh_preserves_on_api_failure(
    client: AsyncClient, monkeypatch
):
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Lang User", "email": "lang@repomind.ai", "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "lang@repomind.ai", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    async with TestingSessionLocal() as session:
        repo = Repository(
            owner_id=user_id,
            name="PromptWar",
            owner="ZEESHAN0603",
            repository_url="https://github.com/ZEESHAN0603/PromptWar",
            source_type="github_public",
            default_branch="main",
            visibility="public",
            status="completed",
        )
        session.add(repo)
        await session.flush()

        # Stale/incorrect JSON first, TypeScript present
        session.add_all([
            RepositoryFile(
                repository_id=repo.id,
                path="src/index.ts",
                name="index.ts",
                extension=".ts",
                file_type="file",
                size_bytes=50000,
                is_binary=False,
                language="TypeScript",
            ),
            RepositoryFile(
                repository_id=repo.id,
                path="package-lock.json",
                name="package-lock.json",
                extension=".json",
                file_type="file",
                size_bytes=300000,
                is_binary=False,
                language="JSON",
            ),
            RepositoryFile(
                repository_id=repo.id,
                path="scripts/check.py",
                name="check.py",
                extension=".py",
                file_type="file",
                size_bytes=1200,
                is_binary=False,
                language="Python",
            ),
            RepositoryLanguage(
                repository_id=repo.id,
                language="TypeScript",
                byte_count=50000,
                file_count=1,
                percentage=97.6,
                color="#3178C6",
            ),
        ])
        await session.commit()
        repo_id = repo.id

    # 1. List repositories includes primary_language == TypeScript
    list_res = await client.get("/api/v1/repositories", headers=headers)
    assert list_res.status_code == 200
    items = list_res.json()
    assert len(items) == 1
    assert items[0]["primary_language"] == "TypeScript"
    assert items[0]["languages"][0]["language"] == "TypeScript"

    # 2. Refresh when GitHub Languages API returns empty -> keeps reliable tracked TypeScript stats
    async def mock_langs_unavailable(*args, **kwargs) -> Dict[str, int]:
        return {}

    monkeypatch.setattr(GitHubService, "get_repository_languages", mock_langs_unavailable)
    refresh_res = await client.post(f"/api/v1/repositories/{repo_id}/languages/refresh", headers=headers)
    assert refresh_res.status_code == 200
    refreshed = refresh_res.json()
    assert refreshed[0]["language"] == "TypeScript"
    assert all(l["language"] != "JSON" for l in refreshed)

    # 3. Refresh with GitHub Languages API returning TypeScript + CSS
    async def mock_langs_live(*args, **kwargs) -> Dict[str, int]:
        return {"TypeScript": 1221323, "CSS": 710}

    monkeypatch.setattr(GitHubService, "get_repository_languages", mock_langs_live)
    refresh_live = await client.post(f"/api/v1/repositories/{repo_id}/languages/refresh", headers=headers)
    assert refresh_live.status_code == 200
    live_data = refresh_live.json()
    assert live_data[0]["language"] == "TypeScript"
    assert live_data[0]["file_count"] == 1

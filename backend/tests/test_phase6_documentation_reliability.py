from unittest.mock import AsyncMock

import pytest

from app.core.security import hash_password
from app.models.api_route_endpoint import ApiRouteEndpoint
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.user import User
from app.repositories.documentation_repository import DocumentationRepository
from app.services.detection_service import TechnologyDetectionService
from app.services.documentation_generation_service import DocumentationGenerationService


async def _seed_user_and_repo(db_session, *, user_id: str, repo_id: str, email: str) -> tuple[User, Repository]:
    user = User(
        id=user_id,
        email=email,
        full_name="Phase6 User",
        password_hash=hash_password("Password123!"),
        is_active=True,
    )
    repo = Repository(
        id=repo_id,
        owner_id=user_id,
        name=f"repo-{repo_id}",
        owner="p6owner",
        repository_url=f"https://github.com/p6owner/{repo_id}",
        source_type="github_public",
        status="completed",
    )
    db_session.add_all([user, repo])
    await db_session.flush()
    return user, repo


def test_typescript_repo_not_misdetected_as_python_with_stale_github_langs():
    """TypeScript/TSX files must not be overridden by stale GitHub Python byte stats."""
    files = [
        RepositoryFile(
            id="f1",
            repository_id="r-ts",
            path="src/App.tsx",
            name="App.tsx",
            file_type="file",
            language="TypeScript",
            size_bytes=2500,
        ),
        RepositoryFile(
            id="f2",
            repository_id="r-ts",
            path="src/utils.ts",
            name="utils.ts",
            file_type="file",
            language="TypeScript",
            size_bytes=1200,
        ),
    ]
    langs = TechnologyDetectionService.calculate_language_distribution(
        files, "r-ts", github_languages={"Python": 99999, "TypeScript": 3700}
    )
    assert len(langs) == 1
    assert langs[0].language == "TypeScript"
    assert TechnologyDetectionService.determine_primary_language(langs) == "TypeScript"


def test_mixed_language_detection_accuracy():
    """Mixed-language repositories report all tracked code languages accurately."""
    files = [
        RepositoryFile(
            id="m1",
            repository_id="r-mix",
            path="src/index.tsx",
            name="index.tsx",
            file_type="file",
            language="TypeScript",
            size_bytes=3000,
        ),
        RepositoryFile(
            id="m2",
            repository_id="r-mix",
            path="backend/main.py",
            name="main.py",
            file_type="file",
            language="Python",
            size_bytes=1000,
        ),
    ]
    langs = TechnologyDetectionService.calculate_language_distribution(files, "r-mix")
    lang_map = {l.language: l.percentage for l in langs}
    assert set(lang_map.keys()) == {"TypeScript", "Python"}
    assert lang_map["TypeScript"] == 75.0
    assert lang_map["Python"] == 25.0


@pytest.mark.asyncio
async def test_documentation_generation_for_ts_py_empty_and_unsupported_repos(db_session):
    """Tests TS-only, Python-only, empty, and unsupported-language documentation generation + file path grounding."""
    user, ts_repo = await _seed_user_and_repo(
        db_session, user_id="p6-u1", repo_id="p6-ts", email="p6ts@repomind.ai"
    )
    py_repo = Repository(
        id="p6-py",
        owner_id=user.id,
        name="repo-p6-py",
        owner="p6owner",
        repository_url="https://github.com/p6owner/p6-py",
        source_type="github_public",
        status="completed",
    )
    empty_repo = Repository(
        id="p6-empty",
        owner_id=user.id,
        name="repo-p6-empty",
        owner="p6owner",
        repository_url="https://github.com/p6owner/p6-empty",
        source_type="github_public",
        status="completed",
    )
    unsup_repo = Repository(
        id="p6-unsup",
        owner_id=user.id,
        name="repo-p6-unsup",
        owner="p6owner",
        repository_url="https://github.com/p6owner/p6-unsup",
        source_type="github_public",
        status="completed",
    )
    db_session.add_all([py_repo, empty_repo, unsup_repo])
    await db_session.flush()

    # TS-only repo without pre-populated RepositoryLanguage rows
    db_session.add(
        RepositoryFile(
            id="ts-f1",
            repository_id=ts_repo.id,
            path="src/Dashboard.tsx",
            name="Dashboard.tsx",
            file_type="file",
            language=None,
            size_bytes=1500,
        )
    )
    # Python-only repo with API endpoint
    db_session.add(
        RepositoryFile(
            id="py-f1",
            repository_id=py_repo.id,
            path="backend/app/api/items.py",
            name="items.py",
            file_type="file",
            language="Python",
            size_bytes=800,
        )
    )
    db_session.add(
        ApiRouteEndpoint(
            id="py-ep1",
            repository_id=py_repo.id,
            file_id="py-f1",
            http_method="GET",
            path="/api/v1/items",
            handler_name="list_items",
            framework="fastapi",
            start_line=12,
            end_line=15,
        )
    )
    # Unsupported extension repo
    db_session.add(
        RepositoryFile(
            id="unsup-f1",
            repository_id=unsup_repo.id,
            path="data/custom.xyzcustom",
            name="custom.xyzcustom",
            file_type="file",
            language=None,
            size_bytes=500,
        )
    )
    await db_session.commit()

    svc = DocumentationGenerationService()

    ts_docs = await svc.generate_all_documents(db_session, ts_repo.id, user.id, doc_types=["readme"])
    ts_readme = await DocumentationRepository(db_session).get_document_by_type(ts_repo.id, "readme")
    assert len(ts_docs) == 1
    assert ts_readme is not None
    assert "TypeScript" in ts_readme.content
    assert "Python" not in ts_readme.content

    py_docs = await svc.generate_all_documents(db_session, py_repo.id, user.id, doc_types=["readme"])
    py_readme = await DocumentationRepository(db_session).get_document_by_type(py_repo.id, "readme")
    assert len(py_docs) == 1
    assert py_readme is not None
    assert "Python" in py_readme.content
    assert "backend/app/api/items.py#L12" in py_readme.content
    assert "py-f1#L12" not in py_readme.content

    empty_docs = await svc.generate_all_documents(db_session, empty_repo.id, user.id, doc_types=["readme"])
    empty_readme = await DocumentationRepository(db_session).get_document_by_type(empty_repo.id, "readme")
    assert empty_docs[0]["confidence"] == "unknown"
    assert empty_readme is not None
    assert "0 indexed source files" in empty_readme.content

    unsup_docs = await svc.generate_all_documents(db_session, unsup_repo.id, user.id, doc_types=["readme"])
    unsup_readme = await DocumentationRepository(db_session).get_document_by_type(unsup_repo.id, "readme")
    assert len(unsup_docs) == 1
    assert unsup_readme is not None
    assert "Unknown / Unsupported" in unsup_readme.content


@pytest.mark.asyncio
async def test_stale_marking_and_preservation_on_regeneration_failure(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """Approved and draft docs are marked stale, and failed regeneration preserves prior content."""
    user, repo = await _seed_user_and_repo(
        db_session, user_id="p6-u2", repo_id="p6-stale", email="p6stale@repomind.ai"
    )
    db_session.add(
        RepositoryFile(
            id="st-f1",
            repository_id=repo.id,
            path="src/app.ts",
            name="app.ts",
            file_type="file",
            language="TypeScript",
            size_bytes=400,
        )
    )
    await db_session.commit()

    svc = DocumentationGenerationService()
    await svc.generate_all_documents(db_session, repo.id, user.id, doc_types=["readme"])
    doc_repo = DocumentationRepository(db_session)
    doc = await doc_repo.get_document_by_type(repo.id, "readme")
    assert doc is not None
    original_content = doc.content

    # Draft doc transitions to stale when marked
    stale_list = await doc_repo.mark_documents_as_stale(repo.id, ["readme"])
    await db_session.commit()
    assert len(stale_list) == 1
    assert stale_list[0].status == "stale"

    # Simulate generator failure during regeneration -> prior content must be preserved
    monkeypatch.setattr(svc, "generate_readme", AsyncMock(side_effect=RuntimeError("AI error")))
    res = await svc.generate_all_documents(db_session, repo.id, user.id, doc_types=["readme"], force_refresh=True)
    assert len(res) == 1
    preserved = await doc_repo.get_document_by_type(repo.id, "readme")
    assert preserved is not None
    assert preserved.content == original_content

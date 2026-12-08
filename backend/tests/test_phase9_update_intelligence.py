import json
import pytest
from unittest.mock import AsyncMock, patch

from app.services.ai_change_summary_service import AIChangeSummaryService
from app.services.impact_analysis_service import ImpactAnalysisService
from app.services.symbol_diff_service import SymbolDiffService
from app.services.update_detection_service import UpdateDetectionService


class TestUpdateDetectionService:
    def test_file_categorization(self):
        assert UpdateDetectionService.categorize_file("package.json") == "manifest"
        assert UpdateDetectionService.categorize_file("requirements.txt") == "manifest"
        assert UpdateDetectionService.categorize_file("pyproject.toml") == "manifest"
        assert UpdateDetectionService.categorize_file(".env.example") == "config"
        assert UpdateDetectionService.categorize_file("docker-compose.yml") == "config"
        assert UpdateDetectionService.categorize_file("tsconfig.json") == "config"
        assert UpdateDetectionService.categorize_file("README.md") == "documentation"
        assert UpdateDetectionService.categorize_file("docs/index.md") == "documentation"
        assert UpdateDetectionService.categorize_file("src/main.py") == "source"
        assert UpdateDetectionService.categorize_file("src/app.tsx") == "source"
        assert UpdateDetectionService.categorize_file("logo.png") == "other"

    def test_compute_unified_diff(self):
        old_text = "def hello():\n    print('hi')\n"
        new_text = "def hello():\n    print('hello world')\n    return True\n"
        adds, dels, patch = UpdateDetectionService.compute_unified_diff(old_text, new_text, "test.py")
        assert adds == 2
        assert dels == 1
        assert "hello world" in patch
        assert "--- a/test.py" in patch

    def test_detect_file_changes_added_modified_deleted(self):
        base_files = {
            "src/a.py": "def a(): pass\n",
            "src/b.py": "def b(): pass\n",
            "docs/readme.md": "# Readme\n",
        }
        target_files = {
            "src/a.py": "def a(): pass\n",  # Unchanged
            "src/b.py": "def b():\n    return 42\n",  # Modified
            "src/c.py": "def c(): pass\n",  # Added
        }
        changes = UpdateDetectionService.detect_file_changes(base_files, target_files)
        types = {c["path"]: c["change_type"] for c in changes}
        assert types["src/c.py"] == "added"
        assert types["src/b.py"] == "modified"
        assert types["docs/readme.md"] == "deleted"
        assert "src/a.py" not in types  # Unchanged files are omitted

    def test_detect_file_changes_renamed(self):
        content = "class Greeter:\n    def greet(self): return 'hi'\n"
        base_files = {"src/old_greeter.py": content}
        target_files = {"src/new_greeter.py": content}
        changes = UpdateDetectionService.detect_file_changes(base_files, target_files)
        assert len(changes) == 1
        assert changes[0]["change_type"] == "renamed"
        assert changes[0]["old_path"] == "src/old_greeter.py"
        assert changes[0]["path"] == "src/new_greeter.py"


class TestSymbolDiffService:
    def test_line_shift_invariance(self):
        """Moving a function down by 20 lines without modifying content must NOT label it as modified."""
        base_code = """
def unchanged_func(x: int) -> int:
    return x * 2
"""
        target_code = """
# Adding 10 blank lines above
# to simulate shifting line numbers










def unchanged_func(x: int) -> int:
    return x * 2
"""
        diffs = SymbolDiffService.diff_file_symbols(base_code, target_code, "test.py")
        # Since signature, params, and body are identical, it must NOT be reported as modified
        modified_names = [d["symbol_name"] for d in diffs if d["change_type"] == "modified"]
        assert "unchanged_func" not in modified_names

    def test_detect_function_signature_and_body_change(self):
        base_code = "def process(item: str) -> None:\n    pass\n"
        target_code = "def process(item: str, validate: bool = True) -> bool:\n    return bool(item)\n"
        diffs = SymbolDiffService.diff_file_symbols(base_code, target_code, "test.py")
        assert len(diffs) >= 1
        mod = next(d for d in diffs if d["symbol_name"] == "process")
        assert mod["change_type"] == "modified"
        assert "parameters_changed" in str(mod["evidence"]) or "return_type_changed" in str(mod["evidence"])

    def test_detect_added_and_deleted_symbols(self):
        base_code = "def old_helper(): pass\n"
        target_code = "def new_helper(): pass\n"
        diffs = SymbolDiffService.diff_file_symbols(base_code, target_code, "test.py")
        added = [d["symbol_name"] for d in diffs if d["change_type"] == "added"]
        deleted = [d["symbol_name"] for d in diffs if d["change_type"] == "deleted"]
        assert "new_helper" in added or "old_helper" in deleted


class TestAIChangeSummaryService:
    @pytest.mark.asyncio
    async def test_secret_redaction_before_prompt(self):
        svc = AIChangeSummaryService()
        raw = 'api_key = "sk_live_1234567890abcdef" and db = "postgresql://user:secretpass@db.example.com/db"'
        sanitized = svc._sanitize_text(raw)
        assert "sk_live_1234567890abcdef" not in sanitized
        assert "secretpass" not in sanitized
        assert "[REDACTED_SECRET]" in sanitized

    @pytest.mark.asyncio
    async def test_summary_grounding_fallback(self):
        svc = AIChangeSummaryService()
        # Mock provider failure to trigger grounded fallback
        with patch.object(svc.provider_manager, "generate_chat", new_callable=AsyncMock, side_effect=Exception("Provider down")):
            res = await svc.generate_change_summary(
                repository_name="test-repo",
                base_ref="commit:123",
                target_ref="commit:456",
                file_changes=[{"path": "a.py", "change_type": "modified", "additions": 5, "deletions": 2}],
                symbol_changes=[{"symbol_name": "calc", "symbol_type": "function", "change_type": "modified"}],
                impact_metrics={"directly_changed": 2, "directly_affected": 3, "indirectly_affected": 1},
            )
            assert "**Files Changed:** 1" in res["ai_summary_markdown"]
            assert "commit:123 → commit:456" in res["ai_summary_markdown"]
            assert res["provider_used"] == "deterministic_fallback"


@pytest.mark.asyncio
async def test_update_service_github_compare_no_unbound_local(db_session):
    """Regression test: GitHub compare path must not crash with UnboundLocalError on base_file_map."""
    from app.models.repository import Repository
    from app.models.user import User
    from app.services.github_service import GitHubService
    from app.services.update_service import UpdateService

    user = User(email="upd_gh@repomind.dev", password_hash="pw", full_name="Upd User")
    db_session.add(user)
    await db_session.flush()

    repo = Repository(
        id="repo-upd-gh",
        owner_id=user.id,
        name="gh-repo",
        owner="octocat",
        repository_url="https://github.com/octocat/gh-repo",
        source_type="github_public",
        default_branch="main",
        current_commit_sha="aaa1111",
        status="completed",
    )
    db_session.add(repo)
    await db_session.commit()

    svc = UpdateService()
    with (
        patch.object(GitHubService, "get_latest_commit_sha", new_callable=AsyncMock, return_value="bbb2222"),
        patch.object(GitHubService, "get_commit_details", new_callable=AsyncMock, return_value={"message": "feat: update", "author_name": "octocat"}),
        patch.object(
            GitHubService,
            "compare_commits",
            new_callable=AsyncMock,
            return_value={
                "status": "ahead",
                "ahead_by": 1,
                "behind_by": 0,
                "total_commits": 1,
                "files": [
                    {
                        "filename": "app/service.py",
                        "previous_filename": None,
                        "status": "modified",
                        "additions": 3,
                        "deletions": 1,
                        "changes": 4,
                        "patch": "@@ -1 +1 @@\n-old\n+new",
                    }
                ],
            },
        ),
    ):
        run = await svc.run_update_analysis(
            session=db_session,
            repository_id="repo-upd-gh",
            user_id=user.id,
            include_ai_summary=False,
        )

    assert run.status == "completed"
    assert run.base_commit_sha == "aaa1111"
    assert run.target_commit_sha == "bbb2222"
    assert run.total_files_changed == 1
    assert run.total_additions == 3
    assert run.total_deletions == 1


@pytest.mark.asyncio
async def test_single_commit_analysis_resolves_parent_and_hydrates_symbol_diffs(db_session, tmp_path):
    """Verifies single-commit analysis resolves parent SHA, passes OAuth token, and computes AST symbol diffs."""
    from unittest.mock import AsyncMock, patch
    from app.core.crypto import encrypt_secret
    from app.models.github_connection import GitHubConnection
    from app.models.repository import Repository
    from app.models.user import User
    from app.services.update_service import UpdateService
    from app.services.workspace_service import WorkspaceService

    user = User(
        full_name="A3 Owner",
        email="a3owner@example.com",
        password_hash="hashed",
    )
    db_session.add(user)
    await db_session.flush()

    db_session.add(
        GitHubConnection(
            user_id=user.id,
            github_user_id="42",
            github_username="octocat",
            encrypted_access_token=encrypt_secret("gho_a3_token"),
        )
    )
    repo = Repository(
        id="repo-a3-gh",
        owner_id=user.id,
        name="demo",
        owner="octocat",
        repository_url="https://github.com/octocat/demo",
        source_type="github_url",
        default_branch="main",
        current_commit_sha="head999",
        status="completed",
    )
    db_session.add(repo)
    await db_session.commit()

    svc = UpdateService(workspace_service=WorkspaceService(base_storage_dir=str(tmp_path / "storage")))

    async def fake_raw(owner, repo_name, file_path, ref=None, access_token=None, max_bytes=512 * 1024):
        assert access_token == "gho_a3_token"
        if ref == "parent1":
            return b"def greet():\n    return 'hi'\n"
        if ref == "child2":
            return b"def greet(name: str):\n    return f'hi {name}'\n\ndef bye():\n    return 'bye'\n"
        return None

    with (
        patch(
            "app.services.github_service.GitHubService.get_commit_details",
            new=AsyncMock(
                return_value={
                    "sha": "child2",
                    "short_sha": "child2",
                    "parents": ["parent1"],
                    "message": "feat: add bye()",
                    "author_name": "Octocat",
                    "author_email": "octocat@example.com",
                    "files": [],
                }
            ),
        ),
        patch(
            "app.services.github_service.GitHubService.compare_commits",
            new=AsyncMock(
                return_value={
                    "status": "ahead",
                    "ahead_by": 1,
                    "behind_by": 0,
                    "total_commits": 1,
                    "files": [
                        {
                            "filename": "app/hello.py",
                            "previous_filename": None,
                            "status": "modified",
                            "additions": 4,
                            "deletions": 2,
                            "changes": 6,
                            "patch": "@@ -1,2 +1,5 @@",
                        }
                    ],
                }
            ),
        ) as mock_compare,
        patch(
            "app.services.github_service.GitHubService.get_raw_file_content",
            new=AsyncMock(side_effect=fake_raw),
        ),
    ):
        run = await svc.run_update_analysis(
            session=db_session,
            repository_id="repo-a3-gh",
            user_id=user.id,
            target_commit_sha="child2",
            include_ai_summary=False,
        )

    assert mock_compare.await_args.kwargs["access_token"] == "gho_a3_token"
    assert run.base_commit_sha == "parent1"
    assert run.target_commit_sha == "child2"
    assert run.total_files_changed == 1
    assert run.total_symbols_changed >= 1


import pytest

from app.analysis.dependency_engine import DependencyAnalysisEngine
from app.models.code_import_export import CodeImportExport
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.user import User
from app.core.security import hash_password
from app.services.dependency_service import DependencyService


def test_dependency_classification_metrics_and_repeated_imports():
    """Repeated imports are deduplicated, unresolved nodes stay unresolved, and metrics match edge totals."""
    workspace_files = ["src/a.py", "src/b.py", "src/c.py"]
    file_languages = {"src/a.py": "Python", "src/b.py": "Python", "src/c.py": "Python"}
    imports = [
        # Repeated import from a.py -> b.py
        {"source_file": "src/a.py", "source_module": ".b", "symbol_name": "fn1", "line_number": 1},
        {"source_file": "src/a.py", "source_module": ".b", "symbol_name": "fn2", "line_number": 2},
        # Self-import (should be ignored)
        {"source_file": "src/a.py", "source_module": ".a", "symbol_name": "self_fn", "line_number": 3},
        # External package
        {"source_file": "src/b.py", "source_module": "fastapi", "symbol_name": "FastAPI", "line_number": 1},
        # Unresolved local import
        {"source_file": "src/c.py", "source_module": ".does_not_exist", "symbol_name": "X", "line_number": 1},
    ]

    data = DependencyAnalysisEngine(workspace_files, file_languages).analyze("dep-p5-1", imports)

    # Metrics: 1 internal (a->b deduplicated), 1 external (b->fastapi), 1 unresolved (c->missing)
    assert data.total_imports == 3
    assert data.internal_count == 1
    assert data.external_count == 1
    assert data.unresolved_count == 1
    assert data.circular_count == 0
    assert data.internal_count + data.external_count + data.unresolved_count == data.total_imports

    # Node IDs and edge IDs are unique; no self-loops
    node_ids = [n.id for n in data.nodes]
    assert len(node_ids) == len(set(node_ids))
    rel_ids = [r.id for r in data.relationships]
    assert len(rel_ids) == len(set(rel_ids))
    for rel in data.relationships:
        assert rel.source_module != rel.target_module

    # Unresolved node preserves category="unresolved" (not coerced to "internal")
    unresolved_nodes = [n for n in data.nodes if n.category == "unresolved"]
    assert len(unresolved_nodes) == 1
    assert "does_not_exist" in unresolved_nodes[0].id

    # Specifiers merged on deduplicated edge
    ab_rel = next(r for r in data.relationships if r.source_path == "src/a.py" and r.target_path == "src/b.py")
    assert set(ab_rel.import_specifiers) == {"fn1", "fn2"}


def test_dependency_cycles_counted_separately_from_edges():
    """Cycles are counted in circular_count without inflating total_imports."""
    workspace_files = ["pkg/a.py", "pkg/b.py"]
    imports = [
        {"source_file": "pkg/a.py", "source_module": ".b", "line_number": 1},
        {"source_file": "pkg/b.py", "source_module": ".a", "line_number": 1},
    ]
    data = DependencyAnalysisEngine(workspace_files).analyze("dep-p5-cyc", imports)

    assert data.circular_count == 1
    assert data.total_imports == 2
    assert data.internal_count == 2
    assert all(r.category == "circular" for r in data.relationships)


@pytest.mark.asyncio
async def test_dependency_service_upstream_downstream_and_empty_repo(db_session):
    """DependencyService supports upstream/downstream/transitive traversal and empty repositories."""
    user = User(
        id="p5-u1",
        email="p5@repomind.ai",
        full_name="P5 User",
        password_hash=hash_password("Password123!"),
        is_active=True,
    )
    repo = Repository(
        id="p5-r1",
        owner_id=user.id,
        name="dep-repo",
        owner="p5",
        repository_url="https://github.com/p5/dep-repo",
        source_type="github_public",
        status="completed",
    )
    empty_repo = Repository(
        id="p5-r-empty",
        owner_id=user.id,
        name="empty-repo",
        owner="p5",
        repository_url="https://github.com/p5/empty",
        source_type="github_public",
        status="completed",
    )
    f_a = RepositoryFile(id="p5-fa", repository_id=repo.id, path="src/a.py", name="a.py", file_type="file", language="Python", size_bytes=10)
    f_b = RepositoryFile(id="p5-fb", repository_id=repo.id, path="src/b.py", name="b.py", file_type="file", language="Python", size_bytes=10)
    f_c = RepositoryFile(id="p5-fc", repository_id=repo.id, path="src/c.py", name="c.py", file_type="file", language="Python", size_bytes=10)
    imp_ab = CodeImportExport(id="p5-i1", repository_id=repo.id, file_id=f_a.id, statement_type="import", source_module=".b", line_number=1)
    imp_bc = CodeImportExport(id="p5-i2", repository_id=repo.id, file_id=f_b.id, statement_type="import", source_module=".c", line_number=1)

    db_session.add_all([user, repo, empty_repo, f_a, f_b, f_c, imp_ab, imp_bc])
    await db_session.commit()

    svc = DependencyService()
    downstream = await svc.get_direct_dependencies(db_session, repo.id, "src/a.py", direction="downstream")
    assert downstream.count == 1
    assert downstream.dependencies[0].target_path == "src/b.py"

    upstream = await svc.get_direct_dependencies(db_session, repo.id, "src/b.py", direction="upstream")
    assert upstream.count == 1
    assert upstream.dependencies[0].source_path == "src/a.py"

    transitive = await svc.get_transitive_dependencies(db_session, repo.id, "src/a.py", max_depth=5)
    assert transitive.reachable_nodes == ["src/b.py", "src/c.py"]

    empty_graph = await svc.get_or_build_graph(db_session, empty_repo.id)
    assert empty_graph.total_modules == 0
    assert empty_graph.total_imports == 0

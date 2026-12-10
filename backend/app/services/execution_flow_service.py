from collections import defaultdict, deque
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.call_resolver import CallResolver
from app.analysis.entry_point_detector import EntryPointDetector
from app.analysis.python_parser import PythonAstParser
from app.analysis.registry import ParserRegistry
from app.analysis.schemas import FileParseResult, ParseStatus
from app.core.exceptions import NotFoundException
from app.core.logging import logger
from app.models.api_route_endpoint import ApiRouteEndpoint
from app.models.code_call import CodeCall
from app.models.code_import_export import CodeImportExport
from app.models.code_symbol import CodeSymbol
from app.models.execution_entry_point import ExecutionEntryPoint
from app.models.execution_snapshot import ExecutionSnapshot
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.repositories.execution_repository import ExecutionRepository
from app.repositories.file_repository import FileRepository
from app.repositories.repository_repository import RepositoryRepository
from app.services.execution_graph_builder import ExecutionFlowGraphBuilder
from app.services.workspace_service import WorkspaceService


class ExecutionFlowService:
    """
    Orchestrates repository execution-flow extraction, static call resolution,
    entry-point detection, graph synthesis, and cached snapshot retrieval.
    """

    def __init__(self, workspace_service: Optional[WorkspaceService] = None) -> None:
        self.workspace_service = workspace_service or WorkspaceService()

    async def analyze_execution_flows(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
    ) -> Dict[str, Any]:
        """
        Parses repository source files, extracts function calls and entry points,
        resolves calls using CallResolver, and saves a precomputed ExecutionSnapshot.
        """
        repo_repo = RepositoryRepository(session)
        file_repo = FileRepository(session)
        exec_repo = ExecutionRepository(session)

        repo = await repo_repo.get_by_id(repository_id)
        if not repo:
            raise NotFoundException("Repository not found")

        workspace_path = await self.workspace_service.ensure_workspace_hydrated(user_id, repository_id)

        # If workspace is still missing/empty for a GitHub repo (e.g. ephemeral disk without B2),
        # re-download and extract the archive on-demand so full AST call extraction can run.
        if (not workspace_path.exists() or not any(workspace_path.iterdir())) and repo.source_type.startswith("github") and repo.repository_url:
            try:
                from app.services.github_app_service import GitHubAppService
                from app.services.github_service import GitHubService
                from app.services.zip_service import ZipService

                access_token = await GitHubAppService.get_access_token_for_user(session, user_id)
                gh_owner, gh_repo = GitHubService.parse_github_url(repo.repository_url)
                branch = repo.default_branch or "main"
                temp_dir = self.workspace_service.create_temp_dir("exec_hydrate_")
                try:
                    temp_zip = temp_dir / "repo.zip"
                    await GitHubService.download_archive(
                        owner=gh_owner,
                        repo=gh_repo,
                        branch=branch,
                        destination_zip_path=temp_zip,
                        access_token=access_token,
                    )
                    workspace_path.mkdir(parents=True, exist_ok=True)
                    ZipService.validate_and_extract(temp_zip, workspace_path)
                finally:
                    self.workspace_service.cleanup_temp_dir(temp_dir)
            except Exception as hydrate_err:
                logger.warning("On-demand GitHub hydration for execution analysis failed: %s", hydrate_err)

        # 1. Fetch discovered files
        all_files = await file_repo.list_files_by_repo(repository_id)
        source_files = [f for f in all_files if f.file_type == "file" and not f.is_binary]

        # 2. Fetch existing symbols, endpoints, and imports
        sym_stmt = select(CodeSymbol).where(CodeSymbol.repository_id == repository_id)
        sym_res = await session.execute(sym_stmt)
        symbols = list(sym_res.scalars().all())

        ep_stmt = select(ApiRouteEndpoint).where(ApiRouteEndpoint.repository_id == repository_id)
        ep_res = await session.execute(ep_stmt)
        endpoints = list(ep_res.scalars().all())

        imp_stmt = select(CodeImportExport).where(CodeImportExport.repository_id == repository_id)
        imp_res = await session.execute(imp_stmt)
        imports = list(imp_res.scalars().all())

        # Map file_id -> file path
        file_id_to_path: Dict[str, str] = {
            f.id: f.path.replace("\\", "/").lstrip("/") for f in source_files
        }
        file_path_to_file: Dict[str, RepositoryFile] = {
            f.path.replace("\\", "/").lstrip("/"): f for f in source_files
        }

        # Group symbols and imports by file_path for CallResolver
        symbols_by_file: Dict[str, List[CodeSymbol]] = {}
        for s in symbols:
            s_fp = file_id_to_path.get(s.file_id)
            if s_fp:
                if s_fp not in symbols_by_file:
                    symbols_by_file[s_fp] = []
                symbols_by_file[s_fp].append(s)

        imports_by_file: Dict[str, List[CodeImportExport]] = {}
        for imp in imports:
            i_fp = file_id_to_path.get(imp.file_id)
            if i_fp:
                if i_fp not in imports_by_file:
                    imports_by_file[i_fp] = []
                imports_by_file[i_fp].append(imp)

        all_file_paths = list(file_path_to_file.keys())
        resolver = CallResolver(
            workspace_files=all_file_paths,
            symbols_by_file=symbols_by_file,
            imports_by_file=imports_by_file,
        )

        calls_to_save: List[CodeCall] = []
        parsed_any_source = False

        # Preload CodeChunks grouped by file_id as fallback for any file missing on disk
        chunks_by_file: Dict[str, List[str]] = defaultdict(list)
        from app.models.code_chunk import CodeChunk
        chunk_stmt = (
            select(CodeChunk)
            .where(CodeChunk.repository_id == repository_id)
            .order_by(CodeChunk.chunk_index.asc())
        )
        chunk_res = await session.execute(chunk_stmt)
        for ch in chunk_res.scalars().all():
            if ch.file_id and ch.content:
                chunks_by_file[ch.file_id].append(ch.content)

        # Prepare GitHub credentials for per-file fallback if any file is missing on disk
        gh_ctx: Optional[tuple[str, str, str, Optional[str]]] = None
        if repo.source_type.startswith("github") and repo.repository_url:
            try:
                from app.services.github_app_service import GitHubAppService
                from app.services.github_service import GitHubService

                gh_owner, gh_repo = GitHubService.parse_github_url(repo.repository_url)
                access_token = await GitHubAppService.get_access_token_for_user(session, user_id)
                gh_ctx = (gh_owner, gh_repo, repo.current_commit_sha or repo.default_branch or "main", access_token)
            except Exception:
                gh_ctx = None

        # 3. Parse files on disk (with GitHub / CodeChunk fallbacks for missing files) for calls
        for f in source_files:
            code_content: Optional[str] = None
            if workspace_path.exists():
                disk_path = workspace_path / f.path
                if not disk_path.is_file() and "/" in f.path:
                    disk_path = workspace_path / f.path.split("/", 1)[1]
                if disk_path.is_file():
                    try:
                        with open(disk_path, "r", encoding="utf-8", errors="replace") as fh:
                            code_content = fh.read()
                    except Exception as e:
                        logger.warning("Could not read file %s for call extraction: %s", f.path, e)

            if not code_content and gh_ctx is not None:
                from app.services.github_service import GitHubService
                gh_owner, gh_repo, gh_ref, gh_token = gh_ctx
                norm_p = f.path.replace("\\", "/").lstrip("/")
                raw_bytes = await GitHubService.get_raw_file_content(
                    gh_owner, gh_repo, norm_p, ref=gh_ref, access_token=gh_token
                )
                if raw_bytes is None and "/" in norm_p:
                    first_seg, rest_p = norm_p.split("/", 1)
                    if first_seg.lower().startswith(f"{gh_owner.lower()}-{gh_repo.lower()}-"):
                        raw_bytes = await GitHubService.get_raw_file_content(
                            gh_owner, gh_repo, rest_p, ref=gh_ref, access_token=gh_token
                        )
                if raw_bytes:
                    code_content = raw_bytes.decode("utf-8", errors="replace")

            if not code_content and f.id in chunks_by_file:
                code_content = "\n".join(chunks_by_file[f.id])

            if not code_content:
                continue

            parsed_any_source = True
            parser = ParserRegistry.get_parser(language=f.language, file_path=f.path)
            parse_res: FileParseResult = parser.parse_source(code_content, file_path=f.path)

            if parse_res.calls:
                norm_fp = f.path.replace("\\", "/").lstrip("/")
                resolved_calls = resolver.resolve_calls_for_file(norm_fp, parse_res.calls)

                for rc in resolved_calls:
                    target_file = file_path_to_file.get(rc.callee_file_path) if rc.callee_file_path else None
                    calls_to_save.append(
                        CodeCall(
                            repository_id=repository_id,
                            caller_symbol_id=rc.caller_symbol_id,
                            callee_symbol_id=rc.callee_symbol_id,
                            caller_name=rc.caller_name[:255] if rc.caller_name else None,
                            callee_name=(rc.callee_name or "unknown")[:500],
                            caller_file_id=f.id,
                            callee_file_id=target_file.id if target_file else None,
                            caller_file_path=(rc.caller_file_path or "")[:500],
                            callee_file_path=rc.callee_file_path[:500] if rc.callee_file_path else None,
                            line_number=rc.line_number,
                            call_type=(rc.call_type or "function_call")[:50],
                            resolution_status=(rc.resolution_status or "unresolved")[:50],
                            confidence=(rc.confidence or "verified")[:20],
                            arguments_json=json.dumps(rc.arguments),
                            evidence=rc.evidence or "",
                        )
                    )

        # 4. Detect Entry Points
        detected_eps = EntryPointDetector.detect_entry_points(
            files=source_files,
            symbols=symbols,
            endpoints=endpoints,
        )

        entry_points_to_save: List[ExecutionEntryPoint] = []
        for ep in detected_eps:
            f_ent = file_path_to_file.get(ep.file_path)
            entry_points_to_save.append(
                ExecutionEntryPoint(
                    repository_id=repository_id,
                    symbol_id=ep.symbol_id,
                    file_id=f_ent.id if f_ent else None,
                    file_path=(ep.file_path or "")[:500],
                    entry_type=(ep.entry_type or "function")[:50],
                    display_name=(ep.display_name or "")[:255],
                    symbol_name=ep.symbol_name[:255] if ep.symbol_name else None,
                    route_path=ep.route_path[:500] if ep.route_path else None,
                    http_method=ep.http_method[:20] if ep.http_method else None,
                    line_number=ep.line_number,
                    confidence=(ep.confidence or "verified")[:20],
                    description=ep.description or "",
                )
            )

        # 5. Persist calls and entry points (preserve existing calls if no source could be parsed)
        if parsed_any_source:
            await exec_repo.delete_calls_by_repo(repository_id)
            if calls_to_save:
                await exec_repo.save_calls_batch(calls_to_save)
        else:
            calls_to_save = await exec_repo.list_calls_by_repo(repository_id)

        await exec_repo.delete_entry_points_by_repo(repository_id)
        if entry_points_to_save:
            await exec_repo.save_entry_points_batch(entry_points_to_save)

        # 6. Build and cache ExecutionSnapshot
        builder = ExecutionFlowGraphBuilder(
            repository_id=repository_id,
            repository_name=repo.name,
            files=source_files,
            symbols=symbols,
            endpoints=endpoints,
            calls=calls_to_save,
            entry_points=entry_points_to_save,
            workspace_path=workspace_path if workspace_path.exists() else None,
        )
        analyzed_at_iso = datetime.now(timezone.utc).isoformat()
        workspace_payload = builder.build_workspace()
        workspace_payload["analyzedAt"] = analyzed_at_iso
        workspace_payload["commitSha"] = repo.current_commit_sha
        workspace_payload["isStale"] = False
        workspace_payload["snapshotContext"] = "latest"

        await exec_repo.save_or_update_snapshot(
            repository_id=repository_id,
            workspace_data=workspace_payload,
            entry_point_count=len(entry_points_to_save),
            call_count=len(calls_to_save),
        )
        await session.commit()

        return {
            "repository_id": repository_id,
            "calls_extracted": len(calls_to_save),
            "entry_points_detected": len(entry_points_to_save),
            "traces_generated": len(workspace_payload.get("traces", [])),
            "analyzed_at": analyzed_at_iso,
        }

    @staticmethod
    def _is_snapshot_stale(repo: Repository, snap: ExecutionSnapshot, payload: Dict[str, Any]) -> bool:
        if payload.get("schemaVersion", 1) < ExecutionFlowGraphBuilder.WORKSPACE_SCHEMA_VERSION:
            return True
        if repo.current_commit_sha and payload.get("commitSha") != repo.current_commit_sha:
            return True
        if repo.last_analyzed_at and snap.analyzed_at:
            repo_ts = (
                repo.last_analyzed_at.replace(tzinfo=timezone.utc)
                if repo.last_analyzed_at.tzinfo is None
                else repo.last_analyzed_at.astimezone(timezone.utc)
            )
            snap_ts = (
                snap.analyzed_at.replace(tzinfo=timezone.utc)
                if snap.analyzed_at.tzinfo is None
                else snap.analyzed_at.astimezone(timezone.utc)
            )
            if repo_ts > snap_ts:
                return True
        return False

    async def get_or_build_workspace(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Returns the ExecutionTraceWorkspace, utilizing cached snapshot when fresh and available."""
        exec_repo = ExecutionRepository(session)
        repo_repo = RepositoryRepository(session)

        repo = await repo_repo.get_by_id(repository_id)
        if not repo:
            raise NotFoundException("Repository not found")

        if not force_refresh:
            snap = await exec_repo.get_snapshot_by_repo(repository_id)
            if snap:
                try:
                    payload = json.loads(snap.workspace_data_json)
                    if not self._is_snapshot_stale(repo, snap, payload):
                        payload.setdefault(
                            "analyzedAt",
                            snap.analyzed_at.isoformat() if snap.analyzed_at else None,
                        )
                        payload.setdefault("commitSha", repo.current_commit_sha)
                        payload["isStale"] = False
                        payload.setdefault("snapshotContext", "latest")
                        return payload
                except Exception:
                    pass

        # Trigger analysis if no snapshot exists or cached snapshot is stale
        await self.analyze_execution_flows(session, repository_id, user_id)
        snap = await exec_repo.get_snapshot_by_repo(repository_id)
        if snap:
            payload = json.loads(snap.workspace_data_json)
            payload.setdefault(
                "analyzedAt",
                snap.analyzed_at.isoformat() if snap.analyzed_at else None,
            )
            payload.setdefault("commitSha", repo.current_commit_sha)
            payload["isStale"] = False
            payload.setdefault("snapshotContext", "latest")
            return payload

        return {
            "repositoryId": repository_id,
            "repositoryName": repo.name,
            "functions": [],
            "traces": [],
            "analyzedAt": None,
            "commitSha": repo.current_commit_sha,
            "isStale": False,
            "isTruncated": False,
            "snapshotContext": "latest",
        }

    async def list_entry_points(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        exec_repo = ExecutionRepository(session)
        eps = await exec_repo.list_entry_points_by_repo(repository_id)
        if not eps:
            await self.analyze_execution_flows(session, repository_id, user_id)
            eps = await exec_repo.list_entry_points_by_repo(repository_id)

        return [
            {
                "id": ep.id,
                "entry_type": ep.entry_type,
                "display_name": ep.display_name,
                "file_path": ep.file_path,
                "symbol_name": ep.symbol_name,
                "route_path": ep.route_path,
                "http_method": ep.http_method,
                "line_number": ep.line_number,
                "confidence": ep.confidence,
                "description": ep.description,
            }
            for ep in eps
        ]

    async def get_symbol_calls(
        self,
        session: AsyncSession,
        repository_id: str,
        symbol_id: str,
    ) -> Dict[str, Any]:
        exec_repo = ExecutionRepository(session)
        calls_dict = await exec_repo.list_calls_for_symbol(repository_id, symbol_id)

        def map_call(c: CodeCall) -> Dict[str, Any]:
            return {
                "id": c.id,
                "caller_name": c.caller_name,
                "callee_name": c.callee_name,
                "caller_file_path": c.caller_file_path,
                "callee_file_path": c.callee_file_path,
                "line_number": c.line_number,
                "call_type": c.call_type,
                "resolution_status": c.resolution_status,
                "confidence": c.confidence,
                "arguments": json.loads(c.arguments_json) if c.arguments_json else [],
                "evidence": c.evidence,
            }

        return {
            "symbol_id": symbol_id,
            "incoming": [map_call(c) for c in calls_dict["incoming"]],
            "outgoing": [map_call(c) for c in calls_dict["outgoing"]],
        }

    async def trace_execution_path(
        self,
        session: AsyncSession,
        repository_id: str,
        source_symbol_id: str,
        target_symbol_id: str,
    ) -> Dict[str, Any]:
        """Finds shortest execution call path from source_symbol_id to target_symbol_id using BFS."""
        exec_repo = ExecutionRepository(session)
        all_calls = await exec_repo.list_calls_by_repo(repository_id)

        adj: Dict[str, List[CodeCall]] = defaultdict(list)
        for c in all_calls:
            if c.caller_symbol_id and c.callee_symbol_id:
                adj[c.caller_symbol_id].append(c)

        queue = deque([(source_symbol_id, [])])
        visited = {source_symbol_id}

        while queue:
            curr, path = queue.popleft()
            if curr == target_symbol_id:
                steps = []
                for idx, c in enumerate(path):
                    steps.append({
                        "step": idx + 1,
                        "from_symbol": c.caller_name or c.caller_symbol_id,
                        "to_symbol": c.callee_name or c.callee_symbol_id,
                        "call_type": c.call_type,
                        "line_number": c.line_number,
                        "evidence": c.evidence,
                    })
                return {
                    "source_symbol_id": source_symbol_id,
                    "target_symbol_id": target_symbol_id,
                    "path_found": True,
                    "path_length": len(path),
                    "steps": steps,
                }

            for edge in adj.get(curr, []):
                nxt = edge.callee_symbol_id
                if nxt and nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, path + [edge]))

        return {
            "source_symbol_id": source_symbol_id,
            "target_symbol_id": target_symbol_id,
            "path_found": False,
            "path_length": 0,
            "steps": [],
        }

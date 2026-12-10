import json
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Query,
    UploadFile,
    status,
)
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.config import settings
from app.core.crypto import decrypt_secret
from app.core.exceptions import (
    BadRequestException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.core.logging import logger
from app.db.session import get_db
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.user import User
from app.repositories.code_intelligence_repository import CodeIntelligenceRepository
from app.repositories.file_repository import FileRepository
from app.repositories.github_connection_repository import GitHubConnectionRepository
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.repository_repository import RepositoryRepository
from app.schemas.repository import (
    FileContentSymbolItem,
    IngestionJobResponse,
    RepositoryBranchResponse,
    RepositoryCreate,
    RepositoryFileContentResponse,
    RepositoryFileNode,
    RepositoryLanguageResponse,
    RepositoryManifestResponse,
    RepositoryOverviewResponse,
    RepositoryResponse,
    RepositorySnapshotResponse,
    RepositoryUpdate,
)
from app.schemas.token import MessageResponse
from app.services.detection_service import TechnologyDetectionService
from app.services.discovery_service import DiscoveryService
from app.services.github_app_service import GitHubAppService
from app.services.github_service import GitHubService
from app.services.ingestion_service import IngestionService
from app.services.rate_limit_service import authenticated_rate_limit_dependency
from app.services.snapshot_history_service import SnapshotHistoryService
from app.services.usage_service import QuotaUsageService
from app.services.workspace_service import WorkspaceService
from app.services.zip_service import ZipService

router = APIRouter()
workspace_service = WorkspaceService()
ingestion_service = IngestionService(workspace_service)


def _serialize_repository(repo: Repository) -> RepositoryResponse:
    insp = sa_inspect(repo)
    if "languages" in insp.unloaded:
        raw_langs = []
    else:
        raw_langs = list(repo.languages or [])
    sorted_langs = sorted(raw_langs, key=lambda l: (l.byte_count, l.percentage), reverse=True)
    primary = TechnologyDetectionService.determine_primary_language(sorted_langs)
    return RepositoryResponse(
        id=repo.id,
        owner_id=repo.owner_id,
        name=repo.name,
        owner=repo.owner,
        repository_url=repo.repository_url,
        source_type=repo.source_type,
        default_branch=repo.default_branch,
        current_commit_sha=repo.current_commit_sha,
        visibility=repo.visibility,
        status=repo.status,
        description=repo.description,
        size_bytes=repo.size_bytes,
        file_count=repo.file_count,
        folder_count=repo.folder_count,
        is_archived=repo.is_archived,
        last_analyzed_at=repo.last_analyzed_at,
        created_at=repo.created_at,
        updated_at=repo.updated_at,
        primary_language=primary,
        languages=[RepositoryLanguageResponse.model_validate(l) for l in sorted_langs],
    )


@router.get(
    "",
    response_model=List[RepositoryResponse],
    summary="List repositories",
    description="Retrieves all repositories owned by the currently authenticated user.",
)
async def list_repositories(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[RepositoryResponse]:
    repo_repository = RepositoryRepository(db)
    repos = await repo_repository.list_by_owner(current_user.id)
    return [_serialize_repository(r) for r in repos]


@router.post(
    "",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Connect repository",
    description="Connects and triggers background ingestion for a public or private GitHub repository.",
)
async def create_repository(
    payload: RepositoryCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(
        authenticated_rate_limit_dependency(
            scope="repository_ingest",
            limit_attr="RATE_LIMIT_INGEST_PER_WINDOW",
            default_limit=20,
            fail_open=False,
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> RepositoryResponse:
    repo_repository = RepositoryRepository(db)

    # Validate URL and extract owner & name
    owner, repo_name = GitHubService.parse_github_url(payload.repository_url)
    owner = payload.owner or owner
    repo_name = payload.name or repo_name
    canonical_url = f"https://github.com/{owner}/{repo_name}"

    # Check for duplicate registration for this user
    existing = await repo_repository.get_by_owner_and_url(current_user.id, canonical_url)
    if existing:
        raise ConflictException(f"Repository '{owner}/{repo_name}' is already connected.")

    # Enforce per-user repository & ingestion quotas under per-user lock
    async with QuotaUsageService.get_user_lock(current_user.id):
        await QuotaUsageService.check_repository_creation_quota(db, current_user.id)
        await QuotaUsageService.check_ingestion_and_concurrency_quota(db, current_user.id)

        # Determine branch and visibility
        branch = payload.branch or payload.default_branch or "main"
        source_type = payload.source_type or "github_public"
        visibility = "private" if (payload.is_private or source_type == "github_private") else "public"

        new_repo = Repository(
            owner_id=current_user.id,
            name=repo_name,
            owner=owner,
            repository_url=canonical_url,
            source_type=source_type,
            default_branch=branch,
            visibility=visibility,
            status="connected",
            description=payload.description,
        )
        saved_repo = await repo_repository.create(new_repo)
        await QuotaUsageService.record_repository_created(db, current_user.id)

        # Create durable ingestion job
        job = await ingestion_service.create_job(
            db,
            saved_repo.id,
            "Pending GitHub acquisition",
            user_id=current_user.id,
            operation_type="ingest",
        )
        await db.commit()

    # Launch inline fallback only when enabled (dedicated Render worker polls DB otherwise)
    if settings.INGESTION_INLINE_FALLBACK:
        background_tasks.add_task(
            ingestion_service.run_pipeline,
            repository_id=saved_repo.id,
            job_id=job.id,
            user_id=current_user.id,
        )

    return _serialize_repository(saved_repo)


@router.post(
    "/upload",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload repository ZIP archive",
    description="Uploads a ZIP archive, validates its structure, and starts background ingestion.",
)
async def upload_repository_zip(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    current_user: User = Depends(
        authenticated_rate_limit_dependency(
            scope="repository_ingest",
            limit_attr="RATE_LIMIT_INGEST_PER_WINDOW",
            default_limit=20,
            fail_open=False,
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> RepositoryResponse:
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise BadRequestException("Uploaded file must be a .zip archive.")

    # Stream file into temporary storage while checking size limit
    temp_dir = workspace_service.create_temp_dir("upload_")
    safe_filename = f"upload_{uuid.uuid4().hex}.zip"
    temp_file_path = temp_dir / safe_filename

    total_bytes = 0
    max_bytes = settings.MAX_UPLOAD_SIZE_BYTES

    try:
        with open(temp_file_path, "wb") as out_file:
            while chunk := await file.read(65536):
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise BadRequestException(
                        f"Uploaded ZIP exceeds maximum limit of {max_bytes // (1024 * 1024)} MB."
                    )
                out_file.write(chunk)
    except Exception as e:
        workspace_service.cleanup_temp_dir(temp_dir)
        if isinstance(e, BadRequestException):
            raise
        raise BadRequestException(f"Failed to receive uploaded file: {e}")

    # Validate ZIP header magic bytes
    try:
        with open(temp_file_path, "rb") as f:
            header = f.read(4)
            ZipService.validate_zip_header(header)
    except Exception as e:
        workspace_service.cleanup_temp_dir(temp_dir)
        raise BadRequestException(f"Invalid ZIP archive: {e}")

    try:
        QuotaUsageService.check_repository_size_quota(total_bytes)
    except Exception:
        workspace_service.cleanup_temp_dir(temp_dir)
        raise

    # Derive repository name
    repo_name = name or Path(file.filename).stem or f"archive_{uuid.uuid4().hex[:8]}"

    repo_repository = RepositoryRepository(db)
    try:
        async with QuotaUsageService.get_user_lock(current_user.id):
            await QuotaUsageService.check_repository_creation_quota(db, current_user.id)
            await QuotaUsageService.check_ingestion_and_concurrency_quota(db, current_user.id)

            new_repo = Repository(
                owner_id=current_user.id,
                name=repo_name,
                owner=current_user.full_name or "local",
                repository_url=f"local://zip/{file.filename}",
                source_type="zip_upload",
                default_branch="main",
                visibility="private",
                status="pending",
                description=description or f"Uploaded archive {file.filename}",
            )
            saved_repo = await repo_repository.create(new_repo)
            await QuotaUsageService.record_repository_created(db, current_user.id)

            job = await ingestion_service.create_job(
                db,
                saved_repo.id,
                "Pending archive extraction",
                user_id=current_user.id,
                operation_type="ingest",
                zip_file_path=str(temp_file_path),
            )
            await db.commit()
    except Exception:
        workspace_service.cleanup_temp_dir(temp_dir)
        raise

    # Launch inline fallback only when enabled (dedicated Render worker polls DB otherwise)
    if settings.INGESTION_INLINE_FALLBACK:
        background_tasks.add_task(
            ingestion_service.run_pipeline,
            repository_id=saved_repo.id,
            job_id=job.id,
            user_id=current_user.id,
            zip_file_path=temp_file_path,
        )

    return _serialize_repository(saved_repo)


@router.get(
    "/{repository_id}",
    response_model=RepositoryResponse,
    summary="Get repository details",
    description="Retrieves details of a specific repository owned by the user.",
)
async def get_repository(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RepositoryResponse:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")
    return _serialize_repository(repo)


@router.patch(
    "/{repository_id}",
    response_model=RepositoryResponse,
    summary="Update repository",
    description="Updates repository branch, name, description, or archived status.",
)
async def update_repository(
    repository_id: str,
    payload: RepositoryUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RepositoryResponse:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    if payload.name is not None:
        repo.name = payload.name
    if payload.default_branch is not None:
        repo.default_branch = payload.default_branch
    if payload.description is not None:
        repo.description = payload.description
    if payload.is_archived is not None:
        repo.is_archived = payload.is_archived

    updated = await repo_repository.update(repo)
    refreshed = await repo_repository.get_by_id(updated.id)
    if not refreshed:
        raise NotFoundException("Repository not found")
    return _serialize_repository(refreshed)


@router.delete(
    "/{repository_id}",
    response_model=MessageResponse,
    summary="Delete repository",
    description="Removes a connected repository from the platform and cleans up disk workspace.",
)
async def delete_repository(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    result = await QuotaUsageService.safe_delete_repository(
        db,
        current_user.id,
        repository_id,
        workspace_service,
    )
    if result.get("partial_storage_failure"):
        return MessageResponse(
            message="Repository deleted; remote storage cleanup partially failed and was queued for retry"
        )
    return MessageResponse(message="Repository successfully deleted")


@router.post(
    "/{repository_id}/sync",
    response_model=IngestionJobResponse,
    summary="Trigger repository re-ingestion",
    description="Queues and starts a re-ingestion job for an existing repository.",
)
async def sync_repository(
    repository_id: str,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(
        authenticated_rate_limit_dependency(
            scope="repository_sync",
            limit_attr="RATE_LIMIT_INGEST_PER_WINDOW",
            default_limit=20,
            fail_open=False,
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    if repo.source_type == "zip_upload":
        raise BadRequestException("ZIP-uploaded repositories cannot be re-synced from remote. Please upload a new archive.")

    async with QuotaUsageService.get_user_lock(current_user.id):
        await QuotaUsageService.check_ingestion_and_concurrency_quota(db, current_user.id)
        job = await ingestion_service.create_job(
            db,
            repo.id,
            "Re-sync requested",
            user_id=current_user.id,
            operation_type="sync",
            raise_on_duplicate=True,
        )
        await db.commit()

    if settings.INGESTION_INLINE_FALLBACK:
        background_tasks.add_task(
            ingestion_service.run_pipeline,
            repository_id=repo.id,
            job_id=job.id,
            user_id=current_user.id,
        )

    return IngestionJobResponse.model_validate(job)


@router.get(
    "/{repository_id}/jobs",
    response_model=List[IngestionJobResponse],
    summary="List ingestion jobs",
    description="Retrieves the ingestion job history and current progress for a repository.",
)
async def list_repository_jobs(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[IngestionJobResponse]:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    job_repo = IngestionJobRepository(db)
    jobs = await job_repo.list_for_repository(repository_id)
    return [IngestionJobResponse.model_validate(j) for j in jobs]


@router.get(
    "/{repository_id}/jobs/{job_id}",
    response_model=IngestionJobResponse,
    summary="Get ingestion job status",
    description="Returns the progress and status of a specific ingestion job.",
)
async def get_ingestion_job(
    repository_id: str,
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    job_repo = IngestionJobRepository(db)
    job = await job_repo.get_by_id(job_id)
    if not job or job.repository_id != repository_id:
        raise NotFoundException("Ingestion job not found")

    return IngestionJobResponse.model_validate(job)


@router.get(
    "/{repository_id}/branches",
    response_model=List[RepositoryBranchResponse],
    summary="List repository branches",
    description="Returns branches discovered for the repository.",
)
async def list_repository_branches(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[RepositoryBranchResponse]:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    file_repo = FileRepository(db)
    branches = await file_repo.list_branches_by_repo(repository_id)
    return [RepositoryBranchResponse.model_validate(b) for b in branches]


@router.get(
    "/{repository_id}/files",
    response_model=List[RepositoryFileNode],
    summary="Get repository file tree",
    description="Returns hierarchical file tree or lazy directory children representing the discovered repository codebase.",
)
async def get_repository_file_tree(
    repository_id: str,
    max_depth: Optional[int] = Query(None, ge=1, le=20, description="Optional maximum folder depth to return"),
    parent_path: Optional[str] = Query(
        None,
        max_length=1000,
        description="Optional parent folder path for lazy directory loading (empty string returns root children)",
    ),
    search: Optional[str] = Query(
        None,
        max_length=255,
        description="Optional case-insensitive path filter returning matching files and ancestor folders",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[RepositoryFileNode]:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    file_repo = FileRepository(db)

    if search is not None and search.strip():
        matching_files = await file_repo.list_files_by_search(repository_id, search.strip())
        return DiscoveryService.build_tree_from_files(matching_files)

    if parent_path is not None:
        normalized_parent = parent_path.replace("\\", "/").strip().strip("/")
        if "\x00" in normalized_parent or ".." in normalized_parent.split("/"):
            raise BadRequestException("Invalid folder path")
        if normalized_parent:
            scoped_files = await file_repo.list_files_by_prefix(repository_id, normalized_parent)
        else:
            scoped_files = await file_repo.list_files_by_repo(repository_id)
        return DiscoveryService.build_children_from_files(scoped_files, normalized_parent)

    files = await file_repo.list_files_by_repo(repository_id)
    folder_paths_with_children: Optional[set[str]] = None
    if max_depth is not None:
        folder_paths_with_children = set()
        filtered_files = []
        for f in files:
            parts = (f.path or "").replace("\\", "/").strip("/").split("/")
            if len(parts) <= max_depth:
                filtered_files.append(f)
            else:
                # Mark ancestor folders within max_depth as having deeper children
                for depth_idx in range(1, min(len(parts), max_depth + 1)):
                    folder_paths_with_children.add("/".join(parts[:depth_idx]))
        files = filtered_files
    tree = DiscoveryService.build_tree_from_files(
        files,
        folder_paths_with_children=folder_paths_with_children,
    )
    return tree


@router.get(
    "/{repository_id}/files/content",
    response_model=RepositoryFileContentResponse,
    summary="Get repository file content",
    description="Validates repository ownership and file path, then returns source code (bounded for safe rendering) along with extracted symbols and imports.",
)
async def get_repository_file_content(
    repository_id: str,
    path: str = Query(..., min_length=1, max_length=1000, description="Relative file path within the repository"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RepositoryFileContentResponse:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    # Normalize and validate relative path against traversal
    normalized_path = path.replace("\\", "/").strip().lstrip("/")
    if not normalized_path or normalized_path.startswith("/") or ".." in Path(normalized_path).parts:
        raise BadRequestException("Invalid file path")

    file_repo = FileRepository(db)
    file_record = await file_repo.get_file_by_path(repository_id, normalized_path)
    if not file_record:
        raise NotFoundException(f"File '{normalized_path}' not found in repository")
    if file_record.file_type != "file":
        raise BadRequestException(f"Path '{normalized_path}' is a folder, not a file")

    ci_repo = CodeIntelligenceRepository(db)
    symbols = await ci_repo.list_symbols_by_file(file_record.id)

    from app.models.code_import_export import CodeImportExport
    from app.models.code_dependency import CodeDependency
    imp_res = await db.execute(
        select(CodeImportExport.source_module)
        .where(
            CodeImportExport.file_id == file_record.id,
            CodeImportExport.statement_type == "import",
        )
        .distinct()
    )
    imports = [row[0] for row in imp_res.all() if row[0]]

    dep_res = await db.execute(
        select(CodeDependency.source_path, CodeDependency.target_path)
        .where(
            CodeDependency.repository_id == repository_id,
            CodeDependency.dependency_type == "internal",
            (
                (CodeDependency.source_file_id == file_record.id)
                | (CodeDependency.target_file_id == file_record.id)
            ),
        )
        .limit(40)
    )
    related_set: list[str] = []
    seen_related = {normalized_path}
    for src_p, tgt_p in dep_res.all():
        for candidate in (tgt_p, src_p):
            if candidate and candidate not in seen_related:
                seen_related.add(candidate)
                related_set.append(candidate)
                if len(related_set) >= 15:
                    break
        if len(related_set) >= 15:
            break

    symbol_items = [FileContentSymbolItem.model_validate(s) for s in symbols]

    if file_record.is_binary:
        return RepositoryFileContentResponse(
            id=file_record.id,
            repository_id=repository_id,
            path=file_record.path,
            name=file_record.name,
            language=file_record.language,
            size_bytes=file_record.size_bytes,
            is_binary=True,
            is_truncated=False,
            source_available=False,
            source_unavailable_reason="Binary file preview is disabled.",
            line_count=0,
            content="",
            symbols=symbol_items,
            imports=imports,
            related_files=related_set,
        )

    max_preview_bytes = 512 * 1024  # 512 KB cap for safe browser rendering
    max_preview_lines = 5000
    content = ""
    is_truncated = False
    is_binary = False
    source_available = False
    source_unavailable_reason: Optional[str] = None

    ws_path = workspace_service.get_repository_workspace_path(current_user.id, repository_id)
    target_path = (ws_path / normalized_path).resolve()
    try:
        target_path.relative_to(ws_path)
    except ValueError:
        raise BadRequestException("Invalid file path")

    if not target_path.is_file():
        snap_query = (
            select(RepositorySnapshot)
            .where(
                RepositorySnapshot.repository_id == repository_id,
                RepositorySnapshot.owner_id == current_user.id,
                RepositorySnapshot.status == "completed",
            )
            .order_by(RepositorySnapshot.completed_at.desc(), RepositorySnapshot.created_at.desc())
        )
        snaps = list((await db.execute(snap_query)).scalars().all())
        # Always hydrate main workspace from latest completed snapshot (never historical preview)
        preferred_snap = next(
            (s for s in snaps if repo.current_commit_sha and s.commit_sha == repo.current_commit_sha),
            snaps[0] if snaps else None,
        )
        snap_id = "baseline"
        expected_sha = None
        if preferred_snap:
            try:
                workspace_service.object_storage.validate_object_key(
                    preferred_snap.object_key,
                    expected_user_id=current_user.id,
                    expected_repository_id=repository_id,
                )
                snap_id = preferred_snap.commit_sha or "baseline"
                expected_sha = preferred_snap.checksum_sha256
            except Exception as snap_val_err:
                logger.warning("Snapshot key validation skipped: %s", snap_val_err)

        hydrated_ws = await workspace_service.ensure_workspace_hydrated(
            current_user.id,
            repository_id,
            snapshot_id=snap_id,
            expected_sha256=expected_sha,
        )
        target_path = (hydrated_ws / normalized_path).resolve()
        try:
            target_path.relative_to(hydrated_ws)
        except ValueError:
            raise BadRequestException("Invalid file path")

        # Handle legacy indexed paths that still include the GitHub zipball root folder (e.g. owner-repo-sha/...)
        if not target_path.is_file() and "/" in normalized_path:
            stripped_rel = normalized_path.split("/", 1)[1]
            candidate_path = (hydrated_ws / stripped_rel).resolve()
            try:
                candidate_path.relative_to(hydrated_ws)
                if candidate_path.is_file():
                    target_path = candidate_path
            except ValueError:
                pass

    if target_path.is_file():
        source_available = True
        with open(target_path, "rb") as fh:
            raw_bytes = fh.read(max_preview_bytes + 1)

        if len(raw_bytes) > max_preview_bytes:
            is_truncated = True
            raw_bytes = raw_bytes[:max_preview_bytes]

        if b"\x00" in raw_bytes[:8192]:
            is_binary = True
            source_available = False
            source_unavailable_reason = "Binary file preview is disabled."
        else:
            content = raw_bytes.decode("utf-8", errors="replace")
            lines = content.splitlines()
            if len(lines) > max_preview_lines:
                content = "\n".join(lines[:max_preview_lines])
                is_truncated = True
    else:
        # Fallback 1: reconstruct from indexed CodeChunks if ephemeral disk workspace was cleared
        from app.models.code_chunk import CodeChunk
        chunk_res = await db.execute(
            select(CodeChunk)
            .where(CodeChunk.file_id == file_record.id)
            .order_by(CodeChunk.chunk_index.asc())
        )
        chunks = list(chunk_res.scalars().all())
        if chunks:
            content = "\n".join(c.content for c in chunks)
            source_available = True
        elif repo.source_type.startswith("github") and repo.repository_url:
            # Fallback 2: fetch raw file on-demand from GitHub (using GitHub App token or legacy OAuth/PAT) and cache
            try:
                gh_owner, gh_repo = GitHubService.parse_github_url(repo.repository_url)
                ref = repo.current_commit_sha or repo.default_branch or "main"

                async def _fetch_raw(token: Optional[str]) -> Optional[bytes]:
                    raw = await GitHubService.get_raw_file_content(
                        gh_owner,
                        gh_repo,
                        normalized_path,
                        ref=ref,
                        access_token=token,
                    )
                    if raw is None and "/" in normalized_path:
                        first_seg, rest_path = normalized_path.split("/", 1)
                        if first_seg.lower().startswith(f"{gh_owner.lower()}-{gh_repo.lower()}-"):
                            raw = await GitHubService.get_raw_file_content(
                                gh_owner,
                                gh_repo,
                                rest_path,
                                ref=ref,
                                access_token=token,
                            )
                    return raw

                raw_bytes = await GitHubAppService.execute_with_token_refresh(
                    db, current_user.id, _fetch_raw
                )
                if raw_bytes is not None:
                    if len(raw_bytes) > max_preview_bytes:
                        is_truncated = True
                        raw_bytes = raw_bytes[:max_preview_bytes]
                    if b"\x00" in raw_bytes[:8192]:
                        is_binary = True
                        source_available = False
                        source_unavailable_reason = "Binary file preview is disabled."
                    else:
                        content = raw_bytes.decode("utf-8", errors="replace")
                        lines = content.splitlines()
                        if len(lines) > max_preview_lines:
                            content = "\n".join(lines[:max_preview_lines])
                            is_truncated = True
                        source_available = True
                        try:
                            target_path.parent.mkdir(parents=True, exist_ok=True)
                            target_path.write_bytes(raw_bytes)
                        except Exception:
                            pass
                else:
                    source_unavailable_reason = (
                        "File could not be retrieved from local storage or GitHub. "
                        "If this is a private repository, connect GitHub in Settings or re-sync."
                    )
            except Exception as gh_err:
                logger.warning("On-demand GitHub file fetch failed for %s: %s", normalized_path, gh_err)
                source_unavailable_reason = "On-demand GitHub retrieval failed. Re-sync the repository to restore files."
        else:
            source_unavailable_reason = (
                "Raw source file is no longer on ephemeral disk and no durable snapshot is cached. "
                "Re-upload or re-sync the repository from Overview to restore full file contents."
            )

    line_count = len(content.splitlines()) if content else 0

    return RepositoryFileContentResponse(
        id=file_record.id,
        repository_id=repository_id,
        path=file_record.path,
        name=file_record.name,
        language=file_record.language,
        size_bytes=file_record.size_bytes,
        is_binary=is_binary,
        is_truncated=is_truncated,
        source_available=source_available,
        source_unavailable_reason=source_unavailable_reason,
        line_count=line_count,
        content=content,
        symbols=symbol_items,
        imports=imports,
        related_files=related_set,
    )


@router.get(
    "/{repository_id}/overview",
    response_model=RepositoryOverviewResponse,
    summary="Get repository overview",
    description="Returns aggregate repository statistics including languages, manifests, and branches.",
)
async def get_repository_overview(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RepositoryOverviewResponse:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_with_details(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    branches = sorted(repo.branches or [], key=lambda b: b.name)
    languages = sorted(repo.languages or [], key=lambda l: l.percentage, reverse=True)
    manifests = sorted(repo.manifests or [], key=lambda m: m.file_path)
    jobs = sorted(
        repo.ingestion_jobs or [],
        key=lambda j: j.created_at,
        reverse=True,
    )
    latest_job = jobs[0] if jobs else None

    manifest_responses = []
    for m in manifests:
        try:
            fw_list = json.loads(m.detected_frameworks)
        except Exception:
            fw_list = []
        manifest_responses.append(
            RepositoryManifestResponse(
                id=m.id,
                file_path=m.file_path,
                ecosystem=m.ecosystem,
                manifest_type=m.manifest_type,
                detected_frameworks=fw_list,
            )
        )

    return RepositoryOverviewResponse(
        repository=_serialize_repository(repo),
        available_branches=[RepositoryBranchResponse.model_validate(b) for b in branches],
        languages=[RepositoryLanguageResponse.model_validate(l) for l in languages],
        manifests=manifest_responses,
        latest_job=IngestionJobResponse.model_validate(latest_job) if latest_job else None,
        file_count=repo.file_count,
        folder_count=repo.folder_count,
        size_bytes=repo.size_bytes,
    )


@router.post(
    "/{repository_id}/languages/refresh",
    response_model=List[RepositoryLanguageResponse],
    summary="Refresh repository language detection",
    description="Recomputes multi-language distribution from tracked files and GitHub Languages API without overwriting reliable stats on failure.",
)
async def refresh_repository_languages(
    repository_id: str,
    current_user: User = Depends(
        authenticated_rate_limit_dependency(
            scope="repository_languages_refresh",
            limit_attr="RATE_LIMIT_ANALYSIS_PER_WINDOW",
            default_limit=60,
            fail_open=False,
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> List[RepositoryLanguageResponse]:
    repo_repository = RepositoryRepository(db)
    repo = await repo_repository.get_by_id(repository_id)
    if not repo:
        raise NotFoundException("Repository not found")
    if repo.owner_id != current_user.id:
        raise ForbiddenException("You do not have access to this repository")

    file_repo = FileRepository(db)
    files = await file_repo.list_files_by_repo(repository_id)

    github_languages: dict[str, int] = {}
    if repo.source_type.startswith("github") and repo.repository_url:
        try:
            owner, repo_name = GitHubService.parse_github_url(repo.repository_url)
            github_languages = await GitHubAppService.execute_with_token_refresh(
                db,
                current_user.id,
                lambda token: GitHubService.get_repository_languages(owner, repo_name, access_token=token),
                raise_on_error=False,
            )
        except Exception as exc:
            logger.warning("Language API refresh skipped for %s: %s", repository_id, exc)

    existing_langs = sorted(list(repo.languages or []), key=lambda l: l.byte_count, reverse=True)
    computed = TechnologyDetectionService.calculate_language_distribution(
        files,
        repository_id,
        github_languages=github_languages or None,
    )
    if not computed and existing_langs:
        return [RepositoryLanguageResponse.model_validate(l) for l in existing_langs]

    await file_repo.replace_languages(repository_id, computed)
    await db.commit()
    return [RepositoryLanguageResponse.model_validate(l) for l in computed]


@router.get(
    "/{repository_id}/snapshots",
    response_model=List[RepositorySnapshotResponse],
    summary="List repository storage snapshots",
    description="Returns persistent snapshot metadata, commit metadata, retention status, and storage usage for the repository.",
)
async def list_repository_snapshots(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[RepositorySnapshotResponse]:
    items = await SnapshotHistoryService.list_snapshots(db, current_user.id, repository_id)
    return [RepositorySnapshotResponse.model_validate(item) for item in items]


@router.get(
    "/{repository_id}/snapshots/{snapshot_id}",
    response_model=RepositorySnapshotResponse,
    summary="Get repository snapshot detail",
    description="Returns metadata and retention status for a single repository snapshot.",
)
async def get_repository_snapshot_detail(
    repository_id: str,
    snapshot_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RepositorySnapshotResponse:
    item = await SnapshotHistoryService.get_snapshot_detail(
        db, current_user.id, repository_id, snapshot_id
    )
    return RepositorySnapshotResponse.model_validate(item)


@router.post(
    "/{repository_id}/snapshots/{snapshot_id}/select",
    response_model=RepositorySnapshotResponse,
    summary="Select historical snapshot for file preview",
    description="Selects a historical completed snapshot as a read-only file-preview context in an isolated preview directory without modifying latest ingestion or derived intelligence.",
)
async def select_repository_snapshot(
    repository_id: str,
    snapshot_id: str,
    current_user: User = Depends(
        authenticated_rate_limit_dependency(
            scope="snapshot_select",
            limit_attr="RATE_LIMIT_ANALYSIS_PER_WINDOW",
            default_limit=60,
            fail_open=False,
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> RepositorySnapshotResponse:
    item = await SnapshotHistoryService.select_active_snapshot(
        db, current_user.id, repository_id, snapshot_id, workspace_service
    )
    return RepositorySnapshotResponse.model_validate(item)


@router.post(
    "/{repository_id}/snapshots/select-latest",
    summary="Return to latest snapshot preview context",
    description="Clears historical file-preview selection and returns to the latest ingested snapshot.",
)
async def clear_repository_snapshot_preview(
    repository_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await SnapshotHistoryService.clear_active_snapshot_preview(
        db, current_user.id, repository_id
    )


@router.get(
    "/{repository_id}/snapshots/{snapshot_id}/files/content",
    summary="Preview file content from a historical snapshot",
    description="Retrieves file content exclusively from the selected historical snapshot's isolated preview workspace. Never falls back to the latest workspace.",
)
async def get_historical_snapshot_file_content(
    repository_id: str,
    snapshot_id: str,
    path: str = Query(..., description="Relative file path within the historical snapshot"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await SnapshotHistoryService.get_historical_snapshot_file_content(
        db,
        current_user.id,
        repository_id,
        snapshot_id,
        path,
        workspace_service,
    )


@router.post(
    "/{repository_id}/snapshots/prune",
    summary="Evaluate or prune expired repository snapshots",
    description="Applies retention policy (dry_run=true by default) while protecting the latest, active, and in-flight snapshots.",
)
async def prune_repository_snapshots(
    repository_id: str,
    dry_run: bool = Query(True, description="Preview eligible snapshots without deleting"),
    current_user: User = Depends(
        authenticated_rate_limit_dependency(
            scope="snapshot_prune",
            limit_attr="RATE_LIMIT_ANALYSIS_PER_WINDOW",
            default_limit=60,
            fail_open=False,
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await SnapshotHistoryService.prune_snapshots(
        db,
        current_user.id,
        repository_id,
        workspace_service,
        dry_run=dry_run,
    )

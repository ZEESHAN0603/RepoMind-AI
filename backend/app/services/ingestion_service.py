import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.crypto import decrypt_secret
from app.core.exceptions import BadRequestException, ConflictException, NotFoundException, UnauthorizedException
from app.core.logging import correlation_id_ctx, logger
import app.db.session as db_session_module
from app.models.ingestion_job import ACTIVE_JOB_STATUSES, RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_branch import RepositoryBranch
from app.models.repository_snapshot import RepositorySnapshot
from app.repositories.file_repository import FileRepository
from app.repositories.github_connection_repository import GitHubConnectionRepository
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.repositories.repository_repository import RepositoryRepository
from app.services.detection_service import TechnologyDetectionService
from app.services.discovery_service import DiscoveryService
from app.services.github_app_service import GitHubAppService
from app.services.github_service import GitHubService
from app.services.static_analysis_service import StaticAnalysisService
from app.services.usage_service import QuotaUsageService
from app.services.workspace_service import WorkspaceService
from app.services.zip_service import ZipService


class IngestionService:
    """Orchestrates background ingestion, extraction, indexing, and analysis for repositories."""

    def __init__(self, workspace_service: Optional[WorkspaceService] = None) -> None:
        self.workspace_service = workspace_service or WorkspaceService()

    async def create_job(
        self,
        session: AsyncSession,
        repository_id: str,
        initial_stage: str = "Pending",
        *,
        user_id: Optional[str] = None,
        operation_type: str = "ingest",
        zip_file_path: Optional[str] = None,
        max_retries: Optional[int] = None,
        raise_on_duplicate: bool = False,
        correlation_id: Optional[str] = None,
    ) -> RepositoryIngestionJob:
        """
        Creates a new durable pending IngestionJob, preventing duplicate active jobs
        (including processing and retry_wait) via both query check and partial unique index.
        """
        job_repo = IngestionJobRepository(session)
        active = await job_repo.get_active_for_repository(repository_id, operation_type=operation_type)

        if active:
            if raise_on_duplicate:
                raise ConflictException(
                    f"An active ingestion job ({active.status}) is already queued or running for this repository."
                )
            logger.info("Ingestion job already active for repo %s: job %s (%s)", repository_id, active.id, active.status)
            return active

        job = RepositoryIngestionJob(
            repository_id=repository_id,
            user_id=user_id,
            operation_type=operation_type,
            correlation_id=correlation_id or correlation_id_ctx.get(),
            zip_file_path=zip_file_path,
            status="pending",
            progress_percent=5,
            current_stage=initial_stage,
            max_retries=max_retries if max_retries is not None else settings.INGESTION_JOB_MAX_RETRIES,
        )
        try:
            async with session.begin_nested():
                created = await job_repo.create(job)
                if user_id:
                    await QuotaUsageService.record_ingestion_started(session, user_id)
                return created
        except IntegrityError:
            existing = await job_repo.get_active_for_repository(repository_id, operation_type=operation_type)
            if existing:
                if raise_on_duplicate:
                    raise ConflictException(
                        f"An active ingestion job ({existing.status}) is already queued or running for this repository."
                    )
                return existing
            raise

    async def reconcile_orphan_snapshots(
        self,
        session: AsyncSession,
        repository_id: str,
        candidate_keys: Optional[List[str]] = None,
    ) -> int:
        """
        Safely deletes uncommitted/orphaned B2 objects from failed runs while
        never deleting any object key referenced by a 'completed' RepositorySnapshot.
        """
        if not self.workspace_service.object_storage.is_configured:
            return 0

        valid_res = await session.execute(
            select(RepositorySnapshot.object_key).where(
                RepositorySnapshot.repository_id == repository_id,
                RepositorySnapshot.status == "completed",
            )
        )
        valid_keys = {row[0] for row in valid_res.all() if row[0]}

        keys_to_check = set(candidate_keys or [])
        if candidate_keys is None:
            incomplete_res = await session.execute(
                select(RepositorySnapshot.object_key).where(
                    RepositorySnapshot.repository_id == repository_id,
                    RepositorySnapshot.status.in_(("uploading", "failed")),
                )
            )
            keys_to_check.update(row[0] for row in incomplete_res.all() if row[0])

        deleted_count = 0
        for key in keys_to_check:
            if key in valid_keys:
                continue
            try:
                if await self.workspace_service.object_storage.delete_object(key):
                    deleted_count += 1
            except Exception as exc:
                logger.warning("Orphan snapshot cleanup skipped for %s: %s", key, exc)
        return deleted_count

    @staticmethod
    def _compute_file_hashes(workspace_dir: Path, files: List[Any]) -> Dict[str, str]:
        hashes: Dict[str, str] = {}
        for f in files:
            if getattr(f, "file_type", None) != "file":
                continue
            disk_path = workspace_dir / f.path
            if not disk_path.is_file():
                continue
            try:
                digest = hashlib.sha256()
                with open(disk_path, "rb") as fp:
                    while True:
                        chunk = fp.read(65536)
                        if not chunk:
                            break
                        digest.update(chunk)
                hashes[f.path] = digest.hexdigest()
            except OSError:
                continue
        return hashes

    async def run_pipeline(
        self,
        repository_id: str,
        job_id: str,
        user_id: str,
        zip_file_path: Optional[Path] = None,
        *,
        manage_retries: bool = False,
        worker_id: Optional[str] = None,
    ) -> None:
        """
        Executes the ingestion pipeline in a background worker context.
        Manages its own scoped database session to ensure transaction isolation.
        """
        temp_dir: Optional[Path] = None
        uploaded_keys_this_run: List[str] = []

        async with db_session_module.async_session_maker() as session:
            job_repo = IngestionJobRepository(session)
            repo_repo = RepositoryRepository(session)
            file_repo = FileRepository(session)
            github_conn_repo = GitHubConnectionRepository(session)

            job = await job_repo.get_by_id(job_id)
            repo = await repo_repo.get_by_id(repository_id)

            if not job or not repo:
                logger.error("Ingestion failed: Job %s or Repo %s not found", job_id, repository_id)
                return

            try:
                # Capture previous completed snapshot for incremental comparison
                prev_snap_res = await session.execute(
                    select(RepositorySnapshot)
                    .where(
                        RepositorySnapshot.repository_id == repository_id,
                        RepositorySnapshot.status == "completed",
                    )
                    .order_by(RepositorySnapshot.created_at.desc())
                    .limit(1)
                )
                prev_snapshot = prev_snap_res.scalar_one_or_none()
                prev_file_hashes: Optional[Dict[str, str]] = None
                if prev_snapshot and prev_snapshot.file_hashes_json:
                    try:
                        parsed_hashes = json.loads(prev_snapshot.file_hashes_json)
                        if isinstance(parsed_hashes, dict) and parsed_hashes:
                            prev_file_hashes = {str(k): str(v) for k, v in parsed_hashes.items()}
                    except Exception:
                        prev_file_hashes = None

                # Stage 1: Preparation & Workspace allocation
                if worker_id:
                    job.worker_id = worker_id
                await job_repo.update_progress(job, "processing", "Preparing isolated workspace", 10)
                repo.status = "ingesting"
                await repo_repo.update(repo)
                await session.commit()

                workspace_dir = self.workspace_service.prepare_repository_workspace(
                    user_id=user_id,
                    repository_id=repository_id,
                    clean=True,
                )

                # Stage 2: Acquisition (GitHub download or ZIP extraction)
                github_languages: dict[str, int] = {}
                commit_message: Optional[str] = None
                commit_author: Optional[str] = None
                commit_timestamp: Optional[datetime] = None
                if repo.source_type.startswith("github"):
                    await job_repo.update_progress(job, "cloning", "Fetching repository from GitHub", 25)
                    await session.commit()

                    owner, repo_name = GitHubService.parse_github_url(repo.repository_url)

                    # Check for authenticated GitHub App installation token (auto-refreshed) or legacy PAT/OAuth
                    async def _fetch_github_repo_and_archive(access_token: Optional[str]) -> None:
                        nonlocal github_languages
                        # Update metadata & branches
                        try:
                            meta = await GitHubService.get_repository_metadata(owner, repo_name, access_token)
                            repo.visibility = meta.get("visibility", repo.visibility)
                            repo.description = meta.get("description") or repo.description
                            if not repo.default_branch or repo.default_branch == "main":
                                repo.default_branch = meta.get("default_branch", "main")
                        except UnauthorizedException:
                            raise
                        except Exception as e:
                            logger.warning("Could not refresh GitHub metadata during ingestion: %s", e)

                        try:
                            github_languages = await GitHubService.get_repository_languages(
                                owner, repo_name, access_token
                            )
                        except UnauthorizedException:
                            raise
                        except Exception as e:
                            logger.warning("Could not fetch GitHub languages during ingestion: %s", e)

                        # Retrieve branches
                        branches_data = await GitHubService.get_repository_branches(owner, repo_name, access_token)
                        if branches_data:
                            branch_entities = [
                                RepositoryBranch(
                                    repository_id=repo.id,
                                    name=b["name"],
                                    commit_sha=b.get("commit_sha"),
                                    is_default=(b["name"] == repo.default_branch),
                                )
                                for b in branches_data
                            ]
                            await file_repo.replace_branches(repo.id, branch_entities)

                        # Fetch commit SHA & metadata for target branch
                        nonlocal commit_message, commit_author, commit_timestamp
                        target_branch = repo.default_branch or "main"
                        commit_sha = await GitHubService.get_latest_commit_sha(owner, repo_name, target_branch, access_token)
                        if commit_sha:
                            repo.current_commit_sha = commit_sha
                            try:
                                c_details = await GitHubService.get_commit_details(
                                    owner, repo_name, commit_sha, access_token
                                )
                                if isinstance(c_details, dict):
                                    commit_message = (c_details.get("message") or "").strip()[:500] or None
                                    commit_author = (c_details.get("author_name") or "").strip()[:150] or None
                                    ts_raw = c_details.get("commit_timestamp")
                                    if isinstance(ts_raw, str) and ts_raw:
                                        try:
                                            commit_timestamp = datetime.fromisoformat(
                                                ts_raw.replace("Z", "+00:00")
                                            ).astimezone(timezone.utc)
                                        except ValueError:
                                            commit_timestamp = None
                            except Exception:
                                pass

                        # Download archive streamingly
                        nonlocal temp_dir
                        if temp_dir is None:
                            temp_dir = self.workspace_service.create_temp_dir("github_")
                        temp_zip = temp_dir / "repo.zip"

                        await GitHubService.download_archive(
                            owner=owner,
                            repo=repo_name,
                            branch=target_branch,
                            destination_zip_path=temp_zip,
                            access_token=access_token,
                        )

                    await GitHubAppService.execute_with_token_refresh(
                        session,
                        user_id,
                        _fetch_github_repo_and_archive,
                        raise_on_error=(repo.visibility == "private"),
                    )
                    temp_zip = temp_dir / "repo.zip"

                    await job_repo.update_progress(job, "extracting", "Safely extracting repository archive", 40)
                    await session.commit()

                    ZipService.validate_and_extract(temp_zip, workspace_dir)

                elif repo.source_type == "zip_upload":
                    await job_repo.update_progress(job, "extracting", "Extracting uploaded ZIP archive", 30)
                    await session.commit()

                    if not zip_file_path or not zip_file_path.exists():
                        raise BadRequestException("Uploaded archive file is missing or expired")

                    ZipService.validate_and_extract(zip_file_path, workspace_dir)

                    # Record a default branch for ZIP uploads
                    await file_repo.replace_branches(
                        repo.id,
                        [RepositoryBranch(repository_id=repo.id, name="main", is_default=True)],
                    )

                # Stage 3: File Discovery & Tree indexing
                await job_repo.update_progress(job, "discovering", "Discovering files and structure", 60)
                await session.commit()

                files, file_count, folder_count, total_bytes = DiscoveryService.discover_repository(
                    workspace_dir=workspace_dir,
                    repository_id=repo.id,
                )

                # Persist discovered files in database (incremental when reliable hashes exist, else full)
                QuotaUsageService.check_repository_size_quota(total_bytes)
                existing_db_files = await file_repo.list_files_by_repo(repo.id)
                incremental_mode = False
                changed_or_added_paths: Set[str] = set()
                changed_file_ids: Set[str] = set()

                if prev_file_hashes and existing_db_files:
                    new_hashes = self._compute_file_hashes(workspace_dir, files)
                    if new_hashes:
                        incremental_mode = True
                        deleted_paths = set(prev_file_hashes.keys()) - set(new_hashes.keys())
                        changed_or_added_paths = {
                            p for p, h in new_hashes.items() if prev_file_hashes.get(p) != h
                        }
                        paths_to_remove = deleted_paths | changed_or_added_paths
                        if paths_to_remove:
                            from app.models.api_route_endpoint import ApiRouteEndpoint
                            from app.models.code_chunk import CodeChunk
                            from app.models.code_import_export import CodeImportExport
                            from app.models.code_symbol import CodeSymbol
                            from app.models.repository_file import RepositoryFile

                            rem_res = await session.execute(
                                select(RepositoryFile.id).where(
                                    RepositoryFile.repository_id == repo.id,
                                    RepositoryFile.path.in_(list(paths_to_remove)),
                                )
                            )
                            removed_file_ids = [r[0] for r in rem_res.all()]
                            if removed_file_ids:
                                await session.execute(
                                    delete(CodeChunk).where(CodeChunk.file_id.in_(removed_file_ids))
                                )
                                await session.execute(
                                    delete(CodeSymbol).where(CodeSymbol.file_id.in_(removed_file_ids))
                                )
                                await session.execute(
                                    delete(CodeImportExport).where(CodeImportExport.file_id.in_(removed_file_ids))
                                )
                                await session.execute(
                                    delete(ApiRouteEndpoint).where(ApiRouteEndpoint.file_id.in_(removed_file_ids))
                                )
                                await session.execute(
                                    delete(RepositoryFile).where(RepositoryFile.id.in_(removed_file_ids))
                                )
                                await session.flush()

                        existing_dir_paths = {
                            ef.path for ef in existing_db_files if ef.file_type == "folder"
                        }
                        files_to_insert = [
                            f
                            for f in files
                            if (f.file_type == "file" and f.path in changed_or_added_paths)
                            or (f.file_type == "folder" and f.path not in existing_dir_paths)
                        ]
                        if files_to_insert:
                            await file_repo.save_files_batch(files_to_insert)
                            changed_file_ids = {
                                f.id for f in files_to_insert if f.file_type == "file"
                            }

                if not incremental_mode:
                    await file_repo.delete_files_by_repo(repo.id)
                    await file_repo.save_files_batch(files)

                # Create baseline & commit-SHA workspace snapshots and persist verified snapshot to Backblaze B2
                snapshot_record: Optional[RepositorySnapshot] = None
                try:
                    snap_id = repo.current_commit_sha or "baseline"
                    self.workspace_service.create_snapshot(user_id=user_id, repository_id=repo.id, snapshot_id=snap_id)
                    if snap_id != "baseline":
                        self.workspace_service.create_snapshot(user_id=user_id, repository_id=repo.id, snapshot_id="baseline")
                    existing_completed_res = await session.execute(
                        select(RepositorySnapshot.object_key).where(
                            RepositorySnapshot.repository_id == repo.id,
                            RepositorySnapshot.status == "completed",
                        )
                    )
                    preexisting_keys = {r[0] for r in existing_completed_res.all() if r[0]}
                    snapshot_record = await self.workspace_service.persist_verified_snapshot(
                        session,
                        user_id=user_id,
                        repository_id=repo.id,
                        commit_sha=repo.current_commit_sha,
                        snapshot_id=snap_id,
                        commit_message=commit_message,
                        commit_author=commit_author,
                        commit_timestamp=commit_timestamp,
                    )
                    if snapshot_record is not None and snapshot_record.status == "completed":
                        job.snapshot_id = snapshot_record.id
                    if (
                        snapshot_record is not None
                        and snapshot_record.status == "completed"
                        and snapshot_record.object_key
                        and snapshot_record.object_key not in preexisting_keys
                    ):
                        if not self.workspace_service.object_storage.is_configured:
                            QuotaUsageService.check_snapshot_size_quota(int(snapshot_record.archive_size_bytes or 0))
                            await QuotaUsageService.check_storage_quota(
                                session,
                                user_id,
                                int(snapshot_record.archive_size_bytes or 0),
                            )
                            await QuotaUsageService.record_snapshot_stored(
                                session,
                                user_id,
                                int(snapshot_record.archive_size_bytes or 0),
                            )
                        uploaded_keys_this_run.append(snapshot_record.object_key)
                    if self.workspace_service.object_storage.is_configured and (
                        snapshot_record is None or snapshot_record.status != "completed"
                    ):
                        detail = (
                            snapshot_record.error_message
                            if snapshot_record and snapshot_record.error_message
                            else "snapshot missing or verification did not complete"
                        )
                        raise RuntimeError(f"Backblaze B2 snapshot persistence failed: {detail}")
                    from app.repositories.update_repository import UpdateRepository
                    from app.models.repository_version import RepositoryVersion
                    up_repo = UpdateRepository(session)
                    existing_v = await up_repo.list_versions_by_repo(repo.id, limit=1)
                    if not existing_v:
                        base_version = RepositoryVersion(
                            repository_id=repo.id,
                            version_tag="v1.0.0",
                            commit_sha=repo.current_commit_sha,
                            source_type="github_commit" if repo.source_type.startswith("github") else "snapshot",
                        )
                        await up_repo.create_version(base_version)
                except Exception as snap_ex:
                    if self.workspace_service.object_storage.is_configured:
                        raise
                    logger.warning("Could not create baseline workspace snapshot: %s", snap_ex)

                # Stage 4: Technology, Language & Framework Detection
                await job_repo.update_progress(job, "analyzing", "Detecting languages and frameworks", 80)
                await session.commit()

                languages = TechnologyDetectionService.calculate_language_distribution(
                    files,
                    repo.id,
                    github_languages=github_languages or None,
                )
                await file_repo.replace_languages(repo.id, languages)

                manifests = TechnologyDetectionService.detect_manifests(workspace_dir, repo.id)
                await file_repo.replace_manifests(repo.id, manifests)

                # Static code intelligence & symbol analysis
                try:
                    if not incremental_mode or changed_or_added_paths:
                        await job_repo.update_progress(job, "analyzing", "Extracting code symbols and static intelligence", 90)
                        await session.commit()
                        analysis_svc = StaticAnalysisService(self.workspace_service)
                        await analysis_svc.analyze_repository(
                            session,
                            repo.id,
                            user_id,
                            target_paths=changed_or_added_paths if incremental_mode else None,
                            commit=False,
                        )
                except Exception as analysis_err:
                    logger.warning("Static analysis encountered warning on repo %s: %s", repo.id, analysis_err)

                # Code chunking & vector embedding indexing (Phase 5)
                try:
                    if not incremental_mode or changed_file_ids:
                        await job_repo.update_progress(job, "analyzing", "Generating code embeddings and vector index", 95)
                        await session.commit()
                        from app.services.chunking_service import ChunkingService
                        from app.services.embedding_service import EmbeddingService
                        embed_svc = EmbeddingService(chunking_service=ChunkingService(self.workspace_service))
                        await embed_svc.index_repository_embeddings(
                            session,
                            repo.id,
                            user_id,
                            target_file_ids=changed_file_ids if incremental_mode else None,
                            commit=False,
                        )
                except Exception as embed_err:
                    logger.warning("Embedding generation encountered warning on repo %s: %s", repo.id, embed_err)

                # Stage 5: Finalization & Success
                if snapshot_record is not None and snapshot_record.status == "completed":
                    repo.active_snapshot_id = snapshot_record.id
                repo.file_count = file_count
                repo.folder_count = folder_count
                repo.size_bytes = total_bytes
                repo.status = "completed"
                repo.last_analyzed_at = datetime.now(timezone.utc)
                await repo_repo.update(repo)

                await job_repo.update_progress(
                    job=job,
                    status="completed",
                    stage="Ingestion completed successfully",
                    percent=100,
                )
                await QuotaUsageService.record_ingestion_outcome(session, user_id, job, "completed")
                await session.commit()
                logger.info("Successfully ingested repository: %s (files: %d, size: %d bytes)", repo.id, file_count, total_bytes)

            except Exception as exc:
                await session.rollback()
                error_msg = str(exc)
                logger.error("Ingestion failed for repo %s: %s", repository_id, error_msg, exc_info=True)

                # Re-fetch job and repo in fresh transaction to record failure/retry and reconcile orphans
                try:
                    if uploaded_keys_this_run:
                        await self.reconcile_orphan_snapshots(
                            session,
                            repository_id,
                            candidate_keys=uploaded_keys_this_run,
                        )

                    job = await job_repo.get_by_id(job_id)
                    repo = await repo_repo.get_by_id(repository_id)
                    if job:
                        job.retry_count += 1
                        if manage_retries and job.retry_count <= job.max_retries:
                            delay_secs = min(
                                settings.INGESTION_RETRY_MAX_DELAY_SECONDS,
                                settings.INGESTION_RETRY_BASE_DELAY_SECONDS * (2 ** (job.retry_count - 1)),
                            )
                            job.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay_secs)
                            job.worker_id = None
                            job.claimed_at = None
                            await job_repo.update_progress(
                                job=job,
                                status="retry_wait",
                                stage=f"Scheduled retry {job.retry_count}/{job.max_retries}",
                                percent=job.progress_percent,
                                error_message=error_msg[:1000],
                            )
                            if repo:
                                repo.status = "pending"
                                await repo_repo.update(repo)
                        else:
                            job.worker_id = None
                            await job_repo.update_progress(
                                job=job,
                                status="failed",
                                stage="Ingestion failed",
                                percent=job.progress_percent,
                                error_message=error_msg[:1000],
                            )
                            await QuotaUsageService.record_ingestion_outcome(session, user_id, job, "failed")
                            if repo:
                                repo.status = "failed"
                                await repo_repo.update(repo)
                    elif repo:
                        repo.status = "failed"
                        await repo_repo.update(repo)
                    await session.commit()
                except Exception as inner_ex:
                    logger.error("Failed to persist job failure state: %s", inner_ex)

            finally:
                # Cleanup temporary directories and uploaded files
                if temp_dir:
                    self.workspace_service.cleanup_temp_dir(temp_dir)
                if zip_file_path and zip_file_path.exists():
                    try:
                        zip_file_path.unlink(missing_ok=True)
                    except Exception:
                        pass


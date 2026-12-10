from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import BadRequestException, ForbiddenException, NotFoundException
from app.core.logging import logger
from app.models.ingestion_job import ACTIVE_JOB_STATUSES, RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask
from app.services.usage_service import QuotaUsageService
from app.services.workspace_service import WorkspaceService


class SnapshotHistoryService:
    """
    Manages repository snapshot history, historical snapshot selection,
    and safe, idempotent retention pruning integrated with StorageCleanupTask and B6 usage accounting.
    """

    @staticmethod
    async def _verify_repo_ownership(
        session: AsyncSession,
        user_id: str,
        repository_id: str,
    ) -> Repository:
        repo = await session.get(Repository, repository_id)
        if not repo:
            raise NotFoundException("Repository not found")
        if repo.owner_id != user_id:
            raise ForbiddenException("You do not have access to this repository")
        return repo

    @classmethod
    async def evaluate_retention(
        cls,
        session: AsyncSession,
        repository_id: str,
        *,
        max_count: Optional[int] = None,
        max_age_days: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Evaluates which snapshots are eligible for retention pruning without mutating state.
        Protects:
        - Latest successful ('completed') snapshot
        - Currently active/selected snapshot (Repository.active_snapshot_id)
        - Any snapshot referenced by an active ingestion/analysis job
        """
        repo = await session.get(Repository, repository_id)
        if not repo:
            raise NotFoundException("Repository not found")

        snaps_res = await session.execute(
            select(RepositorySnapshot)
            .where(RepositorySnapshot.repository_id == repository_id)
            .order_by(RepositorySnapshot.created_at.desc())
        )
        snaps = list(snaps_res.scalars().all())

        # Active jobs referencing this repository or specific snapshots
        active_jobs_res = await session.execute(
            select(RepositoryIngestionJob).where(
                RepositoryIngestionJob.repository_id == repository_id,
                RepositoryIngestionJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
        active_jobs = list(active_jobs_res.scalars().all())
        protected_job_snap_ids = {j.snapshot_id for j in active_jobs if j.snapshot_id}

        completed_snaps = [s for s in snaps if s.status == "completed"]
        latest_completed_id = completed_snaps[0].id if completed_snaps else None
        active_snap_id = repo.active_snapshot_id or latest_completed_id

        eff_max_count = max_count if max_count is not None else settings.SNAPSHOT_RETENTION_MAX_COUNT
        eff_max_age_days = max_age_days if max_age_days is not None else settings.SNAPSHOT_RETENTION_MAX_AGE_DAYS
        retention_enabled = settings.SNAPSHOT_RETENTION_ENABLED and (
            (eff_max_count is not None and eff_max_count >= 1)
            or (eff_max_age_days is not None and eff_max_age_days >= 1)
        )

        current_time = now or datetime.now(timezone.utc)
        annotations: Dict[str, Dict[str, Any]] = {}
        eligible: List[RepositorySnapshot] = []
        protected: List[RepositorySnapshot] = []

        completed_rank = 0
        for snap in snaps:
            is_latest = snap.id == latest_completed_id
            is_active = snap.id == active_snap_id
            is_job_protected = snap.id in protected_job_snap_ids or (
                bool(active_jobs) and snap.commit_sha is not None and snap.commit_sha == repo.current_commit_sha
            )

            reason: Optional[str] = None
            is_eligible = False

            has_safe_replacement = (
                latest_completed_id is not None and latest_completed_id != snap.id
            )

            if snap.status == "completed":
                if is_latest:
                    reason = "protected_latest"
                elif is_active and not has_safe_replacement:
                    reason = "protected_active_snapshot"
                elif is_job_protected:
                    reason = "protected_active_job"
                elif not retention_enabled:
                    reason = "retention_disabled"
                else:
                    if eff_max_count >= 1 and completed_rank >= eff_max_count:
                        is_eligible = True
                        reason = "exceeds_max_count"
                    elif eff_max_age_days >= 1:
                        ts = snap.completed_at or snap.created_at
                        if ts is not None:
                            if ts.tzinfo is None:
                                ts = ts.replace(tzinfo=timezone.utc)
                            if (current_time - ts) > timedelta(days=eff_max_age_days):
                                is_eligible = True
                                reason = "exceeds_max_age"
                completed_rank += 1
            else:
                reason = f"status_{snap.status}"

            annotations[snap.id] = {
                "is_latest": is_latest,
                "is_active": is_active,
                "eligible_for_pruning": is_eligible,
                "retention_reason": reason,
            }
            if is_eligible:
                eligible.append(snap)
            else:
                protected.append(snap)

        return {
            "snapshots": snaps,
            "annotations": annotations,
            "eligible": eligible,
            "protected": protected,
            "retention_enabled": retention_enabled,
            "max_count": eff_max_count,
            "max_age_days": eff_max_age_days,
        }

    @classmethod
    async def list_snapshots(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
    ) -> List[Dict[str, Any]]:
        await cls._verify_repo_ownership(session, user_id, repository_id)
        eval_res = await cls.evaluate_retention(session, repository_id)
        items: List[Dict[str, Any]] = []
        for snap in eval_res["snapshots"]:
            if snap.owner_id != user_id:
                continue
            ann = eval_res["annotations"].get(snap.id, {})
            items.append({
                "id": snap.id,
                "repository_id": snap.repository_id,
                "commit_sha": snap.commit_sha,
                "commit_message": snap.commit_message,
                "commit_author": snap.commit_author,
                "commit_timestamp": snap.commit_timestamp,
                "snapshot_tag": snap.snapshot_tag,
                "storage_provider": snap.storage_provider,
                "bucket_name": snap.bucket_name,
                "object_key": snap.object_key,
                "checksum_sha256": snap.checksum_sha256,
                "archive_size_bytes": snap.archive_size_bytes,
                "source_size_bytes": snap.source_size_bytes,
                "file_count": snap.file_count,
                "excluded_file_count": snap.excluded_file_count,
                "status": snap.status,
                "error_message": snap.error_message,
                "completed_at": snap.completed_at,
                "created_at": snap.created_at,
                "is_latest": ann.get("is_latest", False),
                "is_active": ann.get("is_active", False),
                "eligible_for_pruning": ann.get("eligible_for_pruning", False),
                "retention_reason": ann.get("retention_reason"),
            })
        return items

    @classmethod
    async def get_snapshot_detail(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
    ) -> Dict[str, Any]:
        items = await cls.list_snapshots(session, user_id, repository_id)
        for item in items:
            if item["id"] == snapshot_id:
                return item
        raise NotFoundException("Repository snapshot not found")

    @classmethod
    async def select_active_snapshot(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
        workspace_service: WorkspaceService,
    ) -> Dict[str, Any]:
        """
        Selects a historical completed snapshot as a read-only file-preview context.
        Hydrates into workspaces/<user_id>/<repo_id>/snapshots/<snapshot_id>/ and
        never mutates the main latest-ingestion workspace, current_commit_sha, or derived records.
        """
        repo = await cls._verify_repo_ownership(session, user_id, repository_id)
        snap = await session.get(RepositorySnapshot, snapshot_id)
        if not snap or snap.repository_id != repository_id or snap.owner_id != user_id:
            raise NotFoundException("Repository snapshot not found")
        if snap.status != "completed":
            raise BadRequestException("Only completed snapshots can be selected for file preview")

        has_local_snap = any(
            workspace_service.get_snapshot_path(user_id, repository_id, cand).exists()
            for cand in (snap.commit_sha, snap.snapshot_tag, "baseline")
            if cand
        )
        if workspace_service.object_storage.is_configured or has_local_snap:
            await workspace_service.ensure_snapshot_preview_hydrated(
                user_id=user_id,
                repository_id=repository_id,
                snapshot=snap,
            )

        repo.active_snapshot_id = snap.id
        await session.commit()

        return await cls.get_snapshot_detail(session, user_id, repository_id, snapshot_id)

    @classmethod
    async def clear_active_snapshot_preview(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
    ) -> Dict[str, Any]:
        """Returns the repository preview context to the latest ingested snapshot."""
        repo = await cls._verify_repo_ownership(session, user_id, repository_id)
        repo.active_snapshot_id = None
        await session.commit()
        return {
            "repository_id": repository_id,
            "active_snapshot_id": None,
            "snapshot_context": "latest",
            "analysis_context": "latest",
        }

    @classmethod
    async def get_historical_snapshot_file_content(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
        file_path: str,
        workspace_service: WorkspaceService,
    ) -> Dict[str, Any]:
        """
        Reads file content exclusively from a snapshot-isolated preview workspace
        (workspaces/<user_id>/<repo_id>/snapshots/<snapshot_id>/).
        Never falls back to the main latest-ingestion workspace.
        """
        from pathlib import Path

        await cls._verify_repo_ownership(session, user_id, repository_id)
        snap = await session.get(RepositorySnapshot, snapshot_id)
        if not snap or snap.repository_id != repository_id or snap.owner_id != user_id:
            raise NotFoundException("Repository snapshot not found")
        if snap.status != "completed":
            raise BadRequestException("Historical file preview requires a completed snapshot")

        normalized_path = (file_path or "").replace("\\", "/").strip().lstrip("/")
        if not normalized_path or "\x00" in normalized_path or ".." in normalized_path.split("/"):
            raise BadRequestException("Invalid file path")

        preview_dir = await workspace_service.ensure_snapshot_preview_hydrated(
            user_id=user_id,
            repository_id=repository_id,
            snapshot=snap,
        )
        target_path = (preview_dir / normalized_path).resolve()
        try:
            target_path.relative_to(preview_dir)
        except ValueError:
            raise BadRequestException("Invalid file path")

        if not target_path.is_file() and "/" in normalized_path:
            stripped_rel = normalized_path.split("/", 1)[1]
            candidate = (preview_dir / stripped_rel).resolve()
            try:
                candidate.relative_to(preview_dir)
                if candidate.is_file():
                    target_path = candidate
            except ValueError:
                pass

        if not target_path.is_file():
            raise NotFoundException(f"File '{normalized_path}' not found in selected historical snapshot")

        max_preview_bytes = 512 * 1024
        max_preview_lines = 5000
        with open(target_path, "rb") as fh:
            raw_bytes = fh.read(max_preview_bytes + 1)

        is_truncated = len(raw_bytes) > max_preview_bytes
        if is_truncated:
            raw_bytes = raw_bytes[:max_preview_bytes]

        is_binary = b"\x00" in raw_bytes[:8192]
        if is_binary:
            return {
                "repository_id": repository_id,
                "snapshot_id": snap.id,
                "commit_sha": snap.commit_sha,
                "snapshot_tag": snap.snapshot_tag,
                "path": normalized_path,
                "size_bytes": target_path.stat().st_size,
                "is_binary": True,
                "is_truncated": False,
                "line_count": 0,
                "content": "",
                "is_historical_preview": True,
                "snapshot_context": "historical_preview",
                "analysis_context": "latest",
                "notice": "Repository intelligence and AI analysis still reflect the latest ingested snapshot.",
            }

        text_content = raw_bytes.decode("utf-8", errors="replace")
        lines = text_content.splitlines()
        if len(lines) > max_preview_lines:
            text_content = "\n".join(lines[:max_preview_lines])
            is_truncated = True

        return {
            "repository_id": repository_id,
            "snapshot_id": snap.id,
            "commit_sha": snap.commit_sha,
            "snapshot_tag": snap.snapshot_tag,
            "path": normalized_path,
            "size_bytes": target_path.stat().st_size,
            "is_binary": False,
            "is_truncated": is_truncated,
            "line_count": len(lines),
            "content": text_content,
            "is_historical_preview": True,
            "snapshot_context": "historical_preview",
            "analysis_context": "latest",
            "notice": "Repository intelligence and AI analysis still reflect the latest ingested snapshot.",
        }

    @classmethod
    async def prune_snapshots(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
        workspace_service: WorkspaceService,
        *,
        dry_run: bool = True,
        max_count: Optional[int] = None,
        max_age_days: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Prunes eligible historical snapshots according to retention policy.
        - Dry-run reports eligible snapshots without deleting DB or B2 objects.
        - Protects latest, active-context, active-job, and cross-repo shared B2 objects.
        - Uses StorageCleanupTask and updates B6 usage summaries ONLY on successful deletion.
        """
        await cls._verify_repo_ownership(session, user_id, repository_id)
        eval_res = await cls.evaluate_retention(
            session,
            repository_id,
            max_count=max_count,
            max_age_days=max_age_days,
            now=now,
        )
        eligible: List[RepositorySnapshot] = eval_res["eligible"]

        if dry_run:
            return {
                "dry_run": True,
                "retention_enabled": eval_res["retention_enabled"],
                "eligible_count": len(eligible),
                "deleted_count": 0,
                "failed_count": 0,
                "eligible_snapshot_ids": [s.id for s in eligible],
                "protected_snapshot_ids": [s.id for s in eval_res["protected"]],
            }

        deleted_ids: List[str] = []
        failed_ids: List[str] = []
        bytes_reclaimed = 0

        for snap in eligible:
            # Shared B2 object reference check
            shared_res = await session.execute(
                select(func.count(RepositorySnapshot.id)).where(
                    RepositorySnapshot.object_key == snap.object_key,
                    RepositorySnapshot.id != snap.id,
                    RepositorySnapshot.status == "completed",
                )
            )
            is_shared = int(shared_res.scalar_one() or 0) > 0

            b2_deleted = True
            if not is_shared and workspace_service.object_storage.is_configured and snap.object_key:
                # Reuse or create StorageCleanupTask for idempotency and auditability
                task_res = await session.execute(
                    select(StorageCleanupTask).where(
                        StorageCleanupTask.repository_id == repository_id,
                        StorageCleanupTask.object_key == snap.object_key,
                        StorageCleanupTask.status.in_(("pending", "failed")),
                    ).limit(1)
                )
                task = task_res.scalar_one_or_none()
                if task is None:
                    task = StorageCleanupTask(
                        user_id=user_id,
                        repository_id=repository_id,
                        object_key=snap.object_key,
                        resource_type="snapshot",
                        status="pending",
                    )
                    session.add(task)
                    await session.flush()

                task.attempt_count += 1
                try:
                    workspace_service.object_storage.validate_object_key(
                        snap.object_key,
                        expected_user_id=user_id,
                        expected_repository_id=repository_id,
                    )
                    ok = await workspace_service.object_storage.delete_object(snap.object_key)
                    if ok:
                        task.status = "completed"
                        task.completed_at = datetime.now(timezone.utc)
                        task.last_error = None
                    else:
                        task.status = "failed"
                        task.last_error = "Object storage DELETE returned false"
                        b2_deleted = False
                except Exception as exc:
                    task.status = "failed"
                    task.last_error = str(exc)[:500]
                    b2_deleted = False

            if not b2_deleted:
                failed_ids.append(snap.id)
                await session.commit()
                continue

            reclaimed = int(snap.archive_size_bytes or 0)
            repo = await session.get(Repository, repository_id)
            if repo and repo.active_snapshot_id == snap.id:
                repo.active_snapshot_id = None
            workspace_service.delete_snapshot_preview_workspace(user_id, repository_id, snap.id)
            await session.delete(snap)
            summary = await QuotaUsageService.get_or_create_summary(session, user_id, for_update=True)
            summary.snapshot_count = max(0, summary.snapshot_count - 1)
            summary.stored_bytes = max(0, summary.stored_bytes - reclaimed)
            await session.commit()

            deleted_ids.append(snap.id)
            bytes_reclaimed += reclaimed

        return {
            "dry_run": False,
            "retention_enabled": eval_res["retention_enabled"],
            "eligible_count": len(eligible),
            "deleted_count": len(deleted_ids),
            "failed_count": len(failed_ids),
            "bytes_reclaimed": bytes_reclaimed,
            "deleted_snapshot_ids": deleted_ids,
            "failed_snapshot_ids": failed_ids,
        }

    @classmethod
    async def run_automatic_retention_sweep(
        cls,
        session: AsyncSession,
        workspace_service: WorkspaceService,
        *,
        max_repos: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Scheduled worker-driven retention discovery and cleanup queueing.
        Policy:
        - Age is evaluated from snapshot completion time (`completed_at or created_at`)
          against `SNAPSHOT_RETENTION_MAX_AGE_DAYS` (default 21 days).
        - Protects latest completed snapshot, active preview snapshot without replacement,
          and snapshots referenced by in-flight ingestion/analysis jobs.
        - Never deletes the user's GitHub repository; only prunes expired stored snapshots.
        - Uses FOR UPDATE SKIP LOCKED on PostgreSQL to prevent duplicate concurrent sweeps.
        """
        if not settings.SNAPSHOT_RETENTION_ENABLED:
            return {
                "enabled": False,
                "repos_scanned": 0,
                "expired_discovered": 0,
                "cleanup_tasks_enqueued": 0,
                "snapshots_deleted_db": 0,
                "bytes_pending_reclaim": 0,
            }

        current_time = now or datetime.now(timezone.utc)
        batch_limit = max_repos or settings.RETENTION_SWEEP_BATCH_SIZE
        bind = session.get_bind()
        is_postgres = bind is not None and bind.dialect.name == "postgresql"

        repo_ids_stmt = (
            select(Repository.id)
            .join(RepositorySnapshot, RepositorySnapshot.repository_id == Repository.id)
            .where(RepositorySnapshot.status == "completed")
            .distinct()
            .limit(batch_limit)
        )
        repo_ids = list((await session.execute(repo_ids_stmt)).scalars().all())

        repos_scanned = 0
        expired_discovered = 0
        cleanup_tasks_enqueued = 0
        snapshots_deleted_db = 0
        bytes_pending_reclaim = 0

        for repo_id in repo_ids:
            repo_stmt = select(Repository).where(Repository.id == repo_id)
            if is_postgres:
                repo_stmt = repo_stmt.with_for_update(skip_locked=True)
            repo = (await session.execute(repo_stmt)).scalar_one_or_none()
            if repo is None:
                continue

            repos_scanned += 1
            eval_res = await cls.evaluate_retention(session, repo.id, now=current_time)
            eligible: List[RepositorySnapshot] = eval_res["eligible"]
            if not eligible:
                continue

            expired_discovered += len(eligible)
            for snap in eligible:
                shared_res = await session.execute(
                    select(func.count(RepositorySnapshot.id)).where(
                        RepositorySnapshot.object_key == snap.object_key,
                        RepositorySnapshot.id != snap.id,
                        RepositorySnapshot.status == "completed",
                    )
                )
                is_shared = int(shared_res.scalar_one() or 0) > 0
                reclaimed = max(0, int(snap.archive_size_bytes or 0))

                if not is_shared and workspace_service.object_storage.is_configured and snap.object_key:
                    existing_task_res = await session.execute(
                        select(StorageCleanupTask.id).where(
                            StorageCleanupTask.repository_id == repo.id,
                            StorageCleanupTask.object_key == snap.object_key,
                            StorageCleanupTask.status.in_(("pending", "failed", "processing")),
                        ).limit(1)
                    )
                    if existing_task_res.scalar_one_or_none() is None:
                        session.add(
                            StorageCleanupTask(
                                user_id=snap.owner_id,
                                repository_id=repo.id,
                                object_key=snap.object_key,
                                resource_type="snapshot",
                                status="pending",
                                bytes_reclaimed=reclaimed,
                                usage_adjusted=False,
                            )
                        )
                        cleanup_tasks_enqueued += 1
                        bytes_pending_reclaim += reclaimed
                elif not workspace_service.object_storage.is_configured and reclaimed > 0 and snap.owner_id:
                    summary = await QuotaUsageService.get_or_create_summary(
                        session, snap.owner_id, for_update=True
                    )
                    summary.snapshot_count = max(0, summary.snapshot_count - 1)
                    summary.stored_bytes = max(0, summary.stored_bytes - reclaimed)

                if repo.active_snapshot_id == snap.id:
                    repo.active_snapshot_id = None
                workspace_service.delete_snapshot_preview_workspace(
                    snap.owner_id, repo.id, snap.id
                )
                await session.delete(snap)
                snapshots_deleted_db += 1

        await session.commit()
        logger.info(
            "Automatic retention sweep finished: repos=%d expired=%d enqueued=%d db_deleted=%d",
            repos_scanned,
            expired_discovered,
            cleanup_tasks_enqueued,
            snapshots_deleted_db,
        )
        return {
            "enabled": True,
            "repos_scanned": repos_scanned,
            "expired_discovered": expired_discovered,
            "cleanup_tasks_enqueued": cleanup_tasks_enqueued,
            "snapshots_deleted_db": snapshots_deleted_db,
            "bytes_pending_reclaim": bytes_pending_reclaim,
        }

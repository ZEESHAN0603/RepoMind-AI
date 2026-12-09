import asyncio
from datetime import datetime, timezone
import shutil
from typing import Any, Dict, List, Optional
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException, ForbiddenException, NotFoundException
from app.core.logging import logger
from app.models.ingestion_job import ACTIVE_JOB_STATUSES, RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask, UserUsagePeriod, UserUsageSummary
from app.models.user import User


def _current_period_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class QuotaUsageService:
    """
    Centralized service for per-user quota enforcement, authoritative PostgreSQL
    usage accounting, reconciliation, and safe tenant-isolated repository/account deletion.
    """

    _user_locks: Dict[tuple[int, str], asyncio.Lock] = {}

    @classmethod
    def get_user_lock(cls, user_id: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        key = (loop_id, user_id)
        lock = cls._user_locks.get(key)
        if lock is None:
            if len(cls._user_locks) > 1024:
                cls._user_locks.clear()
            lock = asyncio.Lock()
            cls._user_locks[key] = lock
        return lock

    @classmethod
    async def get_or_create_summary(
        cls,
        session: AsyncSession,
        user_id: str,
        *,
        for_update: bool = False,
    ) -> UserUsageSummary:
        stmt = select(UserUsageSummary).where(UserUsageSummary.user_id == user_id)
        if for_update:
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                stmt = stmt.with_for_update()
        res = await session.execute(stmt)
        summary = res.scalar_one_or_none()
        if summary is not None:
            return summary

        summary = UserUsageSummary(user_id=user_id)
        session.add(summary)
        await session.flush()
        await cls.reconcile_user_usage(session, user_id, summary=summary)
        return summary

    @classmethod
    async def get_or_create_period(
        cls,
        session: AsyncSession,
        user_id: str,
        period_month: Optional[str] = None,
        *,
        for_update: bool = False,
    ) -> UserUsagePeriod:
        pm = period_month or _current_period_month()
        stmt = select(UserUsagePeriod).where(
            UserUsagePeriod.user_id == user_id,
            UserUsagePeriod.period_month == pm,
        )
        if for_update:
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                stmt = stmt.with_for_update()
        res = await session.execute(stmt)
        period = res.scalar_one_or_none()
        if period is not None:
            return period

        period = UserUsagePeriod(user_id=user_id, period_month=pm)
        session.add(period)
        await session.flush()
        return period

    @classmethod
    async def reconcile_user_usage(
        cls,
        session: AsyncSession,
        user_id: str,
        *,
        summary: Optional[UserUsageSummary] = None,
        period_month: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Recomputes authoritative usage counters from repositories, snapshots, and jobs."""
        pm = period_month or _current_period_month()
        if summary is None:
            summary = await cls.get_or_create_summary(session, user_id)
        period = await cls.get_or_create_period(session, user_id, pm)

        repo_count_res = await session.execute(
            select(func.count(Repository.id)).where(Repository.owner_id == user_id)
        )
        repo_count = int(repo_count_res.scalar_one() or 0)

        snap_stats_res = await session.execute(
            select(
                func.count(RepositorySnapshot.id),
                func.coalesce(func.sum(RepositorySnapshot.archive_size_bytes), 0),
            ).where(
                RepositorySnapshot.owner_id == user_id,
                RepositorySnapshot.status == "completed",
            )
        )
        snap_count_raw, stored_bytes_raw = snap_stats_res.one()

        summary.repository_count = repo_count
        summary.snapshot_count = int(snap_count_raw or 0)
        summary.stored_bytes = int(stored_bytes_raw or 0)
        summary.last_reconciled_at = datetime.now(timezone.utc)

        # Reconcile current month's ingestion jobs owned by user's repositories
        month_start = datetime.strptime(pm, "%Y-%m").replace(tzinfo=timezone.utc)
        if month_start.month == 12:
            month_end = month_start.replace(year=month_start.year + 1, month=1)
        else:
            month_end = month_start.replace(month=month_start.month + 1)

        jobs_res = await session.execute(
            select(RepositoryIngestionJob)
            .join(Repository, Repository.id == RepositoryIngestionJob.repository_id)
            .where(
                Repository.owner_id == user_id,
                RepositoryIngestionJob.created_at >= month_start,
                RepositoryIngestionJob.created_at < month_end,
            )
        )
        jobs = list(jobs_res.scalars().all())
        period.ingestion_operations = len(jobs)
        period.successful_ingestions = sum(1 for j in jobs if j.status == "completed")
        period.failed_ingestions = sum(1 for j in jobs if j.status == "failed")
        await session.flush()

        return await cls.get_usage_summary(session, user_id, period_month=pm)

    @classmethod
    async def check_repository_creation_quota(cls, session: AsyncSession, user_id: str) -> None:
        summary = await cls.get_or_create_summary(session, user_id, for_update=True)
        if summary.repository_count >= settings.QUOTA_MAX_REPOSITORIES:
            raise AppException(
                message=f"Repository quota exceeded ({summary.repository_count}/{settings.QUOTA_MAX_REPOSITORIES} repositories).",
                status_code=429,
                code="QUOTA_MAX_REPOSITORIES_EXCEEDED",
                details={
                    "limit": settings.QUOTA_MAX_REPOSITORIES,
                    "used": summary.repository_count,
                },
            )

    @classmethod
    def check_repository_size_quota(cls, size_bytes: int) -> None:
        if size_bytes > settings.QUOTA_MAX_REPOSITORY_SIZE_BYTES:
            raise AppException(
                message=f"Repository size ({size_bytes} bytes) exceeds maximum allowed ({settings.QUOTA_MAX_REPOSITORY_SIZE_BYTES} bytes).",
                status_code=413,
                code="QUOTA_MAX_REPOSITORY_SIZE_EXCEEDED",
                details={
                    "limit_bytes": settings.QUOTA_MAX_REPOSITORY_SIZE_BYTES,
                    "actual_bytes": size_bytes,
                },
            )

    @classmethod
    def check_snapshot_size_quota(cls, archive_size_bytes: int) -> None:
        if archive_size_bytes > settings.QUOTA_MAX_SNAPSHOT_SIZE_BYTES:
            raise AppException(
                message=f"Snapshot size ({archive_size_bytes} bytes) exceeds maximum allowed ({settings.QUOTA_MAX_SNAPSHOT_SIZE_BYTES} bytes).",
                status_code=413,
                code="QUOTA_MAX_SNAPSHOT_SIZE_EXCEEDED",
                details={
                    "limit_bytes": settings.QUOTA_MAX_SNAPSHOT_SIZE_BYTES,
                    "actual_bytes": archive_size_bytes,
                },
            )

    @classmethod
    async def check_storage_quota(
        cls,
        session: AsyncSession,
        user_id: str,
        additional_bytes: int,
    ) -> None:
        summary = await cls.get_or_create_summary(session, user_id, for_update=True)
        if (summary.stored_bytes + additional_bytes) > settings.QUOTA_MAX_STORAGE_BYTES:
            raise AppException(
                message="User storage quota exceeded.",
                status_code=429,
                code="QUOTA_MAX_STORAGE_EXCEEDED",
                details={
                    "limit_bytes": settings.QUOTA_MAX_STORAGE_BYTES,
                    "used_bytes": summary.stored_bytes,
                    "requested_bytes": additional_bytes,
                },
            )

    @classmethod
    async def check_ingestion_and_concurrency_quota(
        cls,
        session: AsyncSession,
        user_id: str,
    ) -> None:
        active_res = await session.execute(
            select(func.count(RepositoryIngestionJob.id))
            .join(Repository, Repository.id == RepositoryIngestionJob.repository_id)
            .where(
                Repository.owner_id == user_id,
                RepositoryIngestionJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
        active_count = int(active_res.scalar_one() or 0)
        if active_count >= settings.QUOTA_MAX_CONCURRENT_JOBS:
            raise AppException(
                message=f"Maximum concurrent ingestion jobs reached ({active_count}/{settings.QUOTA_MAX_CONCURRENT_JOBS}).",
                status_code=429,
                code="QUOTA_MAX_CONCURRENT_JOBS_EXCEEDED",
                details={
                    "limit": settings.QUOTA_MAX_CONCURRENT_JOBS,
                    "active": active_count,
                },
            )

        period = await cls.get_or_create_period(session, user_id, for_update=True)
        if period.ingestion_operations >= settings.QUOTA_MAX_MONTHLY_INGESTIONS:
            raise AppException(
                message=f"Monthly ingestion quota exceeded ({period.ingestion_operations}/{settings.QUOTA_MAX_MONTHLY_INGESTIONS}).",
                status_code=429,
                code="QUOTA_MAX_MONTHLY_INGESTIONS_EXCEEDED",
                details={
                    "limit": settings.QUOTA_MAX_MONTHLY_INGESTIONS,
                    "used": period.ingestion_operations,
                    "period_month": period.period_month,
                },
            )

    @classmethod
    async def record_repository_created(cls, session: AsyncSession, user_id: str) -> None:
        summary = await cls.get_or_create_summary(session, user_id, for_update=True)
        summary.repository_count += 1
        await session.flush()

    @classmethod
    async def record_repository_deleted(
        cls,
        session: AsyncSession,
        user_id: str,
        *,
        removed_snapshots: int = 0,
        removed_bytes: int = 0,
    ) -> None:
        summary = await cls.get_or_create_summary(session, user_id, for_update=True)
        summary.repository_count = max(0, summary.repository_count - 1)
        summary.snapshot_count = max(0, summary.snapshot_count - removed_snapshots)
        summary.stored_bytes = max(0, summary.stored_bytes - removed_bytes)
        await session.flush()

    @classmethod
    async def record_snapshot_stored(
        cls,
        session: AsyncSession,
        user_id: str,
        archive_size_bytes: int,
    ) -> None:
        summary = await cls.get_or_create_summary(session, user_id, for_update=True)
        summary.snapshot_count += 1
        summary.stored_bytes += max(0, int(archive_size_bytes))
        await session.flush()

    @classmethod
    async def record_ingestion_started(cls, session: AsyncSession, user_id: str) -> None:
        period = await cls.get_or_create_period(session, user_id, for_update=True)
        period.ingestion_operations += 1
        await session.flush()

    @classmethod
    async def record_ingestion_outcome(
        cls,
        session: AsyncSession,
        user_id: str,
        job: RepositoryIngestionJob,
        outcome: str,
    ) -> None:
        """Records final job outcome exactly once (prevents double-counting retries)."""
        if job.outcome_counted is not None:
            return
        period = await cls.get_or_create_period(session, user_id, for_update=True)
        if outcome == "completed":
            period.successful_ingestions += 1
            job.outcome_counted = "completed"
        elif outcome == "failed":
            period.failed_ingestions += 1
            job.outcome_counted = "failed"
        await session.flush()

    @classmethod
    async def get_usage_summary(
        cls,
        session: AsyncSession,
        user_id: str,
        *,
        period_month: Optional[str] = None,
    ) -> Dict[str, Any]:
        pm = period_month or _current_period_month()
        summary = await cls.get_or_create_summary(session, user_id)
        period = await cls.get_or_create_period(session, user_id, pm)

        active_res = await session.execute(
            select(func.count(RepositoryIngestionJob.id))
            .join(Repository, Repository.id == RepositoryIngestionJob.repository_id)
            .where(
                Repository.owner_id == user_id,
                RepositoryIngestionJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
        active_jobs = int(active_res.scalar_one() or 0)

        limits = {
            "max_repositories": settings.QUOTA_MAX_REPOSITORIES,
            "max_repository_size_bytes": settings.QUOTA_MAX_REPOSITORY_SIZE_BYTES,
            "max_snapshot_size_bytes": settings.QUOTA_MAX_SNAPSHOT_SIZE_BYTES,
            "max_monthly_ingestions": settings.QUOTA_MAX_MONTHLY_INGESTIONS,
            "max_storage_bytes": settings.QUOTA_MAX_STORAGE_BYTES,
            "max_concurrent_jobs": settings.QUOTA_MAX_CONCURRENT_JOBS,
        }
        usage = {
            "repository_count": summary.repository_count,
            "snapshot_count": summary.snapshot_count,
            "stored_bytes": summary.stored_bytes,
            "ingestion_operations": period.ingestion_operations,
            "successful_ingestions": period.successful_ingestions,
            "failed_ingestions": period.failed_ingestions,
            "active_jobs": active_jobs,
        }
        remaining = {
            "repositories": max(0, limits["max_repositories"] - usage["repository_count"]),
            "storage_bytes": max(0, limits["max_storage_bytes"] - usage["stored_bytes"]),
            "monthly_ingestions": max(0, limits["max_monthly_ingestions"] - usage["ingestion_operations"]),
            "concurrent_jobs": max(0, limits["max_concurrent_jobs"] - usage["active_jobs"]),
        }
        return {
            "user_id": user_id,
            "period_month": pm,
            "limits": limits,
            "usage": usage,
            "remaining": remaining,
            "last_reconciled_at": summary.last_reconciled_at.isoformat() if summary.last_reconciled_at else None,
        }

    @classmethod
    async def safe_delete_repository(
        cls,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
        workspace_service: Any,
    ) -> Dict[str, Any]:
        """
        Safely deletes a repository owned by user_id:
        - Validates ownership before any DB or storage mutation
        - Checks for cross-repo/cross-tenant references before scheduling B2 deletion
        - Records StorageCleanupTask entries so partial B2 failures are auditable and retryable
        - Updates user usage summary transactionally
        """
        repo = await session.get(Repository, repository_id)
        if not repo:
            raise NotFoundException("Repository not found")
        if repo.owner_id != user_id:
            raise ForbiddenException("You do not have access to this repository")

        snap_res = await session.execute(
            select(RepositorySnapshot).where(
                RepositorySnapshot.repository_id == repository_id,
                RepositorySnapshot.owner_id == user_id,
            )
        )
        snaps = list(snap_res.scalars().all())
        completed_snaps = [s for s in snaps if s.status == "completed"]
        removed_bytes = sum(int(s.archive_size_bytes or 0) for s in completed_snaps)

        # Reference check: never delete an object key referenced by another repository's completed snapshot
        cleanup_tasks: List[StorageCleanupTask] = []
        for snap in snaps:
            if not snap.object_key:
                continue
            ref_res = await session.execute(
                select(func.count(RepositorySnapshot.id)).where(
                    RepositorySnapshot.object_key == snap.object_key,
                    RepositorySnapshot.repository_id != repository_id,
                    RepositorySnapshot.status == "completed",
                )
            )
            if int(ref_res.scalar_one() or 0) > 0:
                continue
            task = StorageCleanupTask(
                user_id=user_id,
                repository_id=repository_id,
                object_key=snap.object_key,
                resource_type="snapshot",
                status="pending",
            )
            session.add(task)
            cleanup_tasks.append(task)

        await session.delete(repo)
        await cls.record_repository_deleted(
            session,
            user_id,
            removed_snapshots=len(completed_snaps),
            removed_bytes=removed_bytes,
        )
        await session.commit()

        failed_keys: List[str] = []
        for task in cleanup_tasks:
            if not workspace_service.object_storage.is_configured:
                task.status = "completed"
                task.completed_at = datetime.now(timezone.utc)
                continue
            task.attempt_count += 1
            try:
                workspace_service.object_storage.validate_object_key(
                    task.object_key,
                    expected_user_id=user_id,
                    expected_repository_id=repository_id,
                )
                ok = await workspace_service.object_storage.delete_object(task.object_key)
                if ok:
                    task.status = "completed"
                    task.completed_at = datetime.now(timezone.utc)
                    task.last_error = None
                else:
                    task.status = "failed"
                    task.last_error = "Object storage DELETE returned false"
                    failed_keys.append(task.object_key)
            except Exception as exc:
                task.status = "failed"
                task.last_error = str(exc)[:500]
                failed_keys.append(task.object_key)
                logger.warning("Failed to delete B2 snapshot %s: %s", task.object_key, exc)

        if cleanup_tasks:
            await session.commit()

        workspace_service.delete_repository_workspace(user_id, repository_id)
        return {
            "deleted": True,
            "partial_storage_failure": bool(failed_keys),
            "failed_keys": failed_keys,
        }

    @classmethod
    async def safe_delete_user_account(
        cls,
        session: AsyncSession,
        user: User,
        workspace_service: Any,
    ) -> Dict[str, Any]:
        """
        Safely deletes an authenticated user's account and all owned resources:
        - Collects all user-owned B2 snapshot keys and checks external references
        - Records StorageCleanupTask entries (surviving user cascade) for auditability
        - Deletes DB user & cascaded owned records
        - Attempts B2 cleanup and local workspace/snapshot cleanup, recording any failures
        """
        user_id = user.id
        snap_res = await session.execute(
            select(RepositorySnapshot).where(RepositorySnapshot.owner_id == user_id)
        )
        snaps = list(snap_res.scalars().all())

        cleanup_tasks: List[StorageCleanupTask] = []
        for snap in snaps:
            if not snap.object_key:
                continue
            other_ref = await session.execute(
                select(func.count(RepositorySnapshot.id)).where(
                    RepositorySnapshot.object_key == snap.object_key,
                    RepositorySnapshot.owner_id != user_id,
                    RepositorySnapshot.status == "completed",
                )
            )
            if int(other_ref.scalar_one() or 0) > 0:
                continue
            task = StorageCleanupTask(
                user_id=user_id,
                repository_id=snap.repository_id,
                object_key=snap.object_key,
                resource_type="snapshot",
                status="pending",
            )
            session.add(task)
            cleanup_tasks.append(task)

        await session.delete(user)
        await session.commit()

        failed_keys: List[str] = []
        for task in cleanup_tasks:
            if not workspace_service.object_storage.is_configured:
                task.status = "completed"
                task.completed_at = datetime.now(timezone.utc)
                continue
            task.attempt_count += 1
            try:
                workspace_service.object_storage.validate_object_key(
                    task.object_key,
                    expected_user_id=user_id,
                )
                ok = await workspace_service.object_storage.delete_object(task.object_key)
                if ok:
                    task.status = "completed"
                    task.completed_at = datetime.now(timezone.utc)
                    task.last_error = None
                else:
                    task.status = "failed"
                    task.last_error = "Object storage DELETE returned false"
                    failed_keys.append(task.object_key)
            except Exception as exc:
                task.status = "failed"
                task.last_error = str(exc)[:500]
                failed_keys.append(task.object_key)
                logger.warning("Account deletion B2 cleanup failed for %s: %s", task.object_key, exc)

        if cleanup_tasks:
            await session.commit()

        # Clean up local user workspace & snapshot directories
        for folder in (
            workspace_service.workspaces_root / user_id,
            workspace_service.base_dir / "snapshots" / user_id,
        ):
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)

        return {
            "deleted": True,
            "partial_storage_failure": bool(failed_keys),
            "failed_keys": failed_keys,
        }

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger, redact_sensitive_text
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask
from app.services.storage_service import ObjectStorageService
from app.services.usage_service import QuotaUsageService


class StorageCleanupService:
    """
    Bounded, idempotent retry sweep for StorageCleanupTask records.
    Protects shared B2 objects referenced by other snapshots and only updates
    usage accounting after confirmed deletion.
    """

    @classmethod
    def compute_next_retry_at(cls, attempt_count: int, now: datetime) -> datetime:
        base = float(settings.CLEANUP_RETRY_BASE_DELAY_SECONDS)
        cap = float(settings.CLEANUP_RETRY_MAX_DELAY_SECONDS)
        delay = min(cap, base * (2 ** max(0, attempt_count - 1)))
        return now + timedelta(seconds=delay)

    @classmethod
    async def is_object_referenced(cls, session: AsyncSession, object_key: str) -> bool:
        count = (
            await session.execute(
                select(func.count(RepositorySnapshot.id)).where(
                    RepositorySnapshot.object_key == object_key
                )
            )
        ).scalar() or 0
        return int(count) > 0

    @classmethod
    async def sweep_pending_tasks(
        cls,
        session: AsyncSession,
        object_storage: Optional[ObjectStorageService] = None,
        *,
        max_batch: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Executes a bounded retry sweep over eligible pending/failed StorageCleanupTask rows.
        Returns summary counts without exposing credentials.
        """
        storage = object_storage or ObjectStorageService()
        if not storage.is_configured:
            return {
                "processed": 0,
                "completed": 0,
                "skipped_referenced": 0,
                "retried": 0,
                "permanently_failed": 0,
            }

        current_time = now or datetime.now(timezone.utc)
        batch_limit = max_batch or settings.CLEANUP_SWEEP_BATCH_SIZE
        bind = session.get_bind()
        is_postgres = bind is not None and bind.dialect.name == "postgresql"

        stmt = (
            select(StorageCleanupTask)
            .where(
                StorageCleanupTask.status.in_(("pending", "failed")),
                StorageCleanupTask.attempt_count < StorageCleanupTask.max_retries,
                or_(
                    StorageCleanupTask.next_retry_at.is_(None),
                    StorageCleanupTask.next_retry_at <= current_time,
                ),
            )
            .order_by(StorageCleanupTask.created_at.asc())
            .limit(batch_limit)
        )
        if is_postgres:
            stmt = stmt.with_for_update(skip_locked=True)
        tasks = list((await session.execute(stmt)).scalars().all())

        summary = {
            "processed": 0,
            "completed": 0,
            "skipped_referenced": 0,
            "retried": 0,
            "permanently_failed": 0,
        }

        for task in tasks:
            claim_res = await session.execute(
                update(StorageCleanupTask)
                .where(
                    StorageCleanupTask.id == task.id,
                    StorageCleanupTask.status.in_(("pending", "failed")),
                    StorageCleanupTask.attempt_count == task.attempt_count,
                )
                .values(status="processing")
            )
            if (claim_res.rowcount or 0) == 0:
                continue

            summary["processed"] += 1
            task.attempt_count += 1

            # Never delete an object still referenced by any RepositorySnapshot
            if await cls.is_object_referenced(session, task.object_key):
                task.status = "skipped_referenced"
                task.completed_at = current_time
                task.next_retry_at = None
                task.last_error = "Object still referenced by an active snapshot record"
                await session.flush()
                summary["skipped_referenced"] += 1
                continue

            deleted = False
            error_msg: Optional[str] = None
            try:
                storage.validate_object_key(
                    task.object_key,
                    expected_user_id=task.user_id,
                    expected_repository_id=task.repository_id,
                )
                deleted = await storage.delete_object(task.object_key)
                if not deleted:
                    error_msg = "Object storage DELETE returned false"
            except Exception as exc:
                error_msg = redact_sensitive_text(str(exc))[:500]

            if deleted:
                task.status = "completed"
                task.completed_at = current_time
                task.next_retry_at = None
                task.last_error = None
                if task.bytes_reclaimed > 0 and not task.usage_adjusted and task.user_id:
                    usage_summary = await QuotaUsageService.get_or_create_summary(
                        session, task.user_id, for_update=True
                    )
                    usage_summary.snapshot_count = max(0, usage_summary.snapshot_count - 1)
                    usage_summary.stored_bytes = max(
                        0, usage_summary.stored_bytes - int(task.bytes_reclaimed)
                    )
                    task.usage_adjusted = True
                summary["completed"] += 1
            else:
                task.last_error = (error_msg or "Cleanup delete failed")[:500]
                if task.attempt_count >= task.max_retries:
                    task.status = "permanently_failed"
                    task.next_retry_at = None
                    summary["permanently_failed"] += 1
                else:
                    task.status = "failed"
                    task.next_retry_at = cls.compute_next_retry_at(
                        task.attempt_count, current_time
                    )
                    summary["retried"] += 1

            await session.flush()

        await session.commit()
        logger.info(
            "Storage cleanup sweep finished: processed=%d completed=%d skipped=%d retried=%d perm_failed=%d",
            summary["processed"],
            summary["completed"],
            summary["skipped_referenced"],
            summary["retried"],
            summary["permanently_failed"],
        )
        return summary

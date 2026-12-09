from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ingestion_job import (
    ACTIVE_JOB_STATUSES,
    CLAIMABLE_JOB_STATUSES,
    IN_FLIGHT_JOB_STATUSES,
    RepositoryIngestionJob,
)
from app.models.repository import Repository


class IngestionJobRepository:
    """Data access repository for durable Ingestion Job entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, job: RepositoryIngestionJob) -> RepositoryIngestionJob:
        self.session.add(job)
        await self.session.flush()
        await self.session.refresh(job)
        return job

    async def get_by_id(self, job_id: str) -> Optional[RepositoryIngestionJob]:
        query = select(RepositoryIngestionJob).where(RepositoryIngestionJob.id == job_id)
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_active_for_repository(
        self,
        repo_id: str,
        operation_type: Optional[str] = None,
    ) -> Optional[RepositoryIngestionJob]:
        query = select(RepositoryIngestionJob).where(
            RepositoryIngestionJob.repository_id == repo_id,
            RepositoryIngestionJob.status.in_(ACTIVE_JOB_STATUSES),
        )
        if operation_type:
            query = query.where(RepositoryIngestionJob.operation_type == operation_type)
        query = query.order_by(RepositoryIngestionJob.created_at.desc()).limit(1)
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_latest_for_repository(self, repo_id: str) -> Optional[RepositoryIngestionJob]:
        query = (
            select(RepositoryIngestionJob)
            .where(RepositoryIngestionJob.repository_id == repo_id)
            .order_by(RepositoryIngestionJob.created_at.desc())
            .limit(1)
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def list_for_repository(self, repo_id: str) -> List[RepositoryIngestionJob]:
        query = (
            select(RepositoryIngestionJob)
            .where(RepositoryIngestionJob.repository_id == repo_id)
            .order_by(RepositoryIngestionJob.created_at.desc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def update_progress(
        self,
        job: RepositoryIngestionJob,
        status: str,
        stage: str,
        percent: int,
        error_message: Optional[str] = None,
    ) -> RepositoryIngestionJob:
        now = datetime.now(timezone.utc)
        job.status = status
        job.current_stage = stage
        job.progress_percent = percent
        job.heartbeat_at = now
        if error_message is not None:
            job.error_message = error_message
        if status in ("completed", "failed") and not job.completed_at:
            job.completed_at = now
        if status not in ("pending", "queued", "retry_wait") and not job.started_at:
            job.started_at = now
        await self.session.flush()
        await self.session.refresh(job)
        return job

    async def claim_next_pending_job(
        self,
        worker_id: str,
        *,
        now: Optional[datetime] = None,
    ) -> Optional[RepositoryIngestionJob]:
        """
        Transactionally claims the next eligible pending/queued/retry_wait job.
        Uses FOR UPDATE SKIP LOCKED on PostgreSQL and an atomic conditional UPDATE
        to guarantee at most one worker claims a job under concurrency.
        """
        current_time = now or datetime.now(timezone.utc)
        bind = self.session.get_bind()
        is_postgres = bind is not None and bind.dialect.name == "postgresql"

        stmt = (
            select(RepositoryIngestionJob)
            .where(
                RepositoryIngestionJob.status.in_(CLAIMABLE_JOB_STATUSES),
                or_(
                    RepositoryIngestionJob.next_retry_at.is_(None),
                    RepositoryIngestionJob.next_retry_at <= current_time,
                ),
            )
            .order_by(RepositoryIngestionJob.created_at.asc())
            .limit(1)
        )
        if is_postgres:
            stmt = stmt.with_for_update(skip_locked=True)

        res = await self.session.execute(stmt)
        candidate = res.scalar_one_or_none()
        if candidate is None:
            return None

        claim_stmt = (
            update(RepositoryIngestionJob)
            .where(
                RepositoryIngestionJob.id == candidate.id,
                RepositoryIngestionJob.status.in_(CLAIMABLE_JOB_STATUSES),
            )
            .values(
                status="processing",
                worker_id=worker_id,
                claimed_at=current_time,
                heartbeat_at=current_time,
                started_at=candidate.started_at or current_time,
                next_retry_at=None,
                current_stage="Claimed by worker",
            )
        )
        upd_res = await self.session.execute(claim_stmt)
        if getattr(upd_res, "rowcount", 0) != 1:
            await self.session.rollback()
            return None

        await self.session.commit()
        return await self.get_by_id(candidate.id)

    async def release_job_on_shutdown(
        self,
        job_id: str,
        worker_id: str,
    ) -> bool:
        """
        Safely returns an in-flight job to 'pending' during graceful worker shutdown.
        Never modifies completed or failed jobs.
        """
        res = await self.session.execute(
            update(RepositoryIngestionJob)
            .where(
                RepositoryIngestionJob.id == job_id,
                RepositoryIngestionJob.worker_id == worker_id,
                RepositoryIngestionJob.status.in_(IN_FLIGHT_JOB_STATUSES),
            )
            .values(
                status="pending",
                current_stage="Returned to queue on graceful shutdown",
                worker_id=None,
                claimed_at=None,
                heartbeat_at=None,
            )
        )
        await self.session.commit()
        return getattr(res, "rowcount", 0) == 1

    async def recover_interrupted_jobs(
        self,
        *,
        stale_after_seconds: int = 300,
        now: Optional[datetime] = None,
        include_all_in_flight: bool = False,
    ) -> Dict[str, int]:
        """
        Recovers interrupted in-flight jobs after crashes or restarts.
        - Never marks completed jobs as failed.
        - Re-queues jobs with remaining retries as 'pending'.
        - Marks jobs exceeding max_retries as 'failed'.
        """
        current_time = now or datetime.now(timezone.utc)
        cutoff = current_time - timedelta(seconds=stale_after_seconds)

        res = await self.session.execute(
            select(RepositoryIngestionJob).where(
                RepositoryIngestionJob.status.in_(IN_FLIGHT_JOB_STATUSES)
            )
        )
        in_flight = list(res.scalars().all())
        requeued = 0
        failed = 0

        for job in in_flight:
            last_beat = job.heartbeat_at or job.claimed_at or job.updated_at or job.created_at
            if last_beat is not None and last_beat.tzinfo is None:
                last_beat = last_beat.replace(tzinfo=timezone.utc)
            if not include_all_in_flight and last_beat is not None and last_beat > cutoff:
                continue

            if job.retry_count < job.max_retries:
                job.status = "pending"
                job.current_stage = "Recovered after interruption; queued for retry"
                job.error_message = "Previous worker was interrupted before completion"
                job.worker_id = None
                job.claimed_at = None
                job.heartbeat_at = None
                job.next_retry_at = None
                requeued += 1
            else:
                job.status = "failed"
                job.current_stage = "Exceeded max retries after interruption"
                job.error_message = "Ingestion interrupted and exceeded maximum retry attempts"
                job.completed_at = current_time
                job.worker_id = None
                repo = await self.session.get(Repository, job.repository_id)
                if repo and repo.status == "ingesting":
                    repo.status = "failed"
                failed += 1

        if requeued or failed:
            await self.session.commit()
        return {"requeued": requeued, "failed": failed}

    async def get_queue_stats(self) -> Dict[str, int]:
        res = await self.session.execute(
            select(RepositoryIngestionJob.status, func.count(RepositoryIngestionJob.id))
            .group_by(RepositoryIngestionJob.status)
        )
        counts = {status: count for status, count in res.all()}
        return {
            "pending": counts.get("pending", 0) + counts.get("queued", 0),
            "processing": sum(counts.get(s, 0) for s in IN_FLIGHT_JOB_STATUSES),
            "retry_wait": counts.get("retry_wait", 0),
            "completed": counts.get("completed", 0),
            "failed": counts.get("failed", 0),
        }

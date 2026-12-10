import asyncio
import signal
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.core.config import settings
from app.core.logging import (
    correlation_id_ctx,
    logger,
    operation_ctx,
    redact_sensitive_text,
    service_ctx,
    setup_logging,
)
import app.db.session as db_session_module
from app.models.operational_state import WorkerHeartbeat
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.services.ingestion_service import IngestionService
from app.services.rate_limit_service import DistributedRateLimiter
from app.services.snapshot_history_service import SnapshotHistoryService
from app.services.storage_cleanup_service import StorageCleanupService


class IngestionWorker:
    """
    Dedicated background worker for durable PostgreSQL-backed ingestion jobs.
    Supports concurrent-safe claiming, retry backoff, graceful shutdown,
    interrupted job recovery, heartbeat persistence, and correlation propagation.
    """

    def __init__(
        self,
        *,
        worker_id: Optional[str] = None,
        ingestion_service: Optional[IngestionService] = None,
        poll_interval_seconds: Optional[float] = None,
        stale_timeout_seconds: Optional[int] = None,
    ) -> None:
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.ingestion_service = ingestion_service or IngestionService()
        self.poll_interval_seconds = (
            poll_interval_seconds
            if poll_interval_seconds is not None
            else settings.INGESTION_WORKER_POLL_INTERVAL_SECONDS
        )
        self.stale_timeout_seconds = (
            stale_timeout_seconds
            if stale_timeout_seconds is not None
            else settings.INGESTION_STALE_JOB_TIMEOUT_SECONDS
        )
        self.running = False
        self.shutdown_requested = False
        self.active_job_id: Optional[str] = None
        self.processed_count = 0
        self.failed_count = 0
        self.last_heartbeat_at: Optional[datetime] = None
        self.last_success_at: Optional[datetime] = None

    def request_shutdown(self) -> None:
        """Signals the worker loop to stop after finishing or releasing any active job."""
        self.shutdown_requested = True

    def health_snapshot(self) -> Dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "running": self.running,
            "shutdown_requested": self.shutdown_requested,
            "active_job_id": self.active_job_id,
            "processed_count": self.processed_count,
            "failed_count": self.failed_count,
            "last_heartbeat_at": self.last_heartbeat_at.isoformat() if self.last_heartbeat_at else None,
            "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
        }

    async def persist_heartbeat(self, *, status: str = "running") -> None:
        """Persists worker heartbeat telemetry to PostgreSQL for /health/worker visibility."""
        now = datetime.now(timezone.utc)
        self.last_heartbeat_at = now
        try:
            async with db_session_module.async_session_maker() as session:
                hb = await session.get(WorkerHeartbeat, self.worker_id)
                if hb is None:
                    hb = WorkerHeartbeat(
                        worker_id=self.worker_id,
                        status=status,
                        active_job_id=self.active_job_id,
                        processed_count=self.processed_count,
                        failed_count=self.failed_count,
                        last_heartbeat_at=now,
                        last_success_at=self.last_success_at,
                    )
                    session.add(hb)
                else:
                    hb.status = status
                    hb.active_job_id = self.active_job_id
                    hb.processed_count = self.processed_count
                    hb.failed_count = self.failed_count
                    hb.last_heartbeat_at = now
                    if self.last_success_at is not None:
                        hb.last_success_at = self.last_success_at
                await session.commit()
        except Exception as exc:
            logger.warning(
                "Failed to persist worker heartbeat for %s: %s",
                self.worker_id,
                redact_sensitive_text(str(exc)),
            )

    async def recover_stale_jobs(self, *, include_all_in_flight: bool = False) -> Dict[str, int]:
        async with db_session_module.async_session_maker() as session:
            job_repo = IngestionJobRepository(session)
            return await job_repo.recover_interrupted_jobs(
                stale_after_seconds=self.stale_timeout_seconds,
                include_all_in_flight=include_all_in_flight,
            )

    async def run_cleanup_sweep_if_enabled(self) -> Optional[Dict[str, Any]]:
        if not settings.CLEANUP_SWEEP_ENABLED:
            return None
        async with db_session_module.async_session_maker() as session:
            return await StorageCleanupService.sweep_pending_tasks(
                session,
                self.ingestion_service.workspace_service.object_storage,
            )

    async def run_retention_sweep_if_enabled(self) -> Optional[Dict[str, Any]]:
        if not settings.SNAPSHOT_RETENTION_ENABLED:
            return None
        async with db_session_module.async_session_maker() as session:
            retention_res = await SnapshotHistoryService.run_automatic_retention_sweep(
                session,
                self.ingestion_service.workspace_service,
            )
        if settings.CLEANUP_SWEEP_ENABLED:
            await self.run_cleanup_sweep_if_enabled()
        return retention_res

    async def run_rate_limit_cleanup_if_enabled(self) -> int:
        if not settings.RATE_LIMIT_BUCKET_CLEANUP_ENABLED or not settings.RATE_LIMIT_ENABLED:
            return 0
        try:
            async with db_session_module.async_session_maker() as session:
                return await DistributedRateLimiter.cleanup_expired_buckets(session)
        except Exception as exc:
            logger.warning(
                "Rate-limit bucket cleanup failed: %s",
                redact_sensitive_text(str(exc)),
            )
            return 0

    async def run_once(self) -> Optional[str]:
        """
        Attempts to claim and execute a single eligible ingestion job.
        Returns the processed job ID, or None if the queue is empty.
        """
        await self.persist_heartbeat(status="stopping" if self.shutdown_requested else "running")
        if self.shutdown_requested:
            return None

        async with db_session_module.async_session_maker() as session:
            job_repo = IngestionJobRepository(session)
            job = await job_repo.claim_next_pending_job(self.worker_id)

        if job is None:
            return None

        self.active_job_id = job.id
        corr_id = job.correlation_id or job.id
        corr_token = correlation_id_ctx.set(corr_id)
        op_token = operation_ctx.set(f"worker:{job.operation_type}")
        svc_token = service_ctx.set("repomind-worker")

        user_id = job.user_id
        if not user_id:
            async with db_session_module.async_session_maker() as session:
                from app.models.repository import Repository

                repo = await session.get(Repository, job.repository_id)
                user_id = repo.owner_id if repo else ""

        zip_path = None
        if job.zip_file_path:
            from pathlib import Path

            zip_path = Path(job.zip_file_path)

        try:
            await self.persist_heartbeat(status="running")
            await self.ingestion_service.run_pipeline(
                repository_id=job.repository_id,
                job_id=job.id,
                user_id=user_id or "",
                zip_file_path=zip_path,
                manage_retries=True,
                worker_id=self.worker_id,
            )
            async with db_session_module.async_session_maker() as session:
                refreshed = await IngestionJobRepository(session).get_by_id(job.id)
                if refreshed and refreshed.status == "completed":
                    self.processed_count += 1
                    self.last_success_at = datetime.now(timezone.utc)
                elif refreshed and refreshed.status == "failed":
                    self.failed_count += 1
        except asyncio.CancelledError:
            async with db_session_module.async_session_maker() as session:
                await IngestionJobRepository(session).release_job_on_shutdown(job.id, self.worker_id)
            raise
        finally:
            if self.shutdown_requested:
                async with db_session_module.async_session_maker() as session:
                    await IngestionJobRepository(session).release_job_on_shutdown(job.id, self.worker_id)
            self.active_job_id = None
            await self.persist_heartbeat(status="stopping" if self.shutdown_requested else "running")
            correlation_id_ctx.reset(corr_token)
            operation_ctx.reset(op_token)
            service_ctx.reset(svc_token)

        return job.id

    async def run_forever(self, *, max_iterations: Optional[int] = None) -> None:
        """Runs the worker polling loop until shutdown is requested or max_iterations is reached."""
        self.running = True
        await self.persist_heartbeat(status="running")
        try:
            await self.recover_stale_jobs()
            iterations = 0
            while not self.shutdown_requested:
                if max_iterations is not None and iterations >= max_iterations:
                    break
                iterations += 1
                claimed_id = await self.run_once()
                if iterations % 10 == 0:
                    await self.run_cleanup_sweep_if_enabled()
                    await self.run_rate_limit_cleanup_if_enabled()
                if iterations == 1 or iterations % max(1, settings.RETENTION_SWEEP_INTERVAL_TICKS) == 0:
                    await self.run_retention_sweep_if_enabled()
                if claimed_id is None and not self.shutdown_requested:
                    await asyncio.sleep(self.poll_interval_seconds)
        finally:
            self.running = False
            await self.persist_heartbeat(status="stopped")


async def _main() -> None:
    setup_logging(
        settings.LOG_LEVEL,
        log_format=settings.LOG_FORMAT,
        service_name="repomind-worker",
    )
    worker = IngestionWorker()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.request_shutdown)
        except NotImplementedError:
            # Windows event loops may not support add_signal_handler for SIGTERM
            pass

    logger.info("Starting RepoMind durable ingestion worker: %s", worker.worker_id)
    await worker.run_forever()
    logger.info("RepoMind durable ingestion worker stopped: %s", worker.worker_id)


if __name__ == "__main__":
    asyncio.run(_main())

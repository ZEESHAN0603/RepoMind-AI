import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional, Tuple
from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.repository import Repository


ACTIVE_JOB_STATUSES: Tuple[str, ...] = (
    "pending",
    "queued",
    "processing",
    "cloning",
    "extracting",
    "discovering",
    "analyzing",
    "retry_wait",
)

CLAIMABLE_JOB_STATUSES: Tuple[str, ...] = (
    "pending",
    "queued",
    "retry_wait",
)

IN_FLIGHT_JOB_STATUSES: Tuple[str, ...] = (
    "processing",
    "cloning",
    "extracting",
    "discovering",
    "analyzing",
)


class RepositoryIngestionJob(Base, TimestampMixin):
    """Tracks durable background ingestion job execution, locking, progress, retries, and errors."""

    __tablename__ = "repository_ingestion_jobs"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    repository_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    operation_type: Mapped[str] = mapped_column(String(40), default="ingest", nullable=False)
    snapshot_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    correlation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    zip_file_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    progress_percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_stage: Mapped[str] = mapped_column(String(100), default="Pending", nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    outcome_counted: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    worker_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationship
    repository: Mapped["Repository"] = relationship("Repository", back_populates="ingestion_jobs")

    __table_args__ = (
        Index(
            "uq_active_repo_ingestion_job",
            "repository_id",
            "operation_type",
            unique=True,
            postgresql_where=text(
                "status IN ('pending', 'queued', 'processing', 'cloning', 'extracting', 'discovering', 'analyzing', 'retry_wait')"
            ),
            sqlite_where=text(
                "status IN ('pending', 'queued', 'processing', 'cloning', 'extracting', 'discovering', 'analyzing', 'retry_wait')"
            ),
        ),
    )


import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class UserUsageSummary(Base, TimestampMixin):
    """Authoritative per-user cumulative usage totals (repositories, snapshots, stored bytes)."""

    __tablename__ = "user_usage_summaries"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    repository_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    snapshot_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stored_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_reconciled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class UserUsagePeriod(Base, TimestampMixin):
    """Authoritative per-user monthly ingestion usage counters."""

    __tablename__ = "user_usage_periods"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    period_month: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    ingestion_operations: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    successful_ingestions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_ingestions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (
        Index("uq_user_usage_period_month", "user_id", "period_month", unique=True),
    )


class StorageCleanupTask(Base, TimestampMixin):
    """Audit and retry log for remote storage object cleanup during repository/account deletion."""

    __tablename__ = "storage_cleanup_tasks"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    user_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    repository_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(50), default="snapshot", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    bytes_reclaimed: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    usage_adjusted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class StorageReservation(Base, TimestampMixin):
    """Transactional upload reservation to enforce global and per-user storage budgets concurrently."""

    __tablename__ = "storage_reservations"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    repository_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    committed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

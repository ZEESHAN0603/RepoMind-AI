import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional
from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.repository import Repository
    from app.models.user import User


class RepositorySnapshot(Base, TimestampMixin):
    """Tracks immutable repository source snapshots stored in durable object storage (Backblaze B2)."""

    __tablename__ = "repository_snapshots"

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
    owner_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    commit_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    commit_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    commit_author: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    commit_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    snapshot_tag: Mapped[str] = mapped_column(String(120), nullable=False)
    storage_provider: Mapped[str] = mapped_column(String(30), default="backblaze_b2", nullable=False)
    bucket_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    checksum_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    archive_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    source_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    excluded_file_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="uploading", nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    manifest_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_hashes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    repository: Mapped["Repository"] = relationship("Repository", back_populates="snapshots")
    owner: Mapped["User"] = relationship("User")

    __table_args__ = (
        Index("ix_repository_snapshots_repo_status", "repository_id", "status"),
        Index("ix_repository_snapshots_repo_commit", "repository_id", "commit_sha"),
    )

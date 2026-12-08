import uuid
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional
from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.github_authorized_repository import GitHubAuthorizedRepository
    from app.models.user import User


class GitHubConnection(Base, TimestampMixin):
    """Stores encrypted user GitHub App installation or legacy OAuth/PAT credentials."""

    __tablename__ = "github_connections"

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
    auth_type: Mapped[str] = mapped_column(String(30), default="oauth", nullable=False)
    installation_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    github_user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    github_username: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    account_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    account_avatar_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    repository_selection: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    permissions_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    encrypted_access_token: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    scope: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    connection_status: Mapped[str] = mapped_column(String(30), default="connected", nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="github_connection")
    authorized_repositories: Mapped[List["GitHubAuthorizedRepository"]] = relationship(
        "GitHubAuthorizedRepository",
        back_populates="connection",
        cascade="all, delete-orphan",
    )


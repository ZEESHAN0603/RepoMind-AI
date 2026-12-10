from typing import List, Optional
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ingestion_job import RepositoryIngestionJob
from app.models.repository import Repository


class RepositoryRepository:
    """Data access repository for Repository entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, repo_id: str) -> Optional[Repository]:
        query = (
            select(Repository)
            .options(selectinload(Repository.languages))
            .where(Repository.id == repo_id)
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_by_owner_and_url(self, owner_id: str, repository_url: str) -> Optional[Repository]:
        query = select(Repository).where(
            Repository.owner_id == owner_id,
            Repository.repository_url == repository_url,
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_with_details(self, repo_id: str) -> Optional[Repository]:
        query = (
            select(Repository)
            .options(
                selectinload(Repository.branches),
                selectinload(Repository.languages),
                selectinload(Repository.manifests),
                selectinload(Repository.ingestion_jobs),
            )
            .where(Repository.id == repo_id)
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_overview_details(self, repo_id: str) -> Optional[Repository]:
        """Loads repository metadata for overview without fetching all historical ingestion jobs."""
        query = (
            select(Repository)
            .options(
                selectinload(Repository.branches),
                selectinload(Repository.languages),
                selectinload(Repository.manifests),
            )
            .where(Repository.id == repo_id)
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_latest_ingestion_job(self, repo_id: str) -> Optional[RepositoryIngestionJob]:
        """Fetches only the most recent ingestion job for a repository."""
        query = (
            select(RepositoryIngestionJob)
            .where(RepositoryIngestionJob.repository_id == repo_id)
            .order_by(RepositoryIngestionJob.created_at.desc())
            .limit(1)
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def list_by_owner(self, owner_id: str) -> List[Repository]:
        query = (
            select(Repository)
            .options(selectinload(Repository.languages))
            .where(Repository.owner_id == owner_id)
            .order_by(Repository.created_at.desc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def create(self, repo: Repository) -> Repository:
        self.session.add(repo)
        await self.session.flush()
        await self.session.refresh(repo)
        return repo

    async def update(self, repo: Repository) -> Repository:
        await self.session.flush()
        await self.session.refresh(repo)
        return repo

    async def delete(self, repo: Repository) -> None:
        await self.session.delete(repo)
        await self.session.flush()

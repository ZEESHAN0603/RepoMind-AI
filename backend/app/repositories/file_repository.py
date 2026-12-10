from typing import List, Optional, Set, Tuple
from sqlalchemy import delete, exists, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.repository_branch import RepositoryBranch
from app.models.repository_file import RepositoryFile
from app.models.repository_language import RepositoryLanguage
from app.models.repository_manifest import RepositoryDependencyManifest


class FileRepository:
    """Data access repository for repository files, branches, languages, and manifests."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # File operations
    async def save_files_batch(self, files: List[RepositoryFile]) -> None:
        self.session.add_all(files)
        await self.session.flush()

    async def delete_files_by_repo(self, repo_id: str) -> None:
        await self.session.execute(
            delete(RepositoryFile).where(RepositoryFile.repository_id == repo_id)
        )
        await self.session.flush()

    async def list_files_by_repo(self, repo_id: str) -> List[RepositoryFile]:
        query = (
            select(RepositoryFile)
            .where(RepositoryFile.repository_id == repo_id)
            .order_by(RepositoryFile.path.asc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def list_files_by_max_depth(
        self, repo_id: str, max_depth: int
    ) -> Tuple[List[RepositoryFile], Set[str]]:
        """
        Fetches repository files/folders up to max_depth in SQL without loading
        deep files, and identifies boundary folders that have deeper children.
        """
        deeper_pattern = "/".join(["%"] * (max_depth + 1))
        query = (
            select(RepositoryFile)
            .where(
                RepositoryFile.repository_id == repo_id,
                ~RepositoryFile.path.like(deeper_pattern),
            )
            .order_by(RepositoryFile.path.asc())
        )
        result = await self.session.execute(query)
        files = list(result.scalars().all())

        boundary_folders = [
            (f.path or "").replace("\\", "/").strip("/")
            for f in files
            if f.file_type == "folder"
            and len((f.path or "").replace("\\", "/").strip("/").split("/")) == max_depth
        ]
        folder_paths_with_children: Set[str] = set()
        if boundary_folders:
            child_alias = aliased(RepositoryFile)
            child_exists = exists().where(
                child_alias.repository_id == repo_id,
                child_alias.path.like(RepositoryFile.path + "/%"),
            )
            deep_query = select(RepositoryFile.path).where(
                RepositoryFile.repository_id == repo_id,
                RepositoryFile.file_type == "folder",
                RepositoryFile.path.in_(boundary_folders),
                child_exists,
            )
            deep_res = await self.session.execute(deep_query)
            folder_paths_with_children = {
                (p or "").replace("\\", "/").strip("/") for p in deep_res.scalars().all()
            }

        return files, folder_paths_with_children

    async def list_files_by_prefix(self, repo_id: str, prefix: str) -> List[RepositoryFile]:
        escaped = (
            prefix.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        query = (
            select(RepositoryFile)
            .where(
                RepositoryFile.repository_id == repo_id,
                RepositoryFile.path.like(f"{escaped}/%", escape="\\"),
            )
            .order_by(RepositoryFile.path.asc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def list_files_by_search(
        self, repo_id: str, search: str, limit: int = 500
    ) -> List[RepositoryFile]:
        from sqlalchemy import func

        escaped = (
            search.lower()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        query = (
            select(RepositoryFile)
            .where(
                RepositoryFile.repository_id == repo_id,
                RepositoryFile.file_type == "file",
                func.lower(RepositoryFile.path).like(f"%{escaped}%", escape="\\"),
            )
            .order_by(RepositoryFile.path.asc())
            .limit(limit)
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def get_file_by_path(self, repo_id: str, path: str) -> Optional[RepositoryFile]:
        query = select(RepositoryFile).where(
            RepositoryFile.repository_id == repo_id,
            RepositoryFile.path == path,
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_file_by_id(self, repo_id: str, file_id: str) -> Optional[RepositoryFile]:
        query = select(RepositoryFile).where(
            RepositoryFile.repository_id == repo_id,
            RepositoryFile.id == file_id,
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    # Branch operations
    async def replace_branches(self, repo_id: str, branches: List[RepositoryBranch]) -> None:
        await self.session.execute(
            delete(RepositoryBranch).where(RepositoryBranch.repository_id == repo_id)
        )
        self.session.add_all(branches)
        await self.session.flush()

    async def list_branches_by_repo(self, repo_id: str) -> List[RepositoryBranch]:
        query = (
            select(RepositoryBranch)
            .where(RepositoryBranch.repository_id == repo_id)
            .order_by(RepositoryBranch.name.asc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    # Language operations
    async def replace_languages(self, repo_id: str, languages: List[RepositoryLanguage]) -> None:
        await self.session.execute(
            delete(RepositoryLanguage).where(RepositoryLanguage.repository_id == repo_id)
        )
        self.session.add_all(languages)
        await self.session.flush()

    async def list_languages_by_repo(self, repo_id: str) -> List[RepositoryLanguage]:
        query = (
            select(RepositoryLanguage)
            .where(RepositoryLanguage.repository_id == repo_id)
            .order_by(RepositoryLanguage.percentage.desc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    # Manifest operations
    async def replace_manifests(self, repo_id: str, manifests: List[RepositoryDependencyManifest]) -> None:
        await self.session.execute(
            delete(RepositoryDependencyManifest).where(RepositoryDependencyManifest.repository_id == repo_id)
        )
        self.session.add_all(manifests)
        await self.session.flush()

    async def list_manifests_by_repo(self, repo_id: str) -> List[RepositoryDependencyManifest]:
        query = (
            select(RepositoryDependencyManifest)
            .where(RepositoryDependencyManifest.repository_id == repo_id)
            .order_by(RepositoryDependencyManifest.file_path.asc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())


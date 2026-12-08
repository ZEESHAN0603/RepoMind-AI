from datetime import datetime
from typing import Any, Dict, List, Optional
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.github_authorized_repository import GitHubAuthorizedRepository
from app.models.github_connection import GitHubConnection


class GitHubConnectionRepository:
    """Data access repository for user GitHub App installations and legacy OAuth/PAT connections."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_user_id(self, user_id: str) -> Optional[GitHubConnection]:
        query = select(GitHubConnection).where(GitHubConnection.user_id == user_id)
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def get_by_installation_id(self, installation_id: str) -> List[GitHubConnection]:
        query = select(GitHubConnection).where(GitHubConnection.installation_id == str(installation_id))
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def upsert(
        self,
        user_id: str,
        github_user_id: Optional[str],
        github_username: Optional[str],
        encrypted_token: Optional[str],
        scope: Optional[str],
        *,
        auth_type: str = "oauth",
        installation_id: Optional[str] = None,
        account_type: Optional[str] = None,
        account_avatar_url: Optional[str] = None,
        repository_selection: Optional[str] = None,
        permissions_json: Optional[str] = None,
        expires_at: Optional[datetime] = None,
        connection_status: str = "connected",
        last_error: Optional[str] = None,
        last_synced_at: Optional[datetime] = None,
    ) -> GitHubConnection:
        existing = await self.get_by_user_id(user_id)
        if existing:
            existing.auth_type = auth_type
            existing.installation_id = installation_id
            existing.github_user_id = github_user_id
            existing.github_username = github_username
            existing.account_type = account_type
            existing.account_avatar_url = account_avatar_url
            existing.repository_selection = repository_selection
            existing.permissions_json = permissions_json
            existing.encrypted_access_token = encrypted_token
            existing.scope = scope
            existing.expires_at = expires_at
            existing.connection_status = connection_status
            existing.last_error = last_error
            if last_synced_at is not None:
                existing.last_synced_at = last_synced_at
            await self.session.flush()
            await self.session.refresh(existing)
            return existing

        new_conn = GitHubConnection(
            user_id=user_id,
            auth_type=auth_type,
            installation_id=installation_id,
            github_user_id=github_user_id,
            github_username=github_username,
            account_type=account_type,
            account_avatar_url=account_avatar_url,
            repository_selection=repository_selection,
            permissions_json=permissions_json,
            encrypted_access_token=encrypted_token,
            scope=scope,
            expires_at=expires_at,
            connection_status=connection_status,
            last_error=last_error,
            last_synced_at=last_synced_at,
        )
        self.session.add(new_conn)
        await self.session.flush()
        await self.session.refresh(new_conn)
        return new_conn

    async def delete_by_user_id(self, user_id: str) -> bool:
        existing = await self.get_by_user_id(user_id)
        if existing:
            await self.session.delete(existing)
            await self.session.flush()
            return True
        return False

    async def update_status_by_installation_id(
        self,
        installation_id: str,
        connection_status: str,
        last_error: Optional[str] = None,
        clear_token: bool = False,
    ) -> int:
        conns = await self.get_by_installation_id(installation_id)
        for conn in conns:
            conn.connection_status = connection_status
            conn.last_error = last_error
            if clear_token:
                conn.encrypted_access_token = None
                conn.expires_at = None
        if conns:
            await self.session.flush()
        return len(conns)

    async def list_authorized_repositories(
        self, user_id: str
    ) -> List[GitHubAuthorizedRepository]:
        query = (
            select(GitHubAuthorizedRepository)
            .where(GitHubAuthorizedRepository.user_id == user_id)
            .order_by(GitHubAuthorizedRepository.full_name.asc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def get_authorized_repository(
        self, user_id: str, full_name: str
    ) -> Optional[GitHubAuthorizedRepository]:
        query = select(GitHubAuthorizedRepository).where(
            GitHubAuthorizedRepository.user_id == user_id,
            GitHubAuthorizedRepository.full_name == full_name,
        )
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    async def replace_authorized_repositories(
        self,
        user_id: str,
        connection_id: str,
        repositories: List[Dict[str, Any]],
        synced_at: datetime,
    ) -> List[GitHubAuthorizedRepository]:
        await self.session.execute(
            delete(GitHubAuthorizedRepository).where(
                GitHubAuthorizedRepository.user_id == user_id
            )
        )
        created: List[GitHubAuthorizedRepository] = []
        for repo in repositories:
            item = GitHubAuthorizedRepository(
                user_id=user_id,
                github_connection_id=connection_id,
                github_repo_id=str(repo["github_repo_id"]),
                owner=repo["owner"],
                name=repo["name"],
                full_name=repo["full_name"],
                html_url=repo["html_url"],
                default_branch=repo.get("default_branch") or "main",
                is_private=bool(repo.get("is_private", False)),
                permissions_json=repo.get("permissions_json"),
                synced_at=synced_at,
            )
            self.session.add(item)
            created.append(item)
        await self.session.flush()
        return created

    async def remove_authorized_repositories_by_full_names(
        self,
        installation_id: str,
        full_names: List[str],
    ) -> int:
        if not full_names:
            return 0
        conns = await self.get_by_installation_id(installation_id)
        if not conns:
            return 0
        conn_ids = [c.id for c in conns]
        res = await self.session.execute(
            delete(GitHubAuthorizedRepository).where(
                GitHubAuthorizedRepository.github_connection_id.in_(conn_ids),
                GitHubAuthorizedRepository.full_name.in_(full_names),
            )
        )
        await self.session.flush()
        return int(res.rowcount or 0)

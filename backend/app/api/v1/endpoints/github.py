import json
import secrets
from typing import Any, Dict, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.config import settings
from app.core.crypto import encrypt_secret
from app.core.exceptions import BadRequestException, ForbiddenException
from app.core.logging import logger
from app.db.session import get_db
from app.models.github_connection import GitHubConnection
from app.models.user import User
from app.repositories.github_connection_repository import GitHubConnectionRepository
from app.schemas.repository import (
    GitHubAppCallbackRequest,
    GitHubAuthorizedRepoItem,
    GitHubConnectUrlResponse,
    GitHubStatusResponse,
    GitHubTokenConnectRequest,
)
from app.schemas.token import MessageResponse
from app.services.github_app_service import GitHubAppService
from app.services.github_service import GitHubService

router = APIRouter()
optional_bearer = HTTPBearer(auto_error=False)


async def _build_status_response(
    db: AsyncSession,
    user_id: str,
    conn: Optional[GitHubConnection],
) -> GitHubStatusResponse:
    app_configured = GitHubAppService.is_configured()
    if not conn:
        return GitHubStatusResponse(
            is_connected=False,
            connection_status="disconnected",
            app_configured=app_configured,
        )

    conn_repo = GitHubConnectionRepository(db)
    repos = await conn_repo.list_authorized_repositories(user_id)
    is_active = conn.connection_status == "connected" and (
        bool(conn.encrypted_access_token) or bool(conn.installation_id)
    )
    manage_url = GitHubAppService.get_manage_installation_url(
        conn.installation_id,
        account_type=conn.account_type,
        account_login=conn.github_username,
    )

    return GitHubStatusResponse(
        is_connected=is_active,
        auth_type=conn.auth_type,
        connection_status=conn.connection_status,
        github_username=conn.github_username,
        account_type=conn.account_type,
        account_avatar_url=conn.account_avatar_url,
        installation_id=conn.installation_id,
        repository_selection=conn.repository_selection,
        scope=conn.scope,
        connected_at=conn.updated_at,
        last_synced_at=conn.last_synced_at,
        last_error=conn.last_error,
        authorized_repos_count=len(repos),
        authorized_repositories=[GitHubAuthorizedRepoItem.model_validate(r) for r in repos],
        manage_installation_url=manage_url,
        app_configured=app_configured,
    )


@router.get(
    "/connect",
    response_model=GitHubConnectUrlResponse,
    summary="Get GitHub App installation or OAuth authorization URL",
    description="Generates a secure GitHub App installation link (or legacy OAuth link if App is not configured).",
)
async def get_github_connect_url(
    current_user: User = Depends(get_current_user),
) -> GitHubConnectUrlResponse:
    if GitHubAppService.is_configured():
        state = GitHubAppService.create_install_state(current_user.id)
        install_url = GitHubAppService.get_installation_url(state)
        return GitHubConnectUrlResponse(authorization_url=install_url, mode="github_app")

    state = f"{current_user.id}:{secrets.token_urlsafe(16)}"
    auth_url = GitHubService.get_oauth_authorization_url(state)
    return GitHubConnectUrlResponse(authorization_url=auth_url, mode="oauth")


@router.post(
    "/app/callback",
    response_model=GitHubStatusResponse,
    summary="Complete GitHub App installation callback",
    description="Validates signed state, exchanges installation_id for short-lived token, and syncs authorized repositories.",
)
async def complete_github_app_callback(
    payload: GitHubAppCallbackRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> GitHubStatusResponse:
    GitHubAppService.verify_install_state(payload.state, current_user.id)
    conn = await GitHubAppService.sync_installation_for_user(
        session=db,
        user_id=current_user.id,
        installation_id=payload.installation_id,
    )
    return await _build_status_response(db, current_user.id, conn)


@router.post(
    "/sync",
    response_model=GitHubStatusResponse,
    summary="Synchronize GitHub App installation and repositories",
    description="Refreshes installation metadata, token, and authorized repository list from GitHub.",
)
async def sync_github_installation(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> GitHubStatusResponse:
    conn_repo = GitHubConnectionRepository(db)
    conn = await conn_repo.get_by_user_id(current_user.id)
    if not conn or conn.auth_type != "github_app" or not conn.installation_id:
        raise BadRequestException("No GitHub App installation is connected for your account.")

    try:
        updated_conn = await GitHubAppService.sync_installation_for_user(
            session=db,
            user_id=current_user.id,
            installation_id=conn.installation_id,
        )
        return await _build_status_response(db, current_user.id, updated_conn)
    except ForbiddenException as exc:
        await conn_repo.update_status_by_installation_id(
            conn.installation_id,
            connection_status="revoked",
            last_error=exc.message[:500],
            clear_token=True,
        )
        await db.commit()
        raise


@router.post(
    "/token",
    response_model=GitHubStatusResponse,
    summary="Connect GitHub via Personal Access Token (Legacy)",
    description="Verifies a GitHub Personal Access Token, encrypts it at rest, and links the GitHub account.",
)
async def connect_github_token(
    payload: GitHubTokenConnectRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> GitHubStatusResponse:
    token = payload.access_token.strip()
    gh_user = await GitHubService.get_authenticated_user(token)
    gh_username = gh_user.get("login")
    gh_user_id = str(gh_user.get("id"))

    encrypted_token = encrypt_secret(token)
    conn_repo = GitHubConnectionRepository(db)
    conn = await conn_repo.upsert(
        user_id=current_user.id,
        github_user_id=gh_user_id,
        github_username=gh_username,
        encrypted_token=encrypted_token,
        scope="personal_access_token",
        auth_type="pat",
        connection_status="connected",
        last_error=None,
    )
    await db.commit()
    return await _build_status_response(db, current_user.id, conn)


@router.get(
    "/callback",
    summary="GitHub App or OAuth callback",
    description="Handles GitHub App installation redirects or legacy OAuth code exchange.",
)
async def github_oauth_callback(
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    installation_id: Optional[str] = Query(None),
    setup_action: Optional[str] = Query(None),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_bearer),
    db: AsyncSession = Depends(get_db),
):
    # If GitHub redirected a browser directly to the backend Setup URL, forward to frontend /settings
    if installation_id and not credentials:
        params: Dict[str, str] = {"installation_id": installation_id}
        if state:
            params["state"] = state
        if setup_action:
            params["setup_action"] = setup_action
        frontend_base = settings.FRONTEND_URL.rstrip("/")
        return RedirectResponse(url=f"{frontend_base}/settings?{urlencode(params)}")

    current_user = await get_current_user(credentials=credentials, db=db)
    if not code or not state:
        raise BadRequestException("Missing OAuth code or state parameter")

    if not state.startswith(f"{current_user.id}:"):
        raise BadRequestException("Invalid or forged OAuth state parameter")

    token_data = await GitHubService.exchange_oauth_code(code)
    access_token = token_data.get("access_token")
    if not access_token:
        raise BadRequestException("No access token returned by GitHub")

    scope = token_data.get("scope", "")
    gh_user = await GitHubService.get_authenticated_user(access_token)
    gh_username = gh_user.get("login")
    gh_user_id = str(gh_user.get("id"))

    encrypted_token = encrypt_secret(access_token)
    conn_repo = GitHubConnectionRepository(db)
    conn = await conn_repo.upsert(
        user_id=current_user.id,
        github_user_id=gh_user_id,
        github_username=gh_username,
        encrypted_token=encrypted_token,
        scope=scope,
        auth_type="oauth",
        connection_status="connected",
        last_error=None,
    )
    await db.commit()
    return await _build_status_response(db, current_user.id, conn)


@router.get(
    "/status",
    response_model=GitHubStatusResponse,
    summary="Check GitHub connection status",
    description="Returns GitHub App installation status, account metadata, and authorized repositories.",
)
async def get_github_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> GitHubStatusResponse:
    conn_repo = GitHubConnectionRepository(db)
    conn = await conn_repo.get_by_user_id(current_user.id)
    return await _build_status_response(db, current_user.id, conn)


@router.delete(
    "/disconnect",
    response_model=MessageResponse,
    summary="Disconnect GitHub account",
    description="Revokes stored GitHub connection and deletes credentials and authorized repository records for the current user.",
)
async def disconnect_github(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    conn_repo = GitHubConnectionRepository(db)
    deleted = await conn_repo.delete_by_user_id(current_user.id)
    await db.commit()
    if not deleted:
        return MessageResponse(message="No active GitHub connection to disconnect")
    return MessageResponse(message="GitHub account successfully disconnected")


@router.post(
    "/webhook",
    summary="GitHub App webhook receiver",
    description="Handles installation and installation_repositories events with HMAC SHA-256 verification.",
)
async def github_app_webhook(
    request: Request,
    x_github_event: Optional[str] = Header(None),
    x_hub_signature_256: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    body = await request.body()
    if settings.GITHUB_WEBHOOK_SECRET.strip():
        if not GitHubAppService.verify_webhook_signature(body, x_hub_signature_256):
            raise ForbiddenException("Invalid GitHub webhook signature.")

    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        raise BadRequestException("Invalid JSON webhook payload.")

    action = payload.get("action")
    installation = payload.get("installation") or {}
    installation_id = installation.get("id")
    if not installation_id:
        return {"status": "ignored", "reason": "missing installation id"}

    conn_repo = GitHubConnectionRepository(db)
    inst_id_str = str(installation_id)

    if x_github_event == "installation":
        if action == "deleted":
            await conn_repo.update_status_by_installation_id(
                inst_id_str,
                connection_status="revoked",
                last_error="GitHub App installation was uninstalled on GitHub.",
                clear_token=True,
            )
            await db.commit()
        elif action == "suspend":
            await conn_repo.update_status_by_installation_id(
                inst_id_str,
                connection_status="suspended",
                last_error="GitHub App installation was suspended on GitHub.",
                clear_token=True,
            )
            await db.commit()
        elif action == "unsuspend":
            await conn_repo.update_status_by_installation_id(
                inst_id_str,
                connection_status="connected",
                last_error=None,
                clear_token=False,
            )
            await db.commit()
    elif x_github_event == "installation_repositories":
        removed = [r.get("full_name") for r in payload.get("repositories_removed", []) if r.get("full_name")]
        if removed:
            await conn_repo.remove_authorized_repositories_by_full_names(inst_id_str, removed)
            await db.commit()
        if action == "added":
            conns = await conn_repo.get_by_installation_id(inst_id_str)
            for conn in conns:
                try:
                    await GitHubAppService.sync_installation_for_user(db, conn.user_id, inst_id_str)
                except Exception as exc:
                    logger.warning("Webhook repo sync failed for user %s: %s", conn.user_id, exc)

    return {"status": "ok", "event": x_github_event, "action": action}

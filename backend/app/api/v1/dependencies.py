import hmac
from typing import Optional
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import UnauthorizedException
from app.core.security import decode_token
from app.db.session import get_db
from app.models.user import User
from app.repositories.user_repository import UserRepository

# Use HTTPBearer for clean Swagger UI authorization
security = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Dependency that extracts, decodes, and validates the JWT Bearer token."""
    if not credentials or not credentials.credentials:
        raise UnauthorizedException("Authentication credentials were not provided")

    token = credentials.credentials
    payload = decode_token(token)

    if payload.get("type") != "access":
        raise UnauthorizedException("Invalid token type: expected access token")

    user_id: Optional[str] = payload.get("sub")
    if not user_id:
        raise UnauthorizedException("Could not validate credentials: missing subject claim")

    user_repo = UserRepository(db)
    user = await user_repo.get_by_id(user_id)

    if not user:
        raise UnauthorizedException("User not found")

    if not user.is_active:
        raise UnauthorizedException("Inactive user account")

    return user


async def require_ops_token(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> None:
    """Validates the internal operations bearer token using constant-time comparison."""
    expected = (settings.OPS_HEALTH_TOKEN or "").strip()
    if not expected:
        raise UnauthorizedException("Internal operations authentication is not configured")

    if not credentials or not credentials.credentials:
        raise UnauthorizedException("Operations authentication credentials were not provided")

    provided = credentials.credentials.strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise UnauthorizedException("Invalid operations authentication credentials")


"""Customer auth: HS256 JWT whose `sub` is the wallet owner. Internal routes: a static service token."""

import hmac
from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings
from app.errors import Unauthorized

ALGORITHM = "HS256"

_bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def issue_token(settings: Settings, owner_id: str, ttl: timedelta = timedelta(hours=1)) -> str:
    now = datetime.now(UTC)
    claims = {"sub": owner_id, "aud": settings.jwt_audience, "iat": now, "exp": now + ttl}
    return jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm=ALGORITHM)


def decode_owner(settings: Settings, token: str) -> str:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[ALGORITHM],
            audience=settings.jwt_audience,
            options={"require": ["sub", "exp", "aud"]},
        )
    except jwt.PyJWTError:
        raise Unauthorized("invalid or expired token") from None
    owner_id = claims.get("sub")
    if not isinstance(owner_id, str) or not owner_id:
        raise Unauthorized("token has no subject")
    return owner_id


async def current_owner(request: Request, credentials: Credentials) -> str:
    if credentials is None:
        raise Unauthorized("missing bearer token")
    return decode_owner(_settings(request), credentials.credentials)


async def require_service(request: Request, credentials: Credentials) -> None:
    expected = _settings(request).service_token.get_secret_value().encode()
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), expected):
        raise Unauthorized("service token required")


Owner = Annotated[str, Depends(current_owner)]
Service = Depends(require_service)

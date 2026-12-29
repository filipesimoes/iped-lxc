import secrets
from typing import Optional
from fastapi import Request, Security, HTTPException, status
from fastapi.security import APIKeyHeader
from app.config import settings

# Setup security scheme (header only)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = parts[1].strip()
        return token or None
    return None


async def verify_api_key(
    request: Request,
    api_key_h: Optional[str] = Security(api_key_header),
):
    if not settings.API_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="API Key is not configured on the server."
        )

    # 1. Primary authentication: X-API-Key header
    if api_key_h is not None:
        if secrets.compare_digest(api_key_h, settings.API_KEY):
            return api_key_h
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API Key."
        )

    # 2. MCP fallback: Authorization: Bearer <API_KEY> scoped to /mcp endpoints
    if request.url.path.rstrip("/").endswith("/mcp"):
        bearer_token = _extract_bearer_token(request.headers.get("authorization"))
        if bearer_token and secrets.compare_digest(bearer_token, settings.API_KEY):
            return bearer_token

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API Key."
    )

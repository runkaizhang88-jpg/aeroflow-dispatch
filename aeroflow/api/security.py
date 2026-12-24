"""API authentication guard and HTTP security response headers middleware."""

from __future__ import annotations

import hmac
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request, status
from starlette.middleware.base import BaseHTTPMiddleware

from aeroflow.config import AppSettings


def build_auth_dependency(settings: AppSettings):
    """Return a FastAPI dependency enforcing timing-safe Bearer or X-API-Key authentication."""

    def verify_request_auth(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> None:
        if not settings.auth_required:
            return

        candidate = ""
        if authorization and authorization.lower().startswith("bearer "):
            candidate = authorization[7:].strip()
        elif x_api_key:
            candidate = x_api_key.strip()

        if not candidate or not hmac.compare_digest(candidate, settings.api_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required: supply valid Authorization Bearer token or X-API-Key.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return Depends(verify_request_auth)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply hardened security headers across UI and API responses."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

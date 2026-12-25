"""RBAC authentication guard (Bearer / X-API-Key) and hardened HTTP security response headers."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from fastapi import Depends, Header, HTTPException, Request, status
from starlette.middleware.base import BaseHTTPMiddleware

from aeroflow.config import AppSettings, RBACUser


@dataclass(frozen=True)
class Principal:
    user_id: str
    name: str
    role: str  # ADMIN | DISPATCHER | CAPTAIN | VIEWER
    license_no: str


DEV_PRINCIPAL = Principal(
    user_id="dev_local",
    name="Local Dispatch Workstation",
    role="ADMIN",
    license_no="DEV-OCC-0000",
)


def _match_user(candidate: str, users: Tuple[RBACUser, ...]) -> Optional[RBACUser]:
    matched: Optional[RBACUser] = None
    for user in users:
        if user.api_key and hmac.compare_digest(candidate, user.api_key):
            matched = user
    return matched


def build_principal_resolver(settings: AppSettings) -> Callable[..., Principal]:
    """Return a FastAPI callable resolving and authenticating the active RBAC principal."""
    principals = settings.effective_users

    def resolve_principal(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> Principal:
        if not settings.auth_required:
            return DEV_PRINCIPAL

        candidate = ""
        if authorization and authorization.lower().startswith("bearer "):
            candidate = authorization[7:].strip()
        elif x_api_key:
            candidate = x_api_key.strip()

        user = _match_user(candidate, principals) if candidate else None
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required: supply valid Authorization Bearer token or X-API-Key.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return Principal(
            user_id=user.user_id,
            name=user.name,
            role=user.role,
            license_no=user.license_no,
        )

    return resolve_principal


def build_auth_dependency(settings: AppSettings):
    """Backward-compatible general auth dependency accepting any authenticated RBAC role."""
    return Depends(build_principal_resolver(settings))


def build_role_dependency(settings: AppSettings, allowed_roles: Tuple[str, ...]):
    """Enforce RBAC role membership on sensitive endpoints (e.g., DISPATCHER/CAPTAIN sign-off, ADMIN sync)."""
    resolver = build_principal_resolver(settings)
    allowed = {r.upper() for r in allowed_roles}

    def check_role(principal: Principal = Depends(resolver)) -> Principal:
        if principal.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"RBAC Forbidden: role '{principal.role}' lacks permission (requires one of {sorted(allowed)}).",
            )
        return principal

    return Depends(check_role)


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

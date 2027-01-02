"""
Enterprise RBAC authentication guard (Bearer API Key OR Expiring Revocable Session JWT),
multi-tenant airline isolation, X-Request-ID tracing, and hardened security headers.
"""

from __future__ import annotations

import hmac
import re
import uuid
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from fastapi import Depends, Header, HTTPException, Request, status
from starlette.middleware.base import BaseHTTPMiddleware

from aeroflow.config import VALID_ROLES, AppSettings, RBACUser
from aeroflow.observability import METRICS
from aeroflow.security.oidc import ALLOWED_OIDC_ROLES, OIDCVerifier
from aeroflow.security.pki import verify_session_token
from aeroflow.storage.db import DispatchStore

_VALID_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")

REGULATOR_ROLES = frozenset({"CAAC_INSPECTOR", "GROUP_AUDITOR"})
READ_ONLY_ROLES = frozenset({"VIEWER", "CAAC_INSPECTOR", "GROUP_AUDITOR"})
ALL_VALID_ROLES = frozenset(VALID_ROLES)


def is_regulator_role(role: Optional[str]) -> bool:
    """Return True for strictly read-only national/group regulatory oversight roles."""
    return str(role or "").strip().upper() in REGULATOR_ROLES


def is_read_only_role(role: Optional[str]) -> bool:
    """Return True for strictly read-only roles that must never mutate operational state."""
    return str(role or "").strip().upper() in READ_ONLY_ROLES


@dataclass(frozen=True)
class Principal:
    user_id: str
    name: str
    role: str  # PLATFORM_ADMIN | ADMIN | CHIEF_DISPATCHER | DISPATCHER | CAPTAIN | VIEWER | CAAC_INSPECTOR | GROUP_AUDITOR
    license_no: str
    airline_id: str = "DEFAULT"
    jti: Optional[str] = None
    token_exp: Optional[int] = None


DEV_PRINCIPAL = Principal(
    user_id="dev_local",
    name="Local Dispatch Workstation",
    role="ADMIN",
    license_no="DEV-OCC-0000",
    airline_id="DEFAULT",
)


def _match_user(candidate: str, users: Tuple[RBACUser, ...]) -> Optional[RBACUser]:
    matched: Optional[RBACUser] = None
    for user in users:
        if user.api_key and hmac.compare_digest(candidate, user.api_key):
            matched = user
    return matched


def build_principal_resolver(
    settings: AppSettings,
    store: Optional[DispatchStore] = None,
) -> Callable[..., Principal]:
    """Resolve authenticated RBAC Principal from OIDC/JWKS JWT, local expiring session JWT, or static API key."""
    principals = settings.effective_users
    session_secret = settings.effective_session_secret
    oidc_verifier = OIDCVerifier(
        issuer=settings.oidc_issuer,
        audience=settings.oidc_audience,
        jwks_json=settings.oidc_jwks_json,
    )

    def resolve_principal(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> Principal:
        if not settings.auth_required and not (oidc_verifier.enabled and authorization):
            return DEV_PRINCIPAL

        candidate = ""
        if authorization and authorization.lower().startswith("bearer "):
            candidate = authorization[7:].strip()
        elif x_api_key:
            candidate = x_api_key.strip()

        if not candidate:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required: supply valid OIDC/Bearer JWT or X-API-Key.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 1. Try asymmetric OIDC / JWKS JWT (RS256 / ES256 / EdDSA) first when enabled
        if candidate.count(".") == 2 and oidc_verifier.enabled:
            oidc_claims = oidc_verifier.verify_jwt(candidate)
            if oidc_claims is not None:
                jti = str(oidc_claims.get("jti", ""))
                if store is not None and jti and store.is_token_revoked(jti):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="OIDC token has been revoked.",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                raw_role = str(oidc_claims.get("role") or oidc_claims.get("aeroflow_role") or "VIEWER").strip().upper()
                role = raw_role if raw_role in (ALLOWED_OIDC_ROLES | REGULATOR_ROLES) else "VIEWER"
                return Principal(
                    user_id=str(oidc_claims.get("sub", "oidc_user")),
                    name=str(oidc_claims.get("name") or oidc_claims.get("preferred_username") or "OIDC Principal"),
                    role=role,
                    license_no=str(oidc_claims.get("lic") or oidc_claims.get("license_no") or "OIDC-LIC"),
                    airline_id=str(oidc_claims.get("tid") or oidc_claims.get("airline_id") or "DEFAULT").upper(),
                    jti=jti or None,
                    token_exp=int(oidc_claims.get("exp", 0)) or None,
                )

        # 2. Try expiring signed local session token (HS256 JWT-compact)
        if candidate.count(".") == 2:
            claims = verify_session_token(candidate, session_secret)
            if claims is not None:
                jti = str(claims.get("jti", ""))
                if store is not None and jti and store.is_token_revoked(jti):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Session token has been revoked. Please sign in again.",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                raw_role = str(claims.get("role", "VIEWER")).strip().upper()
                role = raw_role if raw_role in (ALLOWED_OIDC_ROLES | ALL_VALID_ROLES) else "VIEWER"
                return Principal(
                    user_id=str(claims.get("sub", "usr")),
                    name=str(claims.get("name", "User")),
                    role=role,
                    license_no=str(claims.get("lic", "N/A")),
                    airline_id=str(claims.get("tid", "DEFAULT")).upper(),
                    jti=jti or None,
                    token_exp=int(claims.get("exp", 0)) or None,
                )

        # 3. Fall back to constant-time API key match
        user = _match_user(candidate, principals)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired credentials.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return Principal(
            user_id=user.user_id,
            name=user.name,
            role=user.role.strip().upper(),
            license_no=user.license_no,
            airline_id=user.airline_id,
        )

    return resolve_principal


def build_auth_dependency(settings: AppSettings, store: Optional[DispatchStore] = None):
    return Depends(build_principal_resolver(settings, store))


def build_role_dependency(
    settings: AppSettings,
    allowed_roles: Tuple[str, ...],
    store: Optional[DispatchStore] = None,
    resolver: Optional[Callable[..., Principal]] = None,
    *,
    reject_read_only: bool = False,
):
    eff_resolver = resolver or build_principal_resolver(settings, store)
    allowed = {r.upper() for r in allowed_roles}

    def check_role(principal: Principal = Depends(eff_resolver)) -> Principal:
        if reject_read_only and is_read_only_role(principal.role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"RBAC Forbidden: read-only role '{principal.role}' is not permitted on write/mutation endpoints.",
            )
        if principal.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"RBAC Forbidden: role '{principal.role}' lacks permission (requires one of {sorted(allowed)}).",
            )
        return principal

    return Depends(check_role)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply hardened security headers, sanitized correlation X-Request-ID, and HTTP metrics."""

    async def dispatch(self, request: Request, call_next):
        raw_req_id = (request.headers.get("x-request-id") or "").strip()
        req_id = raw_req_id if _VALID_REQUEST_ID_RE.fullmatch(raw_req_id) else f"req_{uuid.uuid4().hex[:12]}"
        response = await call_next(request)
        METRICS.record_http(response.status_code)
        response.headers["X-Request-ID"] = req_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

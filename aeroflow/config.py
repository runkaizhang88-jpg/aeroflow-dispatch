"""
Runtime configuration, multi-tenant RBAC principals, PKI/OIDC/database hooks,
and hardened production deployment defaults for AeroFlow Dispatch v3.0.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_ROLES = (
    "PLATFORM_ADMIN",
    "ADMIN",
    "CHIEF_DISPATCHER",
    "DISPATCHER",
    "CAPTAIN",
    "VIEWER",
    "CAAC_INSPECTOR",
    "GROUP_AUDITOR",
)
VALID_CRYPTO_SUITES = ("DUAL", "GM_SM2", "INTERNATIONAL")


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_csv(val: str | None, default: List[str]) -> List[str]:
    if val is None or not val.strip():
        return list(default)
    return [item.strip() for item in val.split(",") if item.strip()]


@dataclass(frozen=True)
class RBACUser:
    """API principal with strict role, license, and multi-tenant airline binding."""

    user_id: str
    name: str
    role: str
    license_no: str
    api_key: str = ""
    password_hash: str = ""
    airline_id: str = "DEFAULT"


def _parse_users(raw_json: str | None, fallback_api_key: str) -> Tuple[RBACUser, ...]:
    users: List[RBACUser] = []
    if raw_json and raw_json.strip():
        parsed = json.loads(raw_json)
        if not isinstance(parsed, list):
            raise RuntimeError("AEROFLOW_USERS_JSON must be a JSON array of user objects.")
        for idx, item in enumerate(parsed):
            role = str(item.get("role", "VIEWER")).upper()
            if role not in VALID_ROLES:
                raise RuntimeError(f"Invalid RBAC role '{role}' in AEROFLOW_USERS_JSON[{idx}]")
            key = str(item.get("api_key", "")).strip()
            pw_hash = str(item.get("password_hash", "")).strip()
            users.append(
                RBACUser(
                    user_id=str(item.get("user_id") or f"usr_{idx}"),
                    name=str(item.get("name") or item.get("user_id") or f"User {idx}"),
                    role=role,
                    license_no=str(item.get("license_no") or "N/A"),
                    api_key=key,
                    password_hash=pw_hash,
                    airline_id=str(item.get("airline_id") or "DEFAULT").upper(),
                )
            )
    if fallback_api_key and not any(u.api_key == fallback_api_key for u in users):
        users.append(
            RBACUser(
                user_id="admin_key",
                name="OCC Administrator",
                role="ADMIN",
                license_no="OCC-ADM-0001",
                api_key=fallback_api_key,
                airline_id="DEFAULT",
            )
        )
    return tuple(users)


_DEV_RUNTIME_SECRET = secrets.token_hex(24)


@dataclass(frozen=True)
class AppSettings:
    env: str = "development"
    host: str = "127.0.0.1"
    port: int = 8765
    cors_origins: List[str] = field(
        default_factory=lambda: ["http://127.0.0.1:8765", "http://localhost:8765"]
    )
    auth_mode: str = "auto"  # auto | required | disabled
    api_key: str = ""
    users: Tuple[RBACUser, ...] = field(default_factory=tuple)
    session_secret: str = ""
    session_ttl_sec: int = 3600
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_json: str = ""
    users_file: str = ""  # Mounted Kubernetes Secret / Vault JSON file (avoids plaintext .env AEROFLOW_USERS_JSON)
    rfc3161_tsa_url: str = ""
    hsm_provider: str = "LOCAL_SOFTWARE_VAULT"
    crypto_suite: str = "DUAL"  # DUAL | GM_SM2 | INTERNATIONAL (GM/T SM2+SM3 + Ed25519)
    compute_workers: int = 8  # Bounded 1..64 concurrent workers for DistributedComputePool
    wafs_grib2_path: str = ""
    data_dir: str = field(default_factory=lambda: str(PROJECT_ROOT / "var"))
    database_url: str = ""  # PostgreSQL/Xinchuang DSN (postgresql://, opengauss://, kingbase://, dm://) or SQLite WAL
    redis_url: str = ""  # Distributed Redis URL (redis://...) for cache/lock/rate-limit
    allow_live_fetch: bool = True
    allow_hot_reload: bool = False  # Strictly blocked in production for deterministic reproducibility
    live_cache_ttl_sec: int = 300
    max_metar_age_min: int = 90
    max_nodes_per_request: int = 200
    max_edges_per_request: int = 500
    stream_timeout_sec: float = 90.0
    # Configurable external provider endpoints (supports commercial / self-hosted / WAFS feeds)
    noaa_base_url: str = "https://aviationweather.gov/api/data"
    open_meteo_url: str = "https://api.open-meteo.com/v1/forecast"
    open_meteo_api_key: str = ""
    notam_api_url: str = ""
    faa_client_id: str = ""
    faa_client_secret: str = ""

    @property
    def is_production(self) -> bool:
        # Fail-closed: only explicit development/dev/test relax production security guardrails
        return self.env.strip().lower() not in ("development", "dev", "test")

    @property
    def hot_reload_permitted(self) -> bool:
        return (not self.is_production) and self.allow_hot_reload

    @property
    def effective_session_secret(self) -> str:
        if self.session_secret:
            return self.session_secret
        if self.api_key and not self.is_production:
            return f"session::{self.api_key}"
        if self.is_production:
            raise RuntimeError(
                "Refusing to sign/verify session tokens in production without AEROFLOW_SESSION_SECRET (>= 32 chars)."
            )
        return _DEV_RUNTIME_SECRET

    @property
    def effective_users(self) -> Tuple[RBACUser, ...]:
        if self.users:
            return self.users
        if self.api_key:
            return (
                RBACUser(
                    user_id="admin_key",
                    name="OCC Administrator",
                    role="ADMIN",
                    license_no="OCC-ADM-0001",
                    api_key=self.api_key,
                    airline_id="DEFAULT",
                ),
            )
        return ()

    @property
    def auth_required(self) -> bool:
        mode = self.auth_mode.lower()
        if mode == "required":
            return True
        if mode == "disabled":
            return False
        return self.is_production or bool(self.effective_users) or bool(self.oidc_issuer or self.oidc_jwks_json)

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "aeroflow.db"

    @property
    def pki_dir(self) -> Path:
        return Path(self.data_dir) / "pki"

    @property
    def cache_dir(self) -> Path:
        return Path(self.data_dir) / "external_cache"

    @property
    def storage_engine_label(self) -> str:
        low = self.database_url.strip().lower()
        if low.startswith("opengauss://"):
            return "opengauss-xinchuang"
        if low.startswith(("kingbase://", "kingbase8://")):
            return "kingbasees-xinchuang"
        if low.startswith(("dm://", "dm8://")):
            return "dameng-dm8-xinchuang"
        if low.startswith(("postgres://", "postgresql://")):
            return "postgresql-dsn"
        return "sqlite-wal"

    def validate(self) -> List[str]:
        warnings: List[str] = []
        suite = (self.crypto_suite or "").strip().upper()
        if suite not in VALID_CRYPTO_SUITES:
            raise RuntimeError(
                f"Invalid AEROFLOW_CRYPTO_SUITE '{self.crypto_suite}': must be one of {VALID_CRYPTO_SUITES}."
            )
        if (
            isinstance(self.compute_workers, bool)
            or not isinstance(self.compute_workers, int)
            or not (1 <= self.compute_workers <= 64)
        ):
            raise RuntimeError(
                f"Invalid AEROFLOW_COMPUTE_WORKERS '{self.compute_workers}': must be an integer between 1 and 64."
            )
        users = self.effective_users
        if (self.oidc_issuer or self.oidc_jwks_json) and not self.oidc_audience:
            raise RuntimeError(
                "OIDC authentication requires AEROFLOW_OIDC_AUDIENCE to prevent cross-audience token confusion."
            )
        if self.is_production:
            if not users and not self.oidc_issuer and not self.oidc_jwks_json:
                raise RuntimeError(
                    "Refusing to start in production without credentials: set AEROFLOW_USERS_JSON, AEROFLOW_API_KEY, or AEROFLOW_OIDC_ISSUER."
                )
            if len(self.session_secret) < 32:
                raise RuntimeError(
                    "Refusing to start in production: AEROFLOW_SESSION_SECRET must be explicitly set and at least 32 characters."
                )
            for u in users:
                if u.api_key and len(u.api_key) < 16:
                    raise RuntimeError(
                        f"Refusing to start in production: API key for '{u.user_id}' must be at least 16 characters."
                    )
                if not u.api_key and not u.password_hash:
                    raise RuntimeError(
                        f"Refusing to start in production: user '{u.user_id}' requires api_key or password_hash."
                    )
            if self.auth_mode.lower() == "disabled":
                raise RuntimeError("AEROFLOW_AUTH_MODE=disabled is forbidden in production.")
            if "*" in self.cors_origins:
                raise RuntimeError("Wildcard CORS origin '*' is forbidden in production.")
            if self.allow_hot_reload:
                raise RuntimeError("AEROFLOW_ALLOW_HOT_RELOAD=true is forbidden in production (determinism violation).")
        else:
            if self.host in ("0.0.0.0", "::") and not self.auth_required:
                warnings.append(
                    "Server is bound to a non-loopback address without authentication enabled. "
                    "Set AEROFLOW_USERS_JSON or AEROFLOW_API_KEY before exposing outside localhost."
                )
            if "*" in self.cors_origins:
                warnings.append("Wildcard CORS origin '*' is active in development mode.")
        return warnings


def load_settings() -> AppSettings:
    env = os.environ.get("AEROFLOW_ENV", "development").strip().lower()
    is_dev_like = env in ("development", "dev", "test")
    host = os.environ.get("AEROFLOW_HOST", "127.0.0.1").strip()
    port = int(os.environ.get("AEROFLOW_PORT", "8765"))
    default_origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    cors_origins = _parse_csv(os.environ.get("AEROFLOW_CORS_ORIGINS"), default_origins)
    api_key = os.environ.get("AEROFLOW_API_KEY", "").strip()
    users_file = os.environ.get("AEROFLOW_USERS_FILE", "").strip()
    raw_users_json = os.environ.get("AEROFLOW_USERS_JSON")
    if users_file:
        uf_path = Path(users_file)
        if not uf_path.is_file():
            raise RuntimeError(
                f"Configured AEROFLOW_USERS_FILE does not exist or is unreadable: {users_file} (refusing silent auth downgrade)."
            )
        raw_users_json = uf_path.read_text(encoding="utf-8")
    users = _parse_users(raw_users_json, api_key)
    session_secret = os.environ.get("AEROFLOW_SESSION_SECRET", "").strip()
    if not session_secret and is_dev_like:
        session_secret = secrets.token_hex(24)

    crypto_suite = (os.environ.get("AEROFLOW_CRYPTO_SUITE", "DUAL") or "DUAL").strip().upper()
    if crypto_suite not in VALID_CRYPTO_SUITES:
        raise RuntimeError(
            f"Invalid AEROFLOW_CRYPTO_SUITE '{crypto_suite}': must be one of {VALID_CRYPTO_SUITES}."
        )
    raw_compute_workers = (os.environ.get("AEROFLOW_COMPUTE_WORKERS", "8") or "8").strip()
    try:
        compute_workers = max(1, min(64, int(raw_compute_workers)))
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid AEROFLOW_COMPUTE_WORKERS '{raw_compute_workers}': must be an integer between 1 and 64."
        ) from exc

    return AppSettings(
        env=env,
        host=host,
        port=port,
        cors_origins=cors_origins,
        auth_mode=os.environ.get("AEROFLOW_AUTH_MODE", "auto").strip().lower(),
        api_key=api_key,
        users=users,
        session_secret=session_secret,
        session_ttl_sec=int(os.environ.get("AEROFLOW_SESSION_TTL_SEC", "3600")),
        oidc_issuer=os.environ.get("AEROFLOW_OIDC_ISSUER", "").strip(),
        oidc_audience=os.environ.get("AEROFLOW_OIDC_AUDIENCE", "").strip(),
        oidc_jwks_json=os.environ.get("AEROFLOW_OIDC_JWKS_JSON", "").strip(),
        users_file=users_file,
        rfc3161_tsa_url=os.environ.get("AEROFLOW_RFC3161_TSA_URL", "").strip(),
        hsm_provider=os.environ.get("AEROFLOW_HSM_PROVIDER", "LOCAL_SOFTWARE_VAULT").strip().upper(),
        crypto_suite=crypto_suite,
        compute_workers=compute_workers,
        wafs_grib2_path=os.environ.get("AEROFLOW_WAFS_GRIB2_PATH", "").strip(),
        data_dir=os.environ.get("AEROFLOW_DATA_DIR", str(PROJECT_ROOT / "var")).strip(),
        database_url=os.environ.get("AEROFLOW_DATABASE_URL", "").strip(),
        redis_url=os.environ.get("AEROFLOW_REDIS_URL", "").strip(),
        allow_live_fetch=_parse_bool(os.environ.get("AEROFLOW_ALLOW_LIVE_FETCH"), True),
        allow_hot_reload=_parse_bool(os.environ.get("AEROFLOW_ALLOW_HOT_RELOAD"), is_dev_like),
        live_cache_ttl_sec=int(os.environ.get("AEROFLOW_LIVE_CACHE_TTL_SEC", "300")),
        max_metar_age_min=int(os.environ.get("AEROFLOW_MAX_METAR_AGE_MIN", "90")),
        max_nodes_per_request=int(os.environ.get("AEROFLOW_MAX_NODES", "200")),
        max_edges_per_request=int(os.environ.get("AEROFLOW_MAX_EDGES", "500")),
        stream_timeout_sec=max(5.0, min(600.0, float(os.environ.get("AEROFLOW_STREAM_TIMEOUT_SEC", "90")))),
        noaa_base_url=os.environ.get("AEROFLOW_NOAA_URL", "https://aviationweather.gov/api/data").strip().rstrip("/"),
        open_meteo_url=os.environ.get("AEROFLOW_OPEN_METEO_URL", "https://api.open-meteo.com/v1/forecast").strip(),
        open_meteo_api_key=os.environ.get("AEROFLOW_OPEN_METEO_API_KEY", "").strip(),
        notam_api_url=os.environ.get("AEROFLOW_NOTAM_API_URL", "").strip(),
        faa_client_id=os.environ.get("AEROFLOW_FAA_CLIENT_ID", "").strip(),
        faa_client_secret=os.environ.get("AEROFLOW_FAA_CLIENT_SECRET", "").strip(),
    )

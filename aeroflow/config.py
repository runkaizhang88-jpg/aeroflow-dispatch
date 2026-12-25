"""
Runtime configuration, RBAC principal definitions, external provider endpoints,
and secure deployment defaults for AeroFlow Dispatch v2.0.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
    """API principal with strict role binding (ADMIN | DISPATCHER | CAPTAIN | VIEWER)."""

    user_id: str
    name: str
    role: str
    license_no: str
    api_key: str


def _parse_users(raw_json: str | None, fallback_api_key: str) -> Tuple[RBACUser, ...]:
    users: List[RBACUser] = []
    if raw_json and raw_json.strip():
        parsed = json.loads(raw_json)
        if not isinstance(parsed, list):
            raise RuntimeError("AEROFLOW_USERS_JSON must be a JSON array of user objects.")
        for idx, item in enumerate(parsed):
            role = str(item.get("role", "VIEWER")).upper()
            if role not in ("ADMIN", "DISPATCHER", "CAPTAIN", "VIEWER"):
                raise RuntimeError(f"Invalid RBAC role '{role}' in AEROFLOW_USERS_JSON[{idx}]")
            key = str(item.get("api_key", "")).strip()
            users.append(
                RBACUser(
                    user_id=str(item.get("user_id") or f"usr_{idx}"),
                    name=str(item.get("name") or item.get("user_id") or f"User {idx}"),
                    role=role,
                    license_no=str(item.get("license_no") or "N/A"),
                    api_key=key,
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
            )
        )
    return tuple(users)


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
    data_dir: str = field(default_factory=lambda: str(PROJECT_ROOT / "var"))
    allow_live_fetch: bool = True
    live_cache_ttl_sec: int = 300
    max_metar_age_min: int = 90
    max_nodes_per_request: int = 200
    max_edges_per_request: int = 500
    # Configurable external provider endpoints (supports commercial / self-hosted instances)
    noaa_base_url: str = "https://aviationweather.gov/api/data"
    open_meteo_url: str = "https://api.open-meteo.com/v1/forecast"
    open_meteo_api_key: str = ""
    notam_api_url: str = ""
    faa_client_id: str = ""
    faa_client_secret: str = ""

    @property
    def is_production(self) -> bool:
        return self.env.lower() == "production"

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
        return self.is_production or bool(self.effective_users)

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "aeroflow.db"

    @property
    def cache_dir(self) -> Path:
        return Path(self.data_dir) / "external_cache"

    def validate(self) -> List[str]:
        """Validate deployment posture; raise RuntimeError on unsafe production settings."""
        warnings: List[str] = []
        principals = self.effective_users

        if self.is_production:
            if self.auth_mode.lower() == "disabled":
                raise RuntimeError("AEROFLOW_AUTH_MODE=disabled is forbidden when AEROFLOW_ENV=production.")
            if not principals or any(len(u.api_key) < 16 for u in principals):
                raise RuntimeError(
                    "Production requires AEROFLOW_API_KEY or AEROFLOW_USERS_JSON with every key >= 16 chars."
                )
            if "*" in self.cors_origins:
                raise RuntimeError("Wildcard CORS origin '*' is forbidden in production.")
        elif self.auth_mode.lower() == "required":
            if not principals or any(len(u.api_key) < 16 for u in principals):
                raise RuntimeError("AEROFLOW_AUTH_MODE=required requires valid API key(s) >= 16 chars.")

        if self.host == "0.0.0.0" and not self.auth_required:
            warnings.append(
                "Binding to 0.0.0.0 without API authentication enabled. Configure AEROFLOW_API_KEY or AEROFLOW_USERS_JSON."
            )
        if "*" in self.cors_origins:
            warnings.append("Wildcard CORS origin '*' is active in non-production mode.")
        return warnings


def load_settings() -> AppSettings:
    port = int(os.environ.get("AEROFLOW_PORT", os.environ.get("PORT", "8765")))
    default_origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    api_key = os.environ.get("AEROFLOW_API_KEY", "").strip()
    users = _parse_users(os.environ.get("AEROFLOW_USERS_JSON"), api_key)
    return AppSettings(
        env=os.environ.get("AEROFLOW_ENV", "development").strip().lower(),
        host=os.environ.get("AEROFLOW_HOST", "127.0.0.1").strip(),
        port=port,
        cors_origins=_parse_csv(os.environ.get("AEROFLOW_CORS_ORIGINS"), default_origins),
        auth_mode=os.environ.get("AEROFLOW_AUTH_MODE", "auto").strip().lower(),
        api_key=api_key,
        users=users,
        data_dir=os.environ.get("AEROFLOW_DATA_DIR", str(PROJECT_ROOT / "var")).strip(),
        allow_live_fetch=_parse_bool(os.environ.get("AEROFLOW_ALLOW_LIVE_FETCH"), True),
        live_cache_ttl_sec=int(os.environ.get("AEROFLOW_LIVE_CACHE_TTL_SEC", "300")),
        max_metar_age_min=int(os.environ.get("AEROFLOW_MAX_METAR_AGE_MIN", "90")),
        max_nodes_per_request=int(os.environ.get("AEROFLOW_MAX_NODES", "200")),
        max_edges_per_request=int(os.environ.get("AEROFLOW_MAX_EDGES", "500")),
        noaa_base_url=os.environ.get("AEROFLOW_NOAA_URL", "https://aviationweather.gov/api/data").strip().rstrip("/"),
        open_meteo_url=os.environ.get("AEROFLOW_OPEN_METEO_URL", "https://api.open-meteo.com/v1/forecast").strip(),
        open_meteo_api_key=os.environ.get("AEROFLOW_OPEN_METEO_API_KEY", "").strip(),
        notam_api_url=os.environ.get("AEROFLOW_NOTAM_API_URL", "").strip(),
        faa_client_id=os.environ.get("AEROFLOW_FAA_CLIENT_ID", "").strip(),
        faa_client_secret=os.environ.get("AEROFLOW_FAA_CLIENT_SECRET", "").strip(),
    )

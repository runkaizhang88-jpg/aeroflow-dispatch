"""
Runtime configuration and secure deployment defaults for AeroFlow Dispatch.

Defaults follow least-privilege / fail-closed engineering practices:
- Loopback-only bind address (127.0.0.1) unless explicitly overridden.
- Explicit CORS origin allowlist (no wildcard '*') by default.
- Mandatory API key authentication in production or whenever AEROFLOW_API_KEY is configured.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_csv(val: str | None, default: List[str]) -> List[str]:
    if val is None or not val.strip():
        return list(default)
    return [item.strip() for item in val.split(",") if item.strip()]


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
    allow_live_fetch: bool = True
    live_cache_ttl_sec: int = 300
    max_metar_age_min: int = 90
    max_nodes_per_request: int = 200
    max_edges_per_request: int = 500

    @property
    def is_production(self) -> bool:
        return self.env.lower() == "production"

    @property
    def auth_required(self) -> bool:
        mode = self.auth_mode.lower()
        if mode == "required":
            return True
        if mode == "disabled":
            return False
        # auto: enforce auth whenever production OR an API key is explicitly provided
        return self.is_production or bool(self.api_key)

    def validate(self) -> List[str]:
        """Validate deployment posture; raise RuntimeError on unsafe production settings."""
        warnings: List[str] = []
        if self.is_production:
            if self.auth_mode.lower() == "disabled":
                raise RuntimeError("AEROFLOW_AUTH_MODE=disabled is forbidden when AEROFLOW_ENV=production.")
            if len(self.api_key) < 16:
                raise RuntimeError(
                    "AEROFLOW_API_KEY (>= 16 chars) is mandatory when AEROFLOW_ENV=production."
                )
            if "*" in self.cors_origins:
                raise RuntimeError("Wildcard CORS origin '*' is forbidden in production.")
        elif self.auth_mode.lower() == "required" and len(self.api_key) < 16:
            raise RuntimeError("AEROFLOW_API_KEY (>= 16 chars) must be set when AEROFLOW_AUTH_MODE=required.")

        if self.host == "0.0.0.0" and not self.auth_required:
            warnings.append(
                "Binding to 0.0.0.0 without API authentication enabled. Set AEROFLOW_API_KEY for non-loopback exposure."
            )
        if "*" in self.cors_origins:
            warnings.append("Wildcard CORS origin '*' is active in non-production mode.")
        return warnings


def load_settings() -> AppSettings:
    port = int(os.environ.get("AEROFLOW_PORT", os.environ.get("PORT", "8765")))
    default_origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    return AppSettings(
        env=os.environ.get("AEROFLOW_ENV", "development").strip().lower(),
        host=os.environ.get("AEROFLOW_HOST", "127.0.0.1").strip(),
        port=port,
        cors_origins=_parse_csv(os.environ.get("AEROFLOW_CORS_ORIGINS"), default_origins),
        auth_mode=os.environ.get("AEROFLOW_AUTH_MODE", "auto").strip().lower(),
        api_key=os.environ.get("AEROFLOW_API_KEY", "").strip(),
        allow_live_fetch=_parse_bool(os.environ.get("AEROFLOW_ALLOW_LIVE_FETCH"), True),
        live_cache_ttl_sec=int(os.environ.get("AEROFLOW_LIVE_CACHE_TTL_SEC", "300")),
        max_metar_age_min=int(os.environ.get("AEROFLOW_MAX_METAR_AGE_MIN", "90")),
        max_nodes_per_request=int(os.environ.get("AEROFLOW_MAX_NODES", "200")),
        max_edges_per_request=int(os.environ.get("AEROFLOW_MAX_EDGES", "500")),
    )

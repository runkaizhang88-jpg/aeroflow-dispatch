"""
Pluggable Live External NOTAM API Adapter (FAA External NOTAM API / AIS HTTP Gateway).

Because no unauthenticated free global ICAO NOTAM REST endpoint exists, this adapter
supports live official API ingestion whenever credentials are supplied via environment:
- AEROFLOW_NOTAM_API_URL (custom AIS/NOTAM REST gateway returning JSON/text bulletins)
- AEROFLOW_FAA_CLIENT_ID + AEROFLOW_FAA_CLIENT_SECRET (official FAA External NOTAM API)

When credentials are not configured, fails closed with explicit status UNCONFIGURED
so NOTAMFilterNode never misrepresents unverified or mock feeds as live AIS data.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from typing import Any, Dict, List

from aeroflow.adapters.base import (
    DiskTTLCache,
    build_provenance,
    http_get_text,
    iso_utc,
    sha256_short,
    utc_now,
)
from aeroflow.adapters.resilience import NOTAM_GUARD

FAA_NOTAM_URL = "https://external-api.faa.gov/notamapi/v1/notams"


class ExternalNOTAMAdapter:
    PROVIDER = "external_ais_notam_api"

    def __init__(self, ttl_sec: int = 300) -> None:
        self.ttl_sec = ttl_sec
        self.cache = DiskTTLCache("external_notam")

    def is_configured(self) -> bool:
        custom = os.environ.get("AEROFLOW_NOTAM_API_URL", "").strip()
        faa_id = os.environ.get("AEROFLOW_FAA_CLIENT_ID", "").strip()
        faa_sec = os.environ.get("AEROFLOW_FAA_CLIENT_SECRET", "").strip()
        return bool(custom or (faa_id and faa_sec))

    def fetch_notams(
        self,
        icaos: List[str],
        allow_live: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        unique = sorted({c.strip().upper() for c in icaos if c and c.strip() and c.strip().upper() != "NONE"})
        cache_key = ",".join(unique)

        if not self.is_configured():
            return {
                "raw_notams": [],
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="UNCONFIGURED",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail="Live AIS/FAA NOTAM credentials not configured (set AEROFLOW_FAA_CLIENT_ID/SECRET or AEROFLOW_NOTAM_API_URL).",
                ),
            }

        if not force_refresh:
            cached = self.cache.get(cache_key, self.ttl_sec)
            if cached is not None:
                return {
                    "raw_notams": cached["payload"],
                    "provenance": build_provenance(
                        provider=self.PROVIDER,
                        mode="CACHED_LIVE",
                        status="OK",
                        fetched_at_utc=cached["fetched_at_utc"],
                        dataset_version=cached["dataset_version"],
                        content_sha256=cached["content_sha256"],
                        detail=f"Cached live NOTAM feed ({len(cached['payload'])} items)",
                    ),
                }

        if not allow_live:
            return {
                "raw_notams": [],
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="OFFLINE",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail="Live NOTAM fetch disabled (AEROFLOW_ALLOW_LIVE_FETCH=false).",
                ),
            }

        def _do_fetch() -> Dict[str, Any]:
            custom_url = os.environ.get("AEROFLOW_NOTAM_API_URL", "").strip()
            faa_id = os.environ.get("AEROFLOW_FAA_CLIENT_ID", "").strip()
            faa_sec = os.environ.get("AEROFLOW_FAA_CLIENT_SECRET", "").strip()
            bulletins: List[str] = []

            if custom_url:
                sep = "&" if "?" in custom_url else "?"
                url = f"{custom_url}{sep}icaos={urllib.parse.quote(cache_key)}"
                raw = http_get_text(url, timeout_sec=12.0)
                parsed = json.loads(raw) if raw.strip().startswith(("[", "{")) else raw.splitlines()
                if isinstance(parsed, dict):
                    parsed = parsed.get("notams") or parsed.get("items") or []
                for entry in parsed:
                    if isinstance(entry, str) and entry.strip():
                        bulletins.append(entry.strip())
                    elif isinstance(entry, dict):
                        txt = entry.get("raw") or entry.get("text") or entry.get("icaoMessage") or ""
                        if txt:
                            bulletins.append(str(txt).strip())
            else:
                headers = {"client_id": faa_id, "client_secret": faa_sec}
                for icao in unique:
                    url = f"{FAA_NOTAM_URL}?icaoLocation={urllib.parse.quote(icao)}&responseFormat=geoJson&pageSize=50"
                    raw = http_get_text(url, timeout_sec=12.0, extra_headers=headers)
                    data = json.loads(raw)
                    for item in data.get("items", []):
                        core = item.get("properties", {}).get("coreNOTAMData", {})
                        trans = core.get("notamTranslation") or []
                        for tr in trans:
                            if tr.get("formattedText"):
                                bulletins.append(str(tr["formattedText"]).strip())
                                break

            fetched = iso_utc(utc_now()) or ""
            ver = f"NOTAMAPI-{fetched}-{sha256_short(bulletins)[:8]}"
            rec = self.cache.put(cache_key, bulletins, fetched, ver)
            return {
                "raw_notams": bulletins,
                "provenance": build_provenance(
                    provider=custom_url or "external-api.faa.gov",
                    mode="LIVE",
                    status="OK",
                    fetched_at_utc=fetched,
                    observed_at_utc=fetched,
                    dataset_version=ver,
                    content_sha256=rec["content_sha256"],
                    detail=f"Live NOTAM feed fetched ({len(bulletins)} bulletins across {len(unique)} stations)",
                ),
            }

        try:
            return NOTAM_GUARD.execute(f"notam:{cache_key}", _do_fetch)
        except Exception as exc:
            return {
                "raw_notams": [],
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE_ERROR",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail=f"Live NOTAM API error: {exc}",
                ),
            }

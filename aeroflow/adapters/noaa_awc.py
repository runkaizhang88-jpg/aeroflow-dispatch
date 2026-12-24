"""
NOAA Aviation Weather Center (AWC) Public REST Adapter.

Endpoints (public, unauthenticated):
- https://aviationweather.gov/api/data/metar?ids=...&format=json
- https://aviationweather.gov/api/data/taf?ids=...&format=json
"""

from __future__ import annotations

import json
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List

from aeroflow.adapters.base import (
    DiskTTLCache,
    build_provenance,
    http_get_text,
    iso_utc,
    sha256_short,
    utc_now,
)

AWC_BASE = "https://aviationweather.gov/api/data"


class NOAAWeatherAdapter:
    PROVIDER = "aviationweather.gov"

    def __init__(self, ttl_sec: int = 180):
        self.ttl_sec = ttl_sec
        self.cache = DiskTTLCache("noaa_awc")

    def fetch_station_weather(
        self,
        icaos: List[str],
        allow_live: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """
        Fetch latest real-world METAR and TAF for a list of ICAO station codes.
        Never fabricates synthetic weather on network outage; returns explicit provenance status.
        """
        unique_icaos = sorted({c.strip().upper() for c in icaos if c and c.strip() and c.strip().upper() != "NONE"})
        cache_key = ",".join(unique_icaos)

        if not force_refresh:
            cached = self.cache.get(cache_key, self.ttl_sec)
            if cached is not None:
                return {
                    "stations": cached["payload"],
                    "provenance": build_provenance(
                        provider=self.PROVIDER,
                        mode="CACHED_LIVE",
                        status="OK",
                        fetched_at_utc=cached["fetched_at_utc"],
                        dataset_version=cached["dataset_version"],
                        content_sha256=cached["content_sha256"],
                        detail=f"Cached NOAA AWC feed ({len(unique_icaos)} stations)",
                    ),
                }

        if not allow_live:
            stale = self.cache.get_stale(cache_key)
            if stale:
                return {
                    "stations": stale["payload"],
                    "provenance": build_provenance(
                        provider=self.PROVIDER,
                        mode="STALE_CACHE",
                        status="EXPIRED",
                        fetched_at_utc=stale["fetched_at_utc"],
                        dataset_version=stale["dataset_version"],
                        content_sha256=stale["content_sha256"],
                        detail="Live fetch disabled; returning expired local cache (gate will verify age).",
                    ),
                }
            return {
                "stations": {},
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="OFFLINE",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail="Live fetch disabled and no cached NOAA AWC observations exist.",
                ),
            }

        try:
            ids_q = urllib.parse.quote(cache_key)
            metar_raw = http_get_text(f"{AWC_BASE}/metar?ids={ids_q}&format=json", timeout_sec=12.0)
            metar_list = json.loads(metar_raw) if metar_raw.strip() else []

            taf_list: List[Dict[str, Any]] = []
            try:
                taf_raw = http_get_text(f"{AWC_BASE}/taf?ids={ids_q}&format=json", timeout_sec=12.0)
                taf_list = json.loads(taf_raw) if taf_raw.strip() else []
            except Exception:
                taf_list = []

            stations: Dict[str, Dict[str, Any]] = {code: {"icao": code, "metar": None, "taf": None} for code in unique_icaos}

            for m in metar_list:
                code = str(m.get("icaoId") or "").upper()
                if code not in stations:
                    continue
                obs_epoch = m.get("obsTime")
                obs_iso = (
                    iso_utc(datetime.fromtimestamp(int(obs_epoch), tz=timezone.utc))
                    if obs_epoch is not None
                    else m.get("reportTime")
                )
                # Keep newest observation per ICAO
                prev = stations[code]["metar"]
                if prev is None or (obs_iso or "") > (prev.get("observed_at_utc") or ""):
                    stations[code]["metar"] = {
                        "raw": str(m.get("rawOb") or "").strip(),
                        "observed_at_utc": obs_iso,
                        "receipt_at_utc": m.get("receiptTime"),
                        "flt_cat": m.get("fltCat"),
                    }

            for t in taf_list:
                code = str(t.get("icaoId") or "").upper()
                if code not in stations:
                    continue
                vf = t.get("validTimeFrom")
                vt = t.get("validTimeTo")
                stations[code]["taf"] = {
                    "raw": str(t.get("rawTAF") or "").strip(),
                    "issue_time_utc": t.get("issueTime"),
                    "valid_from_utc": iso_utc(datetime.fromtimestamp(int(vf), tz=timezone.utc)) if vf else None,
                    "valid_to_utc": iso_utc(datetime.fromtimestamp(int(vt), tz=timezone.utc)) if vt else None,
                }

            fetched = iso_utc(utc_now()) or ""
            ver = f"AWC-{fetched}-{sha256_short(stations)[:8]}"
            rec = self.cache.put(cache_key, stations, fetched, ver)
            return {
                "stations": stations,
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE",
                    status="OK",
                    fetched_at_utc=fetched,
                    dataset_version=ver,
                    content_sha256=rec["content_sha256"],
                    detail=f"Live NOAA AWC METAR/TAF fetched ({len(metar_list)} METAR, {len(taf_list)} TAF)",
                ),
            }
        except Exception as exc:
            stale = self.cache.get_stale(cache_key)
            if stale:
                return {
                    "stations": stale["payload"],
                    "provenance": build_provenance(
                        provider=self.PROVIDER,
                        mode="STALE_CACHE",
                        status="EXPIRED",
                        fetched_at_utc=stale["fetched_at_utc"],
                        dataset_version=stale["dataset_version"],
                        content_sha256=stale["content_sha256"],
                        detail=f"Live fetch failed ({exc}); fell back to stale cache.",
                    ),
                }
            return {
                "stations": {},
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE_ERROR",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail=f"NOAA AWC fetch error: {exc}",
                ),
            }

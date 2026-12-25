"""
NOAA / NWS Aviation Weather Center (AWC) Public REST Adapter.

Endpoints (U.S. Government Public Domain):
- /metar?ids=...&format=json   (Real-time global METAR/SPECI)
- /taf?ids=...&format=json     (Real-time global TAF forecasts)
- /isigmet?format=json         (Real-time global International SIGMET hazard polygons)

Protected by Singleflight request coalescing, Circuit Breaker, and Token-Bucket Rate Limiter.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import (
    DiskTTLCache,
    build_provenance,
    http_get_text,
    iso_utc,
    sha256_short,
    utc_now,
)
from aeroflow.adapters.resilience import NOAA_GUARD

AWC_BASE = "https://aviationweather.gov/api/data"


def _awc_base() -> str:
    return os.environ.get("AEROFLOW_NOAA_URL", AWC_BASE).strip().rstrip("/")


class NOAAWeatherAdapter:
    PROVIDER = "aviationweather.gov"

    def __init__(self, ttl_sec: int = 300):
        self.ttl_sec = ttl_sec
        self.cache = DiskTTLCache("noaa_awc")
        self.sigmet_cache = DiskTTLCache("noaa_isigmet")

    def fetch_station_weather(
        self,
        icaos: List[str],
        allow_live: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Fetch latest real-world METAR and TAF for ICAO stations with resilience guard."""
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
                        detail="Live fetch disabled; returning expired local cache (gate enforces freshness).",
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

        def _do_fetch() -> Dict[str, Any]:
            base = _awc_base()
            ids_q = urllib.parse.quote(cache_key)
            metar_raw = http_get_text(f"{base}/metar?ids={ids_q}&format=json", timeout_sec=12.0)
            metar_list = json.loads(metar_raw) if metar_raw.strip() else []

            taf_list: List[Dict[str, Any]] = []
            try:
                taf_raw = http_get_text(f"{base}/taf?ids={ids_q}&format=json", timeout_sec=12.0)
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

        try:
            return NOAA_GUARD.execute(f"metar_taf:{cache_key}", _do_fetch)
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

    def fetch_active_sigmets(
        self,
        allow_live: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Fetch real-time global ICAO International SIGMETs (turbulence, icing, TS, volcanic ash)."""
        cache_key = "global_isigmet"
        if not force_refresh:
            cached = self.sigmet_cache.get(cache_key, self.ttl_sec)
            if cached is not None:
                return {
                    "sigmets": cached["payload"],
                    "provenance": build_provenance(
                        provider=f"{self.PROVIDER} (ISIGMET)",
                        mode="CACHED_LIVE",
                        status="OK",
                        fetched_at_utc=cached["fetched_at_utc"],
                        dataset_version=cached["dataset_version"],
                        content_sha256=cached["content_sha256"],
                        detail=f"Cached global ISIGMETs ({len(cached['payload'])} active bulletins)",
                    ),
                }

        if not allow_live:
            return {
                "sigmets": [],
                "provenance": build_provenance(
                    provider=f"{self.PROVIDER} (ISIGMET)",
                    mode="OFFLINE",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail="Live SIGMET fetch disabled.",
                ),
            }

        def _do_sigmet() -> Dict[str, Any]:
            base = _awc_base()
            raw = http_get_text(f"{base}/isigmet?format=json", timeout_sec=12.0)
            items = json.loads(raw) if raw.strip() else []
            sigmets: List[Dict[str, Any]] = []
            for item in items:
                coords_raw = item.get("coords") or []
                poly: List[Dict[str, float]] = []
                for c in coords_raw:
                    if isinstance(c, dict) and "lat" in c and "lon" in c:
                        poly.append({"lat": float(c["lat"]), "lon": float(c["lon"])})
                if len(poly) < 3:
                    continue
                vf = item.get("validTimeFrom")
                vt = item.get("validTimeTo")
                sigmets.append(
                    {
                        "id": str(item.get("seriesId") or item.get("icaoId") or "SIGMET"),
                        "fir_id": str(item.get("firId") or ""),
                        "fir_name": str(item.get("firName") or ""),
                        "hazard": str(item.get("hazard") or "CONVECTIVE").upper(),
                        "qualifier": str(item.get("qualifier") or ""),
                        "base_ft": int(item["base"]) if item.get("base") is not None else 0,
                        "top_ft": int(item["top"]) if item.get("top") is not None else 45000,
                        "valid_from_utc": iso_utc(datetime.fromtimestamp(int(vf), tz=timezone.utc)) if vf else None,
                        "valid_to_utc": iso_utc(datetime.fromtimestamp(int(vt), tz=timezone.utc)) if vt else None,
                        "raw": str(item.get("rawSigmet") or "").strip(),
                        "polygon": poly,
                    }
                )
            fetched = iso_utc(utc_now()) or ""
            ver = f"ISIGMET-{fetched}-{sha256_short(sigmets)[:8]}"
            rec = self.sigmet_cache.put(cache_key, sigmets, fetched, ver)
            return {
                "sigmets": sigmets,
                "provenance": build_provenance(
                    provider=f"{self.PROVIDER} (ISIGMET)",
                    mode="LIVE",
                    status="OK",
                    fetched_at_utc=fetched,
                    observed_at_utc=fetched,
                    dataset_version=ver,
                    content_sha256=rec["content_sha256"],
                    detail=f"Live global ISIGMETs fetched ({len(sigmets)} polygon hazards)",
                ),
            }

        try:
            return NOAA_GUARD.execute("global_isigmet", _do_sigmet)
        except Exception as exc:
            return {
                "sigmets": [],
                "provenance": build_provenance(
                    provider=f"{self.PROVIDER} (ISIGMET)",
                    mode="LIVE_ERROR",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail=f"NOAA ISIGMET fetch error: {exc}",
                ),
            }

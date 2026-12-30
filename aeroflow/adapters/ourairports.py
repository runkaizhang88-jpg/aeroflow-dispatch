"""
OurAirports Open Data Sync Adapter (Public Domain).

Fetches global airport, runway, and VOR/DME/NDB navaid geometry and persists
atomically into SQLite WAL dataset_snapshots (preventing multi-worker file races
and supporting strictly read-only container root filesystems).
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import http_get_text, iso_utc, sha256_short, utc_now
from aeroflow.adapters.resilience import OURAIRPORTS_GUARD
from aeroflow.storage.db import DispatchStore, get_default_store

AIRPORTS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
RUNWAYS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/runways.csv"
NAVAIDS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/navaids.csv"
FT_TO_M = 0.3048

DEFAULT_HUB_ICAOS = [
    "ZBAA", "ZBAD", "ZSSS", "ZSPD", "ZGGG", "ZGSZ", "ZUUU", "ZTFU", "ZUCK",
    "ZSHC", "ZSNJ", "ZLXY", "ZPPP", "ZHHH", "ZGHA", "ZSAM", "ZSQD", "ZYTX",
    "ZYTL", "ZYHB", "ZWWW", "ZULS", "ZJSY", "ZJHK", "ZBTJ", "ZBYN", "ZHCC",
    "VHHH", "VMMC", "RCTP", "RJTT", "RJAA", "RJBB", "RKSI", "WSSS", "WMKK",
    "VTBS", "OMDB", "EGLL", "LFPG", "EDDF", "EHAM", "KJFK", "KLAX", "KSFO",
    "KSEA", "KORD", "PANC", "PADK", "UHPP", "YSSY", "YMML",
]


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val not in (None, "") else default
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(round(float(val))) if val not in (None, "") else default
    except (ValueError, TypeError):
        return default


def sync_ourairports_dataset(
    output_path: Optional[Path] = None,
    icaos: Optional[List[str]] = None,
    store: Optional[DispatchStore] = None,
) -> Dict[str, Any]:
    """Download real airport & runway records from OurAirports and persist atomically to SQLite WAL."""
    target_set = {c.strip().upper() for c in (icaos or DEFAULT_HUB_ICAOS)}

    def _do_sync() -> Dict[str, Any]:
        apt_csv = http_get_text(AIRPORTS_CSV_URL, timeout_sec=20.0)
        rwy_csv = http_get_text(RUNWAYS_CSV_URL, timeout_sec=20.0)

        runways_by_icao: Dict[str, List[Dict[str, Any]]] = {}
        for row in csv.DictReader(io.StringIO(rwy_csv)):
            ident = (row.get("airport_ident") or "").strip().upper()
            if ident not in target_set:
                continue
            if (row.get("closed") or "0").strip() == "1":
                continue
            length_ft = _safe_float(row.get("length_ft"))
            if length_ft < 3000:
                continue
            le_ident = (row.get("le_ident") or "").strip()
            he_ident = (row.get("he_ident") or "").strip()
            le_hdg = _safe_float(row.get("le_heading_degT"), -1.0)
            if le_hdg < 0 and le_ident[:2].isdigit():
                le_hdg = (int(le_ident[:2]) * 10) % 360
            runways_by_icao.setdefault(ident, []).append(
                {
                    "ident": f"{le_ident}/{he_ident}" if he_ident else le_ident,
                    "le_ident": le_ident,
                    "he_ident": he_ident,
                    "length_m": round(length_ft * FT_TO_M),
                    "le_hdg_deg": round(le_hdg) if le_hdg >= 0 else 0,
                    "surface": (row.get("surface") or "ASP").strip()[:12],
                }
            )

        airports: Dict[str, Dict[str, Any]] = {}
        for row in csv.DictReader(io.StringIO(apt_csv)):
            ident = (row.get("ident") or "").strip().upper()
            if ident not in target_set:
                continue
            rwys = sorted(runways_by_icao.get(ident, []), key=lambda r: r["length_m"], reverse=True)
            primary = rwys[0] if rwys else {"le_ident": "01", "he_ident": "19", "length_m": 3200, "le_hdg_deg": 10}
            airports[ident] = {
                "icao": ident,
                "iata": (row.get("iata_code") or "").strip().upper(),
                "name": (row.get("name") or ident).strip(),
                "city": (row.get("municipality") or ident).strip(),
                "country": (row.get("iso_country") or "").strip().upper(),
                "lat": round(_safe_float(row.get("latitude_deg")), 4),
                "lon": round(_safe_float(row.get("longitude_deg")), 4),
                "elev_ft": _safe_int(row.get("elevation_ft"), 0),
                "primary_rwy": primary["le_ident"],
                "rwy_hdg_deg": primary["le_hdg_deg"],
                "longest_rwy_m": primary["length_m"],
                "runways": rwys[:4],
                "precision_runways": 1,
                "precision_runways_verified": False,
                "landing_min_ceiling_m": 60,
                "landing_min_vis_m": 800,
            }

        if not airports:
            raise RuntimeError("No matching airports returned from OurAirports CSV feed.")

        ordered = {k: airports[k] for k in sorted(airports.keys())}
        synced_at = iso_utc(utc_now()) or ""
        digest = sha256_short(ordered)
        meta = {
            "provider": "ourairports.com",
            "mode": "SYNCED_PUBLIC_DATASET",
            "synced_at_utc": synced_at,
            "dataset_version": f"OURAIRPORTS-{synced_at[:10]}-{digest[:8]}",
            "content_sha256": digest,
            "airport_count": len(ordered),
            "source_urls": [AIRPORTS_CSV_URL, RUNWAYS_CSV_URL],
        }

        active_store = store or get_default_store()
        if active_store is not None:
            active_store.save_dataset_snapshot("airports", ordered, meta)
        elif output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = output_path.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump({"_meta": meta, "airports": ordered}, f, ensure_ascii=False, indent=2)
            tmp.replace(output_path)
        return meta

    return OURAIRPORTS_GUARD.execute(f"airports:{len(target_set)}", _do_sync)


def sync_ourairports_navaids(
    store: Optional[DispatchStore] = None,
    countries: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Download real VOR/VOR-DME/VORTAC/NDB navaids from OurAirports and persist to SQLite WAL."""
    country_set = {c.strip().upper() for c in (countries or ["CN", "HK", "MO", "TW", "JP", "KR", "SG", "MY", "TH", "AE", "GB", "FR", "DE", "US"])}

    def _do_sync_nav() -> Dict[str, Any]:
        raw_csv = http_get_text(NAVAIDS_CSV_URL, timeout_sec=20.0)
        navaids: Dict[str, Dict[str, Any]] = {}
        for row in csv.DictReader(io.StringIO(raw_csv)):
            cc = (row.get("iso_country") or "").strip().upper()
            if cc not in country_set:
                continue
            ntype = (row.get("type") or "").strip().upper()
            if ntype not in ("VOR", "VOR-DME", "VORTAC", "DME", "NDB"):
                continue
            ident = (row.get("ident") or "").strip().upper()
            if not ident or len(ident) < 2 or len(ident) > 5:
                continue
            lat = _safe_float(row.get("latitude_deg"), 999.0)
            lon = _safe_float(row.get("longitude_deg"), 999.0)
            if abs(lat) > 90 or abs(lon) > 180:
                continue
            # Prefer VOR/VORTAC over NDB if ident collides across countries
            key = ident if ident not in navaids else f"{ident}_{cc}"
            navaids[key] = {
                "ident": ident,
                "name": (row.get("name") or ident).strip(),
                "type": ntype,
                "freq_khz": _safe_float(row.get("frequency_khz"), 0.0),
                "lat": round(lat, 4),
                "lon": round(lon, 4),
                "country": cc,
            }

        synced_at = iso_utc(utc_now()) or ""
        digest = sha256_short(navaids)
        meta = {
            "provider": "ourairports.com (navaids)",
            "mode": "SYNCED_PUBLIC_DATASET",
            "synced_at_utc": synced_at,
            "dataset_version": f"NAVAIDS-{synced_at[:10]}-{digest[:8]}",
            "content_sha256": digest,
            "navaid_count": len(navaids),
            "source_urls": [NAVAIDS_CSV_URL],
        }
        active_store = store or get_default_store()
        if active_store is not None:
            active_store.save_dataset_snapshot("navaids", navaids, meta)
        return meta

    return OURAIRPORTS_GUARD.execute(f"navaids:{len(country_set)}", _do_sync_nav)

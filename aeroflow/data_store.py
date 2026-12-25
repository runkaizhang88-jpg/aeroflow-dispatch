"""
Centralized aviation data store combining immutable baseline JSON catalogs
with concurrency-safe SQLite WAL runtime snapshots (airports, navaids, navdata).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from aeroflow.storage.db import get_default_store

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"


def _file_digest(path: Path) -> str:
    if not path.exists():
        return "MISSING"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def load_airports_with_meta() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    # Prefer concurrency-safe SQLite WAL synced snapshot if present
    store = get_default_store()
    if store is not None:
        snap = store.get_dataset_snapshot("airports")
        if snap is not None:
            return snap

    path = DATA_DIR / "airports" / "airports.json"
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    if "airports" in raw and isinstance(raw["airports"], dict):
        meta = dict(raw.get("_meta") or {})
        meta.setdefault("content_sha256", _file_digest(path))
        meta.setdefault("dataset_version", f"AIRPORTS-{meta['content_sha256'][:8]}")
        return raw["airports"], meta
    digest = _file_digest(path)
    return raw, {
        "provider": "local_registry",
        "mode": "SNAPSHOT",
        "dataset_version": f"AIRPORTS-{digest[:8]}",
        "content_sha256": digest,
    }


def load_airports() -> Dict[str, Dict[str, Any]]:
    airports, _ = load_airports_with_meta()
    return airports


def load_navdata_with_meta() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Load ATS airways, waypoints, SID/STAR procedures, restricted airspace, and synced OurAirports navaids."""
    path = DATA_DIR / "navdata" / "airways.json"
    with path.open("r", encoding="utf-8") as f:
        nav = json.load(f)
    digest = _file_digest(path)
    meta = dict(nav.get("_meta") or {})
    meta.setdefault("provider", "aeroflow_ats_navdb")
    meta.setdefault("mode", "ARINC424_REFERENCE")
    meta.setdefault("content_sha256", digest)
    meta.setdefault("dataset_version", f"NAVDB-{digest[:8]}")

    # Merge live-synced OurAirports navaids from SQLite WAL if available
    store = get_default_store()
    if store is not None:
        snap = store.get_dataset_snapshot("navaids")
        if snap is not None:
            synced_navaids, nav_meta = snap
            merged_wpts = dict(nav.get("waypoints", {}))
            for ident, info in synced_navaids.items():
                if ident not in merged_wpts:
                    merged_wpts[ident] = info
            nav = {**nav, "waypoints": merged_wpts, "synced_navaids_count": len(synced_navaids)}
            meta["navaids_synced_version"] = nav_meta.get("dataset_version")
            meta["content_sha256"] = hashlib.sha256(
                f"{digest}:{nav_meta.get('content_sha256', '')}".encode("utf-8")
            ).hexdigest()[:16]
    return nav, meta


def list_aircraft_codes() -> List[str]:
    ac_dir = DATA_DIR / "aircraft"
    return sorted(p.stem for p in ac_dir.glob("*.json"))


def load_aircraft_with_meta(code: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    path = DATA_DIR / "aircraft" / f"{code}.json"
    if not path.exists():
        raise FileNotFoundError(f"Aircraft profile not found: {code}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    digest = _file_digest(path)
    meta = {
        "provider": "airframe_registry",
        "mode": "CERTIFIED_BASELINE",
        "dataset_version": f"{code}-{digest[:8]}",
        "content_sha256": digest,
    }
    return data, meta


def load_aircraft(code: str) -> Dict[str, Any]:
    data, _ = load_aircraft_with_meta(code)
    return data


def load_mel_with_meta() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    path = DATA_DIR / "mel" / "mel_items.json"
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    digest = _file_digest(path)
    meta = {
        "provider": "mel_registry",
        "mode": "CATALOG",
        "dataset_version": f"MEL-{digest[:8]}",
        "content_sha256": digest,
    }
    return data, meta


def load_mel_items() -> Dict[str, Dict[str, Any]]:
    data, _ = load_mel_with_meta()
    return data


def get_registry_versions() -> Dict[str, str]:
    """Return deterministic SHA-256 versions of all active datasets (SQLite WAL snapshots + baseline JSON)."""
    store = get_default_store()
    apt_ver = (store.get_dataset_version("airports") if store else None) or _file_digest(DATA_DIR / "airports" / "airports.json")
    navaid_ver = (store.get_dataset_version("navaids") if store else None) or "BASELINE"
    versions: Dict[str, str] = {
        "airports": apt_ver,
        "navdata": f"{_file_digest(DATA_DIR / 'navdata' / 'airways.json')}:{navaid_ver}",
        "mel": _file_digest(DATA_DIR / "mel" / "mel_items.json"),
    }
    for code in list_aircraft_codes():
        versions[f"aircraft:{code}"] = _file_digest(DATA_DIR / "aircraft" / f"{code}.json")
    return versions

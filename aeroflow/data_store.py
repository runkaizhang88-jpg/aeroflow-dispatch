"""
Centralized aviation data store combining immutable baseline JSON catalogs
with concurrency-safe SQLite WAL runtime snapshots (airports, navaids, navdata).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from aeroflow.storage.db import get_default_store

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
_AIRCRAFT_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-]{1,23}$")


def _file_digest(path: Path) -> str:
    if not path.exists():
        return "MISSING"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _store_ready(store: Any) -> bool:
    if store is None:
        return False
    if hasattr(store, "is_ready"):
        return bool(store.is_ready())
    return bool(getattr(store, "db_path", None) and store.db_path.exists())


def load_airports_with_meta() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    # Prefer concurrency-safe database synced snapshot (PostgreSQL or SQLite WAL) if present
    store = get_default_store()
    if _store_ready(store):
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

    # Merge live-synced OurAirports navaids & imported ARINC 424 records from PostgreSQL / SQLite WAL
    store = get_default_store()
    if _store_ready(store):
        arinc_snap = store.get_dataset_snapshot("navdata")
        if arinc_snap is not None:
            arinc_nav, arinc_meta = arinc_snap
            merged_wpts = {**nav.get("waypoints", {}), **arinc_nav.get("waypoints", {})}
            merged_awys = list(nav.get("airways", [])) + list(arinc_nav.get("airways", []))
            merged_procs = {**nav.get("procedures", {}), **arinc_nav.get("procedures", {})}
            nav = {**nav, "waypoints": merged_wpts, "airways": merged_awys, "procedures": merged_procs}
            if arinc_meta.get("airac_cycle"):
                meta["airac_cycle"] = arinc_meta["airac_cycle"]
            meta["provider"] = arinc_meta.get("provider", "arinc424_imported")
            meta["mode"] = arinc_meta.get("mode", "ARINC424_CIFP")
            meta["dataset_version"] = arinc_meta.get("dataset_version", meta["dataset_version"])
            meta["content_sha256"] = hashlib.sha256(
                f"{meta['content_sha256']}:{arinc_meta.get('content_sha256', '')}".encode("utf-8")
            ).hexdigest()[:16]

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
                f"{meta['content_sha256']}:{nav_meta.get('content_sha256', '')}".encode("utf-8")
            ).hexdigest()[:16]
    return nav, meta


def list_aircraft_codes() -> List[str]:
    ac_dir = DATA_DIR / "aircraft"
    return sorted(p.stem for p in ac_dir.glob("*.json"))


def load_aircraft_with_meta(code: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    clean_code = str(code or "").strip().upper()
    if not _AIRCRAFT_CODE_RE.fullmatch(clean_code):
        raise ValueError(f"Invalid aircraft code format (path traversal rejected): {code!r}")
    ac_dir = (DATA_DIR / "aircraft").resolve()
    path = (ac_dir / f"{clean_code}.json").resolve()
    if path.parent != ac_dir or not path.exists():
        raise FileNotFoundError(f"Aircraft profile not found: {clean_code}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    digest = _file_digest(path)
    meta = {
        "provider": "airframe_registry",
        "mode": "CERTIFIED_BASELINE",
        "dataset_version": f"{clean_code}-{digest[:8]}",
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


load_mel_catalog = load_mel_items


def get_registry_versions() -> Dict[str, str]:
    """Return deterministic SHA-256 versions of all active datasets (PostgreSQL/SQLite snapshots + baseline JSON)."""
    store = get_default_store()
    has_db = _store_ready(store)
    apt_ver = (store.get_dataset_version("airports") if has_db else None) or _file_digest(DATA_DIR / "airports" / "airports.json")
    arinc_ver = (store.get_dataset_version("navdata") if has_db else None) or "BASE"
    navaid_ver = (store.get_dataset_version("navaids") if has_db else None) or "BASELINE"
    versions: Dict[str, str] = {
        "airports": apt_ver,
        "navdata": f"{_file_digest(DATA_DIR / 'navdata' / 'airways.json')}:{arinc_ver}:{navaid_ver}",
        "mel": _file_digest(DATA_DIR / "mel" / "mel_items.json"),
        "china_firs": _file_digest(DATA_DIR / "airspace" / "china_firs.json"),
    }
    for code in list_aircraft_codes():
        versions[f"aircraft:{code}"] = _file_digest(DATA_DIR / "aircraft" / f"{code}.json")
    return versions


_RUNTIME_DO200B_MANIFEST = None
_DO200B_REFERENCE_PATH = DATA_DIR / "do200b_reference_manifest.json"


def reset_runtime_do200b_manifest_cache() -> None:
    """Clear cached DO-200B manifest (used in tests after altering reference path)."""
    global _RUNTIME_DO200B_MANIFEST
    _RUNTIME_DO200B_MANIFEST = None


def get_runtime_do200b_manifest():
    """
    Initialize & return the RTCA DO-200B DataChainManifest loaded from the external committed
    reference manifest (`data/do200b_reference_manifest.json`).
    Breaking circular self-verification ensures even pre-startup disk tampering of baseline
    airports/navdata/MEL/aircraft JSON files is immediately caught fail-closed.
    """
    global _RUNTIME_DO200B_MANIFEST
    if _RUNTIME_DO200B_MANIFEST is None:
        from aeroflow.integrity.do200b import DataChainManifest

        if _DO200B_REFERENCE_PATH.exists():
            ref_doc = json.loads(_DO200B_REFERENCE_PATH.read_text(encoding="utf-8"))
            manifest = DataChainManifest(
                source_authority=str(ref_doc.get("source_authority") or "AEROFLOW_COMMITTED_DQR_MANIFEST")
            )
            for ds_id, rec in (ref_doc.get("entries") or {}).items():
                manifest.entries[str(ds_id)] = dict(rec)
            manifest.reference_manifest_loaded = bool(manifest.entries)  # type: ignore[attr-defined]
        else:
            # P0-26 Fail-Closed: NEVER self-attest by hashing untrusted disk files when the
            # external reference manifest is deleted or missing!
            manifest = DataChainManifest(source_authority="MISSING_REFERENCE_MANIFEST")
            manifest.reference_manifest_loaded = False  # type: ignore[attr-defined]
        _RUNTIME_DO200B_MANIFEST = manifest
    return _RUNTIME_DO200B_MANIFEST


def verify_runtime_data_chain(*, fail_closed: bool = True) -> Dict[str, Any]:
    """Re-verify every registered baseline aeronautical dataset against its external DO-200B CRC32/SHA-256 reference manifest."""
    from aeroflow.integrity.do200b import DataIntegrityError

    manifest = get_runtime_do200b_manifest()
    ref_loaded = bool(getattr(manifest, "reference_manifest_loaded", False))
    if not ref_loaded or not manifest.entries:
        if fail_closed:
            raise DataIntegrityError(
                f"DO-200B Fail-Closed: external reference manifest missing or empty ({_DO200B_REFERENCE_PATH}). "
                "Self-attesting fallback is prohibited."
            )
        return {
            "verified": False,
            "all_valid": False,
            "reference_manifest_loaded": False,
            "dataset_count": 0,
            "checks": {},
            "reason": "MISSING_REFERENCE_MANIFEST",
        }

    checks: Dict[str, Any] = {}
    all_ok = True
    file_map = {
        "airports": DATA_DIR / "airports" / "airports.json",
        "navdata": DATA_DIR / "navdata" / "airways.json",
        "mel": DATA_DIR / "mel" / "mel_items.json",
        "china_firs": DATA_DIR / "airspace" / "china_firs.json",
    }
    for code in list_aircraft_codes():
        file_map[f"aircraft:{code}"] = DATA_DIR / "aircraft" / f"{code}.json"

    # Verify every dataset declared in the external reference manifest (including missing files!)
    for ds_id in sorted(set(manifest.entries.keys()) | set(file_map.keys())):
        path = file_map.get(ds_id)
        if path is None or not path.exists():
            all_ok = False
            checks[ds_id] = {"verified": False, "dataset_id": ds_id, "reason": "FILE_MISSING"}
            if fail_closed:
                raise DataIntegrityError(f"DO-200B Fail-Closed: required baseline dataset '{ds_id}' missing from disk.")
            continue
        res = manifest.verify(ds_id, path.read_bytes(), fail_closed=fail_closed)
        checks[ds_id] = res
        if not res.get("verified"):
            all_ok = False
    return {
        "verified": all_ok,
        "all_valid": all_ok,
        "reference_manifest_loaded": ref_loaded,
        "dataset_count": len(checks),
        "checks": checks,
    }


def get_data_chain_manifest() -> Dict[str, Any]:
    """Export verified RTCA DO-200B external reference data chain summary for audit, /readyz & /api/system/integrity."""
    manifest = get_runtime_do200b_manifest()
    verification = verify_runtime_data_chain(fail_closed=False)
    return {
        **manifest.export_summary(),
        "reference_manifest_loaded": verification["reference_manifest_loaded"],
        "runtime_verified": verification["verified"],
        "all_valid": verification["verified"],
        "verified_dataset_count": verification["dataset_count"],
        "checks": verification["checks"],
    }


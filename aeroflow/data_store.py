"""Centralized JSON data store with SHA-256 dataset versioning for cache invalidation & audit."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"


def _file_digest(path: Path) -> str:
    if not path.exists():
        return "MISSING"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def load_airports_with_meta() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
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
    """Return deterministic SHA-256 versions of all local data files for DAG cache keys."""
    versions: Dict[str, str] = {
        "airports": _file_digest(DATA_DIR / "airports" / "airports.json"),
        "mel": _file_digest(DATA_DIR / "mel" / "mel_items.json"),
    }
    for code in list_aircraft_codes():
        versions[f"aircraft:{code}"] = _file_digest(DATA_DIR / "aircraft" / f"{code}.json")
    return versions

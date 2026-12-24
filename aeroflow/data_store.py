"""Centralized JSON data store for airframes, airports/runways, and MEL catalogs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"


def load_airports() -> Dict[str, Dict[str, Any]]:
    with (DATA_DIR / "airports" / "airports.json").open("r", encoding="utf-8") as f:
        return json.load(f)


def list_aircraft_codes() -> List[str]:
    ac_dir = DATA_DIR / "aircraft"
    return sorted(p.stem for p in ac_dir.glob("*.json"))


def load_aircraft(code: str) -> Dict[str, Any]:
    path = DATA_DIR / "aircraft" / f"{code}.json"
    if not path.exists():
        raise FileNotFoundError(f"Aircraft profile not found: {code}")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_mel_items() -> Dict[str, Dict[str, Any]]:
    with (DATA_DIR / "mel" / "mel_items.json").open("r", encoding="utf-8") as f:
        return json.load(f)

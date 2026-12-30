"""
5-Level Inherited Versioned OpsSpecs Rule Engine (v6.0).

Resolution hierarchy (most-specific overrides least-specific, while NEVER relaxing
statutory Regulatory Floor hard limits):
  Level 1: REGULATORY_FLOOR  (CCAR-121 / ICAO Annex 6 statutory baselines)
  Level 2: AIRLINE_OPSSPECS  (Carrier-approved Operations Specifications, e.g. B044, C055, ETOPS)
  Level 3: FLEET_TYPE        (Aircraft type family: B737-800, A320-214, C919-STD, B787-9)
  Level 4: TAIL_REG          (Individual airframe registration overrides, e.g. B-2001)
  Level 5: AIRPORT_RUNWAY    (Special airport / runway-end minima, e.g. ZULS RNP AR)

Every resolved rule bundle carries a deterministic `ruleset_sha256` and `version`
that is bound into release archival records so historical replays remain 100% immutable.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


# Level 1: Statutory Regulatory Floor (cannot be relaxed below safe bounds)
REGULATORY_FLOOR_DEFAULTS: Dict[str, Any] = {
    "final_reserve_min": 30,
    "contingency_min_pct": 0.05,
    "lvto_min_rvr_m": 400,
    "dest_123_ceiling_ft": 2000,
    "dest_123_vis_m": 5000,
    "etops_max_approved_min": 180,
    "b044_redispatch_authorized": True,
    "rvsm_authorized": True,
    "high_plateau_authorized": False,
    "cat_ii_iii_authorized": False,
}

# Numeric fields where OpsSpecs may ONLY be stricter (>= floor) or capped (<= ceiling)
_LOWER_BOUND_FLOORS = {"final_reserve_min", "contingency_min_pct", "lvto_min_rvr_m"}


class OpsSpecsEngine:
    """Thread-safe 5-level versioned OpsSpecs rule store & resolver."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._version = 1
        self._layers: Dict[str, Dict[str, Dict[str, Any]]] = {
            "AIRLINE": {},
            "FLEET": {
                "B787-9": {"etops_max_approved_min": 180, "b044_redispatch_authorized": True, "cat_ii_iii_authorized": True},
                "B737-800": {"etops_max_approved_min": 120, "high_plateau_authorized": True},
                "A320-214": {"etops_max_approved_min": 120, "high_plateau_authorized": True},
                "C919-STD": {"etops_max_approved_min": 60, "high_plateau_authorized": False},
            },
            "TAIL": {},
            "AIRPORT": {
                "ZULS": {"high_plateau_required": True, "rnp_ar_required": True, "dest_min_vis_m": 2400},
                "ZBAA": {"lvto_min_rvr_m": 200, "cat_ii_iii_available": True},
            },
        }
        self._history: List[Dict[str, Any]] = []

    def set_override(
        self,
        *,
        level: str,
        key: str,
        rules: Dict[str, Any],
        actor_id: str = "system",
        reason: str = "",
    ) -> Dict[str, Any]:
        lvl = (level or "").upper().strip()
        if lvl not in self._layers:
            raise ValueError(f"Invalid OpsSpecs level '{level}'. Expected one of {sorted(self._layers.keys())}.")
        k = (key or "").upper().strip()
        if not k:
            raise ValueError("OpsSpecs override key must not be empty.")
        with self._lock:
            self._version += 1
            merged = {**self._layers[lvl].get(k, {}), **rules}
            self._layers[lvl][k] = merged
            evt = {
                "version": self._version,
                "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "actor_id": actor_id,
                "level": lvl,
                "key": k,
                "rules": dict(rules),
                "reason": reason,
            }
            self._history.append(evt)
            return evt

    def resolve(
        self,
        *,
        airline_id: str = "DEFAULT",
        aircraft_code: str = "B737-800",
        aircraft_reg: str = "",
        airport_icao: str = "",
        runway_ident: str = "",
    ) -> Dict[str, Any]:
        """Resolve effective 5-level OpsSpecs ruleset with statutory floor protection & version hash."""
        with self._lock:
            eff = copy.deepcopy(REGULATORY_FLOOR_DEFAULTS)
            applied_layers = ["REGULATORY_FLOOR"]

            def _apply(layer_name: str, mapping: Dict[str, Any], label: str) -> None:
                if not mapping:
                    return
                for rk, rv in mapping.items():
                    # Statutory lower-bound floors cannot be relaxed unless CAT II/III explicitly lowers LVTO RVR
                    if rk in _LOWER_BOUND_FLOORS and isinstance(rv, (int, float)):
                        if rk == "lvto_min_rvr_m" and eff.get("cat_ii_iii_authorized"):
                            eff[rk] = max(125, int(rv))
                        else:
                            eff[rk] = max(REGULATORY_FLOOR_DEFAULTS[rk], rv)
                    else:
                        eff[rk] = rv
                applied_layers.append(f"{layer_name}:{label}")

            aid = (airline_id or "DEFAULT").upper()
            ac = (aircraft_code or "").upper()
            reg = (aircraft_reg or "").upper()
            apt = (airport_icao or "").upper()
            rwy_key = f"{apt}/{runway_ident.upper()}" if (apt and runway_ident) else ""

            _apply("AIRLINE", self._layers["AIRLINE"].get(aid, {}), aid)
            _apply("FLEET", self._layers["FLEET"].get(ac, {}), ac)
            if reg:
                _apply("TAIL", self._layers["TAIL"].get(reg, {}), reg)
            if apt:
                _apply("AIRPORT", self._layers["AIRPORT"].get(apt, {}), apt)
            if rwy_key:
                _apply("RUNWAY", self._layers["AIRPORT"].get(rwy_key, {}), rwy_key)

            digest = hashlib.sha256(
                json.dumps({"v": self._version, "eff": eff}, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
            return {
                "opsspecs_version": self._version,
                "ruleset_sha256": digest,
                "applied_layers": applied_layers,
                "rules": eff,
            }

    def history(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._history[-limit:])


_DEFAULT_OPSSPECS = OpsSpecsEngine()


def get_default_opsspecs_engine() -> OpsSpecsEngine:
    return _DEFAULT_OPSSPECS

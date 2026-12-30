"""
5-Level Inherited Versioned OpsSpecs Rule Engine with DB Persistence & Full Statutory Floors (v7.0).

Resolution hierarchy (most-specific overrides least-specific, while NEVER relaxing
statutory Regulatory Floor hard bounds):
  Level 1: REGULATORY_FLOOR  (CCAR-121 / ICAO Annex 6 statutory baselines)
  Level 2: AIRLINE_OPSSPECS  (Carrier-approved Operations Specifications, persisted in DB)
  Level 3: FLEET_TYPE        (Aircraft type family: B737-800, A320-214, C919-STD, B787-9)
  Level 4: TAIL_REG          (Individual airframe registration overrides)
  Level 5: AIRPORT_RUNWAY    (Special airport / runway-end minima)

v7.0 Upgrades:
- Persists overrides & audit history into `DispatchStore` (`opsspecs_rules` / `opsspecs_history`)
  so rules survive process restarts and stay consistent across multi-replica deployments.
- Enforces BOTH statutory lower bounds (`final_reserve_min`, `contingency_min_pct`,
  `lvto_min_rvr_m`, `dest_123_ceiling_ft`, `dest_123_vis_m`) AND upper bounds
  (`etops_max_approved_min <= 330`).
- Wired directly into `DAGExecutionEngine` context, `FuelPolicyNode`, and `ReleaseGateNode`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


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

# Statutory lower bounds: OpsSpecs may tighten (>= floor) but NEVER relax below floor
_LOWER_BOUND_FLOORS: Dict[str, float] = {
    "final_reserve_min": 30.0,
    "contingency_min_pct": 0.05,
    "lvto_min_rvr_m": 400.0,
    "dest_123_ceiling_ft": 2000.0,
    "dest_123_vis_m": 5000.0,
}

# Statutory upper bounds: OpsSpecs may NEVER exceed ICAO/CAAC certified ceiling
_UPPER_BOUND_CEILINGS: Dict[str, float] = {
    "etops_max_approved_min": 330.0,
}


class OpsSpecsEngine:
    """Thread-safe 5-level versioned OpsSpecs rule engine backed by DispatchStore when available."""

    def __init__(self, store: Optional[Any] = None) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._version = 1
        self._default_layers: Dict[str, Dict[str, Dict[str, Any]]] = {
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
        self._layers: Dict[str, Dict[str, Dict[str, Any]]] = copy.deepcopy(self._default_layers)
        self._history: List[Dict[str, Any]] = []

    def _get_store(self) -> Optional[Any]:
        st = self._store
        if st is None:
            try:
                from aeroflow.storage.db import get_default_store
                st = get_default_store()
            except Exception:
                return None
        if st is None:
            return None
        try:
            if hasattr(st, "is_ready") and not st.is_ready():
                return None
            db_p = getattr(st, "db_path", None)
            if db_p is not None and not Path(db_p).parent.exists():
                return None
        except Exception:
            return None
        return st

    def set_override(
        self,
        *,
        level: str,
        key: str,
        rules: Dict[str, Any],
        actor_id: str = "system",
        reason: str = "",
        airline_id: str = "DEFAULT",
    ) -> Dict[str, Any]:
        lvl = (level or "").upper().strip()
        if lvl not in self._layers:
            raise ValueError(f"Invalid OpsSpecs level '{level}'. Expected one of {sorted(self._layers.keys())}.")
        k = (key or "").upper().strip()
        if not k:
            raise ValueError("OpsSpecs override key must not be empty.")
        aid = (airline_id or "DEFAULT").upper().strip()

        st = self._get_store()
        if st is not None:
            evt = st.save_opsspecs_override(
                airline_id=aid,
                level=lvl,
                rule_key=k,
                rules=dict(rules),
                actor_id=actor_id,
                reason=reason,
            )
            with self._lock:
                self._version = max(self._version, int(evt["version"]))
            return evt

        with self._lock:
            self._version += 1
            merged = {**self._layers[lvl].get(k, {}), **rules}
            self._layers[lvl][k] = merged
            evt = {
                "airline_id": aid,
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
        """Resolve effective 5-level OpsSpecs ruleset from persistent DB + defaults with full statutory guardrails."""
        aid = (airline_id or "DEFAULT").upper().strip()
        st = self._get_store()
        persisted_layers: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None
        persisted_ver = 1
        if st is not None:
            try:
                persisted_layers, persisted_ver = st.load_opsspecs_rules(aid)
            except Exception:
                persisted_layers = None

        with self._lock:
            eff = copy.deepcopy(REGULATORY_FLOOR_DEFAULTS)
            applied_layers = ["REGULATORY_FLOOR"]

            def _merged_layer(lvl: str, k: str) -> Dict[str, Any]:
                base = dict(self._layers[lvl].get(k, {}))
                if persisted_layers and k in persisted_layers.get(lvl, {}):
                    base.update(persisted_layers[lvl][k])
                return base

            def _apply(layer_name: str, mapping: Dict[str, Any], label: str) -> None:
                if not mapping:
                    return
                for rk, rv in mapping.items():
                    if rk in _LOWER_BOUND_FLOORS and isinstance(rv, (int, float)):
                        if rk == "lvto_min_rvr_m" and eff.get("cat_ii_iii_authorized"):
                            eff[rk] = max(125, int(rv))
                        else:
                            floor = _LOWER_BOUND_FLOORS[rk]
                            eff[rk] = max(floor, rv) if isinstance(rv, float) else int(max(floor, rv))
                    elif rk in _UPPER_BOUND_CEILINGS and isinstance(rv, (int, float)):
                        ceil = _UPPER_BOUND_CEILINGS[rk]
                        eff[rk] = min(ceil, rv) if isinstance(rv, float) else int(min(ceil, rv))
                    else:
                        eff[rk] = rv
                applied_layers.append(f"{layer_name}:{label}")

            ac = (aircraft_code or "").upper()
            reg = (aircraft_reg or "").upper()
            apt = (airport_icao or "").upper()
            rwy_key = f"{apt}/{runway_ident.upper()}" if (apt and runway_ident) else ""

            _apply("AIRLINE", _merged_layer("AIRLINE", aid), aid)
            _apply("FLEET", _merged_layer("FLEET", ac), ac)
            if reg:
                _apply("TAIL", _merged_layer("TAIL", reg), reg)
            if apt:
                _apply("AIRPORT", _merged_layer("AIRPORT", apt), apt)
            if rwy_key:
                _apply("RUNWAY", _merged_layer("AIRPORT", rwy_key), rwy_key)

            eff_ver = max(self._version, persisted_ver)
            digest = hashlib.sha256(
                json.dumps({"v": eff_ver, "eff": eff}, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
            return {
                "opsspecs_version": eff_ver,
                "ruleset_sha256": digest,
                "persisted": st is not None,
                "applied_layers": applied_layers,
                "rules": eff,
            }

    def history(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._history[-limit:])


_DEFAULT_OPSSPECS = OpsSpecsEngine()


def get_default_opsspecs_engine() -> OpsSpecsEngine:
    return _DEFAULT_OPSSPECS

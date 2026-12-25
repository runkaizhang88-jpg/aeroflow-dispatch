"""AircraftConfigNode — Loads airframe baseline with RVSM/PBN/ETOPS capabilities and SHA-256 versioning."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.data_store import list_aircraft_codes, load_aircraft_with_meta
from aeroflow.engine.types import DispatchNode


class AircraftConfigNode(DispatchNode):
    NODE_TYPE = "AircraftConfig"
    TITLE = "航空器构型"
    SUBTITLE = "Airframe Baseline"
    CATEGORY = "Inputs"
    STANDARD_REF = "FCOM / AFM Performance, RVSM & PBN"
    DESCRIPTION = "加载机型结构限重、马赫性能、侧风包线、重心包线以及 RVSM / PBN / ETOPS 审定资质，并将 SHA-256 版本写入缓存签名。"
    SPEC_NOTES = [
        "修改 data/aircraft/*.json 会自动改变版本哈希并精准失效下游缓存。",
        "内置 RVSM、PBN (RNAV5/RNAV1/RNP1/RNP4) 及 ETOPS 构型基线，供 MELDeviation 动态扣减。",
    ]
    INPUTS = []
    OUTPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"}]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        code = str(params.get("aircraft_code", "B737-800"))
        return {"aircraft_version": context.get("dataset_versions", {}).get(f"aircraft:{code}", "")}

    def get_params(self) -> List[Dict[str, Any]]:
        opts = [{"value": c, "label": c} for c in list_aircraft_codes()]
        return [
            {"name": "aircraft_code", "label": "机型 (Type)", "type": "select", "default": "B737-800", "options": opts},
            {"name": "registration", "label": "注册号 (Reg)", "type": "string", "default": "B-2091"},
            {"name": "oew_adjust_kg", "label": "空机重量修正 (ΔOEW)", "type": "number", "default": 0, "min": -2000, "max": 2000, "step": 50, "unit": "kg"},
        ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        code = str(params["aircraft_code"])
        raw_ac, meta = load_aircraft_with_meta(code)
        ac = copy.deepcopy(raw_ac)
        reg = str(params.get("registration") or "B-0000").strip().upper()
        oew_adj = float(params.get("oew_adjust_kg") or 0)

        ac["registration"] = reg
        ac["dataset_version"] = meta["dataset_version"]
        ac["limits"]["oew_kg"] = round(ac["limits"]["oew_kg"] + oew_adj, 1)
        lim = ac["limits"]

        default_pbn = list(lim.get("pbn_specs") or ["RNAV5", "RNAV1", "RNP1", "RNP4", "RNP_APCH"])
        ac["effective"] = {
            "oew_kg": float(lim["oew_kg"]),
            "mtow_kg": float(lim["mtow_kg"]),
            "mlw_kg": float(lim["mlw_kg"]),
            "mzfw_kg": float(lim["mzfw_kg"]),
            "max_cruise_fl": int(lim["max_cruise_fl"]),
            "min_runway_m": int(lim["min_runway_m"]),
            "max_crosswind_dry_kt": float(lim["max_crosswind_dry_kt"]),
            "max_crosswind_wet_kt": float(lim["max_crosswind_wet_kt"]),
            "max_tailwind_kt": float(lim["max_tailwind_kt"]),
            "cruise_burn_multiplier": 1.0,
            "taxi_fuel_add_kg": 0.0,
            "field_length_factor": 1.0,
            "forbid_wet_runway": False,
            "forbid_icing": False,
            "forbid_thunderstorm": False,
            "forbid_etops": False,
            "rvsm_capable": bool(lim.get("rvsm_certified", True)),
            "pbn_specs": default_pbn,
            "etops_certified_min": int(lim.get("etops_certified_min", 120)),
        }
        ac["active_mels"] = []

        prov = build_provenance(
            provider=meta["provider"],
            mode=meta["mode"],
            status="OK",
            fetched_at_utc=(context or {}).get("reference_utc") or iso_utc(utc_now()),
            dataset_version=meta["dataset_version"],
            content_sha256=meta["content_sha256"],
            detail=f"{code} ({reg}) RVSM/PBN baseline",
        )

        return {
            "aircraft": ac,
            "_provenance": prov,
            "_kpi": [
                {"k": "TYPE", "v": code},
                {"k": "REG", "v": reg},
                {"k": "MTOW", "v": f"{int(lim['mtow_kg'])} kg"},
                {"k": "RVSM/ETOPS", "v": f"{'RVSM' if ac['effective']['rvsm_capable'] else 'NO'}/{ac['effective']['etops_certified_min']}m"},
            ],
            "_summary": f"{code} ({reg}) · MTOW {int(lim['mtow_kg'])} kg · RVSM/PBN FULL",
        }

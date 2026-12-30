"""AircraftConfigNode — Loads airframe baseline with tail-specific DOW/DOI, Performance Factor (PF), and RVSM/PBN capabilities."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.data_store import list_aircraft_codes, load_aircraft
from aeroflow.engine.types import DispatchNode


class AircraftConfigNode(DispatchNode):
    NODE_TYPE = "AircraftConfig"
    TITLE = "航空器构型"
    SUBTITLE = "Tail-Specific Airframe & PF"
    CATEGORY = "Inputs"
    STANDARD_REF = "AFM / W&B Manual / BADA"
    DESCRIPTION = "加载机型结构限重、性能与载重包线，支持单机称重差异（Tail DOW/DOI）、机龄耗油衰减因子（PF%）及 RVSM/PBN/ETOPS 资质配置。"
    SPEC_NOTES = [
        "支持单机尾号 DOW/DOI 偏移及机龄耗油性能因子（PF%，如 +1.5%），下游 FuelPolicy 与 WeightBalance 自动继承。",
        "兼容下游叠挂任意数量的 MEL / CDL 构型修正节点。",
    ]
    OUTPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"}]

    def get_params(self) -> List[Dict[str, Any]]:
        opts = []
        for code in list_aircraft_codes():
            ac = load_aircraft(code)
            opts.append({"value": code, "label": f"{code} · {ac['name']}"})
        return [
            {"name": "aircraft_code", "label": "机型选择", "type": "select", "default": "B737-800", "options": opts},
            {"name": "registration", "label": "机号 (Tail Reg)", "type": "string", "default": "B-5421"},
            {"name": "dow_delta_kg", "label": "单机称重偏移 (DOW Δ)", "type": "number", "default": 0, "min": -1500, "max": 1500, "step": 20, "unit": "kg"},
            {"name": "doi_delta", "label": "单机基准指数偏移 (DOI Δ)", "type": "number", "default": 0.0, "min": -3.0, "max": 3.0, "step": 0.1},
            {"name": "performance_factor_pct", "label": "机龄耗油性能因子 (PF)", "type": "number", "default": 0.0, "min": -3.0, "max": 8.0, "step": 0.5, "unit": "%"},
            {"name": "rvsm_capable", "label": "RVSM 运行资质", "type": "boolean", "default": True},
        ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        code = str(params.get("aircraft_code", "B737-800"))
        return {"aircraft_version": context.get("dataset_versions", {}).get(f"aircraft:{code}", "")}

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        code = str(params.get("aircraft_code", "B737-800"))
        ac = copy.deepcopy(load_aircraft(code))
        reg = str(params.get("registration") or ac.get("default_reg", "B-1000")).strip().upper()
        dow_delta = float(params.get("dow_delta_kg") or 0.0)
        doi_delta = float(params.get("doi_delta") or 0.0)
        pf_pct = float(params.get("performance_factor_pct") or 0.0)
        ac["registration"] = reg

        lim = ac["limits"]
        wb = ac["weight_balance"]
        eff_oew = round(float(lim["oew_kg"]) + dow_delta)
        eff_doi = round(float(wb["doi"]) + doi_delta, 2)
        etops_cert = int(lim.get("etops_certified_min", 180 if float(lim["mtow_kg"]) > 150000 else 120))
        pbn_list = list(lim.get("pbn_specs", ["RNAV5", "RNAV1", "RNP1", "RNP4"]))
        ac["effective"] = {
            "oew_kg": eff_oew,
            "doi": eff_doi,
            "performance_factor_pct": pf_pct,
            "mzfw_kg": lim["mzfw_kg"],
            "mtow_kg": lim["mtow_kg"],
            "mlw_kg": lim["mlw_kg"],
            "max_cruise_fl": lim["max_cruise_fl"],
            "max_crosswind_dry_kt": lim["max_crosswind_dry_kt"],
            "max_crosswind_wet_kt": lim["max_crosswind_wet_kt"],
            "max_tailwind_kt": lim["max_tailwind_kt"],
            "min_runway_m": lim["min_runway_m"],
            "field_length_factor": 1.0,
            "cruise_burn_multiplier": 1.0,
            "taxi_fuel_add_kg": 0.0,
            "forbid_wet_runway": False,
            "forbid_icing": False,
            "forbid_thunderstorm": False,
            "forbid_etops": False,
            "rvsm_capable": bool(params.get("rvsm_capable", True)),
            "pbn_specs": pbn_list,
            "etops_certified_min": etops_cert,
            "etops_max_min": etops_cert,
        }
        ac["active_mels"] = []
        ac["mel_conflicts"] = []
        ac["expired_mels"] = []
        ac["unverified_om_mels"] = []
        ac["mel_procedures"] = []
        ac["open_me_work_orders"] = []
        ac["notes"] = []

        # OCC M&E Closed Loop: auto-ingest OPEN tail-specific MEL/CDL work orders from DispatchStore
        try:
            from aeroflow.data_store import load_mel_catalog
            from aeroflow.storage.db import get_default_store

            store = get_default_store()
            if store is not None:
                airline_id = str((context or {}).get("airline_id") or "DEFAULT")
                open_wos = [
                    wo
                    for wo in store.list_me_work_orders(aircraft_reg=reg, airline_id=airline_id)
                    if str(wo.get("status", "")).upper() == "OPEN"
                ]
                if open_wos:
                    catalog = load_mel_catalog()
                    ac["open_me_work_orders"] = open_wos
                    for wo in open_wos:
                        mcode = str(wo.get("mel_code", "")).upper()
                        ac["active_mels"].append(
                            {
                                "id": mcode,
                                "code": mcode,
                                "title": wo.get("description") or catalog.get(mcode, {}).get("title") or mcode,
                                "item_type": wo.get("item_type", "MEL"),
                                "category": wo.get("category", "C"),
                                "source": "OCC_ME_WORK_ORDER",
                                "wo_id": wo.get("wo_id"),
                                "due_at_utc": wo.get("due_at_utc"),
                            }
                        )
                        spec = catalog.get(mcode)
                        if spec:
                            pen = spec.get("penalties") or {}
                            if pen.get("max_cruise_fl"):
                                ac["effective"]["max_cruise_fl"] = min(
                                    int(ac["effective"]["max_cruise_fl"]), int(pen["max_cruise_fl"])
                                )
                            if pen.get("cruise_burn_multiplier"):
                                ac["effective"]["cruise_burn_multiplier"] = round(
                                    float(ac["effective"]["cruise_burn_multiplier"]) * float(pen["cruise_burn_multiplier"]), 4
                                )
                            if pen.get("field_length_factor"):
                                ac["effective"]["field_length_factor"] = round(
                                    float(ac["effective"]["field_length_factor"]) * float(pen["field_length_factor"]), 4
                                )
                            if pen.get("forbid_wet_runway"):
                                ac["effective"]["forbid_wet_runway"] = True
                            if pen.get("forbid_icing"):
                                ac["effective"]["forbid_icing"] = True
                            if pen.get("forbid_etops"):
                                ac["effective"]["forbid_etops"] = True
                            if pen.get("forbid_rvsm"):
                                ac["effective"]["rvsm_capable"] = False
                            if pen.get("taxi_fuel_add_kg"):
                                ac["effective"]["taxi_fuel_add_kg"] = float(ac["effective"]["taxi_fuel_add_kg"]) + float(pen["taxi_fuel_add_kg"])
                        ac["notes"].append(f"[M&E WO {wo.get('wo_id')}] {mcode} ({wo.get('item_type')}/{wo.get('category')}) OPEN")
        except Exception:
            pass

        prov = build_provenance(
            provider="aeroflow_aircraft_db",
            mode="TAIL_BASELINE",
            status="OK",
            fetched_at_utc=(context or {}).get("reference_utc") or iso_utc(utc_now()),
            dataset_version=f"AC-{code}-{(context or {}).get('dataset_versions', {}).get(f'aircraft:{code}', '')[:8]}",
            detail=f"{code} ({reg}) DOW {eff_oew}kg PF {pf_pct:+.1f}% RVSM={ac['effective']['rvsm_capable']} ME_WOs={len(ac['open_me_work_orders'])}",
        )

        return {
            "aircraft": ac,
            "_provenance": prov,
            "_kpi": [
                {"k": "TYPE / REG", "v": f"{code} · {reg}"},
                {"k": "DOW / PF", "v": f"{eff_oew}kg · {pf_pct:+.1f}%"},
                {"k": "MTOW / MLW", "v": f"{lim['mtow_kg']}/{lim['mlw_kg']}"},
                {"k": "RVSM/ETOPS", "v": f"{'Y' if ac['effective']['rvsm_capable'] else 'N'} / {etops_cert}m"},
            ],
            "_summary": f"{code} ({reg}) · DOW {eff_oew}kg · PF {pf_pct:+.1f}% · MTOW {lim['mtow_kg']}kg",
        }

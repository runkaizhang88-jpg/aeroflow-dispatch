"""AircraftConfigNode — Loads airframe baseline with tail-specific DOW/DOI, Performance Factor (PF), and RVSM/PBN capabilities."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.data_store import list_aircraft_codes, load_aircraft
from aeroflow.engine.types import DispatchNode


def _build_aircraft_params() -> List[Dict[str, Any]]:
    opts: List[Dict[str, str]] = []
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
    PARAMS = _build_aircraft_params()

    def get_params(self) -> List[Dict[str, Any]]:
        return _build_aircraft_params()

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        code = str(params.get("aircraft_code", "B737-800"))
        reg = str(params.get("registration") or "").strip().upper()
        if not reg:
            try:
                reg = str(load_aircraft(code).get("default_reg", "B-1000")).strip().upper()
            except Exception:
                reg = "B-1000"
        me_sig = "NONE"
        try:
            from aeroflow.storage.db import get_default_store

            store = get_default_store()
            if store is not None and reg:
                airline_id = str((context or {}).get("airline_id") or "DEFAULT")
                wos = store.list_me_work_orders(aircraft_reg=reg, airline_id=airline_id, only_open=True)
                if wos:
                    me_sig = ",".join(
                        sorted(
                            f"{w.get('wo_id')}:{w.get('mel_code')}:{w.get('status')}:{w.get('due_at_utc')}:{w.get('om_verified', False)}"
                            for w in wos
                        )
                    )
        except Exception as exc:
            me_sig = f"ERR:{type(exc).__name__}"
        return {
            "aircraft_version": context.get("dataset_versions", {}).get(f"aircraft:{code}", ""),
            "mel_version": context.get("dataset_versions", {}).get("mel", ""),
            "me_work_orders_sig": me_sig,
        }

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
        if "etops_certified_min" in lim:
            etops_cert = int(lim["etops_certified_min"])
        else:
            etops_cert = 180 if float(lim["mtow_kg"]) > 150000 else (0 if "C919" in code.upper() else 120)
        pbn_list = list(lim.get("pbn_specs", ["RNAV5", "RNAV1", "RNP1", "RNP4"]))
        high_plateau_certified = bool(lim.get("high_plateau_certified", False))
        cabin_oxygen_supply_min = int(lim.get("cabin_oxygen_supply_min", 15))
        ac["effective"] = {
            "oew_kg": eff_oew,
            "doi": eff_doi,
            "performance_factor_pct": pf_pct,
            "mzfw_kg": lim["mzfw_kg"],
            "mtow_kg": lim["mtow_kg"],
            "mrw_kg": int(lim.get("mrw_kg", int(lim["mtow_kg"]) + 350)),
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
            "forbid_flex_takeoff": False,
            "rvsm_capable": bool(params.get("rvsm_capable", True)),
            "pbn_specs": pbn_list,
            "etops_certified_min": etops_cert,
            "etops_max_min": etops_cert,
            "cargo_fire_suppression_min": int(lim.get("cargo_fire_suppression_min", max(60, etops_cert + 15) if etops_cert else 60)),
            "high_plateau_certified": high_plateau_certified,
            "cabin_oxygen_supply_min": cabin_oxygen_supply_min,
        }
        ac["active_mels"] = []
        ac["unknown_mels"] = []
        ac["mel_conflicts"] = []
        ac["expired_mels"] = []
        ac["unverified_om_mels"] = []
        ac["mel_procedures"] = []
        ac["open_me_work_orders"] = []
        ac["me_sync_error"] = None
        ac["notes"] = []

        # OCC M&E Closed Loop: auto-ingest OPEN tail-specific MEL/CDL work orders via unified apply_mel_item
        # v9.0 P0-12: NEVER hardcode om_verified=True and NEVER silently swallow DB failures!
        try:
            from aeroflow.data_store import load_mel_catalog
            from aeroflow.rules.mel_engine import apply_mel_item
            from aeroflow.storage.db import get_default_store

            store = get_default_store()
            if store is not None and (store.backend.dialect == "postgresql" or store.db_path.exists()):
                airline_id = str((context or {}).get("airline_id") or "DEFAULT")
                ref_dt = (context or {}).get("reference_utc_dt") or utc_now()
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
                        wo_om_verified = bool(wo.get("om_verified", False))
                        apply_mel_item(
                            ac,
                            mel_id=mcode,
                            catalog=catalog,
                            ref_dt=ref_dt,
                            explicit_due_utc=wo.get("due_at_utc"),
                            om_verified=wo_om_verified,
                            source="OCC_ME_WORK_ORDER",
                            wo_id=wo.get("wo_id"),
                            override_title=wo.get("description") or None,
                            override_kind=wo.get("item_type", "MEL"),
                            override_category=wo.get("category", "C"),
                        )
                        ac["notes"].append(f"[M&E WO {wo.get('wo_id')}] {mcode} ({wo.get('item_type')}/{wo.get('category')}) OPEN")
        except Exception as exc:
            ac["me_sync_error"] = f"M&E 数据库同步失败 ({type(exc).__name__}: {exc})"
            ac["notes"].append(f"[M&E SYNC ERROR] {ac['me_sync_error']}")

        prov = build_provenance(
            provider="aeroflow_aircraft_db",
            mode="TAIL_BASELINE",
            status="DEGRADED" if ac["me_sync_error"] else "OK",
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

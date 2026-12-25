"""WeightBalanceNode — Computes TOW/LW trim & CG envelope from canonical PayloadManifest, FuelPolicy, and optional RunwayPerf operational limits."""

from __future__ import annotations

import copy
from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.weight_balance import solve_flight_loadsheet


class WeightBalanceNode(DispatchNode):
    NODE_TYPE = "WeightBalance"
    TITLE = "载重平衡与包线"
    SUBTITLE = "Weight & Balance Trim"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.693 / IATA AHM 560"
    DESCRIPTION = "消费与燃油解算一致的 PayloadManifest 舱单与油量，并叠加起降性能（RunwayPerf）场地/爬升/障碍物实际限重，解算重心包线与配平。"
    SPEC_NOTES = [
        "无独立旅客/货舱输入框：与 FuelPolicy 100% 共享 PayloadManifest 唯一真相源。",
        "接入 RunwayPerf 后，TOW/LW 限重自动取 min(结构/MEL限重, 跑道场地/二段爬升/障碍物实际限重)。",
    ]
    WIDGET = "cg_envelope"

    INPUTS = [
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
        {"name": "rwy_perf", "type": "RWY_PERF", "label": "起降性能", "optional": True},
    ]
    OUTPUTS = [{"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"}]
    PARAMS = []

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ac = copy.deepcopy(inputs["aircraft"])
        manifest = inputs["payload_manifest"]
        fuel = inputs["fuel_plan"]
        rwy_perf = inputs.get("rwy_perf")

        perf_mtow_applied = False
        perf_mlw_applied = False
        to_limit_src = "STRUCTURAL/MEL"
        ldg_limit_src = "STRUCTURAL/MEL"

        if rwy_perf is not None:
            op_mtow = float(rwy_perf["operational_mtow_kg"])
            op_mlw = float(rwy_perf["operational_mlw_kg"])
            if op_mtow < ac["effective"]["mtow_kg"]:
                ac["effective"]["mtow_kg"] = op_mtow
                perf_mtow_applied = True
                to_limit_src = rwy_perf["to_limiting_factor"]
            if op_mlw < ac["effective"]["mlw_kg"]:
                ac["effective"]["mlw_kg"] = op_mlw
                perf_mlw_applied = True
                ldg_limit_src = rwy_perf["ldg_limiting_factor"]

        sheet = solve_flight_loadsheet(
            aircraft=ac,
            manifest=manifest,
            takeoff_fuel_kg=float(fuel["takeoff_fuel_kg"]),
            trip_fuel_kg=float(fuel["trip_kg"]),
        )
        sheet["rwy_perf_applied"] = rwy_perf is not None
        sheet["to_limit_source"] = to_limit_src
        sheet["ldg_limit_source"] = ldg_limit_src
        sheet["perf_mtow_applied"] = perf_mtow_applied
        sheet["perf_mlw_applied"] = perf_mlw_applied

        return {
            "loadsheet": sheet,
            "_kpi": [
                {"k": "TOW", "v": f"{sheet['tow_kg']} kg"},
                {"k": "MAC / TRIM", "v": f"{sheet['tow_mac']}% / {sheet['stab_trim_units']}U"},
                {"k": "UNDERLOAD", "v": f"{sheet['underload_kg']:+d} kg"},
                {"k": "LIMIT BY", "v": f"{sheet['limiting_weight']}" + (f" ({to_limit_src[:5]})" if perf_mtow_applied else "")},
            ],
            "_ui": {
                "aircraft_code": ac["code"],
                "envelope": ac["weight_balance"]["envelope_polygon"],
                "points": [
                    {"label": "ZFW", "mac": sheet["zfw_mac"], "weight_kg": sheet["zfw_kg"], "ok": sheet["zfw_in_env"] and sheet["zfw_ok"], "color": "#38bdf8"},
                    {"label": "TOW", "mac": sheet["tow_mac"], "weight_kg": sheet["tow_kg"], "ok": sheet["tow_in_env"] and sheet["tow_ok"], "color": "#f59e0b"},
                    {"label": "LW", "mac": sheet["lw_mac"], "weight_kg": sheet["lw_kg"], "ok": sheet["lw_in_env"] and sheet["lw_ok"], "color": "#10b981"},
                ],
                "limits": {
                    "mzfw": sheet["mzfw_kg"],
                    "mtow": sheet["effective_mtow_kg"],
                    "mlw": sheet["effective_mlw_kg"],
                },
                "underload_kg": sheet["underload_kg"],
                "all_ok": sheet["all_ok"],
            },
            "_summary": f"TOW {sheet['tow_kg']}/{sheet['effective_mtow_kg']}kg ({sheet['tow_mac']}%MAC) · Trim {sheet['stab_trim_units']}U · Underload {sheet['underload_kg']:+d}kg",
        }

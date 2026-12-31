"""WeightBalanceNode v3.0 — Continuous Multi-Tank Dynamic CG (ZFW -> TOW -> MID -> LW), Gear Moment, Hold Limits & Coupled RunwayPerf Limits."""

from __future__ import annotations

import copy
from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.weight_balance import solve_flight_loadsheet


class WeightBalanceNode(DispatchNode):
    NODE_TYPE = "WeightBalance"
    TITLE = "载重平衡与包线"
    SUBTITLE = "Dynamic CG · Holds · Trim"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.693 / IATA AHM 560"
    DESCRIPTION = "消费唯一 PayloadManifest 舱单、燃油解算与起降性能（RunwayPerf）限重，校验中央油箱优先耗油、起落架收放力矩下的 ZFW -> TOW -> MID-CRUISE -> LW 全程空中重心包线与货舱限额。"
    SPEC_NOTES = [
        "与 FuelPolicy 100% 共享 PayloadManifest 唯一真相源，并参与双向闭环耦合求解（TOW ↔ RunwayPerf ↔ RouteNavlog）。",
        "自动校验中央油箱耗尽拐点及空中巡航段重心偏移，确保全程不越出安全 %MAC 包线。",
    ]
    WIDGET = "cg_envelope"

    INPUTS = [
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
        {"name": "rwy_perf", "type": "RWY_PERF", "label": "起降性能", "optional": True},
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True},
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
        task = inputs.get("flight_task") or {}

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

        dep_icao = str(
            (task.get("dep") or {}).get("icao")
            or (rwy_perf or {}).get("dep_icao")
            or "XXXX"
        )
        dest_icao = str(
            (task.get("dest") or {}).get("icao")
            or (rwy_perf or {}).get("dest_icao")
            or "YYYY"
        )
        flight_no = str(task.get("flight_no") or "AFL000")

        sheet = solve_flight_loadsheet(
            aircraft=ac,
            manifest=manifest,
            takeoff_fuel_kg=float(fuel["takeoff_fuel_kg"]),
            trip_fuel_kg=float(fuel["trip_kg"]),
            taxi_fuel_kg=float(fuel.get("taxi_kg", 0.0)),
            fuel_density_kg_l=float(fuel.get("fuel_density_kg_l", 0.804)),
            selected_flap=(rwy_perf or {}).get("selected_flap"),
            flight_no=flight_no,
            dep_icao=dep_icao,
            dest_icao=dest_icao,
        )
        sheet["rwy_perf_applied"] = rwy_perf is not None
        sheet["to_limit_source"] = to_limit_src
        sheet["ldg_limit_source"] = ldg_limit_src
        sheet["perf_mtow_applied"] = perf_mtow_applied
        sheet["perf_mlw_applied"] = perf_mlw_applied
        trim_lbl = sheet.get("stab_trim_label") or f"{sheet['stab_trim_units']}U"

        return {
            "loadsheet": sheet,
            "_kpi": [
                {"k": "TOW", "v": f"{sheet['tow_kg']} kg"},
                {"k": "MAC / TRIM", "v": f"{sheet['tow_mac']}% / {trim_lbl}"},
                {"k": "UNDERLOAD", "v": f"{sheet['underload_kg']:+d} kg"},
                {"k": "LIMIT BY", "v": f"{sheet['limiting_weight']}" + (f" ({to_limit_src[:5]})" if perf_mtow_applied else "")},
            ],
            "_ui": {
                "aircraft_code": ac["code"],
                "envelope": ac["weight_balance"]["envelope_polygon"],
                "points": [
                    {"label": "ZFW", "mac": sheet["zfw_mac"], "weight_kg": sheet["zfw_kg"], "ok": sheet["zfw_in_env"] and sheet["zfw_ok"], "color": "#38bdf8"},
                    {"label": "TOW", "mac": sheet["tow_mac"], "weight_kg": sheet["tow_kg"], "ok": sheet["tow_in_env"] and sheet["tow_ok"], "color": "#f59e0b"},
                    {"label": "MID", "mac": sheet["mid_cruise_mac"], "weight_kg": sheet["mid_cruise_wt_kg"], "ok": sheet["inflight_cg_ok"], "color": "#a78bfa"},
                    {"label": "LW", "mac": sheet["lw_mac"], "weight_kg": sheet["lw_kg"], "ok": sheet["lw_in_env"] and sheet["lw_ok"], "color": "#10b981"},
                ],
                "limits": {
                    "mzfw": sheet["mzfw_kg"],
                    "mtow": sheet["effective_mtow_kg"],
                    "mlw": sheet["effective_mlw_kg"],
                    "mrw": sheet["mrw_kg"],
                },
                "underload_kg": sheet["underload_kg"],
                "hold_limits_ok": sheet["hold_limits_ok"],
                "inflight_cg_ok": sheet["inflight_cg_ok"],
                "operational_curtailment_ok": sheet["operational_curtailment_ok"],
                "all_ok": sheet["all_ok"],
            },
            "_summary": (
                f"TOW {sheet['tow_kg']}/{sheet['effective_mtow_kg']}kg ({sheet['tow_mac']}%->MID {sheet['mid_cruise_mac']}%->LW {sheet['lw_mac']}%) · "
                f"Trim {trim_lbl} · Underload {sheet['underload_kg']:+d}kg"
            ),
        }

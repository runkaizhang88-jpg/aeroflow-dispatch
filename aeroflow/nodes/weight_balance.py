"""WeightBalanceNode — Computes TOW/LW trim & CG envelope directly from canonical PayloadManifest + FuelPolicy."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.weight_balance import solve_flight_loadsheet


class WeightBalanceNode(DispatchNode):
    NODE_TYPE = "WeightBalance"
    TITLE = "载重平衡与包线"
    SUBTITLE = "Weight & Balance Trim"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.693 / IATA AHM 560"
    DESCRIPTION = "消费与燃油解算完全一致的 PayloadManifest 舱单数据及起飞/航程油量，解算 TOW/LW 重心位置（%MAC）、安定面配平及包线校验。"
    SPEC_NOTES = [
        "无独立旅客/货舱输入框：与 FuelPolicy 100% 共享 PayloadManifest 唯一真相源。",
        "自动透传 manifest_hash 供 ReleaseGate 执行油/载重量一致性核验（DATA-SYNC）。",
    ]
    WIDGET = "cg_envelope"

    INPUTS = [
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
    ]
    OUTPUTS = [{"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"}]
    PARAMS = []

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ac = inputs["aircraft"]
        manifest = inputs["payload_manifest"]
        fuel = inputs["fuel_plan"]

        sheet = solve_flight_loadsheet(
            aircraft=ac,
            manifest=manifest,
            takeoff_fuel_kg=float(fuel["takeoff_fuel_kg"]),
            trip_fuel_kg=float(fuel["trip_kg"]),
        )

        return {
            "loadsheet": sheet,
            "_kpi": [
                {"k": "TOW", "v": f"{sheet['tow_kg']} kg"},
                {"k": "MAC / TRIM", "v": f"{sheet['tow_mac']}% / {sheet['stab_trim_units']}U"},
                {"k": "UNDERLOAD", "v": f"{sheet['underload_kg']:+d} kg"},
                {"k": "LIMIT BY", "v": sheet["limiting_weight"]},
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
            "_summary": f"TOW {sheet['tow_kg']}kg ({sheet['tow_mac']}%MAC) · Trim {sheet['stab_trim_units']}U · Underload {sheet['underload_kg']:+d}kg",
        }

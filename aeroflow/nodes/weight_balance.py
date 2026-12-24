"""WeightBalanceNode — Trim index, %MAC envelope verification, and stabilizer trim computation."""

from __future__ import annotations

from typing import Any, Dict

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.weight_balance import solve_weight_balance


class WeightBalanceNode(DispatchNode):
    NODE_TYPE = "WeightBalance"
    TITLE = "载重平衡与包线"
    SUBTITLE = "Weight & Balance Trim"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.693 / IATA AHM 560"
    DESCRIPTION = "按分舱旅客与前后货舱配载数据解算 ZFW / TOW / LW 三阶段力矩指数、重心位置（%MAC）、水平安定面配平及有效结构限重余量。"
    SPEC_NOTES = [
        "指数换算：Index = DOI + Σ W_i · (Arm_i - Ref) / K；%MAC = (Arm - LEMAC) / MAC × 100%。",
        "自动读取 MEL 修正后的有效 MTOW / MLW 限重，实时计算受限权重阶段（MZFW/MTOW/MLW）与最大可用业载余量。",
        "射线多边形算法严格验证 ZFW、TOW、LW 全部落在认证重心安全包线内部。",
    ]
    WIDGET = "cg_envelope"

    INPUTS = [
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
    ]
    OUTPUTS = [{"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"}]
    PARAMS = [
        {"name": "pax_fwd", "label": "前舱旅客 (Zone A)", "type": "number", "default": 48, "min": 0, "max": 60, "step": 2, "unit": "PAX"},
        {"name": "pax_mid", "label": "中舱旅客 (Zone B)", "type": "number", "default": 54, "min": 0, "max": 60, "step": 2, "unit": "PAX"},
        {"name": "pax_aft", "label": "后舱旅客 (Zone C)", "type": "number", "default": 46, "min": 0, "max": 60, "step": 2, "unit": "PAX"},
        {"name": "cargo_fwd_kg", "label": "前货舱业载 (CPT 1)", "type": "number", "default": 1200, "min": 0, "max": 6000, "step": 100, "unit": "kg"},
        {"name": "cargo_aft_kg", "label": "后货舱业载 (CPT 2)", "type": "number", "default": 1300, "min": 0, "max": 6000, "step": 100, "unit": "kg"},
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        ac = inputs["aircraft"]
        fuel = inputs["fuel_plan"]

        sheet = solve_weight_balance(
            aircraft=ac,
            takeoff_fuel_kg=float(fuel["takeoff_fuel_kg"]),
            trip_fuel_kg=float(fuel["trip_kg"]),
            pax_fwd=int(params["pax_fwd"]),
            pax_mid=int(params["pax_mid"]),
            pax_aft=int(params["pax_aft"]),
            cargo_fwd_kg=float(params["cargo_fwd_kg"]),
            cargo_aft_kg=float(params["cargo_aft_kg"]),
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

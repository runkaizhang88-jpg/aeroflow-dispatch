"""FuelPolicyNode — Iterative weight-adjusted CCAR-121 / ICAO Annex 6 fuel planner."""

from __future__ import annotations

from typing import Any, Dict

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.performance import solve_iterative_fuel_plan


class FuelPolicyNode(DispatchNode):
    NODE_TYPE = "FuelPolicy"
    TITLE = "燃油政策解算"
    SUBTITLE = "Iterative Fuel Solver"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.659 / AC-121-FS-136 / ICAO Annex 6"
    DESCRIPTION = "采用不动点迭代求解机重-耗油耦合方程，按 CCAR-121 涡轮飞机规章完整计算滑行、航程、不可预期（10% 或 5%）、备降、30 分钟最后储备及额外燃油。"
    SPEC_NOTES = [
        "质量-耗油耦合迭代：备降油/额外油增加巡航中段全重，每增加 1000 kg 全重对应约 2.0%–2.2% 巡航油耗增益，循环迭代至 ΔTrip < 1 kg 收敛。",
        "不可预期油：标准 10% 或局方批准优化政策 5%（均受 5 分钟 1500 ft 等待油量下限约束）。",
        "最后储备油（Final Reserve）：1500 ft 标准条件下等待速度飞行 30 分钟。",
    ]
    WIDGET = "fuel_bar"

    INPUTS = [
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"},
        {"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"},
    ]
    OUTPUTS = [{"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"}]
    PARAMS = [
        {
            "name": "contingency_policy",
            "label": "不可预期燃油政策",
            "type": "select",
            "default": "5pct",
            "options": [
                {"value": "10pct", "label": "CCAR-121 标准 · 10% Trip"},
                {"value": "5pct", "label": "AC-121-FS-136 优化 · 5% Trip"},
            ],
        },
        {"name": "est_payload_kg", "label": "预估业载（用于机重耦合迭代）", "type": "number", "default": 13600, "min": 0, "max": 22000, "step": 200, "unit": "kg"},
        {"name": "extra_fuel_kg", "label": "机长/签派额外燃油 (Extra)", "type": "number", "default": 400, "min": 0, "max": 8000, "step": 100, "unit": "kg"},
        {"name": "taxi_extra_min", "label": "预期地面拥堵增滑时间", "type": "number", "default": 5, "min": 0, "max": 45, "step": 5, "unit": "min"},
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        ac = inputs["aircraft"]
        route = inputs["route_nav"]
        altn = inputs["altn_policy"]

        policy = str(params.get("contingency_policy", "5pct"))
        cont_pct = 0.05 if policy == "5pct" else 0.10
        est_zfw = float(ac["limits"]["oew_kg"]) + float(params.get("est_payload_kg") or 13600)

        plan = solve_iterative_fuel_plan(
            aircraft=ac,
            route=route,
            alternate_required=bool(altn["alternate_required"]),
            est_zfw_kg=est_zfw,
            contingency_pct=cont_pct,
            extra_fuel_kg=float(params.get("extra_fuel_kg") or 0),
            taxi_extra_min=float(params.get("taxi_extra_min") or 0),
        )
        plan["policy_code"] = "5% OPT (AC-121-FS-136)" if policy == "5pct" else "10% STD (CCAR-121)"

        segments = [
            {"key": "trip", "label": "TRIP", "kg": plan["trip_kg"], "color": "#38bdf8"},
            {"key": "cont", "label": "CONT", "kg": plan["contingency_kg"], "color": "#f59e0b"},
            {"key": "altn", "label": "ALTN", "kg": plan["alternate_kg"], "color": "#fb923c"},
            {"key": "finres", "label": "FINRES", "kg": plan["final_reserve_kg"], "color": "#ef4444"},
            {"key": "extra", "label": "EXTRA", "kg": plan["extra_kg"], "color": "#10b981"},
            {"key": "taxi", "label": "TAXI", "kg": plan["taxi_kg"], "color": "#64748b"},
        ]
        eh, em = divmod(plan["endurance_min"], 60)

        return {
            "fuel_plan": plan,
            "_kpi": [
                {"k": "BLOCK", "v": f"{plan['block_fuel_kg']} kg"},
                {"k": "TRIP", "v": f"{plan['trip_kg']} kg"},
                {"k": "ENDUR", "v": f"{eh:02d}:{em:02d}"},
                {"k": "CONV", "v": f"{plan['convergence_iterations']} iter"},
            ],
            "_ui": {
                "block_fuel_kg": plan["block_fuel_kg"],
                "takeoff_fuel_kg": plan["takeoff_fuel_kg"],
                "min_takeoff_fuel_kg": plan["min_takeoff_fuel_kg"],
                "max_fuel_kg": plan["max_fuel_kg"],
                "endurance_text": f"{eh:02d}:{em:02d}",
                "within_tank_limit": plan["within_tank_limit"],
                "weight_burn_factor": plan["weight_burn_factor"],
                "segments": segments,
            },
            "_summary": f"BLOCK {plan['block_fuel_kg']} kg · TRIP {plan['trip_kg']} kg · ENDUR {eh:02d}:{em:02d} ({plan['convergence_iterations']} iters)",
        }

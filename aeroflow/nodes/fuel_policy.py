"""FuelPolicyNode — Iterative CCAR-121 / ICAO Annex 6 fuel solver coupled to canonical PayloadManifest."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.performance import solve_iterative_fuel_plan


class FuelPolicyNode(DispatchNode):
    NODE_TYPE = "FuelPolicy"
    TITLE = "燃油政策解算"
    SUBTITLE = "Iterative Fuel Solver"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.659 / AC-121-FS-136 / ICAO Annex 6"
    DESCRIPTION = "直接消费 PayloadManifest 提供的唯一无油重量（ZFW）进行机重-耗油不动点迭代；双备降生效时自动按最远控制备降场计油。"
    SPEC_NOTES = [
        "单一重量来源：已移除独立预估业载参数，严格读取 PayloadManifest.zfw_kg 与 manifest_hash。",
        "最远备降计油：当双备降门禁生效时，自动选用 ALTN 1 / ALTN 2 中航程更远者计算法定备降燃油。",
    ]
    WIDGET = "fuel_bar"

    INPUTS = [
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"},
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
        {"name": "extra_fuel_kg", "label": "机长/签派额外燃油 (Extra)", "type": "number", "default": 400, "min": 0, "max": 8000, "step": 100, "unit": "kg"},
        {"name": "taxi_extra_min", "label": "预期地面拥堵增滑时间", "type": "number", "default": 5, "min": 0, "max": 45, "step": 5, "unit": "min"},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ac = inputs["aircraft"]
        manifest = inputs["payload_manifest"]
        route = inputs["route_nav"]
        altn = inputs["altn_policy"]

        policy = str(params.get("contingency_policy", "5pct"))
        cont_pct = 0.05 if policy == "5pct" else 0.10

        # Select governing (furthest required) alternate EET for legal fuel calculation
        gov_slot = altn.get("governing_altn_slot", "ALTN1")
        gov_icao = altn.get("governing_altn_icao", route["altn"]["icao"])
        if gov_slot == "ALTN2" and route.get("altn2_eet_min") is not None:
            altn_eet_for_fuel = route["altn2_eet_min"]
        else:
            altn_eet_for_fuel = route["altn_eet_min"]

        route_for_solver = {**route, "altn_eet_min": altn_eet_for_fuel}

        plan = solve_iterative_fuel_plan(
            aircraft=ac,
            route=route_for_solver,
            alternate_required=bool(altn["alternate_required"]),
            est_zfw_kg=float(manifest["zfw_kg"]),
            contingency_pct=cont_pct,
            extra_fuel_kg=float(params.get("extra_fuel_kg") or 0),
            taxi_extra_min=float(params.get("taxi_extra_min") or 0),
        )
        plan["policy_code"] = "5% OPT (AC-121-FS-136)" if policy == "5pct" else "10% STD (CCAR-121)"
        plan["zfw_kg"] = manifest["zfw_kg"]
        plan["payload_kg"] = manifest["payload_kg"]
        plan["manifest_hash"] = manifest["manifest_hash"]
        plan["governing_altn_icao"] = gov_icao
        plan["governing_altn_eet_min"] = altn_eet_for_fuel if altn["alternate_required"] else 0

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
                {"k": "ALTN FUEL", "v": f"{plan['alternate_kg']} ({gov_icao})"},
                {"k": "ZFW SYNC", "v": f"{manifest['zfw_kg']} kg"},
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
            "_summary": f"BLOCK {plan['block_fuel_kg']}kg · TRIP {plan['trip_kg']}kg · ALTN->{gov_icao} · ZFW {manifest['zfw_kg']}kg",
        }

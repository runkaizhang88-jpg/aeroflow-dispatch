"""FuelPolicyNode — Iterative CCAR-121 / ICAO Annex 6 fuel solver with Step-Climb, 4D climb/descent winds, and CCAR-121.631 Redispatch."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.performance import solve_iterative_fuel_plan


class FuelPolicyNode(DispatchNode):
    NODE_TYPE = "FuelPolicy"
    TITLE = "燃油政策解算"
    SUBTITLE = "Iterative / Redispatch Fuel"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.659 / 121.631 / AC-121-FS-136"
    DESCRIPTION = "消费唯一 PayloadManifest 无油重量执行机重-耗油不动点迭代，融入阶梯爬升省油、爬升/下降风场、双备降最远计油与 CCAR-121.631 二次放行（Redispatch）算法。"
    SPEC_NOTES = [
        "单一重量来源：严格读取 PayloadManifest.zfw_kg 与 manifest_hash，供 ReleaseGate 执行 DATA-SYNC 校验。",
        "CCAR-121.631 二次放行：启用后将不可预期燃油按决策点（DP）至最终目的地航段计算，同步校验至初始目的地备降余油。",
        "ETP 临界燃油校核：自动比对起飞剩油与 ETP 单发临界改航所需燃油（CFS）。",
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
        {"name": "enable_redispatch", "label": "启用 CCAR-121.631 二次放行 (Redispatch)", "type": "boolean", "default": False},
        {"name": "redispatch_dp_frac", "label": "二次放行决策点位置 (DP 航程占比)", "type": "number", "default": 0.65, "min": 0.45, "max": 0.85, "step": 0.05, "unit": "x"},
        {"name": "extra_fuel_kg", "label": "机长/签派额外燃油 (Extra)", "type": "number", "default": 400, "min": 0, "max": 20000, "step": 100, "unit": "kg"},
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
        redispatch_on = bool(params.get("enable_redispatch", False))
        dp_frac = float(params.get("redispatch_dp_frac") or 0.65)
        # Under CCAR-121.631 Redispatch, contingency applies from Decision Point (DP) to final DEST
        redisp_cont_frac = max(0.35, 1.0 - dp_frac) if redispatch_on else 1.0

        gov_slot = altn.get("governing_altn_slot", "ALTN1")
        gov_icao = altn.get("governing_altn_icao", route["altn"]["icao"])
        if gov_slot == "ALTN2" and route.get("altn2_eet_min") is not None:
            altn_eet_for_fuel = route["altn2_eet_min"]
        else:
            altn_eet_for_fuel = route["altn_eet_min"]

        step_save = float(route.get("step_climb", {}).get("est_fuel_saved_kg", 0))
        route_for_solver = {**route, "altn_eet_min": altn_eet_for_fuel}

        plan = solve_iterative_fuel_plan(
            aircraft=ac,
            route=route_for_solver,
            alternate_required=bool(altn["alternate_required"]),
            est_zfw_kg=float(manifest["zfw_kg"]),
            contingency_pct=cont_pct,
            extra_fuel_kg=float(params.get("extra_fuel_kg") or 0),
            taxi_extra_min=float(params.get("taxi_extra_min") or 0),
            step_climb_saving_kg=step_save,
            redispatch_contingency_frac=redisp_cont_frac,
        )

        # Compute standard baseline contingency delta when Redispatch is enabled
        redispatch_saved_kg = 0
        if redispatch_on:
            std_plan = solve_iterative_fuel_plan(
                aircraft=ac,
                route=route_for_solver,
                alternate_required=bool(altn["alternate_required"]),
                est_zfw_kg=float(manifest["zfw_kg"]),
                contingency_pct=cont_pct,
                extra_fuel_kg=float(params.get("extra_fuel_kg") or 0),
                taxi_extra_min=float(params.get("taxi_extra_min") or 0),
                step_climb_saving_kg=step_save,
                redispatch_contingency_frac=1.0,
            )
            redispatch_saved_kg = max(0, std_plan["block_fuel_kg"] - plan["block_fuel_kg"])

        # ETP Critical Fuel Scenario check (fuel remaining at ETP >= OEI diversion CFS fuel)
        etp = route.get("etp") or {}
        etp_frac = float(etp.get("etp_frac", 0.5))
        rem_at_etp_kg = round(plan["takeoff_fuel_kg"] - plan["trip_kg"] * etp_frac)
        cfs_req_kg = int(etp.get("cfs_fuel_required_kg", 0))
        etp_cfs_ok = rem_at_etp_kg >= cfs_req_kg

        plan["policy_code"] = (
            ("REDISPATCH " if redispatch_on else "")
            + ("5% OPT (AC-121-FS-136)" if policy == "5pct" else "10% STD (CCAR-121)")
        )
        plan["redispatch_enabled"] = redispatch_on
        plan["redispatch_dp_frac"] = dp_frac if redispatch_on else None
        plan["redispatch_saved_kg"] = redispatch_saved_kg
        plan["rem_fuel_at_etp_kg"] = rem_at_etp_kg
        plan["cfs_fuel_required_kg"] = cfs_req_kg
        plan["etp_cfs_ok"] = etp_cfs_ok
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
                "weight_burn_multiplier": plan["weight_burn_multiplier"],
                "step_climb_saving_kg": plan["step_climb_saving_kg"],
                "redispatch_saved_kg": redispatch_saved_kg,
                "segments": segments,
            },
            "_summary": (
                f"BLOCK {plan['block_fuel_kg']}kg · TRIP {plan['trip_kg']}kg · ALTN->{gov_icao}"
                + (f" · STEP-{int(step_save)}kg" if step_save > 0 else "")
                + (f" · REDISP-{redispatch_saved_kg}kg" if redispatch_saved_kg > 0 else "")
            ),
        }

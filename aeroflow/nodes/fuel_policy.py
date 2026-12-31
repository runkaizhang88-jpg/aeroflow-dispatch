"""FuelPolicyNode v3.0 — Iterative Fuel, 3% ERA, Isolated Aerodrome Reserve, Tankering Economics, Redispatch & 3-Scenario ETOPS CFS."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.performance import (
    evaluate_tankering,
    optimize_redispatch_decision_point,
    solve_iterative_fuel_plan,
)


class FuelPolicyNode(DispatchNode):
    NODE_TYPE = "FuelPolicy"
    TITLE = "燃油政策解算"
    SUBTITLE = "Fuel · DP Sweep · Volume"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-121.631 / B044 / 121.645 / ASTM D1655"
    DESCRIPTION = "基于统一载重舱单 ZFW、动态二次放行决策点（DP）寻优、温度相关 Jet A-1 密度与容积上限（Volume-Limited）、机龄性能因子（PF）、3% ERA/孤立机场政策与经济背油算法进行迭代解算。"
    SPEC_NOTES = [
        "动态二次放行（CCAR-121.631 / B044）：自动扫描航路所有候选决策点（DP），求解总起飞油量最小的最优 DP 航路点与最低通过剩油。",
        "温度-容积校核：依据 ASTM D1655 Jet A-1 热膨胀密度计算燃油升数，高温条件下严格执行油箱容积上限拦截。",
    ]
    WIDGET = "fuel_bar"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"},
        {"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"},
        {"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象 (可选 DEST1)", "optional": True},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告 (可选 DEST1)", "optional": True},
    ]
    OUTPUTS = [{"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"}]
    PARAMS = [
        {
            "name": "contingency_rule",
            "label": "不可预期油量政策",
            "type": "select",
            "default": "INTL_5PCT",
            "options": [
                {"value": "DOMESTIC_FIXED", "label": "CCAR 国内标准 (5% 航程油 + 45min 巡航储备)"},
                {"value": "INTL_5PCT", "label": "ICAO Annex 6 国际标准 (5% Trip + 30min 等待储备)"},
                {"value": "ERA_3PCT", "label": "3% ERA / 统计不可预期油量 (3% Trip)"},
                {"value": "CONSERVATIVE_10PCT", "label": "高风险保守策略 (10% Trip)"},
                {"value": "ISOLATED_2HR", "label": "CCAR-121.645 孤立机场 (2h 巡航备油)"},
            ],
        },
        {"name": "enable_redispatch", "label": "启用动态二次放行 DP 寻优 (CCAR-121.631 / B044)", "type": "boolean", "default": False},
        {"name": "fuel_temp_c", "label": "航油加注温度 (Jet A-1 密度/容积校核)", "type": "number", "default": 15, "min": -35, "max": 45, "step": 5, "unit": "°C"},
        {"name": "extra_fuel_kg", "label": "机长/签派额外燃油", "type": "number", "default": 300, "min": 0, "max": 12000, "step": 100, "unit": "kg"},
        {"name": "taxi_extra_min", "label": "预计地面滑行延误增量", "type": "number", "default": 0, "min": 0, "max": 60, "step": 5, "unit": "min"},
        {"name": "apu_ground_min", "label": "地面 APU 运行时长", "type": "number", "default": 25, "min": 0, "max": 90, "step": 5, "unit": "min"},
        {"name": "dep_fuel_price_usd_kg", "label": "起飞场航油单价 (背油计算)", "type": "number", "default": 0.85, "min": 0.3, "max": 3.0, "step": 0.05, "unit": "$/kg"},
        {"name": "dest_fuel_price_usd_kg", "label": "目的地航油单价 (背油计算)", "type": "number", "default": 0.85, "min": 0.3, "max": 3.0, "step": 0.05, "unit": "$/kg"},
        {"name": "apply_tankering", "label": "自动采纳经济背油建议", "type": "boolean", "default": False},
    ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        from aeroflow.rules.opsspecs import get_default_opsspecs_engine

        aid = str((context or {}).get("airline_id") or "DEFAULT")
        ops = get_default_opsspecs_engine().resolve(airline_id=aid)
        return {"opsspecs_sha": ops["ruleset_sha256"]}

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs.get("flight_task") or {}
        ac = inputs["aircraft"]
        manifest = inputs["payload_manifest"]
        route = inputs["route_nav"]
        altn = inputs["altn_policy"]
        wx_in = inputs.get("wx_data") or {}
        notam_in = inputs.get("notam_data") or {}

        from aeroflow.rules.opsspecs import get_default_opsspecs_engine

        ctx = context or {}
        airline_id = str(ctx.get("airline_id") or "DEFAULT")
        dest_icao = str((task.get("dest") or route.get("dest") or {}).get("icao") or "")
        opsspecs_bundle = get_default_opsspecs_engine().resolve(
            airline_id=airline_id,
            aircraft_code=str(ac.get("code") or "B737-800"),
            aircraft_reg=str(ac.get("registration") or ""),
            airport_icao=dest_icao,
        )
        ops_rules = opsspecs_bundle["rules"]

        rule = str(params.get("contingency_rule", "INTL_5PCT"))
        isolated = rule == "ISOLATED_2HR"
        domestic_45min = rule == "DOMESTIC_FIXED"
        pct = {"DOMESTIC_FIXED": 0.05, "INTL_5PCT": 0.05, "ERA_3PCT": 0.03, "CONSERVATIVE_10PCT": 0.10, "ISOLATED_2HR": 0.05}.get(rule, 0.05)
        ops_cont_min = float(ops_rules.get("contingency_min_pct", 0.05))
        if rule != "ERA_3PCT" and ops_cont_min > pct:
            pct = ops_cont_min
        ops_finres_min = max(30, int(ops_rules.get("final_reserve_min", 30)))
        finres_min = max(45, ops_finres_min) if domestic_45min else ops_finres_min

        gov_slot = altn.get("governing_altn_slot", "ALTN1")
        gov_icao = altn.get("governing_altn_icao", route["altn"]["icao"])
        if gov_slot == "ALTN2" and route.get("altn2_eet_min") is not None:
            altn_eet_for_fuel = float(route["altn2_eet_min"])
        else:
            altn_eet_for_fuel = float(route["altn_eet_min"])

        step_save = float((route.get("step_climb") or {}).get("est_fuel_saved_kg", 0.0))
        fuel_temp_c = float(params.get("fuel_temp_c") if params.get("fuel_temp_c") is not None else 15.0)
        base_extra = float(params.get("extra_fuel_kg") or 0.0)
        taxi_extra = float(params.get("taxi_extra_min") or 0.0)
        apu_min = float(params.get("apu_ground_min") or 25.0)

        # Baseline full-route calculation (used to sweep dynamic Redispatch Decision Points)
        base_plan = solve_iterative_fuel_plan(
            aircraft=ac,
            route=route,
            alternate_required=bool(altn["alternate_required"]) and not isolated,
            est_zfw_kg=float(manifest["zfw_kg"]),
            contingency_pct=pct,
            extra_fuel_kg=base_extra,
            taxi_extra_min=taxi_extra,
            altn_eet_override_min=altn_eet_for_fuel,
            step_climb_saving_kg=step_save,
            redispatch_contingency_frac=1.0,
            isolated_aerodrome=isolated,
            apu_ground_min=apu_min,
            fuel_temp_c=fuel_temp_c,
            final_reserve_min=finres_min,
            domestic_cruise_reserve=domestic_45min,
        )

        # Evaluate real DEST_1 weather & NOTAM gate (fail-closed if DEST_1 weather missing when wx_data provided!)
        redispatch_dest1 = task.get("redispatch_dest1") or route.get("redispatch_dest1")
        dest1_wx_ok = bool(altn.get("dest1_wx_ok", True))
        if redispatch_dest1 is not None:
            d1_icao = str(redispatch_dest1.get("icao") or "").upper()
            d1_notam = (notam_in.get("by_airport") or {}).get(d1_icao, {})
            if d1_notam.get("runway_closed"):
                dest1_wx_ok = False
            d1_wx = wx_in.get("dest1")
            if d1_wx is not None:
                d1_valid = bool(d1_wx.get("is_valid", False))
                d1_vis = int(d1_wx.get("eta_vis_m", d1_wx.get("vis_m", 0)))
                d1_ceil = int(d1_wx.get("eta_ceiling_m", d1_wx.get("ceiling_m", 0)))
                min_vis = int(redispatch_dest1.get("landing_min_vis_m", 800)) + 800
                min_ceil = int(redispatch_dest1.get("landing_min_ceiling_m", 60)) + 60
                if (not d1_valid) or d1_vis < min_vis or d1_ceil < min_ceil:
                    dest1_wx_ok = False
            elif wx_in:
                # Weather data was supplied, yet DEST_1 weather was absent -> fail-closed
                dest1_wx_ok = False

        redispatch_req = bool(params.get("enable_redispatch", False)) and bool(redispatch_dest1)
        redispatch_dp: Optional[Dict[str, Any]] = None
        redispatch_frac = 1.0
        redispatch_active = False
        # P0-14 FIX: Keep the contingency basis 100% consistent between DP sweep and fuel solver!
        # Never evaluate DP sweep against 10% and then multiply the discount factor onto 5%.
        redispatch_base_pct = max(pct, 0.10)
        if redispatch_req:
            redispatch_dp = optimize_redispatch_decision_point(
                aircraft=ac,
                route=route,
                dest1_apt=redispatch_dest1,
                contingency_pct=redispatch_base_pct,
                std_trip_kg=float(base_plan["trip_kg"]),
                altn2_fuel_kg=float(base_plan["alternate_kg"]),
                final_reserve_kg=float(base_plan["final_reserve_kg"]),
                dest1_wx_ok=dest1_wx_ok,
            )
            if redispatch_dp.get("optimized"):
                redispatch_frac = float(redispatch_dp["effective_contingency_frac"])
                redispatch_active = True
            else:
                redispatch_frac = 1.0
                redispatch_active = False

        active_cont_pct = redispatch_base_pct if redispatch_active else pct

        plan = (
            solve_iterative_fuel_plan(
                aircraft=ac,
                route=route,
                alternate_required=bool(altn["alternate_required"]) and not isolated,
                est_zfw_kg=float(manifest["zfw_kg"]),
                contingency_pct=active_cont_pct,
                extra_fuel_kg=base_extra,
                taxi_extra_min=taxi_extra,
                altn_eet_override_min=altn_eet_for_fuel,
                step_climb_saving_kg=step_save,
                redispatch_contingency_frac=redispatch_frac,
                isolated_aerodrome=isolated,
                apu_ground_min=apu_min,
                fuel_temp_c=fuel_temp_c,
                final_reserve_min=finres_min,
                domestic_cruise_reserve=domestic_45min,
            )
            if redispatch_active
            else base_plan
        )

        # Automatic ETOPS Critical Fuel Scenario (CFS) top-up when standard fuel yields negative margin at ETP
        etp = route.get("etp") or {}
        cfs_req_kg = int(etp.get("cfs_fuel_required_kg", 0))
        etp_frac = float(etp.get("etp_frac", 0.5))
        etops_cfs_added_kg = 0
        etp_fob_kg = round(plan["takeoff_fuel_kg"] - plan["trip_kg"] * etp_frac)
        if etp.get("etops_required") and cfs_req_kg > etp_fob_kg:
            # Add CFS deficit + 6% carry-burn uplift to reach ETP so ETOPS CFS is physically loaded
            deficit = cfs_req_kg - etp_fob_kg
            etops_cfs_added_kg = int(round(deficit * 1.06))
            plan = solve_iterative_fuel_plan(
                aircraft=ac,
                route=route,
                alternate_required=bool(altn["alternate_required"]) and not isolated,
                est_zfw_kg=float(manifest["zfw_kg"]),
                contingency_pct=active_cont_pct,
                extra_fuel_kg=base_extra + float(etops_cfs_added_kg),
                taxi_extra_min=taxi_extra,
                altn_eet_override_min=altn_eet_for_fuel,
                step_climb_saving_kg=step_save,
                redispatch_contingency_frac=redispatch_frac,
                isolated_aerodrome=isolated,
                apu_ground_min=apu_min,
                fuel_temp_c=fuel_temp_c,
                final_reserve_min=finres_min,
                domestic_cruise_reserve=domestic_45min,
            )
            etp_fob_kg = round(plan["takeoff_fuel_kg"] - plan["trip_kg"] * etp_frac)

        # Economic Fuel Tankering evaluation (respects MLW, MTOW, AND volumetric tank limits!)
        eff = ac["effective"]
        mlw_margin = max(0.0, float(eff["mlw_kg"]) - (float(manifest["zfw_kg"]) + plan["takeoff_fuel_kg"] - plan["trip_kg"]) - 400.0)
        mtow_margin = max(0.0, float(eff["mtow_kg"]) - (float(manifest["zfw_kg"]) + plan["takeoff_fuel_kg"]) - 400.0)
        tank_margin = max(0.0, float(plan["max_fuel_kg"]) - plan["block_fuel_kg"] - 300.0)
        tanker_eval = evaluate_tankering(
            dep_fuel_price_usd_kg=float(params.get("dep_fuel_price_usd_kg") or 0.85),
            dest_fuel_price_usd_kg=float(params.get("dest_fuel_price_usd_kg") or 0.85),
            eet_min=float(route["eet_min"]),
            burn_sensitivity_per_1000kg=float(ac["performance"]["burn_sensitivity_per_1000kg"]),
            max_tanker_margin_kg=min(mlw_margin, mtow_margin, tank_margin),
        )
        if bool(params.get("apply_tankering", False)) and tanker_eval["recommended"]:
            plan = solve_iterative_fuel_plan(
                aircraft=ac,
                route=route,
                alternate_required=bool(altn["alternate_required"]) and not isolated,
                est_zfw_kg=float(manifest["zfw_kg"]),
                contingency_pct=active_cont_pct,
                extra_fuel_kg=base_extra + float(etops_cfs_added_kg) + float(tanker_eval["tanker_fuel_kg"]),
                taxi_extra_min=taxi_extra,
                altn_eet_override_min=altn_eet_for_fuel,
                step_climb_saving_kg=step_save,
                redispatch_contingency_frac=redispatch_frac,
                isolated_aerodrome=isolated,
                apu_ground_min=apu_min,
                fuel_temp_c=fuel_temp_c,
                final_reserve_min=finres_min,
                domestic_cruise_reserve=domestic_45min,
            )
            etp_fob_kg = round(plan["takeoff_fuel_kg"] - plan["trip_kg"] * etp_frac)

        redispatch_saved_kg = 0
        if redispatch_req and redispatch_active:
            std_plan = solve_iterative_fuel_plan(
                aircraft=ac,
                route=route,
                alternate_required=bool(altn["alternate_required"]),
                est_zfw_kg=float(manifest["zfw_kg"]),
                contingency_pct=redispatch_base_pct,
                extra_fuel_kg=base_extra + float(etops_cfs_added_kg),
                taxi_extra_min=taxi_extra,
                altn_eet_override_min=altn_eet_for_fuel,
                step_climb_saving_kg=step_save,
                redispatch_contingency_frac=1.0,
                isolated_aerodrome=False,
                apu_ground_min=apu_min,
                fuel_temp_c=fuel_temp_c,
                final_reserve_min=finres_min,
                domestic_cruise_reserve=domestic_45min,
            )
            redispatch_saved_kg = max(0, std_plan["block_fuel_kg"] - plan["block_fuel_kg"])

        etp_cfs_ok = True if not etp.get("etops_required") else (etp_fob_kg >= cfs_req_kg)
        # CCAR-121.633 / ETOPS Cargo Fire Suppression Time Check: must exceed max diversion time + 15 min
        etops_divert_min = int(round(float(etp.get("max_divert_min", etp.get("etp_divert_min", 0.0)))))
        cargo_fire_supp_min = int(ac["limits"].get("cargo_fire_suppression_min", 195 if float(ac["limits"]["mtow_kg"]) > 150000 else 135))
        cargo_fire_supp_ok = (
            True
            if not etp.get("etops_required")
            else (cargo_fire_supp_min >= (etops_divert_min + 15))
        )

        plan["policy_code"] = f"{rule}+REDISP" if redispatch_active else rule
        plan["redispatch_enabled"] = redispatch_req
        plan["redispatch_active"] = redispatch_active
        plan["redispatch_dest1_icao"] = task["redispatch_dest1"]["icao"] if (redispatch_req and task.get("redispatch_dest1")) else None
        plan["redispatch_dp"] = redispatch_dp
        plan["redispatch_saved_kg"] = redispatch_saved_kg
        plan["tankering"] = tanker_eval
        plan["etp_fob_kg"] = etp_fob_kg
        plan["cfs_fuel_required_kg"] = cfs_req_kg
        plan["etops_cfs_added_kg"] = etops_cfs_added_kg
        plan["cfs_governing_scenario"] = etp.get("cfs_governing_scenario", "OEI_DRIFTDOWN_KG")
        plan["etp_cfs_ok"] = etp_cfs_ok
        plan["etops_divert_min"] = etops_divert_min
        plan["cargo_fire_suppression_min"] = cargo_fire_supp_min
        plan["cargo_fire_suppression_ok"] = cargo_fire_supp_ok
        plan["zfw_kg"] = manifest["zfw_kg"]
        plan["payload_kg"] = manifest["payload_kg"]
        plan["manifest_hash"] = manifest["manifest_hash"]
        plan["governing_altn_icao"] = "ISOLATED" if isolated else gov_icao
        plan["governing_altn_eet_min"] = altn_eet_for_fuel if (altn["alternate_required"] and not isolated) else 0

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
                {"k": "ALTN FUEL", "v": f"{plan['alternate_kg']} ({plan['governing_altn_icao']})"},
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
                "tankering": tanker_eval,
                "segments": segments,
            },
            "_summary": (
                f"BLOCK {plan['block_fuel_kg']}kg · TRIP {plan['trip_kg']}kg · ALTN->{plan['governing_altn_icao']}"
                + (f" · STEP-{int(step_save)}kg" if step_save > 0 else "")
                + (f" · REDISP-{redispatch_saved_kg}kg" if redispatch_saved_kg > 0 else "")
                + (f" · TNK+${tanker_eval['net_savings_usd']:.0f}" if tanker_eval["recommended"] else "")
            ),
        }

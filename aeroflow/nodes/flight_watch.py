"""
FlightWatchNode v4.1 — In-Flight 4D Navlog Operational Monitoring Node.

Tracks aircraft progress along the exact 4D ATS navlog trajectory (NOT straight-line),
monitors actual EFOB vs planned EFOB, enforces ICAO Annex 6 §4.3.7 / CCAR-121.657
MINIMUM FUEL & MAYDAY FUEL states, checks live destination landing minima (RVR/Vis/Ceiling),
and evaluates dynamic CCAR-121.631 Redispatch DP reclearance feasibility.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.engine.types import DispatchNode


class FlightWatchNode(DispatchNode):
    NODE_TYPE = "FlightWatch"
    TITLE = "空中运行监控"
    SUBTITLE = "4D Navlog Watch · MIN/MAYDAY FUEL"
    CATEGORY = "Monitoring & Diversion"
    STANDARD_REF = "ICAO Annex 6 §4.3.7 / CCAR-121.657"
    DESCRIPTION = (
        "沿真实 4D ATS 航路领航点插值当前经纬度、高度层与计划剩油，"
        "实时核算预计落地剩油（EFOB）相对备降油与最后储备油的裕度（NOMINAL / MINIMUM FUEL / MAYDAY FUEL），"
        "同步评估目的地实况着陆标准与二次放行决策点（DP）重放行条件。"
    )
    SPEC_NOTES = [
        "MINIMUM FUEL：预计落地剩油低于「备降油 + 最后储备油」，不得接受非预期空中等待。",
        "MAYDAY FUEL：预计落地剩油低于「最后储备油（30 min）」，须立即宣布燃油紧急并改航。",
        "与下游 DivertDecision 节点严格共用同一预测落地剩油与天气判定口径。",
    ]
    WIDGET = "flight_watch_panel"
    INPUTS = [
        {"name": "flight_task", "label": "航班计划", "type": "FLIGHT_TASK"},
        {"name": "route_nav", "label": "航路领航", "type": "ROUTE_NAV"},
        {"name": "fuel_plan", "label": "燃油解算", "type": "FUEL_PLAN"},
        {"name": "wx_data", "label": "航空气象", "type": "WX_DATA"},
        {"name": "aircraft", "label": "航空器构型", "type": "AIRCRAFT", "optional": True},
    ]
    OUTPUTS = [
        {"name": "flight_watch", "label": "监控态势", "type": "FLIGHT_WATCH"},
    ]
    PARAMS = [
        {
            "name": "elapsed_min",
            "label": "已运行时间 (min, 含滑行)",
            "type": "number",
            "default": 55,
            "min": 0,
            "max": 1200,
            "step": 5,
        },
        {
            "name": "actual_burn_delta_kg",
            "label": "累计实际耗油偏差 (kg, 正=偏高)",
            "type": "number",
            "default": 0,
            "min": -5000,
            "max": 20000,
            "step": 100,
        },
        {
            "name": "dest_wx_drill",
            "label": "目的地运行演练覆写",
            "type": "select",
            "default": "AUTO",
            "options": [
                {"value": "AUTO", "label": "AUTO · 使用实况/TAF 气象判定"},
                {"value": "BELOW_MINIMA", "label": "DRILL · 模拟目的地低于着陆标准"},
                {"value": "RWY_CLOSED", "label": "DRILL · 模拟目的地跑道突发关闭"},
            ],
        },
        {
            "name": "release_id",
            "label": "关联归档放行单 ID (可选·拉取实况遥测)",
            "type": "string",
            "default": "",
        },
    ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        rel_id = str(params.get("release_id") or "").strip()
        tel_sig = "STATIC"
        if rel_id:
            try:
                from aeroflow.storage.db import get_default_store

                store = get_default_store()
                if store is not None:
                    rel = store.get_release(rel_id, airline_id=(context or {}).get("airline_id"))
                    if rel and rel.get("flight_following"):
                        top = rel["flight_following"][0]
                        tel_sig = f"{top.get('report_id')}:{top.get('actual_efob_kg')}:{top.get('actual_fl')}:{top.get('reported_at_utc')}"
            except Exception:
                tel_sig = "ERR"
        return {"live_telemetry_sig": tel_sig}

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs["flight_task"]
        route = inputs["route_nav"]
        fuel = inputs["fuel_plan"]
        wx = inputs["wx_data"]
        ac = inputs.get("aircraft")

        elapsed_min = max(0.0, float(params.get("elapsed_min", 55)))
        burn_delta_kg = float(params.get("actual_burn_delta_kg", 0.0))
        dest_drill = str(params.get("dest_wx_drill", "AUTO")).upper()
        release_id = str(params.get("release_id") or "").strip()

        live_telemetry_source = "PARAM_SIMULATION"
        live_ff_override: Optional[Dict[str, Any]] = None
        if release_id:
            try:
                from aeroflow.storage.db import get_default_store

                store = get_default_store()
                if store is not None:
                    rel = store.get_release(release_id, airline_id=(context or {}).get("airline_id"))
                    if rel and rel.get("flight_following"):
                        live_ff_override = rel["flight_following"][0]
                        live_telemetry_source = "OCC_LIVE_TELEMETRY"
                        burn_delta_kg = float(-live_ff_override.get("fuel_delta_kg", 0.0))
            except Exception:
                live_ff_override = None

        taxi_kg = float(fuel.get("taxi_kg", 220))
        trip_kg = float(fuel.get("trip_kg", 4000))
        takeoff_fuel_kg = float(fuel.get("takeoff_fuel_kg", 6000))
        block_fuel_kg = float(fuel.get("block_fuel_kg", takeoff_fuel_kg + taxi_kg))
        altn_fuel_kg = float(fuel.get("alternate_kg", 1100))
        final_reserve_kg = float(fuel.get("final_reserve_kg", 1200))
        min_fuel_line_kg = round(altn_fuel_kg + final_reserve_kg)

        eet_min = max(1.0, float(route.get("eet_min", 90)))
        route_dist_nm = max(1.0, float(route.get("route_dist_nm", 550.0)))
        taxi_min = max(5.0, float(fuel.get("taxi_min", 15.0)))
        airborne_min = max(0.0, elapsed_min - taxi_min)
        progress_frac = max(0.0, min(1.0, airborne_min / eet_min))

        # Interpolate exact 4D position along actual ATS navlog segments
        navlog: List[Dict[str, Any]] = list(route.get("navlog") or [])
        cur_lat = float(task["dep"]["lat"])
        cur_lon = float(task["dep"]["lon"])
        cur_fl = int(route.get("effective_fl", 350))
        nearest_fix = task["dep"]["icao"]
        next_fix = task["dest"]["icao"]
        airway = "DCT"
        wind_comp_kt = float(route.get("wind_comp_kt", 0.0))
        dist_flown_nm = round(route_dist_nm * progress_frac, 1)
        dist_to_dest_nm = round(max(0.0, route_dist_nm - dist_flown_nm), 1)
        planned_burned_airborne_kg = trip_kg * progress_frac

        if len(navlog) >= 2:
            prev_pt = navlog[0]
            located = False
            cum_burn_acc = 0.0
            has_leg_burns = any(pt.get("leg_burn_kg") is not None for pt in navlog[1:])
            for nxt_pt in navlog[1:]:
                t0 = float(prev_pt.get("cum_min", 0.0))
                t1 = float(nxt_pt.get("cum_min", eet_min))
                seg_burn = float(nxt_pt.get("leg_burn_kg") or 0.0)
                if airborne_min <= t1 or nxt_pt is navlog[-1]:
                    span = max(0.001, t1 - t0)
                    alpha = max(0.0, min(1.0, (airborne_min - t0) / span))
                    lat0, lon0 = float(prev_pt.get("lat", cur_lat)), float(prev_pt.get("lon", cur_lon))
                    lat1, lon1 = float(nxt_pt.get("lat", cur_lat)), float(nxt_pt.get("lon", cur_lon))
                    dlon = lon1 - lon0
                    if dlon > 180.0:
                        dlon -= 360.0
                    elif dlon < -180.0:
                        dlon += 360.0
                    cur_lat = lat0 + (lat1 - lat0) * alpha
                    cur_lon = ((lon0 + dlon * alpha + 180.0) % 360.0) - 180.0
                    fl0 = int(prev_pt.get("fl", cur_fl))
                    fl1 = int(nxt_pt.get("fl", cur_fl))
                    cur_fl = round(fl0 + (fl1 - fl0) * alpha)
                    nearest_fix = str(prev_pt.get("fix", nearest_fix)) if alpha < 0.5 else str(nxt_pt.get("fix", next_fix))
                    next_fix = str(nxt_pt.get("fix", next_fix))
                    airway = str(nxt_pt.get("airway") or prev_pt.get("airway") or "ATS")
                    wind_comp_kt = float(nxt_pt.get("wind_comp", wind_comp_kt))
                    c0 = float(prev_pt.get("cum_nm", 0.0))
                    c1 = float(nxt_pt.get("cum_nm", route_dist_nm))
                    dist_flown_nm = round(c0 + (c1 - c0) * alpha, 1)
                    dist_to_dest_nm = round(max(0.0, route_dist_nm - dist_flown_nm), 1)
                    if has_leg_burns:
                        planned_burned_airborne_kg = cum_burn_acc + seg_burn * alpha
                    located = True
                    break
                cum_burn_acc += seg_burn
                prev_pt = nxt_pt
            if not located:
                last_pt = navlog[-1]
                cur_lat = float(last_pt.get("lat", cur_lat))
                cur_lon = float(last_pt.get("lon", cur_lon))
                nearest_fix = str(last_pt.get("fix", task["dest"]["icao"]))
                next_fix = nearest_fix
                dist_flown_nm = round(route_dist_nm, 1)
                dist_to_dest_nm = 0.0

        # v8.0 Safety Fix: Inject live ACARS/ADS-B telemetry BEFORE computing landing EFOB & fuel alerts!
        taxi_burned = taxi_kg * min(1.0, elapsed_min / max(taxi_min, 1.0))
        planned_fob_kg = round(max(0.0, block_fuel_kg - taxi_burned - planned_burned_airborne_kg))
        if live_ff_override is not None:
            if live_ff_override.get("fix_ident"):
                nearest_fix = str(live_ff_override["fix_ident"]).upper()
                # Match live fix along navlog to align remaining distance/burn accurately
                matched_pt = next((pt for pt in navlog if str(pt.get("fix", "")).upper() == nearest_fix), None)
                if matched_pt is not None:
                    cur_lat = float(matched_pt.get("lat", cur_lat))
                    cur_lon = float(matched_pt.get("lon", cur_lon))
                    dist_flown_nm = round(float(matched_pt.get("cum_nm", dist_flown_nm)), 1)
                    dist_to_dest_nm = round(max(0.0, route_dist_nm - dist_flown_nm), 1)
                    progress_frac = max(0.0, min(1.0, dist_flown_nm / route_dist_nm))
                    if matched_pt.get("efob_kg") is not None:
                        planned_fob_kg = round(float(matched_pt["efob_kg"]))
                        planned_burned_airborne_kg = max(0.0, takeoff_fuel_kg - planned_fob_kg)
                    else:
                        planned_burned_airborne_kg = trip_kg * progress_frac
                        planned_fob_kg = round(max(0.0, block_fuel_kg - taxi_kg - planned_burned_airborne_kg))
            if live_ff_override.get("actual_fl") is not None:
                cur_fl = int(live_ff_override["actual_fl"])
            if live_ff_override.get("actual_efob_kg") is not None:
                actual_fob_kg = round(max(0.0, float(live_ff_override["actual_efob_kg"])))
                burn_delta_kg = float(planned_fob_kg - actual_fob_kg)
            else:
                actual_fob_kg = round(max(0.0, planned_fob_kg - burn_delta_kg))
        else:
            actual_fob_kg = round(max(0.0, planned_fob_kg - burn_delta_kg))

        planned_rem_burn_kg = max(0.0, trip_kg - planned_burned_airborne_kg)
        # If actual burn so far exceeds planned burn, project mild burn-rate persistence (50% carryover) on remaining leg
        burn_rate_ratio = 1.0
        if planned_burned_airborne_kg > 200.0 and burn_delta_kg > 0.0:
            burn_rate_ratio = min(1.25, 1.0 + 0.5 * (burn_delta_kg / planned_burned_airborne_kg))
        projected_rem_burn_kg = round(planned_rem_burn_kg * burn_rate_ratio)
        est_landing_fuel_kg = round(actual_fob_kg - projected_rem_burn_kg)

        # ICAO Annex 6 §4.3.7 Fuel State Machine (now computed directly from live telemetry when attached!)
        alerts: List[Dict[str, str]] = []
        if est_landing_fuel_kg < final_reserve_kg:
            fuel_state = "MAYDAY_FUEL"
            alerts.append(
                {
                    "code": "MAYDAY-FUEL",
                    "severity": "CRITICAL",
                    "text": (
                        f"预计落地剩油 {est_landing_fuel_kg} kg < 最后储备油 {round(final_reserve_kg)} kg — "
                        "触发 MAYDAY FUEL，立即宣布应急并改航就近合适机场。"
                    ),
                }
            )
        elif est_landing_fuel_kg < min_fuel_line_kg:
            fuel_state = "MINIMUM_FUEL"
            alerts.append(
                {
                    "code": "MIN-FUEL",
                    "severity": "WARN",
                    "text": (
                        f"预计落地剩油 {est_landing_fuel_kg} kg < 备降油+储备 {min_fuel_line_kg} kg — "
                        "触发 MINIMUM FUEL，不得接受非预期等待，准备改航。"
                    ),
                }
            )
        else:
            fuel_state = "NOMINAL"

        # Destination weather / closure check
        dest_wx = (wx or {}).get("dest") or {}
        dest_apt = task["dest"]
        has_cat2 = bool(dest_apt.get("has_cat2", False))
        min_vis_m = 350 if has_cat2 else 800
        min_ceil_m = 30 if has_cat2 else 60
        eff_vis_m = int(dest_wx.get("lowest_rvr_m") or dest_wx.get("eta_vis_m") or dest_wx.get("vis_m") or 9999)
        eff_ceil_m = int(dest_wx.get("eta_ceiling_m") or dest_wx.get("ceiling_m") or 3000)
        dest_wx_valid = bool(dest_wx.get("is_valid", True))
        dest_weather_bad = False
        dest_status_note = f"{dest_apt['icao']} 实况/预报 {eff_vis_m}m / 云高 {eff_ceil_m}m 满足着陆标准"

        if dest_drill == "RWY_CLOSED":
            dest_weather_bad = True
            dest_status_note = f"[演练] 目的地 {dest_apt['icao']} 跑道突发关闭，禁止继续进近"
            alerts.append({"code": "DEST-CLSD", "severity": "CRITICAL", "text": dest_status_note})
        elif dest_drill == "BELOW_MINIMA":
            dest_weather_bad = True
            dest_status_note = f"[演练] 目的地 {dest_apt['icao']} 强雷雨/低能见度低于着陆标准 ({min_vis_m}m/{min_ceil_m}m)"
            alerts.append({"code": "DEST-WX-MIN", "severity": "CRITICAL", "text": dest_status_note})
        elif not dest_wx_valid or eff_vis_m < min_vis_m or eff_ceil_m < min_ceil_m or bool(dest_wx.get("has_thunderstorm")):
            dest_weather_bad = True
            dest_status_note = (
                f"目的地 {dest_apt['icao']} 天气低于着陆标准 "
                f"({eff_vis_m}m/{eff_ceil_m}m < {min_vis_m}m/{min_ceil_m}m)"
            )
            alerts.append({"code": "DEST-WX-MIN", "severity": "CRITICAL", "text": dest_status_note})

        # Dynamic Redispatch DP reclearance check (CCAR-121.631 / B044)
        redispatch_dp = fuel.get("redispatch_dp") or {}
        redispatch_action = "N/A"
        if fuel.get("redispatch_enabled") and redispatch_dp.get("optimal_dp_fix"):
            dp_dist = float(redispatch_dp.get("dp_dist_from_dep_nm", route_dist_nm * 0.72))
            # Verify actual FOB meets CCAR-121.631 DP->DEST2 + Cont(DP->DEST2) + ALTN2 + FINRES
            dp_rem_trip = max(0.0, projected_rem_burn_kg)
            dp_req_fob = float(redispatch_dp.get("min_fob_at_dp_kg") or (dp_rem_trip * 1.10 + altn_fuel_kg + final_reserve_kg))
            if dist_flown_nm < dp_dist - 50.0:
                redispatch_action = f"PRE_DP ({redispatch_dp['optimal_dp_fix']} @ {round(dp_dist)}NM)"
            elif fuel_state == "NOMINAL" and not dest_weather_bad and actual_fob_kg >= dp_req_fob:
                redispatch_action = "RECLEARED_DEST2"
            else:
                redispatch_action = "RECLEAR_DEST1"
                alerts.append(
                    {
                        "code": "REDISP-DEST1",
                        "severity": "WARN",
                        "text": (
                            f"决策点 {redispatch_dp['optimal_dp_fix']} 实际油量 {actual_fob_kg}kg < 重放行需油 {round(dp_req_fob)}kg "
                            "或目的地天气不满足，须改航初始目的地 DEST1。"
                        ),
                    }
                )

        eta_rem_min = round(max(0.0, eet_min - airborne_min), 1)
        flight_phase = "TAXI" if airborne_min <= 0.1 else ("LANDED" if progress_frac >= 0.999 else "AIRBORNE")
        overall_status = (
            "CRITICAL" if (fuel_state == "MAYDAY_FUEL" or dest_weather_bad) else ("WARN" if fuel_state == "MINIMUM_FUEL" else "NOMINAL")
        )

        watch_obj: Dict[str, Any] = {
            "flight_no": task["flight_no"],
            "dep_icao": task["dep"]["icao"],
            "dest_icao": task["dest"]["icao"],
            "aircraft_code": ac["code"] if ac else task.get("aircraft_code", "B737-800"),
            "telemetry_source": live_telemetry_source,
            "release_id": release_id or None,
            "flight_phase": flight_phase,
            "elapsed_min": round(elapsed_min, 1),
            "airborne_min": round(airborne_min, 1),
            "eta_remaining_min": eta_rem_min,
            "progress_pct": round(progress_frac * 100.0, 1),
            "position": {"lat": round(cur_lat, 4), "lon": round(cur_lon, 4)},
            "current_fl": cur_fl,
            "nearest_fix": nearest_fix,
            "next_fix": next_fix,
            "airway": airway,
            "wind_comp_kt": round(wind_comp_kt, 1),
            "dist_flown_nm": dist_flown_nm,
            "dist_to_dest_nm": dist_to_dest_nm,
            "planned_fob_kg": planned_fob_kg,
            "actual_fob_kg": actual_fob_kg,
            "zfw_kg": fuel.get("zfw_kg"),
            "fuel_delta_kg": round(actual_fob_kg - planned_fob_kg),
            "projected_rem_burn_kg": projected_rem_burn_kg,
            "est_landing_fuel_kg": est_landing_fuel_kg,
            "alternate_fuel_kg": round(altn_fuel_kg),
            "final_reserve_kg": round(final_reserve_kg),
            "min_fuel_line_kg": min_fuel_line_kg,
            "margin_above_min_fuel_kg": round(est_landing_fuel_kg - min_fuel_line_kg),
            "margin_above_reserve_kg": round(est_landing_fuel_kg - final_reserve_kg),
            "fuel_state": fuel_state,
            "dest_weather_bad": dest_weather_bad,
            "dest_status_note": dest_status_note,
            "redispatch_action": redispatch_action,
            "overall_status": overall_status,
            "alerts": alerts,
        }

        return {
            "flight_watch": watch_obj,
            "_kpi": [
                {"k": "PROGRESS", "v": f"{watch_obj['progress_pct']:.0f}% ({nearest_fix})"},
                {"k": "ACTUAL FOB", "v": f"{actual_fob_kg} kg"},
                {"k": "EST LDG", "v": f"{est_landing_fuel_kg} kg"},
                {"k": "FUEL STATE", "v": fuel_state.replace("_", " ")},
            ],
            "_ui": watch_obj,
            "_summary": (
                f"[{overall_status}] {nearest_fix} FL{cur_fl} · REM {dist_to_dest_nm:.0f}NM · "
                f"LDG EFOB {est_landing_fuel_kg}kg ({fuel_state})"
            ),
        }

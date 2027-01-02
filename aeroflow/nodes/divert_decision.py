"""
DivertDecisionNode v4.1 — In-Flight Multi-Criteria Diversion & Alternate Reachability Solver.

Evaluates every candidate diversion aerodrome from the aircraft's live 4D ATS position:
1. Fuel Reachability: great-circle × 1.06 detour + wind + emergency burn penalty (OEI / FL100 depress)
   + approach/go-around + 30-min Final Reserve (strictly aligned with FlightWatch MINIMUM/MAYDAY FUEL).
2. Runway Length & ICAO Annex 14 ACR/PCR Pavement Compatibility.
3. Active NOTAM Disqualification (runway closure, ILS U/S minima degradation).
4. Weather Minima & Composite Ranking Score (0–100) -> CONTINUE | DIVERT | MAYDAY_NEAREST_SUITABLE.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.data_store import load_airports
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.geodesy import haversine_nm
from aeroflow.physics.performance_models import evaluate_acr_pcr_compatibility, get_airport_runway_survey


EMERGENCY_BURN_MULT: Dict[str, float] = {
    "NONE": 1.00,
    "MEDICAL": 1.04,             # High-speed diversion descent/cruise
    "OEI_DRIFTDOWN": 1.16,       # Single-engine lower-FL drift-down fuel burn penalty
    "DEPRESSURIZATION_FL100": 1.34,  # FL100 unpressurized high-density drag burn penalty
}

EMERGENCY_TAS_MULT: Dict[str, float] = {
    "NONE": 1.00,
    "MEDICAL": 1.04,
    "OEI_DRIFTDOWN": 0.84,
    "DEPRESSURIZATION_FL100": 0.72,
}


class DivertDecisionNode(DispatchNode):
    NODE_TYPE = "DivertDecision"
    TITLE = "空中改航决策"
    SUBTITLE = "4D Reachability · ACR/PCR · NOTAM/WX"
    CATEGORY = "Monitoring & Diversion"
    STANDARD_REF = "ICAO Annex 6 / CCAR-121.621 / 121.657"
    DESCRIPTION = (
        "基于空中实时 4D 位置与当前油量，对计划备降场、ETP 航路备降场及沿途就近机场执行多维可达性评估"
        "（改航需油含复飞与最后储备、跑道长度与 ACR/PCR 道面承载、NOTAM 关闭/ILS 降级、实况天气最低标准），"
        "输出排序推荐与明确指令（CONTINUE / DIVERT / MAYDAY_NEAREST_SUITABLE）。"
    )
    SPEC_NOTES = [
        "与 FlightWatch 严格共享同一预计落地剩油、MINIMUM/MAYDAY FUEL 及目的地天气判定口径，消除双节点结论冲突。",
        "支持单发飘降（OEI）与 FL100 客舱释压特情耗油倍率，以及 NOTAM 关闭自动一票否决。",
    ]
    WIDGET = "divert_panel"
    INPUTS = [
        {"name": "flight_watch", "label": "监控态势", "type": "FLIGHT_WATCH"},
        {"name": "flight_task", "label": "航班计划", "type": "FLIGHT_TASK"},
        {"name": "route_nav", "label": "航路领航", "type": "ROUTE_NAV"},
        {"name": "wx_data", "label": "航空气象", "type": "WX_DATA"},
        {"name": "notam_data", "label": "航行通告", "type": "NOTAM_DATA", "optional": True},
        {"name": "aircraft", "label": "航空器构型", "type": "AIRCRAFT", "optional": True},
    ]
    OUTPUTS = [
        {"name": "divert_plan", "label": "改航方案", "type": "DIVERT_PLAN"},
    ]
    PARAMS = [
        {
            "name": "candidate_icaos",
            "label": "补充候选备降场 (逗号分隔 ICAO)",
            "type": "text",
            "default": "",
        },
        {
            "name": "emergency_mode",
            "label": "特情处置模式",
            "type": "select",
            "default": "NONE",
            "options": [
                {"value": "NONE", "label": "NONE · 常规运行监控"},
                {"value": "MEDICAL", "label": "MEDICAL · 机上医疗急救就近备降"},
                {"value": "OEI_DRIFTDOWN", "label": "OEI · 单发失效飘降改航 (+16% 耗油)"},
                {"value": "DEPRESSURIZATION_FL100", "label": "DEPRESS · FL100 客舱释压 (+34% 耗油)"},
            ],
        },
        {
            "name": "divert_wind_kt",
            "label": "改航航段风分量 (kt, +顺/-顶)",
            "type": "number",
            "default": 0,
            "min": -120,
            "max": 120,
            "step": 5,
        },
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        watch = inputs["flight_watch"]
        task = inputs["flight_task"]
        route = inputs["route_nav"]
        wx = inputs["wx_data"]
        notam = inputs.get("notam_data") or {}
        ac = inputs.get("aircraft")

        em_mode = str(params.get("emergency_mode", "NONE")).upper()
        if em_mode not in EMERGENCY_BURN_MULT:
            em_mode = "NONE"
        divert_wind = float(params.get("divert_wind_kt", 0.0))

        pos = watch["position"]
        cur_lat, cur_lon = float(pos["lat"]), float(pos["lon"])
        actual_fob_kg = float(watch["actual_fob_kg"])
        final_reserve_kg = float(watch["final_reserve_kg"])
        dep_icao = str(task["dep"]["icao"]).upper()
        dest_icao = str(task["dest"]["icao"]).upper()

        # Aircraft fuel flow, speed, runway minimum & pavement parameters
        ac_code = str(ac["code"]) if ac else str(watch.get("aircraft_code", "B737-800"))
        if ac:
            perf = ac["performance"]
            lim = ac["limits"]
            eff = ac["effective"]
            cruise_burn_kgh = float(perf.get("cruise_fuel_burn_kg_hr", perf.get("cruise_burn_kg_hr", 2500.0))) * float(
                eff.get("cruise_burn_multiplier", 1.0)
            )
            base_tas_kt = float(route.get("cruise_tas_kt", perf.get("cruise_tas_kt", 450.0)))
            min_rwy_m = float(eff.get("min_runway_m", lim.get("min_runway_m", 2200)))
            oew_kg = float(eff.get("oew_kg", lim.get("oew_kg", 41413)))
            struct_mtow_kg = float(lim.get("mtow_kg", 79015))
            struct_mlw_kg = float(eff.get("mlw_kg", lim.get("mlw_kg", 66360)))
            est_zfw_kg = float(watch.get("zfw_kg") or (oew_kg + float(lim.get("mzfw_kg", oew_kg + 18000) - oew_kg) * 0.72))
            go_around_kg = round(cruise_burn_kgh * 0.12)
        else:
            cruise_burn_kgh = 2600.0 if ac_code != "B787-9" else 5450.0
            base_tas_kt = float(route.get("cruise_tas_kt", 450.0))
            min_rwy_m = 2200.0 if ac_code != "B787-9" else 2800.0
            oew_kg = 41413.0 if ac_code != "B787-9" else 128850.0
            struct_mtow_kg = 79015.0 if ac_code != "B787-9" else 254011.0
            struct_mlw_kg = 66360.0 if ac_code != "B787-9" else 192776.0
            est_zfw_kg = float(watch.get("zfw_kg") or (oew_kg + (38000.0 if ac_code == "B787-9" else 15000.0)))
            go_around_kg = round(cruise_burn_kgh * 0.12)

        div_tas = max(220.0, base_tas_kt * EMERGENCY_TAS_MULT[em_mode])
        div_gs = max(180.0, div_tas + divert_wind)
        div_burn_kgh = cruise_burn_kgh * EMERGENCY_BURN_MULT[em_mode]

        # Collect unique candidate ICAO codes (planned alternates + ETP pair + user list + nearest airports)
        airports = load_airports()
        cand_order: List[str] = []

        def _add_cand(code: Optional[str]) -> None:
            if not code:
                return
            c = str(code).strip().upper()
            if c and c != dest_icao and c not in cand_order:
                cand_order.append(c)

        _add_cand(task.get("altn", {}).get("icao"))
        if task.get("altn2"):
            _add_cand(task["altn2"].get("icao"))
        if task.get("redispatch_dest1"):
            _add_cand(task["redispatch_dest1"].get("icao"))
        if task.get("takeoff_altn"):
            _add_cand(task["takeoff_altn"].get("icao"))

        etp = route.get("etp") or {}
        etp_pair = str(etp.get("etp_pair", ""))
        for part in etp_pair.replace("/", " ").split():
            if len(part) == 4 and part.isalpha():
                _add_cand(part)

        extra_raw = str(params.get("candidate_icaos", "") or "")
        for tok in extra_raw.replace(";", ",").split(","):
            if tok.strip():
                _add_cand(tok.strip())

        # Supplement with nearest airports from registry within 450 NM of live 4D position
        nearby: List[tuple[float, str]] = []
        for code, apt in airports.items():
            if code == dest_icao or code in cand_order:
                continue
            d_nm = haversine_nm(cur_lat, cur_lon, float(apt["lat"]), float(apt["lon"]))
            if d_nm <= 450.0 and float(apt.get("longest_rwy_m", 0)) >= min_rwy_m:
                nearby.append((d_nm, code))
        nearby.sort(key=lambda x: x[0])
        for _, code in nearby[:3]:
            _add_cand(code)

        # Build quick weather lookup by ICAO from wx_data (including dest1!)
        wx_by_icao: Dict[str, Dict[str, Any]] = {}
        for role_k in ("dep", "dest", "altn", "altn2", "to_altn", "dest1"):
            w = (wx or {}).get(role_k)
            if isinstance(w, dict) and w.get("icao"):
                wx_by_icao[str(w["icao"]).upper()] = w

        notam_by_apt: Dict[str, Dict[str, Any]] = (notam.get("by_airport") or {}) if isinstance(notam, dict) else {}

        evaluated: List[Dict[str, Any]] = []
        for code in cand_order:
            apt = airports.get(code)
            if not apt:
                evaluated.append(
                    {
                        "icao": code,
                        "name": "UNKNOWN",
                        "feasible": False,
                        "wx_verified": False,
                        "wx_unverified": True,
                        "score": -100,
                        "disqualify_reason": "机场代码不在运行数据库中",
                    }
                )
                continue

            gc_nm = haversine_nm(cur_lat, cur_lon, float(apt["lat"]), float(apt["lon"]))
            div_nm = round(gc_nm * 1.06, 1)
            div_hr = div_nm / div_gs
            div_min = round(div_hr * 60.0)
            # Approach/descent phase factor 1.08 + go-around fuel + final reserve
            div_trip_kg = round(div_hr * div_burn_kgh * 1.08)
            required_fuel_kg = round(div_trip_kg + go_around_kg + final_reserve_kg)
            pred_ldg_efob_kg = round(actual_fob_kg - div_trip_kg)
            fuel_ok = actual_fob_kg >= required_fuel_kg

            # Real predicted landing weight (ZFW + remaining FOB at alternate touchdown) & overweight flag
            est_ldg_mass_kg = round(est_zfw_kg + max(0.0, float(pred_ldg_efob_kg)))
            overweight_landing = est_ldg_mass_kg > struct_mlw_kg

            # Runway length & ICAO Annex 14 ACR/PCR pavement check
            rwy_m = float(apt.get("longest_rwy_m", 0))
            ntm_apt = notam_by_apt.get(code) or {}
            eff_lda = float(ntm_apt.get("lda_override_m") or rwy_m)
            eff_min_rwy = min_rwy_m * (1.15 if overweight_landing else 1.0)
            rwy_ok = eff_lda >= eff_min_rwy
            rwy_closed = bool(ntm_apt.get("runway_closed", False))
            ils_us = bool(ntm_apt.get("ils_unserviceable", ntm_apt.get("ils_us", False)))

            survey = get_airport_runway_survey(code, float(apt.get("elev_ft", 0.0)), eff_lda)
            pcr_eval = evaluate_acr_pcr_compatibility(
                aircraft_code=ac_code,
                oew_kg=oew_kg,
                struct_mtow_kg=struct_mtow_kg,
                actual_mass_kg=est_ldg_mass_kg,
                pcr_info=survey["pcr"],
            )
            pavement_ok = bool(pcr_eval["pavement_ok"])

            # Weather check (if airport weather exists in wx_data)
            w = wx_by_icao.get(code)
            wx_verified = bool(w and w.get("is_valid"))
            wx_unverified = not wx_verified
            wx_ok = True
            wx_summary = "未核实实况气象(WX_UNVERIFIED)"
            wx_penalty = 24  # Verified live/METAR alternates strictly preferred in routine diversions
            if w:
                if not w.get("is_valid"):
                    wx_ok = False
                    wx_summary = f"气象报文无效({w.get('data_status', 'INVALID')})"
                    wx_penalty = 50
                else:
                    vis_m = int(w.get("lowest_rvr_m") or w.get("eta_vis_m") or w.get("vis_m") or 9999)
                    ceil_m = int(w.get("eta_ceiling_m") or w.get("ceiling_m") or 3000)
                    req_vis = 2400 if ils_us else 1600
                    req_ceil = 240 if ils_us else 180
                    wx_ok = (vis_m >= req_vis) and (ceil_m >= req_ceil)
                    wx_summary = f"{vis_m}m / {ceil_m}m" + (" [ILS U/S]" if ils_us else "")
                    wx_penalty = 0
                    if w.get("has_thunderstorm"):
                        wx_penalty += 35
                    if w.get("is_wet_runway"):
                        wx_penalty += 6
                    if not wx_ok:
                        wx_penalty += 55

            disqualifiers: List[str] = []
            if rwy_closed:
                disqualifiers.append("NOTAM 跑道/机场关闭")
            if not fuel_ok:
                disqualifiers.append(f"油量不足(缺 {round(required_fuel_kg - actual_fob_kg)}kg)")
            if not rwy_ok:
                disqualifiers.append(f"跑道 {round(eff_lda)}m < 需用 {round(eff_min_rwy)}m")
            if not pavement_ok:
                disqualifiers.append(f"ACR {pcr_eval['aircraft_acr']} > PCR {pcr_eval['runway_pcr']}")
            if w and not wx_ok:
                disqualifiers.append(f"天气低于备降标准({wx_summary})")
            if em_mode == "NONE" and overweight_landing:
                disqualifiers.append(f"预计超重着陆 {est_ldg_mass_kg}kg > MLW {round(struct_mlw_kg)}kg")

            feasible = len(disqualifiers) == 0

            # Composite score (0..100): favors shorter time/distance, higher fuel margin, verified good weather, CAT II
            dist_penalty = min(40.0, div_nm / 15.0)
            margin_bonus = min(12.0, max(-20.0, (actual_fob_kg - required_fuel_kg) / 400.0))
            cat2_bonus = 5.0 if (apt.get("has_cat2") and not ils_us) else 0.0
            planned_bonus = 6.0 if code in (
                (task.get("altn") or {}).get("icao"),
                (task.get("altn2") or {}).get("icao"),
            ) else 0.0
            ow_penalty = 10.0 if overweight_landing else 0.0
            score = round(max(0.0, min(100.0, 90.0 - dist_penalty - wx_penalty - ow_penalty + margin_bonus + cat2_bonus + planned_bonus)))
            if not feasible:
                score = min(score, 25)

            evaluated.append(
                {
                    "icao": code,
                    "name": apt.get("name", code),
                    "dist_nm": div_nm,
                    "ete_min": div_min,
                    "divert_trip_kg": div_trip_kg,
                    "required_fuel_kg": required_fuel_kg,
                    "pred_ldg_efob_kg": pred_ldg_efob_kg,
                    "est_ldg_mass_kg": est_ldg_mass_kg,
                    "overweight_landing": overweight_landing,
                    "runway_m": round(eff_lda),
                    "pcr_code": survey["pcr"]["code"],
                    "pavement_ok": pavement_ok,
                    "ils_us": ils_us,
                    "wx_verified": wx_verified,
                    "wx_unverified": wx_unverified,
                    "wx_summary": wx_summary,
                    "feasible": feasible,
                    "score": score,
                    "disqualify_reason": "；".join(disqualifiers) if disqualifiers else None,
                }
            )

        # In routine diversion (em_mode == NONE), verified-weather feasible alternates strictly outrank unverified ones!
        if em_mode == "NONE":
            evaluated.sort(
                key=lambda x: (
                    0 if x["feasible"] else 1,
                    0 if x.get("wx_verified") else 1,
                    -x["score"],
                    x.get("dist_nm", 9999),
                )
            )
        else:
            # In time-critical emergencies (MEDICAL / OEI / DEPRESS), prioritize feasibility -> shortest distance -> score
            evaluated.sort(key=lambda x: (0 if x["feasible"] else 1, x.get("dist_nm", 9999), -x["score"]))
        feasible_list = [c for c in evaluated if c["feasible"]]

        # Determine diversion trigger (100% consistent with FlightWatch!)
        triggers: List[str] = []
        if em_mode != "NONE":
            triggers.append(f"特情模式触发 ({em_mode})")
        if watch.get("dest_weather_bad"):
            triggers.append(str(watch.get("dest_status_note", "目的地不可用")))
        if watch.get("fuel_state") == "MAYDAY_FUEL":
            triggers.append(f"MAYDAY FUEL (预计落地剩油 {watch['est_landing_fuel_kg']}kg < 储备 {watch['final_reserve_kg']}kg)")
        elif watch.get("fuel_state") == "MINIMUM_FUEL":
            triggers.append(f"MINIMUM FUEL (预计落地剩油 {watch['est_landing_fuel_kg']}kg < 备降+储备 {watch['min_fuel_line_kg']}kg)")
        if watch.get("redispatch_action") == "RECLEAR_DEST1":
            triggers.append("二次放行决策点未满足 DEST2 重放行条件，需改航 DEST1")

        recommended: Optional[Dict[str, Any]] = None
        if triggers:
            if feasible_list:
                recommended = feasible_list[0]
                action = "DIVERT"
                directive = (
                    f"建议立即改航 {recommended['icao']} ({recommended['dist_nm']}NM / {recommended['ete_min']}min，"
                    f"预计落地剩油 {recommended['pred_ldg_efob_kg']}kg，评分 {recommended['score']})"
                )
            else:
                action = "MAYDAY_NEAREST_SUITABLE"
                nearest_any = min(evaluated, key=lambda x: x.get("dist_nm", 9999)) if evaluated else None
                recommended = nearest_any
                directive = (
                    f"无满足全部合规裕度的备降场！宣布 MAYDAY 并就近迫降 "
                    f"{nearest_any['icao'] if nearest_any else dep_icao} ({nearest_any['dist_nm'] if nearest_any else 0}NM)"
                )
        else:
            action = "CONTINUE"
            recommended = feasible_list[0] if feasible_list else None
            directive = (
                f"燃油与目的地天气均在标准内，继续飞往 {dest_icao}（最优待命备降场: "
                f"{recommended['icao'] if recommended else 'NONE'}）"
            )

        divert_obj: Dict[str, Any] = {
            "flight_no": watch["flight_no"],
            "action": action,
            "directive": directive,
            "emergency_mode": em_mode,
            "triggers": triggers,
            "recommended_icao": recommended["icao"] if recommended else None,
            "recommended": recommended,
            "feasible_count": len(feasible_list),
            "total_evaluated": len(evaluated),
            "alternates": evaluated[:10],
        }

        return {
            "divert_plan": divert_obj,
            "_kpi": [
                {"k": "ACTION", "v": "MAYDAY" if action == "MAYDAY_NEAREST_SUITABLE" else action},
                {"k": "BEST ALTN", "v": recommended["icao"] if recommended else "NONE"},
                {"k": "FEASIBLE", "v": f"{len(feasible_list)} / {len(evaluated)}"},
                {"k": "MODE", "v": em_mode},
            ],
            "_ui": divert_obj,
            "_summary": f"[{action}] {directive}",
        }

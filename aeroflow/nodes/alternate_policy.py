"""AlternatePolicyNode — CCAR-121.617 Takeoff Alternate + CCAR-121.621/625 Single/Dual Alternate + TAF ETA±1h Evaluator."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.geodesy import haversine_nm


def _count_distinct_physical_runways(apt: Dict[str, Any]) -> int:
    """Count distinct physical runway pairs (opposite ends e.g. 18L/36R count as 1 physical runway)."""
    rwys = apt.get("runways") or []
    if not rwys:
        return max(1, int(apt.get("precision_runways") or 1))
    pairs = set()
    for r in rwys:
        ident = str(r.get("ident") or "")
        if "/" in ident:
            parts = tuple(sorted(p.strip().upper() for p in ident.split("/") if p.strip()))
            pairs.add(parts)
        elif r.get("le_ident") or r.get("he_ident"):
            parts = tuple(sorted(str(x).strip().upper() for x in (r.get("le_ident"), r.get("he_ident")) if x))
            if parts:
                pairs.add(parts)
    return max(1, len(pairs))


def _evaluate_alternate_station(
    apt: Dict[str, Any],
    wx_station: Optional[Dict[str, Any]],
    notam_entry: Dict[str, Any],
) -> Dict[str, Any]:
    ils_out = bool(notam_entry.get("ils_unserviceable", False))
    rwy_closed = bool(notam_entry.get("runway_closed", False))
    # OpsSpecs C055: Dual-facility alternate credit requires >=2 independent facilities on >=2 DISTINCT physical runways!
    phys_rwys = _count_distinct_physical_runways(apt)
    closed_ends = {str(x).upper() for x in (notam_entry.get("closed_runways") or [])}
    open_phys_rwys = max(0, phys_rwys - (len(closed_ends) + 1) // 2) if closed_ends else phys_rwys
    eff_rwy_sets = max(1, min(int(apt.get("precision_runways", 1)), open_phys_rwys) - (1 if ils_out else 0))
    base_ceil = int(apt["landing_min_ceiling_m"]) + (60 if ils_out else 0)
    base_vis = int(apt["landing_min_vis_m"]) + (800 if ils_out else 0)

    if eff_rwy_sets >= 2 and open_phys_rwys >= 2 and not ils_out:
        min_ceil = base_ceil + 60
        min_vis = base_vis + 800
        rule_code = "2-FACILITY (+60m/+800m)"
    else:
        min_ceil = base_ceil + 120
        min_vis = base_vis + 1600
        rule_code = "1-FACILITY (+120m/+1600m)"

    if wx_station is None:
        return {
            "icao": apt["icao"],
            "present": True,
            "wx_status": "MISSING",
            "wx_valid": False,
            "runway_closed": rwy_closed,
            "ils_degraded": ils_out,
            "rule_code": rule_code,
            "min_ceiling_m": min_ceil,
            "min_vis_m": min_vis,
            "actual_ceiling_m": 0,
            "actual_vis_m": 0,
            "weather_ok": False,
            "legal": False,
            "reason": f"{apt['icao']} 缺少有效气象报文",
        }

    wx_valid = bool(wx_station.get("is_valid", False))
    # Use conservative worst-case of METAR & TAF ETA±1h window
    actual_ceil = int(wx_station.get("eta_ceiling_m", wx_station["ceiling_m"]))
    actual_vis = int(wx_station.get("eta_vis_m", wx_station["vis_m"]))
    weather_ok = wx_valid and (actual_ceil >= min_ceil) and (actual_vis >= min_vis)
    legal = weather_ok and not rwy_closed

    reasons = []
    if rwy_closed:
        reasons.append("NOTAM跑道关闭")
    if not wx_valid:
        reasons.append(f"气象{wx_station['data_status']}")
    elif not weather_ok:
        reasons.append(f"ETA±1h最劣{actual_ceil}m/{actual_vis}m < 标准{min_ceil}m/{min_vis}m")

    return {
        "icao": apt["icao"],
        "present": True,
        "wx_status": wx_station["data_status"],
        "wx_valid": wx_valid,
        "runway_closed": rwy_closed,
        "ils_degraded": ils_out,
        "rule_code": rule_code,
        "min_ceiling_m": min_ceil,
        "min_vis_m": min_vis,
        "actual_ceiling_m": actual_ceil,
        "actual_vis_m": actual_vis,
        "weather_ok": weather_ok,
        "legal": legal,
        "reason": "; ".join(reasons) if reasons else "LEGAL",
    }


class AlternatePolicyNode(DispatchNode):
    NODE_TYPE = "AlternatePolicy"
    TITLE = "起飞与双备降政策"
    SUBTITLE = "CCAR-121.617 / 621 / 625"
    CATEGORY = "Navigation & Policy"
    STANDARD_REF = "CCAR-121.617 / 121.621 / 121.625 / 121.659"
    DESCRIPTION = "综合 METAR 与 TAF(ETA±1h TEMPO/BECMG/PROB) 最劣天气，执行 CCAR-121.617 起飞备降场门禁及 CCAR-121.621 单/双目的地备降硬门禁，自动指定最远控制备降场。"
    SPEC_NOTES = [
        "CCAR-121.617 起飞备降：若起飞机场低于着陆标准（无法立即返航着陆），强制核验 1 小时单发静风航程内有效起飞备降场及可用跑道长度。",
        "TAF 窗口融合：目的地及备降场按 STD+EET 的 ETA±1h 内 METAR 与 TAF 最劣云高/能见度判定，且双套进近设施须位于两条独立物理跑道。",
        "B044 二次放行初始场 DEST_1 缺报时强制 Fail-Closed 禁降不可预期油。",
    ]

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型", "optional": True},
    ]
    OUTPUTS = [{"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"}]
    PARAMS = [
        {"name": "company_always_altn", "label": "公司规范：至少指定 1 个备降场", "type": "boolean", "default": True},
        {"name": "force_two_alternates", "label": "运行政策：强制启用双备降门禁", "type": "boolean", "default": False},
        {"name": "high_minima_pic", "label": "高标准机长（着陆标准 +30m/+800m）", "type": "boolean", "default": False},
        {"name": "dep_takeoff_min_vis_m", "label": "起飞最低标准 RVR/VIS (CCAR-121.617 LVTO)", "type": "number", "default": 400, "min": 125, "max": 1600, "step": 50, "unit": "m"},
    ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        from aeroflow.rules.opsspecs import get_default_opsspecs_engine

        aid = str((context or {}).get("airline_id") or "DEFAULT")
        eng = get_default_opsspecs_engine()
        ops = eng.resolve(airline_id=aid)
        return {"opsspecs_sha": ops["ruleset_sha256"], "opsspecs_ver": ops.get("opsspecs_version", 1)}

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from aeroflow.rules.opsspecs import get_default_opsspecs_engine

        task = inputs["flight_task"]
        wx = inputs["wx_data"]
        notam = inputs.get("notam_data") or {"by_airport": {}}
        ac = inputs.get("aircraft") or {}
        by_apt = notam.get("by_airport", {})

        dep_apt = task["dep"]
        dest_apt = task["dest"]
        altn1_apt = task["altn"]
        altn2_apt = task.get("altn2")
        to_altn_apt = task.get("takeoff_altn")

        dep_wx = wx["dep"]
        dest_wx = wx["dest"]
        altn1_wx = wx.get("altn")
        altn2_wx = wx.get("altn2")
        to_altn_wx = wx.get("to_altn")

        airline_id = str((context or {}).get("airline_id") or "DEFAULT")
        ac_code = str(ac.get("code") or "B737-800")
        ac_reg = str(ac.get("registration") or "")
        ops_eng = get_default_opsspecs_engine()
        # v9.0 Fix: Query DEPARTURE airport OpsSpecs for departure LVTO, and DESTINATION for 1-2-3!
        dep_ops_bundle = ops_eng.resolve(
            airline_id=airline_id,
            aircraft_code=ac_code,
            aircraft_reg=ac_reg,
            airport_icao=str(dep_apt["icao"]),
        )
        dest_ops_bundle = ops_eng.resolve(
            airline_id=airline_id,
            aircraft_code=ac_code,
            aircraft_reg=ac_reg,
            airport_icao=str(dest_apt["icao"]),
        )
        dep_ops_rules = dep_ops_bundle["rules"]
        ops_rules = dest_ops_bundle["rules"]

        high_pic = bool(params.get("high_minima_pic", False))
        always_altn = bool(params.get("company_always_altn", True))
        force_dual = bool(params.get("force_two_alternates", False))
        param_lvto = int(params.get("dep_takeoff_min_vis_m") or 400)
        ops_lvto = int(dep_ops_rules.get("lvto_min_rvr_m", 400))
        dep_to_min_vis = max(param_lvto, ops_lvto)

        # 1a. CCAR-121.617 / OpsSpecs C056 Departure Takeoff Minima (LVTO HARD GATE)
        dep_notam = by_apt.get(dep_apt["icao"], {})
        dep_ils_out = bool(dep_notam.get("ils_unserviceable", False))
        dep_wx_valid = bool(dep_wx.get("is_valid", False))
        dep_eff_vis = int(dep_wx["lowest_rvr_m"]) if (dep_wx.get("lowest_rvr_m") is not None and dep_wx_valid) else int(dep_wx["vis_m"])
        dep_meets_takeoff = dep_wx_valid and (dep_eff_vis >= dep_to_min_vis)
        dep_takeoff_reason = (
            f"DEP {dep_apt['icao']} RVR/VIS {dep_eff_vis}m >= 起飞最低标准 {dep_to_min_vis}m (OpsSpecs {ops_lvto}m)"
            if dep_meets_takeoff
            else f"DEP {dep_apt['icao']} 实况 RVR/VIS {dep_eff_vis}m < 起飞最低标准 {dep_to_min_vis}m（低于 LVTO 起飞红线，禁止起飞）"
        )

        # 1b. CCAR-121.617 Takeoff Alternate Check (Departure below return landing minima)
        # Airframe-specific 1h still-air OEI cruise radius (2h for 3/4-engine aircraft)
        perf = ac.get("performance") or {}
        eff = ac.get("effective") or {}
        lim = ac.get("limits") or {}
        engines = int(lim.get("engines", 2))
        oei_tas_kt = float(perf.get("oei_tas_kt") or perf.get("cruise_tas_kt", 435.0) * 0.88)
        oei_radius_nm = round(oei_tas_kt * (2.0 if engines >= 3 else 1.0), 1)
        min_rwy_m = float(eff.get("min_runway_m", lim.get("min_runway_m", 2200)))

        dep_min_ceil = int(dep_apt["landing_min_ceiling_m"]) + (30 if high_pic else 0) + (60 if dep_ils_out else 0)
        dep_min_vis = int(dep_apt["landing_min_vis_m"]) + (800 if high_pic else 0) + (800 if dep_ils_out else 0)
        dep_meets_return_ldg = dep_wx_valid and (dep_wx["ceiling_m"] >= dep_min_ceil) and (dep_eff_vis >= dep_min_vis)
        takeoff_altn_required = not dep_meets_return_ldg

        to_altn_legal = True
        to_altn_dist_nm = 0.0
        to_altn_reason = "NOT REQUIRED (DEP >= Return Minima)"
        if takeoff_altn_required:
            if to_altn_apt is None:
                to_altn_legal = False
                to_altn_reason = f"起飞场 {dep_apt['icao']} 低于返航着陆标准 ({dep_min_ceil}m/{dep_min_vis}m)，但未指定起飞备降场 (T/O ALTN)"
            else:
                to_altn_dist_nm = round(haversine_nm(dep_apt["lat"], dep_apt["lon"], to_altn_apt["lat"], to_altn_apt["lon"]), 1)
                to_ntm = by_apt.get(to_altn_apt["icao"], {})
                to_eval = _evaluate_alternate_station(to_altn_apt, to_altn_wx, to_ntm)
                to_eff_lda = float(to_ntm.get("lda_override_m") or to_altn_apt.get("longest_rwy_m", 0))
                within_1hr_oei = to_altn_dist_nm <= oei_radius_nm
                rwy_len_ok = to_eff_lda >= min_rwy_m
                to_altn_legal = to_eval["legal"] and within_1hr_oei and rwy_len_ok
                if to_altn_legal:
                    to_altn_reason = (
                        f"T/O ALTN {to_altn_apt['icao']} LEGAL ({to_altn_dist_nm} NM <= {oei_radius_nm} NM 1h OEI, LDA {round(to_eff_lda)}m)"
                    )
                else:
                    errs = []
                    if not within_1hr_oei:
                        errs.append(f"距离 {to_altn_dist_nm}NM > 1h单发航程 {oei_radius_nm}NM")
                    if not rwy_len_ok:
                        errs.append(f"跑道 LDA {round(to_eff_lda)}m < 需用 {round(min_rwy_m)}m")
                    if not to_eval["legal"]:
                        errs.append(to_eval["reason"])
                    to_altn_reason = f"T/O ALTN {to_altn_apt['icao']} 违规: {'; '.join(errs)}"

        # 2. CCAR-121.619 / 121.623 Destination Minima & Single/Dual Alternate Check (OpsSpecs 1-2-3 thresholds)
        dest_notam = by_apt.get(dest_apt["icao"], {})
        dest_ils_out = bool(dest_notam.get("ils_unserviceable", False))
        dest_min_ceil = int(dest_apt["landing_min_ceiling_m"]) + (30 if high_pic else 0) + (60 if dest_ils_out else 0)
        dest_min_vis = int(dest_apt["landing_min_vis_m"]) + (800 if high_pic else 0) + (800 if dest_ils_out else 0)

        dest_wx_valid = bool(dest_wx.get("is_valid", False))
        dest_eff_ceil = int(dest_wx.get("eta_ceiling_m", dest_wx["ceiling_m"]))
        dest_eff_vis = int(dest_wx.get("eta_vis_m", dest_wx["vis_m"]))
        dest_body_ceil = int(dest_wx.get("eta_body_ceiling_m", dest_eff_ceil))
        dest_body_vis = int(dest_wx.get("eta_body_vis_m", dest_eff_vis))
        dest_eff_ts = bool(dest_wx.get("eta_has_ts", dest_wx["has_thunderstorm"]))

        dest_body_meets_landing = dest_wx_valid and (dest_body_ceil >= dest_min_ceil) and (dest_body_vis >= dest_min_vis)
        dest_meets_landing = dest_wx_valid and (dest_eff_ceil >= dest_min_ceil) and (dest_eff_vis >= dest_min_vis)
        dest_temp_meets_half = dest_wx_valid and (dest_eff_vis >= dest_min_vis * 0.5) and (dest_eff_ceil >= dest_min_ceil * 0.5)
        dest_conditional_temp = dest_body_meets_landing and (not dest_meets_landing) and dest_temp_meets_half
        dest_dispatch_legal = dest_body_meets_landing and (dest_meets_landing or dest_temp_meets_half)

        req_123_ceil_m = round(float(ops_rules.get("dest_123_ceiling_ft", 2000)) * 0.3048)
        req_123_vis_m = int(ops_rules.get("dest_123_vis_m", 5000))
        dest_phys_rwys = _count_distinct_physical_runways(dest_apt)
        exempt_123 = (
            dest_wx_valid
            and dest_phys_rwys >= 2
            and dest_eff_ceil >= max(600, req_123_ceil_m, dest_min_ceil + 450)
            and dest_eff_vis >= max(4800, req_123_vis_m, dest_min_vis + 3200)
            and not dest_eff_ts
            and not dest_ils_out
        )
        marginal_ts = dest_eff_ts and (dest_eff_vis < max(2400, dest_min_vis * 2) or dest_ils_out)
        two_alternates_required = bool(force_dual or (not dest_meets_landing) or marginal_ts)
        alternate_required = True if (two_alternates_required or always_altn or not exempt_123) else False

        # Evaluate optional B044 Redispatch DEST_1 weather/NOTAM suitability — FAIL-CLOSED if DEST_1 weather missing!
        dest1_apt = task.get("redispatch_dest1")
        dest1_wx_ok = True
        dest1_wx_reason = "N/A"
        if dest1_apt is not None:
            d1_icao = str(dest1_apt["icao"]).upper()
            d1_notam = by_apt.get(d1_icao, {})
            d1_wx = wx.get("dest1") or (wx.get("altn") if str(altn1_apt["icao"]).upper() == d1_icao else None)
            if d1_notam.get("runway_closed"):
                dest1_wx_ok = False
                dest1_wx_reason = f"DEST1 {d1_icao} 跑道关闭"
            elif d1_wx is not None:
                d1_eval = _evaluate_alternate_station(dest1_apt, d1_wx, d1_notam)
                dest1_wx_ok = bool(d1_eval["legal"])
                dest1_wx_reason = d1_eval["reason"]
            else:
                dest1_wx_ok = False
                dest1_wx_reason = f"DEST1 {d1_icao} 缺少有效 METAR/TAF 气象报文（Fail-Closed 禁止启用 B044 二次放行减油）"

        altn1_eval = _evaluate_alternate_station(altn1_apt, altn1_wx, by_apt.get(altn1_apt["icao"], {}))
        if altn2_apt is not None:
            altn2_eval = _evaluate_alternate_station(altn2_apt, altn2_wx, by_apt.get(altn2_apt["icao"], {}))
        else:
            altn2_eval = {
                "icao": "NONE",
                "present": False,
                "wx_status": "MISSING",
                "wx_valid": False,
                "runway_closed": False,
                "ils_degraded": False,
                "rule_code": "-",
                "min_ceiling_m": 0,
                "min_vis_m": 0,
                "actual_ceiling_m": 0,
                "actual_vis_m": 0,
                "weather_ok": False,
                "legal": False,
                "reason": "未指定第二备降机场 (ALTN 2)",
            }

        governing_slot = "NONE"
        governing_icao = "NONE"
        if alternate_required:
            d1 = haversine_nm(dest_apt["lat"], dest_apt["lon"], altn1_apt["lat"], altn1_apt["lon"])
            governing_slot = "ALTN1"
            governing_icao = altn1_apt["icao"]
            if two_alternates_required and altn2_apt is not None:
                d2 = haversine_nm(dest_apt["lat"], dest_apt["lon"], altn2_apt["lat"], altn2_apt["lon"])
                if d2 > d1:
                    governing_slot = "ALTN2"
                    governing_icao = altn2_apt["icao"]

        if not alternate_required:
            policy_legal = True
            policy_reason = "EXEMPT (1-2-3)"
        elif two_alternates_required:
            policy_legal = altn1_eval["legal"] and altn2_eval["present"] and altn2_eval["legal"]
            if policy_legal:
                policy_reason = f"DUAL ALTN LEGAL ({altn1_eval['icao']} + {altn2_eval['icao']}, Fuel->{governing_icao})"
            else:
                issues = []
                if not altn1_eval["legal"]:
                    issues.append(f"ALTN1 {altn1_eval['icao']}: {altn1_eval['reason']}")
                if not altn2_eval["present"]:
                    issues.append("缺少第二备降场 ALTN2")
                elif not altn2_eval["legal"]:
                    issues.append(f"ALTN2 {altn2_eval['icao']}: {altn2_eval['reason']}")
                policy_reason = " ; ".join(issues)
        else:
            policy_legal = altn1_eval["legal"]
            policy_reason = f"SINGLE ALTN LEGAL ({altn1_eval['icao']})" if policy_legal else f"ALTN1 {altn1_eval['icao']}: {altn1_eval['reason']}"

        policy = {
            "dest_icao": dest_apt["icao"],
            "altn_icao": altn1_apt["icao"],
            "altn2_icao": altn2_apt["icao"] if altn2_apt else None,
            "takeoff_altn_icao": to_altn_apt["icao"] if to_altn_apt else None,
            "dep_takeoff_min_vis_m": dep_to_min_vis,
            "dep_eff_vis_m": dep_eff_vis,
            "dep_meets_takeoff": dep_meets_takeoff,
            "dep_takeoff_reason": dep_takeoff_reason,
            "takeoff_altn_required": takeoff_altn_required,
            "takeoff_altn_legal": to_altn_legal,
            "takeoff_altn_dist_nm": to_altn_dist_nm,
            "takeoff_altn_reason": to_altn_reason,
            "dest_ils_degraded": dest_ils_out,
            "altn_ils_degraded": altn1_eval["ils_degraded"] or altn2_eval["ils_degraded"],
            "dest_min_ceiling_m": dest_min_ceil,
            "dest_min_vis_m": dest_min_vis,
            "dest_body_ceiling_m": dest_body_ceil,
            "dest_body_vis_m": dest_body_vis,
            "dest_eff_ceiling_m": dest_eff_ceil,
            "dest_eff_vis_m": dest_eff_vis,
            "dest_taf_evaluated": bool(dest_wx.get("taf_eval", {}).get("valid_for_eta")),
            "dest_body_meets_landing": dest_body_meets_landing,
            "dest_meets_landing": dest_meets_landing,
            "dest_conditional_temp": dest_conditional_temp,
            "dest_dispatch_legal": dest_dispatch_legal,
            "exempt_123": exempt_123,
            "alternate_required": alternate_required,
            "two_alternates_required": two_alternates_required,
            "altn1": altn1_eval,
            "altn2": altn2_eval,
            "governing_altn_slot": governing_slot,
            "governing_altn_icao": governing_icao,
            "rule_code": altn1_eval["rule_code"],
            "altn_min_ceiling_m": altn1_eval["min_ceiling_m"],
            "altn_min_vis_m": altn1_eval["min_vis_m"],
            "altn_actual_ceiling_m": altn1_eval["actual_ceiling_m"],
            "altn_actual_vis_m": altn1_eval["actual_vis_m"],
            "altn_weather_ok": altn1_eval["weather_ok"],
            "oei_1hr_radius_nm": oei_radius_nm,
            "dest1_wx_ok": dest1_wx_ok,
            "dest1_wx_reason": dest1_wx_reason,
            "policy_legal": policy_legal,
            "policy_reason": policy_reason,
        }

        all_legal = policy_legal and to_altn_legal and dep_meets_takeoff and dest_dispatch_legal
        return {
            "altn_policy": policy,
            "_kpi": [
                {"k": "DEST ALTN", "v": "2x ALTN" if two_alternates_required else ("1x ALTN" if alternate_required else "EXEMPT")},
                {"k": "FUEL ALTN", "v": governing_icao},
                {"k": "DEP LVTO", "v": "OK" if dep_meets_takeoff else "FAIL"},
                {"k": "GATE", "v": "LEGAL" if all_legal else "FAIL"},
            ],
            "_summary": f"{policy_reason}" + (f" | {to_altn_reason}" if takeoff_altn_required else ""),
        }

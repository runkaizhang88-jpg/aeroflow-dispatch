"""ReleaseGateNode — Deterministic 9-point CCAR-121 / MEL / NOTAM / Wind compliance matrix."""

from __future__ import annotations

from typing import Any, Dict, List

from aeroflow.engine.types import DispatchNode


class ReleaseGateNode(DispatchNode):
    NODE_TYPE = "ReleaseGate"
    TITLE = "放行合规门禁"
    SUBTITLE = "Regulatory Release Gate"
    CATEGORY = "Release & Analysis"
    STANDARD_REF = "CCAR-121 Subpart U / Joint Dispatch Authority"
    DESCRIPTION = "汇总航路、机型 MEL、气象风矢量、NOTAM 限制、备降标准、燃油容积与载重包线，执行 9 项确定性放行门禁审定（GO / CAUTION / NO-GO）。"
    SPEC_NOTES = [
        "硬性拦截（FAIL -> NO-GO）：超 MEL 限高、跑道关闭/长度不足、超侧风/顺风极限、MEL 与湿跑道/结冰/雷暴冲突、备降场不达标、超油箱/超限重/重心越界。",
        "有条件放行（WARN -> CAUTION）：存在激活 MEL 条目、目的地低于着陆标准需双备降、或 NOTAM 进近降级。",
    ]
    WIDGET = "compliance_matrix"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
        {"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"},
        {"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
        {"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"},
    ]
    OUTPUTS = [{"name": "compliance", "type": "COMPLIANCE", "label": "放行审定"}]
    PARAMS = [
        {"name": "dispatcher_id", "label": "签派席位 / 执照编号", "type": "string", "default": "OCC-DSP-0104"},
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        wx = inputs["wx_data"]
        notam = inputs.get("notam_data") or {"by_airport": {}}
        route = inputs["route_nav"]
        altn = inputs["altn_policy"]
        fuel = inputs["fuel_plan"]
        wb = inputs["loadsheet"]
        eff = ac["effective"]
        by_apt = notam.get("by_airport", {})

        checks: List[Dict[str, str]] = []

        # 1. Cruise ceiling vs MEL
        if route["fl_exceeds_mel"]:
            checks.append({
                "code": "FL-LIM", "clause": "CCAR-121.627", "status": "FAIL",
                "title": "巡航高度超 MEL 限制",
                "detail": f"计划 FL{route['planned_fl']} 超出有效限高 FL{eff['max_cruise_fl']}。",
            })
        else:
            checks.append({
                "code": "FL-LIM", "clause": "CCAR-121.627", "status": "PASS",
                "title": "巡航高度层合规",
                "detail": f"计划 FL{route['planned_fl']} <= 有效最高巡航层 FL{eff['max_cruise_fl']}。",
            })

        # 2. NOTAM Runway availability & LDA length
        dep_n = by_apt.get(task["dep"]["icao"], {})
        dest_n = by_apt.get(task["dest"]["icao"], {})
        dep_rwy_len = dep_n.get("lda_override_m") or task["dep"]["longest_rwy_m"]
        dest_rwy_len = dest_n.get("lda_override_m") or task["dest"]["longest_rwy_m"]
        if dep_n.get("runway_closed") or dest_n.get("runway_closed"):
            checks.append({
                "code": "NTM-RWY", "clause": "CCAR-121.189 / NOTAM", "status": "FAIL",
                "title": "NOTAM 跑道关闭拦截",
                "detail": "起飞或目的地机场存在主跑道关闭 NOTAM，禁止放行。",
            })
        elif dep_rwy_len < eff["min_runway_m"] or dest_rwy_len < eff["min_runway_m"]:
            checks.append({
                "code": "NTM-LDA", "clause": "CCAR-121.189 / MEL", "status": "FAIL",
                "title": "可用跑道长度不足",
                "detail": f"DEP {dep_rwy_len}m / DEST {dest_rwy_len}m 低于构型最小要求 {eff['min_runway_m']}m。",
            })
        elif altn["dest_ils_degraded"] or altn["altn_ils_degraded"]:
            checks.append({
                "code": "NTM-ILS", "clause": "NOTAM / OpsSpecs", "status": "WARN",
                "title": "NOTAM 进近设施降级",
                "detail": "检测到 ILS U/S 通告，已自动提升着陆/备降最低天气标准。",
            })
        else:
            checks.append({
                "code": "NTM-OPS", "clause": "ICAO Annex 15", "status": "PASS",
                "title": "NOTAM 跑道与导航设施",
                "detail": f"起降跑道可用（DEP {dep_rwy_len}m / DEST {dest_rwy_len}m），无阻断通告。",
            })

        # 3. Surface Crosswind & Tailwind limits
        wind_fails: List[str] = []
        for role_key, label in (("dep", task["dep"]["icao"]), ("dest", task["dest"]["icao"])):
            w = wx[role_key]
            wc = w["wind_components"]
            xw_lim = eff["max_crosswind_wet_kt"] if w["is_wet_runway"] else eff["max_crosswind_dry_kt"]
            if wc["peak_crosswind_kt"] > xw_lim:
                wind_fails.append(f"{label} 侧风 {wc['peak_crosswind_kt']}kt > 限值 {xw_lim:.0f}kt")
            if wc["tailwind_kt"] > eff["max_tailwind_kt"]:
                wind_fails.append(f"{label} 顺风 {wc['tailwind_kt']}kt > 限值 {eff['max_tailwind_kt']:.0f}kt")
        if wind_fails:
            checks.append({
                "code": "WND-LIM", "clause": "AFM Wind Envelope", "status": "FAIL",
                "title": "跑道风分量超限",
                "detail": "；".join(wind_fails),
            })
        else:
            dxw = wx["dest"]["wind_components"]["peak_crosswind_kt"]
            checks.append({
                "code": "WND-LIM", "clause": "AFM Wind Envelope", "status": "PASS",
                "title": "跑道侧风/顺风包线",
                "detail": f"目的地峰值侧风 {dxw:.1f}kt，在安全包线内。",
            })

        # 4. Destination weather minima
        if altn["dest_meets_landing"]:
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.619", "status": "PASS",
                "title": "目的地着陆天气标准",
                "detail": f"{task['dest']['icao']} {wx['dest']['ceiling_m']}m/{wx['dest']['vis_m']}m >= 标准 {altn['dest_min_ceiling_m']}m/{altn['dest_min_vis_m']}m。",
            })
        else:
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.619", "status": "WARN",
                "title": "目的地低于着陆标准",
                "detail": f"{task['dest']['icao']} 低于着陆标准（{altn['dest_min_ceiling_m']}m/{altn['dest_min_vis_m']}m），需双备降场策略。",
            })

        # 5. Alternate minima
        if not altn["alternate_required"]:
            checks.append({
                "code": "WX-ALTN", "clause": "CCAR-121.621", "status": "PASS",
                "title": "备降场 1-2-3 规则免选",
                "detail": "满足 ETA±1h 云高 >= 600m 且能见度 >= 4800m。",
            })
        elif altn["altn_weather_ok"]:
            checks.append({
                "code": "WX-ALTN", "clause": "CCAR-121.625", "status": "PASS",
                "title": "备降场最低天气标准",
                "detail": f"{task['altn']['icao']} 满足 {altn['rule_code']} 标准（>= {altn['altn_min_ceiling_m']}m/{altn['altn_min_vis_m']}m）。",
            })
        else:
            checks.append({
                "code": "WX-ALTN", "clause": "CCAR-121.625", "status": "FAIL",
                "title": "备降场天气低于标准",
                "detail": f"{task['altn']['icao']} 实际 {altn['altn_actual_ceiling_m']}m/{altn['altn_actual_vis_m']}m < 要求 {altn['altn_min_ceiling_m']}m/{altn['altn_min_vis_m']}m。",
            })

        # 6. MEL environmental conflicts
        any_wet = wx["dep"]["is_wet_runway"] or wx["dest"]["is_wet_runway"]
        any_ice = wx["dep"]["has_icing_risk"] or wx["dest"]["has_icing_risk"]
        any_ts = wx["dep"]["has_thunderstorm"] or wx["dest"]["has_thunderstorm"]
        if eff["forbid_wet_runway"] and any_wet:
            checks.append({
                "code": "MEL-WET", "clause": "CCAR-121.627 / MEL", "status": "FAIL",
                "title": "MEL 禁止湿/污染跑道冲突",
                "detail": "激活 MEL 要求干跑道运行，但报文存在降水天气（RA/TSRA/SN）。",
            })
        elif eff["forbid_icing"] and any_ice:
            checks.append({
                "code": "MEL-ICE", "clause": "CCAR-121.647 / MEL", "status": "FAIL",
                "title": "MEL 禁止结冰条件冲突",
                "detail": "激活 MEL 禁止进入已知/预报结冰区。",
            })
        elif eff["forbid_thunderstorm"] and any_ts:
            checks.append({
                "code": "MEL-TS", "clause": "CCAR-121.627 / MEL", "status": "FAIL",
                "title": "MEL 禁止雷暴对流冲突",
                "detail": "气象雷达失效 MEL 禁止在预报雷暴条件下放行。",
            })
        else:
            cnt = len(ac["active_mels"])
            checks.append({
                "code": "MEL-CFG", "clause": "CCAR-121.627", "status": "WARN" if cnt else "PASS",
                "title": "MEL 构型与环境兼容",
                "detail": f"激活 {cnt} 项 MEL 偏离，与环境无冲突，须纳入放行讲解。" if cnt else "全适航构型，无保留故障。",
            })

        # 7. Fuel tank limit
        if fuel["within_tank_limit"]:
            checks.append({
                "code": "FUEL-CAP", "clause": "CCAR-121.659", "status": "PASS",
                "title": "燃油容量校验",
                "detail": f"机载总油 {fuel['block_fuel_kg']}kg <= 油箱上限 {fuel['max_fuel_kg']}kg。",
            })
        else:
            checks.append({
                "code": "FUEL-CAP", "clause": "CCAR-121.659", "status": "FAIL",
                "title": "燃油超油箱容量",
                "detail": f"所需总油 {fuel['block_fuel_kg']}kg > 上限 {fuel['max_fuel_kg']}kg。",
            })

        # 8. Structural & Performance Weight limits
        if wb["zfw_ok"] and wb["tow_ok"] and wb["lw_ok"] and wb["seats_ok"]:
            checks.append({
                "code": "WB-MASS", "clause": "CCAR-121.693", "status": "PASS",
                "title": "结构与性能限重",
                "detail": f"TOW {wb['tow_kg']}/{wb['effective_mtow_kg']}kg · LW {wb['lw_kg']}/{wb['effective_mlw_kg']}kg · 余量 {wb['underload_kg']:+d}kg。",
            })
        else:
            errs = []
            if not wb["seats_ok"]:
                errs.append(f"PAX {wb['total_pax']}>{wb['max_seats']}")
            if not wb["zfw_ok"]:
                errs.append(f"ZFW+{wb['zfw_kg'] - wb['mzfw_kg']}kg")
            if not wb["tow_ok"]:
                errs.append(f"TOW+{wb['tow_kg'] - wb['effective_mtow_kg']}kg")
            if not wb["lw_ok"]:
                errs.append(f"LW+{wb['lw_kg'] - wb['effective_mlw_kg']}kg")
            checks.append({
                "code": "WB-MASS", "clause": "CCAR-121.693", "status": "FAIL",
                "title": "超出允许限重",
                "detail": " / ".join(errs),
            })

        # 9. CG Envelope
        if wb["cg_ok"]:
            checks.append({
                "code": "WB-CG", "clause": "CCAR-121.693", "status": "PASS",
                "title": "重心包线 (%MAC)",
                "detail": f"ZFW {wb['zfw_mac']}% / TOW {wb['tow_mac']}% / LW {wb['lw_mac']}% 全部合规。",
            })
        else:
            checks.append({
                "code": "WB-CG", "clause": "CCAR-121.693", "status": "FAIL",
                "title": "重心越出安全包线",
                "detail": f"ZFW {wb['zfw_mac']}% / TOW {wb['tow_mac']}% / LW {wb['lw_mac']}% 越界，需重新配平。",
            })

        fails = sum(1 for c in checks if c["status"] == "FAIL")
        warns = sum(1 for c in checks if c["status"] == "WARN")
        passes = sum(1 for c in checks if c["status"] == "PASS")
        if fails > 0:
            decision = "NO-GO"
            verdict = f"REJECTED · NO-GO ({fails} FAIL)"
        elif warns > 0:
            decision = "CAUTION"
            verdict = f"CONDITIONAL · CAUTION ({warns} WARN)"
        else:
            decision = "GO"
            verdict = "APPROVED · GO (ALL CLEAR)"

        payload = {
            "decision": decision,
            "verdict": verdict,
            "dispatcher_id": str(params.get("dispatcher_id") or "OCC-DSP-01"),
            "pass_count": passes,
            "warn_count": warns,
            "fail_count": fails,
            "checks": checks,
        }

        return {
            "compliance": payload,
            "_kpi": [
                {"k": "STATUS", "v": decision},
                {"k": "PASS", "v": str(passes)},
                {"k": "WARN", "v": str(warns)},
                {"k": "FAIL", "v": str(fails)},
            ],
            "_ui": payload,
            "_summary": verdict,
        }

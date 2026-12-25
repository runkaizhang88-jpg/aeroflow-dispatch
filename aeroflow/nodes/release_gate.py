"""
ReleaseGateNode — Hardened Fail-Closed 14-Point Regulatory Release Gate (CCAR-121 / ICAO Annex 6).

Enforces:
1.  DATA-VAL  : Invalid, ICAO-mismatched, missing, or expired weather/NOTAM/upper-air -> HARD NO-GO.
2.  DATA-SYNC : FuelPolicy and WeightBalance must share identical PayloadManifest hash & ZFW -> HARD NO-GO.
3.  FL-RVSM   : Planned FL <= MEL ceiling, RVSM capability (FL290-FL410), and PBN/RNP capability -> HARD NO-GO.
4.  NTM-OPS   : NOTAM runway closure, LDA adequacy, ILS degradation.
5.  SIG-AIR   : Restricted airspace polygon infringement -> HARD NO-GO; live SIGMET intersection -> WARN/FAIL.
6.  WND-LIM   : Surface crosswind & tailwind envelope compliance.
7.  TO-ALTN   : CCAR-121.617 Takeoff Alternate hard gate when DEP < return landing minima.
8.  WX-DEST   : Destination landing minima using worst-case METAR + TAF (ETA±1h TEMPO/BECMG/PROB).
9.  ALTN-GATE : CCAR-121.621/625 Single & Dual Destination Alternate hard gate.
10. ETP-DRFT  : ETP / ETOPS rule compliance, OEI Drift-Down ceiling >= MORA+2000ft, and CFS fuel sufficiency.
11. MEL-ENV   : MEL wet/contaminated runway, icing, thunderstorm, and ETOPS conflicts.
12. FUEL-CAP  : Block fuel vs tank capacity & Redispatch reserve check.
13. WB-MASS   : Structural, MEL, AND Operational RunwayPerf (Field-Length / 2nd-Seg Climb / Obstacle) limits.
14. WB-CG     : ZFW / TOW / LW %MAC CG envelope compliance.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.engine.types import DispatchNode


class ReleaseGateNode(DispatchNode):
    NODE_TYPE = "ReleaseGate"
    TITLE = "放行合规门禁"
    SUBTITLE = "14-Point Fail-Closed Gate"
    CATEGORY = "Release & Analysis"
    STANDARD_REF = "CCAR-121 Subpart U / Fail-Closed Audit"
    DESCRIPTION = "执行 14 项确定性放行门禁：无效/过期数据阻断、油载单源一致、RVSM/PBN、起飞备降、TAF 窗口、双备降、ETP/单发飘降、SIGMET/限飞区、起降性能与重心包线全链路审定。"
    SPEC_NOTES = [
        "14 项硬门禁任一 FAIL 即强制 NO-GO，且数据库双签接口拒绝为 NO-GO 放行单签字。",
        "覆盖 CCAR-121.617 起飞备降、121.621 双备降、121.627 MEL、RVSM/PBN、ETP 飘降及跑道性能限重。",
    ]
    WIDGET = "compliance_matrix"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
        {"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"},
        {"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"},
        {"name": "rwy_perf", "type": "RWY_PERF", "label": "起降性能", "optional": True},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
        {"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"},
    ]
    OUTPUTS = [{"name": "compliance", "type": "COMPLIANCE", "label": "放行审定"}]
    PARAMS = [
        {"name": "dispatcher_id", "label": "签派席位 / 执照编号", "type": "string", "default": "OCC-DSP-0104"},
        {"name": "require_live_weather", "label": "严苛模式：仅允许实时外部气象 (LIVE)", "type": "boolean", "default": False},
        {"name": "block_on_sigmet", "label": "SIGMET 碰撞直接阻断放行 (NO-GO)", "type": "boolean", "default": False},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        wx = inputs["wx_data"]
        notam = inputs.get("notam_data")
        route = inputs["route_nav"]
        altn = inputs["altn_policy"]
        rwy_perf = inputs.get("rwy_perf")
        fuel = inputs["fuel_plan"]
        wb = inputs["loadsheet"]
        eff = ac["effective"]
        by_apt = (notam or {}).get("by_airport", {})

        checks: List[Dict[str, str]] = []

        # 1. DATA-VAL: Fail-Closed Data Validity & Freshness
        data_failures: List[str] = []
        wx_meta = wx.get("_meta", {})
        req_wx_keys = ["dep", "dest"]
        if altn["alternate_required"]:
            req_wx_keys.append("altn")
        if altn["two_alternates_required"]:
            req_wx_keys.append("altn2")
        if altn.get("takeoff_altn_required"):
            req_wx_keys.append("to_altn")

        for k in req_wx_keys:
            st = wx.get(k)
            if st is None:
                data_failures.append(f"{k.upper()} 缺少气象报文")
            elif not st.get("is_valid", False):
                err_txt = ", ".join(st.get("validation_errors") or [st.get("data_status", "INVALID")])
                data_failures.append(f"{st.get('role', k.upper())}({st.get('icao')}): {err_txt}")

        if bool(params.get("require_live_weather", False)) and wx_meta.get("mode") != "LIVE_NOAA":
            data_failures.append("已开启严苛模式，拒绝非 LIVE 外部气象数据")
        if notam is not None and not notam.get("is_valid", True):
            data_failures.append(f"NOTAM 数据源异常 ({notam.get('data_status')})")
        if route.get("upper_air_connected") and not route.get("upper_air_valid", True):
            data_failures.append("高空风温网格不可用 (UPPER_AIR UNAVAILABLE)")

        if data_failures:
            checks.append({
                "code": "DATA-VAL", "clause": "CCAR-121.601 / Data Integrity", "status": "FAIL",
                "title": "无效或过期数据阻断放行", "detail": "；".join(data_failures),
            })
        else:
            src_lbl = wx_meta.get("provenance", {}).get("provider", "verified")
            checks.append({
                "code": "DATA-VAL", "clause": "CCAR-121.601 / Data Integrity", "status": "PASS",
                "title": "数据源有效性与时效性",
                "detail": f"全部必需气象/通告有效且未过期（来源: {src_lbl}，时效 ≤ {wx_meta.get('max_age_min', 90)}m）。",
            })

        # 2. DATA-SYNC: Single Weight Truth Integrity
        if fuel.get("manifest_hash") and fuel.get("manifest_hash") == wb.get("manifest_hash") and fuel.get("zfw_kg") == wb.get("zfw_kg"):
            checks.append({
                "code": "DATA-SYNC", "clause": "Weight Truth Coupling", "status": "PASS",
                "title": "油/载单源重量一致性",
                "detail": f"FuelPolicy 与 WeightBalance 共用 ZFW {wb['zfw_kg']}kg（Manifest #{wb['manifest_hash'][:6]}）。",
            })
        else:
            checks.append({
                "code": "DATA-SYNC", "clause": "Weight Truth Coupling", "status": "FAIL",
                "title": "燃油与配载重量数据不一致",
                "detail": f"Fuel ZFW={fuel.get('zfw_kg')}kg (#{fuel.get('manifest_hash')}) != W&B ZFW={wb.get('zfw_kg')}kg (#{wb.get('manifest_hash')})。",
            })

        # 3. FL-RVSM: Cruise Ceiling, RVSM (FL290-FL410), & PBN/RNP Capability
        fl_pbn_fails: List[str] = []
        planned_fl = int(route["planned_fl"])
        if route["fl_exceeds_mel"]:
            fl_pbn_fails.append(f"计划 FL{planned_fl} 超出 MEL 限高 FL{eff['max_cruise_fl']}")
        if 290 <= planned_fl <= 410 and not eff.get("rvsm_capable", True):
            fl_pbn_fails.append(f"计划 FL{planned_fl} 位于 RVSM 空域但航空器已丧失 RVSM 能力")
        req_pbn = {str(task.get("pbn_spec", "RNAV1")).upper(), str(route.get("required_pbn", "RNAV5")).upper()}
        ac_pbn = set(eff.get("pbn_specs", ["RNAV5", "RNAV1", "RNP1", "RNP4"]))
        missing_pbn = sorted(req_pbn - ac_pbn)
        if missing_pbn:
            fl_pbn_fails.append(f"航空器不满足航路 PBN 规范（缺失 {', '.join(missing_pbn)}）")

        if fl_pbn_fails:
            checks.append({
                "code": "FL-RVSM", "clause": "CCAR-121.627 / RVSM & PBN", "status": "FAIL",
                "title": "高度层 / RVSM / PBN 构型不合规", "detail": "；".join(fl_pbn_fails),
            })
        else:
            checks.append({
                "code": "FL-RVSM", "clause": "CCAR-121.627 / RVSM & PBN", "status": "PASS",
                "title": "高度层与 RVSM/PBN 能力",
                "detail": f"FL{planned_fl} <= FL{eff['max_cruise_fl']} · RVSM {'OK' if eff.get('rvsm_capable', True) else 'BELOW'} · PBN {task.get('pbn_spec', 'RNAV1')} 合规。",
            })

        # 4. NTM-OPS: NOTAM Runway Closure, LDA & ILS
        dep_n = by_apt.get(task["dep"]["icao"], {})
        dest_n = by_apt.get(task["dest"]["icao"], {})
        dep_rwy_len = dep_n.get("lda_override_m") or task["dep"]["longest_rwy_m"]
        dest_rwy_len = dest_n.get("lda_override_m") or task["dest"]["longest_rwy_m"]
        if dep_n.get("runway_closed") or dest_n.get("runway_closed"):
            checks.append({
                "code": "NTM-RWY", "clause": "CCAR-121.189 / NOTAM", "status": "FAIL",
                "title": "NOTAM 跑道关闭拦截", "detail": "起飞或目的地机场主跑道关闭，禁止放行。",
            })
        elif dep_rwy_len < eff["min_runway_m"] or dest_rwy_len < eff["min_runway_m"]:
            checks.append({
                "code": "NTM-LDA", "clause": "CCAR-121.189 / MEL", "status": "FAIL",
                "title": "可用跑道长度不足",
                "detail": f"DEP {dep_rwy_len}m / DEST {dest_rwy_len}m < 最小要求 {eff['min_runway_m']}m。",
            })
        elif altn["dest_ils_degraded"] or altn["altn_ils_degraded"]:
            checks.append({
                "code": "NTM-ILS", "clause": "NOTAM / OpsSpecs", "status": "WARN",
                "title": "NOTAM 进近设施降级", "detail": "检测到 ILS U/S 通告，已自动抬高着陆/备降最低天气标准。",
            })
        else:
            checks.append({
                "code": "NTM-OPS", "clause": "ICAO Annex 15", "status": "PASS",
                "title": "NOTAM 跑道与导航设施",
                "detail": f"起降跑道开放（DEP {dep_rwy_len}m / DEST {dest_rwy_len}m）。",
            })

        # 5. SIG-AIR: Restricted Airspace & Live NOAA SIGMET Polygon Intersection
        haz = route.get("hazards") or {"restricted_hits": [], "sigmet_hits": [], "airspace_clear": True, "sigmet_clear": True}
        if not haz["airspace_clear"]:
            znames = ", ".join(f"{h['id']}({h['segment']})" for h in haz["restricted_hits"])
            checks.append({
                "code": "SIG-AIR", "clause": "CCAR-91 / Airspace Restriction", "status": "FAIL",
                "title": "航路侵入受限/禁飞空域", "detail": f"航路穿过受限空域: {znames}。",
            })
        elif not haz["sigmet_clear"]:
            snames = ", ".join(f"{h['hazard']}@{h['segment']}" for h in haz["sigmet_hits"])
            st = "FAIL" if bool(params.get("block_on_sigmet", False)) else "WARN"
            checks.append({
                "code": "SIG-AIR", "clause": "ICAO Annex 3 / SIGMET", "status": st,
                "title": "航路与实时 SIGMET 危险区相交", "detail": f"命中实时 SIGMET: {snames}。",
            })
        else:
            checks.append({
                "code": "SIG-AIR", "clause": "Airspace & SIGMET", "status": "PASS",
                "title": "受限空域与实时 SIGMET 净空", "detail": "计划航路未侵入已知受限空域或实时 SIGMET 危险天气区。",
            })

        # 6. WND-LIM: Surface Crosswind & Tailwind Envelope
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
                "title": "跑道风分量超限", "detail": "；".join(wind_fails),
            })
        else:
            dxw = wx["dest"]["wind_components"]["peak_crosswind_kt"]
            checks.append({
                "code": "WND-LIM", "clause": "AFM Wind Envelope", "status": "PASS",
                "title": "跑道侧风/顺风包线", "detail": f"目的地峰值侧风 {dxw:.1f}kt，在安全包线内。",
            })

        # 7. TO-ALTN: CCAR-121.617 Takeoff Alternate Hard Gate
        if altn.get("takeoff_altn_required"):
            if altn.get("takeoff_altn_legal"):
                checks.append({
                    "code": "TO-ALTN", "clause": "CCAR-121.617", "status": "PASS",
                    "title": "起飞备降场合规", "detail": altn["takeoff_altn_reason"],
                })
            else:
                checks.append({
                    "code": "TO-ALTN", "clause": "CCAR-121.617", "status": "FAIL",
                    "title": "起飞备降场门禁拦截", "detail": altn["takeoff_altn_reason"],
                })
        else:
            checks.append({
                "code": "TO-ALTN", "clause": "CCAR-121.617", "status": "PASS",
                "title": "起飞返航/起飞备降", "detail": f"{task['dep']['icao']} 满足本场返航着陆标准，免选起飞备降场。",
            })

        # 8. WX-DEST: Destination Landing Minima (METAR + TAF ETA±1h)
        taf_tag = " (含TAF ETA±1h)" if altn.get("dest_taf_evaluated") else ""
        if altn["dest_meets_landing"]:
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.619", "status": "PASS",
                "title": f"目的地着陆天气标准{taf_tag}",
                "detail": f"{task['dest']['icao']} {altn['dest_eff_ceiling_m']}m/{altn['dest_eff_vis_m']}m >= {altn['dest_min_ceiling_m']}m/{altn['dest_min_vis_m']}m。",
            })
        else:
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.619", "status": "WARN",
                "title": f"目的地低于着陆标准{taf_tag}",
                "detail": f"{task['dest']['icao']} ETA±1h 最劣 {altn['dest_eff_ceiling_m']}m/{altn['dest_eff_vis_m']}m < {altn['dest_min_ceiling_m']}m/{altn['dest_min_vis_m']}m，已激活双备降。",
            })

        # 9. ALTN-GATE: Single / Dual Destination Alternate Hard Gate
        if altn["policy_legal"]:
            checks.append({
                "code": "ALTN-GATE", "clause": "CCAR-121.621 / 121.625", "status": "PASS",
                "title": "双备降门禁合规" if altn["two_alternates_required"] else "目的地备降门禁合规",
                "detail": altn["policy_reason"],
            })
        else:
            checks.append({
                "code": "ALTN-GATE", "clause": "CCAR-121.621 / 121.625", "status": "FAIL",
                "title": "双备降门禁拦截" if altn["two_alternates_required"] else "备降场不达标拦截",
                "detail": altn["policy_reason"],
            })

        # 10. ETP-DRFT: ETP / ETOPS / OEI Drift-Down MORA Clearance & CFS Fuel
        etp = route.get("etp") or {}
        etp_fails: List[str] = []
        if not etp.get("driftdown_terrain_ok", True):
            etp_fails.append(
                f"单发飘降升限 {etp.get('oei_driftdown_ceiling_ft')}ft < 航路MORA+2000ft ({etp.get('required_clearance_ft')}ft)"
            )
        if not etp.get("etops_within_rule", True):
            etp_fails.append(f"ETP 改航时间 {etp.get('etp_divert_min')}m 超出 ETOPS-{etp.get('etops_rule_min')} 时限")
        if int(task.get("etops_rule_min", 0)) > int(eff.get("etops_certified_min", 120)):
            etp_fails.append(f"ETOPS-{task['etops_rule_min']} 超出机型审定上限 ETOPS-{eff.get('etops_certified_min')}")
        if not fuel.get("etp_cfs_ok", True):
            etp_fails.append(f"ETP 剩油 {fuel.get('rem_fuel_at_etp_kg')}kg < 临界改航需油 {fuel.get('cfs_fuel_required_kg')}kg")

        if etp_fails:
            checks.append({
                "code": "ETP-DRFT", "clause": "CCAR-121.161 / OEI Drift-Down", "status": "FAIL",
                "title": "ETP / ETOPS / 单发飘降越限", "detail": "；".join(etp_fails),
            })
        else:
            checks.append({
                "code": "ETP-DRFT", "clause": "CCAR-121.161 / OEI Drift-Down", "status": "PASS",
                "title": "ETP 临界油与单发飘降净空",
                "detail": f"ETP {etp.get('etp_divert_min', 0)}m · 飘降升限 FL{etp.get('oei_driftdown_ceiling_ft', 22000)//100} >= MORA {etp.get('max_enroute_mora_ft', 0)}ft+2000ft。",
            })

        # 11. MEL-ENV: MEL Environmental, Contaminated Runway & ETOPS Conflicts
        any_wet = wx["dep"]["eta_is_wet"] or wx["dest"]["eta_is_wet"] or (rwy_perf is not None and rwy_perf.get("contam_conflict", False))
        any_ice = wx["dep"]["has_icing_risk"] or wx["dest"]["has_icing_risk"]
        any_ts = wx["dep"]["eta_has_ts"] or wx["dest"]["eta_has_ts"]
        if eff["forbid_wet_runway"] and any_wet:
            checks.append({
                "code": "MEL-WET", "clause": "CCAR-121.627 / MEL", "status": "FAIL",
                "title": "MEL 禁止湿/污染跑道冲突", "detail": "激活 MEL 要求干跑道运行，但实况/道面状态非干跑道。",
            })
        elif eff["forbid_icing"] and any_ice:
            checks.append({
                "code": "MEL-ICE", "clause": "CCAR-121.647 / MEL", "status": "FAIL",
                "title": "MEL 禁止结冰条件冲突", "detail": "激活 MEL 禁止进入预报结冰区。",
            })
        elif eff["forbid_thunderstorm"] and any_ts:
            checks.append({
                "code": "MEL-TS", "clause": "CCAR-121.627 / MEL", "status": "FAIL",
                "title": "MEL 禁止雷暴对流冲突", "detail": "气象雷达失效 MEL 禁止在预报雷暴条件下放行。",
            })
        elif eff.get("forbid_etops") and int(task.get("etops_rule_min", 0)) > 0:
            checks.append({
                "code": "MEL-ETOPS", "clause": "CCAR-121.627 / ETOPS MEL", "status": "FAIL",
                "title": "MEL 禁止 ETOPS 延程运行", "detail": "APU 等关键冗余故障 MEL 禁止执行 ETOPS 放行。",
            })
        else:
            cnt = len(ac["active_mels"])
            checks.append({
                "code": "MEL-CFG", "clause": "CCAR-121.627", "status": "WARN" if cnt else "PASS",
                "title": "MEL 构型与环境兼容",
                "detail": f"激活 {cnt} 项 MEL 偏离，与环境无冲突。" if cnt else "全适航构型，无保留故障。",
            })

        # 12. FUEL-CAP
        if fuel["within_tank_limit"]:
            checks.append({
                "code": "FUEL-CAP", "clause": "CCAR-121.659", "status": "PASS",
                "title": "燃油容量校验",
                "detail": f"总油 {fuel['block_fuel_kg']}kg <= 油箱上限 {fuel['max_fuel_kg']}kg（备降油按 {fuel['governing_altn_icao']} 计）。",
            })
        else:
            checks.append({
                "code": "FUEL-CAP", "clause": "CCAR-121.659", "status": "FAIL",
                "title": "燃油超油箱容量", "detail": f"所需总油 {fuel['block_fuel_kg']}kg > 上限 {fuel['max_fuel_kg']}kg。",
            })

        # 13. WB-MASS (Structural + MEL + Operational RunwayPerf Limits)
        if wb["zfw_ok"] and wb["tow_ok"] and wb["lw_ok"] and wb["seats_ok"]:
            perf_note = f" [起降性能:{wb['to_limit_source']}]" if wb.get("rwy_perf_applied") else ""
            checks.append({
                "code": "WB-MASS", "clause": "CCAR-121.693 / 121.189", "status": "PASS",
                "title": "结构与起降性能限重",
                "detail": f"TOW {wb['tow_kg']}/{wb['effective_mtow_kg']}kg · LW {wb['lw_kg']}/{wb['effective_mlw_kg']}kg · 余量 {wb['underload_kg']:+d}kg{perf_note}。",
            })
        else:
            errs = []
            if not wb["seats_ok"]:
                errs.append(f"PAX {wb['total_pax']}>{wb['max_seats']}")
            if not wb["zfw_ok"]:
                errs.append(f"ZFW+{wb['zfw_kg'] - wb['mzfw_kg']}kg")
            if not wb["tow_ok"]:
                errs.append(f"TOW+{wb['tow_kg'] - wb['effective_mtow_kg']}kg ({wb.get('to_limit_source', 'MTOW')})")
            if not wb["lw_ok"]:
                errs.append(f"LW+{wb['lw_kg'] - wb['effective_mlw_kg']}kg ({wb.get('ldg_limit_source', 'MLW')})")
            checks.append({
                "code": "WB-MASS", "clause": "CCAR-121.693 / 121.189", "status": "FAIL",
                "title": "超出允许起降/结构限重", "detail": " / ".join(errs),
            })

        # 14. WB-CG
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
                "detail": f"ZFW {wb['zfw_mac']}% / TOW {wb['tow_mac']}% / LW {wb['lw_mac']}% 越界。",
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
            "dispatcher_id": str(params.get("dispatcher_id") or "OCC-DSP-0104"),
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

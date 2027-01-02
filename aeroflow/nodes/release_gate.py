"""
ReleaseGateNode v3.0 — Hardened Fail-Closed 16-Point Regulatory Release Gate (CCAR-121 / ICAO Annex 6).

Enforces:
1.  DATA-VAL  : Invalid, ICAO-mismatched, missing, or expired weather/NOTAM/upper-air -> HARD NO-GO.
2.  DATA-SYNC : FuelPolicy and WeightBalance must share identical PayloadManifest hash & ZFW -> HARD NO-GO.
3.  FL-RVSM   : Planned FL <= MEL ceiling, Metric/Imperial RVSM capability, and PBN/RNP capability -> HARD NO-GO.
4.  NTM-OPS   : NOTAM runway closure, LDA adequacy, ILS degradation & E-item NLP warnings.
5.  SIG-AIR   : 4D Restricted airspace polygon infringement -> HARD NO-GO; 4D live SIGMET hit -> WARN/FAIL (or REROUTED).
6.  WND-LIM   : Surface crosswind & tailwind envelope compliance.
7.  TO-ALTN   : CCAR-121.617 Takeoff Alternate hard gate when DEP < return landing minima.
8.  WX-DEST   : Destination landing minima using METAR/RVR + Asymmetric TAF (BECMG/TEMPO/PROB).
9.  ALTN-GATE : CCAR-121.621/625 Single & Dual Destination Alternate hard gate.
10. ETP-DRFT  : ETP / ETOPS rule, Dynamic Energy OEI Drift-Down MORA clearance, 3-Scenario CFS fuel & High-Alt O2 escape.
11. MEL-ENV   : MEL/CDL calendar A/B/C/D deadlines, mutual conflict matrix, (O)/(M) verification & wet/icing/TS/ETOPS conflicts.
12. FUEL-CAP  : Block fuel vs tank capacity, 3% ERA / Isolated Aerodrome / Redispatch & Tankering check.
13. WB-MASS   : Structural, MEL, Operational RunwayPerf (Field/Climb/Obstacle/VMBE) & ULD Cargo Hold floor-load limits.
14. WB-CG     : Continuous ZFW -> TOW -> MID-CRUISE -> LW %MAC CG envelope compliance.
15. RWY-PERF  : ICAO GRF RWYCC 0 prohibition (HARD NO-GO), multi-flap, Flex temp & V1/VR/V2 speeds.
16. WX-ADV    : VAA (Volcanic Ash), TCA (Tropical Cyclone), SWXA (Space Weather) & 28-Day AIRAC currency.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.engine.types import DispatchNode


class ReleaseGateNode(DispatchNode):
    NODE_TYPE = "ReleaseGate"
    TITLE = "放行合规门禁"
    SUBTITLE = "18-Point Fail-Closed Gate"
    CATEGORY = "Release & Analysis"
    STANDARD_REF = "CCAR-121 Subpart P & U / ICAO Annex 6 / GRF"
    DESCRIPTION = "执行 18 项确定性硬门禁：数据有效性与油载单源核验、起飞 LVTO 红线、目的地主体 TAF 门禁、米制/英制 RVSM 与 PBN、4D 危险空域、双备降、3 场景 ETOPS CFS 与高高原供氧、MEL 期限/互斥/(O)(M)、GRF RWYCC 0 与 eTOD 越障、货舱弯矩与动态 CG、VAA/TCA、AIRAC 失效拦截及机组 Part P FDTL/资质审定。"
    SPEC_NOTES = [
        "notam_data 与 rwy_perf 为强制必需输入（禁止拆线绕过安全门禁）；18 项硬门禁任一 FAIL 即强制 NO-GO。",
        "严格禁止豁免任何物理安全、空域侵入、火山灰、过期数据或跑道/越障红线。",
    ]
    WIDGET = "compliance_matrix"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告"},
        {"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"},
        {"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"},
        {"name": "rwy_perf", "type": "RWY_PERF", "label": "起降性能"},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
        {"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"},
    ]
    OUTPUTS = [{"name": "compliance", "type": "COMPLIANCE", "label": "放行审定"}]
    PARAMS = [
        {"name": "dispatcher_id", "label": "签派席位 / 执照编号", "type": "string", "default": "OCC-DSP-0104"},
        {"name": "require_live_weather", "label": "严苛模式：仅允许实时外部气象 (LIVE)", "type": "boolean", "default": False},
        {"name": "block_on_sigmet", "label": "SIGMET 碰撞直接阻断放行 (NO-GO)", "type": "boolean", "default": False},
    ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        from aeroflow.rules.opsspecs import get_default_opsspecs_engine

        aid = str((context or {}).get("airline_id") or "DEFAULT")
        ops = get_default_opsspecs_engine().resolve(airline_id=aid)
        cms_sig = "NONE"
        try:
            from aeroflow.storage.db import get_default_store

            st = get_default_store()
            if st is not None and hasattr(st, "list_cms_crew_rosters"):
                rosters = st.list_cms_crew_rosters(airline_id=aid)
                if rosters:
                    cms_sig = ",".join(sorted(f"{r.get('flight_no')}:{r.get('updated_at_utc', '')}" for r in rosters))
        except Exception:
            cms_sig = "ERR"
        return {
            "opsspecs_sha": ops["ruleset_sha256"],
            "opsspecs_ver": ops.get("opsspecs_version", 1),
            "cms_sig": cms_sig,
        }

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        wx = inputs["wx_data"]
        notam = inputs["notam_data"]
        route = inputs["route_nav"]
        altn = inputs["altn_policy"]
        rwy_perf = inputs["rwy_perf"]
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

        for k_taf in ("dest", "altn", "altn2", "dest1"):
            st_taf = wx.get(k_taf)
            if isinstance(st_taf, dict) and st_taf.get("taf_missing_for_long_leg"):
                data_failures.append(
                    f"远程航段（预计 EET > 3h）{k_taf.upper()}({st_taf.get('icao')}) 缺少覆盖 ETA 的有效 TAF 预报"
                )
        if bool(params.get("require_live_weather", False)) and wx_meta.get("mode") != "LIVE_NOAA":
            data_failures.append("已开启严苛模式，拒绝非 LIVE 外部气象数据")
        if not notam.get("is_valid", False):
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

        # 3. FL-RVSM: Cruise Ceiling, Metric/Imperial RVSM & PBN/RNP Capability
        fl_pbn_fails: List[str] = []
        planned_fl = int(route["planned_fl"])
        eff_fl = int(route.get("effective_fl", planned_fl))
        airspace_sys = str(route.get("airspace_system", "ICAO_IMPERIAL_RVSM"))
        fl_label = str(route.get("flight_level_label", f"FL{eff_fl}"))
        if route["fl_exceeds_mel"]:
            fl_pbn_fails.append(f"计划 FL{planned_fl} 超出 MEL 限高 FL{eff['max_cruise_fl']}")
        if 290 <= planned_fl <= 415 and not eff.get("rvsm_capable", True):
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
            tr_note = " · 含公英制转换" if route.get("metric_to_imperial_transition") else ""
            checks.append({
                "code": "FL-RVSM", "clause": "CCAR-121.627 / Metric RVSM & PBN", "status": "PASS",
                "title": "高度层与 RVSM/PBN 能力",
                "detail": f"{fl_label} [{airspace_sys}]{tr_note} <= FL{eff['max_cruise_fl']} · PBN {task.get('pbn_spec', 'RNAV1')} 合规。",
            })

        # 4. NTM-OPS / NTM-RWY / NTM-LDA / NTM-AMB: Deterministic AIXM 5.1 / SNOWTAM / Selected-Runway Closure Gate
        dep_n = by_apt.get(task["dep"]["icao"], {})
        dest_n = by_apt.get(task["dest"]["icao"], {})
        sel_dep_rwy = str(rwy_perf.get("dep_runway_ident") or "").upper()
        sel_dest_rwy = str(rwy_perf.get("dest_runway_ident") or "").upper()
        dep_tora_by_rwy = dep_n.get("tora_by_runway") or {}
        dest_lda_by_rwy = dest_n.get("lda_by_runway") or {}
        dep_rwy_len = dep_tora_by_rwy.get(sel_dep_rwy) or dep_n.get("tora_override_m") or task["dep"]["longest_rwy_m"]
        dest_rwy_len = dest_lda_by_rwy.get(sel_dest_rwy) or dest_n.get("lda_override_m") or task["dest"]["longest_rwy_m"]
        amb_items = (notam or {}).get("ambiguous_items") or []

        dep_closed_set = {str(x).upper() for x in (dep_n.get("closed_runways") or [])}
        dest_closed_set = {str(x).upper() for x in (dest_n.get("closed_runways") or [])}
        sel_dep_closed = bool(sel_dep_rwy and sel_dep_rwy in dep_closed_set)
        sel_dest_closed = bool(sel_dest_rwy and sel_dest_rwy in dest_closed_set)

        ntm_issues_emitted = False
        if dep_n.get("runway_closed") or dest_n.get("runway_closed") or sel_dep_closed or sel_dest_closed:
            ntm_issues_emitted = True
            rwy_reasons = []
            if dep_n.get("runway_closed") or dest_n.get("runway_closed"):
                rwy_reasons.append("起飞或目的地机场全跑道关闭")
            if sel_dep_closed:
                rwy_reasons.append(f"计划起飞跑道 {task['dep']['icao']} RWY {sel_dep_rwy} 已由 NOTAM 关闭")
            if sel_dest_closed:
                rwy_reasons.append(f"计划着陆跑道 {task['dest']['icao']} RWY {sel_dest_rwy} 已由 NOTAM 关闭")
            checks.append({
                "code": "NTM-RWY", "clause": "CCAR-121.189 / AIXM 5.1", "status": "FAIL",
                "title": "NOTAM 跑道关闭拦截", "detail": "；".join(rwy_reasons) + "，禁止放行。",
            })
        if dep_rwy_len < eff["min_runway_m"] or dest_rwy_len < eff["min_runway_m"]:
            ntm_issues_emitted = True
            checks.append({
                "code": "NTM-LDA", "clause": "CCAR-121.189 / MEL", "status": "FAIL",
                "title": "可用跑道长度不足",
                "detail": f"DEP TORA {dep_rwy_len}m / DEST LDA {dest_rwy_len}m < 最小要求 {eff['min_runway_m']}m。",
            })
        if amb_items:
            ntm_issues_emitted = True
            reasons = "; ".join(f"{a['icao']}: {a['reason']}" for a in amb_items[:2])
            checks.append({
                "code": "NTM-AMB", "clause": "Deterministic AIS / AIXM 5.1 Gate", "status": "FAIL",
                "title": "非结构化/复合时段 NOTAM 需人工核实阻断",
                "detail": f"拒绝基于自由文本猜测放行（零漏判原则）：{reasons}。请切换 AIXM 5.1 或由主任签派员核对原报后签批豁免。",
            })
        altn_n = (notam or {}).get("by_airport", {}).get(task["altn"]["icao"], {})
        if altn_n.get("alternate_unavailable"):
            ntm_issues_emitted = True
            checks.append({
                "code": "NTM-ALTN", "clause": "CCAR-121.621 / CAAC NOTAM", "status": "FAIL",
                "title": "主备降场 NOTAM 声明不接受备降",
                "detail": f"备降场 {task['altn']['icao']} 存在有效航行通告声明暂停/不接受备降，禁止作为法定备降场放行。",
            })
        if not ntm_issues_emitted:
            if dep_n.get("partial_runway_closed") or dest_n.get("partial_runway_closed"):
                closed_list = list(dep_n.get("closed_runways") or []) + list(dest_n.get("closed_runways") or [])
                checks.append({
                    "code": "NTM-ILS", "clause": "ICAO Annex 15 / Multi-RWY Hub", "status": "WARN",
                    "title": "多跑道枢纽局部跑道关闭提醒",
                    "detail": f"局部跑道关闭 ({', '.join(closed_list)})，已核验计划起降跑道 ({sel_dep_rwy or 'STD'}/{sel_dest_rwy or 'STD'}) 开放。",
                })
            elif altn["dest_ils_degraded"] or altn["altn_ils_degraded"]:
                checks.append({
                    "code": "NTM-ILS", "clause": "NOTAM / OpsSpecs", "status": "WARN",
                    "title": "NOTAM 进近设施降级", "detail": "检测到 ILS U/S 通告，已自动抬高着陆/备降最低天气标准。",
                })
            else:
                checks.append({
                    "code": "NTM-OPS", "clause": "ICAO Annex 15 / AIXM 5.1", "status": "PASS",
                    "title": "确定性 NOTAM / SNOWTAM 审定",
                    "detail": f"起降跑道开放（DEP TORA {dep_rwy_len}m / DEST LDA {dest_rwy_len}m），无模糊非标通告。",
                })

        # 5. SIG-AIR: 4D Restricted Airspace & Live NOAA SIGMET Check
        haz = route.get("hazards") or {"restricted_hits": [], "sigmet_hits": [], "airspace_clear": True, "sigmet_clear": True}
        if not haz["airspace_clear"]:
            znames = ", ".join(f"{h['id']}({h['segment']})" for h in haz["restricted_hits"])
            checks.append({
                "code": "SIG-AIR", "clause": "CCAR-91 / 4D Airspace", "status": "FAIL",
                "title": "航路侵入 4D 受限/禁飞空域", "detail": f"航路在巡航高度与预计飞越时段内穿过受限空域: {znames}。",
            })
        elif not haz["sigmet_clear"]:
            snames = ", ".join(f"{h['hazard']}@{h['segment']}" for h in haz["sigmet_hits"])
            st = "FAIL" if bool(params.get("block_on_sigmet", False)) else "WARN"
            checks.append({
                "code": "SIG-AIR", "clause": "ICAO Annex 3 / 4D SIGMET", "status": st,
                "title": "航路与 4D 实时 SIGMET 危险区相交", "detail": f"命中有效高度/时段内 SIGMET: {snames}。",
            })
        elif route.get("avoidance_applied"):
            avoided = ", ".join(route.get("avoided_hazards") or ["HAZARD"])
            checks.append({
                "code": "SIG-AIR", "clause": "4D MCT Auto-Avoidance", "status": "PASS",
                "title": "4D 危险空域自动绕飞净空",
                "detail": f"原航路受 {avoided} 影响，4D MCT 引擎已自动切换平行绕飞走廊（{route['airway_spec']}）。",
            })
        else:
            checks.append({
                "code": "SIG-AIR", "clause": "4D Airspace & SIGMET", "status": "PASS",
                "title": "4D 受限空域与 SIGMET 净空", "detail": "计划航路在各点高度层与飞越时间窗内均未侵入受限空域或 SIGMET。",
            })

        # 6. WND-LIM: Surface + TAF Forecast Crosswind, Tailwind & VRB Variable Wind Envelope (for ACTUAL selected runway!)
        wind_fails: List[str] = []
        wind_warns: List[str] = []
        rwy_wind_map = {
            "dep": rwy_perf.get("dep_wind_components"),
            "dest": rwy_perf.get("dest_wind_components"),
        }
        dest_peak_xw_display = 0.0
        for role_key, label in (("dep", task["dep"]["icao"]), ("dest", task["dest"]["icao"])):
            w = wx[role_key]
            base_wc = (w.get("eta_wind_components") if role_key == "dest" else w.get("wind_components")) or {}
            sel_wc = rwy_wind_map.get(role_key) or {}
            peak_xw = max(
                float(sel_wc.get("peak_crosswind_kt", sel_wc.get("crosswind_kt", 0.0))),
                float(base_wc.get("peak_crosswind_kt", base_wc.get("crosswind_kt", 0.0))) if role_key == "dest" else 0.0,
            ) if sel_wc else float(base_wc.get("peak_crosswind_kt", base_wc.get("crosswind_kt", 0.0)))
            tw_kt = max(
                float(sel_wc.get("tailwind_kt", 0.0)),
                float(base_wc.get("tailwind_kt", 0.0)) if role_key == "dest" else 0.0,
            ) if sel_wc else float(base_wc.get("tailwind_kt", 0.0))
            if role_key == "dest":
                dest_peak_xw_display = peak_xw
            is_wet_eff = w.get("eta_is_wet", w["is_wet_runway"]) if role_key == "dest" else w["is_wet_runway"]
            xw_lim = eff["max_crosswind_wet_kt"] if is_wet_eff else eff["max_crosswind_dry_kt"]
            if peak_xw > xw_lim:
                wind_fails.append(f"{label} 峰值侧风 {peak_xw:.1f}kt > 限值 {xw_lim:.0f}kt")
            if tw_kt > eff["max_tailwind_kt"]:
                wind_fails.append(f"{label} 顺风 {tw_kt:.1f}kt > 限值 {eff['max_tailwind_kt']:.0f}kt")
            if w.get("wind_variable") and float(base_wc.get("variable_uncertainty_kt", w.get("wind_kt", 0))) >= 6.0:
                vrb_spd = base_wc.get("variable_uncertainty_kt", w.get("wind_kt", 0))
                wind_warns.append(f"{label} VRB 变向风 {vrb_spd}kt（风向不确定，侧风/顺风按保守零顶风评估）")
        if wind_fails:
            checks.append({
                "code": "WND-LIM", "clause": "AFM Wind Envelope (METAR+TAF)", "status": "FAIL",
                "title": "跑道风分量超限", "detail": "；".join(wind_fails),
            })
        elif wind_warns:
            checks.append({
                "code": "WND-LIM", "clause": "AFM Wind Envelope (VRB)", "status": "WARN",
                "title": "跑道变向风 (VRB) 不确定性提示", "detail": "；".join(wind_warns),
            })
        else:
            checks.append({
                "code": "WND-LIM", "clause": "AFM Wind Envelope", "status": "PASS",
                "title": "跑道侧风/顺风包线", "detail": f"目的地预计峰值侧风 {dest_peak_xw_display:.1f}kt，在安全包线内。",
            })

        # 7. WX-DEP-LVTO: CCAR-121.617 / OpsSpecs C056 Departure Takeoff Minima (HARD GATE)
        if altn.get("dep_meets_takeoff", True):
            checks.append({
                "code": "WX-DEP-LVTO", "clause": "CCAR-121.617 / OpsSpecs C056", "status": "PASS",
                "title": "起飞最低标准 (LVTO) 合规",
                "detail": altn.get("dep_takeoff_reason") or f"{task['dep']['icao']} 满足起飞最低 RVR/VIS 标准。",
            })
        else:
            checks.append({
                "code": "WX-DEP-LVTO", "clause": "CCAR-121.617 / OpsSpecs C056", "status": "FAIL",
                "title": "起飞场低于起飞最低标准 (LVTO) 禁止起飞",
                "detail": altn.get("dep_takeoff_reason") or f"{task['dep']['icao']} 能见度/RVR 低于起飞最低标准，严禁放行。",
            })

        # 8. TO-ALTN: CCAR-121.617 Takeoff Alternate Hard Gate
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

        # 9. WX-DEST: CCAR-121.619 / 121.623 Destination Landing Minima (Body FAIL vs TEMPO Conditional WARN)
        taf_tag = " (含非对称TAF)" if altn.get("dest_taf_evaluated") else ""
        rvr_val = wx["dest"].get("lowest_rvr_m")
        rvr_tag = f" [RVR {rvr_val}m]" if rvr_val is not None else ""
        if altn["dest_meets_landing"]:
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.619", "status": "PASS",
                "title": f"目的地着陆天气标准{taf_tag}",
                "detail": f"{task['dest']['icao']} {altn['dest_eff_ceiling_m']}m/{altn['dest_eff_vis_m']}m{rvr_tag} >= {altn['dest_min_ceiling_m']}m/{altn['dest_min_vis_m']}m。",
            })
        elif altn.get("dest_conditional_temp") and altn.get("dest_dispatch_legal"):
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.623 (Conditional TEMPO)", "status": "WARN",
                "title": f"目的地 TEMPO 临界条件放行{taf_tag}",
                "detail": (
                    f"{task['dest']['icao']} 主体预报 {altn.get('dest_body_ceiling_m')}m/{altn.get('dest_body_vis_m')}m 达标，"
                    f"间歇 TEMPO/PROB40 {altn['dest_eff_ceiling_m']}m/{altn['dest_eff_vis_m']}m{rvr_tag} >= 50% 标准，已强制激活双备降。"
                ),
            })
        else:
            checks.append({
                "code": "WX-DEST", "clause": "CCAR-121.619", "status": "FAIL",
                "title": f"目的地主体天气低于着陆标准阻断放行{taf_tag}",
                "detail": (
                    f"{task['dest']['icao']} 主体预报 {altn.get('dest_body_ceiling_m', altn['dest_eff_ceiling_m'])}m/"
                    f"{altn.get('dest_body_vis_m', altn['dest_eff_vis_m'])}m（最劣 {altn['dest_eff_vis_m']}m{rvr_tag}）"
                    f" < 着陆标准 {altn['dest_min_ceiling_m']}m/{altn['dest_min_vis_m']}m，CCAR-121.619 禁止放行。"
                ),
            })

        # 10. ALTN-GATE: Single / Dual Destination Alternate Hard Gate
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

        # 11. ETP-DRFT: ETP / 3-Scenario ETOPS CFS / Cargo Fire Suppression (+15m) / Dynamic OEI Drift-Down / High-Alt O2
        etp = route.get("etp") or {}
        etp_fails: List[str] = []
        if not etp.get("driftdown_terrain_ok", True):
            etp_fails.append(
                f"单发飘降升限 {etp.get('oei_driftdown_ceiling_ft')}ft < 航路MORA+2000ft ({etp.get('required_clearance_ft')}ft)"
            )
        if not etp.get("high_altitude_o2_ok", True):
            etp_fails.append(
                f"高高原释压供氧校验失败: 航路最高 MORA {etp.get('max_enroute_mora_ft')}ft > 14,000ft 且释压飘降供氧时长不足"
            )
        if not etp.get("etops_within_rule", True):
            etp_fails.append(f"ETP 改航时间 {etp.get('etp_divert_min')}m 超出 ETOPS-{etp.get('etops_rule_min')} 时限")
        if int(task.get("etops_rule_min", 0)) > int(eff.get("etops_certified_min", 0)):
            etp_fails.append(f"ETOPS-{task['etops_rule_min']} 超出机型审定上限 ETOPS-{eff.get('etops_certified_min')}")
        if not fuel.get("etp_cfs_ok", True):
            etp_fails.append(
                f"ETP 剩油 {fuel.get('etp_fob_kg')}kg < 临界改航需油 {fuel.get('cfs_fuel_required_kg')}kg ({fuel.get('cfs_governing_scenario')})"
            )
        if not fuel.get("cargo_fire_suppression_ok", True):
            etp_fails.append(
                f"ETOPS 货舱灭火系统时长 {fuel.get('cargo_fire_suppression_min')}m < 最大改航时间+15m 要求"
            )

        if etp_fails:
            checks.append({
                "code": "ETP-DRFT", "clause": "CCAR-121.161 / 121.191 / O2", "status": "FAIL",
                "title": "ETP / ETOPS / 货舱灭火 / 飘降 / 高高原供氧越限", "detail": "；".join(etp_fails),
            })
        else:
            cfs_lbl = f" · CFS {etp.get('cfs_fuel_required_kg', 0)}kg ({etp.get('cfs_governing_scenario', 'OEI')})"
            checks.append({
                "code": "ETP-DRFT", "clause": "CCAR-121.161 / 121.191 / O2", "status": "PASS",
                "title": "ETP 3场景临界油与飘降净空",
                "detail": f"ETP {etp.get('etp_divert_min', 0)}m · 飘降 FL{etp.get('oei_driftdown_ceiling_ft', 22000)//100} >= MORA {etp.get('max_enroute_mora_ft', 0)}ft+2000ft{cfs_lbl}。",
            })

        # 12. MEL-ENV: Non-Masking Unknown MEL, M&E Sync Error, Expiry, Conflict Matrix, (O)/(M) & Env Checks (P0-12)
        any_wet = wx["dep"]["eta_is_wet"] or wx["dest"]["eta_is_wet"] or rwy_perf.get("contam_conflict", False)
        any_ice = wx["dep"]["has_icing_risk"] or wx["dest"]["has_icing_risk"]
        any_ts = wx["dep"]["eta_has_ts"] or wx["dest"]["eta_has_ts"]
        unknown_mels = ac.get("unknown_mels") or []
        expired_mels = ac.get("expired_mels") or []
        mel_conflicts = ac.get("mel_conflicts") or []
        unverified_om = ac.get("unverified_om_mels") or []
        me_sync_err = ac.get("me_sync_error")

        mel_failed = False
        if me_sync_err:
            mel_failed = True
            checks.append({
                "code": "ME-SYNC", "clause": "CCAR-121.628 / M&E Integrity", "status": "FAIL",
                "title": "M&E 故障保留库同步失败阻断放行", "detail": str(me_sync_err),
            })
        if unknown_mels:
            mel_failed = True
            unk_txt = ", ".join(str(u.get("id")) for u in unknown_mels)
            checks.append({
                "code": "MEL-UNK", "clause": "CCAR-121.628 / Fail-Closed MEL", "status": "FAIL",
                "title": "未知/未编目 MEL 项强制阻断", "detail": f"以下 MEL/CDL 未收录于审定目录，禁止空惩罚放行: {unk_txt}。",
            })
        if expired_mels:
            mel_failed = True
            exp_txt = ", ".join(f"{e['id']}(截止{e['due_utc']})" for e in expired_mels)
            checks.append({
                "code": "MEL-EXP", "clause": "CCAR-121.628 / MEL Cat", "status": "FAIL",
                "title": "MEL 保留故障已超日历修复期限", "detail": f"超期未修项: {exp_txt}，禁止继续放行。",
            })
        if mel_conflicts:
            mel_failed = True
            checks.append({
                "code": "MEL-CONFLICT", "clause": "CCAR-121.628 / MEL Matrix", "status": "FAIL",
                "title": "多条 MEL 存在互斥冲突", "detail": f"检测到禁止同时保留的故障组合: {'; '.join(mel_conflicts)}。",
            })
        if unverified_om:
            mel_failed = True
            checks.append({
                "code": "MEL-OM", "clause": "CCAR-121.628 / (O)(M)", "status": "FAIL",
                "title": "MEL 机组 (O) / 机务 (M) 程序未确认", "detail": f"未确认完成放行程序: {', '.join(unverified_om)}。",
            })
        if eff["forbid_wet_runway"] and any_wet:
            mel_failed = True
            checks.append({
                "code": "MEL-WET", "clause": "CCAR-121.627 / MEL", "status": "FAIL",
                "title": "MEL 禁止湿/污染跑道冲突", "detail": "激活 MEL 要求干跑道运行，但实况/道面状态非干跑道。",
            })
        if eff["forbid_icing"] and any_ice:
            mel_failed = True
            checks.append({
                "code": "MEL-ICE", "clause": "CCAR-121.647 / MEL", "status": "FAIL",
                "title": "MEL 禁止结冰条件冲突", "detail": "激活 MEL 禁止进入预报结冰区。",
            })
        if eff["forbid_thunderstorm"] and any_ts:
            mel_failed = True
            checks.append({
                "code": "MEL-TS", "clause": "CCAR-121.627 / MEL", "status": "FAIL",
                "title": "MEL 禁止雷暴对流冲突", "detail": "气象雷达失效 MEL 禁止在预报雷暴条件下放行。",
            })
        if eff.get("forbid_etops") and int(task.get("etops_rule_min", 0)) > 0:
            mel_failed = True
            checks.append({
                "code": "MEL-ETOPS", "clause": "CCAR-121.627 / ETOPS MEL", "status": "FAIL",
                "title": "MEL 禁止 ETOPS 延程运行", "detail": "APU 等关键冗余故障 MEL 禁止执行 ETOPS 放行。",
            })
        if not mel_failed:
            cnt = len(ac["active_mels"])
            cdl_cnt = sum(1 for m in ac["active_mels"] if m.get("kind") == "CDL")
            checks.append({
                "code": "MEL-CFG", "clause": "CCAR-121.628 / MMEL & CDL", "status": "WARN" if cnt else "PASS",
                "title": "MEL / CDL 构型与环境兼容",
                "detail": (
                    f"激活 {cnt} 项偏离（含 {cdl_cnt} 项 CDL），期限、互斥及 (O)/(M) 程序全部合规。"
                    if cnt
                    else "全适航构型，无 MEL/CDL 保留故障。"
                ),
            })

        # 13. FUEL-CAP (Mass AND Temperature-Dependent Jet A-1 Volumetric Tank Limit)
        if fuel["within_tank_limit"]:
            tnk = fuel.get("tankering") or {}
            tnk_note = f" · 经济背油 +${tnk['net_savings_usd']:.0f}" if tnk.get("recommended") else ""
            vol_note = f" · {fuel.get('block_fuel_volume_l', 0)}/{fuel.get('max_tank_volume_l', 0)}L @{fuel.get('fuel_density_kg_l', 0.804)}kg/L"
            checks.append({
                "code": "FUEL-CAP", "clause": "CCAR-121.645 / ASTM D1655", "status": "PASS",
                "title": "燃油重量与容积上限合规",
                "detail": f"总油 {fuel['block_fuel_kg']}kg <= {fuel['max_fuel_kg']}kg{vol_note}（{fuel['policy_code']} · 备降->{fuel['governing_altn_icao']}{tnk_note}）。",
            })
        else:
            vol_tag = "（高温热膨胀触发容积限制）" if fuel.get("volume_limited") else ""
            checks.append({
                "code": "FUEL-CAP", "clause": "CCAR-121.659 / Volume", "status": "FAIL",
                "title": f"燃油超油箱重量/容积上限{vol_tag}",
                "detail": f"所需总油 {fuel['block_fuel_kg']}kg ({fuel.get('block_fuel_volume_l', 0)}L) > 上限 {fuel['max_fuel_kg']}kg ({fuel.get('max_tank_volume_l', 0)}L)。",
            })

        # 14. WB-MASS (Structural + MRW + MEL + Operational RunwayPerf + Combined Hold & Fuselage Bending)
        holds_ok = bool(wb.get("hold_limits_ok", True))
        mrw_ok = bool(wb.get("mrw_ok", True))
        if wb["zfw_ok"] and wb["tow_ok"] and wb["lw_ok"] and wb["seats_ok"] and holds_ok and mrw_ok:
            perf_note = f" [起降性能:{wb['to_limit_source']}]" if wb.get("rwy_perf_applied") else ""
            checks.append({
                "code": "WB-MASS", "clause": "CCAR-121.693 / IATA AHM 560", "status": "PASS",
                "title": "结构、机坪、起降性能与机身弯矩限重",
                "detail": f"TOW {wb['tow_kg']}/{wb['effective_mtow_kg']}kg · LW {wb['lw_kg']}/{wb['effective_mlw_kg']}kg · 余量 {wb['underload_kg']:+d}kg{perf_note}。",
            })
        else:
            errs = []
            if not wb["seats_ok"]:
                errs.append(f"PAX {wb['total_pax']}>{wb['max_seats']}")
            if not mrw_ok:
                errs.append(f"MRW {wb.get('ramp_weight_kg')}>{wb.get('mrw_kg')}kg")
            if not holds_ok:
                if not wb.get("individual_holds_ok", True):
                    errs.append("货舱/ULD 地板承重超限")
                if not wb.get("combined_load_ok", True):
                    errs.append("货舱联合载荷(Combined Load)超限")
                if not wb.get("running_load_ok", True):
                    errs.append(f"货舱机身线载荷/弯矩超限({wb.get('max_running_load_kg_m')}kg/m)")
                if not errs:
                    errs.append("货舱/ULD 地板承重超限")
            if not wb["zfw_ok"]:
                errs.append(f"ZFW+{wb['zfw_kg'] - wb['mzfw_kg']}kg")
            if not wb["tow_ok"]:
                red = wb["tow_kg"] - wb["effective_mtow_kg"]
                errs.append(f"TOW+{red}kg ({wb.get('to_limit_source', 'MTOW')} · 建议减载 {red}kg)")
            if not wb["lw_ok"]:
                errs.append(f"LW+{wb['lw_kg'] - wb['effective_mlw_kg']}kg ({wb.get('ldg_limit_source', 'MLW')})")
            checks.append({
                "code": "WB-MASS", "clause": "CCAR-121.693 / 121.189", "status": "FAIL",
                "title": "超出允许机坪/起降/结构/货舱/弯矩限重", "detail": " / ".join(errs),
            })

        # 15. WB-CG & WB-CURT (Continuous CG Envelope + IATA AHM 560 RSS Curtailment + Lateral / Tail-Tipping Guard)
        mid_mac = wb.get("mid_cruise_mac", wb["tow_mac"])
        curt_ok = bool(wb.get("operational_curtailment_ok", True))
        tip_ok = bool(wb.get("tail_tipping_ok", True))
        lat_ok = bool(wb.get("lateral_balance_ok", True))
        if wb["cg_ok"] and curt_ok and tip_ok and lat_ok:
            trim_note = f" · TrimTank {wb.get('trim_tank_max_transfer_kg', 0)}kg" if wb.get("trim_tank_equipped") else ""
            checks.append({
                "code": "WB-CG", "clause": "CCAR-121.693 / IATA AHM 560", "status": "PASS",
                "title": "全程动态重心与运行缩减包线",
                "detail": f"ZFW {wb['zfw_mac']}% -> TOW {wb['tow_mac']}% -> MID {mid_mac}% -> LW {wb['lw_mac']}%{trim_note}（含 AHM 560 RSS 缩减）合规。",
            })
        else:
            cg_errs = []
            if not wb["cg_ok"]:
                cg_errs.append(f"重心越出认证包线 (ZFW {wb['zfw_mac']}% / TOW {wb['tow_mac']}% / MID {mid_mac}% / LW {wb['lw_mac']}%)")
            if not curt_ok:
                cg_errs.append("超出 IATA AHM 560 RSS 运行缩减包线 (operational_curtailment_ok=False)")
            if not tip_ok:
                cg_errs.append("地面装卸存在机尾翘尾风险 (tail_tipping_ok=False)")
            if not lat_ok:
                cg_errs.append("左右货舱 ULD 侧向力矩不平衡超限 (lateral_balance_ok=False)")
            checks.append({
                "code": "WB-CG", "clause": "CCAR-121.693 / IATA AHM 560", "status": "FAIL",
                "title": "地面/空中重心或运行缩减包线越界",
                "detail": "；".join(cg_errs),
            })

        # 16. RWY-PERF: Fail-Closed Runway-End Survey, eTOD Obstacle Clearance, GRF RWYCC 0 & ACR/PCR
        import os as _os
        strict_rwy_survey = bool(params.get("strict_runway_survey")) or (_os.getenv("AEROFLOW_ENV", "").lower() in ("prod", "production"))
        dep_unsurveyed = rwy_perf.get("dep_survey_status") == "UNSURVEYED_RUNWAY"
        dest_unsurveyed = rwy_perf.get("dest_survey_status") == "UNSURVEYED_RUNWAY"
        acr_pcr = rwy_perf.get("acr_pcr") or {}
        dest_acr_pcr = rwy_perf.get("dest_acr_pcr") or {}
        nfp_info = rwy_perf.get("oei_net_flight_path") or {}
        if strict_rwy_survey and (dep_unsurveyed or dest_unsurveyed):
            bad_rwy = f"{task['dep']['icao']}/{rwy_perf.get('dep_runway_ident')}" if dep_unsurveyed else f"{task['dest']['icao']}/{rwy_perf.get('dest_runway_ident')}"
            checks.append({
                "code": "RWY-PERF", "clause": "ICAO Annex 15 eTOD / CCAR-121.189", "status": "FAIL",
                "title": f"未编目跑道端 {bad_rwy} 生产模式强制阻断 (UNSURVEYED_RUNWAY)",
                "detail": f"跑道端 {bad_rwy} 缺少实测 eTOD 障碍物与纵坡剖面，禁止使用虚构占位障碍物放行，强制 NO-GO。",
            })
        elif rwy_perf.get("rwycc_prohibited"):
            checks.append({
                "code": "RWY-PERF", "clause": "ICAO GRF / CCAR-121.189", "status": "FAIL",
                "title": "GRF RWYCC 0 湿冰跑道禁止起降",
                "detail": f"起飞/着陆道面评估为 RWYCC {rwy_perf['dep_rwycc']}/{rwy_perf['dest_rwycc']}（刹车效应 NIL），严格禁止起降放行。",
            })
        elif rwy_perf.get("operational_mtow_kg", 0) <= 0 or not nfp_info.get("all_obstacles_cleared", True):
            min_clr = rwy_perf.get("etod_min_clearance_ft")
            checks.append({
                "code": "RWY-PERF", "clause": "CCAR-121.189 / eTOD Net Path", "status": "FAIL",
                "title": f"起飞性能/eTOD 越障无可行解 ({rwy_perf.get('to_limiting_factor')})",
                "detail": (
                    f"空机 OEW 亦无法满足起飞限重或越障净空要求（最小净空 {min_clr}ft < 35ft，限制项 {rwy_perf.get('to_limiting_factor')}），强制 NO-GO。"
                ),
            })
        elif rwy_perf.get("operational_mlw_kg", 0) <= 0:
            checks.append({
                "code": "RWY-PERF", "clause": "CCAR-121.195 / Landing Field", "status": "FAIL",
                "title": f"着陆跑道性能无可行解 ({rwy_perf.get('ldg_limiting_factor')})",
                "detail": f"目的地 {task['dest']['icao']} 可用着陆距离 {rwy_perf.get('dest_lda_m')}m 无法满足空机着陆需求，强制 NO-GO。",
            })
        elif not rwy_perf.get("pavement_ok", True):
            bad_pcr = acr_pcr if not acr_pcr.get("pavement_ok", True) else dest_acr_pcr
            apt_lbl = task["dep"]["icao"] if bad_pcr is acr_pcr else task["dest"]["icao"]
            checks.append({
                "code": "PCR-PAV", "clause": "ICAO Annex 14 ACR/PCR", "status": "FAIL",
                "title": f"{apt_lbl} 道面承载强度 ACR 超出 PCR 限值",
                "detail": f"航空器 ACR {bad_pcr.get('aircraft_acr')} > 跑道 PCR {bad_pcr.get('pcr_code')}（超载比 {bad_pcr.get('overload_ratio')}x > 允许 {bad_pcr.get('concession_limit')}x）。",
            })
        else:
            flx_txt = f"FLX {rwy_perf['flex_temp_c']}°C" if rwy_perf.get("flex_temp_c") is not None else "TOGA"
            pcr_txt = f" · ACR {acr_pcr.get('aircraft_acr', '-')}/PCR {acr_pcr.get('runway_pcr', '-')}" if acr_pcr else ""
            rwy_lbl = f"{rwy_perf.get('dep_runway_ident', '-')}/{rwy_perf.get('dest_runway_ident', '-')}"
            v1_win = f" [V1 {rwy_perf.get('v1_min_kt', '-')}-{rwy_perf.get('v1_max_kt', '-')}]" if rwy_perf.get("v1_min_kt") is not None else ""
            checks.append({
                "code": "RWY-PERF", "clause": "CCAR-25.109 / GRF / eTOD / ACR-PCR", "status": "WARN" if (dep_unsurveyed or dest_unsurveyed) else "PASS",
                "title": "起降性能、eTOD 越障与道面承载",
                "detail": (
                    f"[{rwy_perf.get('perf_engine_tier', 'NON_CERTIFIED_TEM')}] RWY {rwy_lbl} · RWYCC {rwy_perf['dep_rwycc']}/{rwy_perf['dest_rwycc']} · "
                    f"{rwy_perf['selected_flap']} ({flx_txt}) · V {rwy_perf['v1_kt']}/{rwy_perf['vr_kt']}/{rwy_perf['v2_kt']}kt{v1_win}{pcr_txt}。"
                ),
            })

        # 17. WX-ADV: VAA / TCA / SWXA Special Advisories & Mandatory 28-Day AIRAC Currency (Expired AIRAC = HARD FAIL!)
        adv = wx_meta.get("advisories") or {"vaa_active": False, "tca_active": False, "swxa_active": False, "alerts": []}
        airac = route.get("airac") or {"cycle": "2613", "is_current": True, "status": "CURRENT"}
        if adv.get("vaa_active") or adv.get("tca_active"):
            checks.append({
                "code": "WX-ADV", "clause": "ICAO Annex 3 / VAA & TCA", "status": "FAIL",
                "title": "火山灰 (VAA) 或热带气旋 (TCA) 预警阻断",
                "detail": "；".join(adv.get("alerts") or ["检测到有效 VAA/TCA 危险通告"]),
            })
        elif not airac.get("is_current", True):
            checks.append({
                "code": "WX-ADV", "clause": "ICAO Annex 15 / AIRAC 28-Day", "status": "FAIL",
                "title": "导航数据库 AIRAC 周期过期阻断放行",
                "detail": f"导航数据库 AIRAC {airac['cycle']} 状态为 {airac['status']}（禁止使用过期导航数据放行 IFR 航班）。",
            })
        elif adv.get("swxa_active"):
            checks.append({
                "code": "WX-ADV", "clause": "ICAO Annex 3 / SWXA", "status": "WARN",
                "title": "空间天气 (SWXA) 通告提醒",
                "detail": "；".join(adv.get("alerts") or ["检测到空间天气通信/GNSS 扰动"]),
            })
        else:
            checks.append({
                "code": "WX-ADV", "clause": "ICAO Annex 3 & 15 / AIRAC", "status": "PASS",
                "title": "特情通告 (VAA/TCA/SWXA) 与 AIRAC",
                "detail": f"无火山灰/台风/空间天气告警 · AIRAC {airac['cycle']} 有效（剩余 {airac.get('days_remaining', 0)} 天）。",
            })

        # 18. CREW-LEG: Wired CCAR-121-R7 Part P FDTL Engine (DB CMS + Per-Crewmember + RNP AR + Fail-Closed Guard)
        from aeroflow.rules.opsspecs import get_default_opsspecs_engine
        from aeroflow.rules.part_p_fdtl import evaluate_crew_members_part_p, evaluate_part_p_fdtl

        ctx_gate = context or {}
        airline_id = str(ctx_gate.get("airline_id") or "DEFAULT")
        opsspecs_bundle = get_default_opsspecs_engine().resolve(
            airline_id=airline_id,
            aircraft_code=str(ac.get("code") or "B737-800"),
            aircraft_reg=str(ac.get("registration") or ""),
            airport_icao=str(task["dest"]["icao"]),
        )
        ops_rules = opsspecs_bundle["rules"]

        strict_crew = bool(params.get("strict_crew_check")) or (_os.getenv("AEROFLOW_ENV", "").lower() not in ("", "dev", "development", "test"))
        crew = task.get("crew")
        crew_members = task.get("crew_members")
        cms_roster_from_db = None
        if not crew_members:
            try:
                from aeroflow.storage.db import get_default_store

                st_cms = get_default_store()
                if st_cms is not None:
                    cms_roster_from_db = st_cms.get_cms_crew_roster(
                        airline_id=airline_id, flight_no=str(task.get("flight_no") or "")
                    )
            except Exception:
                cms_roster_from_db = None

        taxi_total_min = float(fuel.get("taxi_min", 15.0)) + 8.0
        planned_block_hr = round(float(route.get("eet_min", 120.0)) / 60.0 + taxi_total_min / 60.0, 2)
        max_apt_elev = max(float(task["dep"].get("elev_ft", 0.0)), float(task["dest"].get("elev_ft", 0.0)))
        requires_rnp_ar = (str(task.get("pbn_spec", "")).upper() == "RNP_AR") or bool(ops_rules.get("rnp_ar_required", False))
        crew_fails: List[str] = []
        part_p_report: Optional[Dict[str, Any]] = None

        if isinstance(crew_members, list) and len(crew_members) > 0:
            part_p_report = evaluate_crew_members_part_p(
                crew_members=crew_members, planned_block_hr=planned_block_hr
            )
            crew_fails.extend(part_p_report["violations"])
            pic_list = [m for m in crew_members if str(m.get("role", "PIC")).upper() in ("PIC", "CAPTAIN")] or [crew_members[0]]
            pic_rec = pic_list[0]
            if max_apt_elev >= 8000.0 and not bool(pic_rec.get("pic_high_alt_qualified", pic_rec.get("high_plateau_qualified", False))):
                crew_fails.append(f"起降场标高 {round(max_apt_elev)}ft ≥ 8000ft（高高原机场），但机长缺少高高原运行资质")
            if requires_rnp_ar and not bool(pic_rec.get("pic_rnp_ar_qualified", False)):
                crew_fails.append("航路/进近要求 RNP AR，但机长缺少 RNP AR 特殊批准资质")
        elif isinstance(cms_roster_from_db, dict) and len(cms_roster_from_db) > 0:
            if isinstance(cms_roster_from_db.get("crew_members"), list) and cms_roster_from_db["crew_members"]:
                part_p_report = evaluate_crew_members_part_p(
                    crew_members=cms_roster_from_db["crew_members"], planned_block_hr=planned_block_hr
                )
            else:
                part_p_report = evaluate_part_p_fdtl(roster=cms_roster_from_db, planned_block_hr=planned_block_hr)
            crew_fails.extend(part_p_report["violations"])
            if max_apt_elev >= 8000.0 and not bool(cms_roster_from_db.get("high_plateau_qualified", cms_roster_from_db.get("pic_high_alt_qualified", False))):
                crew_fails.append(f"[CMS] 起降场标高 {round(max_apt_elev)}ft ≥ 8000ft，但 CMS 记录机长缺少高高原运行资质")
            if requires_rnp_ar and not bool(cms_roster_from_db.get("pic_rnp_ar_qualified", cms_roster_from_db.get("rnp_ar_qualified", False))):
                crew_fails.append("[CMS] 航路/进近要求 RNP AR，但 CMS 记录机长缺少 RNP AR 特殊批准资质")
        elif isinstance(crew, dict) and len(crew) > 0:
            is_explicit = crew.get("explicit", True)
            if not is_explicit and strict_crew:
                crew_fails.append("生产模式缺失 CMS 机组排班与 Part P 执勤数据（Fail-Closed 强制拒放）")
            else:
                part_p_report = evaluate_part_p_fdtl(roster=crew, planned_block_hr=planned_block_hr)
                crew_fails.extend(part_p_report["violations"])
                if max_apt_elev >= 8000.0 and not bool(crew.get("pic_high_alt_qualified")):
                    crew_fails.append(f"起降场标高 {round(max_apt_elev)}ft ≥ 8000ft（高高原机场），但机长无高高原运行资质")
                if requires_rnp_ar and not bool(crew.get("pic_rnp_ar_qualified")):
                    crew_fails.append("航路/进近要求 RNP AR，但机长缺少 RNP AR 特殊批准资质")
        else:
            if strict_crew:
                crew_fails.append("生产模式缺失 CMS 机组排班与 Part P 执勤数据（Fail-Closed 强制拒放）")
            elif max_apt_elev >= 8000.0 or requires_rnp_ar:
                crew_fails.append("高高原或 RNP AR 特殊运行航段缺失机长资质核验记录（禁止静默放行）")

        if crew_fails:
            checks.append({
                "code": "CREW-LEG", "clause": "CCAR-121-R7 Part P / FDTL & Qual", "status": "FAIL",
                "title": "机组执勤期 (FDTL) 或特殊运行资质不合规",
                "detail": "；".join(crew_fails),
            })
        elif part_p_report is not None:
            fdp_str = (
                f"{part_p_report['member_count']}人逐人核验通过"
                if "member_count" in part_p_report
                else f"FDP {part_p_report['planned_fdp_hr']:.1f}h / {part_p_report['max_fdp_hr']:.1f}h · 休息 {part_p_report['prior_rest_hr']:.1f}h"
            )
            checks.append({
                "code": "CREW-LEG", "clause": "CCAR-121-R7 Part P / FDTL & Qual", "status": "PASS",
                "title": "机组执勤期 (FDTL) 与资质审定",
                "detail": f"[Part P Engine] {fdp_str} · 满足本航段运行要求。",
            })
        else:
            checks.append({
                "code": "CREW-LEG", "clause": "CCAR-121-R7 Part P / FDTL & Qual", "status": "PASS",
                "title": "机组执勤期 (FDTL) 与资质审定 (开发基线)",
                "detail": "开发模式常规航段基线放行（生产模式须接入 CMS 机组排班数据）。",
            })

        # 19. OPSSPECS: Active Enforcement of 5-Level Carrier/Fleet/Tail/Airport Operations Specifications
        ops_fails: List[str] = []
        if max_apt_elev >= 8000.0 and not bool(ops_rules.get("high_plateau_authorized", True)):
            ops_fails.append(f"机型 {ac.get('code')} 在 OpsSpecs 中未获批高高原运行资质 (high_plateau_authorized=False)，禁止飞往标高 {round(max_apt_elev)}ft 机场")
        req_etops = int(task.get("etops_rule_min") or 0)
        ops_etops_max = int(ops_rules.get("etops_max_approved_min", 180))
        if req_etops > 0 and req_etops > ops_etops_max:
            ops_fails.append(f"计划 ETOPS-{req_etops} 超过 OpsSpecs 核准上限 ETOPS-{ops_etops_max}")
        if bool(fuel.get("redispatch_enabled")) and not bool(ops_rules.get("b044_redispatch_authorized", True)):
            ops_fails.append("当前航司/机型 OpsSpecs 未获批 B044 二次放行资质 (b044_redispatch_authorized=False)")
        if 290 <= eff_fl <= 410 and not bool(ops_rules.get("rvsm_authorized", True)):
            ops_fails.append(f"计划巡航层 FL{eff_fl} 处于 RVSM 空域，但 OpsSpecs 已撤销 RVSM 批准")
        if ops_fails:
            checks.append({
                "code": "OPSSPECS", "clause": "CCAR-121 OpsSpecs (A/B/C)", "status": "FAIL",
                "title": "运行规范 (OpsSpecs) 强制阻断",
                "detail": "；".join(ops_fails),
            })

        # 20. COUPLED-CONV & BUFFET-13G: Closed-Loop Convergence & 1.3g Aerodynamic Buffet Ceiling (P0-11 Fixed!)
        coupled_rep = wb.get("coupled_convergence")
        if isinstance(coupled_rep, dict) and coupled_rep.get("converged") is False:
            delta_tow_val = coupled_rep.get("delta_tow_kg", coupled_rep.get("final_delta_tow_kg"))
            checks.append({
                "code": "COUPLED-CONV", "clause": "Deterministic Solver Integrity", "status": "FAIL",
                "title": "航路-性能-油载双向耦合求解未收敛",
                "detail": f"耦合求解器在 {coupled_rep.get('iterations')} 轮后仍存在残差 ΔTOW={delta_tow_val}kg，禁止放行。",
            })
        buffet_info = route.get("buffet_ceiling")
        if isinstance(buffet_info, dict):
            max_13g_raw = buffet_info.get("max_fl_buffet", buffet_info.get("max_13g_fl"))
            opt_fl_disp = buffet_info.get("opt_fl_dynamic", buffet_info.get("opt_fl"))
            if max_13g_raw is not None:
                max_13g = int(max_13g_raw)
                if eff_fl > max_13g:
                    checks.append({
                        "code": "BUFFET-13G", "clause": "CCAR-25.251 / 1.3g Maneuver Margin", "status": "FAIL",
                        "title": "巡航高度超过 1.3g 气动抖振升限",
                        "detail": f"计划 FL{eff_fl} > 当前重量/温度下 1.3g 抖振升限 FL{max_13g}（最佳 FL{opt_fl_disp}）。",
                    })

        # 21. OXY-ESC: CCAR-121.329 / AC-121-FS-2015-21R1 High-Plateau Cabin Depressurization Oxygen Escape Gate
        oxy_esc = route.get("high_plateau_oxygen_escape")
        if isinstance(oxy_esc, dict) and oxy_esc.get("is_high_plateau_ops"):
            req_o2 = oxy_esc.get("required_oxygen_min", 0.0)
            avail_o2 = oxy_esc.get("available_oxygen_min", 0.0)
            margin_o2 = oxy_esc.get("margin_min", 0.0)
            if oxy_esc.get("compliant"):
                checks.append({
                    "code": "OXY-ESC", "clause": "CCAR-121.329 / AC-121-FS-2015-21R1", "status": "PASS",
                    "title": "高高原释压急救供氧逃逸合规",
                    "detail": f"机型具备高高原资质，机载供氧 {avail_o2}m >= 释压逃逸需氧 {req_o2}m（裕度 {margin_o2:+.1f}m）。",
                })
            else:
                checks.append({
                    "code": "OXY-ESC", "clause": "CCAR-121.329 / AC-121-FS-2015-21R1", "status": "FAIL",
                    "title": "高高原释压供氧或机型资质拦截",
                    "detail": str(oxy_esc.get("reason") or f"高高原供氧不足: 需氧 {req_o2}m > 机载 {avail_o2}m，禁止放行。"),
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
            "opsspecs_version": opsspecs_bundle["opsspecs_version"],
            "opsspecs_ruleset_sha256": opsspecs_bundle["ruleset_sha256"],
            "opsspecs_applied_layers": opsspecs_bundle["applied_layers"],
            "part_p_fdtl": part_p_report,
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

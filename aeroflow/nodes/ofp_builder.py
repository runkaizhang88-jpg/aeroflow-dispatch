"""OFPBuilderNode — Compiles ARINC 633 OFP, multi-leg EFOB NAVLOG, vertical flight profile, ETP/RunwayPerf summary, and provenance ledger."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aeroflow.engine.types import DispatchNode


class OFPBuilderNode(DispatchNode):
    NODE_TYPE = "OFPBuilder"
    TITLE = "OFP 放行单编译"
    SUBTITLE = "OFP, Profile & Audit"
    CATEGORY = "Release & Analysis"
    STANDARD_REF = "CCAR-121.697 / 121.663 / ARINC 633"
    DESCRIPTION = "编译标准运行飞行计划（OFP）、逐航点燃油监控表（NAVLOG/EFOB）、纵剖面阶梯爬升/飘降数据与全链路溯源账本，供持久化归档与双签。"
    SPEC_NOTES = [
        "输出完整纵剖面轨迹（高度、阶梯爬升点、MORA 地形地板、单发飘降升限与 ETP 标记）。",
        "支持通过 /api/releases 写入 SQLite 持久化归档，并执行签派员 + 机长双签留痕。",
    ]
    WIDGET = "ofp_preview"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"},
        {"name": "rwy_perf", "type": "RWY_PERF", "label": "起降性能", "optional": True},
        {"name": "fuel_plan", "type": "FUEL_PLAN", "label": "燃油解算"},
        {"name": "loadsheet", "type": "LOADSHEET", "label": "载重平衡"},
        {"name": "compliance", "type": "COMPLIANCE", "label": "放行审定"},
    ]
    OUTPUTS = [{"name": "ofp_release", "type": "OFP_RELEASE", "label": "放行文件"}]
    PARAMS = [
        {"name": "pic_name", "label": "责任机长 (PIC)", "type": "string", "default": "CAPT. A. CHEN"},
        {"name": "remarks", "label": "签派运行备注", "type": "string", "default": "STANDARD IFR DISPATCH RELEASE"},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        route = inputs["route_nav"]
        rwy_perf = inputs.get("rwy_perf")
        fuel = inputs["fuel_plan"]
        wb = inputs["loadsheet"]
        comp = inputs["compliance"]

        utc_now = (context or {}).get("reference_utc") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        eh, em = divmod(route["eet_min"], 60)
        end_h, end_m = divmod(fuel["endurance_min"], 60)
        mel_str = ", ".join(m["id"] for m in ac["active_mels"]) if ac["active_mels"] else "NIL"
        altn2_icao = task["altn2"]["icao"] if task.get("altn2") else "NIL"
        to_altn_icao = task["takeoff_altn"]["icao"] if task.get("takeoff_altn") else "NIL"
        etp = route.get("etp") or {}
        step = route.get("step_climb") or {}

        navlog_enriched: List[Dict[str, Any]] = []
        efob = float(fuel["takeoff_fuel_kg"])
        total_trip = float(fuel["trip_kg"])
        climb_f = min(total_trip * 0.45, float(ac["performance"]["climb_fuel_kg"]) * ac["effective"]["cruise_burn_multiplier"])
        descent_f = min(total_trip * 0.15, float(ac["performance"]["descent_fuel_kg"]))
        cruise_f_rem = max(0.0, total_trip - climb_f - descent_f)

        cruise_legs = [lg for lg in route["navlog"] if lg["phase"] not in ("DEP", "CLB", "DEST")]
        cruise_dist_sum = sum(lg["leg_nm"] for lg in cruise_legs) or 1.0

        for lg in copy.deepcopy(route["navlog"]):
            if lg["phase"] == "DEP":
                leg_burn = 0.0
            elif lg["phase"] == "CLB":
                leg_burn = climb_f
            elif lg["phase"] == "DEST":
                leg_burn = descent_f
            else:
                leg_burn = cruise_f_rem * (lg["leg_nm"] / cruise_dist_sum)
            efob = max(0.0, efob - leg_burn)
            lg["leg_burn_kg"] = round(leg_burn)
            lg["efob_kg"] = round(efob)
            navlog_enriched.append(lg)

        nav_lines = [
            "  FIX     AWY     FL    TRK  TAS   GS   WIND   MORA   DIST   REM   ETE   CUM   BURN   EFOB",
            "  ----------------------------------------------------------------------------------------",
        ]
        for lg in navlog_enriched:
            ch, cm = divmod(int(lg["cum_min"]), 60)
            nav_lines.append(
                f"  {lg['fix']:<6}  {lg['airway']:<6}  {int(lg['fl']):>3}   {int(lg['trk']):03d}  "
                f"{int(lg['tas']):>3}  {int(lg['gs']):>3}  {int(lg['wind_comp']):>+4}  "
                f"{int(lg.get('mora_ft', 8000))//100:>4}  "
                f"{lg['leg_nm']:>5.1f} {lg['rem_nm']:>5.1f}  {int(lg['leg_min']):>3}m {ch:02d}:{cm:02d}  "
                f"{int(lg['leg_burn_kg']):>5}  {int(lg['efob_kg']):>5}"
            )

        rwy_line = (
            f"  RWY PERF: DEP {rwy_perf['dep_surface']} MTOW {rwy_perf['operational_mtow_kg']}kg ({rwy_perf['to_limiting_factor']}) | "
            f"DEST {rwy_perf['dest_surface']} MLW {rwy_perf['operational_mlw_kg']}kg ({rwy_perf['ldg_limiting_factor']})"
            if rwy_perf
            else "  RWY PERF: STRUCTURAL / MEL BASELINE (RunwayPerf node not attached)"
        )

        ofp_lines = [
            "==========================================================================================",
            f"  AEROFLOW OPERATIONAL FLIGHT PLAN & DISPATCH RELEASE v2.0   [{comp['decision']}]",
            "==========================================================================================",
            f"  FLT: {task['flight_no']:<10}  ACFT: {ac['code']} ({ac['registration']})  CI: {task['cost_index']:<3}  REF: {utc_now}",
            f"  DEP: {task['dep']['icao']}/{task['dep']['primary_rwy']}   DEST: {task['dest']['icao']}/{task['dest']['primary_rwy']}   ALTN1: {task['altn']['icao']}   ALTN2: {altn2_icao}   TO-ALTN: {to_altn_icao}",
            f"  MEL: {mel_str:<26}  PBN: {task.get('pbn_spec', 'RNAV1')}  RVSM: {'YES' if ac['effective'].get('rvsm_capable', True) else 'NO'}  MANIFEST: #{wb['manifest_hash'][:8]}",
            f"  ROUTE ({route.get('routing_mode', 'ATS')}): {route['airway_spec']}   DIST: {route['route_dist_nm']} NM   EET: {eh:02d}:{em:02d}",
            f"  PROFILE: FL{route['effective_fl']} ({step.get('summary', 'CONST')})  M{route['cruise_mach']:.2f}  WIND {route['wind_comp_kt']:+.0f}KT  GS {route['cruise_gs_kt']}KT",
            f"  ETP/OEI: {etp.get('etp_dist_from_dep_nm', 0)}NM ({etp.get('etp_divert_min', 0)}m)  DRIFT-DOWN FL{etp.get('oei_driftdown_ceiling_ft', 22000)//100}  MAX MORA {etp.get('max_enroute_mora_ft', 0)}FT",
            rwy_line,
            "------------------------------------------------------------------------------------------",
            "  FUEL SUMMARY (KG)                         WEIGHT & BALANCE SUMMARY (KG / %MAC)",
            f"  TRIP FUEL      : {fuel['trip_kg']:>6}  ({eh:02d}:{em:02d})         OEW   : {wb['oew_kg']:>6}   PAX  : {wb['total_pax']:>3}/{wb['max_seats']}",
            f"  CONTINGENCY    : {fuel['contingency_kg']:>6}  ({fuel['policy_code'][:10]})  PLD   : {wb['payload_kg']:>6}   CARGO: {wb['cargo_total_kg']:>5}",
            f"  ALTERNATE      : {fuel['alternate_kg']:>6}  ({fuel['governing_altn_icao']:<4} {fuel['governing_altn_eet_min']:>2}m)     ZFW   : {wb['zfw_kg']:>6} / {wb['mzfw_kg']} ({wb['zfw_mac']:>5.2f}%)",
            f"  FINAL RESERVE  : {fuel['final_reserve_kg']:>6}  (30m)           TOW   : {wb['tow_kg']:>6} / {wb['effective_mtow_kg']} ({wb['tow_mac']:>5.2f}%)",
            f"  MIN DISPATCH   : {fuel['min_takeoff_fuel_kg']:>6}                  LW    : {wb['lw_kg']:>6} / {wb['effective_mlw_kg']} ({wb['lw_mac']:>5.2f}%)",
            f"  EXTRA FUEL     : {fuel['extra_kg']:>6}                  TRIM  : {wb['stab_trim_units']:>4.1f}U   UNDERLOAD: {wb['underload_kg']:>+6}",
            f"  TAKEOFF FUEL   : {fuel['takeoff_fuel_kg']:>6}  (END {end_h:02d}:{end_m:02d})     LIMITING STAGE : {wb['limiting_weight']}",
            f"  TAXI FUEL      : {fuel['taxi_kg']:>6}                  BURN FACTOR    : x{fuel['total_burn_multiplier']:.3f} ({fuel['convergence_iterations']} IT)",
            f"  BLOCK FUEL     : {fuel['block_fuel_kg']:>6}  (MAX {fuel['max_fuel_kg']})",
            "------------------------------------------------------------------------------------------",
            *nav_lines,
            "------------------------------------------------------------------------------------------",
            f"  RELEASE AUTH   : {comp['dispatcher_id']}   |   PIC: {params.get('pic_name', 'PIC')}",
            f"  REMARKS        : {params.get('remarks', '-')}",
            "==========================================================================================",
        ]
        ofp_text = "\n".join(ofp_lines)

        ofp_obj = {
            "flight_no": task["flight_no"],
            "generated_utc": utc_now,
            "decision": comp["decision"],
            "verdict": comp["verdict"],
            "dep_icao": task["dep"]["icao"],
            "dest_icao": task["dest"]["icao"],
            "altn_icao": task["altn"]["icao"],
            "altn2_icao": task["altn2"]["icao"] if task.get("altn2") else None,
            "takeoff_altn_icao": task["takeoff_altn"]["icao"] if task.get("takeoff_altn") else None,
            "governing_altn_icao": fuel["governing_altn_icao"],
            "aircraft_code": ac["code"],
            "registration": ac["registration"],
            "manifest_hash": wb["manifest_hash"],
            "wind_source": route["wind_source"],
            "routing_mode": route.get("routing_mode"),
            "airway_spec": route.get("airway_spec"),
            "sid": route.get("sid"),
            "star": route.get("star"),
            "pbn_spec": task.get("pbn_spec", "RNAV1"),
            "rvsm_capable": ac["effective"].get("rvsm_capable", True),
            "cost_index": task["cost_index"],
            "cruise_mach": route["cruise_mach"],
            "effective_fl": route["effective_fl"],
            "step_climb": step,
            "etp": etp,
            "hazards": route.get("hazards"),
            "rwy_perf": rwy_perf,
            "redispatch_enabled": fuel.get("redispatch_enabled", False),
            "redispatch_saved_kg": fuel.get("redispatch_saved_kg", 0),
            "eet_min": route["eet_min"],
            "route_dist_nm": route["route_dist_nm"],
            "block_fuel_kg": fuel["block_fuel_kg"],
            "trip_fuel_kg": fuel["trip_kg"],
            "underload_kg": wb["underload_kg"],
            "tow_mac": wb["tow_mac"],
            "stab_trim_units": wb["stab_trim_units"],
            "active_mels": [m["id"] for m in ac["active_mels"]],
            "checks": comp["checks"],
            "navlog": navlog_enriched,
            "ofp_text": ofp_text,
        }

        return {
            "ofp_release": ofp_obj,
            "_kpi": [
                {"k": "RELEASE", "v": comp["decision"]},
                {"k": "BLOCK", "v": f"{fuel['block_fuel_kg']} kg"},
                {"k": "EET", "v": f"{eh:02d}:{em:02d}"},
                {"k": "EFOB DEST", "v": f"{navlog_enriched[-1]['efob_kg']} kg"},
            ],
            "_ui": ofp_obj,
            "_summary": f"{task['flight_no']} [{comp['decision']}] · BLOCK {fuel['block_fuel_kg']}kg · EET {eh:02d}:{em:02d}",
        }

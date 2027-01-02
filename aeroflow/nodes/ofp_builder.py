"""OFPBuilderNode v3.0 — Compiles ARINC 633 OFP, ICAO Doc 4444 FPL (Items 3-19), AFTN/ACARS Uplink, 2D Geo Map layers, Vertical Profile & Audit Ledger."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.icao_fpl import generate_icao_fpl


class OFPBuilderNode(DispatchNode):
    NODE_TYPE = "OFPBuilder"
    TITLE = "OFP 与 ICAO FPL 编译"
    SUBTITLE = "ARINC 633 · FPL · AFTN/ACARS"
    CATEGORY = "Release & Analysis"
    STANDARD_REF = "CCAR-121.697 / ARINC 633 / ICAO Doc 4444"
    DESCRIPTION = "编译工业级运行飞行计划（OFP）、逐航点真/磁航迹与 EFOB 领航日志、ICAO Doc 4444 FPL（编组 3–19）、AFTN/ACARS 上行报文及 2D 交互航图图层数据，支持 Ed25519 非对称双签归档与起飞后 Flight Following。"
    SPEC_NOTES = [
        "自动生成标准 ICAO FPL（含 PBN/RVSM 动态映射、中国米制 S1070 高度层及 FIR 飞越 EET）、AFTN 报头与 ACARS 上行文本。",
        "输出 2D 地理航图（ATS 航路、风羽、4D SIGMET/禁航区多边形、ETOPS/备降圈）及纵剖面轨迹供交互审阅。",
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
        airac = route.get("airac") or {"cycle": "2613", "status": "CURRENT"}

        navlog_enriched: List[Dict[str, Any]] = []
        efob = float(fuel["takeoff_fuel_kg"])
        total_trip = float(fuel["trip_kg"])
        climb_f = min(total_trip * 0.45, float(ac["performance"]["climb_fuel_kg"]) * ac["effective"]["cruise_burn_multiplier"])
        descent_f = min(total_trip * 0.15, float(ac["performance"]["descent_fuel_kg"]))
        cruise_f_rem = max(0.0, total_trip - climb_f - descent_f)

        cruise_legs = [lg for lg in route["navlog"] if lg["phase"] not in ("DEP", "CLB", "DEST")]
        cruise_dist_sum = sum(lg["leg_nm"] for lg in cruise_legs) or 1.0

        leg_burns_4d = fuel.get("leg_burns_kg") or []
        use_4d_burns = len(leg_burns_4d) == len(route["navlog"])
        for idx_lg, lg in enumerate(copy.deepcopy(route["navlog"])):
            if use_4d_burns:
                leg_burn = float(leg_burns_4d[idx_lg])
            elif lg["phase"] == "DEP":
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
            "  FIX     AWY     PT  FL    TT/MT    TAS   GS   WIND   MORA   DIST   REM   ETE   CUM   BURN   EFOB",
            "  ------------------------------------------------------------------------------------------------",
        ]
        for lg in navlog_enriched:
            ch, cm = divmod(int(lg["cum_min"]), 60)
            nav_lines.append(
                f"  {lg['fix']:<6}  {lg['airway']:<6}  {lg.get('path_terminator', 'TF'):<2}  {int(lg['fl']):>3}  "
                f"{int(lg['trk']):03d}/{int(lg.get('mag_trk', lg['trk'])):03d}  "
                f"{int(lg['tas']):>3}  {int(lg['gs']):>3}  {int(lg['wind_comp']):>+4}  "
                f"{int(lg.get('mora_ft', 8000))//100:>4}  "
                f"{lg['leg_nm']:>5.1f} {lg['rem_nm']:>5.1f}  {int(lg['leg_min']):>3}m {ch:02d}:{cm:02d}  "
                f"{int(lg['leg_burn_kg']):>5}  {int(lg['efob_kg']):>5}"
            )

        dep_rwy_disp = (rwy_perf or {}).get("dep_runway_ident") or task["dep"]["primary_rwy"]
        dest_rwy_disp = (rwy_perf or {}).get("dest_runway_ident") or task["dest"]["primary_rwy"]
        std_utc = str(task.get("std_utc") or utc_now)
        dof_utc = str(task.get("dof_utc") or std_utc[:10])
        fin_res_min = int(fuel.get("final_reserve_min") or 30)
        trim_label = str(wb.get("stab_trim_label") or f"{wb['stab_trim_units']:>4.1f}U")

        # Operational fuel sensitivity table (+1000kg TOW, +2000ft FL, +10kt headwind)
        sens_tow_1t = round(float(fuel["trip_kg"]) * float(ac["performance"].get("burn_sensitivity_per_1000kg", 0.02)))
        sens_fl_2k = round(float(fuel["trip_kg"]) * float(ac["performance"].get("fl_burn_penalty_per_1000ft", 0.014)) * 2.0)
        gs_ref = max(250.0, float(route.get("cruise_gs_kt", 450.0)))
        sens_hw_10kt = round(float(fuel["trip_kg"]) * (10.0 / gs_ref))
        fuel_sensitivity = {
            "plus_1000kg_tow_kg": sens_tow_1t,
            "plus_2000ft_fl_kg": sens_fl_2k,
            "plus_10kt_headwind_kg": sens_hw_10kt,
        }
        mel_procs: List[str] = list(ac.get("mel_procedures") or [])

        if rwy_perf:
            flx = f"FLX {rwy_perf['flex_temp_c']}C" if rwy_perf.get("flex_temp_c") is not None else "TOGA"
            rwy_line = (
                f"  RWY PERF: RWY {dep_rwy_disp}/{dest_rwy_disp} · RWYCC {rwy_perf['dep_rwycc']}/{rwy_perf['dest_rwycc']} · "
                f"{rwy_perf['selected_flap']} ({flx}) · V1/VR/V2 {rwy_perf['v1_kt']}/{rwy_perf['vr_kt']}/{rwy_perf['v2_kt']}KT · "
                f"MTOW {rwy_perf['operational_mtow_kg']}kg ({rwy_perf['to_limiting_factor']})"
            )
        else:
            rwy_line = "  RWY PERF: STRUCTURAL / MEL BASELINE (RunwayPerf node not attached)"

        fl_disp = route.get("flight_level_label") or f"FL{route['effective_fl']}"
        mel_proc_lines = (
            ["  MEL/CDL (O)/(M) PROCEDURES:"] + [f"    - {p}" for p in mel_procs[:6]]
            if mel_procs
            else []
        )
        ofp_lines = [
            "==================================================================================================",
            f"  AEROFLOW OPERATIONAL FLIGHT PLAN & DISPATCH RELEASE v10.0  [{comp['decision']}]",
            "==================================================================================================",
            f"  FLT: {task['flight_no']:<10}  DOF: {dof_utc}  STD: {std_utc}  ACFT: {ac['code']} ({ac['registration']})  CI: {task['cost_index']:<3}  PF: {ac['effective'].get('performance_factor_pct', 0.0):+.1f}%",
            f"  DEP: {task['dep']['icao']}/{dep_rwy_disp:<4}  DEST: {task['dest']['icao']}/{dest_rwy_disp:<4}  ALTN1: {task['altn']['icao']}  ALTN2: {altn2_icao}  TO-ALTN: {to_altn_icao}  REF: {utc_now}",
            f"  MEL/CDL: {mel_str:<22}  PBN: {task.get('pbn_spec', 'RNAV1')}  RVSM: {route.get('airspace_system', 'RVSM')}  AIRAC: {airac['cycle']}  MANIFEST: #{wb['manifest_hash'][:8]}",
            f"  ROUTE ({route.get('routing_mode', 'ATS')}): {route['airway_spec']}   DIST: {route['route_dist_nm']} NM   EET: {eh:02d}:{em:02d}   FEE: ${route.get('overflight_fee_usd', 0):.0f}",
            f"  PROFILE: {fl_disp} ({step.get('summary', 'CONST')})  M{route['cruise_mach']:.2f}  WIND {route['wind_comp_kt']:+.0f}KT  GS {route['cruise_gs_kt']}KT",
            f"  ETP/CFS: {etp.get('etp_dist_from_dep_nm', 0)}NM ({etp.get('etp_divert_min', 0)}m) · CFS {etp.get('cfs_fuel_required_kg', 0)}KG ({etp.get('cfs_governing_scenario', 'OEI')}) · DRIFT FL{etp.get('oei_driftdown_ceiling_ft', 22000)//100}",
            rwy_line,
            "--------------------------------------------------------------------------------------------------",
            "  FUEL SUMMARY (KG)                         WEIGHT & BALANCE SUMMARY (KG / %MAC)",
            f"  TRIP FUEL      : {fuel['trip_kg']:>6}  ({eh:02d}:{em:02d})         OEW   : {wb['oew_kg']:>6}   PAX  : {wb['total_pax']:>3}/{wb['max_seats']}",
            f"  CONTINGENCY    : {fuel['contingency_kg']:>6}  ({fuel['policy_code'][:10]})  PLD   : {wb['payload_kg']:>6}   CARGO: {wb['cargo_total_kg']:>5}",
            f"  ALTERNATE      : {fuel['alternate_kg']:>6}  ({fuel['governing_altn_icao']:<4} {fuel['governing_altn_eet_min']:>2}m)     ZFW   : {wb['zfw_kg']:>6} / {wb['mzfw_kg']} ({wb['zfw_mac']:>5.2f}%)",
            f"  FINAL RESERVE  : {fuel['final_reserve_kg']:>6}  ({fin_res_min:>2}m)           TOW   : {wb['tow_kg']:>6} / {wb['effective_mtow_kg']} ({wb['tow_mac']:>5.2f}%)",
            f"  MIN DISPATCH   : {fuel['min_takeoff_fuel_kg']:>6}                  MID   : {wb.get('mid_cruise_wt_kg', wb['lw_kg']):>6}          ({wb.get('mid_cruise_mac', wb['tow_mac']):>5.2f}%)",
            f"  EXTRA FUEL     : {fuel['extra_kg']:>6}                  LW    : {wb['lw_kg']:>6} / {wb['effective_mlw_kg']} ({wb['lw_mac']:>5.2f}%)",
            f"  TAKEOFF FUEL   : {fuel['takeoff_fuel_kg']:>6}  (END {end_h:02d}:{end_m:02d})     TRIM  : {trim_label:<7}  UNDERLOAD: {wb['underload_kg']:>+6}",
            f"  TAXI / APU     : {fuel['taxi_kg']:>6}                  LIMITING STAGE : {wb['limiting_weight']}",
            f"  BLOCK FUEL     : {fuel['block_fuel_kg']:>6}  (MAX {fuel['max_fuel_kg']})     BURN FACTOR    : x{fuel['total_burn_multiplier']:.3f} ({fuel['convergence_iterations']} IT)",
            f"  SENSITIVITY    : +1t TOW {sens_tow_1t:+d}kg | +2000ft {sens_fl_2k:+d}kg | +10kt HW {sens_hw_10kt:+d}kg",
            "--------------------------------------------------------------------------------------------------",
            *nav_lines,
            *mel_proc_lines,
            "--------------------------------------------------------------------------------------------------",
            f"  RELEASE AUTH   : {comp['dispatcher_id']}   |   PIC: {params.get('pic_name', 'PIC')}",
            "  FLIGHT DECK ACK: BLOCK FOB _____ KG | EXTRA CODE _____ | PIC SIGN ___________ | UTC _____",
            f"  REMARKS        : {params.get('remarks', '-')}",
            "==================================================================================================",
        ]
        ofp_text = "\n".join(ofp_lines)

        redisp_dp = fuel.get("redispatch_dp") or {}
        redispatch_summary = {
            "active": bool(fuel.get("redispatch_enabled") and redisp_dp.get("optimal_dp_fix")),
            "decision_point": redisp_dp.get("optimal_dp_fix"),
            "dest1_icao": task["redispatch_dest1"]["icao"] if task.get("redispatch_dest1") else None,
            "saved_kg": fuel.get("redispatch_saved_kg", 0),
        }

        ofp_obj: Dict[str, Any] = {
            "flight_no": task["flight_no"],
            "std_utc": std_utc,
            "dof_utc": dof_utc,
            "generated_utc": utc_now,
            "reference_utc": utc_now,
            "decision": comp["decision"],
            "verdict": comp["verdict"],
            "dep_icao": task["dep"]["icao"],
            "dest_icao": task["dest"]["icao"],
            "dep_fir": task["dep"].get("fir", ""),
            "dest_fir": task["dest"].get("fir", ""),
            "dep_plateau_class": task["dep"].get("plateau_class", "STANDARD"),
            "dest_plateau_class": task["dest"].get("plateau_class", "STANDARD"),
            "dep_runway": dep_rwy_disp,
            "dest_runway": dest_rwy_disp,
            "altn_icao": task["altn"]["icao"],
            "altn2_icao": task["altn2"]["icao"] if task.get("altn2") else None,
            "takeoff_altn_icao": task["takeoff_altn"]["icao"] if task.get("takeoff_altn") else None,
            "redispatch_dest1_icao": task["redispatch_dest1"]["icao"] if task.get("redispatch_dest1") else None,
            "governing_altn_icao": fuel["governing_altn_icao"],
            "dep": task["dep"],
            "dest": task["dest"],
            "altn": task["altn"],
            "altn2": task.get("altn2"),
            "aircraft_code": ac["code"],
            "registration": ac["registration"],
            "perf_model_source": (rwy_perf or {}).get("perf_model_source", "OPEN_TEM_POLAR"),
            "acr_pcr": (rwy_perf or {}).get("acr_pcr"),
            "manifest_hash": wb["manifest_hash"],
            "wind_source": route["wind_source"],
            "routing_algorithm": route.get("routing_algorithm", "4D_TIME_DEPENDENT_ASTAR"),
            "routing_mode": route.get("routing_mode"),
            "airway_spec": route.get("airway_spec"),
            "airway_string": route.get("airway_spec"),
            "sid": route.get("sid"),
            "star": route.get("star"),
            "approach": route.get("approach"),
            "pbn_spec": task.get("pbn_spec", "RNAV1"),
            "pbn_specs": ac["effective"].get("pbn_specs", ["RNAV5", "RNAV1", "RNP1"]),
            "rvsm_capable": ac["effective"].get("rvsm_capable", True),
            "airspace_system": route.get("airspace_system"),
            "assigned_meters": route.get("assigned_meters"),
            "flight_level_label": route.get("flight_level_label"),
            "metric_to_imperial_transition": route.get("metric_to_imperial_transition", False),
            "china_airspace": route.get("china_airspace"),
            "high_plateau_oxygen_escape": route.get("high_plateau_oxygen_escape"),
            "overflight_fee_usd": route.get("overflight_fee_usd", 0.0),
            "firs_crossed": route.get("firs_crossed", []),
            "atfm_delay_min": route.get("atfm_delay_min", 0),
            "atfm_sector_alerts": route.get("atfm_sector_alerts", []),
            "avoidance_applied": route.get("avoidance_applied", False),
            "airac": airac,
            "cost_index": task["cost_index"],
            "cruise_mach": route["cruise_mach"],
            "cruise_tas_kt": route["cruise_tas_kt"],
            "cruise_fl": route["effective_fl"],
            "effective_fl": route["effective_fl"],
            "step_climb": step,
            "etp": etp,
            "hazards": route.get("hazards"),
            "sigmets_for_map": route.get("sigmets_for_map", []),
            "restricted_for_map": route.get("restricted_for_map", []),
            "rwy_perf": rwy_perf,
            "redispatch_enabled": fuel.get("redispatch_enabled", False),
            "redispatch": redispatch_summary,
            "redispatch_dp": fuel.get("redispatch_dp"),
            "redispatch_saved_kg": fuel.get("redispatch_saved_kg", 0),
            "tankering": fuel.get("tankering"),
            "fuel_sensitivity": fuel_sensitivity,
            "eet_min": route["eet_min"],
            "endurance_min": fuel["endurance_min"],
            "route_dist_nm": route["route_dist_nm"],
            "taxi_fuel_kg": fuel["taxi_kg"],
            "trip_fuel_kg": fuel["trip_kg"],
            "contingency_fuel_kg": fuel["contingency_kg"],
            "alternate_fuel_kg": fuel["alternate_kg"],
            "final_reserve_min": fin_res_min,
            "final_reserve_kg": fuel["final_reserve_kg"],
            "extra_fuel_kg": fuel["extra_kg"],
            "takeoff_fuel_kg": fuel["takeoff_fuel_kg"],
            "block_fuel_kg": fuel["block_fuel_kg"],
            "fuel_temp_c": fuel.get("fuel_temp_c", 15.0),
            "fuel_density_kg_l": fuel.get("fuel_density_kg_l", 0.804),
            "block_fuel_volume_l": fuel.get("block_fuel_volume_l", 0),
            "max_tank_volume_l": fuel.get("max_tank_volume_l", 0),
            "volume_limited": fuel.get("volume_limited", False),
            "payload_kg": wb["payload_kg"],
            "zfw_kg": wb["zfw_kg"],
            "tow_kg": wb["tow_kg"],
            "lw_kg": wb["lw_kg"],
            "total_pax": wb["total_pax"],
            "underload_kg": wb["underload_kg"],
            "zfw_mac": wb["zfw_mac"],
            "tow_mac": wb["tow_mac"],
            "mid_cruise_mac": wb.get("mid_cruise_mac", wb["tow_mac"]),
            "lw_mac": wb["lw_mac"],
            "trim_tank_equipped": wb.get("trim_tank_equipped", False),
            "trim_tank_max_transfer_kg": wb.get("trim_tank_max_transfer_kg", 0),
            "stab_trim_units": wb["stab_trim_units"],
            "stab_trim_label": trim_label,
            "coupled_convergence": wb.get("coupled_convergence"),
            "active_mels": [m["id"] for m in ac["active_mels"]],
            "mel_procedures": mel_procs,
            "checks": comp["checks"],
            "navlog": navlog_enriched,
            "ofp_text": ofp_text,
        }

        # Compile ICAO Doc 4444 Flight Plan (Items 3-19), AFTN / ACARS uplink & ARINC 633-3 XML
        from aeroflow.occ.arinc633 import export_arinc633_xml

        fpl_bundle = generate_icao_fpl(ofp_obj)
        ofp_obj["icao_fpl"] = fpl_bundle["icao_fpl"]
        ofp_obj["aftn_message"] = fpl_bundle["aftn_message"]
        ofp_obj["acars_uplink"] = fpl_bundle["acars_uplink"]
        ofp_obj["fpl_items"] = fpl_bundle["items"]
        ofp_obj["arinc633_xml"] = export_arinc633_xml(ofp_obj)

        return {
            "ofp_release": ofp_obj,
            "_kpi": [
                {"k": "RELEASE", "v": comp["decision"]},
                {"k": "BLOCK", "v": f"{fuel['block_fuel_kg']} kg"},
                {"k": "EET", "v": f"{eh:02d}:{em:02d}"},
                {"k": "EFOB DEST", "v": f"{navlog_enriched[-1]['efob_kg']} kg"},
            ],
            "_ui": ofp_obj,
            "_summary": f"{task['flight_no']} [{comp['decision']}] · BLOCK {fuel['block_fuel_kg']}kg · EET {eh:02d}:{em:02d} · ARINC 633 / FPL READY",
        }

"""
RouteNavlogNode v3.0 — 4D Minimum-Cost Track (MCT) + Auto-Avoidance Rerouting,
China CAAC Metric RVSM (8900m-12500m) / Imperial RVSM, WMM-2025 True & Magnetic Tracks,
28-day AIRAC Validation, FIR Overflight Fees, 3-Scenario ETOPS CFS & High-Altitude Oxygen.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.adapters.open_meteo import project_wind_on_track
from aeroflow.data_store import load_airports, load_navdata_with_meta
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.airspace import (
    convert_fl_for_fir,
    evaluate_airac_cycle,
    magnetic_variation_deg,
    resolve_cruise_flight_level,
    true_to_magnetic_deg,
)
from aeroflow.physics.atmosphere import isa_temperature_c, mach_to_tas_kt, oat_c
from aeroflow.physics.china_airspace import (
    classify_point_fir,
    detect_metric_imperial_transitions,
    evaluate_high_plateau_oxygen_escape,
    resolve_china_metric_rvsm,
)
from aeroflow.physics.geodesy import NM_TO_KM, haversine_nm, initial_bearing_deg
from aeroflow.physics.navigation import (
    build_ats_route,
    check_airspace_and_sigmets,
    compute_etp_and_driftdown,
)
from aeroflow.physics.performance import (
    compute_1_3g_buffet_ceiling,
    compute_cost_index_cruise,
    optimize_step_climb,
)


class RouteNavlogNode(DispatchNode):
    NODE_TYPE = "RouteNavlog"
    TITLE = "4D 航路、RVSM 与 ETP"
    SUBTITLE = "4D A* · RAD/ATFM · ARINC 424"
    CATEGORY = "Navigation & Policy"
    STANDARD_REF = "ARINC 424 / CAAC Metric RVSM / WMM-2025 / ETOPS CFS"
    DESCRIPTION = "执行含 2D 矢量风场与 FIR 飞越费的 4D 最小成本（MCT）寻路及 4D SIGMET/NOTAM 自动绕飞，支持中国大陆米制 RVSM（8900m–12500m）与跨境公英制高度转换、WMM-2025 磁差、28 天 AIRAC 周期核验、3 场景 ETOPS 临界油量与高高原供氧校验。"
    SPEC_NOTES = [
        "4D MCT 寻路按各航段真实大圆航迹投影 2D 矢量风，支持单向航路与 NOTAM 临时禁航区动态注入。",
        "中国大陆起飞自动适配 CAAC 米制 RVSM（8900m–12500m），跨境进入国外 FIR 自动切换至英制 RVSM 高度层（如 FL351->FL350）。",
    ]
    WIDGET = "route_map"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "upper_air", "type": "UPPER_AIR", "label": "高空风温", "optional": True},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
    ]
    OUTPUTS = [{"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"}]
    PARAMS = [
        {"name": "airway_spec", "label": "备选航路串 (无匹配走廊时)", "type": "string", "default": "W40 A461 B208"},
        {"name": "enable_step_climb", "label": "启用阶梯爬升优化 (Step-Climb)", "type": "boolean", "default": True},
        {"name": "auto_avoid_hazards", "label": "启用 4D SIGMET/限飞区自动绕飞", "type": "boolean", "default": True},
        {"name": "use_metric_rvsm", "label": "中国空域自动适配米制 RVSM", "type": "boolean", "default": True},
    ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        return {"navdata_version": context.get("dataset_versions", {}).get("navdata", "")}

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ctx = context or {}
        ref_dt = ctx.get("reference_utc_dt") or utc_now()
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        upper_air = inputs.get("upper_air")
        notam_data = inputs.get("notam_data")
        navdata, nav_meta = load_navdata_with_meta()

        perf = ac["performance"]
        lim = ac["limits"]
        eff = ac["effective"]

        dep = task["dep"]
        dest = task["dest"]
        altn = task["altn"]
        altn2 = task.get("altn2")

        gc_nm = haversine_nm(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
        bearing = initial_bearing_deg(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
        dep_mag_var = magnetic_variation_deg(dep["lat"], dep["lon"], year=ref_dt.year + ref_dt.timetuple().tm_yday / 365.0)
        mag_bearing = true_to_magnetic_deg(bearing, dep_mag_var)

        # 1. Airspace RVSM Level Assignment (China CAAC Metric RVSM vs ICAO Imperial RVSM)
        planned_fl = int(task["cruise_fl"])
        fl_exceeds_mel = planned_fl > eff["max_cruise_fl"]
        rvsm_capable = bool(eff.get("rvsm_capable", True))
        use_metric = bool(params.get("use_metric_rvsm", True))
        if use_metric:
            fl_assign = resolve_cruise_flight_level(
                requested_fl=planned_fl,
                magnetic_track_deg=mag_bearing,
                dep_icao=dep["icao"],
                dest_icao=dest["icao"],
                max_cruise_fl=int(eff["max_cruise_fl"]),
                rvsm_capable=rvsm_capable,
            )
            actual_fl = int(fl_assign["assigned_fl"])
        else:
            actual_fl = min(planned_fl, int(eff["max_cruise_fl"]))
            fl_assign = {
                "airspace_system": "ICAO_IMPERIAL_RVSM",
                "direction": "EAST" if mag_bearing < 180 else "WEST",
                "assigned_fl": actual_fl,
                "assigned_meters": round(actual_fl * 30.48),
                "label": f"FL{actual_fl}",
                "step_fl": min(int(eff["max_cruise_fl"]), actual_fl + 20),
                "step_meters": round(min(int(eff["max_cruise_fl"]), actual_fl + 20) * 30.48),
                "metric_to_imperial_transition": False,
                "semicircular_ok": True,
            }
        alt_ft = actual_fl * 100.0

        # 2. Extract 4D Upper-Air Winds (2D vectors!), Shear, Tropopause & Live SIGMETs + NOTAM Restricted Polygons
        upper_air_connected = upper_air is not None
        upper_air_valid = bool(upper_air["is_valid"]) if upper_air_connected else True
        if upper_air_connected and upper_air_valid:
            avg_wind_kt = float(upper_air["avg_wind_comp_kt"])
            climb_wind_kt = float(upper_air.get("climb_wind_comp_kt", avg_wind_kt))
            descent_wind_kt = float(upper_air.get("descent_wind_comp_kt", avg_wind_kt))
            avg_isa_dev = float(upper_air["avg_isa_dev_c"])
            wind_source = upper_air["provenance"]["provider"]
            ua_by_fix = {s["ident"]: s for s in upper_air.get("samples", [])}
            wind_by_ident = {k: float(v["wind_comp_kt"]) for k, v in ua_by_fix.items()}
            wind_vec_by_ident = {
                k: (float(v["wind_dir_deg"]), float(v["wind_speed_kt"]))
                for k, v in ua_by_fix.items()
                if v.get("wind_dir_deg") is not None and v.get("wind_speed_kt") is not None
            }
            levels_by_fl = upper_air.get("levels_by_fl", {})
            active_sigmets = upper_air.get("sigmets", [])
        else:
            avg_wind_kt = float(task["wind_comp_kt"])
            climb_wind_kt = round(avg_wind_kt * 0.65, 1)
            descent_wind_kt = round(avg_wind_kt * 0.5, 1)
            avg_isa_dev = float(task["isa_dev_c"])
            wind_source = "schedule_default" if not upper_air_connected else "upper_air_unavailable"
            ua_by_fix = {}
            wind_by_ident = {}
            wind_vec_by_ident = {}
            levels_by_fl = {}
            active_sigmets = []

        # Convert active NOTAM airspace restrictions carrying polygons into 4D restricted zones (preserving valid_from/to!)
        notam_restricted_zones: List[Dict[str, Any]] = []
        for idx_n, an in enumerate((notam_data or {}).get("airspace_notams") or []):
            poly_pts = an.get("polygon") or []
            if len(poly_pts) >= 3:
                poly_dicts = [
                    {"lat": float(pt[0]), "lon": float(pt[1])} if isinstance(pt, (list, tuple)) else pt
                    for pt in poly_pts
                ]
                notam_restricted_zones.append(
                    {
                        "id": f"NOTAM-{an.get('icao', 'R')}-{idx_n + 1}",
                        "name": an.get("tag", "NOTAM RESTRICTED"),
                        "min_fl": int(an.get("min_fl", 0)),
                        "max_fl": int(an.get("max_fl", 999)),
                        "valid_from_utc": an.get("valid_from_utc"),
                        "valid_to_utc": an.get("valid_to_utc"),
                        "polygon": poly_dicts,
                    }
                )
        combined_restricted = list(navdata.get("restricted_airspace", [])) + notam_restricted_zones

        # Anchor 4D ETA hazard/CDR/ATFM routing clock on planned STD when specified
        from aeroflow.adapters.base import parse_iso_utc
        eta_anchor_dt = parse_iso_utc(task.get("std_utc")) or ref_dt

        # 3. 4D Minimum-Cost Track (MCT) + Auto-Avoidance Routing
        cruise_mach, ci_fl_burn_mult = compute_cost_index_cruise(perf, task["cost_index"], actual_fl, lim["opt_cruise_fl"])
        cruise_tas_kt = mach_to_tas_kt(cruise_mach, alt_ft, avg_isa_dev)
        climb_nm = float(perf["climb_dist_nm"])
        descent_nm = float(perf["descent_dist_nm"])

        ats = build_ats_route(
            dep,
            dest,
            navdata,
            climb_frac=climb_nm / max(gc_nm, 1.0),
            descent_frac=descent_nm / max(gc_nm, 1.0),
            cruise_fl=actual_fl,
            cruise_tas_kt=cruise_tas_kt,
            cost_index=float(task["cost_index"]),
            mtow_kg=float(eff["mtow_kg"]),
            reference_utc=eta_anchor_dt,
            wind_by_ident=wind_by_ident,
            wind_vec_by_ident=wind_vec_by_ident,
            active_sigmets=active_sigmets,
            extra_restricted_zones=notam_restricted_zones,
            auto_avoid_hazards=bool(params.get("auto_avoid_hazards", True)),
            max_cruise_fl=int(eff["max_cruise_fl"]),
            cruise_fuel_burn_kg_hr=float(perf["cruise_fuel_burn_kg_hr"]),
        )
        fixes = ats["fixes"]
        if ats["routing_mode"].startswith("ATS"):
            route_nm = ats["ats_dist_nm"]
            airway_str = ats["airway_string"]
        else:
            route_nm = round(gc_nm * float(task["route_factor"]), 1)
            airway_str = str(params.get("airway_spec") or "DCT")

        altn_route_nm = haversine_nm(dest["lat"], dest["lon"], altn["lat"], altn["lon"]) * 1.12
        altn2_route_nm = (
            haversine_nm(dest["lat"], dest["lon"], altn2["lat"], altn2["lon"]) * 1.12
            if altn2
            else None
        )

        # 4. Step-Climb Optimization (uses actual coupled TOW & honors discrete branch lock)
        coupled_tow = ctx.get("actual_tow_kg")
        force_no_step = bool(ctx.get("disable_step_climb", False))
        est_tow_kg = float(coupled_tow) if coupled_tow else (float(eff["oew_kg"]) + float(lim["mtow_kg"] - lim["oew_kg"]) * 0.68)
        step_plan = (
            optimize_step_climb(
                aircraft=ac,
                planned_fl=actual_fl,
                route_dist_nm=route_nm,
                est_tow_kg=est_tow_kg,
                avg_wind_kt=avg_wind_kt,
                levels_by_fl=levels_by_fl,
                track_deg=bearing,
                step_fl_override=int(fl_assign["step_fl"]) if int(fl_assign["step_fl"]) > actual_fl else None,
                force_disable=force_no_step,
            )
            if (bool(params.get("enable_step_climb", True)) and not force_no_step)
            else {
                "step_climb_recommended": False,
                "initial_fl": actual_fl,
                "step_fl": actual_fl,
                "step_at_frac": None,
                "est_fuel_saved_kg": 0,
                "summary": f"Constant {fl_assign['label']} (step-climb disabled)",
            }
        )

        cruise_oat = oat_c(alt_ft, avg_isa_dev)
        cruise_isa = isa_temperature_c(alt_ft)
        cruise_gs_kt = max(220.0, round(cruise_tas_kt + avg_wind_kt, 1))

        if route_nm <= climb_nm + descent_nm:
            ratio = route_nm / max(climb_nm + descent_nm, 1.0)
            cruise_nm = 0.0
            climb_min = float(perf["climb_time_min"]) * ratio
            descent_min = float(perf["descent_time_min"]) * ratio
            cruise_min = 0.0
        else:
            cruise_nm = route_nm - climb_nm - descent_nm
            climb_min = float(perf["climb_time_min"])
            descent_min = float(perf["descent_time_min"])
            cruise_min = (cruise_nm / cruise_gs_kt) * 60.0

        altn_gs_kt = max(250.0, 340.0 + avg_wind_kt * 0.5)
        altn_eet_min = max(15, round((altn_route_nm / altn_gs_kt) * 60.0 + 10.0))
        altn2_eet_min = (
            max(15, round((altn2_route_nm / altn_gs_kt) * 60.0 + 10.0))
            if altn2_route_nm is not None
            else None
        )

        navlog: List[Dict[str, Any]] = []
        cum_dist = 0.0
        cum_min = 0.0
        step_frac = step_plan.get("step_at_frac")
        step_fl = int(step_plan.get("step_fl", actual_fl))
        has_vertical_avoidance = bool(ats.get("vertical_transitions"))

        for idx, fix in enumerate(fixes):
            mvar = float(fix.get("mag_var_deg", dep_mag_var))
            if idx == 0:
                navlog.append(
                    {
                        "fix": fix["ident"], "phase": "DEP", "airway": fix.get("airway", "SID"),
                        "path_terminator": fix.get("path_terminator", "IF"), "fir": fix.get("fir", "DEFAULT"),
                        "fl": round(dep["elev_ft"] / 100.0), "trk": round(bearing),
                        "mag_trk": true_to_magnetic_deg(bearing, mvar), "mag_var": mvar,
                        "tas": 0, "gs": 0, "wind_comp": 0, "wind_dir_deg": round(bearing), "wind_speed_kt": 0,
                        "oat_c": round(oat_c(dep["elev_ft"], avg_isa_dev), 1),
                        "isa_dev_c": round(avg_isa_dev, 1),
                        "mora_ft": fix.get("mora_ft", 8000),
                        "leg_nm": 0.0, "cum_nm": 0.0, "rem_nm": round(route_nm, 1),
                        "leg_min": 0, "cum_min": 0, "lat": fix["lat"], "lon": fix["lon"],
                    }
                )
                continue

            prev = fixes[idx - 1]
            leg_nm = round(float(fix.get("leg_nm") or route_nm * (fix["frac"] - prev["frac"])), 1)
            cum_dist += leg_nm
            rem_nm = max(0.0, round(route_nm - cum_dist, 1))
            leg_trk = round(initial_bearing_deg(prev["lat"], prev["lon"], fix["lat"], fix["lon"]))
            leg_mag_trk = true_to_magnetic_deg(leg_trk, mvar)
            leg_eastbound = 0 <= (leg_mag_trk % 360.0) < 180.0

            ua_sample = ua_by_fix.get(fix["ident"])
            if ua_sample and ua_sample.get("wind_dir_deg") is not None and ua_sample.get("wind_speed_kt") is not None:
                leg_wind_dir = round(float(ua_sample["wind_dir_deg"])) % 360
                leg_wind_spd = round(float(ua_sample["wind_speed_kt"]))
                leg_wind = project_wind_on_track(leg_wind_dir, leg_wind_spd, leg_trk)
            else:
                leg_wind = float(ua_sample["wind_comp_kt"]) if ua_sample else avg_wind_kt
                leg_wind_dir = (leg_trk if leg_wind < 0 else (leg_trk + 180) % 360) % 360
                leg_wind_spd = round(abs(leg_wind))
            leg_isa_dev = float(ua_sample["isa_dev_c"]) if ua_sample else avg_isa_dev

            fix_fir = str(fix.get("fir") or "DEFAULT")
            if fix["phase"] == "CLB":
                leg_wind = climb_wind_kt if not ua_sample else leg_wind
                leg_fl = actual_fl
                leg_tas = round(cruise_tas_kt * 0.82)
                leg_gs = max(180, round(leg_tas + leg_wind * 0.7))
                leg_min = max(3, round((leg_nm / max(leg_gs, 160)) * 60.0 + 3.0))
            elif fix["phase"] == "DEST":
                leg_wind = descent_wind_kt if not ua_sample else leg_wind
                leg_fl = round(dest["elev_ft"] / 100.0)
                leg_tas = round(cruise_tas_kt * 0.78)
                leg_gs = max(180, round(leg_tas + leg_wind * 0.5))
                leg_min = max(4, round((leg_nm / max(leg_gs, 160)) * 60.0 + 3.0))
            else:
                # Preserve explicit 4D A* vertical hazard-avoidance FL instead of blindly overwriting with actual_fl!
                astar_leg_fl = int(fix.get("planned_fl") or actual_fl)
                if has_vertical_avoidance and astar_leg_fl != actual_fl:
                    raw_leg_fl = astar_leg_fl
                else:
                    raw_leg_fl = step_fl if (step_frac is not None and fix["frac"] >= step_frac and fix["phase"] != "DES") else actual_fl
                # Cross-border Metric <-> Imperial RVSM level transition using per-leg magnetic track direction
                if use_metric and fix_fir != "DEFAULT":
                    leg_fl = convert_fl_for_fir(raw_leg_fl, fix_fir, leg_eastbound, int(eff["max_cruise_fl"]), rvsm_capable)
                else:
                    leg_fl = raw_leg_fl
                leg_tas = round(mach_to_tas_kt(cruise_mach, leg_fl * 100.0, leg_isa_dev))
                leg_gs = max(200, round(leg_tas + leg_wind))
                leg_min = max(1, round((leg_nm / max(leg_gs, 150)) * 60.0))

            cum_min += leg_min
            navlog.append(
                {
                    "fix": fix["ident"], "phase": fix["phase"], "airway": fix.get("airway", airway_str.split()[0]),
                    "path_terminator": fix.get("path_terminator", "TF"), "fir": fix_fir,
                    "fl": leg_fl, "trk": leg_trk, "mag_trk": leg_mag_trk, "mag_var": mvar,
                    "tas": leg_tas, "gs": leg_gs,
                    "wind_comp": round(leg_wind), "wind_dir_deg": leg_wind_dir, "wind_speed_kt": leg_wind_spd,
                    "oat_c": round(oat_c(leg_fl * 100.0, leg_isa_dev), 1),
                    "isa_dev_c": round(leg_isa_dev, 1),
                    "mora_ft": fix.get("mora_ft", 8000),
                    "leg_nm": leg_nm, "cum_nm": round(cum_dist, 1), "rem_nm": rem_nm,
                    "leg_min": leg_min, "cum_min": round(cum_min),
                    "lat": fix["lat"], "lon": fix["lon"],
                }
            )

        total_eet_min = max(15, int(navlog[-1]["cum_min"])) if navlog else round(climb_min + cruise_min + descent_min)

        # 5. Full 4D Restricted Airspace (+ NOTAM polygons) & Live NOAA SIGMET Check (anchored on STD)
        hazard_check = check_airspace_and_sigmets(
            fixes=fixes,
            cruise_fl=actual_fl,
            restricted_zones=combined_restricted,
            active_sigmets=active_sigmets,
            reference_utc=eta_anchor_dt,
            navlog=navlog,
        )

        # 6. ETP, 3-Scenario ETOPS CFS (using actual coupled mass), Dynamic Energy OEI Drift-Down & High-Altitude Oxygen Check
        etp_info = compute_etp_and_driftdown(
            fixes=fixes,
            total_dist_nm=route_nm,
            avg_wind_comp_kt=avg_wind_kt,
            isa_dev_c=avg_isa_dev,
            aircraft=ac,
            max_mora_ft=int(ats["max_mora_ft"]),
            etops_rule_min=int(task.get("etops_rule_min", 0)),
            adequate_airports=load_airports(),
            est_tow_kg=est_tow_kg,
        )

        # 6b. Aerodynamic 1.3g Buffet-Onset Ceiling at initial cruise mass (TOC)
        est_toc_mass_kg = max(float(eff["oew_kg"]), est_tow_kg - float(perf.get("climb_fuel_kg", 1500.0)))
        buffet_info = compute_1_3g_buffet_ceiling(ac, est_toc_mass_kg, cruise_mach)

        # 6c. China National Airspace (10 CAAC FIRs, Metric RVSM, Border Transitions & CCAR-121.329 High-Plateau Oxygen Escape)
        china_firs_crossed: List[str] = []
        for fx in fixes:
            fir_info = classify_point_fir(float(fx["lat"]), float(fx["lon"]))
            fcode = str(fir_info.get("fir") or "INTL")
            if fcode not in china_firs_crossed:
                china_firs_crossed.append(fcode)
        in_china_fir = any(fc.startswith("Z") for fc in china_firs_crossed)
        china_metric_rvsm = resolve_china_metric_rvsm(actual_fl, bearing, in_china_fir=in_china_fir)
        border_transitions = detect_metric_imperial_transitions(fixes)
        ac_limits_for_o2 = {**ac.get("limits", {}), **eff}
        oxygen_escape = evaluate_high_plateau_oxygen_escape(
            route_waypoints=fixes,
            cruise_fl=actual_fl,
            aircraft_limits=ac_limits_for_o2,
            dep_airport=dep,
            dest_airport=dest,
        )
        china_airspace_info = {
            "firs_crossed": china_firs_crossed,
            "in_china_fir": in_china_fir,
            "metric_rvsm": china_metric_rvsm,
            "metric_imperial_transitions": border_transitions,
            "high_plateau_oxygen_escape": oxygen_escape,
        }

        # 7. 28-Day AIRAC Currency Validation
        airac_info = evaluate_airac_cycle(str(nav_meta.get("airac_cycle", "2613")), ref_dt)

        nav_prov = build_provenance(
            provider=nav_meta["provider"],
            mode=f"{ats['routing_mode']} (AIRAC {airac_info['cycle']} {airac_info['status']})",
            status="OK",
            fetched_at_utc=iso_utc(ref_dt),
            dataset_version=nav_meta["dataset_version"],
            content_sha256=nav_meta["content_sha256"],
            detail=f"{len(fixes)} fixes · {airway_str} · {fl_assign['label']} · Overflight ${ats['overflight_fee_usd']}",
        )

        route_nav = {
            "routing_algorithm": ats.get("routing_algorithm", "4D_TIME_DEPENDENT_ASTAR"),
            "routing_mode": ats["routing_mode"],
            "airway_spec": airway_str,
            "company_route": ats.get("company_route"),
            "corridor_pruned_count": int(ats.get("corridor_pruned_count", 0)),
            "sid": ats["sid"],
            "star": ats["star"],
            "approach": ats.get("approach"),
            "required_pbn": ats["required_pbn"],
            "max_mora_ft": ats["max_mora_ft"],
            "airspace_system": fl_assign["airspace_system"],
            "assigned_meters": fl_assign["assigned_meters"],
            "flight_level_label": fl_assign["label"],
            "metric_to_imperial_transition": fl_assign["metric_to_imperial_transition"],
            "china_airspace": china_airspace_info,
            "high_plateau_oxygen_escape": oxygen_escape,
            "airac": airac_info,
            "overflight_fee_usd": ats["overflight_fee_usd"],
            "firs_crossed": ats["firs_crossed"],
            "atfm_delay_min": ats.get("atfm_delay_min", 0),
            "atfm_sector_alerts": ats.get("atfm_sector_alerts", []),
            "rad_rules_checked": ats.get("rad_rules_checked", 0),
            "rad_rules_blocked": ats.get("rad_rules_blocked", []),
            "vertical_transitions": ats.get("vertical_transitions", []),
            "astar_expanded_states": ats.get("astar_expanded_states", 0),
            "avoidance_applied": ats["avoidance_applied"],
            "avoided_hazards": ats["avoided_hazards"],
            "dep": dep,
            "dest": dest,
            "altn": altn,
            "altn2": altn2,
            "redispatch_dest1": task.get("redispatch_dest1"),
            "gc_dist_nm": round(gc_nm, 1),
            "route_dist_nm": round(route_nm, 1),
            "route_dist_km": round(route_nm * NM_TO_KM, 1),
            "bearing_deg": round(bearing),
            "mag_bearing_deg": mag_bearing,
            "dep_mag_var_deg": dep_mag_var,
            "planned_fl": planned_fl,
            "effective_fl": actual_fl,
            "fl_exceeds_mel": fl_exceeds_mel,
            "buffet_ceiling": buffet_info,
            "step_climb": step_plan,
            "cost_index": task["cost_index"],
            "cruise_mach": cruise_mach,
            "cruise_oat_c": cruise_oat,
            "cruise_isa_c": cruise_isa,
            "cruise_tas_kt": round(cruise_tas_kt),
            "cruise_gs_kt": round(cruise_gs_kt),
            "wind_comp_kt": avg_wind_kt,
            "climb_wind_comp_kt": climb_wind_kt,
            "descent_wind_comp_kt": descent_wind_kt,
            "wind_source": wind_source,
            "upper_air_connected": upper_air_connected,
            "upper_air_valid": upper_air_valid,
            "ci_fl_burn_mult": ci_fl_burn_mult,
            "climb_min": round(climb_min),
            "cruise_min": round(cruise_min),
            "descent_min": round(descent_min),
            "eet_min": total_eet_min,
            "altn_dist_nm": round(altn_route_nm, 1),
            "altn_eet_min": altn_eet_min,
            "altn2_dist_nm": round(altn2_route_nm, 1) if altn2_route_nm is not None else None,
            "altn2_eet_min": altn2_eet_min,
            "etp": etp_info,
            "hazards": hazard_check,
            "sigmets_for_map": active_sigmets[:25],
            "restricted_for_map": combined_restricted,
            "fixes": fixes,
            "navlog": navlog,
        }

        h, m = divmod(total_eet_min, 60)
        return {
            "route_nav": route_nav,
            "_provenance": nav_prov,
            "_kpi": [
                {"k": "DIST / FL", "v": f"{route_nav['route_dist_nm']}NM · {fl_assign['label']}"},
                {"k": "EET / GS", "v": f"{h:02d}:{m:02d} / {route_nav['cruise_gs_kt']}kt"},
                {"k": "ETP / CFS", "v": f"{etp_info['etp_divert_min']}m / {etp_info['cfs_fuel_required_kg']}kg"},
                {"k": "4D HAZARD", "v": "REROUTED" if ats["avoidance_applied"] else ("CLEAR" if hazard_check["sigmet_clear"] else f"{len(hazard_check['sigmet_hits'])} HIT")},
            ],
            "_ui": {
                "dep": dep,
                "dest": dest,
                "altn": altn,
                "altn2": altn2,
                "etp": etp_info,
                "fixes": fixes,
                "route_dist_nm": route_nav["route_dist_nm"],
                "bearing_deg": route_nav["bearing_deg"],
                "mag_bearing_deg": mag_bearing,
                "cruise_mach": cruise_mach,
                "cruise_gs_kt": route_nav["cruise_gs_kt"],
                "eet_text": f"{h:02d}:{m:02d}",
                "altn_dist_nm": route_nav["altn_dist_nm"],
                "step_climb": step_plan,
                "hazards": hazard_check,
                "avoidance_applied": ats["avoidance_applied"],
                "overflight_fee_usd": ats["overflight_fee_usd"],
                "flight_level_label": fl_assign["label"],
            },
            "_summary": (
                f"{dep['icao']}->{dest['icao']} ({airway_str}) · {fl_assign['label']} · "
                f"{route_nav['route_dist_nm']}NM · EET {h:02d}:{m:02d} · Fee ${ats['overflight_fee_usd']:.0f}"
            ),
        }

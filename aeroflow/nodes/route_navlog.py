"""
RouteNavlogNode — ATS Airway Dijkstra routing, SID/STAR procedures, 4D ETA GFS winds,
Step-Climb profile optimization, Wind-Adjusted ETP & OEI Drift-Down, and Live SIGMET /
Restricted Airspace polygon intersection.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.data_store import load_navdata_with_meta
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import isa_temperature_c, mach_to_tas_kt, oat_c
from aeroflow.physics.geodesy import NM_TO_KM, haversine_nm, initial_bearing_deg
from aeroflow.physics.navigation import (
    build_ats_route,
    check_airspace_and_sigmets,
    compute_etp_and_driftdown,
)
from aeroflow.physics.performance import compute_cost_index_cruise, optimize_step_climb


class RouteNavlogNode(DispatchNode):
    NODE_TYPE = "RouteNavlog"
    TITLE = "航路、ETP 与纵剖面"
    SUBTITLE = "ATS Airway / ETP / Step-Climb"
    CATEGORY = "Navigation & Policy"
    STANDARD_REF = "ARINC 424 / ICAO Doc 7488 / ETOPS ETP"
    DESCRIPTION = "基于真实 ATS 航路网（Dijkstra 寻路 + SID/STAR）、4D 高空风温剖面、阶梯爬升（Step-Climb）优化、等时点（ETP）/单发飘降（Drift-Down）与实时 SIGMET/限飞区碰撞检测生成完整 NAVLOG。"
    SPEC_NOTES = [
        "优先采用 data/navdata/airways.json 真实航点/航路网计算航段、SID/STAR 与 MORA 地形安全高度。",
        "自动执行实时 NOAA SIGMET 多边形与受限空域相交检测，并输出 ETP 坐标与单发飘降高度余量。",
    ]
    WIDGET = "route_map"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "upper_air", "type": "UPPER_AIR", "label": "高空风温", "optional": True},
    ]
    OUTPUTS = [{"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"}]
    PARAMS = [
        {"name": "airway_spec", "label": "备选航路串 (无匹配走廊时)", "type": "string", "default": "W40 A461 B208"},
        {"name": "enable_step_climb", "label": "启用阶梯爬升优化 (Step-Climb)", "type": "boolean", "default": True},
    ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        return {"navdata_version": context.get("dataset_versions", {}).get("navdata", "")}

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        upper_air = inputs.get("upper_air")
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

        # 1. ATS Airway Graph Routing (Dijkstra) + SID/STAR + MORA
        climb_nm = float(perf["climb_dist_nm"])
        descent_nm = float(perf["descent_dist_nm"])
        ats = build_ats_route(
            dep,
            dest,
            navdata,
            climb_frac=climb_nm / max(gc_nm, 1.0),
            descent_frac=descent_nm / max(gc_nm, 1.0),
        )
        fixes = ats["fixes"]
        if ats["routing_mode"] == "ATS_AIRWAY_GRAPH":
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

        planned_fl = int(task["cruise_fl"])
        fl_exceeds_mel = planned_fl > eff["max_cruise_fl"]
        actual_fl = min(planned_fl, eff["max_cruise_fl"])
        alt_ft = actual_fl * 100.0

        # 2. Integrate 4D Upper-Air Winds & OAT (Climb / Cruise / Step-Climb / Descent)
        upper_air_connected = upper_air is not None
        upper_air_valid = bool(upper_air["is_valid"]) if upper_air_connected else True
        if upper_air_connected and upper_air_valid:
            avg_wind_kt = float(upper_air["avg_wind_comp_kt"])
            climb_wind_kt = float(upper_air.get("climb_wind_comp_kt", avg_wind_kt))
            descent_wind_kt = float(upper_air.get("descent_wind_comp_kt", avg_wind_kt))
            avg_isa_dev = float(upper_air["avg_isa_dev_c"])
            wind_source = upper_air["provenance"]["provider"]
            ua_by_fix = {s["ident"]: s for s in upper_air.get("samples", [])}
            levels_by_fl = upper_air.get("levels_by_fl", {})
            active_sigmets = upper_air.get("sigmets", [])
        else:
            avg_wind_kt = float(task["wind_comp_kt"])
            climb_wind_kt = round(avg_wind_kt * 0.65, 1)
            descent_wind_kt = round(avg_wind_kt * 0.5, 1)
            avg_isa_dev = float(task["isa_dev_c"])
            wind_source = "schedule_default" if not upper_air_connected else "upper_air_unavailable"
            ua_by_fix = {}
            levels_by_fl = {}
            active_sigmets = []

        # 3. Step-Climb Optimization
        est_tow_kg = float(lim["oew_kg"]) + float(lim["mtow_kg"] - lim["oew_kg"]) * 0.68
        step_plan = (
            optimize_step_climb(
                aircraft=ac,
                planned_fl=actual_fl,
                route_dist_nm=route_nm,
                est_tow_kg=est_tow_kg,
                avg_wind_kt=avg_wind_kt,
                levels_by_fl=levels_by_fl,
                track_deg=bearing,
            )
            if bool(params.get("enable_step_climb", True))
            else {
                "step_climb_recommended": False,
                "initial_fl": actual_fl,
                "step_fl": actual_fl,
                "step_at_frac": None,
                "est_fuel_saved_kg": 0,
                "summary": f"Constant FL{actual_fl} (step-climb disabled)",
            }
        )

        # 4. Cruise kinematics & segment-by-segment NAVLOG + Vertical Profile
        cruise_mach, ci_fl_burn_mult = compute_cost_index_cruise(
            perf, task["cost_index"], actual_fl, lim["opt_cruise_fl"]
        )
        cruise_oat = oat_c(alt_ft, avg_isa_dev)
        cruise_isa = isa_temperature_c(alt_ft)
        cruise_tas_kt = mach_to_tas_kt(cruise_mach, alt_ft, avg_isa_dev)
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

        for idx, fix in enumerate(fixes):
            if idx == 0:
                navlog.append(
                    {
                        "fix": fix["ident"], "phase": "DEP", "airway": fix.get("airway", "SID"),
                        "fl": round(dep["elev_ft"] / 100.0), "trk": round(bearing),
                        "tas": 0, "gs": 0, "wind_comp": 0, "oat_c": round(oat_c(dep["elev_ft"], avg_isa_dev), 1),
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

            ua_sample = ua_by_fix.get(fix["ident"])
            leg_wind = float(ua_sample["wind_comp_kt"]) if ua_sample else avg_wind_kt
            leg_isa_dev = float(ua_sample["isa_dev_c"]) if ua_sample else avg_isa_dev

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
                leg_fl = step_fl if (step_frac is not None and fix["frac"] >= step_frac and fix["phase"] != "DES") else actual_fl
                leg_tas = round(mach_to_tas_kt(cruise_mach, leg_fl * 100.0, leg_isa_dev))
                leg_gs = max(200, round(leg_tas + leg_wind))
                leg_min = max(1, round((leg_nm / max(leg_gs, 150)) * 60.0))

            cum_min += leg_min
            navlog.append(
                {
                    "fix": fix["ident"], "phase": fix["phase"], "airway": fix.get("airway", airway_str.split()[0]),
                    "fl": leg_fl, "trk": leg_trk, "tas": leg_tas, "gs": leg_gs,
                    "wind_comp": round(leg_wind), "oat_c": round(oat_c(leg_fl * 100.0, leg_isa_dev), 1),
                    "mora_ft": fix.get("mora_ft", 8000),
                    "leg_nm": leg_nm, "cum_nm": round(cum_dist, 1), "rem_nm": rem_nm,
                    "leg_min": leg_min, "cum_min": round(cum_min),
                    "lat": fix["lat"], "lon": fix["lon"],
                }
            )

        total_eet_min = max(15, int(navlog[-1]["cum_min"])) if navlog else round(climb_min + cruise_min + descent_min)

        # 5. Restricted Airspace & Live NOAA SIGMET Polygon Intersection
        hazard_check = check_airspace_and_sigmets(
            fixes=fixes,
            cruise_fl=actual_fl,
            restricted_zones=navdata.get("restricted_airspace", []),
            active_sigmets=active_sigmets,
        )

        # 6. ETP (Equal Time Point) & OEI Drift-Down Verification
        from aeroflow.data_store import load_airports
        etp_info = compute_etp_and_driftdown(
            fixes=fixes,
            total_dist_nm=route_nm,
            avg_wind_comp_kt=avg_wind_kt,
            isa_dev_c=avg_isa_dev,
            aircraft=ac,
            max_mora_ft=int(ats["max_mora_ft"]),
            etops_rule_min=int(task.get("etops_rule_min", 0)),
            adequate_airports=load_airports(),
        )

        nav_prov = build_provenance(
            provider=nav_meta["provider"],
            mode=f"{ats['routing_mode']} (AIRAC {nav_meta.get('airac_cycle', '2613')})",
            status="OK",
            fetched_at_utc=(context or {}).get("reference_utc") or iso_utc(utc_now()),
            dataset_version=nav_meta["dataset_version"],
            content_sha256=nav_meta["content_sha256"],
            detail=f"{len(fixes)} fixes · {airway_str} · MORA {ats['max_mora_ft']}ft",
        )

        route_nav = {
            "routing_mode": ats["routing_mode"],
            "airway_spec": airway_str,
            "sid": ats["sid"],
            "star": ats["star"],
            "required_pbn": ats["required_pbn"],
            "max_mora_ft": ats["max_mora_ft"],
            "dep": dep,
            "dest": dest,
            "altn": altn,
            "altn2": altn2,
            "gc_dist_nm": round(gc_nm, 1),
            "route_dist_nm": round(route_nm, 1),
            "route_dist_km": round(route_nm * NM_TO_KM, 1),
            "bearing_deg": round(bearing),
            "planned_fl": planned_fl,
            "effective_fl": actual_fl,
            "fl_exceeds_mel": fl_exceeds_mel,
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
            "fixes": fixes,
            "navlog": navlog,
        }

        h, m = divmod(total_eet_min, 60)
        return {
            "route_nav": route_nav,
            "_provenance": nav_prov,
            "_kpi": [
                {"k": "DIST / WAY", "v": f"{route_nav['route_dist_nm']} NM · {len(fixes)}pt"},
                {"k": "EET / GS", "v": f"{h:02d}:{m:02d} / {route_nav['cruise_gs_kt']}kt"},
                {"k": "ETP / OEI", "v": f"{etp_info['etp_divert_min']}m / FL{etp_info['oei_driftdown_ceiling_ft']//100}"},
                {"k": "SIGMET", "v": "CLEAR" if hazard_check["sigmet_clear"] else f"{len(hazard_check['sigmet_hits'])} HIT"},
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
                "cruise_mach": cruise_mach,
                "cruise_gs_kt": route_nav["cruise_gs_kt"],
                "eet_text": f"{h:02d}:{m:02d}",
                "altn_dist_nm": route_nav["altn_dist_nm"],
                "step_climb": step_plan,
                "hazards": hazard_check,
            },
            "_summary": f"{dep['icao']}->{dest['icao']} ({airway_str}) · {route_nav['route_dist_nm']}NM · EET {h:02d}:{m:02d} · ETP {etp_info['etp_divert_min']}m",
        }

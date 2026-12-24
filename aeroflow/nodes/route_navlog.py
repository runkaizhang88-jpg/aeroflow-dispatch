"""RouteNavlogNode — Computes ISA/Mach cruise kinematics and multi-leg spherical NAVLOG."""

from __future__ import annotations

from typing import Any, Dict, List

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import isa_temperature_c, mach_to_tas_kt, oat_c
from aeroflow.physics.geodesy import NM_TO_KM, build_route_fixes, haversine_nm, initial_bearing_deg
from aeroflow.physics.performance import compute_cost_index_cruise


class RouteNavlogNode(DispatchNode):
    NODE_TYPE = "RouteNavlog"
    TITLE = "航路与领航日志"
    SUBTITLE = "Route & Multi-Leg NAVLOG"
    CATEGORY = "Navigation & Policy"
    STANDARD_REF = "ICAO Doc 7488 / Spherical Navigation"
    DESCRIPTION = "结合 Cost Index、ISA 温差与大圆测地模型解算巡航马赫数、静温 OAT、真空速 TAS、地速 GS、预计空中时间 EET 与逐航段 NAVLOG。"
    SPEC_NOTES = [
        "巡航 TAS = Mach × 38.967854 × √(T_ISA + ΔISA + 273.15)。",
        "球面大圆插值生成 DEP → TOC → WP01 → WP02 → TOD → DEST 逐段航迹、距离与航时。",
        "备降航段采用 1.12 非直线系数估算备降飞行时间，传递至下游燃油迭代求解器。",
    ]
    WIDGET = "route_map"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
    ]
    OUTPUTS = [{"name": "route_nav", "type": "ROUTE_NAV", "label": "航路领航"}]
    PARAMS = [
        {"name": "airway_spec", "label": "航路串 (Route String)", "type": "string", "default": "W40 A461 B208"},
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        task = inputs["flight_task"]
        ac = inputs["aircraft"]
        perf = ac["performance"]
        lim = ac["limits"]
        eff = ac["effective"]

        dep = task["dep"]
        dest = task["dest"]
        altn = task["altn"]

        gc_nm = haversine_nm(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
        route_nm = gc_nm * float(task["route_factor"])
        bearing = initial_bearing_deg(dep["lat"], dep["lon"], dest["lat"], dest["lon"])

        altn_gc_nm = haversine_nm(dest["lat"], dest["lon"], altn["lat"], altn["lon"])
        altn_route_nm = altn_gc_nm * 1.12

        planned_fl = int(task["cruise_fl"])
        fl_exceeds_mel = planned_fl > eff["max_cruise_fl"]
        actual_fl = min(planned_fl, eff["max_cruise_fl"])
        alt_ft = actual_fl * 100.0

        cruise_mach, ci_fl_burn_mult = compute_cost_index_cruise(
            perf, task["cost_index"], actual_fl, lim["opt_cruise_fl"]
        )
        cruise_oat = oat_c(alt_ft, task["isa_dev_c"])
        cruise_isa = isa_temperature_c(alt_ft)
        cruise_tas_kt = mach_to_tas_kt(cruise_mach, alt_ft, task["isa_dev_c"])
        cruise_gs_kt = max(220.0, round(cruise_tas_kt + task["wind_comp_kt"], 1))

        climb_nm = float(perf["climb_dist_nm"])
        descent_nm = float(perf["descent_dist_nm"])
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

        total_eet_min = max(15, round(climb_min + cruise_min + descent_min))
        altn_gs_kt = max(250.0, 340.0 + task["wind_comp_kt"] * 0.5)
        altn_eet_min = max(15, round((altn_route_nm / altn_gs_kt) * 60.0 + 10.0))

        fixes = build_route_fixes(
            dep, dest, climb_nm / max(route_nm, 1.0), descent_nm / max(route_nm, 1.0)
        )

        # Build multi-leg navigation log skeleton (EFOB populated downstream by Fuel/OFP)
        navlog: List[Dict[str, Any]] = []
        cum_dist = 0.0
        cum_min = 0.0
        airway = str(params.get("airway_spec") or "DCT")
        for idx, fix in enumerate(fixes):
            if idx == 0:
                navlog.append(
                    {
                        "fix": fix["ident"],
                        "phase": "DEP",
                        "airway": "SID",
                        "fl": round(dep["elev_ft"] / 100.0),
                        "trk": round(bearing),
                        "tas": 0,
                        "gs": 0,
                        "wind_comp": 0,
                        "leg_nm": 0.0,
                        "rem_nm": round(route_nm, 1),
                        "leg_min": 0,
                        "cum_min": 0,
                        "lat": fix["lat"],
                        "lon": fix["lon"],
                    }
                )
                continue

            prev = fixes[idx - 1]
            frac_delta = fix["frac"] - prev["frac"]
            leg_nm = round(route_nm * frac_delta, 1)
            cum_dist += leg_nm
            rem_nm = max(0.0, round(route_nm - cum_dist, 1))
            leg_trk = round(initial_bearing_deg(prev["lat"], prev["lon"], fix["lat"], fix["lon"]))

            if fix["phase"] == "CLB":
                leg_min = round(climb_min)
                leg_tas = round(cruise_tas_kt * 0.82)
                leg_gs = round(leg_tas + task["wind_comp_kt"] * 0.7)
                leg_fl = actual_fl
                awy = "CLB"
            elif fix["phase"] == "DEST":
                leg_min = round(descent_min)
                leg_tas = round(cruise_tas_kt * 0.78)
                leg_gs = round(leg_tas + task["wind_comp_kt"] * 0.5)
                leg_fl = round(dest["elev_ft"] / 100.0)
                awy = "STAR"
            else:
                leg_gs = round(cruise_gs_kt)
                leg_tas = round(cruise_tas_kt)
                leg_min = max(1, round((leg_nm / max(leg_gs, 150)) * 60.0))
                leg_fl = actual_fl
                awy = airway.split()[0] if airway.split() else "DCT"

            cum_min += leg_min
            navlog.append(
                {
                    "fix": fix["ident"],
                    "phase": fix["phase"],
                    "airway": awy,
                    "fl": leg_fl,
                    "trk": leg_trk,
                    "tas": leg_tas,
                    "gs": leg_gs,
                    "wind_comp": round(task["wind_comp_kt"]),
                    "leg_nm": leg_nm,
                    "rem_nm": rem_nm,
                    "leg_min": leg_min,
                    "cum_min": round(cum_min),
                    "lat": fix["lat"],
                    "lon": fix["lon"],
                }
            )

        total_eet_min = max(15, int(navlog[-1]["cum_min"])) if navlog else total_eet_min

        route_nav = {
            "airway_spec": airway,
            "dep": dep,
            "dest": dest,
            "altn": altn,
            "gc_dist_nm": round(gc_nm, 1),
            "route_dist_nm": round(route_nm, 1),
            "route_dist_km": round(route_nm * NM_TO_KM, 1),
            "bearing_deg": round(bearing),
            "planned_fl": planned_fl,
            "effective_fl": actual_fl,
            "fl_exceeds_mel": fl_exceeds_mel,
            "cost_index": task["cost_index"],
            "cruise_mach": cruise_mach,
            "cruise_oat_c": cruise_oat,
            "cruise_isa_c": cruise_isa,
            "cruise_tas_kt": round(cruise_tas_kt),
            "cruise_gs_kt": round(cruise_gs_kt),
            "wind_comp_kt": task["wind_comp_kt"],
            "ci_fl_burn_mult": ci_fl_burn_mult,
            "climb_min": round(climb_min),
            "cruise_min": round(cruise_min),
            "descent_min": round(descent_min),
            "eet_min": total_eet_min,
            "altn_dist_nm": round(altn_route_nm, 1),
            "altn_eet_min": altn_eet_min,
            "fixes": fixes,
            "navlog": navlog,
        }

        h, m = divmod(total_eet_min, 60)
        return {
            "route_nav": route_nav,
            "_kpi": [
                {"k": "DIST", "v": f"{route_nav['route_dist_nm']} NM"},
                {"k": "EET", "v": f"{h:02d}:{m:02d}"},
                {"k": "MACH / GS", "v": f"M{cruise_mach:.2f} / {route_nav['cruise_gs_kt']}kt"},
                {"k": "OAT", "v": f"{cruise_oat:+.0f}°C"},
            ],
            "_ui": {
                "dep": dep,
                "dest": dest,
                "altn": altn,
                "fixes": fixes,
                "route_dist_nm": route_nav["route_dist_nm"],
                "bearing_deg": route_nav["bearing_deg"],
                "cruise_mach": cruise_mach,
                "cruise_gs_kt": route_nav["cruise_gs_kt"],
                "eet_text": f"{h:02d}:{m:02d}",
                "altn_dist_nm": route_nav["altn_dist_nm"],
            },
            "_summary": f"{dep['icao']}->{dest['icao']} · {route_nav['route_dist_nm']}NM · M{cruise_mach:.2f} · GS {route_nav['cruise_gs_kt']}kt · EET {h:02d}:{m:02d}",
        }

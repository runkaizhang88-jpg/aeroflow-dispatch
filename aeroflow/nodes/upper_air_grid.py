"""
UpperAirGridNode v3.0 — Real-world 9-Level 4D GFS upper-air wind, temperature aloft,
vertical wind shear (CAT risk), WMO tropopause height (850–100 hPa across Climb/Cruise/Step-Climb/Descent)
plus live NOAA International SIGMET polygons with shared What-If external snapshot isolation.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.adapters.noaa_awc import NOAAWeatherAdapter
from aeroflow.adapters.open_meteo import OpenMeteoUpperAirAdapter, project_wind_on_track
from aeroflow.data_store import load_navdata_with_meta
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import isa_temperature_c
from aeroflow.physics.geodesy import initial_bearing_deg
from aeroflow.physics.navigation import build_ats_route

_GFS_ADAPTER = OpenMeteoUpperAirAdapter(ttl_sec=900)
_SIGMET_ADAPTER = NOAAWeatherAdapter(ttl_sec=300)


class UpperAirGridNode(DispatchNode):
    NODE_TYPE = "UpperAirGrid"
    TITLE = "4D 高空风温与 SIGMET"
    SUBTITLE = "WAFS GRIB2 · PCHIP · SIGMET"
    CATEGORY = "Environment"
    STANDARD_REF = "WAFS 4D / Open-Meteo 9L GFS / NOAA ISIGMET"
    DESCRIPTION = "沿真实 ATS 航路按各点 ETA 拉取 9 层等压面（850–100 hPa）4D 风温、垂直风切变（CAT 晴空颠簸指数）与 WMO 对流层顶高度，并同步拉取全球实时国际 SIGMET 多边形。"
    SPEC_NOTES = [
        "9 层等压面覆盖 FL050 至 FL530（含 100 hPa 平流层底），输出航路垂直风切变（kt/kft）与对流层顶 FL。",
        "并发 What-If 场景通过上下文 external_snapshot 共享上游 GFS/SIGMET 拉取结果，避免重复外部请求放大。",
    ]
    WIDGET = "upper_air_panel"
    TIME_SENSITIVE = True

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型", "optional": True},
    ]
    OUTPUTS = [{"name": "upper_air", "type": "UPPER_AIR", "label": "高空风温"}]
    PARAMS = [
        {
            "name": "data_mode",
            "label": "高空数据源",
            "type": "select",
            "default": "LIVE_GFS",
            "options": [
                {"value": "LIVE_GFS", "label": "LIVE · Open-Meteo 9层 4D GFS + NOAA SIGMET"},
                {"value": "MANUAL_CONSTANT", "label": "MANUAL · 固定风分量/ISA 温差"},
            ],
        },
        {"name": "include_live_sigmet", "label": "同步拉取全球实时 SIGMET", "type": "boolean", "default": True},
        {"name": "manual_wind_kt", "label": "手工平均风 (+顺/-顶)", "type": "number", "default": -15, "min": -150, "max": 150, "step": 5, "unit": "kt"},
        {"name": "manual_isa_dev_c", "label": "手工 ISA 温差", "type": "number", "default": 0, "min": -25, "max": 25, "step": 1, "unit": "°C"},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ctx = context or {}
        ref_dt = ctx.get("reference_utc_dt") or utc_now()
        allow_live = bool(ctx.get("allow_live_fetch", True))
        force_refresh = bool(ctx.get("force_refresh_external", False))
        ext_snap: Dict[str, Any] = ctx.get("external_snapshot", {})

        task = inputs["flight_task"]
        ac = inputs.get("aircraft")
        fl = int(task["cruise_fl"])
        max_fl = int(ac["effective"]["max_cruise_fl"]) if ac else 410
        fl = min(fl, max_fl)

        dep, dest = task["dep"], task["dest"]
        trk = initial_bearing_deg(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
        navdata, _ = load_navdata_with_meta()
        ats = build_ats_route(dep, dest, navdata)
        all_fixes = ats["fixes"]
        local_trk_by_ident: Dict[str, float] = {}
        for i in range(1, len(all_fixes)):
            local_trk_by_ident[all_fixes[i]["ident"]] = initial_bearing_deg(
                all_fixes[i - 1]["lat"], all_fixes[i - 1]["lon"], all_fixes[i]["lat"], all_fixes[i]["lon"]
            )
        enr_fixes = [f for f in all_fixes if f["phase"] not in ("DEP", "DEST")]
        if not enr_fixes:
            enr_fixes = all_fixes

        total_est_min = max(45.0, (ats["ats_dist_nm"] / 450.0) * 60.0 + 20.0)
        pts_4d = [
            {
                "ident": f["ident"],
                "lat": f["lat"],
                "lon": f["lon"],
                "fl": fl,
                "local_trk": local_trk_by_ident.get(f["ident"], trk),
                "eta_offset_min": round(float(f["frac"]) * total_est_min, 1),
            }
            for f in enr_fixes
        ]
        if len(pts_4d) > 8:
            step = max(1, len(pts_4d) // 7)
            pts_4d = pts_4d[::step][:8]

        mode = str(params.get("data_mode", "LIVE_GFS")).upper()
        include_sig = bool(params.get("include_live_sigmet", True))

        sigmets: List[Dict[str, Any]] = []
        sigmet_prov = None
        if mode == "LIVE_GFS" and include_sig:
            if "noaa_sigmets" in ext_snap and not force_refresh:
                sig_resp = ext_snap["noaa_sigmets"]
            else:
                sig_resp = _SIGMET_ADAPTER.fetch_active_sigmets(allow_live=allow_live, force_refresh=force_refresh)
                ext_snap["noaa_sigmets"] = sig_resp
            sigmets = sig_resp.get("sigmets", [])
            sigmet_prov = sig_resp.get("provenance")

        if mode == "LIVE_GFS":
            step_cands = [c for c in (fl - 40, fl - 20, fl, fl + 20) if 200 <= c <= max_fl]
            gfs_snap_key = f"gfs9l:{fl}:{step_cands}:{[(round(p['lat'], 2), round(p['lon'], 2)) for p in pts_4d]}"
            if gfs_snap_key in ext_snap and not force_refresh:
                resp = ext_snap[gfs_snap_key]
            else:
                resp = _GFS_ADAPTER.fetch_route_winds(
                    pts_4d,
                    fl,
                    ref_dt,
                    allow_live=allow_live,
                    force_refresh=force_refresh,
                    step_levels=step_cands,
                )
                ext_snap[gfs_snap_key] = resp
            prov = resp["provenance"]
            samples = resp["samples"]
            if prov["status"] != "OK" or not samples:
                grid = {
                    "data_status": "UNAVAILABLE",
                    "is_valid": False,
                    "cruise_fl": fl,
                    "avg_wind_comp_kt": 0.0,
                    "climb_wind_comp_kt": 0.0,
                    "descent_wind_comp_kt": 0.0,
                    "avg_oat_c": isa_temperature_c(fl * 100),
                    "avg_isa_dev_c": 0.0,
                    "max_wind_shear_kt_kft": 0.0,
                    "cat_risk": "UNKNOWN",
                    "avg_tropopause_fl": 380,
                    "samples": [],
                    "climb_profile": [],
                    "descent_profile": [],
                    "levels_by_fl": {},
                    "sigmets": sigmets,
                    "sigmet_count": len(sigmets),
                    "provenance": prov,
                }
                return {
                    "upper_air": grid,
                    "_provenance": prov,
                    "_kpi": [{"k": "SOURCE", "v": "GFS 9L 4D"}, {"k": "STATUS", "v": "UNAVAILABLE"}],
                    "_ui": grid,
                    "_summary": f"[UNAVAILABLE] {prov['detail']}",
                }

            enriched: List[Dict[str, Any]] = []
            for s in samples:
                fix_trk = local_trk_by_ident.get(s.get("ident", ""), trk)
                comp = project_wind_on_track(s["wind_dir_deg"], s["wind_speed_kt"], fix_trk)
                isa_t = isa_temperature_c(fl * 100)
                enriched.append({**s, "track_deg": round(fix_trk), "wind_comp_kt": comp, "isa_dev_c": round(s["oat_c"] - isa_t, 1)})

            climb_prof = resp.get("climb_profile", [])
            descent_prof = resp.get("descent_profile", [])
            dep_seg_trk = local_trk_by_ident.get(all_fixes[1]["ident"], trk) if len(all_fixes) >= 2 else trk
            dest_seg_trk = local_trk_by_ident.get(all_fixes[-1]["ident"], trk) if len(all_fixes) >= 2 else trk
            climb_comp = (
                round(sum(project_wind_on_track(c["wind_dir_deg"], c["wind_speed_kt"], dep_seg_trk) for c in climb_prof) / len(climb_prof), 1)
                if climb_prof
                else 0.0
            )
            descent_comp = (
                round(sum(project_wind_on_track(c["wind_dir_deg"], c["wind_speed_kt"], dest_seg_trk) for c in descent_prof) / len(descent_prof), 1)
                if descent_prof
                else 0.0
            )

            avg_comp = round(sum(s["wind_comp_kt"] for s in enriched) / len(enriched), 1)
            avg_oat = round(sum(s["oat_c"] for s in enriched) / len(enriched), 1)
            avg_isa = round(sum(s["isa_dev_c"] for s in enriched) / len(enriched), 1)
            max_shear = round(max((float(s.get("wind_shear_kt_kft", 0.0)) for s in enriched), default=0.0), 2)
            avg_trop = round(sum(int(s.get("tropopause_fl", 380)) for s in enriched) / len(enriched))
            cat_risk = "HIGH" if max_shear >= 6.0 else ("MOD" if max_shear >= 4.0 else "LOW")

            grid = {
                "data_status": "VALID",
                "is_valid": True,
                "cruise_fl": fl,
                "forecast_time_utc": resp.get("forecast_time_utc"),
                "avg_wind_comp_kt": avg_comp,
                "climb_wind_comp_kt": climb_comp,
                "descent_wind_comp_kt": descent_comp,
                "avg_oat_c": avg_oat,
                "avg_isa_dev_c": avg_isa,
                "max_wind_shear_kt_kft": max_shear,
                "cat_risk": cat_risk,
                "avg_tropopause_fl": avg_trop,
                "samples": enriched,
                "climb_profile": climb_prof,
                "descent_profile": descent_prof,
                "levels_by_fl": resp.get("levels_by_fl", {}),
                "sigmets": sigmets,
                "sigmet_count": len(sigmets),
                "sigmet_provenance": sigmet_prov,
                "provenance": prov,
            }
            return {
                "upper_air": grid,
                "_provenance": prov,
                "_kpi": [
                    {"k": "SOURCE", "v": "4D GFS 9L"},
                    {"k": "AVG WIND", "v": f"{avg_comp:+.0f} kt"},
                    {"k": "CAT / TROP", "v": f"{cat_risk} · FL{avg_trop}"},
                    {"k": "SIGMETS", "v": f"{len(sigmets)} ACT"},
                ],
                "_ui": grid,
                "_summary": f"4D GFS 9L FL{fl} · Avg {avg_comp:+.1f}kt · Shear {max_shear}kt/kft ({cat_risk}) · Trop FL{avg_trop} · {len(sigmets)} SIGMETs",
            }

        m_wind = float(params.get("manual_wind_kt") or 0)
        m_isa = float(params.get("manual_isa_dev_c") or 0)
        oat = round(isa_temperature_c(fl * 100) + m_isa, 1)
        prov = build_provenance(
            provider="manual_upper_air",
            mode="MANUAL",
            status="VALID",
            fetched_at_utc=iso_utc(ref_dt),
            observed_at_utc=iso_utc(ref_dt),
            dataset_version=f"MANUAL-UA-FL{fl}",
            detail=f"Manual constant wind {m_wind:+.0f}kt, ISA {m_isa:+.0f}C",
        )
        grid = {
            "data_status": "VALID",
            "is_valid": True,
            "cruise_fl": fl,
            "avg_wind_comp_kt": m_wind,
            "climb_wind_comp_kt": round(m_wind * 0.65, 1),
            "descent_wind_comp_kt": round(m_wind * 0.5, 1),
            "avg_oat_c": oat,
            "avg_isa_dev_c": m_isa,
            "max_wind_shear_kt_kft": 0.0,
            "cat_risk": "LOW",
            "avg_tropopause_fl": 380,
            "samples": [
                {
                    "ident": f["ident"],
                    "fl": fl,
                    "wind_dir_deg": round(trk) if m_wind < 0 else round((trk + 180) % 360),
                    "wind_speed_kt": abs(m_wind),
                    "wind_comp_kt": m_wind,
                    "oat_c": oat,
                    "isa_dev_c": m_isa,
                    "wind_shear_kt_kft": 0.0,
                    "tropopause_fl": 380,
                }
                for f in pts_4d
            ],
            "climb_profile": [],
            "descent_profile": [],
            "levels_by_fl": {},
            "sigmets": [],
            "sigmet_count": 0,
            "provenance": prov,
        }
        return {
            "upper_air": grid,
            "_provenance": prov,
            "_kpi": [
                {"k": "SOURCE", "v": "MANUAL"},
                {"k": "FL", "v": f"FL{fl}"},
                {"k": "AVG WIND", "v": f"{m_wind:+.0f} kt"},
                {"k": "OAT", "v": f"{oat:+.0f}°C"},
            ],
            "_ui": grid,
            "_summary": f"MANUAL FL{fl} · Wind {m_wind:+.0f}kt · OAT {oat:+.1f}°C",
        }

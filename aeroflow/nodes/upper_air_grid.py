"""
UpperAirGridNode — Real-world 8-Level 4D GFS upper-air wind & temperature aloft
(850/700/500/400/300/250/200/150 hPa across Climb/Cruise/Step-Climb/Descent)
plus live NOAA International SIGMET hazard polygons.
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
    SUBTITLE = "GFS 8-Level 4D + SIGMET"
    CATEGORY = "Environment"
    STANDARD_REF = "WAFS 4D / Open-Meteo GFS / NOAA ISIGMET"
    DESCRIPTION = "沿真实 ATS 航路采样点按各点 ETA 拉取 8 层等压面（850–150 hPa）4D 演进风温（覆盖爬升、巡航、阶梯爬升与下降段），并同步拉取全球实时国际 SIGMET 危险天气区。"
    SPEC_NOTES = [
        "8 层等压面矢量插值：覆盖 FL050 爬升段至 FL445 高空急流，支持阶梯爬升候选层风场对比。",
        "4D 时间演进：按每个航路点预计飞越时刻（Departure UTC + ETE）插值逐时 GFS 预报。",
        "直连 NOAA AWC 国际 SIGMET 接口（isigmet），为下游 RouteNavlog 提供真实颠簸/结冰/雷暴多边形碰撞校核。",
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
                {"value": "LIVE_GFS", "label": "LIVE · Open-Meteo 8层 4D GFS + NOAA SIGMET"},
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

        task = inputs["flight_task"]
        ac = inputs.get("aircraft")
        fl = int(task["cruise_fl"])
        max_fl = int(ac["effective"]["max_cruise_fl"]) if ac else 410
        fl = min(fl, max_fl)

        dep, dest = task["dep"], task["dest"]
        trk = initial_bearing_deg(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
        navdata, _ = load_navdata_with_meta()
        ats = build_ats_route(dep, dest, navdata)
        enr_fixes = [f for f in ats["fixes"] if f["phase"] not in ("DEP", "DEST")]
        if not enr_fixes:
            enr_fixes = ats["fixes"]

        # Assign per-fix estimated ETA offset (minutes from reference_utc) for 4D space-time interpolation
        total_est_min = max(45.0, (ats["ats_dist_nm"] / 450.0) * 60.0 + 20.0)
        pts_4d = [
            {
                "ident": f["ident"],
                "lat": f["lat"],
                "lon": f["lon"],
                "fl": fl,
                "eta_offset_min": round(float(f["frac"]) * total_est_min, 1),
            }
            for f in enr_fixes
        ]
        # Limit to max 8 sample coordinates for fast batched GFS query
        if len(pts_4d) > 8:
            step = max(1, len(pts_4d) // 7)
            pts_4d = pts_4d[::step][:8]

        mode = str(params.get("data_mode", "LIVE_GFS")).upper()
        include_sig = bool(params.get("include_live_sigmet", True))

        sigmets: List[Dict[str, Any]] = []
        sigmet_prov = None
        if mode == "LIVE_GFS" and include_sig:
            sig_resp = _SIGMET_ADAPTER.fetch_active_sigmets(allow_live=allow_live, force_refresh=force_refresh)
            sigmets = sig_resp.get("sigmets", [])
            sigmet_prov = sig_resp.get("provenance")

        if mode == "LIVE_GFS":
            step_cands = [c for c in (fl, fl + 20) if c <= max_fl]
            resp = _GFS_ADAPTER.fetch_route_winds(
                pts_4d,
                fl,
                ref_dt,
                allow_live=allow_live,
                force_refresh=force_refresh,
                step_levels=step_cands,
            )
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
                    "_kpi": [{"k": "SOURCE", "v": "GFS 4D"}, {"k": "STATUS", "v": "UNAVAILABLE"}],
                    "_ui": grid,
                    "_summary": f"[UNAVAILABLE] {prov['detail']}",
                }

            enriched: List[Dict[str, Any]] = []
            for s in samples:
                comp = project_wind_on_track(s["wind_dir_deg"], s["wind_speed_kt"], trk)
                isa_t = isa_temperature_c(fl * 100)
                enriched.append({**s, "track_deg": round(trk), "wind_comp_kt": comp, "isa_dev_c": round(s["oat_c"] - isa_t, 1)})

            climb_prof = resp.get("climb_profile", [])
            descent_prof = resp.get("descent_profile", [])
            climb_comp = (
                round(sum(project_wind_on_track(c["wind_dir_deg"], c["wind_speed_kt"], trk) for c in climb_prof) / len(climb_prof), 1)
                if climb_prof
                else 0.0
            )
            descent_comp = (
                round(sum(project_wind_on_track(c["wind_dir_deg"], c["wind_speed_kt"], trk) for c in descent_prof) / len(descent_prof), 1)
                if descent_prof
                else 0.0
            )

            avg_comp = round(sum(s["wind_comp_kt"] for s in enriched) / len(enriched), 1)
            avg_oat = round(sum(s["oat_c"] for s in enriched) / len(enriched), 1)
            avg_isa = round(sum(s["isa_dev_c"] for s in enriched) / len(enriched), 1)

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
                    {"k": "SOURCE", "v": "4D GFS 8L"},
                    {"k": "AVG WIND", "v": f"{avg_comp:+.0f} kt"},
                    {"k": "CLB / DES", "v": f"{climb_comp:+.0f}/{descent_comp:+.0f}"},
                    {"k": "SIGMETS", "v": f"{len(sigmets)} ACT"},
                ],
                "_ui": grid,
                "_summary": f"4D GFS FL{fl} · Avg {avg_comp:+.1f}kt · OAT {avg_oat:+.1f}°C · {len(sigmets)} global SIGMETs",
            }

        # Manual constant profile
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
            "samples": [
                {
                    "ident": f["ident"],
                    "fl": fl,
                    "wind_dir_deg": round(trk) if m_wind < 0 else round((trk + 180) % 360),
                    "wind_speed_kt": abs(m_wind),
                    "wind_comp_kt": m_wind,
                    "oat_c": oat,
                    "isa_dev_c": m_isa,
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

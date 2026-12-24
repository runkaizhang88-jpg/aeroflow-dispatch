"""
UpperAirGridNode — Real-world GFS pressure-level upper-air wind & temperature aloft
fetched live from Open-Meteo (400/300/250/200 hPa) along the flight route.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.adapters.open_meteo import OpenMeteoUpperAirAdapter, project_wind_on_track
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import isa_temperature_c
from aeroflow.physics.geodesy import build_route_fixes, initial_bearing_deg

_GFS_ADAPTER = OpenMeteoUpperAirAdapter(ttl_sec=900)


class UpperAirGridNode(DispatchNode):
    NODE_TYPE = "UpperAirGrid"
    TITLE = "高空风温网格"
    SUBTITLE = "GFS Upper-Air Winds"
    CATEGORY = "Environment"
    STANDARD_REF = "WAFS / Open-Meteo GFS Pressure Levels"
    DESCRIPTION = "按计划航路采样航点拉取真实 GFS 等压面（400/300/250/200 hPa）高空风向风速与静温 OAT，按各航段真航迹投影计算真实顶顺风分量。"
    SPEC_NOTES = [
        "LIVE_GFS 模式直连 Open-Meteo GFS 等压面预报，在标准气压面间采用矢量 (u, v) 插值至精确巡航高度层 FL。",
        "航段风投影：W_comp = -V_wind · cos(θ_wind - TRK)，正值顺风，负值顶风。",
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
                {"value": "LIVE_GFS", "label": "LIVE · Open-Meteo GFS 等压面风温"},
                {"value": "MANUAL_CONSTANT", "label": "MANUAL · 固定风分量/ISA 温差"},
            ],
        },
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
        if ac:
            fl = min(fl, int(ac["effective"]["max_cruise_fl"]))

        dep, dest = task["dep"], task["dest"]
        trk = initial_bearing_deg(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
        fixes = build_route_fixes(dep, dest, 0.2, 0.2)
        enr_fixes = [f for f in fixes if f["phase"] not in ("DEP", "DEST")]

        mode = str(params.get("data_mode", "LIVE_GFS")).upper()
        if mode == "LIVE_GFS":
            resp = _GFS_ADAPTER.fetch_route_winds(
                enr_fixes, fl, ref_dt, allow_live=allow_live, force_refresh=force_refresh
            )
            prov = resp["provenance"]
            samples = resp["samples"]
            if prov["status"] != "OK" or not samples:
                grid = {
                    "data_status": "UNAVAILABLE",
                    "is_valid": False,
                    "cruise_fl": fl,
                    "avg_wind_comp_kt": 0.0,
                    "avg_oat_c": isa_temperature_c(fl * 100),
                    "avg_isa_dev_c": 0.0,
                    "samples": [],
                    "provenance": prov,
                }
                return {
                    "upper_air": grid,
                    "_provenance": prov,
                    "_kpi": [{"k": "SOURCE", "v": "GFS"}, {"k": "STATUS", "v": "UNAVAILABLE"}],
                    "_ui": grid,
                    "_summary": f"[UNAVAILABLE] {prov['detail']}",
                }

            enriched: List[Dict[str, Any]] = []
            for s in samples:
                comp = project_wind_on_track(s["wind_dir_deg"], s["wind_speed_kt"], trk)
                isa_t = isa_temperature_c(fl * 100)
                enriched.append({**s, "track_deg": round(trk), "wind_comp_kt": comp, "isa_dev_c": round(s["oat_c"] - isa_t, 1)})

            avg_comp = round(sum(s["wind_comp_kt"] for s in enriched) / len(enriched), 1)
            avg_oat = round(sum(s["oat_c"] for s in enriched) / len(enriched), 1)
            avg_isa = round(sum(s["isa_dev_c"] for s in enriched) / len(enriched), 1)

            grid = {
                "data_status": "VALID",
                "is_valid": True,
                "cruise_fl": fl,
                "forecast_time_utc": resp.get("forecast_time_utc"),
                "avg_wind_comp_kt": avg_comp,
                "avg_oat_c": avg_oat,
                "avg_isa_dev_c": avg_isa,
                "samples": enriched,
                "provenance": prov,
            }
            return {
                "upper_air": grid,
                "_provenance": prov,
                "_kpi": [
                    {"k": "SOURCE", "v": "LIVE GFS"},
                    {"k": "FL", "v": f"FL{fl}"},
                    {"k": "AVG WIND", "v": f"{avg_comp:+.0f} kt"},
                    {"k": "AVG OAT", "v": f"{avg_oat:+.0f}°C"},
                ],
                "_ui": grid,
                "_summary": f"GFS FL{fl} · Avg Wind {avg_comp:+.1f}kt · OAT {avg_oat:+.1f}°C ({len(enriched)} fixes)",
            }

        # Manual constant upper-air profile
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
                for f in enr_fixes
            ],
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

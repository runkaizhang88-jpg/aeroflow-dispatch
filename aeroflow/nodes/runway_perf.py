"""RunwayPerfNode — Takeoff & Landing Runway Performance (Field Length, 2nd-Seg Climb, Obstacles, Contaminated Runway)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.takeoff_landing import solve_runway_performance


class RunwayPerfNode(DispatchNode):
    NODE_TYPE = "RunwayPerf"
    TITLE = "起降性能计算"
    SUBTITLE = "Takeoff & Landing Perf"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-25.121 / CCAR-121.189 / 121.195"
    DESCRIPTION = "综合跑道可用长度（TORA/LDA）、密度高度、跑道坡度、道面污染（干/湿/积雪/积水）、二段爬升梯度与障碍物净空，计算实际受限最大起飞重量（Perf-MTOW）与着陆重量（Perf-MLW）。"
    SPEC_NOTES = [
        "输出 Operational MTOW = min(结构限重, MEL限重, 场地长度限重, 二段爬升限重, 障碍物限重)。",
        "支持接入 WeightBalance 与 ReleaseGate，替代单纯结构/MEL限重校验。",
    ]
    WIDGET = "rwy_perf_panel"

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
    ]
    OUTPUTS = [{"name": "rwy_perf", "type": "RWY_PERF", "label": "起降性能"}]
    PARAMS = [
        {
            "name": "dep_surface",
            "label": "起飞道面状态",
            "type": "select",
            "default": "AUTO",
            "options": [
                {"value": "AUTO", "label": "AUTO · 按 METAR 自动判定 (DRY/WET)"},
                {"value": "DRY", "label": "DRY · 干跑道"},
                {"value": "WET", "label": "WET · 湿跑道"},
                {"value": "COMPACTED_SNOW", "label": "COMPACTED_SNOW · 压实雪道面"},
                {"value": "STANDING_WATER", "label": "STANDING_WATER · 积水污染跑道"},
            ],
        },
        {
            "name": "dest_surface",
            "label": "着陆道面状态",
            "type": "select",
            "default": "AUTO",
            "options": [
                {"value": "AUTO", "label": "AUTO · 按 METAR 自动判定 (DRY/WET)"},
                {"value": "DRY", "label": "DRY · 干跑道"},
                {"value": "WET", "label": "WET · 湿跑道"},
                {"value": "COMPACTED_SNOW", "label": "COMPACTED_SNOW · 压实雪道面"},
                {"value": "STANDING_WATER", "label": "STANDING_WATER · 积水污染跑道"},
            ],
        },
        {"name": "dep_slope_pct", "label": "起飞跑道坡度 (+上坡/-下坡)", "type": "number", "default": 0.0, "min": -2.0, "max": 2.0, "step": 0.2, "unit": "%"},
        {"name": "obstacle_height_ft", "label": "起飞净空障碍物高度", "type": "number", "default": 0, "min": 0, "max": 2000, "step": 50, "unit": "ft"},
        {"name": "obstacle_dist_m", "label": "障碍物距跑道端距离", "type": "number", "default": 4000, "min": 500, "max": 15000, "step": 500, "unit": "m"},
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
        notam = inputs.get("notam_data") or {"by_airport": {}}
        by_apt = notam.get("by_airport", {})

        perf = solve_runway_performance(
            aircraft=ac,
            dep_apt=task["dep"],
            dest_apt=task["dest"],
            dep_wx=wx["dep"],
            dest_wx=wx["dest"],
            dep_notam=by_apt.get(task["dep"]["icao"]),
            dest_notam=by_apt.get(task["dest"]["icao"]),
            dep_surface=str(params.get("dep_surface", "AUTO")),
            dest_surface=str(params.get("dest_surface", "AUTO")),
            dep_slope_pct=float(params.get("dep_slope_pct") or 0.0),
            obstacle_height_ft=float(params.get("obstacle_height_ft") or 0.0),
            obstacle_dist_m=float(params.get("obstacle_dist_m") or 4000.0),
        )

        return {
            "rwy_perf": perf,
            "_kpi": [
                {"k": "PERF MTOW", "v": f"{perf['operational_mtow_kg']} kg"},
                {"k": "TO LIMIT", "v": perf["to_limiting_factor"]},
                {"k": "PERF MLW", "v": f"{perf['operational_mlw_kg']} kg"},
                {"k": "SURFACE", "v": f"{perf['dep_surface'][:4]}/{perf['dest_surface'][:4]}"},
            ],
            "_ui": perf,
            "_summary": (
                f"MTOW {perf['operational_mtow_kg']}kg ({perf['to_limiting_factor']}) · "
                f"MLW {perf['operational_mlw_kg']}kg ({perf['ldg_limiting_factor']}) · 2ndSeg {perf['est_2seg_grad_pct']}%"
            ),
        }

"""RunwayPerfNode — CS-25 / CCAR-25.121 / ICAO GRF RWYCC 0-6 Takeoff & Landing Performance with Multi-Flap, Flex Temp & V-Speeds."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.takeoff_landing import solve_runway_performance


class RunwayPerfNode(DispatchNode):
    NODE_TYPE = "RunwayPerf"
    TITLE = "起降性能计算"
    SUBTITLE = "BADA4/SCAP · eTOD · ACR/PCR · GRF"
    CATEGORY = "Performance & Fuel"
    STANDARD_REF = "CCAR-25.121 / ICAO Annex 14,15 / GRF"
    DESCRIPTION = "基于 EUROCONTROL BADA 4 / OEM SCAP、ICAO eTOD 障碍物净航迹、ACR/PCR 道面承重、GRF RWYCC 0–6 道面评估、净空道/停止道（CWY/SWY）、着陆内移入口与多襟翼择优，输出受限 MTOW/MLW、Flex 温度与 V1/VR/V2。"
    SPEC_NOTES = [
        "支持闭环耦合求解：接收实际收敛起飞全重（actual_tow_kg）后重算精确 Flex 减推力温度与 V1/VR/V2 速度。",
        "RWYCC 0（积水冰面/摩擦系数极低）与超限 ACR/PCR 严格触发不可豁免阻断门禁；着陆内移入口仅扣减对应着陆 LDA。",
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
            "label": "起飞道面 / GRF RWYCC",
            "type": "select",
            "default": "AUTO",
            "options": [
                {"value": "AUTO", "label": "AUTO · 按实况判定 (RWYCC 6/5)"},
                {"value": "DRY", "label": "RWYCC 6 · DRY 干跑道"},
                {"value": "WET", "label": "RWYCC 5 · WET 湿跑道"},
                {"value": "COMPACTED_SNOW", "label": "RWYCC 4 · 压实雪道面"},
                {"value": "SLIPPERY_WET", "label": "RWYCC 3 · 湿滑/湿雪道面"},
                {"value": "STANDING_WATER", "label": "RWYCC 2 · 积水/雪浆污染"},
                {"value": "ICE", "label": "RWYCC 1 · 结冰道面"},
                {"value": "WET_ICE_NIL", "label": "RWYCC 0 · 湿冰 (禁止起降)"},
            ],
        },
        {
            "name": "dest_surface",
            "label": "着陆道面 / GRF RWYCC",
            "type": "select",
            "default": "AUTO",
            "options": [
                {"value": "AUTO", "label": "AUTO · 按实况判定 (RWYCC 6/5)"},
                {"value": "DRY", "label": "RWYCC 6 · DRY 干跑道"},
                {"value": "WET", "label": "RWYCC 5 · WET 湿跑道"},
                {"value": "COMPACTED_SNOW", "label": "RWYCC 4 · 压实雪道面"},
                {"value": "SLIPPERY_WET", "label": "RWYCC 3 · 湿滑/湿雪道面"},
                {"value": "STANDING_WATER", "label": "RWYCC 2 · 积水/雪浆污染"},
                {"value": "ICE", "label": "RWYCC 1 · 结冰道面"},
                {"value": "WET_ICE_NIL", "label": "RWYCC 0 · 湿冰 (禁止起降)"},
            ],
        },
        {
            "name": "flap_setting",
            "label": "起飞襟翼构型",
            "type": "select",
            "default": "AUTO",
            "options": [
                {"value": "AUTO", "label": "AUTO · 多襟翼自动择优"},
                {"value": "FLAP_1", "label": "FLAP 1 · B737/C919 高原爬升优先"},
                {"value": "FLAP_5", "label": "FLAP 5 · B737/B787 标准构型"},
                {"value": "FLAP_15", "label": "FLAP 15 · B737/B787 场地优先"},
                {"value": "FLAP_20", "label": "FLAP 20 · B787 短跑道高升力"},
                {"value": "CONF_1F", "label": "CONF 1+F · A320 爬升优先"},
                {"value": "CONF_2", "label": "CONF 2 · A320 平衡构型"},
                {"value": "CONF_3", "label": "CONF 3 · A320 短跑道场地优先"},
                {"value": "FLAP_2", "label": "FLAP 2 · C919 标准构型"},
                {"value": "FLAP_3", "label": "FLAP 3 · C919 场地优先"},
            ],
        },
        {"name": "packs_on", "label": "空调组件引气 (Packs ON)", "type": "boolean", "default": True},
        {
            "name": "anti_ice",
            "label": "发动机/机翼防冰引气",
            "type": "select",
            "default": "OFF",
            "options": [
                {"value": "OFF", "label": "OFF · 关闭防冰"},
                {"value": "ENG", "label": "ENG · 仅发动机防冰"},
                {"value": "ENG_WING", "label": "ENG+WING · 发动机+机翼防冰"},
            ],
        },
        {"name": "dep_runway_ident", "label": "起飞跑道端 (AUTO=按风向自动匹配)", "type": "text", "default": "AUTO"},
        {"name": "dest_runway_ident", "label": "着陆跑道端 (AUTO=按风向自动匹配)", "type": "text", "default": "AUTO"},
        {"name": "dep_slope_pct", "label": "起飞跑道坡度 (+上坡/-下坡)", "type": "number", "default": 0.0, "min": -2.0, "max": 2.0, "step": 0.2, "unit": "%"},
        {"name": "clearway_m", "label": "起飞净空道 (CWY)", "type": "number", "default": 0, "min": 0, "max": 600, "step": 50, "unit": "m"},
        {"name": "stopway_m", "label": "起飞停止道 (SWY)", "type": "number", "default": 0, "min": 0, "max": 300, "step": 30, "unit": "m"},
        {"name": "dest_displaced_threshold_m", "label": "着陆内移入口 (仅扣 LDA)", "type": "number", "default": 0, "min": 0, "max": 1200, "step": 50, "unit": "m"},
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
        ctx = context or {}
        actual_tow = ctx.get("actual_tow_kg")
        flap_param = str(ctx.get("flap_override") or params.get("flap_setting", "AUTO"))
        dep_ntm = by_apt.get(task["dep"]["icao"])
        dest_ntm = by_apt.get(task["dest"]["icao"])

        dep_rwy_id = str(params.get("dep_runway_ident") or "AUTO").strip()
        dest_rwy_id = str(params.get("dest_runway_ident") or "AUTO").strip()

        perf = solve_runway_performance(
            aircraft=ac,
            dep_apt=task["dep"],
            dest_apt=task["dest"],
            dep_wx=wx["dep"],
            dest_wx=wx["dest"],
            dep_notam=dep_ntm,
            dest_notam=dest_ntm,
            dep_runway_ident=None if dep_rwy_id.upper() in ("", "AUTO") else dep_rwy_id,
            dest_runway_ident=None if dest_rwy_id.upper() in ("", "AUTO") else dest_rwy_id,
            dep_surface=str(params.get("dep_surface", "AUTO")),
            dest_surface=str(params.get("dest_surface", "AUTO")),
            dep_slope_pct=float(params.get("dep_slope_pct") or 0.0),
            clearway_m=float(params.get("clearway_m") or 0.0),
            stopway_m=float(params.get("stopway_m") or 0.0),
            dest_displaced_threshold_m=float(params.get("dest_displaced_threshold_m") or 0.0),
            obstacle_height_ft=float(params.get("obstacle_height_ft") or 0.0),
            obstacle_dist_m=float(params.get("obstacle_dist_m") or 4000.0),
            flap_setting=flap_param,
            packs_on=bool(params.get("packs_on", True)),
            anti_ice=str(params.get("anti_ice", "OFF")),
            actual_tow_kg=float(actual_tow) if actual_tow else None,
            dep_snowtam=(dep_ntm or {}).get("snowtam_rcr"),
            dest_snowtam=(dest_ntm or {}).get("snowtam_rcr"),
        )

        flex_lbl = f"FLX {perf['flex_temp_c']}°C" if perf["flex_temp_c"] is not None else "TOGA"
        acr = perf["acr_pcr"]
        return {
            "rwy_perf": perf,
            "_kpi": [
                {"k": "PERF MTOW", "v": f"{perf['operational_mtow_kg']} kg"},
                {"k": "FLAP / THR", "v": f"{perf['selected_flap'].replace('FLAP_', 'F')} · {flex_lbl}"},
                {"k": "V1/VR/V2", "v": f"{perf['v1_kt']}/{perf['vr_kt']}/{perf['v2_kt']}"},
                {"k": "ACR / PCR", "v": f"{acr['aircraft_acr']:.0f}/{acr['runway_pcr']} ({perf['perf_model_source'][:5]})"},
            ],
            "_ui": perf,
            "_summary": (
                f"[{perf['perf_model_source']}] MTOW {perf['operational_mtow_kg']}kg ({perf['to_limiting_factor']}) · "
                f"{perf['selected_flap']} {flex_lbl} · V {perf['v1_kt']}/{perf['vr_kt']}/{perf['v2_kt']} · "
                f"eTOD {perf['etod_obstacles_checked']} obs · ACR {acr['aircraft_acr']:.0f}/PCR {acr['runway_pcr']}"
            ),
        }

"""WeatherIngestNode — Decodes ICAO METAR/TAF and computes runway wind vectors & density altitude."""

from __future__ import annotations

from typing import Any, Dict

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import density_altitude_ft
from aeroflow.physics.metar import parse_metar


class WeatherIngestNode(DispatchNode):
    NODE_TYPE = "WeatherIngest"
    TITLE = "气象报文与跑道风"
    SUBTITLE = "METAR / TAF & Wind Vector"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 3 / Surface Wind Decomposition"
    DESCRIPTION = "解析起飞、目的地与备降场标准 METAR/TAF 报文，自动结合主跑道磁方向分解顶顺风/侧风分量并计算机场密度高度。"
    SPEC_NOTES = [
        "跑道侧风分解：XW = V_peak · |sin(θ_wind - θ_rwy)|，其中阵风取峰值用于侧风限值保守校验。",
        "云幕判定：提取最低层 BKN / OVC / VV 作为有效云底高（Ceiling）。",
        "密度高度：DA = PA + 118.8 · (OAT - ISA_T)，辅助评估高原/高温起降性能衰减。",
    ]
    WIDGET = "wx_panel"

    INPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True}]
    OUTPUTS = [{"name": "wx_data", "type": "WX_DATA", "label": "航空气象"}]
    PARAMS = [
        {
            "name": "dep_metar",
            "label": "起飞场 METAR",
            "type": "textarea",
            "default": "METAR ZBAA 240800Z 35012KT CAVOK 04/M06 Q1024 NOSIG",
        },
        {
            "name": "dest_metar",
            "label": "目的地 TAF/METAR (ETA±1h)",
            "type": "textarea",
            "default": "METAR ZSSS 240800Z 02010KT 8000 SCT035 12/06 Q1018 NOSIG",
        },
        {
            "name": "altn_metar",
            "label": "备降场 TAF/METAR",
            "type": "textarea",
            "default": "METAR ZSHC 240800Z 07008KT CAVOK 13/05 Q1019 NOSIG",
        },
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        task = inputs.get("flight_task")
        dep_hdg = task["dep"]["rwy_hdg_deg"] if task else None
        dest_hdg = task["dest"]["rwy_hdg_deg"] if task else None
        altn_hdg = task["altn"]["rwy_hdg_deg"] if task else None

        dep_wx = parse_metar(str(params["dep_metar"]), "DEP", dep_hdg)
        dest_wx = parse_metar(str(params["dest_metar"]), "DEST", dest_hdg)
        altn_wx = parse_metar(str(params["altn_metar"]), "ALTN", altn_hdg)

        if task:
            dep_wx["density_alt_ft"] = density_altitude_ft(task["dep"]["elev_ft"], dep_wx["qnh_hpa"], dep_wx["temp_c"])
            dest_wx["density_alt_ft"] = density_altitude_ft(task["dest"]["elev_ft"], dest_wx["qnh_hpa"], dest_wx["temp_c"])
            dep_wx["runway"] = task["dep"]["primary_rwy"]
            dest_wx["runway"] = task["dest"]["primary_rwy"]
            altn_wx["runway"] = task["altn"]["primary_rwy"]

        bundle = {"dep": dep_wx, "dest": dest_wx, "altn": altn_wx}
        dest_xw = dest_wx["wind_components"]["peak_crosswind_kt"]
        return {
            "wx_data": bundle,
            "_kpi": [
                {"k": "DEST VIS", "v": f"{dest_wx['vis_m']} m"},
                {"k": "CEILING", "v": "UNL" if dest_wx["ceiling_m"] >= 3000 else f"{dest_wx['ceiling_m']} m"},
                {"k": "DEST XW", "v": f"{dest_xw:.1f} kt"},
                {"k": "SURF", "v": "WET" if dest_wx["is_wet_runway"] else "DRY"},
            ],
            "_ui": bundle,
            "_summary": f"DEST {dest_wx['icao']} · VIS {dest_wx['vis_m']}m · XW {dest_xw:.1f}kt · {'WET' if dest_wx['is_wet_runway'] else 'DRY'}",
        }

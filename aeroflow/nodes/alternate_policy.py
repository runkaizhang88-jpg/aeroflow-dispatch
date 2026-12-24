"""AlternatePolicyNode — CCAR-121 / ICAO Annex 6 alternate selection & NOTAM-adjusted minima."""

from __future__ import annotations

from typing import Any, Dict

from aeroflow.engine.types import DispatchNode


class AlternatePolicyNode(DispatchNode):
    NODE_TYPE = "AlternatePolicy"
    TITLE = "备降场政策评估"
    SUBTITLE = "CCAR-121 Alternate Minima"
    CATEGORY = "Navigation & Policy"
    STANDARD_REF = "CCAR-121.621 / 121.625 / OpsSpecs C055"
    DESCRIPTION = "结合目的地与备降场气象预报及 NOTAM 进近设施降级状态，执行 1-2-3 免选判定并自动推导单套/双套精密进近备降最低天气标准。"
    SPEC_NOTES = [
        "1-2-3 规则：ETA±1h 内目的地云高 ≥ 600 m (2000 ft) 且能见度 ≥ 4800 m (3 SM) 且无雷暴时，规章允许免选目的地备降场。",
        "NOTAM 联动：若机场发布 ILS U/S 通告，着陆标准自动降级（云高 +60 m / 能见度 +800 m）且可用精密进近跑道套数减 1。",
        "备降最低标准：≥2套不同跑道精密进近 (+60 m / +800 m)；仅 1 套精密进近 (+120 m / +1600 m)。",
    ]

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
    ]
    OUTPUTS = [{"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"}]
    PARAMS = [
        {"name": "company_always_altn", "label": "公司运行规范：强制指定备降场", "type": "boolean", "default": True},
        {"name": "high_minima_pic", "label": "高标准机长（着陆标准 +30m/+800m）", "type": "boolean", "default": False},
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        task = inputs["flight_task"]
        wx = inputs["wx_data"]
        notam = inputs.get("notam_data") or {"by_airport": {}}
        by_apt = notam.get("by_airport", {})

        dest_apt = task["dest"]
        altn_apt = task["altn"]
        dest_wx = wx["dest"]
        altn_wx = wx["altn"]

        dest_notam = by_apt.get(dest_apt["icao"], {})
        altn_notam = by_apt.get(altn_apt["icao"], {})

        high_pic = bool(params.get("high_minima_pic", False))
        always_altn = bool(params.get("company_always_altn", True))

        # NOTAM ILS outage degrades approach minima
        dest_ils_out = bool(dest_notam.get("ils_unserviceable", False))
        altn_ils_out = bool(altn_notam.get("ils_unserviceable", False))

        dest_min_ceil = dest_apt["landing_min_ceiling_m"] + (30 if high_pic else 0) + (60 if dest_ils_out else 0)
        dest_min_vis = dest_apt["landing_min_vis_m"] + (800 if high_pic else 0) + (800 if dest_ils_out else 0)
        dest_meets_landing = (dest_wx["ceiling_m"] >= dest_min_ceil) and (dest_wx["vis_m"] >= dest_min_vis)

        exempt_123 = (
            dest_wx["ceiling_m"] >= 600
            and dest_wx["vis_m"] >= 4800
            and not dest_wx["has_thunderstorm"]
            and not dest_ils_out
        )
        alternate_required = True if (always_altn or not exempt_123) else False
        two_alternates_required = not dest_meets_landing

        eff_altn_rwy_sets = max(1, int(altn_apt["precision_runways"]) - (1 if altn_ils_out else 0))
        base_altn_ceil = altn_apt["landing_min_ceiling_m"] + (60 if altn_ils_out else 0)
        base_altn_vis = altn_apt["landing_min_vis_m"] + (800 if altn_ils_out else 0)

        if eff_altn_rwy_sets >= 2 and not altn_ils_out:
            altn_min_ceil = base_altn_ceil + 60
            altn_min_vis = base_altn_vis + 800
            rule_code = "2-FACILITY (+60m/+800m)"
        else:
            altn_min_ceil = base_altn_ceil + 120
            altn_min_vis = base_altn_vis + 1600
            rule_code = "1-FACILITY (+120m/+1600m)"

        altn_ok = (altn_wx["ceiling_m"] >= altn_min_ceil) and (altn_wx["vis_m"] >= altn_min_vis)

        policy = {
            "dest_icao": dest_apt["icao"],
            "altn_icao": altn_apt["icao"],
            "dest_ils_degraded": dest_ils_out,
            "altn_ils_degraded": altn_ils_out,
            "dest_min_ceiling_m": dest_min_ceil,
            "dest_min_vis_m": dest_min_vis,
            "dest_meets_landing": dest_meets_landing,
            "exempt_123": exempt_123,
            "alternate_required": alternate_required,
            "two_alternates_required": two_alternates_required,
            "rule_code": rule_code,
            "altn_min_ceiling_m": altn_min_ceil,
            "altn_min_vis_m": altn_min_vis,
            "altn_actual_ceiling_m": altn_wx["ceiling_m"],
            "altn_actual_vis_m": altn_wx["vis_m"],
            "altn_weather_ok": altn_ok,
        }

        return {
            "altn_policy": policy,
            "_kpi": [
                {"k": "REQ", "v": "2x ALTN" if two_alternates_required else ("1x ALTN" if alternate_required else "EXEMPT")},
                {"k": "MINIMA", "v": f"{altn_min_ceil}m/{altn_min_vis}m"},
                {"k": "ALTN WX", "v": "LEGAL" if altn_ok else "BELOW MIN"},
                {"k": "NOTAM", "v": "ILS DEGRADED" if (dest_ils_out or altn_ils_out) else "NOMINAL"},
            ],
            "_summary": f"{altn_apt['icao']} [{rule_code}] Min {altn_min_ceil}m/{altn_min_vis}m · {'LEGAL' if altn_ok else 'BELOW MINIMA'}",
        }

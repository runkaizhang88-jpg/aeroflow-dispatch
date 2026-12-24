"""AlternatePolicyNode — CCAR-121 / ICAO Annex 6 Single & Dual Alternate Policy Engine."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode
from aeroflow.physics.geodesy import haversine_nm


def _evaluate_alternate_station(
    apt: Dict[str, Any],
    wx_station: Optional[Dict[str, Any]],
    notam_entry: Dict[str, Any],
) -> Dict[str, Any]:
    ils_out = bool(notam_entry.get("ils_unserviceable", False))
    rwy_closed = bool(notam_entry.get("runway_closed", False))
    eff_rwy_sets = max(1, int(apt["precision_runways"]) - (1 if ils_out else 0))
    base_ceil = int(apt["landing_min_ceiling_m"]) + (60 if ils_out else 0)
    base_vis = int(apt["landing_min_vis_m"]) + (800 if ils_out else 0)

    if eff_rwy_sets >= 2 and not ils_out:
        min_ceil = base_ceil + 60
        min_vis = base_vis + 800
        rule_code = "2-FACILITY (+60m/+800m)"
    else:
        min_ceil = base_ceil + 120
        min_vis = base_vis + 1600
        rule_code = "1-FACILITY (+120m/+1600m)"

    if wx_station is None:
        return {
            "icao": apt["icao"],
            "present": True,
            "wx_status": "MISSING",
            "wx_valid": False,
            "runway_closed": rwy_closed,
            "ils_degraded": ils_out,
            "rule_code": rule_code,
            "min_ceiling_m": min_ceil,
            "min_vis_m": min_vis,
            "actual_ceiling_m": 0,
            "actual_vis_m": 0,
            "weather_ok": False,
            "legal": False,
            "reason": f"{apt['icao']} 缺少有效气象报文",
        }

    wx_valid = bool(wx_station.get("is_valid", False))
    actual_ceil = int(wx_station["ceiling_m"])
    actual_vis = int(wx_station["vis_m"])
    weather_ok = wx_valid and (actual_ceil >= min_ceil) and (actual_vis >= min_vis)
    legal = weather_ok and not rwy_closed

    reasons = []
    if rwy_closed:
        reasons.append("NOTAM跑道关闭")
    if not wx_valid:
        reasons.append(f"气象{wx_station['data_status']}")
    elif not weather_ok:
        reasons.append(f"实况{actual_ceil}m/{actual_vis}m < 标准{min_ceil}m/{min_vis}m")

    return {
        "icao": apt["icao"],
        "present": True,
        "wx_status": wx_station["data_status"],
        "wx_valid": wx_valid,
        "runway_closed": rwy_closed,
        "ils_degraded": ils_out,
        "rule_code": rule_code,
        "min_ceiling_m": min_ceil,
        "min_vis_m": min_vis,
        "actual_ceiling_m": actual_ceil,
        "actual_vis_m": actual_vis,
        "weather_ok": weather_ok,
        "legal": legal,
        "reason": "; ".join(reasons) if reasons else "LEGAL",
    }


class AlternatePolicyNode(DispatchNode):
    NODE_TYPE = "AlternatePolicy"
    TITLE = "备降场政策评估"
    SUBTITLE = "CCAR-121 Single/Dual Altn"
    CATEGORY = "Navigation & Policy"
    STANDARD_REF = "CCAR-121.621 / 121.625 / 121.659"
    DESCRIPTION = "执行 CCAR-121 单/双备降规则判定：目的地低于着陆标准或触发双备降条件时，强制核验 ALTN 1 与 ALTN 2 双双达标并按最远备降场计算法定备降油。"
    SPEC_NOTES = [
        "1-2-3 免选规则：目的地气象有效且 ETA±1h 云高 ≥ 600 m、能见度 ≥ 4800 m、无雷暴及 ILS 正常时可免选。",
        "双备降触发（CCAR-121.621）：目的地低于着陆最低标准，或目的地存在雷暴且预报接近临界标准，或策略勾选强制双备降。",
        "双备降硬门禁：需同时指定两个互不相同的有效备降场，且两场气象有效、未过期、跑道开放并达到各自备降最低标准。",
        "最远备降计油（CCAR-121.659）：双备降生效时自动指定距离更远的备降场作为 FuelPolicy 控制备降场。",
    ]

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"},
        {"name": "wx_data", "type": "WX_DATA", "label": "航空气象"},
        {"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告", "optional": True},
    ]
    OUTPUTS = [{"name": "altn_policy", "type": "ALTN_POLICY", "label": "备降政策"}]
    PARAMS = [
        {"name": "company_always_altn", "label": "公司规范：至少指定 1 个备降场", "type": "boolean", "default": True},
        {"name": "force_two_alternates", "label": "运行政策：强制启用双备降门禁", "type": "boolean", "default": False},
        {"name": "high_minima_pic", "label": "高标准机长（着陆标准 +30m/+800m）", "type": "boolean", "default": False},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task = inputs["flight_task"]
        wx = inputs["wx_data"]
        notam = inputs.get("notam_data") or {"by_airport": {}}
        by_apt = notam.get("by_airport", {})

        dest_apt = task["dest"]
        altn1_apt = task["altn"]
        altn2_apt = task.get("altn2")

        dest_wx = wx["dest"]
        altn1_wx = wx.get("altn")
        altn2_wx = wx.get("altn2")

        dest_notam = by_apt.get(dest_apt["icao"], {})
        dest_ils_out = bool(dest_notam.get("ils_unserviceable", False))
        high_pic = bool(params.get("high_minima_pic", False))
        always_altn = bool(params.get("company_always_altn", True))
        force_dual = bool(params.get("force_two_alternates", False))

        dest_min_ceil = int(dest_apt["landing_min_ceiling_m"]) + (30 if high_pic else 0) + (60 if dest_ils_out else 0)
        dest_min_vis = int(dest_apt["landing_min_vis_m"]) + (800 if high_pic else 0) + (800 if dest_ils_out else 0)
        dest_wx_valid = bool(dest_wx.get("is_valid", False))
        dest_meets_landing = dest_wx_valid and (dest_wx["ceiling_m"] >= dest_min_ceil) and (dest_wx["vis_m"] >= dest_min_vis)

        exempt_123 = (
            dest_wx_valid
            and dest_wx["ceiling_m"] >= 600
            and dest_wx["vis_m"] >= 4800
            and not dest_wx["has_thunderstorm"]
            and not dest_ils_out
        )
        # Dual alternate required if destination below landing minima, or marginal TS+ILS downgrade, or policy-forced
        marginal_ts = dest_wx["has_thunderstorm"] and (dest_wx["vis_m"] < max(2400, dest_min_vis * 2) or dest_ils_out)
        two_alternates_required = bool(force_dual or (not dest_meets_landing) or marginal_ts)
        alternate_required = True if (two_alternates_required or always_altn or not exempt_123) else False

        altn1_eval = _evaluate_alternate_station(altn1_apt, altn1_wx, by_apt.get(altn1_apt["icao"], {}))
        if altn2_apt is not None:
            altn2_eval = _evaluate_alternate_station(altn2_apt, altn2_wx, by_apt.get(altn2_apt["icao"], {}))
        else:
            altn2_eval = {
                "icao": "NONE",
                "present": False,
                "wx_status": "MISSING",
                "wx_valid": False,
                "runway_closed": False,
                "ils_degraded": False,
                "rule_code": "-",
                "min_ceiling_m": 0,
                "min_vis_m": 0,
                "actual_ceiling_m": 0,
                "actual_vis_m": 0,
                "weather_ok": False,
                "legal": False,
                "reason": "未指定第二备降机场 (ALTN 2)",
            }

        # Determine governing (furthest required) alternate for CCAR-121.659 fuel calculation
        governing_slot = "NONE"
        governing_icao = "NONE"
        if alternate_required:
            d1 = haversine_nm(dest_apt["lat"], dest_apt["lon"], altn1_apt["lat"], altn1_apt["lon"])
            governing_slot = "ALTN1"
            governing_icao = altn1_apt["icao"]
            if two_alternates_required and altn2_apt is not None:
                d2 = haversine_nm(dest_apt["lat"], dest_apt["lon"], altn2_apt["lat"], altn2_apt["lon"])
                if d2 > d1:
                    governing_slot = "ALTN2"
                    governing_icao = altn2_apt["icao"]

        if not alternate_required:
            policy_legal = True
            policy_reason = "EXEMPT (1-2-3)"
        elif two_alternates_required:
            policy_legal = altn1_eval["legal"] and altn2_eval["present"] and altn2_eval["legal"]
            if policy_legal:
                policy_reason = f"DUAL ALTN LEGAL ({altn1_eval['icao']} + {altn2_eval['icao']}, Fuel->{governing_icao})"
            else:
                issues = []
                if not altn1_eval["legal"]:
                    issues.append(f"ALTN1 {altn1_eval['icao']}: {altn1_eval['reason']}")
                if not altn2_eval["present"]:
                    issues.append("缺少第二备降场 ALTN2")
                elif not altn2_eval["legal"]:
                    issues.append(f"ALTN2 {altn2_eval['icao']}: {altn2_eval['reason']}")
                policy_reason = " ; ".join(issues)
        else:
            policy_legal = altn1_eval["legal"]
            policy_reason = f"SINGLE ALTN LEGAL ({altn1_eval['icao']})" if policy_legal else f"ALTN1 {altn1_eval['icao']}: {altn1_eval['reason']}"

        policy = {
            "dest_icao": dest_apt["icao"],
            "altn_icao": altn1_apt["icao"],
            "altn2_icao": altn2_apt["icao"] if altn2_apt else None,
            "dest_ils_degraded": dest_ils_out,
            "altn_ils_degraded": altn1_eval["ils_degraded"] or altn2_eval["ils_degraded"],
            "dest_min_ceiling_m": dest_min_ceil,
            "dest_min_vis_m": dest_min_vis,
            "dest_meets_landing": dest_meets_landing,
            "exempt_123": exempt_123,
            "alternate_required": alternate_required,
            "two_alternates_required": two_alternates_required,
            "altn1": altn1_eval,
            "altn2": altn2_eval,
            "governing_altn_slot": governing_slot,
            "governing_altn_icao": governing_icao,
            "rule_code": altn1_eval["rule_code"],
            "altn_min_ceiling_m": altn1_eval["min_ceiling_m"],
            "altn_min_vis_m": altn1_eval["min_vis_m"],
            "altn_actual_ceiling_m": altn1_eval["actual_ceiling_m"],
            "altn_actual_vis_m": altn1_eval["actual_vis_m"],
            "altn_weather_ok": altn1_eval["weather_ok"],
            "policy_legal": policy_legal,
            "policy_reason": policy_reason,
        }

        return {
            "altn_policy": policy,
            "_kpi": [
                {"k": "REQ", "v": "2x ALTN" if two_alternates_required else ("1x ALTN" if alternate_required else "EXEMPT")},
                {"k": "FUEL ALTN", "v": governing_icao},
                {"k": "GATE", "v": "LEGAL" if policy_legal else "FAIL"},
                {"k": "ALTN1 MIN", "v": f"{altn1_eval['min_ceiling_m']}m/{altn1_eval['min_vis_m']}m"},
            ],
            "_summary": policy_reason,
        }

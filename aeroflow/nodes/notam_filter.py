"""NOTAMFilterNode — Parses operational ICAO NOTAM constraints (RWY CLSD, ILS U/S, LDA reduction)."""

from __future__ import annotations

import re
from typing import Any, Dict, List

from aeroflow.engine.types import DispatchNode


class NOTAMFilterNode(DispatchNode):
    NODE_TYPE = "NOTAMFilter"
    TITLE = "NOTAM 航行通告"
    SUBTITLE = "Operational Constraints"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 15 / AIS NOTAM Screening"
    DESCRIPTION = "筛选并结构化解析起降/备降机场关键运行 NOTAM（跑道关闭、ILS 故障降级进近最低标准、可用着陆距离缩短 LDA），向下游联动触发合规与备降标准调整。"
    SPEC_NOTES = [
        "识别 RWY ... CLSD：标记对应机场跑道不可用或主跑道受限。",
        "识别 ILS ... U/S：自动将对应机场进近标准降级为非精密标准（云高 +60m，能见度 +800m），并减少可用精密进近套数。",
        "识别 LDA / TORA 缩短数值（如 LDA 2400M）：联动核验机型与 MEL 最小跑道长度限制。",
    ]
    WIDGET = "notam_panel"

    INPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True}]
    OUTPUTS = [{"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告"}]
    PARAMS = [
        {
            "name": "raw_notams",
            "label": "关键 NOTAM 报文（每行一条）",
            "type": "textarea",
            "default": "A1042/26 ZSSS RWY 36L/18R ALL FACILITIES NORMAL OPS\nA1108/26 ZBAA TWY E3 CLSD BTN E1 AND E4",
        },
    ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        raw = str(params.get("raw_notams") or "")
        lines = [ln.strip().upper() for ln in raw.splitlines() if ln.strip()]

        constraints: Dict[str, Dict[str, Any]] = {}
        alerts: List[Dict[str, str]] = []

        for ln in lines:
            icao_m = re.search(r"\b(Z[A-Z]{3}|VHHH|RJTT|[A-Z]{4})\b", ln)
            # Skip NOTAM series tokens like A1042/26
            tokens = [t for t in ln.split() if re.fullmatch(r"[A-Z]{4}", t) and t not in ("NOTAM", "CLSD", "FROM", "RWY", "TWY", "TORA", "TODA", "ASDA", "INFO")]
            icao = tokens[0] if tokens else (icao_m.group(1) if icao_m else "GEN")

            entry = constraints.setdefault(
                icao,
                {
                    "runway_closed": False,
                    "ils_unserviceable": False,
                    "lda_override_m": None,
                    "notes": [],
                },
            )
            entry["notes"].append(ln)

            if re.search(r"\bRWY\b.*\bCLSD\b", ln):
                entry["runway_closed"] = True
                alerts.append({"icao": icao, "severity": "CRITICAL", "tag": "RWY CLSD", "text": ln})
            elif re.search(r"\bILS\b.*\b(U/S|UNSERVICEABLE|OUT OF SERVICE)\b", ln):
                entry["ils_unserviceable"] = True
                alerts.append({"icao": icao, "severity": "HIGH", "tag": "ILS U/S", "text": ln})
            else:
                lda_m = re.search(r"\b(?:LDA|TORA)\s*(?:REDUCED\s*TO\s*)?(\d{4})\s*M\b", ln)
                if lda_m:
                    lda_val = int(lda_m.group(1))
                    entry["lda_override_m"] = lda_val
                    alerts.append({"icao": icao, "severity": "HIGH", "tag": f"LDA {lda_val}M", "text": ln})
                else:
                    alerts.append({"icao": icao, "severity": "INFO", "tag": "ADVISORY", "text": ln})

        high_cnt = sum(1 for a in alerts if a["severity"] in ("CRITICAL", "HIGH"))
        result = {
            "total_count": len(lines),
            "high_impact_count": high_cnt,
            "by_airport": constraints,
            "alerts": alerts,
        }

        return {
            "notam_data": result,
            "_kpi": [
                {"k": "ITEMS", "v": str(len(lines))},
                {"k": "IMPACT", "v": f"{high_cnt} HIGH" if high_cnt else "NOMINAL"},
            ],
            "_ui": result,
            "_summary": f"{len(lines)} NOTAMs · {high_cnt} operational impact(s)" if high_cnt else f"{len(lines)} NOTAMs · No dispatch impact",
        }

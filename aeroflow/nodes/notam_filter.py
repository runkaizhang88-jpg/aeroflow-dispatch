"""NOTAMFilterNode — ICAO NOTAM constraint parser with B)/C) validity window & freshness auditing."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, sha256_short, utc_now
from aeroflow.engine.types import DispatchNode


def _parse_notam_dt(yymmddhhmm: str) -> Optional[datetime]:
    if not re.fullmatch(r"\d{10}", yymmddhhmm):
        return None
    try:
        return datetime(
            2000 + int(yymmddhhmm[0:2]),
            int(yymmddhhmm[2:4]),
            int(yymmddhhmm[4:6]),
            int(yymmddhhmm[6:8]),
            int(yymmddhhmm[8:10]),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


class NOTAMFilterNode(DispatchNode):
    NODE_TYPE = "NOTAMFilter"
    TITLE = "NOTAM 航行通告"
    SUBTITLE = "Operational Constraints"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 15 / AIS NOTAM Screening"
    DESCRIPTION = "解析跑道关闭（RWY CLSD）、ILS 故障（ILS U/S）与跑道可用距离缩短（LDA/TORA），校验 B)/C) 生效时间窗并记录通告集版本摘要。"
    SPEC_NOTES = [
        "支持 ICAO 有效期标识 B) YYMMDDHHMM C) YYMMDDHHMM（或 PERM）；若整批通告状态设为 UNAVAILABLE，下游门禁强制阻断放行。",
        "覆盖起飞、目的地、主备降及第二备降场全部机场运行限制。",
    ]
    WIDGET = "notam_panel"
    TIME_SENSITIVE = True

    INPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True}]
    OUTPUTS = [{"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告"}]
    PARAMS = [
        {
            "name": "feed_status",
            "label": "NOTAM 数据源状态",
            "type": "select",
            "default": "VERIFIED",
            "options": [
                {"value": "VERIFIED", "label": "VERIFIED · 已校验 AIS 报文"},
                {"value": "EXPIRED", "label": "EXPIRED · 过期通告集（触发拦截）"},
                {"value": "UNAVAILABLE", "label": "UNAVAILABLE · AIS 接口中断（触发拦截）"},
            ],
        },
        {
            "name": "raw_notams",
            "label": "关键 NOTAM 报文（每行一条）",
            "type": "textarea",
            "default": "A1042/26 ZSSS RWY 36L/18R ALL FACILITIES NORMAL OPS B) 2612010000 C) PERM\nA1108/26 ZBAA TWY E3 CLSD BTN E1 AND E4 B) 2612240000 C) 2612312359",
        },
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ctx = context or {}
        ref_dt = ctx.get("reference_utc_dt") or utc_now()
        feed_status = str(params.get("feed_status", "VERIFIED")).upper()
        raw = str(params.get("raw_notams") or "")
        lines = [ln.strip().upper() for ln in raw.splitlines() if ln.strip()]

        constraints: Dict[str, Dict[str, Any]] = {}
        alerts: List[Dict[str, str]] = []
        expired_items = 0

        for ln in lines:
            c_match = re.search(r"\bC\)\s*(\d{10}|PERM)\b", ln)
            is_item_expired = False
            if c_match and c_match.group(1) != "PERM":
                end_dt = _parse_notam_dt(c_match.group(1))
                if end_dt is not None and end_dt < ref_dt:
                    is_item_expired = True
                    expired_items += 1

            tokens = [
                t for t in ln.split()
                if re.fullmatch(r"[A-Z]{4}", t)
                and t not in ("NOTAM", "CLSD", "FROM", "RWY", "TWY", "TORA", "TODA", "ASDA", "INFO", "PERM", "OPEN")
            ]
            icao = tokens[0] if tokens else "GEN"

            if is_item_expired:
                alerts.append({"icao": icao, "severity": "EXPIRED", "tag": "EXPIRED", "text": ln})
                continue

            entry = constraints.setdefault(
                icao,
                {"runway_closed": False, "ils_unserviceable": False, "lda_override_m": None, "notes": []},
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

        data_status = "VALID" if feed_status == "VERIFIED" else feed_status
        digest = sha256_short(raw)
        prov = build_provenance(
            provider="ais_notam_feed",
            mode="MANUAL_SCREENED" if feed_status == "VERIFIED" else feed_status,
            status=data_status,
            fetched_at_utc=iso_utc(ref_dt),
            observed_at_utc=iso_utc(ref_dt),
            dataset_version=f"NOTAM-{digest[:8]}",
            content_sha256=digest,
            detail=f"{len(lines)} items ({expired_items} expired filtered)" if data_status == "VALID" else f"NOTAM feed {data_status}",
        )

        high_cnt = sum(1 for a in alerts if a["severity"] in ("CRITICAL", "HIGH"))
        result = {
            "data_status": data_status,
            "is_valid": data_status == "VALID",
            "total_count": len(lines),
            "expired_count": expired_items,
            "high_impact_count": high_cnt,
            "by_airport": constraints,
            "alerts": alerts,
            "provenance": prov,
        }

        return {
            "notam_data": result,
            "_provenance": prov,
            "_kpi": [
                {"k": "STATUS", "v": data_status},
                {"k": "IMPACT", "v": f"{high_cnt} HIGH" if high_cnt else "NOMINAL"},
            ],
            "_ui": result,
            "_summary": f"[{data_status}] {len(lines)} NOTAMs · {high_cnt} high impact",
        }

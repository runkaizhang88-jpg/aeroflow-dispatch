"""NOTAMFilterNode — ICAO Annex 15 Q-Code NOTAM parser + pluggable live FAA/AIS adapter."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, sha256_short, utc_now
from aeroflow.adapters.notam_feed import ExternalNOTAMAdapter
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.notam import parse_single_notam, split_notam_bulletins

_NOTAM_API = ExternalNOTAMAdapter(ttl_sec=300)


class NOTAMFilterNode(DispatchNode):
    NODE_TYPE = "NOTAMFilter"
    TITLE = "NOTAM 航行通告"
    SUBTITLE = "ICAO Q-Code & AIS Filter"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 15 / Q-Code / AIS NOTAM"
    DESCRIPTION = "支持 ICAO Q-code（QMRLC / QICXX / QILAS / QRTCA 等）与自然语言 E) 项双轨解析，严格校验 B)/C) 生效时间窗，支持对接 FAA/AIS 外部 NOTAM 接口。"
    SPEC_NOTES = [
        "支持标准多行 Q)/A)/B)/C)/E) 报文及紧凑单行报文，精准识别跑道关闭、ILS 故障、LDA 缩短与临时限飞区。",
        "LIVE_API 模式对接配置好的 FAA External NOTAM API 或自有 AIS 网关；未配置密钥时 fail-closed 返回 UNAVAILABLE。",
    ]
    WIDGET = "notam_panel"
    TIME_SENSITIVE = True

    INPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True}]
    OUTPUTS = [{"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告"}]
    PARAMS = [
        {
            "name": "feed_status",
            "label": "NOTAM 数据源模式 / 状态",
            "type": "select",
            "default": "VERIFIED",
            "options": [
                {"value": "VERIFIED", "label": "VERIFIED · 已校验 ICAO Q-Code / AIS 报文"},
                {"value": "LIVE_API", "label": "LIVE_API · 外部 FAA / AIS NOTAM 接口"},
                {"value": "EXPIRED", "label": "EXPIRED · 过期通告集（触发拦截）"},
                {"value": "UNAVAILABLE", "label": "UNAVAILABLE · AIS 接口中断（触发拦截）"},
            ],
        },
        {
            "name": "raw_notams",
            "label": "ICAO Q-Code / 关键 NOTAM 报文",
            "type": "textarea",
            "default": (
                "A1042/26 NOTAMN Q) ZSHA/QFAXX/IV/NBO/A/000/999 A) ZSSS B) 2612010000 C) PERM E) RWY 36L/18R ALL FACILITIES NORMAL OPS\n"
                "A1108/26 NOTAMN Q) ZBPE/QMXLC/IV/M/A/000/999 A) ZBAA B) 2612010000 C) PERM E) TWY E3 CLSD BTN E1 AND E4"
            ),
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
        allow_live = bool(ctx.get("allow_live_fetch", True))
        force_refresh = bool(ctx.get("force_refresh_external", False))
        task = inputs.get("flight_task")

        feed_status = str(params.get("feed_status", "VERIFIED")).upper()
        api_prov: Optional[Dict[str, Any]] = None
        bulletins: List[str] = []

        if feed_status == "LIVE_API":
            icaos = []
            if task:
                for k in ("dep", "dest", "altn", "altn2", "takeoff_altn"):
                    if task.get(k):
                        icaos.append(task[k]["icao"])
            live = _NOTAM_API.fetch_notams(icaos or ["ZBAA", "ZSSS"], allow_live=allow_live, force_refresh=force_refresh)
            api_prov = live["provenance"]
            bulletins = live.get("raw_notams", [])
            data_status = "VALID" if api_prov["status"] == "OK" else api_prov["status"]
        else:
            raw = str(params.get("raw_notams") or "")
            bulletins = split_notam_bulletins(raw)
            data_status = "VALID" if feed_status == "VERIFIED" else feed_status

        constraints: Dict[str, Dict[str, Any]] = {}
        alerts: List[Dict[str, str]] = []
        expired_items = 0
        qcode_decoded = 0
        airspace_notams: List[Dict[str, Any]] = []

        for item in bulletins:
            p = parse_single_notam(item, ref_dt)
            if p["qcode"]:
                qcode_decoded += 1
            if p["is_expired"]:
                expired_items += 1
                alerts.append({"icao": p["icao"], "severity": "EXPIRED", "tag": "EXPIRED", "text": p["text"]})
                continue

            entry = constraints.setdefault(
                p["icao"],
                {"runway_closed": False, "ils_unserviceable": False, "lda_override_m": None, "qcodes": [], "notes": []},
            )
            entry["notes"].append(p["text"])
            if p["qcode"]:
                entry["qcodes"].append(p["qcode"])
            if p["runway_closed"]:
                entry["runway_closed"] = True
            if p["ils_unserviceable"]:
                entry["ils_unserviceable"] = True
            if p["lda_override_m"] is not None:
                prev_lda = entry["lda_override_m"]
                entry["lda_override_m"] = min(prev_lda, p["lda_override_m"]) if prev_lda else p["lda_override_m"]
            if p["airspace_restricted"]:
                airspace_notams.append(p)

            alerts.append({"icao": p["icao"], "severity": p["severity"], "tag": p["tag"], "text": p["text"]})

        digest = sha256_short(bulletins)
        if api_prov is not None:
            prov = {**api_prov, "status": data_status}
        else:
            prov = build_provenance(
                provider="ais_notam_qcode",
                mode="MANUAL_SCREENED" if feed_status == "VERIFIED" else feed_status,
                status=data_status,
                fetched_at_utc=iso_utc(ref_dt),
                observed_at_utc=iso_utc(ref_dt),
                dataset_version=f"NOTAM-{digest[:8]}",
                content_sha256=digest,
                detail=(
                    f"{len(bulletins)} items ({qcode_decoded} Q-code, {expired_items} expired filtered)"
                    if data_status == "VALID"
                    else f"NOTAM feed {data_status}"
                ),
            )

        high_cnt = sum(1 for a in alerts if a["severity"] in ("CRITICAL", "HIGH"))
        result = {
            "data_status": data_status,
            "is_valid": data_status == "VALID",
            "total_count": len(bulletins),
            "qcode_count": qcode_decoded,
            "expired_count": expired_items,
            "high_impact_count": high_cnt,
            "by_airport": constraints,
            "airspace_notams": airspace_notams,
            "alerts": alerts,
            "provenance": prov,
        }

        return {
            "notam_data": result,
            "_provenance": prov,
            "_kpi": [
                {"k": "STATUS", "v": data_status},
                {"k": "Q-CODE", "v": f"{qcode_decoded}/{len(bulletins)}"},
                {"k": "IMPACT", "v": f"{high_cnt} HIGH" if high_cnt else "NOMINAL"},
                {"k": "EXPIRED", "v": str(expired_items)},
            ],
            "_ui": result,
            "_summary": f"[{data_status}] {len(bulletins)} NOTAMs ({qcode_decoded} Q-Code) · {high_cnt} high impact",
        }

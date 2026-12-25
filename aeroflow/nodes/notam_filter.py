"""NOTAMFilterNode v3.0 — ICAO Q-Code + E-Item NLP (daily schedule, military, WIP, aircraft exemptions) + exact boundary TTL."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, parse_iso_utc, sha256_short, utc_now
from aeroflow.adapters.notam_feed import ExternalNOTAMAdapter
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.notam import parse_single_notam, split_notam_bulletins

_NOTAM_API = ExternalNOTAMAdapter(ttl_sec=300)


class NOTAMFilterNode(DispatchNode):
    NODE_TYPE = "NOTAMFilter"
    TITLE = "NOTAM 航行通告"
    SUBTITLE = "AIXM 5.1 · SNOWTAM · Q-Code"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 15 / AIXM 5.1 & GRF SNOWTAM"
    DESCRIPTION = "结合 ICAO Q 码与 E 项自由文本规则（军航活动、分时段施工、跑道关闭、LDA 缩短及特定机型豁免），自动过滤过期与非生效时段通告，输出精确缓存过期边界。"
    SPEC_NOTES = [
        "支持 Q 码解析（QMRLC / QICXX / QILAS / QRTCA 等）与 E 项 NLP 补充（DAILY 0200-0600、MIL EXER、WIP、EXC B737 等）。",
        "支持开箱即用的 MANUAL_SCREENED 本地审校模式及可插拔 EXTERNAL_API（FAA/AIS NOTAM API）实时接入。",
    ]
    WIDGET = "notam_panel"
    TIME_SENSITIVE = True

    INPUTS = [
        {"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True},
        {"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型", "optional": True},
    ]
    OUTPUTS = [{"name": "notam_data", "type": "NOTAM_DATA", "label": "航行通告"}]
    PARAMS = [
        {
            "name": "notam_source",
            "label": "NOTAM 数据源",
            "type": "select",
            "default": "MANUAL_SCREENED",
            "options": [
                {"value": "MANUAL_SCREENED", "label": "LOCAL · 签派审校报文 (Q-Code + E-Item NLP)"},
                {"value": "EXTERNAL_API", "label": "LIVE · 外部 FAA / AIS NOTAM API (需环境变量)"},
            ],
        },
        {
            "name": "feed_status",
            "label": "通告源审校状态",
            "type": "select",
            "default": "VERIFIED",
            "options": [
                {"value": "VERIFIED", "label": "VERIFIED · 已核实有效"},
                {"value": "EXPIRED", "label": "EXPIRED · 报文超期（触发阻断）"},
                {"value": "UNAVAILABLE", "label": "UNAVAILABLE · 数据源中断（触发阻断）"},
            ],
        },
        {
            "name": "raw_notams",
            "label": "原始 NOTAM 报文 (支持 Q 码与 E 项自由文本)",
            "type": "textarea",
            "default": "A0812/26 NOTAMN Q) ZBPE/QMXLC/IV/M/A/000/999/4004N11635E005 A) ZBAA B) 2612240000 C) 2612312359 E) TWY B3 CLSD FOR WIP\nA0915/26 NOTAMN Q) ZSHA/QFAXX/IV/NBO/A/000/999/3112N12120E005 A) ZSSS B) 2612240000 C) 2612312359 E) BIRD ACTIVITY VICINITY AD",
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
        ac = inputs.get("aircraft")
        ac_code = ac.get("code") if isinstance(ac, dict) else None

        source = str(params.get("notam_source", "MANUAL_SCREENED")).upper()
        feed_status = str(params.get("feed_status", "VERIFIED")).upper()
        bulletins: List[str] = []
        api_prov: Optional[Dict[str, Any]] = None

        if source == "EXTERNAL_API":
            icaos = []
            if task:
                for k in ("dep", "dest", "altn", "altn2", "takeoff_altn"):
                    if task.get(k):
                        icaos.append(task[k]["icao"])
            resp = _NOTAM_API.fetch_notams(icaos or ["ZBAA", "ZSSS"], allow_live=allow_live, force_refresh=force_refresh)
            bulletins = resp["notams"]
            api_prov = resp["provenance"]
            data_status = "VALID" if api_prov["status"] == "OK" else api_prov["status"]
        else:
            raw = str(params.get("raw_notams") or "")
            bulletins = split_notam_bulletins(raw)
            data_status = "VALID" if feed_status == "VERIFIED" else feed_status

        constraints: Dict[str, Dict[str, Any]] = {}
        alerts: List[Dict[str, str]] = []
        expired_items = 0
        qcode_decoded = 0
        aixm51_count = 0
        snowtam_count = 0
        ambiguous_items: List[Dict[str, Any]] = []
        airspace_notams: List[Dict[str, Any]] = []
        boundary_dts = []

        for item in bulletins:
            p = parse_single_notam(item, ref_dt, aircraft_code=ac_code)
            if p["qcode"]:
                qcode_decoded += 1
            if p.get("classification_mode") == "AIXM_5_1_STATE_MACHINE":
                aixm51_count += 1
            if p.get("snowtam_rcr"):
                snowtam_count += 1
            for ts_key in ("valid_from_utc", "valid_to_utc"):
                if p.get(ts_key):
                    dt = parse_iso_utc(p[ts_key])
                    if dt and dt > ref_dt:
                        boundary_dts.append(dt)

            if p["is_expired"] or p["is_future"]:
                expired_items += 1
                alerts.append({"icao": p["icao"], "severity": "EXPIRED", "tag": "EXPIRED" if p["is_expired"] else "FUTURE", "text": p["text"]})
                continue

            if p.get("requires_manual_verification"):
                ambiguous_items.append(
                    {
                        "icao": p["icao"],
                        "reason": p.get("ambiguity_reason") or "Unstructured NOTAM requires manual verification",
                        "text": p["text"],
                    }
                )

            if not (p["schedule_inactive"] or p["exempted_aircraft"]):
                entry = constraints.setdefault(
                    p["icao"],
                    {
                        "runway_closed": False,
                        "ils_unserviceable": False,
                        "lda_override_m": None,
                        "snowtam_rcr": None,
                        "qcodes": [],
                        "notes": [],
                    },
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
                if p.get("snowtam_rcr"):
                    entry["snowtam_rcr"] = p["snowtam_rcr"]
                if p["airspace_restricted"]:
                    airspace_notams.append(p)

            alerts.append({"icao": p["icao"], "severity": p["severity"], "tag": p["tag"], "text": p["text"]})

        earliest_boundary = min(boundary_dts) if boundary_dts else None
        digest = sha256_short(bulletins)
        if api_prov is not None:
            prov = {**api_prov, "status": data_status}
        else:
            prov = build_provenance(
                provider="ais_aixm51_snowtam_deterministic",
                mode="MANUAL_SCREENED" if feed_status == "VERIFIED" else feed_status,
                status=data_status,
                fetched_at_utc=iso_utc(ref_dt),
                observed_at_utc=iso_utc(ref_dt),
                expires_at_utc=iso_utc(earliest_boundary) if earliest_boundary else None,
                dataset_version=f"NOTAM-{digest[:8]}",
                content_sha256=digest,
                detail=(
                    f"{len(bulletins)} items ({qcode_decoded} structured, {aixm51_count} AIXM 5.1, {snowtam_count} SNOWTAM, {len(ambiguous_items)} manual-hold)"
                    if data_status == "VALID"
                    else f"NOTAM feed {data_status}"
                ),
            )

        high_cnt = sum(1 for a in alerts if a["severity"] in ("CRITICAL", "HIGH", "AMBIGUOUS_HOLD"))
        result = {
            "data_status": data_status,
            "is_valid": data_status == "VALID",
            "total_count": len(bulletins),
            "qcode_count": qcode_decoded,
            "aixm51_count": aixm51_count,
            "snowtam_count": snowtam_count,
            "has_ambiguous_notams": len(ambiguous_items) > 0,
            "ambiguous_items": ambiguous_items,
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
            "_cache_valid_until_utc": iso_utc(earliest_boundary) if earliest_boundary else None,
            "_kpi": [
                {"k": "STATUS", "v": "MANUAL HOLD" if ambiguous_items else data_status},
                {"k": "AIXM/Q", "v": f"{aixm51_count}/{qcode_decoded}"},
                {"k": "SNOWTAM", "v": str(snowtam_count)},
                {"k": "IMPACT", "v": f"{high_cnt} HIGH" if high_cnt else "NOMINAL"},
            ],
            "_ui": result,
            "_summary": f"[{data_status}] {len(bulletins)} items (AIXM {aixm51_count} · GRF {snowtam_count} · Hold {len(ambiguous_items)})",
        }

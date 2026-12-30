"""NOTAMFilterNode v3.0 — ICAO Q-Code + E-Item NLP (daily schedule, military, WIP, aircraft exemptions) + exact boundary TTL."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.adapters.base import build_provenance, iso_utc, parse_iso_utc, sha256_short, utc_now
from aeroflow.adapters.notam_feed import ExternalNOTAMAdapter
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.geodesy import haversine_nm
from aeroflow.physics.notam import parse_notam_items, split_notam_bulletins

_NOTAM_API = ExternalNOTAMAdapter(ttl_sec=300)


class NOTAMFilterNode(DispatchNode):
    NODE_TYPE = "NOTAMFilter"
    TITLE = "NOTAM 航行通告"
    SUBTITLE = "AIXM 5.1 · SNOWTAM · Q-Code"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 15 / AIXM 5.1 & GRF SNOWTAM"
    DESCRIPTION = "结合 AIXM 5.1 全要素状态机、ICAO GRF SNOWTAM 与 Q 码规则，按起飞/目的地/备降场各自飞越与到达暴露时间窗进行过滤，区分多跑道局部关闭与全机场关闭，输出精确缓存过期边界。"
    SPEC_NOTES = [
        "完整展开多要素 AIXM 5.1 XML，避免信息截断；按 DEP/DEST/ALTN 实际 ETA 暴露时间窗判定通告生效性。",
        "严格区分 TORA 与 LDA 缩短通告，并识别多跑道枢纽单跑道关闭（部分降级）与单跑道/全机场关闭（红线拦截）。",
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
                {"value": "MANUAL_SCREENED", "label": "LOCAL · 签派审校报文 (AIXM 5.1 / SNOWTAM / Q-Code)"},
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
            "label": "原始 NOTAM 报文 (支持 AIXM 5.1 / SNOWTAM / Q 码)",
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

        # Compute per-airport flight exposure windows [start, end] & runway counts
        est_eet_min = 120
        apt_by_icao: Dict[str, Dict[str, Any]] = {}
        windows_by_icao: Dict[str, Tuple[Any, Any]] = {}
        if task:
            gc = haversine_nm(task["dep"]["lat"], task["dep"]["lon"], task["dest"]["lat"], task["dest"]["lon"])
            est_eet_min = max(45, round((gc * float(task.get("route_factor", 1.07)) / 440.0) * 60.0 + 25.0))
            dest_eta = ref_dt + timedelta(minutes=est_eet_min)
            for k in ("dep", "dest", "altn", "altn2", "takeoff_altn", "redispatch_dest1"):
                apt = task.get(k)
                if not isinstance(apt, dict) or not apt.get("icao"):
                    continue
                code = str(apt["icao"]).upper()
                apt_by_icao[code] = apt
                if k == "dep":
                    windows_by_icao[code] = (ref_dt - timedelta(minutes=15), ref_dt + timedelta(minutes=60))
                elif k == "takeoff_altn":
                    windows_by_icao[code] = (ref_dt, ref_dt + timedelta(minutes=120))
                elif k == "dest":
                    windows_by_icao[code] = (dest_eta - timedelta(minutes=60), dest_eta + timedelta(minutes=120))
                else:
                    windows_by_icao[code] = (dest_eta - timedelta(minutes=30), dest_eta + timedelta(minutes=180))
            default_win = (ref_dt, dest_eta + timedelta(minutes=60))
        else:
            default_win = (ref_dt, ref_dt + timedelta(minutes=180))

        source = str(params.get("notam_source", "MANUAL_SCREENED")).upper()
        feed_status = str(params.get("feed_status", "VERIFIED")).upper()
        bulletins: List[str] = []
        api_prov: Optional[Dict[str, Any]] = None

        if source == "EXTERNAL_API":
            icaos = list(apt_by_icao.keys()) or ["ZBAA", "ZSSS"]
            resp = _NOTAM_API.fetch_notams(icaos, allow_live=allow_live, force_refresh=force_refresh)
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
        total_parsed_items = 0
        ambiguous_items: List[Dict[str, Any]] = []
        airspace_notams: List[Dict[str, Any]] = []
        boundary_dts = []

        # Expand all bulletins (including multi-feature AIXM 5.1 XML!)
        expanded_raw: List[Dict[str, Any]] = []
        for item in bulletins:
            # First pass with flight-wide window to discover target ICAO(s)
            prelim = parse_notam_items(
                item,
                reference_utc=ref_dt,
                aircraft_code=ac_code,
                window_start_utc=default_win[0],
                window_end_utc=default_win[1],
            )
            for p in prelim:
                w_start, w_end = windows_by_icao.get(p["icao"], default_win)
                # Re-check exact airport exposure window boundaries
                vf = parse_iso_utc(p.get("valid_from_utc"))
                vt = parse_iso_utc(p.get("valid_to_utc"))
                p["is_expired"] = bool(vt and w_start > vt)
                p["is_future"] = bool(vf and w_end < vf)
                expanded_raw.append(p)

        for p in expanded_raw:
            total_parsed_items += 1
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
                        "partial_runway_closed": False,
                        "all_runways_closed": False,
                        "closed_runways": [],
                        "ils_unserviceable": False,
                        "lda_override_m": None,
                        "tora_override_m": None,
                        "snowtam_rcr": None,
                        "qcodes": [],
                        "notes": [],
                    },
                )
                entry["notes"].append(p["text"])
                if p["qcode"]:
                    entry["qcodes"].append(p["qcode"])
                if p["runway_closed"]:
                    if p.get("all_runways_closed"):
                        entry["all_runways_closed"] = True
                    for rwy_id in p.get("closed_runways") or []:
                        if rwy_id not in entry["closed_runways"]:
                            entry["closed_runways"].append(rwy_id)
                if p["ils_unserviceable"]:
                    entry["ils_unserviceable"] = True
                if p.get("lda_override_m") is not None:
                    prev_lda = entry["lda_override_m"]
                    entry["lda_override_m"] = min(prev_lda, p["lda_override_m"]) if prev_lda else p["lda_override_m"]
                if p.get("tora_override_m") is not None:
                    prev_tora = entry["tora_override_m"]
                    entry["tora_override_m"] = min(prev_tora, p["tora_override_m"]) if prev_tora else p["tora_override_m"]
                if p.get("snowtam_rcr"):
                    entry["snowtam_rcr"] = p["snowtam_rcr"]
                if p["airspace_restricted"]:
                    airspace_notams.append(p)

            alerts.append({"icao": p["icao"], "severity": p["severity"], "tag": p["tag"], "text": p["text"]})

        # Resolve multi-runway partial closure vs full aerodrome closure
        for code, entry in constraints.items():
            apt_info = apt_by_icao.get(code)
            rwy_count = len(apt_info.get("runways") or []) if apt_info else 1
            if entry["all_runways_closed"]:
                entry["runway_closed"] = True
            elif entry["closed_runways"]:
                if rwy_count <= 1 or len(entry["closed_runways"]) >= rwy_count:
                    entry["runway_closed"] = True
                else:
                    entry["partial_runway_closed"] = True
                    entry["runway_closed"] = False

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
                    f"{total_parsed_items} items ({qcode_decoded} structured, {aixm51_count} AIXM 5.1, {snowtam_count} SNOWTAM, {len(ambiguous_items)} manual-hold)"
                    if data_status == "VALID"
                    else f"NOTAM feed {data_status}"
                ),
            )

        high_cnt = sum(1 for a in alerts if a["severity"] in ("CRITICAL", "HIGH", "AMBIGUOUS_HOLD"))
        result = {
            "data_status": data_status,
            "is_valid": data_status == "VALID",
            "total_count": total_parsed_items,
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
            "_summary": f"[{data_status}] {total_parsed_items} items (AIXM {aixm51_count} · GRF {snowtam_count} · Hold {len(ambiguous_items)})",
        }

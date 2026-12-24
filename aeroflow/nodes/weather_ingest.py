"""
WeatherIngestNode — Live NOAA AWC / Manual METAR+TAF ingestion with strict fail-closed
freshness validation, dual-alternate support, and runway wind vector decomposition.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, sha256_short, utc_now
from aeroflow.adapters.noaa_awc import NOAAWeatherAdapter
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import density_altitude_ft
from aeroflow.physics.metar import compute_runway_wind_components, parse_metar

_NOAA_ADAPTER = NOAAWeatherAdapter(ttl_sec=300)


class WeatherIngestNode(DispatchNode):
    NODE_TYPE = "WeatherIngest"
    TITLE = "气象报文与跑道风"
    SUBTITLE = "NOAA Live / Strict METAR"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 3 / NOAA AWC Feed"
    DESCRIPTION = "支持一键拉取 NOAA Aviation Weather Center 全球实时 METAR/TAF 或手工录入报文。强制校验四字码匹配、报文完整性与观测时效（过期/无效数据一律阻断放行）。"
    SPEC_NOTES = [
        "LIVE_NOAA 模式直接拉取 https://aviationweather.gov 全球实时 METAR/TAF，完整保留观测时间与数据源版本号。",
        "Fail-Closed 安全门禁：缺时间戳、缺能见度/风组、四字码不匹配或超最大有效时长（默认 90 分钟）立即标记 INVALID/EXPIRED，下游门禁强制 NO-GO。",
        "同时覆盖起飞场、目的地、主备降场（ALTN 1）及第二备降场（ALTN 2）。",
    ]
    WIDGET = "wx_panel"
    TIME_SENSITIVE = True

    INPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划", "optional": True}]
    OUTPUTS = [{"name": "wx_data", "type": "WX_DATA", "label": "航空气象"}]
    PARAMS = [
        {
            "name": "data_mode",
            "label": "数据源模式",
            "type": "select",
            "default": "MANUAL",
            "options": [
                {"value": "LIVE_NOAA", "label": "LIVE · NOAA AWC 实时 METAR/TAF"},
                {"value": "MANUAL", "label": "MANUAL · 手工输入报文（严格时效校验）"},
            ],
        },
        {"name": "max_age_min", "label": "METAR 最大有效时长", "type": "number", "default": 90, "min": 15, "max": 360, "step": 15, "unit": "min"},
        {
            "name": "dep_metar",
            "label": "起飞场 METAR (MANUAL模式)",
            "type": "textarea",
            "default": "METAR ZBAA 241700Z 35012KT CAVOK 04/M06 Q1024 NOSIG",
        },
        {
            "name": "dest_metar",
            "label": "目的地 METAR (MANUAL模式)",
            "type": "textarea",
            "default": "METAR ZSSS 241700Z 02010KT 8000 SCT035 12/06 Q1018 NOSIG",
        },
        {
            "name": "altn_metar",
            "label": "主备降场 METAR (ALTN 1)",
            "type": "textarea",
            "default": "METAR ZSHC 241700Z 07008KT CAVOK 13/05 Q1019 NOSIG",
        },
        {
            "name": "altn2_metar",
            "label": "第二备降场 METAR (ALTN 2, 可选)",
            "type": "textarea",
            "default": "",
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
        mode = str(params.get("data_mode", "MANUAL")).upper()
        max_age = int(params.get("max_age_min") or 90)

        roles = [
            ("dep", "DEP", task["dep"] if task else None, str(params.get("dep_metar") or "")),
            ("dest", "DEST", task["dest"] if task else None, str(params.get("dest_metar") or "")),
            ("altn", "ALTN1", task["altn"] if task else None, str(params.get("altn_metar") or "")),
        ]
        if task and task.get("altn2"):
            roles.append(("altn2", "ALTN2", task["altn2"], str(params.get("altn2_metar") or "")))
        elif str(params.get("altn2_metar") or "").strip():
            roles.append(("altn2", "ALTN2", None, str(params.get("altn2_metar") or "")))

        live_stations: Dict[str, Any] = {}
        feed_prov: Optional[Dict[str, Any]] = None
        if mode == "LIVE_NOAA":
            icaos = [apt["icao"] for _, _, apt, _ in roles if apt]
            if not icaos:
                raise ValueError("LIVE_NOAA mode requires FlightSchedule connected to supply ICAO station codes.")
            live_resp = _NOAA_ADAPTER.fetch_station_weather(
                icaos, allow_live=allow_live, force_refresh=force_refresh
            )
            live_stations = live_resp["stations"]
            feed_prov = live_resp["provenance"]

        bundle: Dict[str, Any] = {}
        invalid_roles: List[str] = []
        expired_roles: List[str] = []
        observed_times: List[str] = []

        for key, label, apt, manual_raw in roles:
            expected_icao = apt["icao"] if apt else None
            rwy_hdg = apt["rwy_hdg_deg"] if apt else None

            raw_text = manual_raw
            explicit_obs = None
            prov_meta = {"provider": "manual_metar", "mode": "MANUAL", "fetched_at_utc": iso_utc(ref_dt)}
            taf_info = None

            if mode == "LIVE_NOAA" and expected_icao:
                st = live_stations.get(expected_icao) or {}
                m_obj = st.get("metar")
                taf_info = st.get("taf")
                if m_obj and m_obj.get("raw"):
                    raw_text = m_obj["raw"]
                    explicit_obs = m_obj.get("observed_at_utc")
                else:
                    raw_text = ""
                prov_meta = dict(feed_prov or {})

            parsed = parse_metar(
                raw_text=raw_text,
                role=label,
                runway_hdg_deg=rwy_hdg,
                expected_icao=expected_icao,
                reference_utc=ref_dt,
                max_age_min=max_age,
                explicit_observed_utc=explicit_obs,
                provenance_meta=prov_meta,
            )
            if apt:
                active_rwy = apt["primary_rwy"]
                if parsed["wind_components"]["tailwind_kt"] > 0 and apt.get("runways"):
                    primary_geom = apt["runways"][0]
                    he_ident = primary_geom.get("he_ident")
                    le_hdg = primary_geom.get("le_hdg_deg", rwy_hdg)
                    if he_ident and le_hdg is not None:
                        recip_hdg = (float(le_hdg) + 180.0) % 360.0
                        recip_wc = compute_runway_wind_components(
                            recip_hdg,
                            parsed["wind_dir_deg"],
                            parsed["wind_kt"],
                            parsed["gust_kt"],
                        )
                        if recip_wc["headwind_kt"] > parsed["wind_components"]["headwind_kt"]:
                            parsed["wind_components"] = recip_wc
                            active_rwy = he_ident
                parsed["runway"] = active_rwy
                parsed["density_alt_ft"] = density_altitude_ft(apt["elev_ft"], parsed["qnh_hpa"], parsed["temp_c"])
            if taf_info:
                parsed["taf"] = taf_info

            if parsed["observed_at_utc"]:
                observed_times.append(parsed["observed_at_utc"])
            if parsed["data_status"] == "INVALID":
                invalid_roles.append(f"{label}({expected_icao or parsed['icao']}): {', '.join(parsed['validation_errors'])}")
            elif parsed["data_status"] == "EXPIRED":
                expired_roles.append(f"{label}({expected_icao or parsed['icao']}): {', '.join(parsed['validation_errors'])}")

            bundle[key] = parsed

        overall_status = "VALID"
        if invalid_roles:
            overall_status = "INVALID"
        elif expired_roles:
            overall_status = "EXPIRED"
        elif feed_prov and feed_prov["status"] == "UNAVAILABLE":
            overall_status = "UNAVAILABLE"

        oldest_obs = min(observed_times) if observed_times else None
        raw_concat = "|".join(bundle[k]["raw"] for k in sorted(bundle.keys()))
        prov = build_provenance(
            provider=feed_prov["provider"] if feed_prov else "manual_metar",
            mode=feed_prov["mode"] if feed_prov else "MANUAL",
            status=overall_status,
            fetched_at_utc=(feed_prov["fetched_at_utc"] if feed_prov else iso_utc(ref_dt)),
            observed_at_utc=oldest_obs,
            dataset_version=(feed_prov["dataset_version"] if feed_prov else f"MANUAL-WX-{sha256_short(raw_concat)[:8]}"),
            content_sha256=sha256_short(raw_concat),
            detail="; ".join(invalid_roles + expired_roles) or f"{mode} · {len(roles)} stations validated",
        )

        bundle["_meta"] = {
            "mode": mode,
            "overall_status": overall_status,
            "all_valid": overall_status == "VALID",
            "invalid_roles": invalid_roles,
            "expired_roles": expired_roles,
            "reference_utc": iso_utc(ref_dt),
            "max_age_min": max_age,
            "provenance": prov,
        }

        dest = bundle["dest"]
        dest_xw = dest["wind_components"]["peak_crosswind_kt"]
        return {
            "wx_data": bundle,
            "_provenance": prov,
            "_kpi": [
                {"k": "SOURCE", "v": "LIVE NOAA" if mode == "LIVE_NOAA" else "MANUAL"},
                {"k": "VALIDITY", "v": overall_status},
                {"k": "DEST VIS", "v": f"{dest['vis_m']} m"},
                {"k": "DEST XW", "v": f"{dest_xw:.1f} kt"},
            ],
            "_ui": bundle,
            "_summary": f"[{overall_status}] {prov['provider']} · DEST {dest['icao']} {dest['vis_m']}m · XW {dest_xw:.1f}kt",
        }

"""
WeatherIngestNode v3.0 — Live NOAA AWC / Strict Manual METAR + Asymmetric TAF + RVR +
VAA/TCA/SWXA advisory screening + exact boundary cache expiration + What-If snapshot sharing.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, parse_iso_utc, sha256_short, utc_now
from aeroflow.adapters.noaa_awc import NOAAWeatherAdapter
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.atmosphere import density_altitude_ft
from aeroflow.physics.geodesy import haversine_nm
from aeroflow.physics.metar import compute_runway_wind_components, parse_metar
from aeroflow.physics.taf import evaluate_taf_window, screen_special_advisories

_NOAA_ADAPTER = NOAAWeatherAdapter(ttl_sec=300)


class WeatherIngestNode(DispatchNode):
    NODE_TYPE = "WeatherIngest"
    TITLE = "气象报文与跑道风"
    SUBTITLE = "NOAA METAR · Asym TAF · RVR"
    CATEGORY = "Environment"
    STANDARD_REF = "ICAO Annex 3 / CCAR-121.619 / NOAA AWC"
    DESCRIPTION = "拉取 NOAA AWC 全球实时 METAR/TAF 或严格校验手工报文。支持多段 RVR、CCAR-121 非对称 BECMG（变坏起始生效/变好结束生效）、分角色 TEMPO/PROB、VAA/TCA/SWXA 特情筛查及精确时间窗边界缓存。"
    SPEC_NOTES = [
        "非对称 TAF 窗口：BECMG 变坏自窗口起始即生效，变好仅在窗口结束后生效；区分目的地与备降场 PROB30 规则。",
        "自动计算全站最早 METAR 过期时间与 TAF 状态跃迁边界并输出至引擎缓存，防止临界点命中脏缓存。",
        "并发 What-If 场景通过上下文 external_snapshot 共享上游拉取结果，避免重复冲击外部气象源。",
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
        {"name": "dep_metar", "label": "起飞场 METAR (MANUAL)", "type": "textarea", "default": "METAR ZBAA 241700Z 35012KT CAVOK 04/M06 Q1024 NOSIG"},
        {"name": "dest_metar", "label": "目的地 METAR (MANUAL)", "type": "textarea", "default": "METAR ZSSS 241700Z 02010KT 8000 SCT035 12/06 Q1018 NOSIG"},
        {"name": "dest_taf", "label": "目的地 TAF (非对称 BECMG/TEMPO)", "type": "textarea", "default": ""},
        {"name": "altn_metar", "label": "主备降场 METAR (ALTN 1)", "type": "textarea", "default": "METAR ZSHC 241700Z 07008KT CAVOK 13/05 Q1019 NOSIG"},
        {"name": "altn_taf", "label": "主备降场 TAF (ALTN 1, 可选)", "type": "textarea", "default": ""},
        {"name": "altn2_metar", "label": "第二备降场 METAR (ALTN 2, 可选)", "type": "textarea", "default": ""},
        {"name": "altn2_taf", "label": "第二备降场 TAF (ALTN 2, 可选)", "type": "textarea", "default": ""},
        {"name": "to_altn_metar", "label": "起飞备降场 METAR (T/O ALTN, 可选)", "type": "textarea", "default": ""},
        {"name": "to_altn_taf", "label": "起飞备降场 TAF (T/O ALTN, 可选)", "type": "textarea", "default": ""},
        {"name": "dest1_metar", "label": "二次放行初始目的地 METAR (DEST1, 可选)", "type": "textarea", "default": ""},
        {"name": "dest1_taf", "label": "二次放行初始目的地 TAF (DEST1, 可选)", "type": "textarea", "default": ""},
        {"name": "special_advisories", "label": "特情通告 (VAA / TCA / SWXA, 可选)", "type": "textarea", "default": ""},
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
        ext_snap: Dict[str, Any] = ctx.get("external_snapshot", {})

        task = inputs.get("flight_task")
        mode = str(params.get("data_mode", "MANUAL")).upper()
        max_age = int(params.get("max_age_min") or 90)

        est_eet_min = 120
        if task:
            gc = haversine_nm(task["dep"]["lat"], task["dep"]["lon"], task["dest"]["lat"], task["dest"]["lon"])
            est_eet_min = max(45, round((gc * float(task.get("route_factor", 1.07)) / 440.0) * 60.0 + 25.0))
        std_dt = parse_iso_utc(task.get("std_utc")) if (task and task.get("std_utc")) else None
        dep_anchor_dt = std_dt or ref_dt
        dest_eta_dt = dep_anchor_dt + timedelta(minutes=est_eet_min)

        roles = [
            ("dep", "DEP", task["dep"] if task else None, str(params.get("dep_metar") or ""), ""),
            ("dest", "DEST", task["dest"] if task else None, str(params.get("dest_metar") or ""), str(params.get("dest_taf") or "")),
            ("altn", "ALTN1", task["altn"] if task else None, str(params.get("altn_metar") or ""), str(params.get("altn_taf") or "")),
        ]
        if task and task.get("altn2"):
            roles.append(("altn2", "ALTN2", task["altn2"], str(params.get("altn2_metar") or ""), str(params.get("altn2_taf") or "")))
        elif str(params.get("altn2_metar") or "").strip():
            roles.append(("altn2", "ALTN2", None, str(params.get("altn2_metar") or ""), str(params.get("altn2_taf") or "")))

        if task and task.get("takeoff_altn"):
            roles.append(("to_altn", "TO_ALTN", task["takeoff_altn"], str(params.get("to_altn_metar") or ""), str(params.get("to_altn_taf") or "")))
        elif str(params.get("to_altn_metar") or "").strip():
            roles.append(("to_altn", "TO_ALTN", None, str(params.get("to_altn_metar") or ""), str(params.get("to_altn_taf") or "")))

        # P0-14 Fix: wire B044 Redispatch DEST_1 weather ingestion whenever configured (never fail-open!)
        if task and task.get("redispatch_enabled") and task.get("redispatch_dest1"):
            d1_metar = str(params.get("dest1_metar") or "").strip()
            d1_taf = str(params.get("dest1_taf") or "").strip()
            if mode == "LIVE_NOAA" or d1_metar or d1_taf:
                roles.append(("dest1", "DEST1", task["redispatch_dest1"], d1_metar, d1_taf))
        elif str(params.get("dest1_metar") or "").strip():
            roles.append(("dest1", "DEST1", None, str(params.get("dest1_metar") or ""), str(params.get("dest1_taf") or "")))

        live_stations: Dict[str, Any] = {}
        feed_prov: Optional[Dict[str, Any]] = None
        if mode == "LIVE_NOAA":
            icaos = [apt["icao"] for _, _, apt, _, _ in roles if apt]
            if not icaos:
                raise ValueError("LIVE_NOAA mode requires FlightSchedule connected to supply ICAO station codes.")
            snap_key = f"noaa_wx:{','.join(sorted(set(icaos)))}"
            if snap_key in ext_snap and not force_refresh:
                live_resp = ext_snap[snap_key]
            else:
                live_resp = _NOAA_ADAPTER.fetch_station_weather(
                    icaos, allow_live=allow_live, force_refresh=force_refresh
                )
                ext_snap[snap_key] = live_resp
            live_stations = live_resp["stations"]
            feed_prov = live_resp["provenance"]

        bundle: Dict[str, Any] = {}
        invalid_roles: List[str] = []
        expired_roles: List[str] = []
        observed_times: List[str] = []
        boundary_dts = []

        for key, label, apt, manual_raw, manual_taf in roles:
            expected_icao = apt["icao"] if apt else None
            rwy_hdg = apt["rwy_hdg_deg"] if apt else None

            raw_text = manual_raw
            raw_taf_str = manual_taf.strip()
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
                if taf_info and taf_info.get("raw"):
                    raw_taf_str = taf_info["raw"]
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

            if parsed.get("expires_at_utc"):
                exp_dt = parse_iso_utc(parsed["expires_at_utc"])
                if exp_dt and exp_dt > ref_dt:
                    boundary_dts.append(exp_dt)

            active_rwy_hdg = rwy_hdg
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
                            wind_variable=bool(parsed.get("wind_variable")),
                            var_from_deg=parsed.get("wind_var_from_deg"),
                            var_to_deg=parsed.get("wind_var_to_deg"),
                        )
                        if recip_wc["headwind_kt"] > parsed["wind_components"]["headwind_kt"]:
                            parsed["wind_components"] = recip_wc
                            active_rwy = he_ident
                            active_rwy_hdg = recip_hdg
                parsed["runway"] = active_rwy
                parsed["density_alt_ft"] = density_altitude_ft(apt["elev_ft"], parsed["qnh_hpa"], parsed["temp_c"])

            # Compute role-specific ETA anchored on STD (including DEST->ALTN diversion time for alternates!)
            if key == "dep":
                eval_eta = dep_anchor_dt
            elif key == "to_altn":
                eval_eta = dep_anchor_dt + timedelta(minutes=45)
            elif key == "dest1" and task and apt:
                d1_gc = haversine_nm(task["dep"]["lat"], task["dep"]["lon"], apt["lat"], apt["lon"])
                d1_eet = max(45, round((d1_gc * float(task.get("route_factor", 1.07)) / 440.0) * 60.0 + 25.0))
                eval_eta = dep_anchor_dt + timedelta(minutes=d1_eet)
            elif key in ("altn", "altn2") and task and apt:
                div_nm = haversine_nm(task["dest"]["lat"], task["dest"]["lon"], apt["lat"], apt["lon"])
                div_min = max(20, round((div_nm / 360.0) * 60.0 + 15.0))
                eval_eta = dest_eta_dt + timedelta(minutes=div_min)
            else:
                eval_eta = dest_eta_dt

            parsed["eval_eta_utc"] = iso_utc(eval_eta)
            taf_role = "TO_ALTN" if key == "to_altn" else ("ALTN" if key in ("altn", "altn2") else "DEST")
            # Per-runway RVR takes precedence when active runway has explicit RVR report
            rwy_rvr = (parsed.get("rvr_by_runway") or {}).get(str(parsed.get("runway") or "").upper())
            best_rvr = rwy_rvr if rwy_rvr is not None else parsed.get("lowest_rvr_m")
            eff_vis = best_rvr if (best_rvr is not None and parsed["is_valid"]) else parsed["vis_m"]
            eff_ceil = parsed["ceiling_m"]
            eff_ts = bool(parsed["has_thunderstorm"])
            eff_wet = bool(parsed["is_wet_runway"])

            # Fold METAR 2-hour TREND (TEMPO/BECMG) conservatively for departure / short-leg arrivals
            tr_ev = parsed.get("trend_eval")
            if isinstance(tr_ev, dict) and tr_ev.get("kind") in ("TEMPO", "BECMG") and parsed["is_valid"]:
                if tr_ev.get("vis_m") is not None:
                    eff_vis = min(eff_vis, int(tr_ev["vis_m"]))
                if tr_ev.get("ceiling_m") is not None:
                    eff_ceil = min(eff_ceil, int(tr_ev["ceiling_m"]))
                eff_ts = eff_ts or bool(tr_ev.get("has_ts"))
                eff_wet = eff_wet or bool(tr_ev.get("is_wet"))

            taf_missing_for_long_leg = False
            eta_wc = dict(parsed["wind_components"])

            if raw_taf_str:
                taf_eval = evaluate_taf_window(
                    raw_taf_str,
                    eta_utc=eval_eta,
                    window_half_hours=1.0,
                    expected_icao=expected_icao,
                    role=taf_role,
                )
                parsed["taf"] = taf_info or {"raw": raw_taf_str}
                parsed["taf_eval"] = taf_eval
                if taf_eval.get("next_transition_utc"):
                    tr_dt = parse_iso_utc(taf_eval["next_transition_utc"])
                    if tr_dt and tr_dt > ref_dt:
                        boundary_dts.append(tr_dt)

                if taf_eval.get("available") and taf_eval.get("valid_for_eta") and parsed["is_valid"]:
                    body_v = int(taf_eval.get("body_vis_m", taf_eval["worst_vis_m"]))
                    body_c = int(taf_eval.get("body_ceiling_m", taf_eval["worst_ceiling_m"]))
                    temp_v = int(taf_eval.get("temp_vis_m", taf_eval["worst_vis_m"]))
                    temp_c_m = int(taf_eval.get("temp_ceiling_m", taf_eval["worst_ceiling_m"]))
                    if key in ("dest", "altn", "altn2", "dest1") and est_eet_min > 120:
                        parsed["eta_body_vis_m"] = body_v
                        parsed["eta_body_ceiling_m"] = body_c
                        parsed["eta_temp_vis_m"] = temp_v
                        parsed["eta_temp_ceiling_m"] = temp_c_m
                        parsed["eta_vis_m"] = int(taf_eval["worst_vis_m"])
                        parsed["eta_ceiling_m"] = int(taf_eval["worst_ceiling_m"])
                        parsed["eta_has_ts"] = bool(taf_eval.get("has_thunderstorm"))
                        parsed["eta_is_wet"] = bool(taf_eval.get("is_wet_runway"))
                    else:
                        parsed["eta_body_vis_m"] = min(eff_vis, body_v)
                        parsed["eta_body_ceiling_m"] = min(eff_ceil, body_c)
                        parsed["eta_temp_vis_m"] = temp_v
                        parsed["eta_temp_ceiling_m"] = temp_c_m
                        parsed["eta_vis_m"] = min(eff_vis, int(taf_eval["worst_vis_m"]))
                        parsed["eta_ceiling_m"] = min(eff_ceil, int(taf_eval["worst_ceiling_m"]))
                        parsed["eta_has_ts"] = bool(eff_ts or taf_eval.get("has_thunderstorm"))
                        parsed["eta_is_wet"] = bool(eff_wet or taf_eval.get("is_wet_runway"))

                    if active_rwy_hdg is not None and taf_eval.get("worst_wind_kt"):
                        taf_wc = compute_runway_wind_components(
                            active_rwy_hdg,
                            taf_eval.get("worst_wind_dir_deg"),
                            int(taf_eval["worst_wind_kt"]),
                            taf_eval.get("worst_gust_kt"),
                            wind_variable=bool(taf_eval.get("worst_wind_variable")),
                        )
                        parsed["taf_wind_components"] = taf_wc
                        if taf_wc["peak_crosswind_kt"] > eta_wc["peak_crosswind_kt"]:
                            eta_wc["peak_crosswind_kt"] = taf_wc["peak_crosswind_kt"]
                            eta_wc["crosswind_kt"] = max(eta_wc["crosswind_kt"], taf_wc["crosswind_kt"])
                        if taf_wc["tailwind_kt"] > eta_wc["tailwind_kt"]:
                            eta_wc["tailwind_kt"] = taf_wc["tailwind_kt"]
                else:
                    # Cancelled TAF (CNL/NIL) or out-of-window TAF on long leg -> fail closed!
                    if taf_eval.get("cancelled"):
                        parsed["eta_body_vis_m"] = 0
                        parsed["eta_body_ceiling_m"] = 0
                        parsed["eta_temp_vis_m"] = 0
                        parsed["eta_temp_ceiling_m"] = 0
                        parsed["eta_vis_m"] = 0
                        parsed["eta_ceiling_m"] = 0
                        taf_missing_for_long_leg = True
                    else:
                        parsed["eta_body_vis_m"] = eff_vis
                        parsed["eta_body_ceiling_m"] = eff_ceil
                        parsed["eta_temp_vis_m"] = eff_vis
                        parsed["eta_temp_ceiling_m"] = eff_ceil
                        parsed["eta_vis_m"] = eff_vis
                        parsed["eta_ceiling_m"] = eff_ceil
                    parsed["eta_has_ts"] = eff_ts
                    parsed["eta_is_wet"] = eff_wet
                    if key in ("dest", "altn", "altn2", "dest1") and est_eet_min > 180:
                        taf_missing_for_long_leg = True
            else:
                parsed["taf_eval"] = {"available": False, "valid_for_eta": False}
                parsed["eta_body_vis_m"] = eff_vis
                parsed["eta_body_ceiling_m"] = eff_ceil
                parsed["eta_temp_vis_m"] = eff_vis
                parsed["eta_temp_ceiling_m"] = eff_ceil
                parsed["eta_vis_m"] = eff_vis
                parsed["eta_ceiling_m"] = eff_ceil
                parsed["eta_has_ts"] = eff_ts
                parsed["eta_is_wet"] = eff_wet
                if key in ("dest", "altn", "altn2", "dest1") and est_eet_min > 180:
                    taf_missing_for_long_leg = True

            parsed["eta_wind_components"] = eta_wc
            parsed["taf_missing_for_long_leg"] = taf_missing_for_long_leg

            if parsed["observed_at_utc"]:
                observed_times.append(parsed["observed_at_utc"])
            if parsed["data_status"] == "INVALID":
                invalid_roles.append(f"{label}({expected_icao or parsed['icao']}): {', '.join(parsed['validation_errors'])}")
            elif parsed["data_status"] == "EXPIRED":
                expired_roles.append(f"{label}({expected_icao or parsed['icao']}): {', '.join(parsed['validation_errors'])}")

            bundle[key] = parsed

        rel_icaos = [apt["icao"] for _, _, apt, _, _ in roles if apt and apt.get("icao")]
        advisories = screen_special_advisories(
            str(params.get("special_advisories") or ""),
            relevant_icaos=rel_icaos,
        )

        overall_status = "VALID"
        if invalid_roles:
            overall_status = "INVALID"
        elif expired_roles:
            overall_status = "EXPIRED"
        elif feed_prov and feed_prov["status"] == "UNAVAILABLE":
            overall_status = "UNAVAILABLE"

        oldest_obs = min(observed_times) if observed_times else None
        earliest_boundary = min(boundary_dts) if boundary_dts else None
        raw_concat = "|".join(
            f"{bundle[k]['raw']}::{bundle[k].get('taf', {}).get('raw', '')}"
            for k in sorted(bundle.keys())
        )
        prov = build_provenance(
            provider=feed_prov["provider"] if feed_prov else "manual_metar",
            mode=feed_prov["mode"] if feed_prov else "MANUAL",
            status=overall_status,
            fetched_at_utc=(feed_prov["fetched_at_utc"] if feed_prov else iso_utc(ref_dt)),
            observed_at_utc=oldest_obs,
            expires_at_utc=iso_utc(earliest_boundary) if earliest_boundary else None,
            dataset_version=(feed_prov["dataset_version"] if feed_prov else f"MANUAL-WX-{sha256_short(raw_concat)[:8]}"),
            content_sha256=sha256_short(raw_concat),
            detail="; ".join(invalid_roles + expired_roles) or f"{mode} · {len(roles)} stations validated (METAR+AsymTAF+RVR)",
        )

        bundle["_meta"] = {
            "mode": mode,
            "overall_status": overall_status,
            "all_valid": overall_status == "VALID",
            "invalid_roles": invalid_roles,
            "expired_roles": expired_roles,
            "reference_utc": iso_utc(ref_dt),
            "est_eet_min": est_eet_min,
            "est_dest_eta_utc": iso_utc(dest_eta_dt),
            "max_age_min": max_age,
            "advisories": advisories,
            "provenance": prov,
        }

        dest = bundle["dest"]
        dest_xw = dest["eta_wind_components"]["peak_crosswind_kt"]
        return {
            "wx_data": bundle,
            "_provenance": prov,
            "_cache_valid_until_utc": iso_utc(earliest_boundary) if earliest_boundary else None,
            "_kpi": [
                {"k": "SOURCE", "v": "LIVE NOAA" if mode == "LIVE_NOAA" else "MANUAL"},
                {"k": "VALIDITY", "v": overall_status},
                {"k": "DEST ETA VIS", "v": f"{dest['eta_vis_m']} m"},
                {"k": "DEST XW", "v": f"{dest_xw:.1f} kt"},
            ],
            "_ui": bundle,
            "_summary": f"[{overall_status}] {prov['provider']} · DEST {dest['icao']} {dest['eta_vis_m']}m (RWY {dest.get('runway', '-')}) · XW {dest_xw:.1f}kt",
        }

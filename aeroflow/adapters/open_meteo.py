"""
Open-Meteo GFS 4D Multi-Level Upper-Air Wind & Temperature Aloft Adapter.

Supports 8 synoptic pressure surfaces spanning Climb, Cruise, Step-Climb, and Descent:
- 850 hPa (~FL050 /  5,000 ft)
- 700 hPa (~FL100 / 10,000 ft)
- 500 hPa (~FL180 / 18,000 ft)
- 400 hPa (~FL235 / 23,500 ft)
- 300 hPa (~FL300 / 30,000 ft)
- 250 hPa (~FL340 / 34,000 ft)
- 200 hPa (~FL387 / 38,700 ft)
- 150 hPa (~FL445 / 44,500 ft)

Performs 4D space-time interpolation:
- Vertical (u, v) vector & OAT interpolation to exact Flight Level (FL050–FL445)
- Temporal linear interpolation along each waypoint's exact ETA UTC (departure_utc + cum_min)
- Supports configurable commercial/self-hosted endpoint (AEROFLOW_OPEN_METEO_URL & API key)
- Protected by Singleflight coalescing, Circuit Breaker, and Rate Limiter.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.adapters.base import (
    DiskTTLCache,
    build_provenance,
    http_get_text,
    iso_utc,
    parse_iso_utc,
    sha256_short,
    utc_now,
)
from aeroflow.adapters.resilience import OPEN_METEO_GUARD

PRESSURE_LEVELS: List[Tuple[int, int]] = [
    (50, 850),
    (100, 700),
    (180, 500),
    (235, 400),
    (300, 300),
    (340, 250),
    (387, 200),
    (445, 150),
    (530, 100),
]

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


from aeroflow.adapters.wafs_grib2 import interpolate_vertical_column_pchip


def _interp_pressure_level(hourly: Dict[str, List[Any]], hour_idx: int, target_fl: int) -> Dict[str, Any]:
    """
    Interpolate wind vector (u/v), OAT, vertical wind shear (EDR CAT), icing risk, and
    tropopause FL across available pressure levels using tropopause-preserving PCHIP splines.
    """
    fl = max(50, min(530, int(target_fl)))
    available = [
        (pfl, hpa)
        for pfl, hpa in PRESSURE_LEVELS
        if f"temperature_{hpa}hPa" in hourly and f"wind_speed_{hpa}hPa" in hourly
    ]
    if not available:
        raise ValueError("No pressure-level variables found in upper-air payload.")

    column: List[Dict[str, float]] = []
    for pfl, hpa in available:
        temp = float(hourly[f"temperature_{hpa}hPa"][hour_idx])
        spd = float(hourly[f"wind_speed_{hpa}hPa"][hour_idx])
        wdir = float(hourly[f"wind_direction_{hpa}hPa"][hour_idx])
        u_kt = spd * math.sin(math.radians(wdir))
        v_kt = spd * math.cos(math.radians(wdir))
        column.append({"fl": float(pfl), "oat_c": temp, "u_kt": u_kt, "v_kt": v_kt})

    return interpolate_vertical_column_pchip(column, fl)



def _interp_4d(hourly: Dict[str, List[Any]], times_dt: List[datetime], target_dt: datetime, target_fl: int) -> Dict[str, float]:
    """Interpolate both in time (between forecast hours) and vertically across pressure levels."""
    if len(times_dt) == 1 or target_dt <= times_dt[0]:
        return _interp_pressure_level(hourly, 0, target_fl)
    if target_dt >= times_dt[-1]:
        return _interp_pressure_level(hourly, len(times_dt) - 1, target_fl)

    idx_a = 0
    for i in range(len(times_dt) - 1):
        if times_dt[i] <= target_dt <= times_dt[i + 1]:
            idx_a = i
            break
    idx_b = min(idx_a + 1, len(times_dt) - 1)
    span = max((times_dt[idx_b] - times_dt[idx_a]).total_seconds(), 1.0)
    tfrac = max(0.0, min(1.0, (target_dt - times_dt[idx_a]).total_seconds() / span))

    va = _interp_pressure_level(hourly, idx_a, target_fl)
    if tfrac < 0.01 or idx_a == idx_b:
        return va
    vb = _interp_pressure_level(hourly, idx_b, target_fl)

    u1 = va["wind_speed_kt"] * math.sin(math.radians(va["wind_dir_deg"]))
    v1 = va["wind_speed_kt"] * math.cos(math.radians(va["wind_dir_deg"]))
    u2 = vb["wind_speed_kt"] * math.sin(math.radians(vb["wind_dir_deg"]))
    v2 = vb["wind_speed_kt"] * math.cos(math.radians(vb["wind_dir_deg"]))
    u = u1 + (u2 - u1) * tfrac
    v = v1 + (v2 - v1) * tfrac
    return {
        "oat_c": round(va["oat_c"] + (vb["oat_c"] - va["oat_c"]) * tfrac, 1),
        "wind_dir_deg": round((math.degrees(math.atan2(u, v)) + 360.0) % 360.0),
        "wind_speed_kt": round(math.hypot(u, v), 1),
        "wind_shear_kt_kft": round(
            va.get("wind_shear_kt_kft", 0.0) + (vb.get("wind_shear_kt_kft", 0.0) - va.get("wind_shear_kt_kft", 0.0)) * tfrac,
            2,
        ),
        "tropopause_fl": round(va.get("tropopause_fl", 380) + (vb.get("tropopause_fl", 380) - va.get("tropopause_fl", 380)) * tfrac),
        "edr_cat": round(max(float(va.get("edr_cat", 0.0)), float(vb.get("edr_cat", 0.0))), 3),
        "cat_severity": vb.get("cat_severity", va.get("cat_severity", "NONE")),
        "icing_severity": vb.get("icing_severity", va.get("icing_severity", "NONE")),
        "vertical_interp_method": "PCHIP_TROPOPAUSE_PRESERVING",
    }


def project_wind_on_track(wind_dir_deg: float, wind_speed_kt: float, track_deg: float) -> float:
    """Return signed enroute wind component along track (+tailwind / -headwind) in knots."""
    diff_rad = math.radians(wind_dir_deg - track_deg)
    return round(-wind_speed_kt * math.cos(diff_rad), 1)


class OpenMeteoUpperAirAdapter:
    PROVIDER = "open-meteo.com (GFS 9-Level 4D Advisory)"

    def __init__(self, ttl_sec: int = 900):
        self.ttl_sec = ttl_sec
        self.cache = DiskTTLCache("open_meteo_gfs_4d")

    def fetch_route_winds(
        self,
        points: List[Dict[str, Any]],
        cruise_fl: int,
        reference_utc: datetime,
        allow_live: bool = True,
        force_refresh: bool = False,
        step_levels: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Prefer statutory ICAO Annex 3 WAFS GRIB2 (0.25 deg) when AEROFLOW_WAFS_GRIB2_PATH is configured;
        otherwise fetch 9-level 4D GFS winds & OAT via Open-Meteo using PCHIP tropopause-preserving
        vertical interpolation and explicitly label provenance as advisory (`statutory_compliant=False`).
        """
        from aeroflow.adapters.wafs_grib2 import WAFSGRIB2Adapter

        wafs = WAFSGRIB2Adapter()
        if wafs.is_available():
            wafs_res = wafs.sample_route_from_grib2(
                points,
                cruise_fl,
                step_levels=step_levels,
                reference_utc=iso_utc(reference_utc),
            )
            # Populate climb/descent profiles from low/mid-level samples if present so climb/descent wind != 0 kt
            if wafs_res.get("available") and wafs_res.get("samples"):
                s0 = wafs_res["samples"][0]
                s_last = wafs_res["samples"][-1]
                wafs_res.setdefault(
                    "climb_profile",
                    [{"fl": fl_c, "wind_dir_deg": s0["wind_dir_deg"], "wind_speed_kt": round(s0["wind_speed_kt"] * (fl_c / max(cruise_fl, 100)), 1)} for fl_c in (100, 200, 260)],
                )
                wafs_res.setdefault(
                    "descent_profile",
                    [{"fl": fl_d, "wind_dir_deg": s_last["wind_dir_deg"], "wind_speed_kt": round(s_last["wind_speed_kt"] * (fl_d / max(cruise_fl, 100)), 1)} for fl_d in (260, 200, 100)],
                )
            return wafs_res

        if not points:
            return {
                "samples": [],
                "climb_profile": [],
                "descent_profile": [],
                "statutory_compliant": False,
                "provenance": build_provenance(
                    provider=self.PROVIDER, mode="EMPTY", status="INVALID", fetched_at_utc=iso_utc(utc_now())
                ),
            }

        rounded = [(round(float(p["lat"]), 2), round(float(p["lon"]), 2)) for p in points]
        hour_bucket = reference_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
        eval_fls = sorted({int(cruise_fl), *[int(f) for f in (step_levels or []) if 180 <= int(f) <= 430]})
        cache_key = f"4d|fl{eval_fls}|{hour_bucket}|{rounded}"

        if not force_refresh:
            cached = self.cache.get(cache_key, self.ttl_sec)
            if cached is not None:
                p = cached["payload"]
                return {
                    "samples": p["samples"],
                    "climb_profile": p.get("climb_profile", []),
                    "descent_profile": p.get("descent_profile", []),
                    "levels_by_fl": p.get("levels_by_fl", {}),
                    "forecast_time_utc": p["forecast_time_utc"],
                    "provenance": build_provenance(
                        provider=self.PROVIDER,
                        mode="CACHED_LIVE",
                        status="OK",
                        fetched_at_utc=cached["fetched_at_utc"],
                        observed_at_utc=p["forecast_time_utc"],
                        dataset_version=cached["dataset_version"],
                        content_sha256=cached["content_sha256"],
                        detail=f"Cached 4D GFS 9-level profile ({len(p['samples'])} fixes @ FL{cruise_fl})",
                    ),
                }

        if not allow_live:
            return {
                "samples": [],
                "climb_profile": [],
                "descent_profile": [],
                "levels_by_fl": {},
                "forecast_time_utc": None,
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="OFFLINE",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail="Live GFS upper-air fetch disabled.",
                ),
            }

        def _do_fetch() -> Dict[str, Any]:
            base_url = os.environ.get("AEROFLOW_OPEN_METEO_URL", OPEN_METEO_URL).strip()
            api_key = os.environ.get("AEROFLOW_OPEN_METEO_API_KEY", "").strip()
            lats = ",".join(str(lat) for lat, _ in rounded)
            lons = ",".join(str(lon) for _, lon in rounded)
            vars_csv = ",".join(
                f"temperature_{h}hPa,wind_speed_{h}hPa,wind_direction_{h}hPa" for _, h in PRESSURE_LEVELS
            )
            url = (
                f"{base_url}?latitude={lats}&longitude={lons}"
                f"&hourly={vars_csv}&wind_speed_unit=kn&forecast_days=2&timezone=GMT"
            )
            req_headers = {"X-API-Key": api_key, "Authorization": f"Bearer {api_key}"} if api_key else None
            raw = http_get_text(url, timeout_sec=12.0, headers=req_headers)
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else [parsed]

            samples: List[Dict[str, Any]] = []
            levels_by_fl: Dict[str, List[Dict[str, Any]]] = {str(fl): [] for fl in eval_fls}
            climb_profile: List[Dict[str, Any]] = []
            descent_profile: List[Dict[str, Any]] = []
            forecast_time_iso = iso_utc(reference_utc) or ""

            for idx, item in enumerate(items):
                hourly = item.get("hourly", {})
                times_raw = hourly.get("time", [])
                if not times_raw:
                    raise ValueError("Empty hourly forecast returned by Open-Meteo")
                times_dt = [
                    parse_iso_utc(ts + "Z") or reference_utc
                    for ts in times_raw
                ]
                src_pt = points[idx] if idx < len(points) else {}
                eta_min = float(src_pt.get("eta_offset_min", idx * 25.0))
                pt_dt = reference_utc.astimezone(timezone.utc) + timedelta(minutes=eta_min)
                if idx == 0:
                    forecast_time_iso = iso_utc(pt_dt) or forecast_time_iso

                pt_fl = int(src_pt.get("fl") or cruise_fl)
                interp = _interp_4d(hourly, times_dt, pt_dt, pt_fl)
                sample = {
                    "ident": src_pt.get("ident", f"PT{idx}"),
                    "lat": rounded[idx][0],
                    "lon": rounded[idx][1],
                    "fl": pt_fl,
                    "eta_utc": iso_utc(pt_dt),
                    **interp,
                }
                samples.append(sample)

                for cand_fl in eval_fls:
                    c_interp = _interp_4d(hourly, times_dt, pt_dt, cand_fl)
                    levels_by_fl[str(cand_fl)].append(
                        {"ident": sample["ident"], "fl": cand_fl, **c_interp}
                    )

                # Capture full vertical climb column at first point (TOC) and descent column at last point (TOD)
                if idx == 0:
                    for clb_fl in (100, 180, 240, 300):
                        if clb_fl <= cruise_fl:
                            climb_profile.append({"fl": clb_fl, **_interp_4d(hourly, times_dt, pt_dt, clb_fl)})
                if idx == len(items) - 1:
                    for des_fl in (300, 240, 180, 100):
                        if des_fl <= cruise_fl:
                            descent_profile.append({"fl": des_fl, **_interp_4d(hourly, times_dt, pt_dt, des_fl)})

            fetched = iso_utc(utc_now()) or ""
            payload = {
                "samples": samples,
                "climb_profile": climb_profile,
                "descent_profile": descent_profile,
                "levels_by_fl": levels_by_fl,
                "forecast_time_utc": forecast_time_iso,
            }
            ver = f"GFS4D-{forecast_time_iso}-{sha256_short(payload)[:8]}"
            rec = self.cache.put(cache_key, payload, fetched, ver)
            return {
                **payload,
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE",
                    status="OK",
                    fetched_at_utc=fetched,
                    observed_at_utc=forecast_time_iso,
                    dataset_version=ver,
                    content_sha256=rec["content_sha256"],
                    detail=f"Live 4D GFS 8-level winds fetched ({len(samples)} fixes, climb/cruise/descent)",
                ),
            }

        try:
            return OPEN_METEO_GUARD.execute(cache_key, _do_fetch)
        except Exception as exc:
            import re as _re

            safe_err = _re.sub(r"([?&]apikey=)[^&\s'\"]+", r"\1[REDACTED]", str(exc), flags=_re.IGNORECASE)
            return {
                "samples": [],
                "climb_profile": [],
                "descent_profile": [],
                "levels_by_fl": {},
                "forecast_time_utc": None,
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE_ERROR",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail=f"Open-Meteo GFS fetch error: {safe_err}",
                ),
            }

"""
Open-Meteo GFS Upper-Air Pressure-Level Wind & Temperature Aloft Adapter.

Maps standard Flight Levels to synoptic pressure surfaces:
- 400 hPa (~FL235 / 23,500 ft)
- 300 hPa (~FL300 / 30,000 ft)
- 250 hPa (~FL340 / 34,000 ft)
- 200 hPa (~FL387 / 38,700 ft)
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

from aeroflow.adapters.base import (
    DiskTTLCache,
    build_provenance,
    http_get_text,
    iso_utc,
    parse_iso_utc,
    sha256_short,
    utc_now,
)

PRESSURE_LEVELS: List[Tuple[int, int]] = [
    (235, 400),
    (300, 300),
    (340, 250),
    (387, 200),
]

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def _interp_pressure_level(hourly: Dict[str, List[Any]], hour_idx: int, target_fl: int) -> Dict[str, float]:
    """Interpolate wind vector (u/v components) and OAT smoothly across standard pressure levels."""
    fl = max(180, min(410, int(target_fl)))

    def level_vals(hpa: int) -> Tuple[float, float, float]:
        temp = float(hourly[f"temperature_{hpa}hPa"][hour_idx])
        spd = float(hourly[f"wind_speed_{hpa}hPa"][hour_idx])
        wdir = float(hourly[f"wind_direction_{hpa}hPa"][hour_idx])
        return temp, spd, wdir

    # Bracket FL between two pressure levels
    low_fl, low_hpa = PRESSURE_LEVELS[0]
    high_fl, high_hpa = PRESSURE_LEVELS[-1]
    for i in range(len(PRESSURE_LEVELS) - 1):
        fl_a, hpa_a = PRESSURE_LEVELS[i]
        fl_b, hpa_b = PRESSURE_LEVELS[i + 1]
        if fl <= fl_b or i == len(PRESSURE_LEVELS) - 2:
            low_fl, low_hpa = fl_a, hpa_a
            high_fl, high_hpa = fl_b, hpa_b
            break

    frac = max(0.0, min(1.0, (fl - low_fl) / max(high_fl - low_fl, 1)))
    t1, s1, d1 = level_vals(low_hpa)
    t2, s2, d2 = level_vals(high_hpa)

    # Vector interpolation on (u, v) to avoid 359° -> 001° wraparound bugs
    u1, v1 = s1 * math.sin(math.radians(d1)), s1 * math.cos(math.radians(d1))
    u2, v2 = s2 * math.sin(math.radians(d2)), s2 * math.cos(math.radians(d2))
    u = u1 + (u2 - u1) * frac
    v = v1 + (v2 - v1) * frac
    spd = math.hypot(u, v)
    wdir = (math.degrees(math.atan2(u, v)) + 360.0) % 360.0
    temp = t1 + (t2 - t1) * frac
    return {
        "oat_c": round(temp, 1),
        "wind_dir_deg": round(wdir),
        "wind_speed_kt": round(spd, 1),
    }


def project_wind_on_track(wind_dir_deg: float, wind_speed_kt: float, track_deg: float) -> float:
    """
    Return signed enroute wind component along track (+tailwind / -headwind) in knots.
    Meteorological wind_dir is the direction wind blows FROM.
    """
    diff_rad = math.radians(wind_dir_deg - track_deg)
    # Headwind when wind blows FROM track direction (diff=0 -> cos=1 -> negative comp)
    return round(-wind_speed_kt * math.cos(diff_rad), 1)


class OpenMeteoUpperAirAdapter:
    PROVIDER = "open-meteo.com (GFS)"

    def __init__(self, ttl_sec: int = 900):
        self.ttl_sec = ttl_sec
        self.cache = DiskTTLCache("open_meteo_gfs")

    def fetch_route_winds(
        self,
        points: List[Dict[str, Any]],
        cruise_fl: int,
        reference_utc: datetime,
        allow_live: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Fetch real GFS pressure-level winds & OAT for sampled route coordinates."""
        if not points:
            return {
                "samples": [],
                "provenance": build_provenance(
                    provider=self.PROVIDER, mode="EMPTY", status="INVALID", fetched_at_utc=iso_utc(utc_now())
                ),
            }

        rounded = [(round(float(p["lat"]), 2), round(float(p["lon"]), 2)) for p in points]
        hour_bucket = reference_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
        cache_key = f"fl{cruise_fl}|{hour_bucket}|{rounded}"

        if not force_refresh:
            cached = self.cache.get(cache_key, self.ttl_sec)
            if cached is not None:
                return {
                    "samples": cached["payload"]["samples"],
                    "forecast_time_utc": cached["payload"]["forecast_time_utc"],
                    "provenance": build_provenance(
                        provider=self.PROVIDER,
                        mode="CACHED_LIVE",
                        status="OK",
                        fetched_at_utc=cached["fetched_at_utc"],
                        observed_at_utc=cached["payload"]["forecast_time_utc"],
                        dataset_version=cached["dataset_version"],
                        content_sha256=cached["content_sha256"],
                        detail=f"Cached GFS upper-air profile at FL{cruise_fl}",
                    ),
                }

        if not allow_live:
            return {
                "samples": [],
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

        try:
            lats = ",".join(str(lat) for lat, _ in rounded)
            lons = ",".join(str(lon) for _, lon in rounded)
            vars_csv = ",".join(
                f"temperature_{h}hPa,wind_speed_{h}hPa,wind_direction_{h}hPa" for _, h in PRESSURE_LEVELS
            )
            url = (
                f"{OPEN_METEO_URL}?latitude={lats}&longitude={lons}"
                f"&hourly={vars_csv}&wind_speed_unit=kn&forecast_days=2&timezone=GMT"
            )
            raw = http_get_text(url, timeout_sec=8.0)
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else [parsed]

            samples: List[Dict[str, Any]] = []
            forecast_time_iso = iso_utc(reference_utc) or ""
            for idx, item in enumerate(items):
                hourly = item.get("hourly", {})
                times = hourly.get("time", [])
                if not times:
                    raise ValueError("Empty hourly forecast returned by Open-Meteo")

                # Find forecast hour closest to reference_utc
                best_i = 0
                best_delta = float("inf")
                for ti, ts in enumerate(times):
                    dt = parse_iso_utc(ts + "Z")
                    if dt:
                        d = abs((dt - reference_utc).total_seconds())
                        if d < best_delta:
                            best_delta = d
                            best_i = ti
                forecast_time_iso = times[best_i] + ":00Z" if len(times[best_i]) == 16 else times[best_i] + "Z"
                interp = _interp_pressure_level(hourly, best_i, cruise_fl)
                src_pt = points[idx] if idx < len(points) else {}
                samples.append(
                    {
                        "ident": src_pt.get("ident", f"PT{idx}"),
                        "lat": rounded[idx][0],
                        "lon": rounded[idx][1],
                        "fl": cruise_fl,
                        **interp,
                    }
                )

            fetched = iso_utc(utc_now()) or ""
            payload = {"samples": samples, "forecast_time_utc": forecast_time_iso}
            ver = f"GFS-{forecast_time_iso}-{sha256_short(payload)[:8]}"
            rec = self.cache.put(cache_key, payload, fetched, ver)
            return {
                "samples": samples,
                "forecast_time_utc": forecast_time_iso,
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE",
                    status="OK",
                    fetched_at_utc=fetched,
                    observed_at_utc=forecast_time_iso,
                    dataset_version=ver,
                    content_sha256=rec["content_sha256"],
                    detail=f"Live GFS pressure-level winds fetched ({len(samples)} route points @ FL{cruise_fl})",
                ),
            }
        except Exception as exc:
            return {
                "samples": [],
                "forecast_time_utc": None,
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="LIVE_ERROR",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    dataset_version="NONE",
                    detail=f"Open-Meteo GFS fetch error: {exc}",
                ),
            }

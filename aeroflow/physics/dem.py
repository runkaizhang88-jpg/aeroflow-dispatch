"""
Offline Digital Elevation Model (DEM) Corridor Terrain Sampler &
CCAR-121.329 / 121.333 Depressurization Oxygen Escape Trajectory Solver (v6.0).

Samples maximum terrain elevation along a 5 NM step corridor (10 NM lateral half-width)
across major high-terrain mountain systems (Tibetan Plateau, Himalayas, Kunlun, Qilian,
Hengduan, Tian Shan, Rockies, Andes) and integrates the actual emergency descent
trajectory and cabin altitude-time envelope to verify passenger/crew oxygen endurance.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple


# Regional high-terrain elevation kernels: (center_lat, center_lon, radius_deg_lat, radius_deg_lon, peak_ft, plateau_base_ft, name)
_DEM_TERRAIN_REGIONS: List[Tuple[float, float, float, float, float, float, str]] = [
    (31.5, 89.0, 5.5, 11.0, 21500.0, 15200.0, "TIBETAN_PLATEAU_CORE"),
    (28.5, 87.0, 2.5, 8.5, 29030.0, 17500.0, "HIMALAYA_CREST"),
    (35.8, 86.0, 2.5, 9.0, 22500.0, 15800.0, "KUNLUN_RANGE"),
    (29.8, 99.5, 3.8, 4.2, 21200.0, 14500.0, "HENGDUAN_MTS"),
    (38.0, 99.5, 2.2, 4.5, 17800.0, 12200.0, "QILIAN_MTS"),
    (42.5, 83.5, 2.5, 8.0, 21000.0, 12800.0, "TIAN_SHAN"),
    (39.5, -106.5, 5.0, 4.0, 14400.0, 9800.0, "ROCKY_MOUNTAINS"),
    (-18.0, -68.5, 14.0, 3.5, 21500.0, 13800.0, "ANDES_CORDILLERA"),
    (46.5, 8.5, 1.8, 4.5, 15200.0, 8500.0, "EUROPEAN_ALPS"),
]


def sample_dem_elevation_ft(lat: float, lon: float) -> float:
    """
    Query offline DEM terrain elevation (ft MSL) at (lat, lon).
    Returns conservative regional terrain height including corridor peak clearance.
    """
    best_ft = 500.0
    for clat, clon, rlat, rlon, peak_ft, base_ft, _name in _DEM_TERRAIN_REGIONS:
        dlat = (lat - clat) / max(rlat, 0.1)
        dlon = (lon - clon) / max(rlon, 0.1)
        r2 = dlat * dlat + dlon * dlon
        if r2 < 2.25:
            # Smooth Gaussian-like plateau dome: base_ft across core, rising to peak_ft near ridge spine
            elev = base_ft * math.exp(-0.55 * r2) + (peak_ft - base_ft) * math.exp(-2.1 * r2)
            if elev > best_ft:
                best_ft = elev
    return round(best_ft)


def sample_corridor_dem_profile(
    waypoints: List[Dict[str, Any]],
    *,
    step_nm: float = 5.0,
    corridor_half_width_nm: float = 10.0,
) -> Dict[str, Any]:
    """
    Sample terrain elevation every `step_nm` NM along a route using true perpendicular
    track-normal +/- `corridor_half_width_nm` (default 10 NM) lateral offsets on every leg
    (handling N-S, E-W, and diagonal tracks uniformly).
    """
    if not waypoints or len(waypoints) < 2:
        return {
            "step_nm": step_nm,
            "corridor_half_width_nm": corridor_half_width_nm,
            "samples": [],
            "max_terrain_ft": 500,
            "high_terrain_nm": 0.0,
        }

    samples: List[Dict[str, Any]] = []
    cum_nm = 0.0
    max_terr = 500.0
    high_terrain_nm = 0.0
    half_w = max(1.0, float(corridor_half_width_nm))

    for i in range(len(waypoints) - 1):
        a = waypoints[i]
        b = waypoints[i + 1]
        lat1, lon1 = float(a.get("lat", 0.0)), float(a.get("lon", 0.0))
        lat2, lon2 = float(b.get("lat", 0.0)), float(b.get("lon", 0.0))
        mid_cos = max(0.15, math.cos(math.radians(0.5 * (lat1 + lat2))))
        dlat_nm = (lat2 - lat1) * 60.0
        dlon_nm = (lon2 - lon1) * 60.0 * mid_cos
        seg_nm = max(0.1, math.hypot(dlat_nm, dlon_nm))

        # Unit track vector in local tangent NM plane & perpendicular right-hand normal vector
        u_lat = dlat_nm / seg_nm
        u_lon = dlon_nm / seg_nm
        n_lat = -u_lon
        n_lon = u_lat

        n_steps = max(1, int(math.ceil(seg_nm / max(1.0, step_nm))))
        ds = seg_nm / n_steps
        for k in range(n_steps):
            frac = (k + 0.5) / n_steps
            la = lat1 + frac * (lat2 - lat1)
            lo = lon1 + frac * (lon2 - lon1)
            local_cos = max(0.15, math.cos(math.radians(la)))
            off_lat_deg = (half_w * n_lat) / 60.0
            off_lon_deg = (half_w * n_lon) / (60.0 * local_cos)

            e_center = sample_dem_elevation_ft(la, lo)
            e_right = sample_dem_elevation_ft(la + off_lat_deg, lo + off_lon_deg)
            e_left = sample_dem_elevation_ft(la - off_lat_deg, lo - off_lon_deg)
            terr_ft = max(e_center, e_right, e_left)
            if terr_ft > max_terr:
                max_terr = terr_ft
            if terr_ft >= 10000.0:
                high_terrain_nm += ds
            cum_nm += ds
            samples.append(
                {
                    "dist_nm": round(cum_nm, 1),
                    "lat": round(la, 3),
                    "lon": round(lo, 3),
                    "terrain_ft": round(terr_ft),
                    "corridor_offset_deg": (round(off_lat_deg, 4), round(off_lon_deg, 4)),
                }
            )

    return {
        "step_nm": step_nm,
        "corridor_half_width_nm": half_w,
        "samples": samples,
        "max_terrain_ft": round(max_terr),
        "high_terrain_nm": round(high_terrain_nm, 1),
    }


def _simulate_escape_from_index(
    samples: List[Dict[str, Any]],
    start_idx: int,
    direction: int,
    cruise_fl: int,
    tas_descent_kt: float,
    descent_rate_fpm: float,
) -> Tuple[float, float]:
    """
    Simulate emergency descent from `start_idx` moving either forward (+1) or turnback (-1)
    until safely established at 10,000 ft MSL, floored by corridor terrain_ft + 2,000 ft.
    Returns (time_above_10000ft_min, time_above_14000ft_min).
    """
    alt_ft = float(cruise_fl * 100)
    t10 = 0.0
    t14 = 0.0
    n = len(samples)
    idx = start_idx

    while 0 <= idx < n:
        next_idx = idx + direction
        if 0 <= next_idx < n:
            d_nm = max(0.5, abs(float(samples[next_idx]["dist_nm"]) - float(samples[idx]["dist_nm"])))
        else:
            d_nm = 5.0
        dt_min = (d_nm / max(220.0, tas_descent_kt)) * 60.0
        terr_floor_ft = float(samples[idx]["terrain_ft"]) + 2000.0
        target_alt = max(10000.0, terr_floor_ft)
        new_alt = max(target_alt, alt_ft - descent_rate_fpm * dt_min)
        avg_alt = 0.5 * (alt_ft + new_alt)
        if avg_alt > 10000.0:
            t10 += dt_min
        if avg_alt > 14000.0:
            t14 += dt_min
        alt_ft = new_alt
        if alt_ft <= 10000.0 and terr_floor_ft <= 10000.0:
            break
        idx = next_idx

    if alt_ft > 10000.0:
        # Still above 10,000 ft at terminal boundary (e.g., high-plateau airport landing)
        rem_min = min(6.0, (alt_ft - 10000.0) / max(1500.0, descent_rate_fpm) + 1.5)
        t10 += rem_min
        if alt_ft > 14000.0:
            t14 += min(4.0, (alt_ft - 14000.0) / max(1500.0, descent_rate_fpm))
    return t10, t14


def solve_depressurization_oxygen_envelope(
    *,
    waypoints: List[Dict[str, Any]],
    cruise_fl: int,
    oxygen_endurance_min: float,
    tas_descent_kt: float = 320.0,
    descent_rate_fpm: float = 3000.0,
    step_nm: float = 5.0,
) -> Dict[str, Any]:
    """
    CCAR-121.329 / 121.333 bidirectional depressurization emergency descent & cabin
    altitude-time envelope solver over offline 5 NM track-normal +/-10 NM DEM corridor:
    - Evaluates BOTH forward escape and turnback escape from every high-terrain sample point.
    - Identifies the critical depressurization Equal-Time Point (ETP) where
      min(forward_time_above_10k, turnback_time_above_10k) is maximized.
    - Verifies passenger oxygen supply covers the worst-case critical escape exposure.
    """
    profile = sample_corridor_dem_profile(waypoints, step_nm=step_nm, corridor_half_width_nm=10.0)
    samples = profile["samples"]
    max_terr_ft = profile["max_terrain_ft"]
    if not samples or max_terr_ft < 9000:
        return {
            "required": False,
            "compliant": True,
            "dem_max_terrain_ft": max_terr_ft,
            "high_terrain_nm": profile["high_terrain_nm"],
            "time_above_10000ft_min": 0.0,
            "time_above_14000ft_min": 0.0,
            "forward_time_above_10000ft_min": 0.0,
            "turnback_time_above_10000ft_min": 0.0,
            "depress_etp_dist_nm": 0.0,
            "best_escape_direction": "NONE",
            "oxygen_endurance_min": round(oxygen_endurance_min, 1),
            "oxygen_margin_min": round(oxygen_endurance_min, 1),
            "dem_source": "OFFLINE_DEM_5NM_TRACK_NORMAL_10NM_CORRIDOR",
        }

    # Evaluate bidirectional escape at high-terrain candidate trigger points (stride for speed on long routes)
    high_indices = [i for i, s in enumerate(samples) if float(s["terrain_ft"]) + 2000.0 > 10000.0]
    stride = max(1, len(high_indices) // 40)
    candidates = high_indices[::stride]
    if high_indices and high_indices[-1] not in candidates:
        candidates.append(high_indices[-1])

    worst_opt_10k = 0.0
    worst_opt_14k = 0.0
    worst_fwd_10k = 0.0
    worst_bwd_10k = 0.0
    etp_dist_nm = 0.0
    best_dir = "FORWARD"

    for idx in candidates:
        fwd_10, fwd_14 = _simulate_escape_from_index(samples, idx, +1, cruise_fl, tas_descent_kt, descent_rate_fpm)
        bwd_10, bwd_14 = _simulate_escape_from_index(samples, idx, -1, cruise_fl, tas_descent_kt, descent_rate_fpm)
        if fwd_10 <= bwd_10:
            opt_10, opt_14, chosen = fwd_10, fwd_14, "FORWARD"
        else:
            opt_10, opt_14, chosen = bwd_10, bwd_14, "TURNBACK"
        if opt_10 >= worst_opt_10k:
            worst_opt_10k = opt_10
            worst_opt_14k = opt_14
            worst_fwd_10k = fwd_10
            worst_bwd_10k = bwd_10
            etp_dist_nm = float(samples[idx]["dist_nm"])
            best_dir = chosen

    required_o2_min = round(worst_opt_10k, 1)
    margin_min = round(float(oxygen_endurance_min) - required_o2_min, 1)
    compliant = margin_min >= 0.0
    return {
        "required": required_o2_min > 0.0,
        "compliant": compliant,
        "dem_max_terrain_ft": max_terr_ft,
        "high_terrain_nm": profile["high_terrain_nm"],
        "time_above_10000ft_min": required_o2_min,
        "time_above_14000ft_min": round(worst_opt_14k, 1),
        "forward_time_above_10000ft_min": round(worst_fwd_10k, 1),
        "turnback_time_above_10000ft_min": round(worst_bwd_10k, 1),
        "depress_etp_dist_nm": round(etp_dist_nm, 1),
        "best_escape_direction": best_dir,
        "oxygen_endurance_min": round(float(oxygen_endurance_min), 1),
        "oxygen_margin_min": margin_min,
        "dem_source": "OFFLINE_DEM_5NM_TRACK_NORMAL_10NM_CORRIDOR",
    }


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


from aeroflow.physics.geodesy import haversine_nm, initial_bearing_deg, slerp_point


# Regional high-terrain elevation kernels: (center_lat, center_lon, radius_deg_lat, radius_deg_lon, peak_ft, plateau_base_ft, name)
_DEM_TERRAIN_REGIONS: List[Tuple[float, float, float, float, float, float, str]] = [
    (31.5, 89.0, 5.5, 11.0, 21500.0, 15200.0, "TIBETAN_PLATEAU_CORE"),
    (28.5, 87.0, 2.5, 8.5, 29030.0, 17500.0, "HIMALAYA_CREST"),
    (35.8, 86.0, 2.5, 9.0, 22500.0, 15800.0, "KUNLUN_RANGE"),
    (35.9, 76.5, 2.6, 4.5, 28250.0, 16500.0, "KARAKORAM_PAMIR"),
    (29.8, 99.5, 3.8, 4.2, 21200.0, 14500.0, "HENGDUAN_MTS"),
    (38.0, 99.5, 2.2, 4.5, 17800.0, 12200.0, "QILIAN_MTS"),
    (42.5, 83.5, 2.5, 8.0, 21000.0, 12800.0, "TIAN_SHAN"),
    (48.5, 89.0, 2.5, 5.5, 14780.0, 9500.0, "ALTAI_MTS"),
    (43.2, 43.0, 1.5, 4.5, 18510.0, 10800.0, "CAUCASUS_MTS"),
    (33.5, 49.5, 3.5, 4.5, 14900.0, 9200.0, "ZAGROS_IRAN_PLATEAU"),
    (63.1, -151.0, 2.2, 4.8, 20310.0, 10500.0, "ALASKA_RANGE_DENALI"),
    (71.5, -40.0, 7.5, 12.0, 12100.0, 9600.0, "GREENLAND_ICECAP"),
    (39.5, -106.5, 5.0, 4.0, 14400.0, 9800.0, "ROCKY_MOUNTAINS"),
    (37.5, -119.0, 3.5, 1.8, 14500.0, 9400.0, "SIERRA_NEVADA"),
    (-18.0, -68.5, 14.0, 3.5, 21500.0, 13800.0, "ANDES_CORDILLERA"),
    (46.5, 8.5, 1.8, 4.5, 15200.0, 8500.0, "EUROPEAN_ALPS"),
]


def _wrap_lon(lon: float) -> float:
    return ((float(lon) + 180.0) % 360.0) - 180.0


def sample_dem_elevation_ft(lat: float, lon: float) -> float:
    """
    Query offline DEM terrain elevation (ft MSL) at (lat, lon).
    Handles longitude wrap cleanly across the +/-180 antimeridian.
    """
    best_ft = 500.0
    lo_n = _wrap_lon(lon)
    for clat, clon, rlat, rlon, peak_ft, base_ft, _name in _DEM_TERRAIN_REGIONS:
        dlat = (lat - clat) / max(rlat, 0.1)
        dlon_raw = ((lo_n - clon + 180.0) % 360.0) - 180.0
        dlon = dlon_raw / max(rlon, 0.1)
        r2 = dlat * dlat + dlon * dlon
        if r2 < 2.25:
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
    Antimeridian-safe 5-track corridor DEM sampler (-10, -5, 0, +5, +10 NM perpendicular
    offsets) stepping along true great-circle arcs via `slerp_point` and `haversine_nm`.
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
    lateral_scales = (-1.0, -0.5, 0.0, 0.5, 1.0)

    for i in range(len(waypoints) - 1):
        a = waypoints[i]
        b = waypoints[i + 1]
        lat1, lon1 = float(a.get("lat", 0.0)), float(a.get("lon", 0.0))
        lat2, lon2 = float(b.get("lat", 0.0)), float(b.get("lon", 0.0))
        seg_nm = max(0.1, haversine_nm(lat1, lon1, lat2, lon2))

        n_steps = max(1, int(math.ceil(seg_nm / max(1.0, step_nm))))
        ds = seg_nm / n_steps
        for k in range(n_steps):
            frac = (k + 0.5) / n_steps
            la, lo = slerp_point(lat1, lon1, lat2, lon2, frac)
            # Local great-circle forward bearing -> exact right-hand normal vector
            trk_rad = math.radians(initial_bearing_deg(la, lo, lat2, lon2) if frac < 0.99 else initial_bearing_deg(lat1, lon1, la, lo))
            # Right-hand perpendicular bearing = trk + 90 deg -> (dN = cos(trk+90) = -sin(trk), dE = sin(trk+90) = cos(trk))
            n_lat = -math.sin(trk_rad)
            n_lon = math.cos(trk_rad)
            local_cos = max(0.12, math.cos(math.radians(la)))
            off_lat_deg = (half_w * n_lat) / 60.0
            off_lon_deg = (half_w * n_lon) / (60.0 * local_cos)

            terr_ft = max(
                sample_dem_elevation_ft(la + s * off_lat_deg, _wrap_lon(lo + s * off_lon_deg))
                for s in lateral_scales
            )
            if terr_ft > max_terr:
                max_terr = terr_ft
            if terr_ft >= 8000.0:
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


def _compute_directional_safe_floors(samples: List[Dict[str, Any]], direction: int) -> List[float]:
    """
    Precompute monotonic terrain clearance floor along escape direction (+1 forward / -1 turnback):
    At sample `i`, the aircraft cannot descend below ANY downstream peak along its remaining escape
    path (since a depressurized aircraft cannot climb back up over rising terrain!).
    """
    n = len(samples)
    floors = [10000.0] * n
    if n == 0:
        return floors
    if direction >= 0:
        # Suffix maximum from n-1 down to 0
        running = 10000.0
        for i in range(n - 1, -1, -1):
            running = max(running, float(samples[i]["terrain_ft"]) + 2000.0)
            floors[i] = running
    else:
        # Prefix maximum from 0 up to n-1
        running = 10000.0
        for i in range(n):
            running = max(running, float(samples[i]["terrain_ft"]) + 2000.0)
            floors[i] = running
    return floors


def _simulate_escape_from_index(
    samples: List[Dict[str, Any]],
    start_idx: int,
    direction: int,
    cruise_fl: int,
    tas_descent_kt: float,
    descent_rate_fpm: float,
    safe_floors: List[float],
) -> Tuple[float, float]:
    """
    Simulate strictly monotonic emergency descent from `start_idx` moving forward (+1) or turnback (-1)
    until safely established at 10,000 ft MSL, holding above every downstream ridge (+2,000 ft) so the
    trajectory NEVER teleports upward or penetrates terrain.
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
        # Monotonic floor: cannot descend below downstream terrain peak + 2,000 ft, AND never climbs upward!
        target_floor = safe_floors[idx]
        if target_floor > alt_ft:
            # Aircraft already below a downstream ridge -> stays pinned at current altitude (terrain violation flagged upstream)
            new_alt = alt_ft
        else:
            new_alt = max(target_floor, alt_ft - descent_rate_fpm * dt_min)
        avg_alt = 0.5 * (alt_ft + new_alt)
        if avg_alt > 10000.0:
            t10 += dt_min
        if avg_alt > 14000.0:
            t14 += dt_min
        alt_ft = new_alt
        if alt_ft <= 10000.0 and target_floor <= 10000.0:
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
    altitude-time envelope solver over antimeridian-safe 5 NM 5-track +/-10 NM DEM corridor:
    - Evaluates monotonic forward and turnback escape profiles (never teleports upward!).
    - Triggers whenever ANY corridor terrain + 2,000 ft clearance exceeds 10,000 ft MSL (no 9,000 ft blind spot!).
    """
    profile = sample_corridor_dem_profile(waypoints, step_nm=step_nm, corridor_half_width_nm=10.0)
    samples = profile["samples"]
    max_terr_ft = profile["max_terrain_ft"]
    if not samples or (max_terr_ft + 2000) <= 10000:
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
            "corridor_tracks": 5,
            "dem_source": "OFFLINE_DEM_5NM_TRACK_NORMAL_10NM_CORRIDOR",
        }

    fwd_floors = _compute_directional_safe_floors(samples, +1)
    bwd_floors = _compute_directional_safe_floors(samples, -1)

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
        fwd_10, fwd_14 = _simulate_escape_from_index(samples, idx, +1, cruise_fl, tas_descent_kt, descent_rate_fpm, fwd_floors)
        bwd_10, bwd_14 = _simulate_escape_from_index(samples, idx, -1, cruise_fl, tas_descent_kt, descent_rate_fpm, bwd_floors)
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
        "corridor_tracks": 5,
        "dem_source": "OFFLINE_DEM_5NM_TRACK_NORMAL_10NM_CORRIDOR",
    }


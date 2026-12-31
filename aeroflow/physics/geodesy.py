"""WGS-84 ellipsoidal & spherical geodesy, great-circle navigation, and waypoint interpolation."""

from __future__ import annotations

import math
from typing import Any, Dict, List

EARTH_RADIUS_NM = 3440.065
NM_TO_KM = 1.852
WGS84_A_M = 6378137.0
WGS84_F = 1.0 / 298.257223563
WGS84_B_M = WGS84_A_M * (1.0 - WGS84_F)


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles between two WGS84 lat/lon coordinates."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    a = min(1.0, max(0.0, a))
    return 2.0 * EARTH_RADIUS_NM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def vincenty_distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    WGS-84 ellipsoidal geodesic distance in nautical miles (Vincenty inverse formula),
    falling back gracefully to haversine for near-antipodal pairs.
    """
    if abs(lat1 - lat2) < 1e-10 and abs(lon1 - lon2) < 1e-10:
        return 0.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    u1 = math.atan((1.0 - WGS84_F) * math.tan(phi1))
    u2 = math.atan((1.0 - WGS84_F) * math.tan(phi2))
    l_diff = math.radians(((lon2 - lon1 + 180.0) % 360.0) - 180.0)
    sin_u1, cos_u1 = math.sin(u1), math.cos(u1)
    sin_u2, cos_u2 = math.sin(u2), math.cos(u2)

    lam = l_diff
    for _ in range(60):
        sin_lam, cos_lam = math.sin(lam), math.cos(lam)
        sin_sigma = math.hypot(cos_u2 * sin_lam, cos_u1 * sin_u2 - sin_u1 * cos_u2 * cos_lam)
        if sin_sigma < 1e-12:
            return 0.0
        cos_sigma = sin_u1 * sin_u2 + cos_u1 * cos_u2 * cos_lam
        sigma = math.atan2(sin_sigma, cos_sigma)
        sin_alpha = (cos_u1 * cos_u2 * sin_lam) / sin_sigma
        cos2_alpha = max(0.0, 1.0 - sin_alpha * sin_alpha)
        cos_2sigma_m = (cos_sigma - 2.0 * sin_u1 * sin_u2 / cos2_alpha) if cos2_alpha > 1e-12 else 0.0
        c = (WGS84_F / 16.0) * cos2_alpha * (4.0 + WGS84_F * (4.0 - 3.0 * cos2_alpha))
        lam_prev = lam
        lam = l_diff + (1.0 - c) * WGS84_F * sin_alpha * (
            sigma + c * sin_sigma * (cos_2sigma_m + c * cos_sigma * (-1.0 + 2.0 * cos_2sigma_m * cos_2sigma_m))
        )
        if abs(lam - lam_prev) < 1e-11:
            u_sq = cos2_alpha * (WGS84_A_M * WGS84_A_M - WGS84_B_M * WGS84_B_M) / (WGS84_B_M * WGS84_B_M)
            big_a = 1.0 + (u_sq / 16384.0) * (4096.0 + u_sq * (-768.0 + u_sq * (320.0 - 175.0 * u_sq)))
            big_b = (u_sq / 1024.0) * (256.0 + u_sq * (-128.0 + u_sq * (74.0 - 47.0 * u_sq)))
            d_sigma = big_b * sin_sigma * (
                cos_2sigma_m
                + (big_b / 4.0)
                * (
                    cos_sigma * (-1.0 + 2.0 * cos_2sigma_m * cos_2sigma_m)
                    - (big_b / 6.0) * cos_2sigma_m * (-3.0 + 4.0 * sin_sigma * sin_sigma) * (-3.0 + 4.0 * cos_2sigma_m * cos_2sigma_m)
                )
            )
            dist_m = WGS84_B_M * big_a * (sigma - d_sigma)
            return dist_m / 1852.0
    return haversine_nm(lat1, lon1, lat2, lon2)


geodesic_distance_nm = vincenty_distance_nm


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial true track angle (0..359.9 deg) along the great-circle path."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    x = math.sin(dlam) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def slerp_point(lat1: float, lon1: float, lat2: float, lon2: float, frac: float) -> tuple[float, float]:
    """Spherical linear interpolation along the great-circle arc (domain-clamped and antipodal-safe)."""
    if frac <= 0.0:
        return (lat1, lon1)
    if frac >= 1.0:
        return (lat2, lon2)
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)
    h_arg = math.sin((p2 - p1) / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2.0) ** 2
    delta = 2.0 * math.asin(min(1.0, math.sqrt(max(0.0, h_arg))))
    if delta < 1e-9:
        return (lat1, lon1)
    sin_d = math.sin(delta)
    if abs(sin_d) < 1e-9:
        # Near-antipodal fallback: interpolate via North Pole meridian deterministically
        lat_mid = lat1 + (lat2 - lat1) * frac
        dlon = ((lon2 - lon1 + 180.0) % 360.0) - 180.0
        lon_mid = ((lon1 + dlon * frac + 180.0) % 360.0) - 180.0
        return (round(lat_mid, 4), round(lon_mid, 4))
    a = math.sin((1.0 - frac) * delta) / sin_d
    b = math.sin(frac * delta) / sin_d
    x = a * math.cos(p1) * math.cos(l1) + b * math.cos(p2) * math.cos(l2)
    y = a * math.cos(p1) * math.sin(l1) + b * math.cos(p2) * math.sin(l2)
    z = a * math.sin(p1) + b * math.sin(p2)
    return (
        round(math.degrees(math.atan2(z, math.hypot(x, y))), 4),
        round(math.degrees(math.atan2(y, x)), 4),
    )


def build_route_fixes(
    dep: Dict[str, Any],
    dest: Dict[str, Any],
    climb_frac: float,
    descent_frac: float,
) -> List[Dict[str, Any]]:
    """Construct ordered great-circle navigation fixes (DEP -> TOC -> ENR -> TOD -> DEST) using physical TOC/TOD fractions."""
    c_f = max(0.015, min(0.45, float(climb_frac)))
    d_f = max(0.55, min(0.985, 1.0 - max(0.015, min(0.45, float(descent_frac)))))
    if d_f <= c_f + 0.04:
        fracs = [
            ("DEP", dep["icao"], 0.0),
            ("TOP", "MIDPT", 0.5),
            ("DEST", dest["icao"], 1.0),
        ]
    else:
        mid1 = c_f + (d_f - c_f) * 0.35
        mid2 = c_f + (d_f - c_f) * 0.70
        fracs = [
            ("DEP", dep["icao"], 0.0),
            ("CLB", "TOC", c_f),
            ("CRZ", "WP01", mid1),
            ("CRZ", "WP02", mid2),
            ("CRZ", "TOD", d_f),
            ("DEST", dest["icao"], 1.0),
        ]

    fixes: List[Dict[str, Any]] = []
    for phase, ident, f in fracs:
        lat, lon = slerp_point(dep["lat"], dep["lon"], dest["lat"], dest["lon"], f)
        fixes.append({"ident": ident, "phase": phase, "frac": round(f, 4), "lat": lat, "lon": lon})
    return fixes

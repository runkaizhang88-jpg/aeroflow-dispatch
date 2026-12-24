"""Spherical geodesy, great-circle navigation, and waypoint interpolation."""

from __future__ import annotations

import math
from typing import Any, Dict, List

EARTH_RADIUS_NM = 3440.065
NM_TO_KM = 1.852


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles between two WGS84 lat/lon coordinates."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_NM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial true track angle (0..359.9 deg) along the great-circle path."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    x = math.sin(dlam) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def slerp_point(lat1: float, lon1: float, lat2: float, lon2: float, frac: float) -> tuple[float, float]:
    """Spherical linear interpolation along the great-circle arc."""
    if frac <= 0.0:
        return (lat1, lon1)
    if frac >= 1.0:
        return (lat2, lon2)
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)
    delta = 2.0 * math.asin(
        math.sqrt(
            math.sin((p2 - p1) / 2.0) ** 2
            + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2.0) ** 2
        )
    )
    if delta < 1e-9:
        return (lat1, lon1)
    a = math.sin((1.0 - frac) * delta) / math.sin(delta)
    b = math.sin(frac * delta) / math.sin(delta)
    x = a * math.cos(p1) * math.cos(l1) + b * math.cos(p2) * math.cos(l2)
    y = a * math.cos(p1) * math.sin(l1) + b * math.cos(p2) * math.sin(l2)
    z = a * math.sin(p1) + b * math.sin(p2)
    return (
        round(math.degrees(math.atan2(z, math.sqrt(x * x + y * y))), 4),
        round(math.degrees(math.atan2(y, x)), 4),
    )


def build_route_fixes(
    dep: Dict[str, Any],
    dest: Dict[str, Any],
    climb_frac: float,
    descent_frac: float,
) -> List[Dict[str, Any]]:
    """Construct ordered great-circle navigation fixes (DEP -> TOC -> ENR -> TOD -> DEST)."""
    c_f = max(0.12, min(0.35, climb_frac))
    d_f = max(0.65, min(0.88, 1.0 - descent_frac))
    if d_f <= c_f + 0.05:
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

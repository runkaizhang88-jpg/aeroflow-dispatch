"""
Airspace Operations, China CAAC Metric RVSM (8900m-12500m), WMM-2025 Magnetic Variation,
28-Day AIRAC Cycle Validation, Conditional Routes (CDR), and FIR Overflight Fee Modeling.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


# ---------------- Official NOAA/NGA/BGS WMM-2025 12th-Degree Spherical Harmonic Model ----------------
# Epoch: 2025.0 (valid 2025.0 - 2030.0, Release Date 2024-11-13, Public Domain US/UK WMM2025).
# Columns: (n, m, g_nm [nT], h_nm [nT], dg_nm [nT/yr], dh_nm [nT/yr]).
_WMM2025_EPOCH = 2025.0
_WMM2025_COEFFS: Tuple[Tuple[int, int, float, float, float, float], ...] = (
    (1, 0, -29351.8, 0.0, 12.0, 0.0),
    (1, 1, -1410.8, 4545.4, 9.7, -21.5),
    (2, 0, -2556.6, 0.0, -11.6, 0.0),
    (2, 1, 2951.1, -3133.6, -5.2, -27.7),
    (2, 2, 1649.3, -815.1, -8.0, -12.1),
    (3, 0, 1361.0, 0.0, -1.3, 0.0),
    (3, 1, -2404.1, -56.6, -4.2, 4.0),
    (3, 2, 1243.8, 237.5, 0.4, -0.3),
    (3, 3, 453.6, -549.5, -15.6, -4.1),
    (4, 0, 895.0, 0.0, -1.6, 0.0),
    (4, 1, 799.5, 278.6, -2.4, -1.1),
    (4, 2, 55.7, -133.9, -6.0, 4.1),
    (4, 3, -281.1, 212.0, 5.6, 1.6),
    (4, 4, 12.1, -375.6, -7.0, -4.4),
    (5, 0, -233.2, 0.0, 0.6, 0.0),
    (5, 1, 368.9, 45.4, 1.4, -0.5),
    (5, 2, 187.2, 220.2, 0.0, 2.2),
    (5, 3, -138.7, -122.9, 0.6, 0.4),
    (5, 4, -142.0, 43.0, 2.2, 1.7),
    (5, 5, 20.9, 106.1, 0.9, 1.9),
    (6, 0, 64.4, 0.0, -0.2, 0.0),
    (6, 1, 63.8, -18.4, -0.4, 0.3),
    (6, 2, 76.9, 16.8, 0.9, -1.6),
    (6, 3, -115.7, 48.8, 1.2, -0.4),
    (6, 4, -40.9, -59.8, -0.9, 0.9),
    (6, 5, 14.9, 10.9, 0.3, 0.7),
    (6, 6, -60.7, 72.7, 0.9, 0.9),
    (7, 0, 79.5, 0.0, 0.0, 0.0),
    (7, 1, -77.0, -48.9, -0.1, 0.6),
    (7, 2, -8.8, -14.4, -0.1, 0.5),
    (7, 3, 59.3, -1.0, 0.5, -0.8),
    (7, 4, 15.8, 23.4, -0.1, 0.0),
    (7, 5, 2.5, -7.4, -0.8, -1.0),
    (7, 6, -11.1, -25.1, -0.8, 0.6),
    (7, 7, 14.2, -2.3, 0.8, -0.2),
    (8, 0, 23.2, 0.0, -0.1, 0.0),
    (8, 1, 10.8, 7.1, 0.2, -0.2),
    (8, 2, -17.5, -12.6, 0.0, 0.5),
    (8, 3, 2.0, 11.4, 0.5, -0.4),
    (8, 4, -21.7, -9.7, -0.1, 0.4),
    (8, 5, 16.9, 12.7, 0.3, -0.5),
    (8, 6, 15.0, 0.7, 0.2, -0.6),
    (8, 7, -16.8, -5.2, 0.0, 0.3),
    (8, 8, 0.9, 3.9, 0.2, 0.2),
    (9, 0, 4.6, 0.0, 0.0, 0.0),
    (9, 1, 7.8, -24.8, -0.1, -0.3),
    (9, 2, 3.0, 12.2, 0.1, 0.3),
    (9, 3, -0.2, 8.3, 0.3, -0.3),
    (9, 4, -2.5, -3.3, -0.3, 0.3),
    (9, 5, -13.1, -5.2, 0.0, 0.2),
    (9, 6, 2.4, 7.2, 0.3, -0.1),
    (9, 7, 8.6, -0.6, -0.1, -0.2),
    (9, 8, -8.7, 0.8, 0.1, 0.4),
    (9, 9, -12.9, 10.0, -0.1, 0.1),
    (10, 0, -1.3, 0.0, 0.1, 0.0),
    (10, 1, -6.4, 3.3, 0.0, 0.0),
    (10, 2, 0.2, 0.0, 0.1, 0.0),
    (10, 3, 2.0, 2.4, 0.1, -0.2),
    (10, 4, -1.0, 5.3, 0.0, 0.1),
    (10, 5, -0.6, -9.1, -0.3, -0.1),
    (10, 6, -0.9, 0.4, 0.0, 0.1),
    (10, 7, 1.5, -4.2, -0.1, 0.0),
    (10, 8, 0.9, -3.8, -0.1, -0.1),
    (10, 9, -2.7, 0.9, 0.0, 0.2),
    (10, 10, -3.9, -9.1, 0.0, 0.0),
    (11, 0, 2.9, 0.0, 0.0, 0.0),
    (11, 1, -1.5, 0.0, 0.0, 0.0),
    (11, 2, -2.5, 2.9, 0.0, 0.1),
    (11, 3, 2.4, -0.6, 0.0, 0.0),
    (11, 4, -0.6, 0.2, 0.0, 0.1),
    (11, 5, -0.1, 0.5, -0.1, 0.0),
    (11, 6, -0.6, -0.3, 0.0, 0.0),
    (11, 7, -0.1, -1.2, 0.0, 0.1),
    (11, 8, 1.1, -1.7, -0.1, 0.0),
    (11, 9, -1.0, -2.9, -0.1, 0.0),
    (11, 10, -0.2, -1.8, -0.1, 0.0),
    (11, 11, 2.6, -2.3, -0.1, 0.0),
    (12, 0, -2.0, 0.0, 0.0, 0.0),
    (12, 1, -0.2, -1.3, 0.0, 0.0),
    (12, 2, 0.3, 0.7, 0.0, 0.0),
    (12, 3, 1.2, 1.0, 0.0, -0.1),
    (12, 4, -1.3, -1.4, 0.0, 0.1),
    (12, 5, 0.6, 0.0, 0.0, 0.0),
    (12, 6, 0.6, 0.6, 0.1, 0.0),
    (12, 7, 0.5, -0.1, 0.0, 0.0),
    (12, 8, -0.1, 0.8, 0.0, 0.0),
    (12, 9, -0.4, 0.1, 0.0, 0.0),
    (12, 10, -0.2, -1.0, -0.1, 0.0),
    (12, 11, -1.3, 0.1, 0.0, 0.0),
    (12, 12, -0.7, 0.2, -0.1, -0.1),
)
_WMM_MAX_N = 12
# Precompute Schmidt quasi-normalization factor ratio table for fast pure-Python spherical harmonics
_WMM_G: Dict[Tuple[int, int], Tuple[float, float, float, float]] = {
    (n, m): (g, h, dg, dh) for (n, m, g, h, dg, dh) in _WMM2025_COEFFS
}


def magnetic_variation_deg(lat_deg: float, lon_deg: float, year: float = 2026.5, alt_km: float = 0.0) -> float:
    """
    Compute exact magnetic declination in degrees (+East / -West) using the official
    NOAA/NGA/BGS World Magnetic Model WMM-2025 (12th-degree Schmidt semi-normalized
    spherical harmonics on WGS-84 ellipsoid, accurate to < 0.05 deg globally).
    """
    dt = max(-5.0, min(10.0, float(year) - _WMM2025_EPOCH))
    phi = math.radians(max(-89.99, min(89.99, float(lat_deg))))
    lam = math.radians(float(lon_deg))

    # Convert geodetic (WGS-84) to geocentric spherical coordinates
    a_km = 6378.137
    f = 1.0 / 298.257223563
    e2 = f * (2.0 - f)
    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    rc = a_km / math.sqrt(1.0 - e2 * sin_phi * sin_phi)
    xp = (rc + float(alt_km)) * cos_phi
    zp = (rc * (1.0 - e2) + float(alt_km)) * sin_phi
    r = math.hypot(xp, zp)
    phi_gc = math.asin(zp / r)  # Geocentric latitude
    sin_gc = math.sin(phi_gc)
    cos_gc = max(1e-9, math.cos(phi_gc))

    # Compute Schmidt quasi-normalized associated Legendre functions P[n][m](sin_gc) and dP[n][m]/d(phi_gc)
    p = [[0.0] * (_WMM_MAX_N + 1) for _ in range(_WMM_MAX_N + 1)]
    dp = [[0.0] * (_WMM_MAX_N + 1) for _ in range(_WMM_MAX_N + 1)]
    p[0][0] = 1.0
    dp[0][0] = 0.0
    for n in range(1, _WMM_MAX_N + 1):
        # Diagonal term P[n][n]
        if n == 1:
            p[1][1] = cos_gc
            dp[1][1] = -sin_gc
        else:
            k_diag = math.sqrt((2.0 * n - 1.0) / (2.0 * n))
            p[n][n] = k_diag * cos_gc * p[n - 1][n - 1]
            dp[n][n] = k_diag * (cos_gc * dp[n - 1][n - 1] - sin_gc * p[n - 1][n - 1])
        # Sub-diagonal & recurrence for m < n
        for m in range(0, n):
            if n == 1 and m == 0:
                p[1][0] = sin_gc
                dp[1][0] = cos_gc
            else:
                k_nm = ((n - 1) ** 2 - m * m) / float((2 * n - 1) * (2 * n - 3)) if n > 1 else 0.0
                # Convert via standard unnormalized-to-Schmidt recurrence directly in Schmidt basis:
                c1 = (2.0 * n - 1.0) / math.sqrt(float(n * n - m * m))
                c2 = math.sqrt(float((n - 1) ** 2 - m * m) / float(n * n - m * m)) if n - 1 >= m else 0.0
                p[n][m] = c1 * sin_gc * p[n - 1][m] - (c2 * p[n - 2][m] if n >= 2 else 0.0)
                dp[n][m] = c1 * (cos_gc * p[n - 1][m] + sin_gc * dp[n - 1][m]) - (c2 * dp[n - 2][m] if n >= 2 else 0.0)

    # Precompute cos(m*lam), sin(m*lam)
    cos_m = [math.cos(m * lam) for m in range(_WMM_MAX_N + 1)]
    sin_m = [math.sin(m * lam) for m in range(_WMM_MAX_N + 1)]

    # Reference magnetic radius a_ref = 6371.2 km
    ar = 6371.2 / r
    ar_pow = ar * ar  # starts at (a/r)^2; multiplied by ar at each n -> (a/r)^(n+2)
    bx_gc = 0.0
    by_gc = 0.0
    bz_gc = 0.0

    for n in range(1, _WMM_MAX_N + 1):
        ar_pow *= ar
        for m in range(0, n + 1):
            g0, h0, dg, dh = _WMM_G[(n, m)]
            g_t = g0 + dt * dg
            h_t = h0 + dt * dh
            gh_cos = g_t * cos_m[m] + h_t * sin_m[m]
            gh_sin = g_t * sin_m[m] - h_t * cos_m[m]
            # Official NOAA WMM equations (V = a * sum (a/r)^(n+1) (g cos + h sin) P_n^m(sin phi')):
            # X' (north) = -(1/r) dV/d(phi') = - sum (a/r)^(n+2) * (g cos + h sin) * dP/d(phi')
            # Y' (east)  = -(1/(r cos phi')) dV/d(lam) = + sum (a/r)^(n+2) * m * (g sin - h cos) * P / cos(phi')
            # Z' (down)  = + dV/dr = - sum (n+1) * (a/r)^(n+2) * (g cos + h sin) * P
            bx_gc -= ar_pow * gh_cos * dp[n][m]
            by_gc += ar_pow * m * gh_sin * p[n][m] / cos_gc
            bz_gc -= (n + 1) * ar_pow * gh_cos * p[n][m]

    # Rotate geocentric field (bx_gc, by_gc, bz_gc) back to WGS-84 geodetic frame
    d_phi = phi_gc - phi
    bx = bx_gc * math.cos(d_phi) - bz_gc * math.sin(d_phi)
    by = by_gc
    decl_deg = math.degrees(math.atan2(by, bx))
    return round(decl_deg, 2)


def true_to_magnetic_deg(true_trk_deg: float, mag_var_deg: float) -> int:
    """Magnetic Track = (True Track - East Variation) mod 360."""
    return round((true_trk_deg - mag_var_deg) % 360.0) % 360


# ---------------- China CAAC Metric RVSM (8900m - 12500m, 300m separation) ----------------
# Official CAAC / ICAO Doc 7030 Metric RVSM Flight Level Allocation Scheme (FLAS):
# Eastbound (000-179 deg magnetic): 8900m(FL291), 9500m(FL311), 10100m(FL331), 10700m(FL351), 11300m(FL371), 11900m(FL391), 12500m(FL411)
# Westbound (180-359 deg magnetic): 9200m(FL301), 9800m(FL321), 10400m(FL341), 11000m(FL361), 11600m(FL381), 12200m(FL401)
# Above RVSM (> 12500m): 600m separation -> 13100m(FL430, WEST), 13700m(FL449, EAST), 14300m(FL469, WEST)

CAAC_METRIC_RVSM_TABLE: List[Dict[str, Any]] = [
    {"meters": 8900,  "fl": 291, "dir": "EAST"},
    {"meters": 9200,  "fl": 301, "dir": "WEST"},
    {"meters": 9500,  "fl": 311, "dir": "EAST"},
    {"meters": 9800,  "fl": 321, "dir": "WEST"},
    {"meters": 10100, "fl": 331, "dir": "EAST"},
    {"meters": 10400, "fl": 341, "dir": "WEST"},
    {"meters": 10700, "fl": 351, "dir": "EAST"},
    {"meters": 11000, "fl": 361, "dir": "WEST"},
    {"meters": 11300, "fl": 371, "dir": "EAST"},
    {"meters": 11600, "fl": 381, "dir": "WEST"},
    {"meters": 11900, "fl": 391, "dir": "EAST"},
    {"meters": 12200, "fl": 401, "dir": "WEST"},
    {"meters": 12500, "fl": 411, "dir": "EAST"},
]

CAAC_METRIC_ABOVE_RVSM_TABLE: List[Dict[str, Any]] = [
    {"meters": 13100, "fl": 430, "dir": "WEST"},
    {"meters": 13700, "fl": 449, "dir": "EAST"},
    {"meters": 14300, "fl": 469, "dir": "WEST"},
]

METRIC_RVSM_FIRS = {"ZBPE", "ZSHA", "ZGZU", "ZPKM", "ZHWH", "ZLHW", "ZYSH", "ZWUQ", "ZJSA"}
# Mainland China ICAO nationality prefixes ONLY (explicitly excludes ZM=Mongolia, ZK=North Korea!)
_CHINA_MAINLAND_PREFIXES = ("ZB", "ZG", "ZH", "ZJ", "ZL", "ZP", "ZS", "ZU", "ZW", "ZY")


def is_chinese_metric_fir(icao_or_fir: str) -> bool:
    code = (icao_or_fir or "").strip().upper()
    if len(code) < 2:
        return False
    if code in METRIC_RVSM_FIRS:
        return True
    return code[:2] in _CHINA_MAINLAND_PREFIXES


def convert_fl_for_fir(fl: int, fir_code: str, eastbound: bool, max_cruise_fl: int = 410, rvsm_capable: bool = True) -> int:
    """Convert cruise FL across CAAC Metric RVSM <-> ICAO Imperial RVSM FIR boundary (including above-FL410 non-RVSM)."""
    if not rvsm_capable or fl < 290:
        return min(fl, max_cruise_fl)
    direction = "EAST" if eastbound else "WEST"
    if is_chinese_metric_fir(fir_code):
        table = CAAC_METRIC_RVSM_TABLE + CAAC_METRIC_ABOVE_RVSM_TABLE
        valid = [lv["fl"] for lv in table if lv["dir"] == direction and lv["fl"] <= max_cruise_fl]
        return min(valid, key=lambda f: abs(f - fl)) if valid else min(fl, max_cruise_fl)
    valid_imp = [f for f in range(290, min(411, max_cruise_fl + 1), 10) if ((f // 10) % 2 == 1) == eastbound]
    # ICAO non-RVSM above FL410: FL430 (EAST), FL450 (WEST), FL470 (EAST)
    for f_hi, is_e in ((430, True), (450, False), (470, True)):
        if f_hi <= max_cruise_fl and is_e == eastbound:
            valid_imp.append(f_hi)
    return min(valid_imp, key=lambda f: abs(f - fl)) if valid_imp else min(fl, max_cruise_fl)


def resolve_cruise_flight_level(
    *,
    requested_fl: int,
    magnetic_track_deg: float,
    dep_icao: str,
    dest_icao: str,
    max_cruise_fl: int,
    rvsm_capable: bool = True,
) -> Dict[str, Any]:
    """
    Snap requested cruise altitude to legal CAAC Metric RVSM (8900m-12500m, 300m separation),
    CAAC Metric Non-RVSM above 12500m (13100m/13700m), or ICAO Imperial RVSM/Non-RVSM (>FL410).
    Automatically identifies metric-to-imperial transition for international departures.
    """
    eastbound = 0 <= (magnetic_track_deg % 360.0) < 180.0
    direction = "EAST" if eastbound else "WEST"
    in_metric_dep = is_chinese_metric_fir(dep_icao)
    in_metric_dest = is_chinese_metric_fir(dest_icao)
    metric_transition = in_metric_dep != in_metric_dest

    capped_fl = min(int(requested_fl), int(max_cruise_fl))
    if not rvsm_capable and 290 <= capped_fl <= 410:
        capped_fl = min(capped_fl, 280)

    # China Mainland Metric Airspace (RVSM 8900m-12500m + Non-RVSM 13100m/13700m/14300m)
    if in_metric_dep and capped_fl >= 290 and (rvsm_capable or capped_fl > 411):
        full_table = (CAAC_METRIC_RVSM_TABLE if rvsm_capable else []) + CAAC_METRIC_ABOVE_RVSM_TABLE
        valid_dir = [lv for lv in full_table if lv["dir"] == direction and lv["fl"] <= max_cruise_fl]
        chosen = min(valid_dir, key=lambda lv: abs(lv["fl"] - capped_fl)) if valid_dir else {"meters": 8900, "fl": 291, "dir": direction}
        next_cands = [lv for lv in valid_dir if lv["meters"] > chosen["meters"]]
        next_step = min(next_cands, key=lambda lv: lv["meters"]) if next_cands else None
        airspace_sys = "CAAC_METRIC_NON_RVSM_ABOVE_FL411" if chosen["meters"] > 12500 else "CAAC_METRIC_RVSM"
        return {
            "airspace_system": airspace_sys,
            "direction": direction,
            "assigned_fl": chosen["fl"],
            "assigned_meters": chosen["meters"],
            "label": f"S{chosen['meters']//10:04d} (FL{chosen['fl']})",
            "step_fl": next_step["fl"] if next_step else chosen["fl"],
            "step_meters": next_step["meters"] if next_step else chosen["meters"],
            "metric_to_imperial_transition": metric_transition,
            "semicircular_ok": True,
        }

    # Standard ICAO Imperial RVSM (FL290..FL410) & Above-RVSM Non-RVSM (FL430 EAST / FL450 WEST / FL470 EAST)
    if capped_fl >= 290 and (rvsm_capable or capped_fl > 410):
        valid_fls = (
            [fl for fl in range(290, min(411, max_cruise_fl + 1), 10) if ((fl // 10) % 2 == 1) == eastbound]
            if rvsm_capable
            else []
        )
        for f_hi, is_e in ((430, True), (450, False), (470, True)):
            if f_hi <= max_cruise_fl and is_e == eastbound:
                valid_fls.append(f_hi)
        chosen_fl = min(valid_fls, key=lambda f: abs(f - capped_fl)) if valid_fls else capped_fl
        higher_fls = [f for f in valid_fls if f > chosen_fl]
        step_fl = min(higher_fls) if higher_fls else chosen_fl
        airspace_sys = "ICAO_IMPERIAL_NON_RVSM_ABOVE_FL410" if chosen_fl > 410 else "ICAO_IMPERIAL_RVSM"
        return {
            "airspace_system": airspace_sys,
            "direction": direction,
            "assigned_fl": chosen_fl,
            "assigned_meters": round(chosen_fl * 30.48),
            "label": f"FL{chosen_fl}",
            "step_fl": step_fl,
            "step_meters": round(step_fl * 30.48),
            "metric_to_imperial_transition": metric_transition,
            "semicircular_ok": True,
        }

    return {
        "airspace_system": "NON_RVSM_BELOW_FL290",
        "direction": direction,
        "assigned_fl": capped_fl,
        "assigned_meters": round(capped_fl * 30.48),
        "label": f"FL{capped_fl}",
        "step_fl": capped_fl,
        "step_meters": round(capped_fl * 30.48),
        "metric_to_imperial_transition": False,
        "semicircular_ok": True,
    }


# ---------------- 28-Day Official AIRAC Cycle Validator (Exact Epoch Math) ----------------

# Official ICAO Annex 15 AIRAC epoch anchor: Cycle 9802 effective 1998-01-29T00:00:00Z.
# Stepping by exact 28-day increments correctly handles 14-cycle years (e.g. 2020, 2031, 2042).
_AIRAC_EPOCH_UTC = datetime(1998, 1, 29, 0, 0, tzinfo=timezone.utc)


def _airac_cycle_effective_utc(year: int, cycle_num: int) -> Optional[datetime]:
    """Compute exact UTC effective date of ICAO AIRAC (year, cycle_num) from 28-day epoch."""
    if year < 1998 or year > 2099 or cycle_num < 1 or cycle_num > 14:
        return None
    # Find first 28-day cycle boundary falling inside `year`
    jan1 = datetime(year, 1, 1, 0, 0, tzinfo=timezone.utc)
    days_since_epoch = (jan1 - _AIRAC_EPOCH_UTC).days
    rem = days_since_epoch % 28
    first_in_year = jan1 if rem == 0 else jan1 + timedelta(days=(28 - rem))
    eff_dt = first_in_year + timedelta(days=28 * (cycle_num - 1))
    if eff_dt.year != year:
        return None  # e.g., cycle 14 requested in a 13-cycle year
    return eff_dt


def evaluate_airac_cycle(cycle_id: str, reference_utc: datetime) -> Dict[str, Any]:
    """Validate 28-day AIRAC cycle currency against reference_utc using exact ICAO 28-day calendar."""
    cid = str(cycle_id or "").strip()
    if len(cid) != 4 or not cid.isdigit():
        return {"cycle": cid or "UNKNOWN", "is_current": False, "status": "INVALID_CYCLE", "days_remaining": -1}

    yr = 2000 + int(cid[:2])
    num = int(cid[2:])
    eff_dt = _airac_cycle_effective_utc(yr, num)
    if eff_dt is None:
        return {"cycle": cid, "is_current": False, "status": "INVALID_CYCLE", "days_remaining": -1}

    exp_dt = eff_dt + timedelta(days=28)
    days_rem = round((exp_dt - reference_utc).total_seconds() / 86400.0, 1)
    is_current = eff_dt <= reference_utc < exp_dt
    return {
        "cycle": cid,
        "effective_utc": eff_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_utc": exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_remaining": days_rem,
        "is_current": is_current,
        "status": "CURRENT" if is_current else ("NOT_YET_EFFECTIVE" if reference_utc < eff_dt else "EXPIRED"),
    }


# ---------------- FIR Overflight Navigation Charges (USD / 100 km * sqrt(MTOW/50t)) ----------------

FIR_UNIT_RATES_USD_PER_100KM: Dict[str, float] = {
    "ZBPE": 52.0,
    "ZSHA": 52.0,
    "ZGZU": 52.0,
    "ZPKM": 52.0,
    "VHHK": 56.0,  # Hong Kong FIR
    "RJJJ": 68.0,  # Fukuoka FIR (Japan)
    "RKRR": 44.0,  # Incheon FIR
    "UHPP": 78.0,  # Russian Far East overflight rate
    "PAZA": 48.0,  # Anchorage Oceanic/Arctic
    "KZSE": 36.0,  # Seattle ARTCC
    "KZOA": 34.0,  # Oakland Oceanic
    "KZLA": 38.0,  # Los Angeles Center
    "DEFAULT": 50.0,
}


def estimate_segment_overflight_fee_usd(fir_code: str, dist_nm: float, mtow_kg: float) -> float:
    """ICAO Doc 9082 standard distance x weight-factor enroute navigation charge formula."""
    rate = FIR_UNIT_RATES_USD_PER_100KM.get((fir_code or "DEFAULT").upper(), FIR_UNIT_RATES_USD_PER_100KM["DEFAULT"])
    dist_km = dist_nm * 1.852
    weight_factor = math.sqrt(max(mtow_kg, 10000.0) / 50000.0)
    return round(rate * (dist_km / 100.0) * weight_factor, 2)


def is_cdr_active(cdr_rule: Optional[Dict[str, Any]], utc_dt: datetime) -> bool:
    """Check whether a Conditional Route (CDR 1/2/3) is open during the flight's UTC hour."""
    if not cdr_rule:
        return True
    open_h = int(cdr_rule.get("open_utc_hour", 0))
    close_h = int(cdr_rule.get("close_utc_hour", 24))
    hr = utc_dt.hour
    if open_h <= close_h:
        return open_h <= hr < close_h
    return hr >= open_h or hr < close_h

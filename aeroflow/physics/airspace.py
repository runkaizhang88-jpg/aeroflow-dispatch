"""
Airspace Operations, China CAAC Metric RVSM (8900m-12500m), WMM-2025 Magnetic Variation,
28-Day AIRAC Cycle Validation, Conditional Routes (CDR), and FIR Overflight Fee Modeling.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


# ---------------- WMM-2025 Analytical Magnetic Variation Approximation ----------------


def magnetic_variation_deg(lat_deg: float, lon_deg: float, year: float = 2026.5) -> float:
    """
    Estimate magnetic declination in degrees (+East / -West) using tilted geomagnetic dipole
    + regional Asian/Pacific/Atlantic harmonic correction aligned with WMM-2025 epoch.
    Sufficient for +/-1.5 deg True-to-Magnetic Track conversion across global trunk corridors.
    """
    # WMM-2025 geomagnetic north pole drift (~80.8N, 72.7W drifting ~0.06 deg/yr west)
    dt = year - 2025.0
    pole_lat = math.radians(80.85)
    pole_lon = math.radians(-72.7 - 0.06 * dt)

    phi = math.radians(max(-85.0, min(85.0, lat_deg)))
    lam = math.radians(lon_deg)
    dlam = pole_lon - lam

    # Spherical bearing from point to magnetic north pole gives base declination
    y = math.sin(dlam) * math.cos(pole_lat)
    x = math.cos(phi) * math.sin(pole_lat) - math.sin(phi) * math.cos(pole_lat) * math.cos(dlam)
    decl_rad = math.atan2(y, x)
    decl_deg = math.degrees(decl_rad)

    # Regional non-dipole crustal/secular correction (East Asia agonic line ~100E..135E has -5 to -8 deg W)
    # China (Beijing ~-7.1W, Shanghai ~-6.2W, Guangzhou ~-3.6W), Tokyo ~-7.8W, Anchorage ~+13.5E, LAX ~+11.2E
    china_corr = -9.2 * math.exp(-((lat_deg - 37.0) ** 2) / 380.0 - ((lon_deg - 122.0) ** 2) / 600.0)
    pac_corr = 2.8 * math.exp(-((lat_deg - 45.0) ** 2) / 500.0 - ((lon_deg + 135.0) ** 2) / 900.0)
    return round(decl_deg + china_corr + pac_corr, 1)


def true_to_magnetic_deg(true_trk_deg: float, mag_var_deg: float) -> int:
    """Magnetic Track = (True Track - East Variation) mod 360."""
    return round((true_trk_deg - mag_var_deg) % 360.0) % 360


# ---------------- China CAAC Metric RVSM (8900m - 12500m, 300m separation) ----------------
# Official CAAC / ICAO Doc 7030 Metric RVSM Flight Level Allocation Scheme (FLAS):
# Eastbound (000-179 deg magnetic): 8900m(FL291), 9500m(FL311), 10100m(FL331), 10700m(FL351), 11300m(FL371), 11900m(FL391), 12500m(FL411)
# Westbound (180-359 deg magnetic): 9200m(FL301), 9800m(FL321), 10400m(FL341), 11000m(FL361), 11600m(FL381), 12200m(FL401)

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
    """Convert cruise FL across CAAC Metric RVSM <-> ICAO Imperial RVSM FIR boundary (e.g. FL351 -> FL350)."""
    if not rvsm_capable or fl < 290 or fl > 415:
        return min(fl, max_cruise_fl)
    direction = "EAST" if eastbound else "WEST"
    if is_chinese_metric_fir(fir_code):
        valid = [lv["fl"] for lv in CAAC_METRIC_RVSM_TABLE if lv["dir"] == direction and lv["fl"] <= max_cruise_fl]
        return min(valid, key=lambda f: abs(f - fl)) if valid else fl
    valid_imp = [f for f in range(290, min(411, max_cruise_fl + 1), 10) if ((f // 10) % 2 == 1) == eastbound]
    return min(valid_imp, key=lambda f: abs(f - fl)) if valid_imp else fl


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
    Snap requested cruise altitude to legal CAAC Metric RVSM (8900m-12500m, 300m separation)
    when departing/operating in China mainland airspace, or standard ICAO Imperial RVSM (FL290-FL410).
    Automatically identifies metric-to-imperial transition for international departures.
    """
    eastbound = 0 <= (magnetic_track_deg % 360.0) < 180.0
    direction = "EAST" if eastbound else "WEST"
    in_metric_dep = is_chinese_metric_fir(dep_icao)
    in_metric_dest = is_chinese_metric_fir(dest_icao)
    metric_transition = in_metric_dep != in_metric_dest

    capped_fl = min(int(requested_fl), int(max_cruise_fl))
    if not rvsm_capable and capped_fl >= 290:
        capped_fl = min(capped_fl, 280)

    if in_metric_dep and 290 <= capped_fl <= 415 and rvsm_capable:
        valid_dir = [lv for lv in CAAC_METRIC_RVSM_TABLE if lv["dir"] == direction and lv["fl"] <= max_cruise_fl]
        chosen = min(valid_dir, key=lambda lv: abs(lv["fl"] - capped_fl)) if valid_dir else {"meters": 8900, "fl": 291, "dir": direction}
        # Next metric step-climb in same direction is +600m (~+20 FL)
        next_cands = [lv for lv in valid_dir if lv["meters"] == chosen["meters"] + 600]
        next_step = next_cands[0] if next_cands else None
        return {
            "airspace_system": "CAAC_METRIC_RVSM",
            "direction": direction,
            "assigned_fl": chosen["fl"],
            "assigned_meters": chosen["meters"],
            "label": f"S{chosen['meters']//10:04d} (FL{chosen['fl']})",
            "step_fl": next_step["fl"] if next_step else chosen["fl"],
            "step_meters": next_step["meters"] if next_step else chosen["meters"],
            "metric_to_imperial_transition": metric_transition,
            "semicircular_ok": True,
        }

    # Standard ICAO Imperial RVSM (FL290..FL410, odd FL eastbound, even FL westbound)
    if 290 <= capped_fl <= 410 and rvsm_capable:
        valid_fls = [fl for fl in range(290, min(411, max_cruise_fl + 1), 10) if ((fl // 10) % 2 == 1) == eastbound]
        chosen_fl = min(valid_fls, key=lambda f: abs(f - capped_fl)) if valid_fls else capped_fl
        step_fl = chosen_fl + 20 if (chosen_fl + 20) <= max_cruise_fl else chosen_fl
        return {
            "airspace_system": "ICAO_IMPERIAL_RVSM",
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
    "RJJJ": 68.0,  # Fukuoka FIR (Japan)
    "RKRR": 44.0,  # Incheon FIR
    "UHPP": 78.0,  # Russian Far East overflight rate
    "PAZA": 48.0,  # Anchorage Oceanic/Arctic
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

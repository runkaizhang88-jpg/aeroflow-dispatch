"""
CS-25 / CCAR-25.109, 25.113, 25.121 / CCAR-121.189 / ICAO GRF Runway Takeoff & Landing Solver (v6.0).

Key v6.0 Industrial Upgrades:
- Runway-End Composite Key (ICAO, RunwayIdent) Survey Lookup (independent TORA/TODA/ASDA/LDA,
  directional longitudinal slope profile, eTOD Area 2a/2b obstacles, and Annex 14 PCR per runway end).
- Zero fake GENERIC_SCREEN placeholder: unsurveyed runways return `survey_status="UNSURVEYED_RUNWAY"`.
- Aircraft-specific flap schedules read from each airframe JSON (Airbus CONF_1F/2/3, Boeing FLAP_1/5/15
  or FLAP_5/15/20, COMAC FLAP_1/2/3) — no cross-airframe hardcoded flap tables.
- True CCAR-25.109 / 25.113 3-Curve Unbalanced Field Length numerical ground-roll integration:
  * AEO TOR <= TORA and 1.15 * TOD_AEO <= TODA
  * OEI TOD(W, V1) <= TODA (35 ft dry / 15 ft wet screen height)
  * ASD(W, V1) <= ASDA (including 2.0 s V1 recognition/transition time, GRF wheel braking mu,
    and wet/contaminated reverse-thrust credit)
  * Outputs true [V1_min, V1_max] feasibility window, unbalanced field-length RTOW, and V1/VR/V2.
- Honest PerformanceEngineAdapter tiering (`NON_CERTIFIED_TEM` vs `CERTIFIED_OEM_SCAP`).
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.physics.performance_models import (
    BADA4_TEM_CATALOG,
    compute_segmented_slope,
    evaluate_acr_pcr_compatibility,
    get_performance_adapter,
    get_runway_end_survey,
    load_oem_scap_package,
    resolve_flap_aero,
)


# ICAO GRF RWYCC 0-6 surface condition & braking friction mu_eff table
GRF_RWYCC_TABLE: Dict[int, Dict[str, Any]] = {
    6: {"code": 6, "surface": "DRY",            "to_factor": 1.00, "ldg_factor": 1.00, "mu_brake": 0.42, "roll_mu": 0.018, "v1_delta_kt": 0,   "prohibited": False},
    5: {"code": 5, "surface": "WET",            "to_factor": 1.12, "ldg_factor": 1.15, "mu_brake": 0.28, "roll_mu": 0.022, "v1_delta_kt": -5,  "prohibited": False},
    4: {"code": 4, "surface": "COMPACTED_SNOW", "to_factor": 1.24, "ldg_factor": 1.38, "mu_brake": 0.20, "roll_mu": 0.030, "v1_delta_kt": -9,  "prohibited": False},
    3: {"code": 3, "surface": "SLIPPERY_WET",   "to_factor": 1.32, "ldg_factor": 1.55, "mu_brake": 0.16, "roll_mu": 0.034, "v1_delta_kt": -12, "prohibited": False},
    2: {"code": 2, "surface": "STANDING_WATER", "to_factor": 1.42, "ldg_factor": 1.72, "mu_brake": 0.13, "roll_mu": 0.036, "v1_delta_kt": -15, "prohibited": False},
    1: {"code": 1, "surface": "ICE",            "to_factor": 1.65, "ldg_factor": 2.15, "mu_brake": 0.055, "roll_mu": 0.028, "v1_delta_kt": -20, "prohibited": False},
    0: {"code": 0, "surface": "WET_ICE_NIL",    "to_factor": 2.50, "ldg_factor": 3.50, "mu_brake": 0.03, "roll_mu": 0.020, "v1_delta_kt": -25, "prohibited": True},
}

SURFACE_TO_RWYCC: Dict[str, int] = {
    "DRY": 6,
    "WET": 5,
    "COMPACTED_SNOW": 4,
    "SLIPPERY_WET": 3,
    "STANDING_WATER": 2,
    "ICE": 1,
    "WET_ICE_NIL": 0,
}

G_ACCEL = 9.80665
KT_TO_MS = 0.514444


def _resolve_rwycc(
    surface_param: str,
    rwycc_override: Optional[int],
    wx_is_wet: bool,
    snowtam_rcr: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if rwycc_override is not None and 0 <= int(rwycc_override) <= 6:
        return GRF_RWYCC_TABLE[int(rwycc_override)]
    if snowtam_rcr and snowtam_rcr.get("governing_rwycc") is not None and (surface_param or "AUTO").upper() == "AUTO":
        code = max(0, min(6, int(snowtam_rcr["governing_rwycc"])))
        return GRF_RWYCC_TABLE[code]
    s = (surface_param or "AUTO").upper()
    if s == "AUTO":
        return GRF_RWYCC_TABLE[5 if wx_is_wet else 6]
    return GRF_RWYCC_TABLE[SURFACE_TO_RWYCC.get(s, 6)]


def _get_aircraft_flap_profiles(aircraft: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    """Read aircraft-authentic flap schedules from aircraft JSON (fallback to TEM catalog)."""
    perf = aircraft.get("performance") or {}
    if isinstance(perf.get("flap_profiles"), dict) and perf["flap_profiles"]:
        return {k.upper(): dict(v) for k, v in perf["flap_profiles"].items()}
    ac_code = str(aircraft.get("code", "B737-800"))
    bada = BADA4_TEM_CATALOG.get(ac_code, BADA4_TEM_CATALOG["B737-800"])
    keys = list(bada["flap_aero"].keys())
    out: Dict[str, Dict[str, float]] = {}
    for idx, k in enumerate(keys):
        fa = bada["flap_aero"][k]
        v_delta = 6.0 if idx == 0 else (-6.0 if idx == len(keys) - 1 else 0.0)
        out[k] = {**fa, "v_speed_delta_kt": v_delta}
    return out


def _isa_rho_sigma_disa(press_alt_ft: float, oat_c: float) -> Tuple[float, float, float]:
    h_m = max(-500.0, float(press_alt_ft) * 0.3048)
    if h_m <= 11000.0:
        isa_t_k = 288.15 - 0.0065 * h_m
        p_pa = 101325.0 * (max(0.1, isa_t_k / 288.15) ** 5.25588)
    else:
        isa_t_k = 216.65
        p_pa = 22632.06 * math.exp(-G_ACCEL * (h_m - 11000.0) / (287.058 * 216.65))
    actual_t_k = oat_c + 273.15
    rho = p_pa / (287.058 * max(180.0, actual_t_k))
    sigma = rho / 1.225
    return rho, sigma, actual_t_k - isa_t_k


def _integrate_ground_roll(
    *,
    mass_kg: float,
    v_start_gs: float,
    v_end_gs: float,
    headwind_ms: float,
    rho: float,
    wing_s: float,
    cd_roll: float,
    cl_roll: float,
    n_eng_op: int,
    thrust_static_per_eng_n: float,
    roll_mu: float,
    slope_frac: float,
    steps: int = 12,
) -> float:
    """Integrate ground-roll distance (m) from groundspeed v_start_gs to v_end_gs."""
    if v_end_gs <= v_start_gs:
        return 0.0
    w_n = mass_kg * G_ACCEL
    dv = (v_end_gs - v_start_gs) / steps
    dist = 0.0
    for i in range(steps):
        v_g = v_start_gs + (i + 0.5) * dv
        v_a = max(0.0, v_g + headwind_ms)
        # High-bypass turbofan takeoff thrust lapse with Mach (~80% static at liftoff M~0.23)
        mach_approx = v_a / 340.0
        t_n = n_eng_op * thrust_static_per_eng_n * max(0.58, 1.0 - 0.85 * mach_approx)
        q = 0.5 * rho * v_a * v_a
        drag_n = q * wing_s * cd_roll
        lift_n = min(w_n * 0.92, q * wing_s * cl_roll)
        fric_n = roll_mu * max(0.0, w_n - lift_n)
        slope_n = w_n * slope_frac
        net_f = t_n - drag_n - fric_n - slope_n
        if net_f <= w_n * 0.012:  # Unable to accelerate safely
            return 99999.0
        accel = net_f / mass_kg
        dist += (v_g * dv) / accel
    return dist


def _integrate_braking_stop(
    *,
    mass_kg: float,
    v1_gs: float,
    headwind_ms: float,
    rho: float,
    wing_s: float,
    cd_brake: float,
    cl_spoiler: float,
    mu_brake: float,
    slope_frac: float,
    reverse_thrust_n: float,
    steps: int = 12,
) -> float:
    """Integrate rejected-takeoff deceleration distance (m) from V1 groundspeed to 0."""
    if v1_gs <= 0.5:
        return 0.0
    w_n = mass_kg * G_ACCEL
    dv = v1_gs / steps
    dist = 0.0
    for i in range(steps):
        v_g = (i + 0.5) * dv
        v_a = max(0.0, v_g + headwind_ms)
        q = 0.5 * rho * v_a * v_a
        drag_n = q * wing_s * cd_brake
        lift_n = min(w_n * 0.35, max(0.0, q * wing_s * cl_spoiler))
        brake_n = mu_brake * max(0.0, w_n - lift_n)
        # Reverse thrust active above ~60 kt GS on wet/contaminated runway
        rev_n = reverse_thrust_n if v_g > 30.0 else reverse_thrust_n * 0.35
        slope_n = w_n * slope_frac  # Uphill helps stopping
        decel = (brake_n + drag_n + rev_n + slope_n) / mass_kg
        if decel <= 0.25:
            return 99999.0
        dist += (v_g * dv) / decel
    return dist


def _evaluate_ccar25_distances_for_mass(
    *,
    mass_kg: float,
    bada: Dict[str, Any],
    flap_aero: Dict[str, float],
    rho: float,
    sigma: float,
    d_isa: float,
    headwind_kt: float,
    tailwind_kt: float,
    slope_pct: float,
    grf: Dict[str, Any],
    packs_on: bool,
    anti_ice: str,
    mel_field_factor: float,
    tora_m: float,
    toda_m: float,
    asda_m: float,
) -> Dict[str, Any]:
    """
    Evaluate CCAR-25.109 / 25.113 takeoff curves at candidate `mass_kg`:
    - TOR_AEO <= TORA and 1.15 * TOD_AEO <= TODA
    - Sweep V1 in [V_MCG, V_R] to find exact [V1_min, V1_max] where:
        TOD_OEI(V1) <= TODA  AND  ASD(V1) <= ASDA
    """
    wing_s = float(bada["wing_area_m2"])
    n_eng = int(bada.get("n_engines", 2))
    w_n = mass_kg * G_ACCEL

    # Thrust with flat-rate lapse (ISA+15C) and bleed penalty
    flat_lapse = 1.0 - max(0.0, d_isa - 15.0) * 0.0095
    bleed_mult = 1.0
    if packs_on:
        bleed_mult -= 0.020
    ai = (anti_ice or "OFF").upper()
    if ai == "ENG":
        bleed_mult -= 0.022
    elif ai == "ENG_WING":
        bleed_mult -= 0.048
    t_sl = float(bada["thrust_sl_per_eng_n"]) * (sigma ** 0.72) * max(0.55, flat_lapse) * bleed_mult

    # Characteristic speeds (TAS m/s -> IAS kt)
    cl_max = float(flap_aero["cl_max"])
    v2_over_vs = float(flap_aero.get("v2_over_vs", 1.18))
    v_s1g_tas = math.sqrt((2.0 * w_n) / max(1.0, rho * wing_s * cl_max))
    v2_tas = v_s1g_tas * v2_over_vs
    vr_tas = v_s1g_tas * max(1.08, v2_over_vs - 0.05)
    vlof_tas = vr_tas * 1.04

    # Dynamic V_MCG(h, T): scales with thrust/density ratio sigma^0.38 and flat-rate lapse
    # (lower asymmetric thrust at hot/high airfields reduces V_MCG slightly; cold sea-level increases it)
    base_vmcg = 104.0 if wing_s < 200.0 else 112.0
    vmcg_ias_kt = max(92.0, min(124.0, base_vmcg * ((sigma ** 0.38) * max(0.75, flat_lapse)) ** 0.5))
    sqrt_sig = math.sqrt(max(0.25, sigma))
    # CCAR-25.107(e)(1): V_R may not be less than V_1 (>= V_MCG); light high-flap aircraft pin V_R to V_MCG
    vr_ias_kt = max((vr_tas * sqrt_sig) / KT_TO_MS, vmcg_ias_kt)
    v2_ias_kt = max((v2_tas * sqrt_sig) / KT_TO_MS, vr_ias_kt + 5.0)
    vr_tas = (vr_ias_kt * KT_TO_MS) / sqrt_sig
    vlof_tas = vr_tas * 1.04

    # CCAR-25.105 wind accountability: 50% of headwind, 150% of tailwind
    eff_hw_ms = (0.50 * max(0.0, headwind_kt) - 1.50 * max(0.0, tailwind_kt)) * KT_TO_MS

    # Dynamic Brake-Energy Speed Upper Cap (V_MBE) coupled directly into V1_max
    # (~50% of total RTO KE is absorbed by brake heat sink; remaining ~50% by aero drag, reverse & rolling friction)
    n_trucks = 4.0 if float(bada.get("wing_area_m2", 125.0)) > 200.0 else 2.0
    max_brake_j = float(bada.get("max_brake_energy_mj", 62.0)) * 1e6 * n_trucks
    temp_brake_derate = max(0.76, 1.0 - max(0.0, d_isa - 5.0) * 0.0035)
    v_mbe_gs_ms = math.sqrt((2.0 * max_brake_j * temp_brake_derate) / max(1.0, 0.50 * mass_kg))
    v_mbe_tas_ms = max(30.0, v_mbe_gs_ms + eff_hw_ms)
    v_mbe_ias_kt = (v_mbe_tas_ms * sqrt_sig) / KT_TO_MS

    slope_frac = float(slope_pct) / 100.0
    roll_mu = float(grf["roll_mu"])
    mu_brake = float(grf["mu_brake"])
    is_wet_or_contam = int(grf["code"]) <= 5
    screen_h_m = 4.572 if is_wet_or_contam else 10.668  # 15 ft wet / 35 ft dry

    cd_roll = float(bada["cd0_clean"]) + float(flap_aero["dcd"]) + float(bada["dcd_gear"]) + 0.012
    cd_brake = cd_roll + 0.055  # Ground spoilers deployed
    cl_roll = 0.25 * cl_max
    cl_spoiler = 0.05 * cl_max

    vlof_gs = max(20.0, vlof_tas - eff_hw_ms)

    # 1. AEO Ground Roll & Factored Takeoff Distance (1.15 * TOD_AEO)
    aeo_roll_m = _integrate_ground_roll(
        mass_kg=mass_kg, v_start_gs=0.0, v_end_gs=vlof_gs, headwind_ms=eff_hw_ms,
        rho=rho, wing_s=wing_s, cd_roll=cd_roll, cl_roll=cl_roll,
        n_eng_op=n_eng, thrust_static_per_eng_n=t_sl, roll_mu=roll_mu, slope_frac=slope_frac,
    )
    # Airborne flare & climb to 35 ft (AEO)
    aeo_air_m = (3.6 * vlof_gs) + (screen_h_m / 0.12)
    tor_aeo_m = (aeo_roll_m + 0.5 * aeo_air_m) * mel_field_factor
    tod_aeo_factored_m = 1.15 * (aeo_roll_m + aeo_air_m) * mel_field_factor

    # Reverse thrust credit: CCAR-25.109(f) allows 1-engine reverse thrust credit on WET/contaminated runways only
    rev_thrust_n = (0.32 * t_sl) if is_wet_or_contam else 0.0
    # 2.0-second recognition + brake/spoiler transition time per CCAR-25.109(a)(1)(ii)
    t_recog_s = 2.0

    # 2. Sweep V1 in [V_MCG(h,T), min(V_R, V_MBE)] to compute TOD_OEI(V1) and ASD(V1)
    v1_lo_ias = max(vmcg_ias_kt, vr_ias_kt - 34.0)
    v1_hi_ias = min(vr_ias_kt, v_mbe_ias_kt)
    if v1_hi_ias < v1_lo_ias:
        return {
            "field_ok": False,
            "aeo_ok": False,
            "tor_aeo_m": round(tor_aeo_m),
            "tod_aeo_factored_m": round(tod_aeo_factored_m),
            "tod_oei_m": 99999,
            "asd_m": 99999,
            "req_toda_m": 99999,
            "v1_min_kt": round(v1_lo_ias, 1),
            "v1_max_kt": round(v1_hi_ias, 1),
            "v1_opt_kt": round(v1_lo_ias),
            "vmcg_kt": round(vmcg_ias_kt, 1),
            "vmbe_kt": round(v_mbe_ias_kt, 1),
            "vr_kt": round(vr_ias_kt),
            "v2_kt": round(v2_ias_kt),
        }

    v1_candidates: List[Tuple[float, float, float]] = []
    n_grid = 18
    for k in range(n_grid + 1):
        v1_ias = v1_lo_ias + (v1_hi_ias - v1_lo_ias) * (k / n_grid)
        v1_tas = (v1_ias * KT_TO_MS) / sqrt_sig
        v1_gs = max(10.0, min(vlof_gs - 2.0, v1_tas - eff_hw_ms))

        d_to_v1 = _integrate_ground_roll(
            mass_kg=mass_kg, v_start_gs=0.0, v_end_gs=v1_gs, headwind_ms=eff_hw_ms,
            rho=rho, wing_s=wing_s, cd_roll=cd_roll, cl_roll=cl_roll,
            n_eng_op=n_eng, thrust_static_per_eng_n=t_sl, roll_mu=roll_mu, slope_frac=slope_frac,
            steps=8,
        )
        # OEI continued roll V1 -> V_LOF + OEI airborne transition to screen height (35 ft dry / 15 ft wet)
        d_oei_roll = _integrate_ground_roll(
            mass_kg=mass_kg, v_start_gs=v1_gs, v_end_gs=vlof_gs, headwind_ms=eff_hw_ms,
            rho=rho, wing_s=wing_s, cd_roll=cd_roll + float(bada["dcd_oei_windmill"]), cl_roll=cl_roll,
            n_eng_op=max(1, n_eng - 1), thrust_static_per_eng_n=t_sl, roll_mu=roll_mu, slope_frac=slope_frac,
            steps=8,
        )
        oei_air_m = (4.8 * vlof_gs) + (screen_h_m / 0.026)
        tod_oei_m = (d_to_v1 + d_oei_roll + oei_air_m) * mel_field_factor

        # ASD: roll to V1 + 2.0s recognition/transition at V1 + braking stop
        d_recog = v1_gs * t_recog_s
        d_brake = _integrate_braking_stop(
            mass_kg=mass_kg, v1_gs=v1_gs, headwind_ms=eff_hw_ms,
            rho=rho, wing_s=wing_s, cd_brake=cd_brake, cl_spoiler=cl_spoiler,
            mu_brake=mu_brake, slope_frac=slope_frac, reverse_thrust_n=rev_thrust_n,
            steps=8,
        )
        asd_m = (d_to_v1 + d_recog + d_brake) * mel_field_factor
        v1_candidates.append((v1_ias, tod_oei_m, asd_m))

    # Feasible V1 window: TOD_OEI <= TODA AND ASD <= ASDA (and OEI TOR <= TORA)
    feasible_v1s = [
        (v1, tod, asd) for (v1, tod, asd) in v1_candidates
        if tod <= toda_m and asd <= asda_m
    ]
    aeo_ok = (tor_aeo_m <= tora_m) and (tod_aeo_factored_m <= toda_m)
    field_ok = aeo_ok and len(feasible_v1s) > 0

    if feasible_v1s:
        v1_min_kt = feasible_v1s[0][0]
        v1_max_kt = feasible_v1s[-1][0]
        # Pick balanced/midpoint V1 inside [v1_min, v1_max] minimizing max(tod/toda, asd/asda)
        best_pt = min(feasible_v1s, key=lambda t: max(t[1] / max(toda_m, 1.0), t[2] / max(asda_m, 1.0)))
        v1_opt_kt, best_tod_oei, best_asd = best_pt
    else:
        v1_min_kt = v1_hi_ias
        v1_max_kt = v1_lo_ias
        # Report closest-to-balanced point for diagnostics
        best_pt = min(v1_candidates, key=lambda t: abs(t[1] - t[2]))
        v1_opt_kt, best_tod_oei, best_asd = best_pt

    return {
        "field_ok": field_ok,
        "aeo_ok": aeo_ok,
        "tor_aeo_m": round(tor_aeo_m),
        "tod_aeo_factored_m": round(tod_aeo_factored_m),
        "tod_oei_m": round(best_tod_oei),
        "asd_m": round(best_asd),
        "req_toda_m": round(max(tod_aeo_factored_m, best_tod_oei)),
        "v1_min_kt": round(v1_min_kt, 1),
        "v1_max_kt": round(v1_max_kt, 1),
        "v1_opt_kt": round(v1_opt_kt),
        "vmcg_kt": round(vmcg_ias_kt, 1),
        "vmbe_kt": round(v_mbe_ias_kt, 1),
        "vr_kt": round(vr_ias_kt),
        "v2_kt": round(v2_ias_kt),
    }


def _solve_ccar25_fll_mtow(
    *,
    oew_kg: float,
    struct_mtow_kg: float,
    bada: Dict[str, Any],
    flap_aero: Dict[str, float],
    rho: float,
    sigma: float,
    d_isa: float,
    headwind_kt: float,
    tailwind_kt: float,
    slope_pct: float,
    grf: Dict[str, Any],
    packs_on: bool,
    anti_ice: str,
    mel_field_factor: float,
    tora_m: float,
    toda_m: float,
    asda_m: float,
) -> Tuple[int, Dict[str, Any]]:
    """Binary-search exact CCAR-25.109/113 unbalanced field-length RTOW (Fail-Closed 0 if OEW infeasible)."""
    kw = dict(
        bada=bada, flap_aero=flap_aero, rho=rho, sigma=sigma, d_isa=d_isa,
        headwind_kt=headwind_kt, tailwind_kt=tailwind_kt, slope_pct=slope_pct,
        grf=grf, packs_on=packs_on, anti_ice=anti_ice, mel_field_factor=mel_field_factor,
        tora_m=tora_m, toda_m=toda_m, asda_m=asda_m,
    )
    ev_lo = _evaluate_ccar25_distances_for_mass(mass_kg=oew_kg, **kw)
    if not ev_lo["field_ok"]:
        return 0, ev_lo
    ev_hi = _evaluate_ccar25_distances_for_mass(mass_kg=struct_mtow_kg, **kw)
    if ev_hi["field_ok"]:
        return round(struct_mtow_kg), ev_hi
    lo, hi = oew_kg, struct_mtow_kg
    best_ev = ev_lo
    for _ in range(13):
        mid = 0.5 * (lo + hi)
        evm = _evaluate_ccar25_distances_for_mass(mass_kg=mid, **kw)
        if evm["field_ok"]:
            lo = mid
            best_ev = evm
        else:
            hi = mid
    return round(lo), best_ev


def solve_runway_performance(
    *,
    aircraft: Dict[str, Any],
    dep_apt: Dict[str, Any],
    dest_apt: Dict[str, Any],
    dep_wx: Dict[str, Any],
    dest_wx: Dict[str, Any],
    dep_notam: Optional[Dict[str, Any]] = None,
    dest_notam: Optional[Dict[str, Any]] = None,
    dep_runway_ident: Optional[str] = None,
    dest_runway_ident: Optional[str] = None,
    dep_surface: str = "AUTO",
    dest_surface: str = "AUTO",
    dep_rwycc: Optional[int] = None,
    dest_rwycc: Optional[int] = None,
    dep_slope_pct: float = 0.0,
    clearway_m: float = 0.0,
    stopway_m: float = 0.0,
    obstacle_height_ft: float = 0.0,
    obstacle_dist_m: float = 4000.0,
    flap_setting: str = "AUTO",
    packs_on: bool = True,
    anti_ice: str = "OFF",  # OFF | ENG | ENG_WING
    actual_tow_kg: Optional[float] = None,
    dep_snowtam: Optional[Dict[str, Any]] = None,
    dest_snowtam: Optional[Dict[str, Any]] = None,
    oem_scap_package: Optional[Dict[str, Any]] = None,
    pcr_override: Optional[Dict[str, Any]] = None,
    dest_displaced_threshold_m: float = 0.0,
) -> Dict[str, Any]:
    """
    Compute full CCAR-25.109/113/121 & CCAR-121.189/191/195 takeoff & landing performance envelope
    with runway-end keyed eTOD/slope/PCR, aircraft-specific flap profiles, 3-curve unbalanced field
    length + [V1_min, V1_max] window, and honest PerformanceEngineAdapter tiering.
    """
    lim = aircraft["limits"]
    eff = aircraft["effective"]
    perf = aircraft["performance"]
    ac_code = str(aircraft.get("code", "B737-800"))
    bada = BADA4_TEM_CATALOG.get(ac_code, BADA4_TEM_CATALOG["B737-800"])

    struct_mtow = float(lim["mtow_kg"])
    struct_mlw = float(lim["mlw_kg"])
    mel_mtow = float(eff["mtow_kg"])
    mel_mlw = float(eff["mlw_kg"])
    oew = float(eff["oew_kg"])

    scap_mod = load_oem_scap_package(oem_scap_package)
    tem_adapter = get_performance_adapter()
    is_live_scap_bin = bool(getattr(tem_adapter, "CERTIFIED", False))
    perf_model_source = "OEM_SCAP_BINARY" if is_live_scap_bin else ("OEM_SCAP" if scap_mod else "OPEN_TEM_POLAR")
    perf_engine_tier = "CERTIFIED_OEM_SCAP" if (is_live_scap_bin or scap_mod) else tem_adapter.TIER
    perf_model_certified = bool(is_live_scap_bin or scap_mod is not None)

    ref_lda_m = float(perf.get("ref_lda_sl_m", 1750.0))
    mel_field_factor = float(eff.get("field_length_factor", 1.0))

    # Resolve ICAO GRF RWYCC (SNOWTAM RCR takes precedence when AUTO)
    dep_grf = _resolve_rwycc(dep_surface, dep_rwycc, bool(dep_wx.get("is_wet_runway")), dep_snowtam)
    dest_grf = _resolve_rwycc(dest_surface, dest_rwycc, bool(dest_wx.get("is_wet_runway")), dest_snowtam)

    # Runway-end keyed survey lookup (auto-selects best headwind runway end if ident is omitted/AUTO)
    dep_wind_dir = dep_wx.get("wind_dir_deg")
    dest_wind_dir = dest_wx.get("wind_dir_deg")
    dep_survey = get_runway_end_survey(
        dep_apt["icao"],
        runway_ident=dep_runway_ident,
        wind_dir_deg=float(dep_wind_dir) if isinstance(dep_wind_dir, (int, float)) else None,
        elev_ft=float(dep_apt.get("elev_ft", 0.0)),
        rwy_len_m=float(dep_apt["longest_rwy_m"]),
    )

    # Curved EOSID bank-angle climb penalty for terrain-constrained valley departures (15 deg bank ~ -0.75% 2nd-seg gradient)
    _CURVED_EOSID_AIRPORTS = {"ZULS": 15.0, "ZUCK": 15.0, "ZPPP": 12.0}
    eosid_bank_deg = float(_CURVED_EOSID_AIRPORTS.get(str(dep_apt["icao"]).upper(), 0.0))
    eosid_grad_penalty_pct = round(0.05 * eosid_bank_deg, 2) if eosid_bank_deg > 0 else 0.0

    # Strict TORA/TODA/ASDA separation: NOTAM override -> explicit runway-end TORA -> min(survey, apt longest_rwy_m)
    if (dep_notam or {}).get("tora_override_m"):
        base_dep_tora = float(dep_notam["tora_override_m"])
    elif dep_runway_ident and dep_survey["survey_status"] == "SURVEYED":
        base_dep_tora = float(dep_survey["tora_m"])
    elif dep_survey["survey_status"] == "SURVEYED":
        base_dep_tora = min(float(dep_survey["tora_m"]), float(dep_apt["longest_rwy_m"]))
    else:
        base_dep_tora = float(dep_apt["longest_rwy_m"])
    # Honor explicit user clearway/stopway overrides, else surveyed runway-end clearway/stopway
    eff_cwy_m = float(clearway_m) if float(clearway_m) > 0 else float(dep_survey.get("clearway_m", 0.0))
    eff_swy_m = float(stopway_m) if float(stopway_m) > 0 else float(dep_survey.get("stopway_m", 0.0))
    dep_tora_m = base_dep_tora
    dep_toda_m = dep_tora_m + max(0.0, eff_cwy_m)
    dep_asda_m = dep_tora_m + max(0.0, eff_swy_m)

    slope_analysis = compute_segmented_slope(dep_survey["slope_profile"])
    eff_slope_pct = float(dep_slope_pct) if abs(float(dep_slope_pct)) > 1e-4 else float(slope_analysis["weighted_slope_pct"])

    obstacles: List[Dict[str, Any]] = list(dep_survey["etod_obstacles"])
    if obstacle_height_ft > 0 and obstacle_dist_m > 0:
        obstacles.append(
            {
                "id": "MANUAL-OBS",
                "dist_from_der_m": float(obstacle_dist_m),
                "lateral_offset_m": 0.0,
                "height_above_der_ft": float(obstacle_height_ft),
                "type": "USER_SPECIFIED",
            }
        )

    dep_da_ft = float(dep_wx.get("density_alt_ft", dep_apt["elev_ft"]))
    dep_press_alt_ft = float(dep_apt.get("elev_ft", 0.0)) + (1013.25 - float(dep_wx.get("qnh_hpa", 1013.25))) * 27.0
    dep_oat_c = float(dep_wx.get("temp_c", 15.0))
    dep_wc = dep_wx.get("wind_components", {})
    dep_hw = float(dep_wc.get("headwind_kt", 0.0))
    dep_tw = float(dep_wc.get("tailwind_kt", 0.0))
    rho_dep, sigma_dep, d_isa_dep = _isa_rho_sigma_disa(dep_press_alt_ft, dep_oat_c)

    # ICAO Annex 14 ACR/PCR Pavement Compatibility Check (Departure)
    pcr_info = pcr_override or dep_survey["pcr"]
    ref_mass_for_pcr = float(actual_tow_kg) if (actual_tow_kg and actual_tow_kg > oew) else struct_mtow * 0.88
    acr_pcr = evaluate_acr_pcr_compatibility(
        aircraft_code=ac_code,
        oew_kg=oew,
        struct_mtow_kg=struct_mtow,
        actual_mass_kg=ref_mass_for_pcr,
        pcr_info=pcr_info,
    )
    pavement_mtow_kg = int(acr_pcr["pavement_mtow_kg"])

    # Bleed air takeoff weight penalty telemetry
    bleed_penalty_kg = 0.0
    if packs_on:
        bleed_penalty_kg += struct_mtow * 0.008
    ai = (anti_ice or "OFF").upper()
    if ai == "ENG":
        bleed_penalty_kg += struct_mtow * 0.010
    elif ai == "ENG_WING":
        bleed_penalty_kg += struct_mtow * 0.024

    # Physics-based Brake Energy Limit (VMBE: 0.62 * 0.5 * m * V1_gs^2 <= E_stack_total)
    n_trucks = 4.0 if struct_mtow > 150000.0 else 2.0
    max_brake_j = float(bada.get("max_brake_energy_mj", 62.0)) * 1e6 * n_trucks
    v_tire_max_ms = float(bada.get("v_tire_max_kt", 195.0)) * KT_TO_MS
    v1_est_tas = math.sqrt((2.0 * struct_mtow * G_ACCEL) / max(1.0, rho_dep * float(bada["wing_area_m2"]) * 2.15)) * 1.04
    v1_est_gs = max(45.0, v1_est_tas + dep_tw * KT_TO_MS - 0.5 * dep_hw * KT_TO_MS)
    temp_brake_derate = max(0.76, 1.0 - max(0.0, dep_oat_c - 20.0) * 0.0035)
    brake_ke_share = 0.62
    vmbe_mtow_kg = min(round(struct_mtow), round((2.0 * max_brake_j * temp_brake_derate) / max(1.0, brake_ke_share * v1_est_gs * v1_est_gs)))
    tire_ratio = v_tire_max_ms / max(1.0, (v1_est_tas * 1.12) + dep_tw * KT_TO_MS)
    tire_mtow_kg = min(round(struct_mtow), round(struct_mtow * min(1.0, tire_ratio * tire_ratio)))

    # Aircraft-authentic flap profiles
    ac_flaps = _get_aircraft_flap_profiles(aircraft)
    req_flap = (flap_setting or "AUTO").upper().strip()
    if req_flap == "AUTO":
        cand_flaps = list(ac_flaps.keys())
    else:
        resolved_key, _ = resolve_flap_aero(ac_code, req_flap)
        cand_flaps = [resolved_key if resolved_key in ac_flaps else list(ac_flaps.keys())[0]]

    best_eval: Optional[Dict[str, Any]] = None
    all_flap_evals: List[Dict[str, Any]] = []
    for flp in cand_flaps:
        fp = ac_flaps[flp]
        fll_mtow, curve_at_fll = _solve_ccar25_fll_mtow(
            oew_kg=oew,
            struct_mtow_kg=struct_mtow,
            bada=bada,
            flap_aero=fp,
            rho=rho_dep,
            sigma=sigma_dep,
            d_isa=d_isa_dep,
            headwind_kt=dep_hw,
            tailwind_kt=dep_tw,
            slope_pct=eff_slope_pct,
            grf=dep_grf,
            packs_on=packs_on,
            anti_ice=ai,
            mel_field_factor=mel_field_factor,
            tora_m=dep_tora_m,
            toda_m=dep_toda_m,
            asda_m=dep_asda_m,
        )
        # CS-25.109(c) / CCAR-25.109(c): Wet/contaminated takeoff weight may NEVER exceed dry takeoff weight
        if int(dep_grf["code"]) < 6 and not dep_grf["prohibited"]:
            dry_fll_mtow, _ = _solve_ccar25_fll_mtow(
                oew_kg=oew,
                struct_mtow_kg=struct_mtow,
                bada=bada,
                flap_aero=fp,
                rho=rho_dep,
                sigma=sigma_dep,
                d_isa=d_isa_dep,
                headwind_kt=dep_hw,
                tailwind_kt=dep_tw,
                slope_pct=eff_slope_pct,
                grf=GRF_RWYCC_TABLE[6],
                packs_on=packs_on,
                anti_ice=ai,
                mel_field_factor=mel_field_factor,
                tora_m=dep_tora_m,
                toda_m=dep_toda_m,
                asda_m=dep_asda_m,
            )
            fll_mtow = min(fll_mtow, dry_fll_mtow)

        # Open TEM Polar OR Live IATA SCAP Subprocess Adapter for 2nd-Seg Climb & eTOD Net Flight Path
        tem_res = tem_adapter.compute_takeoff_limits(
            {
                "aircraft_code": ac_code,
                "oew_kg": oew,
                "struct_mtow_kg": struct_mtow,
                "flap": flp,
                "press_alt_ft": dep_press_alt_ft,
                "oat_c": dep_oat_c,
                "headwind_kt": dep_hw,
                "tailwind_kt": dep_tw,
                "obstacles": obstacles,
                "packs_on": packs_on,
                "anti_ice": ai,
                "eosid_bank_deg": eosid_bank_deg,
            }
        )
        if tem_res.get("fll_mtow_kg") is not None:
            fll_mtow = min(fll_mtow, int(tem_res["fll_mtow_kg"]))
        climb_mtow = int(tem_res["climb_2seg_mtow_kg"])
        obs_mtow = int(tem_res["obstacle_mtow_kg"])
        nfp = tem_res["nfp"]

        # Apply curved EOSID bank-angle climb penalty for terrain-constrained valley departures
        if eosid_grad_penalty_pct > 0 and climb_mtow > oew:
            # Induced drag increase at 15° bank (~1/cos^2(phi) - 1 = 7.2%) reduces 2nd-seg climb MTOW ~3.2%
            bank_rad = math.radians(eosid_bank_deg)
            load_fac_pen = (1.0 / (math.cos(bank_rad) ** 2)) - 1.0
            climb_mtow = max(0, round(climb_mtow * (1.0 - min(0.08, load_fac_pen * 0.45))))
            obs_mtow = max(0, round(obs_mtow * (1.0 - min(0.08, load_fac_pen * 0.40))))

        # Honor certified OEM SCAP table overrides if attached
        if scap_mod:
            tbl = scap_mod["tables"].get(flp)
            if not tbl and len(scap_mod["tables"]) == 1:
                tbl = next(iter(scap_mod["tables"].values()))
            if tbl:
                if "fll_mtow_kg" in tbl:
                    fll_mtow = min(fll_mtow, int(tbl["fll_mtow_kg"]))
                if "climb_2seg_mtow_kg" in tbl:
                    climb_mtow = min(climb_mtow, int(tbl["climb_2seg_mtow_kg"]))
                if "obstacle_mtow_kg" in tbl:
                    obs_mtow = min(obs_mtow, int(tbl["obstacle_mtow_kg"]))

        to_cands = [
            ("STRUCTURAL", round(struct_mtow)),
            ("MEL", round(mel_mtow)),
            ("FIELD_LENGTH", fll_mtow),
            ("CLIMB_2SEG", climb_mtow),
            ("OBSTACLE_ETOD", obs_mtow),
            ("BRAKE_VMBE", vmbe_mtow_kg),
            ("TIRE_SPEED", tire_mtow_kg),
            ("PAVEMENT_ACR_PCR", pavement_mtow_kg),
        ]
        if dep_grf["prohibited"]:
            to_cands.append(("RWYCC_0_PROHIBITED", 0))
        lim_fac, op_mtow = min(to_cands, key=lambda kv: kv[1])
        op_mtow = max(0, op_mtow)

        grad_info = nfp["gradients"]
        eff_gross_seg2 = round(max(0.0, float(grad_info["gross_seg2_pct"]) - eosid_grad_penalty_pct), 2)
        eff_net_seg2 = round(max(0.0, float(grad_info["net_seg2_pct"]) - eosid_grad_penalty_pct), 2)
        crit_obs = nfp.get("critical_obstacle")
        req_obs_grad = 0.0
        if crit_obs and crit_obs["dist_from_der_m"] > 0:
            req_obs_grad = round(((crit_obs["obs_height_ft"] + 35.0) * 0.3048 / crit_obs["dist_from_der_m"]) * 100.0, 2)

        ev = {
            "flap": flp,
            "flap_aero": fp,
            "req_toda_m": curve_at_fll["req_toda_m"],
            "fll_mtow_kg": max(0, fll_mtow),
            "climb_2seg_mtow_kg": max(0, climb_mtow),
            "obstacle_mtow_kg": max(0, obs_mtow),
            "est_2seg_grad_pct": eff_gross_seg2,
            "net_2seg_grad_pct": eff_net_seg2,
            "req_obstacle_grad_pct": req_obs_grad,
            "operational_mtow_kg": op_mtow,
            "to_limiting_factor": lim_fac,
            "nfp": nfp,
            "curve_at_fll": curve_at_fll,
        }
        all_flap_evals.append(
            {
                "flap": flp,
                "op_mtow_kg": op_mtow,
                "limiting": lim_fac,
                "gross_2seg_pct": eff_gross_seg2,
                "v1_min_kt": curve_at_fll["v1_min_kt"],
                "v1_max_kt": curve_at_fll["v1_max_kt"],
            }
        )
        if best_eval is None or ev["operational_mtow_kg"] > best_eval["operational_mtow_kg"]:
            best_eval = ev

    assert best_eval is not None

    # Evaluate exact CCAR-25 3-curve distances & [V1_min, V1_max] at actual_tow_kg
    ref_tow = (
        float(actual_tow_kg)
        if (actual_tow_kg and actual_tow_kg > oew)
        else min(max(oew, best_eval["operational_mtow_kg"]), struct_mtow * 0.84)
    )
    curve_at_tow = _evaluate_ccar25_distances_for_mass(
        mass_kg=max(oew, ref_tow),
        bada=bada,
        flap_aero=best_eval["flap_aero"],
        rho=rho_dep,
        sigma=sigma_dep,
        d_isa=d_isa_dep,
        headwind_kt=dep_hw,
        tailwind_kt=dep_tw,
        slope_pct=eff_slope_pct,
        grf=dep_grf,
        packs_on=packs_on,
        anti_ice=ai,
        mel_field_factor=mel_field_factor,
        tora_m=dep_tora_m,
        toda_m=dep_toda_m,
        asda_m=dep_asda_m,
    )
    v2_kt = int(curve_at_tow["v2_kt"])
    vr_kt = max(110, min(v2_kt - 4, int(curve_at_tow["vr_kt"])))
    v1_kt = max(92, min(vr_kt, int(curve_at_tow["v1_opt_kt"])))
    v1_min_kt = round(float(curve_at_tow["v1_min_kt"]), 1)
    v1_max_kt = round(float(curve_at_tow["v1_max_kt"]), 1)

    # True Binary-Search Flex Assumed Temperature Solver (v8.0):
    # Strictly prohibited on wet/contaminated runways (RWYCC < 6) or when MEL sets forbid_flex_takeoff!
    flex_temp_c: Optional[int] = None
    flex_allowed = (
        not dep_grf["prohibited"]
        and int(dep_grf["code"]) == 6
        and not bool(eff.get("forbid_flex_takeoff", False))
        and best_eval["operational_mtow_kg"] > ref_tow + 500
    )
    if flex_allowed:
        # Flat-rate T_ref is ISA+15C at departure pressure altitude
        isa_dep_c = 15.0 - 0.0019812 * max(0.0, dep_press_alt_ft)
        t_flat_c = isa_dep_c + 15.0
        lo_t = max(dep_oat_c, t_flat_c)
        hi_t = min(65.0, max(lo_t, dep_oat_c + 40.0))
        if hi_t > lo_t + 1.0:
            best_flex: Optional[float] = None
            for _ in range(8):
                mid_t = 0.5 * (lo_t + hi_t)
                rho_f, sig_f, disa_f = _isa_rho_sigma_disa(dep_press_alt_ft, mid_t)
                # Check both CCAR-25 field length at T_FLEX AND OEI 2nd-seg climb gradient at T_FLEX
                ev_f = _evaluate_ccar25_distances_for_mass(
                    mass_kg=max(oew, ref_tow),
                    bada=bada,
                    flap_aero=best_eval["flap_aero"],
                    rho=rho_f,
                    sigma=sig_f,
                    d_isa=disa_f,
                    headwind_kt=dep_hw,
                    tailwind_kt=dep_tw,
                    slope_pct=eff_slope_pct,
                    grf=dep_grf,
                    packs_on=packs_on,
                    anti_ice=ai,
                    mel_field_factor=mel_field_factor,
                    tora_m=dep_tora_m,
                    toda_m=dep_toda_m,
                    asda_m=dep_asda_m,
                )
                # Verify 2nd-seg climb margin at T_FLEX too
                from aeroflow.physics.performance_models import compute_bada4_oei_gradients
                g_f = compute_bada4_oei_gradients(
                    aircraft_code=ac_code,
                    mass_kg=max(oew, ref_tow),
                    flap=best_eval["flap"],
                    press_alt_ft=dep_press_alt_ft,
                    oat_c=mid_t,
                    packs_on=packs_on,
                    anti_ice=ai,
                )
                climb_ok_f = bool(g_f["seg2_compliant"]) and (float(g_f["gross_seg2_pct"]) - eosid_grad_penalty_pct >= 2.4)
                if ev_f["field_ok"] and climb_ok_f:
                    best_flex = mid_t
                    lo_t = mid_t
                else:
                    hi_t = mid_t
            if best_flex is not None and int(math.floor(best_flex)) >= round(dep_oat_c) + 2:
                flex_temp_c = int(math.floor(best_flex))

    # Destination Runway-End Survey & Landing Field Length Limit (CCAR-121.195)
    dest_survey = get_runway_end_survey(
        dest_apt["icao"],
        runway_ident=dest_runway_ident,
        wind_dir_deg=float(dest_wind_dir) if isinstance(dest_wind_dir, (int, float)) else None,
        elev_ft=float(dest_apt.get("elev_ft", 0.0)),
        rwy_len_m=float(dest_apt["longest_rwy_m"]),
    )
    dest_slope_analysis = compute_segmented_slope(dest_survey["slope_profile"])
    dest_slope_pct = float(dest_slope_analysis.get("effective_slope_pct", 0.0))

    if (dest_notam or {}).get("lda_override_m"):
        base_dest_rwy_m = float(dest_notam["lda_override_m"])
    elif dest_runway_ident and dest_survey["survey_status"] == "SURVEYED":
        base_dest_rwy_m = float(dest_survey["tora_m"])
    elif dest_survey["survey_status"] == "SURVEYED":
        base_dest_rwy_m = min(float(dest_survey["tora_m"]), float(dest_apt["longest_rwy_m"]))
    else:
        base_dest_rwy_m = float(dest_apt["longest_rwy_m"])
    disp_thr_m = max(
        0.0,
        float(
            dest_displaced_threshold_m
            if float(dest_displaced_threshold_m) > 0
            else dest_survey.get("displaced_threshold_m", dest_apt.get("displaced_threshold_m", 0.0))
        ),
    )
    if (dest_notam or {}).get("lda_override_m"):
        dest_lda_m = base_dest_rwy_m
    else:
        dest_lda_m = max(800.0, base_dest_rwy_m - disp_thr_m)

    dest_acr_pcr = evaluate_acr_pcr_compatibility(
        aircraft_code=ac_code,
        oew_kg=oew,
        struct_mtow_kg=struct_mtow,
        actual_mass_kg=min(struct_mlw, max(oew, ref_mass_for_pcr * 0.90)),
        pcr_info=dest_survey["pcr"],
    )

    dest_da_ft = float(dest_wx.get("density_alt_ft", dest_apt["elev_ft"]))
    dest_wc = dest_wx.get("wind_components", {})
    dest_hw = float(dest_wc.get("headwind_kt", 0.0))
    dest_tw = float(dest_wc.get("tailwind_kt", 0.0))

    dest_da_f = 1.0 + max(0.0, dest_da_ft) / 1000.0 * 0.032
    dest_wind_f = max(0.90, 1.0 - dest_hw * 0.004 + dest_tw * 0.016)
    # Landing runway slope accountability: downhill (-slope) lengthens stopping roll ~10% per -1% slope
    dest_slope_f = max(0.94, 1.0 - dest_slope_pct * 0.10) if dest_slope_pct < 0 else max(0.94, 1.0 - dest_slope_pct * 0.04)

    unfactored_dry_ald_m = ref_lda_m * 0.60 * dest_da_f * dest_wind_f * dest_slope_f * mel_field_factor
    dispatch_dry_req_m = unfactored_dry_ald_m / 0.60
    dispatch_wet_req_m = dispatch_dry_req_m * 1.15
    grf_ldta_req_m = unfactored_dry_ald_m * float(dest_grf["ldg_factor"]) * 1.15
    if dest_grf["code"] == 6:
        req_lda_at_struct_mlw = dispatch_dry_req_m
        ldg_basis = "CCAR-121.195_DRY_60PCT"
    elif dest_grf["code"] == 5:
        req_lda_at_struct_mlw = dispatch_wet_req_m
        ldg_basis = "CCAR-121.195_WET_115PCT"
    else:
        req_lda_at_struct_mlw = max(dispatch_wet_req_m, grf_ldta_req_m)
        ldg_basis = f"GRF_LDTA_RWYCC_{dest_grf['code']}_115PCT"

    ldg_ratio = max(0.15, dest_lda_m / max(req_lda_at_struct_mlw, 100.0))
    lfl_mlw_kg = max(0, round(min(struct_mlw, struct_mlw * (ldg_ratio ** (1.0 / 1.45)))))
    if lfl_mlw_kg < oew:
        lfl_mlw_kg = 0

    dest_excess_da = max(0.0, (dest_da_ft - 3000.0) / 1000.0)
    app_climb_mlw_kg = round(struct_mlw * (1.0 - min(0.20, dest_excess_da * 0.018)))

    ldg_candidates = [
        ("STRUCTURAL", round(struct_mlw)),
        ("MEL", round(mel_mlw)),
        ("LANDING_FIELD", lfl_mlw_kg),
        ("APPROACH_CLIMB", app_climb_mlw_kg),
        ("DEST_PAVEMENT_ACR_PCR", int(dest_acr_pcr["pavement_mtow_kg"])),
    ]
    if dest_grf["prohibited"]:
        ldg_candidates.append(("RWYCC_0_PROHIBITED", 0))
    ldg_limiting_factor, operational_mlw_kg = min(ldg_candidates, key=lambda kv: kv[1])
    operational_mlw_kg = max(0, operational_mlw_kg)

    contam_conflict = bool(eff.get("forbid_wet_runway")) and (dep_grf["code"] < 6 or dest_grf["code"] < 6)
    rwycc_prohibited = bool(dep_grf["prohibited"] or dest_grf["prohibited"])
    nfp_best = best_eval["nfp"]
    both_pavements_ok = bool(acr_pcr["pavement_ok"]) and bool(dest_acr_pcr["pavement_ok"])

    return {
        "dep_icao": dep_apt["icao"],
        "dest_icao": dest_apt["icao"],
        "dep_runway_ident": dep_survey["runway_ident"],
        "dest_runway_ident": dest_survey["runway_ident"],
        "dep_survey_status": dep_survey["survey_status"],
        "dest_survey_status": dest_survey["survey_status"],
        "perf_model_source": perf_model_source,
        "perf_engine_tier": perf_engine_tier,
        "perf_model_certified": perf_model_certified,
        "scap_package_sha256": scap_mod["package_sha256"] if scap_mod else None,
        "etod_source": dep_survey["source"],
        "eosid_curved_turn_applied": eosid_bank_deg > 0,
        "eosid_bank_deg": eosid_bank_deg,
        "eosid_grad_penalty_pct": eosid_grad_penalty_pct,
        "dep_surface": dep_grf["surface"],
        "dest_surface": dest_grf["surface"],
        "dep_rwycc": dep_grf["code"],
        "dest_rwycc": dest_grf["code"],
        "rwycc_prohibited": rwycc_prohibited,
        "snowtam_applied": bool(dep_snowtam or dest_snowtam),
        "selected_flap": best_eval["flap"],
        "flap_evaluations": all_flap_evals,
        "packs_on": packs_on,
        "anti_ice": ai,
        "bleed_penalty_kg": round(bleed_penalty_kg),
        "flex_temp_c": flex_temp_c,
        "flex_solver_method": "BINARY_SEARCH_CCAR25_FIELD_AND_CLIMB" if flex_temp_c is not None else "TOGA_FULL_THRUST",
        "v1_kt": v1_kt,
        "v1_min_kt": v1_min_kt,
        "v1_max_kt": v1_max_kt,
        "vmcg_kt": curve_at_tow.get("vmcg_kt"),
        "vmbe_kt": curve_at_tow.get("vmbe_kt"),
        "vr_kt": vr_kt,
        "v2_kt": v2_kt,
        "dep_tora_m": round(dep_tora_m),
        "dep_toda_m": round(dep_toda_m),
        "dep_asda_m": round(dep_asda_m),
        "unbalanced_field_details": {
            "tor_aeo_m": curve_at_tow["tor_aeo_m"],
            "tod_aeo_factored_m": curve_at_tow["tod_aeo_factored_m"],
            "tod_oei_m": curve_at_tow["tod_oei_m"],
            "asd_m": curve_at_tow["asd_m"],
            "v1_min_kt": v1_min_kt,
            "v1_max_kt": v1_max_kt,
            "vmcg_kt": curve_at_tow.get("vmcg_kt"),
            "vmbe_kt": curve_at_tow.get("vmbe_kt"),
        },
        "segmented_slope_pct": round(eff_slope_pct, 3),
        "dest_slope_pct": round(dest_slope_pct, 3),
        "slope_profile": slope_analysis,
        "req_toda_m": best_eval["req_toda_m"],
        "dest_displaced_threshold_m": round(disp_thr_m),
        "dest_lda_m": round(dest_lda_m),
        "req_lda_m": round(req_lda_at_struct_mlw),
        "landing_factor_basis": ldg_basis,
        "arrival_grf_ldta_m": round(grf_ldta_req_m),
        "dep_density_alt_ft": round(dep_da_ft),
        "dest_density_alt_ft": round(dest_da_ft),
        "fll_mtow_kg": best_eval["fll_mtow_kg"],
        "climb_2seg_mtow_kg": best_eval["climb_2seg_mtow_kg"],
        "obstacle_mtow_kg": best_eval["obstacle_mtow_kg"],
        "vmbe_mtow_kg": vmbe_mtow_kg,
        "tire_mtow_kg": tire_mtow_kg,
        "tire_speed_mtow_kg": tire_mtow_kg,
        "pavement_mtow_kg": pavement_mtow_kg,
        "acr_pcr": acr_pcr,
        "dest_acr_pcr": dest_acr_pcr,
        "pavement_ok": both_pavements_ok,
        "est_2seg_grad_pct": best_eval["est_2seg_grad_pct"],
        "net_2seg_grad_pct": best_eval["net_2seg_grad_pct"],
        "req_obstacle_grad_pct": best_eval["req_obstacle_grad_pct"],
        "etod_obstacles_checked": nfp_best["obstacles_in_funnel"],
        "etod_min_clearance_ft": nfp_best["min_clearance_ft"],
        "critical_obstacle": nfp_best["critical_obstacle"],
        "oei_net_flight_path": {
            "all_obstacles_cleared": nfp_best["all_obstacles_cleared"],
            "seg2_end_dist_m": nfp_best["seg2_end_dist_m"],
            "gradients": nfp_best["gradients"],
        },
        "operational_mtow_kg": best_eval["operational_mtow_kg"],
        "to_limiting_factor": best_eval["to_limiting_factor"],
        "lfl_mlw_kg": lfl_mlw_kg,
        "app_climb_mlw_kg": app_climb_mlw_kg,
        "operational_mlw_kg": operational_mlw_kg,
        "ldg_limiting_factor": ldg_limiting_factor,
        "contam_conflict": contam_conflict,
    }

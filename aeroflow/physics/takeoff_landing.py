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

from aeroflow.physics.atmosphere import pressure_altitude_ft
from aeroflow.physics.performance_models import (
    BADA4_TEM_CATALOG,
    compute_bada4_oei_gradients,
    compute_engine_takeoff_thrust_n,
    compute_segmented_slope,
    evaluate_acr_pcr_compatibility,
    evaluate_etod_net_flight_path,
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

# Contaminant bulk densities (kg/m^3) per CS-25 AMC 25.1591
_CONTAM_DENSITY_KGM3: Dict[str, float] = {
    "STANDING WATER": 1000.0,
    "STANDING_WATER": 1000.0,
    "WATER": 1000.0,
    "SLUSH": 850.0,
    "WET SNOW": 500.0,
    "WET_SNOW": 500.0,
    "DRY SNOW": 200.0,
    "DRY_SNOW": 200.0,
}

G_ACCEL = 9.80665
KT_TO_MS = 0.514444
BRAKE_KE_SHARE = 0.62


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


def _extract_contaminant_depth_and_density(
    grf: Dict[str, Any],
    snowtam_rcr: Optional[Dict[str, Any]] = None,
) -> Tuple[float, float]:
    """Return (depth_mm, density_kg_m3) for CS-25 AMC 25.1591 displacement/impingement drag."""
    depth_mm = 0.0
    density = 0.0
    if snowtam_rcr:
        raw_depth = snowtam_rcr.get("max_depth_mm") or snowtam_rcr.get("depth_mm")
        if raw_depth is None and isinstance(snowtam_rcr.get("thirds"), list):
            depths = [float(t.get("depth_mm", 0.0) or 0.0) for t in snowtam_rcr["thirds"] if isinstance(t, dict)]
            raw_depth = max(depths) if depths else 0.0
        depth_mm = max(0.0, float(raw_depth or 0.0))
        ctype = str(snowtam_rcr.get("contaminant") or snowtam_rcr.get("surface_type") or "").upper()
        for key, rho_c in _CONTAM_DENSITY_KGM3.items():
            if key in ctype:
                density = rho_c
                break
        if depth_mm > 0.0 and density <= 0.0:
            density = 850.0 if int(grf.get("code", 6)) <= 2 else 450.0
    elif int(grf.get("code", 6)) == 2:
        # Standing water selected manually without SNOWTAM -> conservative 5 mm standing water
        depth_mm = 5.0
        density = 1000.0
    return depth_mm, density


def _compute_runway_wind_components(
    wx: Dict[str, Any],
    runway_heading_true_deg: Optional[float],
) -> Tuple[float, float, float, float]:
    """
    Recompute headwind, tailwind, steady crosswind, and peak (gust) crosswind (kt)
    for the ACTUAL selected runway heading; handles VRB variable winds conservatively
    and falls back cleanly to precomputed `wx["wind_components"]`.
    """
    wdir = wx.get("wind_dir_deg")
    wspd = wx.get("wind_kt")
    gust = wx.get("wind_gust_kt")
    if wx.get("wind_variable") and isinstance(wspd, (int, float)) and float(wspd) >= 0.0:
        spd = float(wspd)
        pk = float(gust) if isinstance(gust, (int, float)) and float(gust) > spd else spd
        return 0.0, round(spd, 1), round(spd, 1), round(pk, 1)
    if (
        runway_heading_true_deg is not None
        and float(runway_heading_true_deg) > 0.0
        and isinstance(wdir, (int, float))
        and isinstance(wspd, (int, float))
        and float(wspd) >= 0.0
    ):
        rad = math.radians(float(wdir) - float(runway_heading_true_deg))
        comp = float(wspd) * math.cos(rad)
        hw = max(0.0, comp)
        tw = max(0.0, -comp)
        xw = abs(float(wspd) * math.sin(rad))
        eff_gust = float(gust) if isinstance(gust, (int, float)) and float(gust) > float(wspd) else float(wspd)
        peak_xw = abs(eff_gust * math.sin(rad))
        return round(hw, 1), round(tw, 1), round(xw, 1), round(peak_xw, 1)
    wc = wx.get("wind_components") or {}
    xw_fb = float(wc.get("crosswind_kt", 0.0))
    return (
        float(wc.get("headwind_kt", 0.0)),
        float(wc.get("tailwind_kt", 0.0)),
        xw_fb,
        float(wc.get("peak_crosswind_kt", xw_fb)),
    )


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
    a_sound_ms: float,
    wing_s: float,
    cd_roll: float,
    cl_roll: float,
    n_eng_op: int,
    bada: Dict[str, Any],
    sigma: float,
    d_isa: float,
    packs_on: bool,
    anti_ice: str,
    thrust_d_isa: Optional[float],
    roll_mu: float,
    slope_frac: float,
    contam_depth_mm: float = 0.0,
    contam_density_kgm3: float = 0.0,
    v_hydro_ms: float = 999.0,
    steps: int = 12,
) -> float:
    """Integrate ground-roll distance (m) with unified thrust lapse and CS-25 AMC 25.1591 contaminant drag."""
    if v_end_gs <= v_start_gs:
        return 0.0
    w_n = mass_kg * G_ACCEL
    dv = (v_end_gs - v_start_gs) / steps
    n_tires = float(bada.get("n_main_tires", 4))
    tire_w = float(bada.get("tire_width_m", 0.41))
    d_m = max(0.0, float(contam_depth_mm)) / 1000.0
    dist = 0.0
    for i in range(steps):
        v_g = v_start_gs + (i + 0.5) * dv
        v_a = max(0.0, v_g + headwind_ms)
        mach_local = v_a / max(280.0, a_sound_ms)
        t_per_eng = compute_engine_takeoff_thrust_n(
            bada,
            sigma=sigma,
            d_isa=d_isa,
            mach=mach_local,
            packs_on=packs_on,
            anti_ice=anti_ice,
            thrust_d_isa=thrust_d_isa,
        )
        t_n = n_eng_op * t_per_eng
        q = 0.5 * rho * v_a * v_a
        drag_n = q * wing_s * cd_roll
        lift_n = min(w_n * 0.92, q * wing_s * cl_roll)
        fric_n = roll_mu * max(0.0, w_n - lift_n)
        # CS-25 AMC 25.1591 displacement + airframe spray impingement drag (peaks near hydroplaning Vp)
        contam_drag_n = 0.0
        if d_m > 0.001 and contam_density_kgm3 > 0.0:
            v_eff = min(v_g, v_hydro_ms * 1.05)
            # C_D_disp ~ 0.75 * frontal wetted tire width + 0.45 impingement factor
            contam_drag_n = 0.5 * contam_density_kgm3 * (1.20 * n_tires * tire_w * d_m) * (v_eff * v_eff)
        slope_n = w_n * slope_frac
        net_f = t_n - drag_n - fric_n - contam_drag_n - slope_n
        if net_f <= w_n * 0.010:  # Unable to accelerate safely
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
    is_wet_or_contam: bool,
    v_hydro_ms: float,
    slope_frac: float,
    reverse_thrust_n: float,
    contam_depth_mm: float = 0.0,
    contam_density_kgm3: float = 0.0,
    n_tires: float = 4.0,
    tire_w: float = 0.41,
    steps: int = 12,
) -> float:
    """Integrate rejected-takeoff deceleration distance (m) with speed-dependent wet friction & hydroplaning."""
    if v1_gs <= 0.5:
        return 0.0
    w_n = mass_kg * G_ACCEL
    dv = v1_gs / steps
    d_m = max(0.0, float(contam_depth_mm)) / 1000.0
    dist = 0.0
    for i in range(steps):
        v_g = (i + 0.5) * dv
        v_a = max(0.0, v_g + headwind_ms)
        q = 0.5 * rho * v_a * v_a
        drag_n = q * wing_s * cd_brake
        lift_n = min(w_n * 0.35, max(0.0, q * wing_s * cl_spoiler))
        # Wet/contaminated wheel braking friction drops with groundspeed (ESDU / CS-25.109(c))
        if is_wet_or_contam:
            speed_ratio = min(1.2, v_g / max(45.0, v_hydro_ms))
            mu_eff = mu_brake * max(0.45, 1.0 - 0.38 * speed_ratio)
            if d_m >= 0.003 and v_g >= v_hydro_ms:
                # Dynamic aquaplaning sharply degrades tire braking effectiveness
                mu_eff = min(mu_eff, 0.05)
        else:
            mu_eff = mu_brake
        brake_n = mu_eff * max(0.0, w_n - lift_n)
        contam_drag_n = 0.0
        if d_m > 0.001 and contam_density_kgm3 > 0.0:
            v_eff = min(v_g, v_hydro_ms * 1.05)
            contam_drag_n = 0.5 * contam_density_kgm3 * (0.90 * n_tires * tire_w * d_m) * (v_eff * v_eff)
        # Reverse thrust active above ~60 kt GS on wet/contaminated runway
        rev_n = reverse_thrust_n if v_g > 30.0 else reverse_thrust_n * 0.35
        slope_n = w_n * slope_frac  # Uphill helps stopping
        decel = (brake_n + drag_n + contam_drag_n + rev_n + slope_n) / mass_kg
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
    oat_c: float,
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
    thrust_d_isa: Optional[float] = None,
    contam_depth_mm: float = 0.0,
    contam_density_kgm3: float = 0.0,
) -> Dict[str, Any]:
    """
    Evaluate full CCAR-25.109 / 25.113 takeoff distance & speed constraints at candidate `mass_kg`:
    - V_LOF groundspeed <= V_TIRE_MAX
    - AEO TOR <= TORA and 1.15 * TOD_AEO(35 ft) <= TODA (35 ft screen even on wet runways!)
    - 40-point sweep of V1 in [V_MCG(h,T), min(V_R, V_MBE)] requiring simultaneously:
        * OEI TOR(V1) <= TORA (with 1.0 s V_EF -> V1 segment)
        * OEI TOD(V1) <= TODA (35 ft dry / 15 ft wet screen height)
        * max(ASD_OEI(V1), ASD_AEO(V1)) <= ASDA
    """
    wing_s = float(bada["wing_area_m2"])
    n_eng = int(bada.get("n_engines", 2))
    w_n = mass_kg * G_ACCEL
    a_sound_ms = math.sqrt(1.4 * 287.058 * max(180.0, float(oat_c) + 273.15))

    # Reference static per-engine thrust (used for V_MCG scaling & reverse thrust credit)
    t_sl = compute_engine_takeoff_thrust_n(
        bada,
        sigma=sigma,
        d_isa=d_isa,
        mach=0.0,
        packs_on=packs_on,
        anti_ice=anti_ice,
        thrust_d_isa=thrust_d_isa,
    )
    t_sl_ratio = t_sl / max(1.0, float(bada["thrust_sl_per_eng_n"]))

    # Characteristic speeds (TAS m/s -> IAS kt) at REAL ambient density rho/sigma
    cl_max = float(flap_aero["cl_max"])
    v2_over_vs = float(flap_aero.get("v2_over_vs", 1.18))
    v_s1g_tas = math.sqrt((2.0 * w_n) / max(1.0, rho * wing_s * cl_max))
    v2_tas = v_s1g_tas * v2_over_vs
    vr_tas = v_s1g_tas * max(1.08, v2_over_vs - 0.05)
    vlof_tas = vr_tas * 1.04

    # Dynamic V_MCG(h, T, Flex): scales with asymmetric takeoff thrust ratio
    base_vmcg = 104.0 if wing_s < 200.0 else 112.0
    vmcg_ias_kt = max(90.0, min(124.0, base_vmcg * (max(0.45, t_sl_ratio) ** 0.45)))
    sqrt_sig = math.sqrt(max(0.25, sigma))
    # CCAR-25.107(e)(1): V_R may not be less than V_1 (>= V_MCG)
    vr_ias_kt = max((vr_tas * sqrt_sig) / KT_TO_MS, vmcg_ias_kt)
    v2_ias_kt = max((v2_tas * sqrt_sig) / KT_TO_MS, vr_ias_kt + 5.0)
    vr_tas = (vr_ias_kt * KT_TO_MS) / sqrt_sig
    vlof_tas = vr_tas * 1.04

    # CCAR-25.105 wind accountability: 50% of headwind, 150% of tailwind
    eff_hw_ms = (0.50 * max(0.0, headwind_kt) - 1.50 * max(0.0, tailwind_kt)) * KT_TO_MS
    vlof_gs = max(20.0, vlof_tas - eff_hw_ms)

    # V_TIRE maximum tire groundspeed limit (enforced directly inside mass solver)
    v_tire_max_ms = float(bada.get("v_tire_max_kt", 195.0)) * KT_TO_MS
    tire_speed_ok = vlof_gs <= v_tire_max_ms

    # Dynamic Hydroplaning speed Vp = 9.0 * sqrt(p_psi) (ICAO Doc 9981 / NASA Horne formula)
    tire_psi = float(bada.get("tire_pressure_psi", 200.0))
    v_hydro_kt = 9.0 * math.sqrt(max(80.0, tire_psi))
    v_hydro_ms = v_hydro_kt * KT_TO_MS

    # P0-02 FIX: `max_brake_energy_mj` is ALREADY total aircraft certified RTO brake-stack energy (MJ)!
    # Never multiply by n_trucks (which falsely inflated VMBE by 2x-4x).
    max_brake_j = float(bada.get("max_brake_energy_mj", 220.0)) * 1e6
    temp_brake_derate = max(0.76, 1.0 - max(0.0, float(oat_c) - 20.0) * 0.0035)
    v_mbe_gs_ms = math.sqrt((2.0 * max_brake_j * temp_brake_derate) / max(1.0, BRAKE_KE_SHARE * mass_kg))
    v_mbe_tas_ms = max(30.0, v_mbe_gs_ms + eff_hw_ms)
    v_mbe_ias_kt = (v_mbe_tas_ms * sqrt_sig) / KT_TO_MS

    slope_frac = float(slope_pct) / 100.0
    roll_mu = float(grf["roll_mu"])
    mu_brake = float(grf["mu_brake"])
    is_wet_or_contam = int(grf["code"]) <= 5
    # CCAR-25.113: AEO 1.15 * TOD ALWAYS uses 35 ft (10.668 m); OEI wet uses 15 ft (4.572 m)
    aeo_screen_h_m = 10.668
    oei_screen_h_m = 4.572 if is_wet_or_contam else 10.668

    cd_roll = float(bada["cd0_clean"]) + float(flap_aero["dcd"]) + float(bada["dcd_gear"]) + 0.012
    cd_brake = cd_roll + 0.055  # Ground spoilers deployed
    cl_roll = 0.25 * cl_max
    cl_spoiler = 0.05 * cl_max
    n_tires = float(bada.get("n_main_tires", 4))
    tire_w = float(bada.get("tire_width_m", 0.41))

    # 1. AEO Ground Roll & Factored Takeoff Distance (1.15 * TOD_AEO to 35 ft)
    aeo_roll_m = _integrate_ground_roll(
        mass_kg=mass_kg, v_start_gs=0.0, v_end_gs=vlof_gs, headwind_ms=eff_hw_ms,
        rho=rho, a_sound_ms=a_sound_ms, wing_s=wing_s, cd_roll=cd_roll, cl_roll=cl_roll,
        n_eng_op=n_eng, bada=bada, sigma=sigma, d_isa=d_isa, packs_on=packs_on,
        anti_ice=anti_ice, thrust_d_isa=thrust_d_isa, roll_mu=roll_mu, slope_frac=slope_frac,
        contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3, v_hydro_ms=v_hydro_ms,
    )
    aeo_air_m = (3.6 * vlof_gs) + (aeo_screen_h_m / 0.12)
    tor_aeo_m = (aeo_roll_m + 0.5 * aeo_air_m) * mel_field_factor
    tod_aeo_factored_m = 1.15 * (aeo_roll_m + aeo_air_m) * mel_field_factor

    # Reverse thrust credit: CCAR-25.109(f) allows 1-engine reverse credit on wet/contaminated runways,
    # tapered on RWYCC <= 2 / ICE (RWYCC 1) per CS-25 AMC 25.1591 lateral directional control (VMCG) limits.
    grf_code = int(grf["code"])
    if not is_wet_or_contam:
        rev_thrust_n = 0.0
    elif grf_code >= 3:
        rev_thrust_n = 0.32 * t_sl
    elif grf_code == 2:
        rev_thrust_n = 0.20 * t_sl
    else:
        rev_thrust_n = 0.05 * t_sl
    # 2.0-second recognition + brake/spoiler transition time per CCAR-25.109(a)(1)(ii)
    t_recog_s = 2.0

    # 2. 40-point sweep of V1 in [V_MCG(h,T), min(V_R, V_MBE)] for OEI TOR, OEI TOD, ASD_OEI, ASD_AEO
    v1_lo_ias = max(vmcg_ias_kt, vr_ias_kt - 38.0)
    v1_hi_ias = min(vr_ias_kt, v_mbe_ias_kt)
    if v1_hi_ias < v1_lo_ias or not tire_speed_ok:
        return {
            "field_ok": False,
            "aeo_ok": False,
            "tire_speed_ok": tire_speed_ok,
            "tor_aeo_m": round(tor_aeo_m),
            "tor_oei_m": 99999,
            "tod_aeo_factored_m": round(tod_aeo_factored_m),
            "tod_oei_m": 99999,
            "asd_m": 99999,
            "asd_aeo_m": 99999,
            "req_toda_m": 99999,
            "v1_min_kt": round(v1_lo_ias, 1),
            "v1_max_kt": round(v1_hi_ias, 1),
            "v1_opt_kt": round(v1_lo_ias),
            "vmcg_kt": round(vmcg_ias_kt, 1),
            "vmbe_kt": round(v_mbe_ias_kt, 1),
            "v_hydro_kt": round(v_hydro_kt, 1),
            "vr_kt": round(vr_ias_kt),
            "v2_kt": round(v2_ias_kt),
        }

    # Tuple: (v1_ias, tor_oei_m, tod_oei_m, asd_gov_m, asd_aeo_m)
    v1_candidates: List[Tuple[float, float, float, float, float]] = []
    n_grid = 40
    for k in range(n_grid + 1):
        v1_ias = v1_lo_ias + (v1_hi_ias - v1_lo_ias) * (k / n_grid)
        v1_tas = (v1_ias * KT_TO_MS) / sqrt_sig
        v1_gs = max(10.0, min(vlof_gs - 1.5, v1_tas - eff_hw_ms))
        # V_EF occurs 1.0 s prior to V1 (~2.5 m/s lower GS) per CCAR-25.107(a)(1)
        vef_gs = max(5.0, v1_gs - 2.2)

        d_to_vef = _integrate_ground_roll(
            mass_kg=mass_kg, v_start_gs=0.0, v_end_gs=vef_gs, headwind_ms=eff_hw_ms,
            rho=rho, a_sound_ms=a_sound_ms, wing_s=wing_s, cd_roll=cd_roll, cl_roll=cl_roll,
            n_eng_op=n_eng, bada=bada, sigma=sigma, d_isa=d_isa, packs_on=packs_on,
            anti_ice=anti_ice, thrust_d_isa=thrust_d_isa, roll_mu=roll_mu, slope_frac=slope_frac,
            contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3, v_hydro_ms=v_hydro_ms,
            steps=6,
        )
        # 1.0s OEI roll from V_EF to V1
        d_vef_to_v1_oei = _integrate_ground_roll(
            mass_kg=mass_kg, v_start_gs=vef_gs, v_end_gs=v1_gs, headwind_ms=eff_hw_ms,
            rho=rho, a_sound_ms=a_sound_ms, wing_s=wing_s, cd_roll=cd_roll + float(bada["dcd_oei_windmill"]), cl_roll=cl_roll,
            n_eng_op=max(1, n_eng - 1), bada=bada, sigma=sigma, d_isa=d_isa, packs_on=packs_on,
            anti_ice=anti_ice, thrust_d_isa=thrust_d_isa, roll_mu=roll_mu, slope_frac=slope_frac,
            contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3, v_hydro_ms=v_hydro_ms,
            steps=2,
        )
        # AEO roll to V1 (for ASD_AEO)
        d_to_v1_aeo = _integrate_ground_roll(
            mass_kg=mass_kg, v_start_gs=0.0, v_end_gs=v1_gs, headwind_ms=eff_hw_ms,
            rho=rho, a_sound_ms=a_sound_ms, wing_s=wing_s, cd_roll=cd_roll, cl_roll=cl_roll,
            n_eng_op=n_eng, bada=bada, sigma=sigma, d_isa=d_isa, packs_on=packs_on,
            anti_ice=anti_ice, thrust_d_isa=thrust_d_isa, roll_mu=roll_mu, slope_frac=slope_frac,
            contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3, v_hydro_ms=v_hydro_ms,
            steps=6,
        )
        # OEI continued roll V1 -> V_LOF + OEI airborne transition to screen height (35 ft dry / 15 ft wet)
        d_oei_roll = _integrate_ground_roll(
            mass_kg=mass_kg, v_start_gs=v1_gs, v_end_gs=vlof_gs, headwind_ms=eff_hw_ms,
            rho=rho, a_sound_ms=a_sound_ms, wing_s=wing_s, cd_roll=cd_roll + float(bada["dcd_oei_windmill"]), cl_roll=cl_roll,
            n_eng_op=max(1, n_eng - 1), bada=bada, sigma=sigma, d_isa=d_isa, packs_on=packs_on,
            anti_ice=anti_ice, thrust_d_isa=thrust_d_isa, roll_mu=roll_mu, slope_frac=slope_frac,
            contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3, v_hydro_ms=v_hydro_ms,
            steps=6,
        )
        oei_air_m = (4.8 * vlof_gs) + (oei_screen_h_m / 0.026)
        oei_gnd_total = d_to_vef + d_vef_to_v1_oei + d_oei_roll
        # CCAR-25.113(c): OEI TOR = ground roll + 0.5 * airborne distance to 35 ft (or 15 ft wet)
        tor_oei_m = (oei_gnd_total + 0.5 * oei_air_m) * mel_field_factor
        tod_oei_m = (oei_gnd_total + oei_air_m) * mel_field_factor

        # ASD_OEI & ASD_AEO (CCAR-25.109(a)(1) & (2): both must fit within ASDA)
        d_recog = v1_gs * t_recog_s
        d_brake_oei = _integrate_braking_stop(
            mass_kg=mass_kg, v1_gs=v1_gs, headwind_ms=eff_hw_ms,
            rho=rho, wing_s=wing_s, cd_brake=cd_brake, cl_spoiler=cl_spoiler,
            mu_brake=mu_brake, is_wet_or_contam=is_wet_or_contam, v_hydro_ms=v_hydro_ms,
            slope_frac=slope_frac, reverse_thrust_n=rev_thrust_n,
            contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3,
            n_tires=n_tires, tire_w=tire_w, steps=8,
        )
        # All-engine RTO has ~0.5 s longer thrust spool-down momentum but 2-eng reverse on wet
        rev_aeo_n = (rev_thrust_n * 1.65) if is_wet_or_contam else 0.0
        d_brake_aeo = _integrate_braking_stop(
            mass_kg=mass_kg, v1_gs=v1_gs, headwind_ms=eff_hw_ms,
            rho=rho, wing_s=wing_s, cd_brake=cd_brake, cl_spoiler=cl_spoiler,
            mu_brake=mu_brake, is_wet_or_contam=is_wet_or_contam, v_hydro_ms=v_hydro_ms,
            slope_frac=slope_frac, reverse_thrust_n=rev_aeo_n,
            contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3,
            n_tires=n_tires, tire_w=tire_w, steps=8,
        )
        asd_oei_m = (d_to_vef + d_vef_to_v1_oei + d_recog + d_brake_oei) * mel_field_factor
        asd_aeo_m = (d_to_v1_aeo + v1_gs * (t_recog_s + 0.35) + d_brake_aeo) * mel_field_factor
        asd_gov_m = max(asd_oei_m, asd_aeo_m)
        v1_candidates.append((v1_ias, tor_oei_m, tod_oei_m, asd_gov_m, asd_aeo_m))

    # Feasible V1 window: OEI TOR <= TORA AND OEI TOD <= TODA AND max(ASD_OEI, ASD_AEO) <= ASDA
    feasible_v1s = [
        t for t in v1_candidates
        if t[1] <= tora_m and t[2] <= toda_m and t[3] <= asda_m
    ]
    aeo_ok = (tor_aeo_m <= tora_m) and (tod_aeo_factored_m <= toda_m)
    field_ok = tire_speed_ok and aeo_ok and len(feasible_v1s) > 0

    if feasible_v1s:
        v1_min_kt = feasible_v1s[0][0]
        v1_max_kt = feasible_v1s[-1][0]
        best_pt = min(
            feasible_v1s,
            key=lambda t: max(t[1] / max(tora_m, 1.0), t[2] / max(toda_m, 1.0), t[3] / max(asda_m, 1.0)),
        )
        v1_opt_kt, best_tor_oei, best_tod_oei, best_asd, best_asd_aeo = best_pt
    else:
        v1_min_kt = v1_hi_ias
        v1_max_kt = v1_lo_ias
        best_pt = min(v1_candidates, key=lambda t: abs(t[2] - t[3]))
        v1_opt_kt, best_tor_oei, best_tod_oei, best_asd, best_asd_aeo = best_pt

    return {
        "field_ok": field_ok,
        "aeo_ok": aeo_ok,
        "tire_speed_ok": tire_speed_ok,
        "tor_aeo_m": round(tor_aeo_m),
        "tor_oei_m": round(best_tor_oei),
        "tod_aeo_factored_m": round(tod_aeo_factored_m),
        "tod_oei_m": round(best_tod_oei),
        "asd_m": round(best_asd),
        "asd_aeo_m": round(best_asd_aeo),
        "req_toda_m": round(max(tod_aeo_factored_m, best_tod_oei)),
        "v1_min_kt": round(v1_min_kt, 1),
        "v1_max_kt": round(v1_max_kt, 1),
        "v1_opt_kt": round(v1_opt_kt),
        "vmcg_kt": round(vmcg_ias_kt, 1),
        "vmbe_kt": round(v_mbe_ias_kt, 1),
        "v_hydro_kt": round(v_hydro_kt, 1),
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
    oat_c: float,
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
    contam_depth_mm: float = 0.0,
    contam_density_kgm3: float = 0.0,
) -> Tuple[int, Dict[str, Any]]:
    """Binary-search exact CCAR-25.109/113 unbalanced field-length RTOW (Fail-Closed 0 if OEW infeasible)."""
    kw = dict(
        bada=bada, flap_aero=flap_aero, rho=rho, sigma=sigma, d_isa=d_isa, oat_c=oat_c,
        headwind_kt=headwind_kt, tailwind_kt=tailwind_kt, slope_pct=slope_pct,
        grf=grf, packs_on=packs_on, anti_ice=anti_ice, mel_field_factor=mel_field_factor,
        tora_m=tora_m, toda_m=toda_m, asda_m=asda_m,
        contam_depth_mm=contam_depth_mm, contam_density_kgm3=contam_density_kgm3,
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

    # Runway-end keyed survey lookup FIRST so per-runway SNOWTAM, NOTAM, and wind alignment match the selected runway!
    dep_wind_dir = dep_wx.get("wind_dir_deg")
    dest_wind_dir = dest_wx.get("wind_dir_deg")
    dep_survey = get_runway_end_survey(
        dep_apt["icao"],
        runway_ident=dep_runway_ident,
        wind_dir_deg=float(dep_wind_dir) if isinstance(dep_wind_dir, (int, float)) else None,
        elev_ft=float(dep_apt.get("elev_ft", 0.0)),
        rwy_len_m=float(dep_apt["longest_rwy_m"]),
    )
    dest_survey = get_runway_end_survey(
        dest_apt["icao"],
        runway_ident=dest_runway_ident,
        wind_dir_deg=float(dest_wind_dir) if isinstance(dest_wind_dir, (int, float)) else None,
        elev_ft=float(dest_apt.get("elev_ft", 0.0)),
        rwy_len_m=float(dest_apt["longest_rwy_m"]),
    )

    sel_dep_rwy = str(dep_survey["runway_ident"]).upper()
    sel_dest_rwy = str(dest_survey["runway_ident"]).upper()

    # Resolve runway-specific SNOWTAM RCR (falling back to airport-level SNOWTAM if present)
    dep_snowtam_by_rwy = (dep_notam or {}).get("snowtam_by_runway") or {}
    dest_snowtam_by_rwy = (dest_notam or {}).get("snowtam_by_runway") or {}
    eff_dep_snowtam = dep_snowtam_by_rwy.get(sel_dep_rwy) or dep_snowtam
    eff_dest_snowtam = dest_snowtam_by_rwy.get(sel_dest_rwy) or dest_snowtam

    # Resolve ICAO GRF RWYCC & contaminant depth/density
    dep_grf = _resolve_rwycc(dep_surface, dep_rwycc, bool(dep_wx.get("is_wet_runway")), eff_dep_snowtam)
    dest_grf = _resolve_rwycc(dest_surface, dest_rwycc, bool(dest_wx.get("is_wet_runway")), eff_dest_snowtam)
    dep_contam_mm, dep_contam_rho = _extract_contaminant_depth_and_density(dep_grf, eff_dep_snowtam)

    # Curved EOSID bank-angle climb penalty for terrain-constrained valley departures
    _CURVED_EOSID_AIRPORTS = {"ZULS": 15.0, "ZUCK": 15.0, "ZPPP": 12.0}
    eosid_bank_deg = float(_CURVED_EOSID_AIRPORTS.get(str(dep_apt["icao"]).upper(), 0.0))
    eosid_grad_penalty_pct = round(0.05 * eosid_bank_deg, 2) if eosid_bank_deg > 0 else 0.0

    # Strict TORA/TODA/ASDA separation: per-runway NOTAM -> airport NOTAM -> surveyed runway end
    dep_tora_by_rwy = (dep_notam or {}).get("tora_by_runway") or {}
    notam_dep_tora = dep_tora_by_rwy.get(sel_dep_rwy) or (dep_notam or {}).get("tora_override_m")
    if notam_dep_tora:
        base_dep_tora = float(notam_dep_tora)
    elif dep_runway_ident and dep_survey["survey_status"] == "SURVEYED":
        base_dep_tora = float(dep_survey["tora_m"])
    elif dep_survey["survey_status"] == "SURVEYED":
        base_dep_tora = min(float(dep_survey["tora_m"]), float(dep_apt["longest_rwy_m"]))
    else:
        base_dep_tora = float(dep_apt["longest_rwy_m"])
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
    # Exact ICAO Doc 7488 hypsometric pressure altitude
    dep_press_alt_ft = pressure_altitude_ft(
        float(dep_apt.get("elev_ft", 0.0)),
        float(dep_wx.get("qnh_hpa", 1013.25)),
    )
    dep_oat_c = float(dep_wx.get("temp_c", 15.0))
    # Recompute headwind/tailwind/crosswind for the ACTUAL selected runway heading!
    dep_hw, dep_tw, dep_xw, dep_peak_xw = _compute_runway_wind_components(
        dep_wx, dep_survey.get("runway_heading_true_deg")
    )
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

    # Bleed air / electrical load takeoff weight penalty telemetry (B787-9 is bleedless electric)
    bleedless = bool(bada.get("bleedless_airframe", False))
    bleed_penalty_kg = 0.0
    if packs_on:
        bleed_penalty_kg += struct_mtow * (0.002 if bleedless else 0.008)
    ai = (anti_ice or "OFF").upper()
    if ai == "ENG":
        bleed_penalty_kg += struct_mtow * (0.003 if bleedless else 0.010)
    elif ai == "ENG_WING":
        bleed_penalty_kg += struct_mtow * (0.005 if bleedless else 0.024)

    # P0-02 FIX: Physics-based Brake Energy Limit (VMBE) using TOTAL aircraft certified brake stack (no * n_trucks!)
    max_brake_j = float(bada.get("max_brake_energy_mj", 220.0)) * 1e6
    v_tire_max_ms = float(bada.get("v_tire_max_kt", 195.0)) * KT_TO_MS
    eff_hw_ms_ref = (0.50 * max(0.0, dep_hw) - 1.50 * max(0.0, dep_tw)) * KT_TO_MS
    v1_est_tas = math.sqrt((2.0 * struct_mtow * G_ACCEL) / max(1.0, rho_dep * float(bada["wing_area_m2"]) * 2.15)) * 1.04
    v1_est_gs = max(45.0, v1_est_tas - eff_hw_ms_ref)
    temp_brake_derate = max(0.76, 1.0 - max(0.0, dep_oat_c - 20.0) * 0.0035)
    vmbe_mtow_kg = min(
        round(struct_mtow),
        round((2.0 * max_brake_j * temp_brake_derate) / max(1.0, BRAKE_KE_SHARE * v1_est_gs * v1_est_gs)),
    )
    tire_ratio = v_tire_max_ms / max(1.0, (v1_est_tas * 1.12) - eff_hw_ms_ref)
    tire_mtow_kg = min(round(struct_mtow), round(struct_mtow * min(1.0, tire_ratio * tire_ratio)))

    # Aircraft-authentic flap profiles
    ac_flaps = _get_aircraft_flap_profiles(aircraft)
    req_flap = (flap_setting or "AUTO").upper().strip()
    if req_flap == "AUTO":
        cand_flaps = list(ac_flaps.keys())
    else:
        resolved_key, _ = resolve_flap_aero(ac_code, req_flap)
        cand_flaps = [resolved_key if resolved_key in ac_flaps else list(ac_flaps.keys())[0]]

    oei_screen_ft = 15.0 if int(dep_grf["code"]) <= 5 else 35.0
    best_eval: Optional[Dict[str, Any]] = None
    all_flap_evals: List[Dict[str, Any]] = []
    scap_table_matched = False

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
            oat_c=dep_oat_c,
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
            contam_depth_mm=dep_contam_mm,
            contam_density_kgm3=dep_contam_rho,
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
                oat_c=dep_oat_c,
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

        # Open TEM Polar OR Live IATA SCAP Subprocess Adapter (forward full runway & surface geometry!)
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
                "crosswind_kt": dep_xw,
                "tora_m": dep_tora_m,
                "toda_m": dep_toda_m,
                "asda_m": dep_asda_m,
                "slope_pct": eff_slope_pct,
                "rwycc": dep_grf["code"],
                "surface": dep_grf["surface"],
                "contam_depth_mm": dep_contam_mm,
                "screen_height_ft": oei_screen_ft,
                "obstacles": obstacles,
                "packs_on": packs_on,
                "anti_ice": ai,
                "eosid_bank_deg": eosid_bank_deg,
                "actual_tow_kg": actual_tow_kg,
            }
        )
        if tem_res.get("fll_mtow_kg") is not None:
            fll_mtow = min(fll_mtow, int(tem_res["fll_mtow_kg"]))
        climb_mtow = int(tem_res["climb_2seg_mtow_kg"])
        obs_mtow = int(tem_res["obstacle_mtow_kg"])
        nfp = tem_res["nfp"]

        # Honor certified OEM SCAP table overrides if attached
        if scap_mod:
            tbl = scap_mod["tables"].get(flp)
            if not tbl and len(scap_mod["tables"]) == 1:
                tbl = next(iter(scap_mod["tables"].values()))
            if tbl:
                scap_table_matched = True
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
        eff_gross_seg2 = round(max(0.0, float(grad_info["gross_seg2_pct"])), 2)
        eff_net_seg2 = round(max(0.0, float(grad_info["net_seg2_pct"])), 2)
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
            "tem_res": tem_res,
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

    # Honest certification tiering: only claim certified when SCAP binary returned complete envelope or OEM table matched
    best_tem_res = best_eval["tem_res"]
    scap_bin_complete = bool(is_live_scap_bin and best_tem_res.get("certified_complete", False))
    if is_live_scap_bin and not scap_bin_complete:
        perf_model_certified = False
        perf_engine_tier = "ADVISORY_OPENTEM_FALLBACK"
    elif scap_mod and not scap_table_matched:
        perf_model_certified = False
        perf_engine_tier = "ADVISORY_OPENTEM_FALLBACK"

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
        oat_c=dep_oat_c,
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
        contam_depth_mm=dep_contam_mm,
        contam_density_kgm3=dep_contam_rho,
    )

    # True Binary-Search Flex Assumed Temperature Solver (v9.0):
    # - Strictly keeps ambient air density rho/sigma/TAS fixed at REAL OAT (only engine thrust derates via thrust_d_isa!).
    # - Enforces 25% maximum Flex thrust derate cap (CCAR-25 / FAA AC 25-13).
    # - Verifies CCAR-25 field length, ALL 3 OEI climb segments, AND 35 ft eTOD obstacle clearance at T_FLEX!
    # - Recomputes Flex V1/VR/V2 at the chosen Flex temperature.
    flex_temp_c: Optional[int] = None
    flex_curve: Optional[Dict[str, Any]] = None
    flex_allowed = (
        not dep_grf["prohibited"]
        and int(dep_grf["code"]) == 6
        and not bool(eff.get("forbid_flex_takeoff", False))
        and best_eval["operational_mtow_kg"] > ref_tow + 500
    )
    if scap_bin_complete and best_tem_res.get("flex_temp_c") is not None and flex_allowed:
        flex_temp_c = int(best_tem_res["flex_temp_c"])
    elif flex_allowed:
        isa_dep_c = 15.0 - 0.0019812 * max(0.0, dep_press_alt_ft)
        isa_dep_k = isa_dep_c + 273.15
        t_flat_c = isa_dep_c + 15.0
        lo_t = max(dep_oat_c, t_flat_c)
        # 25% max thrust derate cap: 0.0095/C * 26.3C = 25% reduction below flat-rate thrust
        t_cap_25pct = max(dep_oat_c, t_flat_c) + 26.0
        hi_t = min(65.0, t_cap_25pct, max(lo_t, dep_oat_c + 40.0))
        if hi_t > lo_t + 1.0:
            best_flex: Optional[float] = None
            for _ in range(9):
                mid_t = 0.5 * (lo_t + hi_t)
                thrust_disa_f = (mid_t + 273.15) - isa_dep_k
                ev_f = _evaluate_ccar25_distances_for_mass(
                    mass_kg=max(oew, ref_tow),
                    bada=bada,
                    flap_aero=best_eval["flap_aero"],
                    rho=rho_dep,
                    sigma=sigma_dep,
                    d_isa=d_isa_dep,
                    oat_c=dep_oat_c,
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
                    thrust_d_isa=thrust_disa_f,
                )
                nfp_f = evaluate_etod_net_flight_path(
                    aircraft_code=ac_code,
                    mass_kg=max(oew, ref_tow),
                    flap=best_eval["flap"],
                    press_alt_ft=dep_press_alt_ft,
                    oat_c=dep_oat_c,
                    headwind_kt=dep_hw,
                    tailwind_kt=dep_tw,
                    obstacles=obstacles,
                    packs_on=packs_on,
                    anti_ice=ai,
                    screen_height_ft=35.0,
                    thrust_d_isa=thrust_disa_f,
                    eosid_bank_deg=eosid_bank_deg,
                )
                climb_ok_f = bool(nfp_f["gradients"]["all_segments_compliant"])
                obs_ok_f = bool(nfp_f["all_obstacles_cleared"])
                if ev_f["field_ok"] and climb_ok_f and obs_ok_f:
                    best_flex = mid_t
                    flex_curve = ev_f
                    lo_t = mid_t
                else:
                    hi_t = mid_t
            if best_flex is not None and int(math.floor(best_flex)) >= round(dep_oat_c) + 2:
                flex_temp_c = int(math.floor(best_flex))
                # Re-evaluate final integer Flex temp for exact Flex V-speeds
                flex_thrust_disa = (float(flex_temp_c) + 273.15) - isa_dep_k
                flex_curve = _evaluate_ccar25_distances_for_mass(
                    mass_kg=max(oew, ref_tow),
                    bada=bada,
                    flap_aero=best_eval["flap_aero"],
                    rho=rho_dep,
                    sigma=sigma_dep,
                    d_isa=d_isa_dep,
                    oat_c=dep_oat_c,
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
                    thrust_d_isa=flex_thrust_disa,
                )

    active_curve = flex_curve if (flex_temp_c is not None and flex_curve is not None) else curve_at_tow

    if scap_bin_complete:
        v1_kt = int(round(float(best_tem_res["v1_kt"])))
        vr_kt = int(round(float(best_tem_res["vr_kt"])))
        v2_kt = int(round(float(best_tem_res["v2_kt"])))
        v1_min_kt = round(float(best_tem_res.get("v1_min_kt", v1_kt)), 1)
        v1_max_kt = round(float(best_tem_res.get("v1_max_kt", v1_kt)), 1)
    else:
        # Never blindly clamp V1/VR outside [V_MCG, min(V_R, V_MBE)]!
        v2_kt = int(active_curve["v2_kt"])
        vr_kt = min(v2_kt, max(int(math.ceil(float(active_curve["vmcg_kt"]))), int(active_curve["vr_kt"])))
        v1_upper = min(vr_kt, int(math.floor(float(active_curve["vmbe_kt"]))))
        v1_lower = int(math.ceil(float(active_curve["vmcg_kt"])))
        raw_v1 = int(active_curve["v1_opt_kt"])
        if v1_upper >= v1_lower:
            v1_kt = max(v1_lower, min(v1_upper, raw_v1))
        else:
            v1_kt = raw_v1
        v1_min_kt = round(float(active_curve["v1_min_kt"]), 1)
        v1_max_kt = round(float(active_curve["v1_max_kt"]), 1)

    # Destination Runway-End Survey & Landing Field Length Limit (CCAR-121.195)
    dest_slope_analysis = compute_segmented_slope(dest_survey["slope_profile"])
    dest_slope_pct = float(dest_slope_analysis.get("effective_slope_pct", 0.0))

    dest_lda_by_rwy = (dest_notam or {}).get("lda_by_runway") or {}
    notam_dest_lda = dest_lda_by_rwy.get(sel_dest_rwy) or (dest_notam or {}).get("lda_override_m")
    if notam_dest_lda:
        base_dest_rwy_m = float(notam_dest_lda)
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
    if notam_dest_lda:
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
    dest_hw, dest_tw, dest_xw, dest_peak_xw = _compute_runway_wind_components(
        dest_wx, dest_survey.get("runway_heading_true_deg")
    )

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
        "dep_runway_heading_true_deg": dep_survey.get("runway_heading_true_deg"),
        "dest_runway_heading_true_deg": dest_survey.get("runway_heading_true_deg"),
        "dep_wind_components": {"headwind_kt": dep_hw, "tailwind_kt": dep_tw, "crosswind_kt": dep_xw, "peak_crosswind_kt": dep_peak_xw},
        "dest_wind_components": {"headwind_kt": dest_hw, "tailwind_kt": dest_tw, "crosswind_kt": dest_xw, "peak_crosswind_kt": dest_peak_xw},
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
        "dep_contam_depth_mm": round(dep_contam_mm, 1),
        "rwycc_prohibited": rwycc_prohibited,
        "snowtam_applied": bool(eff_dep_snowtam or eff_dest_snowtam),
        "selected_flap": best_eval["flap"],
        "flap_evaluations": all_flap_evals,
        "packs_on": packs_on,
        "anti_ice": ai,
        "bleed_penalty_kg": round(bleed_penalty_kg),
        "flex_temp_c": flex_temp_c,
        "flex_solver_method": (
            "OEM_SCAP_FLEX" if (scap_bin_complete and flex_temp_c is not None)
            else ("BINARY_SEARCH_CCAR25_FIELD_CLIMB_ETOD" if flex_temp_c is not None else "TOGA_FULL_THRUST")
        ),
        "v1_kt": v1_kt,
        "v1_min_kt": v1_min_kt,
        "v1_max_kt": v1_max_kt,
        "vmcg_kt": active_curve.get("vmcg_kt"),
        "vmbe_kt": active_curve.get("vmbe_kt"),
        "v_hydro_kt": active_curve.get("v_hydro_kt"),
        "vr_kt": vr_kt,
        "v2_kt": v2_kt,
        "dep_tora_m": round(dep_tora_m),
        "dep_toda_m": round(dep_toda_m),
        "dep_asda_m": round(dep_asda_m),
        "unbalanced_field_details": {
            "tor_aeo_m": active_curve["tor_aeo_m"],
            "tor_oei_m": active_curve.get("tor_oei_m"),
            "tod_aeo_factored_m": active_curve["tod_aeo_factored_m"],
            "tod_oei_m": active_curve["tod_oei_m"],
            "asd_m": active_curve["asd_m"],
            "asd_aeo_m": active_curve.get("asd_aeo_m"),
            "v1_min_kt": v1_min_kt,
            "v1_max_kt": v1_max_kt,
            "vmcg_kt": active_curve.get("vmcg_kt"),
            "vmbe_kt": active_curve.get("vmbe_kt"),
            "v_hydro_kt": active_curve.get("v_hydro_kt"),
            "tire_speed_ok": active_curve.get("tire_speed_ok", True),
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
        "dep_pressure_alt_ft": round(dep_press_alt_ft),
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
            "seg3_accel_dist_m": nfp_best.get("seg3_accel_dist_m"),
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

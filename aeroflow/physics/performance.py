"""
Aircraft Cruise Kinematics, Cost Index & Step-Climb Optimization,
Temperature-Dependent Jet A-1 Density / Volumetric Tank Limits,
Dynamic CCAR-121.631 / B044 Redispatch Decision Point (DP) Optimizer,
3% ERA / Isolated Aerodrome Reserve, and Fuel Tankering Economics (v4.0).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from aeroflow.physics.geodesy import haversine_nm


def jet_a1_density_kg_l(fuel_temp_c: float = 15.0) -> float:
    """
    ASTM D1655 Jet A-1 temperature-dependent density (kg/L).
    Reference density 0.804 kg/L at 15C; thermal expansion ~0.00072 kg/L per degC.
    Hot fuel expands, reducing maximum fuel mass that fits inside fixed tank volume!
    """
    rho = 0.804 - 0.00072 * (float(fuel_temp_c) - 15.0)
    return round(max(0.755, min(0.845, rho)), 4)


def compute_cost_index_cruise(
    perf: Dict[str, Any],
    cost_index: int,
    cruise_fl: int,
    opt_fl: int,
) -> Tuple[float, float]:
    """Map aircraft-specific Cost Index (perf.ci_range) and FL deviation to cruise Mach and fuel burn multiplier."""
    ci_bounds = perf.get("ci_range") or [0, 100]
    ci_lo = int(ci_bounds[0]) if len(ci_bounds) >= 2 else 0
    ci_hi = max(ci_lo + 1, int(ci_bounds[1]) if len(ci_bounds) >= 2 else 100)
    ci = max(ci_lo, min(ci_hi, int(cost_index)))
    frac = (ci - ci_lo) / float(ci_hi - ci_lo)
    mach_lrc = float(perf["mach_lrc"])
    mach_hs = float(perf["mach_high_speed"])
    mach = round(mach_lrc + (mach_hs - mach_lrc) * frac, 3)

    ci_burn_mult = 1.0 + 0.095 * (frac ** 1.35)
    fl_diff_kft = abs(cruise_fl - opt_fl) / 10.0
    fl_penalty = float(perf["fl_burn_penalty_per_1000ft"]) * fl_diff_kft
    return mach, round(ci_burn_mult * (1.0 + fl_penalty), 4)


def compute_1_3g_buffet_ceiling(
    aircraft: Dict[str, Any],
    mass_kg: float,
    mach: float,
) -> Dict[str, Any]:
    """
    Compute aerodynamic 1.3g buffet-onset ceiling (MAX FL) and optimum cruise altitude (OPT FL)
    from W / (0.7 * p(h) * M^2 * S) <= CL_buffet_max / 1.3.
    """
    import math
    from aeroflow.physics.performance_models import BADA4_TEM_CATALOG

    ac_code = str(aircraft.get("code", "B737-800"))
    bada = BADA4_TEM_CATALOG.get(ac_code, BADA4_TEM_CATALOG["B737-800"])
    wing_s = float(bada["wing_area_m2"])
    max_cert_fl = int(aircraft["effective"].get("max_cruise_fl", aircraft["limits"]["max_cruise_fl"]))
    w_n = max(10000.0, float(mass_kg) * 9.80665)
    m_val = max(0.65, min(0.88, float(mach)))
    # Transonic buffet CL_max drops gently with Mach above M0.78
    cl_buffet_1g = max(0.42, 0.78 - max(0.0, m_val - 0.76) * 1.45)
    cl_limit_13g = cl_buffet_1g / 1.3

    max_fl_buffet = 250
    for fl in range(250, max_cert_fl + 1, 10):
        h_m = fl * 100.0 * 0.3048
        if h_m <= 11000.0:
            t_k = 288.15 - 0.0065 * h_m
            p_pa = 101325.0 * ((t_k / 288.15) ** 5.25588)
        else:
            p_pa = 22632.06 * math.exp(-9.80665 * (h_m - 11000.0) / (287.058 * 216.65))
        cl_req = w_n / max(1.0, 0.7 * p_pa * (m_val ** 2) * wing_s)
        if cl_req <= cl_limit_13g:
            max_fl_buffet = fl
        else:
            break
    opt_fl_dynamic = max(250, min(max_fl_buffet - 20, max_cert_fl - 20))
    return {
        "max_fl_buffet": max_fl_buffet,
        "opt_fl_dynamic": opt_fl_dynamic,
        "cl_limit_13g": round(cl_limit_13g, 3),
        "buffet_margin_g": 1.3,
    }


def integrate_climb_descent_profile(
    *,
    aircraft: Dict[str, Any],
    start_mass_kg: float,
    cruise_fl: int,
    dep_elev_ft: float = 0.0,
    dest_elev_ft: float = 0.0,
    isa_dev_c: float = 0.0,
    climb_wind_kt: float = 0.0,
    descent_wind_kt: float = 0.0,
    step_ft: int = 2000,
) -> Dict[str, Any]:
    """
    2,000-ft altitude-step numerical integration for Climb (DEP -> TOC) and
    Descent (TOD -> DEST) accounting for instantaneous mass, ISA deviation,
    and vertical wind profile.
    """
    perf = aircraft["performance"]
    ref_mass = float(perf["ref_cruise_mass_kg"])
    base_burn_hr = float(perf["cruise_fuel_burn_kg_hr"])
    top_ft = max(float(cruise_fl) * 100.0, dep_elev_ft + 2000.0)

    # Climb integration in 2,000 ft slabs
    mass = float(start_mass_kg)
    h = max(0.0, float(dep_elev_ft))
    climb_fuel = 0.0
    climb_time_min = 0.0
    climb_dist_nm = 0.0
    isa_roc_pen = max(0.72, 1.0 - max(0.0, isa_dev_c) * 0.008)

    while h < top_ft - 1.0:
        dh = min(float(step_ft), top_ft - h)
        h_mid = h + 0.5 * dh
        alt_frac = min(1.0, h_mid / 41000.0)
        mass_ratio = max(0.75, min(1.30, mass / max(ref_mass, 1.0)))
        # Rate of climb decreases with altitude & weight
        roc_fpm = max(450.0, (2850.0 * (1.0 - 0.72 * alt_frac) / (mass_ratio ** 0.85)) * isa_roc_pen)
        dt_min = dh / roc_fpm
        # Climb TAS increases from ~260 kt IAS low to ~430 kt TAS near TOC
        tas_kt = 265.0 + 175.0 * alt_frac
        gs_kt = max(180.0, tas_kt + climb_wind_kt * (0.4 + 0.6 * alt_frac))
        # Climb fuel flow ~1.65x cruise low, tapering to ~1.25x near TOC
        ff_hr = base_burn_hr * (1.68 - 0.42 * alt_frac) * (mass_ratio ** 0.55)
        df = ff_hr * (dt_min / 60.0)
        climb_fuel += df
        climb_time_min += dt_min
        climb_dist_nm += gs_kt * (dt_min / 60.0)
        mass = max(ref_mass * 0.6, mass - df)
        h += dh

    # Descent integration in 2,000 ft slabs (idle/ECON descent ~1800-2200 fpm)
    h = top_ft
    dest_h = max(0.0, float(dest_elev_ft))
    desc_fuel = 0.0
    desc_time_min = 0.0
    desc_dist_nm = 0.0
    while h > dest_h + 1.0:
        dh = min(float(step_ft), h - dest_h)
        h_mid = h - 0.5 * dh
        alt_frac = min(1.0, h_mid / 41000.0)
        rod_fpm = 1650.0 + 650.0 * alt_frac
        dt_min = dh / rod_fpm
        tas_kt = 240.0 + 185.0 * alt_frac
        gs_kt = max(160.0, tas_kt + descent_wind_kt * (0.4 + 0.6 * alt_frac))
        ff_hr = base_burn_hr * (0.34 - 0.08 * alt_frac)
        desc_fuel += ff_hr * (dt_min / 60.0)
        desc_time_min += dt_min
        desc_dist_nm += gs_kt * (dt_min / 60.0)
        h -= dh

    return {
        "step_ft": step_ft,
        "climb_fuel_kg": round(climb_fuel),
        "climb_time_min": round(climb_time_min, 1),
        "climb_dist_nm": round(climb_dist_nm, 1),
        "descent_fuel_kg": round(desc_fuel),
        "descent_time_min": round(desc_time_min, 1),
        "descent_dist_nm": round(desc_dist_nm, 1),
    }


def optimize_step_climb(
    *,
    aircraft: Dict[str, Any],
    planned_fl: int,
    route_dist_nm: float,
    est_tow_kg: float,
    avg_wind_kt: float,
    levels_by_fl: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    track_deg: float = 0.0,
    step_fl_override: Optional[int] = None,
    force_disable: bool = False,
) -> Dict[str, Any]:
    """
    Evaluate optimal RVSM step-climb schedule (+2000 ft Imperial or +600 m CAAC Metric RVSM)
    at actual or estimated TOW using 4D multi-level winds.
    """
    lim = aircraft["limits"]
    perf = aircraft["performance"]
    max_fl = int(aircraft["effective"]["max_cruise_fl"])
    opt_fl = int(lim["opt_cruise_fl"])
    mtow = float(lim["mtow_kg"])

    weight_ratio = est_tow_kg / max(mtow, 1.0)
    # Estimate aircraft weight at the 48% step-climb point (~half of trip fuel burned)
    est_mid_burn_kg = float(perf["cruise_fuel_burn_kg_hr"]) * (route_dist_nm * 0.48 / max(440.0 + avg_wind_kt, 280.0))
    oew_floor = float(aircraft.get("effective", {}).get("oew_kg", lim["oew_kg"]))
    est_mid_mass_kg = max(oew_floor, est_tow_kg - est_mid_burn_kg)
    mach_ref = float(perf.get("mach_lrc", 0.78))
    buffet_mid = compute_1_3g_buffet_ceiling(aircraft, est_mid_mass_kg, mach_ref)
    max_fl_aerodynamic = min(max_fl, int(buffet_mid["max_fl_buffet"]))

    candidate_step_fl = min(max_fl_aerodynamic, int(step_fl_override) if step_fl_override else (planned_fl + 20))

    if force_disable or route_dist_nm < 850 or candidate_step_fl <= planned_fl or planned_fl >= max_fl_aerodynamic:
        return {
            "step_climb_recommended": False,
            "initial_fl": planned_fl,
            "step_fl": planned_fl,
            "step_at_frac": None,
            "est_fuel_saved_kg": 0,
            "buffet_ceiling_fl_at_step": buffet_mid["max_fl_buffet"],
            "summary": f"Constant FL{planned_fl} optimal (leg {route_dist_nm:.0f} NM, 1.3g max FL{buffet_mid['max_fl_buffet']})",
        }

    mid_opt_fl = min(max_fl_aerodynamic, int(buffet_mid["opt_fl_dynamic"]) or (opt_fl + round((0.86 - weight_ratio) * 80)))
    wind_bonus_kt = 0.0
    if levels_by_fl and str(candidate_step_fl) in levels_by_fl and str(planned_fl) in levels_by_fl:
        from aeroflow.adapters.open_meteo import project_wind_on_track

        def _avg_c(samples: List[Dict[str, Any]]) -> float:
            if not samples:
                return avg_wind_kt
            mid = samples[len(samples) // 2 :]
            return sum(project_wind_on_track(s["wind_dir_deg"], s["wind_speed_kt"], track_deg) for s in mid) / len(mid)

        wind_bonus_kt = _avg_c(levels_by_fl[str(candidate_step_fl)]) - _avg_c(levels_by_fl[str(planned_fl)])

    second_half_hr = max(0.5, (route_dist_nm * 0.52) / max(440.0 + avg_wind_kt, 280.0))
    base_hr_burn = float(perf["cruise_fuel_burn_kg_hr"])
    alt_gain_pct = 0.022 if candidate_step_fl <= mid_opt_fl + 20 else -0.005
    wind_gain_pct = wind_bonus_kt / 460.0
    net_saved_kg = round(base_hr_burn * second_half_hr * (alt_gain_pct + wind_gain_pct) - 90.0)

    if net_saved_kg > 60:
        return {
            "step_climb_recommended": True,
            "initial_fl": planned_fl,
            "step_fl": candidate_step_fl,
            "step_at_frac": 0.48,
            "est_fuel_saved_kg": net_saved_kg,
            "wind_delta_kt": round(wind_bonus_kt, 1),
            "buffet_ceiling_fl_at_step": buffet_mid["max_fl_buffet"],
            "summary": f"Step FL{planned_fl}->FL{candidate_step_fl} @ 48% leg (saves ~{net_saved_kg} kg; 1.3g max FL{buffet_mid['max_fl_buffet']})",
        }
    return {
        "step_climb_recommended": False,
        "initial_fl": planned_fl,
        "step_fl": planned_fl,
        "step_at_frac": None,
        "est_fuel_saved_kg": 0,
        "wind_delta_kt": round(wind_bonus_kt, 1),
        "buffet_ceiling_fl_at_step": buffet_mid["max_fl_buffet"],
        "summary": f"Constant FL{planned_fl} preferred (step gain {net_saved_kg:+d} kg)",
    }


def optimize_redispatch_decision_point(
    *,
    aircraft: Dict[str, Any],
    route: Dict[str, Any],
    dest1_apt: Optional[Dict[str, Any]],
    contingency_pct: float,
    std_trip_kg: float,
    altn2_fuel_kg: float,
    final_reserve_kg: float,
    dest1_wx_ok: bool = True,
    dest1_wind_comp_kt: Optional[float] = None,
    dest1_altn_dist_nm: float = 160.0,
) -> Dict[str, Any]:
    """
    CCAR-121.631 / OpSpec B044 Dynamic Redispatch Decision Point (DP) Optimizer.

    Sweeps every eligible enroute waypoint along the flight track (typically 45%..88% of total route)
    as candidate Decision Points (DP). Auto-invalidates redispatch if DEST_1 weather/NOTAM/runway
    fails legal minima (`dest1_wx_ok=False`).
    """
    navlog = route.get("navlog") or []
    total_dist_nm = max(1.0, float(route.get("route_dist_nm", 1.0)))
    base_burn_hr = float(aircraft["performance"]["cruise_fuel_burn_kg_hr"])
    tas_kt = max(360.0, float(route.get("cruise_tas_kt", route.get("cruise_gs_kt", 460.0))))
    avg_wind_kt = float(dest1_wind_comp_kt) if dest1_wind_comp_kt is not None else float(route.get("avg_wind_comp_kt", 0.0))
    gs_dest1_kt = max(290.0, tas_kt + avg_wind_kt * 0.85)
    cont_rate = max(0.05, float(contingency_pct))

    # Standard non-redispatch baseline takeoff fuel
    std_total_req = std_trip_kg + std_trip_kg * cont_rate + altn2_fuel_kg + final_reserve_kg

    if not dest1_wx_ok:
        return {
            "optimized": False,
            "reason": "B044 Redispatch invalidated: initial destination (DEST_1) weather/NOTAM/runway below legal minima; reverted to standard dispatch",
            "optimal_dp_fix": None,
            "optimal_dp_frac": 1.0,
            "dp_dist_from_dep_nm": 0.0,
            "effective_contingency_frac": 1.0,
            "required_takeoff_fuel_kg": round(std_total_req),
            "fuel_saved_kg": 0,
            "candidates_evaluated": 0,
        }

    if not dest1_apt or "lat" not in dest1_apt or "lon" not in dest1_apt or not dest1_apt.get("icao"):
        return {
            "optimized": False,
            "reason": "CCAR-121.631 / B044 requires an explicit legal initial destination (DEST_1); redispatch rejected",
            "optimal_dp_fix": None,
            "optimal_dp_frac": 1.0,
            "dp_dist_from_dep_nm": 0.0,
            "effective_contingency_frac": 1.0,
            "required_takeoff_fuel_kg": round(std_total_req),
            "fuel_saved_kg": 0,
            "candidates_evaluated": 0,
        }

    if len(navlog) < 3 or total_dist_nm < 1200.0:
        return {
            "optimized": False,
            "reason": "Route too short or insufficient waypoints for B044 Redispatch DP optimization",
            "optimal_dp_fix": None,
            "optimal_dp_frac": 1.0,
            "dp_dist_from_dep_nm": 0.0,
            "effective_contingency_frac": 1.0,
            "required_takeoff_fuel_kg": round(std_total_req),
            "fuel_saved_kg": 0,
            "candidates_evaluated": 0,
        }

    dest1_icao = str(dest1_apt["icao"]).upper()
    best: Optional[Dict[str, Any]] = None
    candidates: List[Dict[str, Any]] = []

    for wp in navlog[1:-1]:
        cum_nm = float(wp.get("cum_nm", wp.get("cum_dist_nm", 0.0)))
        frac = cum_nm / total_dist_nm
        if frac < 0.42 or frac > 0.90:
            continue

        trip_to_dp = std_trip_kg * frac
        trip_dp_to_dest2 = std_trip_kg * (1.0 - frac)
        cont_dp_dest2 = max(350.0, trip_dp_to_dest2 * cont_rate)
        req_to_dest2 = trip_to_dp + trip_dp_to_dest2 + cont_dp_dest2 + altn2_fuel_kg + final_reserve_kg

        # Wind-adjusted diversion leg DP -> DEST_1 using waypoint local wind if available
        wp_wind = float(wp.get("wind_comp_kt", avg_wind_kt))
        gs_div = max(290.0, tas_kt + wp_wind * 0.70)
        d_dp_dest1_nm = haversine_nm(
            float(wp["lat"]), float(wp["lon"]),
            float(dest1_apt["lat"]), float(dest1_apt["lon"]),
        ) * 1.03

        trip_dp_dest1 = (d_dp_dest1_nm / gs_div) * base_burn_hr + 240.0
        cont_to_dest1 = max(350.0, (trip_to_dp + trip_dp_dest1) * min(cont_rate, 0.05))
        # Real DEST_1 alternate fuel from dest1_altn_dist_nm + approach burn (instead of static 0.72 * altn2)
        altn1_fuel = max(900.0, (dest1_altn_dist_nm / max(300.0, gs_dest1_kt * 0.82)) * base_burn_hr + 380.0)
        req_to_dest1 = trip_to_dp + trip_dp_dest1 + cont_to_dest1 + altn1_fuel + final_reserve_kg

        governing_req = max(req_to_dest2, req_to_dest1)
        governing_leg = "DEST_2_CONTINUATION" if req_to_dest2 >= req_to_dest1 else "DEST_1_DIVERSION"
        saved_kg = round(std_total_req - governing_req)

        # Effective contingency fraction relative to full trip
        eff_cont_kg = max(350.0, governing_req - std_trip_kg - altn2_fuel_kg - final_reserve_kg)
        eff_cont_frac = max(0.25, min(1.0, eff_cont_kg / max(std_trip_kg * cont_rate, 1.0)))

        cand = {
            "dp_fix": str(wp["fix"]),
            "dp_frac": round(frac, 3),
            "cum_nm": round(cum_nm, 1),
            "cum_dist_nm": round(cum_nm, 1),
            "dist_dp_to_dest1_nm": round(d_dp_dest1_nm, 1),
            "dest1_icao": dest1_icao,
            "req_dest2_kg": round(req_to_dest2),
            "req_dest1_kg": round(req_to_dest1),
            "governing_req_kg": round(governing_req),
            "governing_leg": governing_leg,
            "fuel_saved_kg": max(0, saved_kg),
            "effective_contingency_frac": round(eff_cont_frac, 3),
            "min_fob_at_dp_kg": round(governing_req - trip_to_dp),
        }
        candidates.append(cand)
        if best is None or cand["governing_req_kg"] < best["governing_req_kg"]:
            best = cand

    if not best:
        # Fail-closed: NEVER reduce contingency fuel when no feasible DP exists!
        return {
            "optimized": False,
            "reason": "No enroute waypoint fell in 42%..90% DP search window; full 100% contingency retained",
            "optimal_dp_fix": None,
            "optimal_dp_frac": 1.0,
            "dp_dist_from_dep_nm": 0.0,
            "effective_contingency_frac": 1.0,
            "required_takeoff_fuel_kg": round(std_total_req),
            "fuel_saved_kg": 0,
            "candidates_evaluated": 0,
        }

    return {
        "optimized": True,
        "standard_ref": "CCAR-121.631 / OpSpec B044 Dynamic DP Sweep",
        "optimal_dp_fix": best["dp_fix"],
        "optimal_dp_frac": best["dp_frac"],
        "dp_dist_from_dep_nm": best["cum_nm"],
        "dest1_icao": best["dest1_icao"],
        "dist_dp_to_dest1_nm": best["dist_dp_to_dest1_nm"],
        "min_fob_at_dp_kg": best["min_fob_at_dp_kg"],
        "governing_leg": best["governing_leg"],
        "effective_contingency_frac": best["effective_contingency_frac"],
        "required_takeoff_fuel_kg": best["governing_req_kg"],
        "fuel_saved_kg": best["fuel_saved_kg"],
        "candidates_evaluated": len(candidates),
        "candidates": candidates,
    }


def evaluate_tankering(
    *,
    dep_fuel_price_usd_kg: float,
    dest_fuel_price_usd_kg: float,
    eet_min: float,
    burn_sensitivity_per_1000kg: float,
    max_tanker_margin_kg: float,
) -> Dict[str, Any]:
    """
    Economic fuel tankering solver:
    Carry extra fuel from DEP only when (dest_price - dep_price) exceeds extra weight-induced burn cost.
    """
    if dep_fuel_price_usd_kg <= 0 or dest_fuel_price_usd_kg <= dep_fuel_price_usd_kg or max_tanker_margin_kg < 200:
        return {
            "recommended": False,
            "tanker_fuel_kg": 0,
            "carry_burn_penalty_kg": 0,
            "net_savings_usd": 0.0,
            "break_even_ratio": 1.0,
        }
    flight_hr = max(0.3, eet_min / 60.0)
    carry_burn_frac = min(0.45, flight_hr * max(0.025, burn_sensitivity_per_1000kg * 1.15))
    break_even_ratio = round(1.0 / max(1.0 - carry_burn_frac, 0.2), 3)
    actual_ratio = dest_fuel_price_usd_kg / dep_fuel_price_usd_kg

    if actual_ratio <= break_even_ratio:
        return {
            "recommended": False,
            "tanker_fuel_kg": 0,
            "carry_burn_penalty_kg": 0,
            "net_savings_usd": 0.0,
            "break_even_ratio": break_even_ratio,
        }

    tanker_kg = round(min(max_tanker_margin_kg, 4500.0))
    extra_burn_kg = round(tanker_kg * carry_burn_frac)
    delivered_kg = max(0, tanker_kg - extra_burn_kg)
    net_savings = round(delivered_kg * dest_fuel_price_usd_kg - tanker_kg * dep_fuel_price_usd_kg, 2)
    return {
        "recommended": net_savings > 40.0,
        "tanker_fuel_kg": tanker_kg if net_savings > 40.0 else 0,
        "carry_burn_penalty_kg": extra_burn_kg if net_savings > 40.0 else 0,
        "net_savings_usd": net_savings if net_savings > 40.0 else 0.0,
        "break_even_ratio": break_even_ratio,
    }


def solve_iterative_fuel_plan(
    *,
    aircraft: Dict[str, Any],
    route: Dict[str, Any],
    alternate_required: bool,
    est_zfw_kg: float,
    contingency_pct: float,
    extra_fuel_kg: float,
    taxi_extra_min: float,
    altn_eet_override_min: Optional[float] = None,
    step_climb_saving_kg: float = 0.0,
    redispatch_contingency_frac: float = 1.0,
    isolated_aerodrome: bool = False,
    apu_ground_min: float = 25.0,
    fuel_temp_c: float = 15.0,
    trim_tank_drag_saving_pct: float = 0.0,
    final_reserve_min: int = 30,
    domestic_cruise_reserve: bool = False,
) -> Dict[str, Any]:
    """
    Fixed-point iterative fuel solver (v8.0) accounting for:
    - Live 2,000-ft altitude-step `integrate_climb_descent_profile` (replacing static scalars)
    - Tail-specific Performance Factor (PF) + ISA temperature SFC sensitivity + Trim Tank cruise drag savings
    - Weight-to-burn feedback + multi-step climb savings preserved in 4D leg integration
    - CCAR-121.643 Domestic 45-min cruise reserve vs ICAO/CCAR-121.645 International 30-min holding reserve
      (dynamically scaled by forecasted landing mass)
    - Temperature-dependent Jet A-1 density & volumetric tank limit enforcement
    """
    perf = aircraft["performance"]
    lim = aircraft["limits"]
    eff = aircraft["effective"]

    ref_mass = float(perf["ref_cruise_mass_kg"])
    sens = float(perf["burn_sensitivity_per_1000kg"])
    base_burn_hr = float(perf["cruise_fuel_burn_kg_hr"])
    hold_burn_hr = float(perf["holding_fuel_kg_hr"])
    pf_mult = 1.0 + float(eff.get("performance_factor_pct", 0.0)) / 100.0
    trim_mult = max(0.97, 1.0 - max(0.0, float(trim_tank_drag_saving_pct)) / 100.0)
    isa_dev_c = float(route.get("isa_dev_c", 0.0))
    # Jet engine SFC & TAS-Mach sensitivity to high-altitude ISA deviation (~+0.32% burn per +1°C ΔISA)
    isa_burn_mult = max(0.94, min(1.09, 1.0 + 0.0032 * isa_dev_c))
    mel_burn_mult = float(eff["cruise_burn_multiplier"]) * pf_mult * trim_mult * isa_burn_mult
    ci_fl_mult = float(route["ci_fl_burn_mult"])

    climb_wind_kt = float(route.get("climb_wind_comp_kt", route.get("wind_comp_kt", 0.0)))
    descent_wind_kt = float(route.get("descent_wind_comp_kt", route.get("wind_comp_kt", 0.0)))
    target_fl = int(route.get("effective_fl", lim.get("opt_cruise_fl", 350)))
    dep_elev_ft = float((route.get("dep") or {}).get("elev_ft", 0.0))
    dest_elev_ft = float((route.get("dest") or {}).get("elev_ft", 0.0))

    # Live 2,000-ft stepped climb/descent integration (re-evaluated dynamically inside TOW convergence loop)
    last_cd_mass = max(est_zfw_kg + 4000.0, ref_mass * 0.95)
    cd_prof = integrate_climb_descent_profile(
        aircraft=aircraft,
        start_mass_kg=last_cd_mass,
        cruise_fl=target_fl,
        dep_elev_ft=dep_elev_ft,
        dest_elev_ft=dest_elev_ft,
        isa_dev_c=isa_dev_c,
        climb_wind_kt=climb_wind_kt,
        descent_wind_kt=descent_wind_kt,
    )
    mel_pf_mult = float(eff["cruise_burn_multiplier"]) * pf_mult
    climb_fuel = float(cd_prof["climb_fuel_kg"]) * mel_pf_mult
    descent_fuel = float(cd_prof["descent_fuel_kg"]) * mel_pf_mult
    cruise_hr = float(route["cruise_min"]) / 60.0
    altn_eet_min = float(altn_eet_override_min if altn_eet_override_min is not None else route["altn_eet_min"])
    altn_hr = altn_eet_min / 60.0 if (alternate_required and not isolated_aerodrome) else 0.0

    # Dynamic Taxi + APU ground burn
    apu_hr_kg = 260.0 if float(lim["mtow_kg"]) > 150000 else 120.0
    apu_burn_kg = round((max(0.0, apu_ground_min) / 60.0) * apu_hr_kg)
    taxi_fuel = (
        float(perf["taxi_fuel_kg"])
        + float(eff["taxi_fuel_add_kg"])
        + (taxi_extra_min / 60.0) * (hold_burn_hr * 0.22)
        + apu_burn_kg * 0.35
    )

    finres_hr = max(0.5, float(final_reserve_min) / 60.0)
    if isolated_aerodrome:
        final_reserve = base_burn_hr * 2.0 * mel_burn_mult
        reserve_policy = "ISOLATED_2HR_CRUISE"
    elif domestic_cruise_reserve:
        # CCAR-121.643: 45 min at normal cruise consumption (or OpsSpecs higher floor)
        final_reserve = base_burn_hr * max(0.75, finres_hr) * mel_burn_mult
        reserve_policy = f"CCAR121_DOMESTIC_{max(45, int(final_reserve_min))}MIN_CRUISE"
    else:
        # ICAO Annex 6 / CCAR-121.645: 30 min holding at 1,500 ft above destination/alternate (with MEL/PF factor)
        final_reserve = hold_burn_hr * finres_hr * mel_pf_mult
        reserve_policy = f"ICAO_INTL_{int(final_reserve_min)}MIN_HOLD"

    min_contingency = hold_burn_hr * (5.0 / 60.0) * mel_pf_mult

    navlog = route.get("navlog") or []
    opt_fl = int(lim.get("opt_cruise_fl", 350))
    fl_pen_per_kft = float(perf.get("fl_burn_penalty_per_1000ft", 0.015))

    # P0 FIX: Normalize Cost Index using aircraft-specific ci_range (e.g. B787-9 [0, 500], not hardcoded /100!)
    ci_bounds = perf.get("ci_range") or [0, 100]
    ci_lo = int(ci_bounds[0]) if len(ci_bounds) >= 2 else 0
    ci_hi = max(ci_lo + 1, int(ci_bounds[1]) if len(ci_bounds) >= 2 else 100)
    ci_raw = max(ci_lo, min(ci_hi, float(route.get("cost_index", 35))))
    ci_frac = max(0.0, min(1.0, (ci_raw - ci_lo) / float(ci_hi - ci_lo)))

    # Econ Mach transonic drag-rise specific-range law coupled with headwind/tailwind
    avg_wind_kt = float(route.get("wind_comp_kt", 0.0))
    wind_econ_adj = max(0.985, min(1.025, 1.0 - (avg_wind_kt / 3500.0)))
    ci_only_mult = (1.0 + 0.095 * (ci_frac ** 1.35)) * wind_econ_adj
    step_at_frac = float((route.get("step_climb") or {}).get("step_at_frac") or 0.48)
    total_route_nm = max(1.0, float(route.get("route_dist_nm", 1.0)))

    def _integrate_4d_trip_fuel(
        init_tow_kg: float,
        cur_cd_prof: Dict[str, Any],
        cur_climb_fuel: float,
        cur_descent_fuel: float,
    ) -> Tuple[float, List[int], float]:
        """
        True 4D leg-by-leg variable-mass numerical fuel integration (RK2 midpoint step)
        with ISA temperature sensitivity, stepped climb/descent energy, and strict EFOB conservation
        (step-climb savings distributed across post-step cruise legs so sum(leg_burns_kg) == round(trip_kg)).
        """
        if len(navlog) < 2:
            mid_mass = init_tow_kg - 0.5 * (cur_climb_fuel + base_burn_hr * cruise_hr * ci_fl_mult * mel_burn_mult + cur_descent_fuel)
            w_mult = max(0.82, min(1.30, 1.0 + ((mid_mass - ref_mass) / 1000.0) * sens))
            total = max(400.0, cur_climb_fuel + base_burn_hr * cruise_hr * ci_fl_mult * mel_burn_mult * w_mult + cur_descent_fuel - max(0.0, step_climb_saving_kg))
            return total, [], w_mult

        m_cur = init_tow_kg
        raw_leg_burns: List[float] = [0.0]
        post_step_indices: List[int] = []
        w_mult_sum = 0.0
        w_mult_hrs = 0.0

        for idx, lg in enumerate(navlog[1:], start=1):
            phase = str(lg.get("phase", "CRZ")).upper()
            leg_hr = max(0.0, float(lg.get("leg_min", 0.0)) / 60.0)
            leg_fl = int(lg.get("fl", route.get("effective_fl", opt_fl)))
            leg_isa_c = float(lg.get("isa_dev_c", isa_dev_c))
            leg_isa_mult = max(0.94, min(1.09, 1.0 + 0.0032 * leg_isa_c)) / isa_burn_mult
            leg_cum_frac = float(lg.get("cum_nm", lg.get("cum_dist_nm", 0.0))) / total_route_nm

            w_mult_0 = max(0.82, min(1.30, 1.0 + ((m_cur - ref_mass) / 1000.0) * sens))
            if phase == "CLB":
                nom_clb_hr = max(0.15, float(cur_cd_prof["climb_time_min"]) / 60.0)
                clb_scale = max(0.65, min(1.65, leg_hr / nom_clb_hr)) if leg_hr > 0 else 1.0
                if leg_hr <= nom_clb_hr * 1.15:
                    b_leg = cur_climb_fuel * w_mult_0 * max(0.75, clb_scale ** 0.5)
                else:
                    extra_hr = leg_hr - nom_clb_hr
                    fl_mult = 1.0 + fl_pen_per_kft * (abs(leg_fl - opt_fl) / 10.0)
                    b_leg = cur_climb_fuel * w_mult_0 + base_burn_hr * extra_hr * ci_only_mult * fl_mult * mel_burn_mult * leg_isa_mult * w_mult_0
            elif phase in ("DES", "DEST"):
                nom_des_hr = max(0.15, float(cur_cd_prof["descent_time_min"]) / 60.0)
                if leg_hr <= nom_des_hr * 1.25:
                    b_leg = cur_descent_fuel * max(0.85, w_mult_0 ** 0.5)
                else:
                    extra_hr = leg_hr - nom_des_hr
                    fl_mult = 1.0 + fl_pen_per_kft * (abs(int(route.get("effective_fl", opt_fl)) - opt_fl) / 10.0)
                    b_leg = cur_descent_fuel + base_burn_hr * extra_hr * ci_only_mult * fl_mult * mel_burn_mult * leg_isa_mult * w_mult_0
            else:
                fl_mult = 1.0 + fl_pen_per_kft * (abs(leg_fl - opt_fl) / 10.0)
                rate_0 = base_burn_hr * ci_only_mult * fl_mult * mel_burn_mult * leg_isa_mult * w_mult_0
                b_est = rate_0 * leg_hr
                m_mid = max(ref_mass * 0.55, m_cur - 0.5 * b_est)
                w_mult_mid = max(0.82, min(1.30, 1.0 + ((m_mid - ref_mass) / 1000.0) * sens))
                rate_mid = base_burn_hr * ci_only_mult * fl_mult * mel_burn_mult * leg_isa_mult * w_mult_mid
                b_leg = rate_mid * leg_hr
                w_mult_sum += w_mult_mid * leg_hr
                w_mult_hrs += leg_hr
                if leg_cum_frac >= step_at_frac:
                    post_step_indices.append(idx)

            m_cur = max(est_zfw_kg, m_cur - b_leg)
            raw_leg_burns.append(b_leg)

        raw_total = sum(raw_leg_burns)
        effective_step_save = min(max(0.0, step_climb_saving_kg), raw_total * 0.06)
        if effective_step_save > 0.0:
            target_idxs = post_step_indices if post_step_indices else [i for i in range(1, len(raw_leg_burns)) if raw_leg_burns[i] > 0]
            target_sum = sum(raw_leg_burns[i] for i in target_idxs)
            if target_sum > 1.0:
                for i in target_idxs:
                    share = effective_step_save * (raw_leg_burns[i] / target_sum)
                    raw_leg_burns[i] = max(0.0, raw_leg_burns[i] - share)

        total_burn = max(400.0, sum(raw_leg_burns))
        leg_burns = [round(b) for b in raw_leg_burns]
        # Reconcile integer rounding residual onto longest cruise leg for strict EFOB conservation
        residual = round(total_burn) - sum(leg_burns)
        if residual != 0 and len(leg_burns) > 1:
            max_idx = max(range(1, len(leg_burns)), key=lambda i: leg_burns[i])
            leg_burns[max_idx] = max(0, leg_burns[max_idx] + residual)

        avg_wm = (w_mult_sum / w_mult_hrs) if w_mult_hrs > 0 else max(0.82, min(1.30, 1.0 + ((init_tow_kg - ref_mass) / 1000.0) * sens))
        return total_burn, leg_burns, avg_wm

    trip_kg = climb_fuel + base_burn_hr * cruise_hr * ci_fl_mult * mel_burn_mult + descent_fuel - max(0.0, step_climb_saving_kg)
    altn_kg = (base_burn_hr * 0.92 * mel_burn_mult * altn_hr + 220.0) if (alternate_required and not isolated_aerodrome) else 0.0
    contingency_kg = max(min_contingency, trip_kg * contingency_pct * max(0.25, min(1.0, redispatch_contingency_frac)))

    iterations = 0
    weight_burn_mult = 1.0
    leg_burns_kg: List[int] = []
    for iterations in range(1, 10):
        takeoff_fuel = trip_kg + contingency_kg + altn_kg + final_reserve + extra_fuel_kg
        init_tow = est_zfw_kg + takeoff_fuel

        # Re-evaluate stepped climb/descent profile when TOW shifts significantly (>1,200 kg)
        if abs(init_tow - last_cd_mass) > 1200.0:
            last_cd_mass = init_tow
            cd_prof = integrate_climb_descent_profile(
                aircraft=aircraft,
                start_mass_kg=init_tow,
                cruise_fl=target_fl,
                dep_elev_ft=dep_elev_ft,
                dest_elev_ft=dest_elev_ft,
                isa_dev_c=isa_dev_c,
                climb_wind_kt=climb_wind_kt,
                descent_wind_kt=descent_wind_kt,
            )
            climb_fuel = float(cd_prof["climb_fuel_kg"]) * mel_pf_mult
            descent_fuel = float(cd_prof["descent_fuel_kg"]) * mel_pf_mult

        new_trip, leg_burns_kg, weight_burn_mult = _integrate_4d_trip_fuel(init_tow, cd_prof, climb_fuel, descent_fuel)
        # Forecasted landing-mass scaling for holding reserve (heavier landing weight = higher hold burn)
        est_lw = max(est_zfw_kg, init_tow - new_trip)
        lw_mult = max(0.85, min(1.22, 1.0 + ((est_lw - ref_mass * 0.88) / 1000.0) * sens * 0.75))
        if not isolated_aerodrome and not domestic_cruise_reserve:
            final_reserve = hold_burn_hr * finres_hr * lw_mult * mel_pf_mult
        new_altn = (base_burn_hr * 0.92 * mel_burn_mult * weight_burn_mult * altn_hr + 220.0) if (alternate_required and not isolated_aerodrome) else 0.0
        new_cont = max(min_contingency, new_trip * contingency_pct * max(0.25, min(1.0, redispatch_contingency_frac)))

        if abs(new_trip - trip_kg) < 1.5 and abs(new_cont - contingency_kg) < 1.0:
            trip_kg, altn_kg, contingency_kg = new_trip, new_altn, new_cont
            break
        trip_kg, altn_kg, contingency_kg = new_trip, new_altn, new_cont

    min_takeoff_fuel = trip_kg + contingency_kg + altn_kg + final_reserve
    takeoff_fuel = min_takeoff_fuel + extra_fuel_kg
    block_fuel = takeoff_fuel + taxi_fuel

    avg_burn_rate = max(600.0, base_burn_hr * mel_burn_mult * weight_burn_mult)
    endurance_min = round((takeoff_fuel / avg_burn_rate) * 60.0)

    # Temperature-dependent Jet A-1 volumetric tank capacity enforcement
    max_fuel_mass_kg = float(lim["max_fuel_kg"])
    max_tank_volume_l = float(lim.get("max_fuel_volume_l", max_fuel_mass_kg / 0.804))
    density = jet_a1_density_kg_l(fuel_temp_c)
    volumetric_max_kg = round(max_tank_volume_l * density)
    effective_max_fuel_kg = min(round(max_fuel_mass_kg), volumetric_max_kg)
    block_fuel_volume_l = round(block_fuel / density)
    volume_limited = volumetric_max_kg < round(max_fuel_mass_kg)
    within_tank = (block_fuel <= max_fuel_mass_kg) and (block_fuel_volume_l <= max_tank_volume_l)

    return {
        "taxi_kg": round(taxi_fuel),
        "apu_burn_kg": apu_burn_kg,
        "trip_kg": round(trip_kg),
        "contingency_kg": round(contingency_kg),
        "alternate_kg": round(altn_kg),
        "final_reserve_kg": round(final_reserve),
        "final_reserve_min": int(final_reserve_min),
        "final_reserve_policy": reserve_policy,
        "extra_kg": round(extra_fuel_kg),
        "isolated_aerodrome": isolated_aerodrome,
        "min_takeoff_fuel_kg": round(min_takeoff_fuel),
        "takeoff_fuel_kg": round(takeoff_fuel),
        "block_fuel_kg": round(block_fuel),
        "max_fuel_kg": round(effective_max_fuel_kg),
        "structural_max_fuel_kg": round(max_fuel_mass_kg),
        "fuel_temp_c": round(float(fuel_temp_c), 1),
        "fuel_density_kg_l": density,
        "block_fuel_volume_l": block_fuel_volume_l,
        "max_tank_volume_l": round(max_tank_volume_l),
        "volumetric_max_fuel_kg": volumetric_max_kg,
        "volume_limited": volume_limited,
        "within_tank_limit": within_tank,
        "endurance_min": endurance_min,
        "performance_factor_pct": float(eff.get("performance_factor_pct", 0.0)),
        "isa_burn_multiplier": round(isa_burn_mult, 4),
        "weight_burn_multiplier": round(weight_burn_mult, 4),
        "total_burn_multiplier": round(ci_fl_mult * mel_burn_mult * weight_burn_mult, 4),
        "step_climb_saving_kg": round(step_climb_saving_kg),
        "climb_descent_profile": cd_prof,
        "climb_descent_mode": "STEPPED_2000FT_INTEGRATION",
        "fuel_integration_mode": "4D_LEG_VARIABLE_MASS" if len(navlog) >= 2 else "CRUISE_BULK",
        "leg_burns_kg": leg_burns_kg,
        "convergence_iterations": iterations,
    }

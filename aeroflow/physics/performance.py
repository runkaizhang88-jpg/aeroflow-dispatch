"""
Aircraft cruise kinematics, Cost Index optimization, Step-Climb optimizer,
fixed-point iterative weight-to-burn fuel solver, Tail-Specific Performance Factor (PF),
3% ERA / Isolated Aerodrome Reserve, Fuel Tankering Economics, and CCAR-121.631 Redispatch.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


def compute_cost_index_cruise(
    perf: Dict[str, Any],
    cost_index: int,
    cruise_fl: int,
    opt_fl: int,
) -> Tuple[float, float]:
    """Map Cost Index (0..100) and FL deviation to cruise Mach and base fuel burn multiplier."""
    ci = max(0, min(100, int(cost_index)))
    frac = ci / 100.0
    mach_lrc = float(perf["mach_lrc"])
    mach_hs = float(perf["mach_high_speed"])
    mach = round(mach_lrc + (mach_hs - mach_lrc) * frac, 3)

    ci_burn_mult = 1.0 + 0.048 * (frac ** 1.35)
    fl_diff_kft = abs(cruise_fl - opt_fl) / 10.0
    fl_penalty = float(perf["fl_burn_penalty_per_1000ft"]) * fl_diff_kft
    return mach, round(ci_burn_mult * (1.0 + fl_penalty), 4)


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
    candidate_step_fl = min(max_fl, int(step_fl_override) if step_fl_override else (planned_fl + 20))

    if route_dist_nm < 850 or candidate_step_fl <= planned_fl or planned_fl >= max_fl:
        return {
            "step_climb_recommended": False,
            "initial_fl": planned_fl,
            "step_fl": planned_fl,
            "step_at_frac": None,
            "est_fuel_saved_kg": 0,
            "summary": f"Constant FL{planned_fl} optimal (leg {route_dist_nm:.0f} NM)",
        }

    mid_opt_fl = opt_fl + round((0.86 - weight_ratio) * 80)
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
            "summary": f"Step FL{planned_fl}->FL{candidate_step_fl} @ 48% leg (saves ~{net_saved_kg} kg)",
        }
    return {
        "step_climb_recommended": False,
        "initial_fl": planned_fl,
        "step_fl": planned_fl,
        "step_at_frac": None,
        "est_fuel_saved_kg": 0,
        "wind_delta_kt": round(wind_bonus_kt, 1),
        "summary": f"Constant FL{planned_fl} preferred (step gain {net_saved_kg:+d} kg)",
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
    # Carry penalty fraction over flight duration (~3.5% per hour * sensitivity ratio)
    flight_hr = max(0.3, eet_min / 60.0)
    carry_burn_frac = min(0.45, flight_hr * max(0.025, burn_sensitivity_per_1000kg * 1.15))
    # Break-even condition: dest_price * (1 - carry_burn_frac) > dep_price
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
) -> Dict[str, Any]:
    """
    Fixed-point iterative fuel solver accounting for:
    - Tail-specific Performance Factor (PF aging burn multiplier)
    - Weight-to-burn feedback + climb/descent multi-level winds
    - Step-climb savings & CCAR-121.631 Redispatch contingency
    - 3% ERA / SCF contingency or Isolated Aerodrome 2-hour cruise reserve
    - Dynamic taxi + APU burn
    """
    perf = aircraft["performance"]
    lim = aircraft["limits"]
    eff = aircraft["effective"]

    ref_mass = float(perf["ref_cruise_mass_kg"])
    sens = float(perf["burn_sensitivity_per_1000kg"])
    base_burn_hr = float(perf["cruise_fuel_burn_kg_hr"])
    hold_burn_hr = float(perf["holding_fuel_kg_hr"])
    pf_mult = 1.0 + float(eff.get("performance_factor_pct", 0.0)) / 100.0
    mel_burn_mult = float(eff["cruise_burn_multiplier"]) * pf_mult
    ci_fl_mult = float(route["ci_fl_burn_mult"])

    climb_wind_kt = float(route.get("climb_wind_comp_kt", route.get("wind_comp_kt", 0.0)))
    descent_wind_kt = float(route.get("descent_wind_comp_kt", route.get("wind_comp_kt", 0.0)))
    climb_wind_mult = max(0.90, min(1.12, 1.0 - climb_wind_kt / 900.0))
    descent_wind_mult = max(0.92, min(1.10, 1.0 - descent_wind_kt / 1100.0))

    climb_fuel = float(perf["climb_fuel_kg"]) * mel_burn_mult * climb_wind_mult
    descent_fuel = float(perf["descent_fuel_kg"]) * descent_wind_mult
    cruise_hr = float(route["cruise_min"]) / 60.0
    altn_eet_min = float(altn_eet_override_min if altn_eet_override_min is not None else route["altn_eet_min"])
    altn_hr = altn_eet_min / 60.0 if (alternate_required and not isolated_aerodrome) else 0.0

    # Dynamic Taxi + APU ground burn (~120 kg/hr narrowbody, ~260 kg/hr widebody)
    apu_hr_kg = 260.0 if float(lim["mtow_kg"]) > 150000 else 120.0
    apu_burn_kg = round((max(0.0, apu_ground_min) / 60.0) * apu_hr_kg)
    taxi_fuel = (
        float(perf["taxi_fuel_kg"])
        + float(eff["taxi_fuel_add_kg"])
        + (taxi_extra_min / 60.0) * (hold_burn_hr * 0.22)
        + apu_burn_kg * 0.35
    )

    # CCAR-121.645 Isolated Aerodrome: 2 hours normal cruise fuel in lieu of alternate + final reserve
    if isolated_aerodrome:
        final_reserve = base_burn_hr * 2.0 * mel_burn_mult
    else:
        final_reserve = hold_burn_hr * 0.5  # 30 minutes at 1500 ft holding speed

    min_contingency = hold_burn_hr * (5.0 / 60.0)  # CCAR-121 / ICAO 5-min floor

    trip_kg = climb_fuel + base_burn_hr * cruise_hr * ci_fl_mult * mel_burn_mult + descent_fuel - max(0.0, step_climb_saving_kg)
    altn_kg = (base_burn_hr * 0.92 * altn_hr + 220.0) if (alternate_required and not isolated_aerodrome) else 0.0
    contingency_kg = max(min_contingency, trip_kg * contingency_pct * max(0.35, min(1.0, redispatch_contingency_frac)))

    iterations = 0
    weight_burn_mult = 1.0
    for iterations in range(1, 10):
        takeoff_fuel = trip_kg + contingency_kg + altn_kg + final_reserve + extra_fuel_kg
        mid_cruise_mass = est_zfw_kg + takeoff_fuel - 0.5 * trip_kg
        delta_tons = (mid_cruise_mass - ref_mass) / 1000.0
        weight_burn_mult = max(0.82, min(1.30, 1.0 + delta_tons * sens))

        new_cruise_fuel = base_burn_hr * cruise_hr * ci_fl_mult * mel_burn_mult * weight_burn_mult
        new_trip = max(400.0, climb_fuel + new_cruise_fuel + descent_fuel - max(0.0, step_climb_saving_kg))
        new_altn = (base_burn_hr * 0.92 * weight_burn_mult * altn_hr + 220.0) if (alternate_required and not isolated_aerodrome) else 0.0
        new_cont = max(min_contingency, new_trip * contingency_pct * max(0.35, min(1.0, redispatch_contingency_frac)))

        if abs(new_trip - trip_kg) < 1.5 and abs(new_cont - contingency_kg) < 1.0:
            trip_kg, altn_kg, contingency_kg = new_trip, new_altn, new_cont
            break
        trip_kg, altn_kg, contingency_kg = new_trip, new_altn, new_cont

    min_takeoff_fuel = trip_kg + contingency_kg + altn_kg + final_reserve
    takeoff_fuel = min_takeoff_fuel + extra_fuel_kg
    block_fuel = takeoff_fuel + taxi_fuel

    avg_burn_rate = max(600.0, base_burn_hr * mel_burn_mult * weight_burn_mult)
    endurance_min = round((takeoff_fuel / avg_burn_rate) * 60.0)
    max_fuel_kg = float(lim["max_fuel_kg"])

    return {
        "taxi_kg": round(taxi_fuel),
        "apu_burn_kg": apu_burn_kg,
        "trip_kg": round(trip_kg),
        "contingency_kg": round(contingency_kg),
        "alternate_kg": round(altn_kg),
        "final_reserve_kg": round(final_reserve),
        "extra_kg": round(extra_fuel_kg),
        "isolated_aerodrome": isolated_aerodrome,
        "min_takeoff_fuel_kg": round(min_takeoff_fuel),
        "takeoff_fuel_kg": round(takeoff_fuel),
        "block_fuel_kg": round(block_fuel),
        "max_fuel_kg": round(max_fuel_kg),
        "within_tank_limit": block_fuel <= max_fuel_kg,
        "endurance_min": endurance_min,
        "performance_factor_pct": float(eff.get("performance_factor_pct", 0.0)),
        "weight_burn_multiplier": round(weight_burn_mult, 4),
        "total_burn_multiplier": round(ci_fl_mult * mel_burn_mult * weight_burn_mult, 4),
        "step_climb_saving_kg": round(step_climb_saving_kg),
        "convergence_iterations": iterations,
    }

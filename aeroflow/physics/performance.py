"""
Cost-Index cruise performance and iterative weight-to-burn fuel convergence solver.

Models real-world airline flight planning physics:
- Cost Index (CI 0..100) trades cruise Mach against specific fuel consumption.
- Fixed-point iteration converges Trip Fuel because carrying extra Contingency,
  Alternate, Final Reserve, and Extra fuel increases mid-cruise aircraft mass,
  which increases induced drag and hourly fuel flow.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple


def compute_cost_index_cruise(
    perf: Dict[str, Any],
    cost_index: int,
    actual_fl: int,
    opt_fl: int,
) -> Tuple[float, float]:
    """
    Return (cruise_mach, ci_and_fl_burn_multiplier) for a given Cost Index and FL.
    CI=0 approaches Long Range Cruise (LRC); CI=100 approaches high-speed cruise.
    """
    ci = max(0, min(100, int(cost_index)))
    mach_lrc = float(perf["mach_lrc"])
    mach_max = float(perf["mach_high_speed"])
    # Smooth concave schedule from LRC toward high-speed cruise
    frac = (ci / 100.0) ** 0.75
    cruise_mach = round(mach_lrc + (mach_max - mach_lrc) * frac, 3)

    # Higher CI increases fuel burn slightly above LRC (~0% at CI=0 up to ~5.5% at CI=100)
    ci_burn_mult = 1.0 + 0.055 * (ci / 100.0) ** 1.2

    # Off-optimum altitude penalty (below optimum FL increases TAS drag & SFC)
    fl_below_1000ft = max(0.0, (opt_fl - actual_fl) / 10.0)
    fl_above_1000ft = max(0.0, (actual_fl - opt_fl) / 10.0)
    fl_burn_mult = (
        1.0
        + fl_below_1000ft * float(perf["fl_burn_penalty_per_1000ft"])
        + fl_above_1000ft * 0.008
    )

    return cruise_mach, round(ci_burn_mult * fl_burn_mult, 4)


def solve_iterative_fuel_plan(
    *,
    aircraft: Dict[str, Any],
    route: Dict[str, Any],
    alternate_required: bool,
    est_zfw_kg: float,
    contingency_pct: float,
    extra_fuel_kg: float,
    taxi_extra_min: float,
    max_iterations: int = 8,
) -> Dict[str, Any]:
    """
    Converge CCAR-121 / ICAO Annex 6 fuel plan accounting for aircraft weight sensitivity.
    """
    perf = aircraft["performance"]
    lim = aircraft["limits"]
    eff = aircraft["effective"]

    ref_mass_kg = float(perf["ref_cruise_mass_kg"])
    burn_pct_per_ton = float(perf["burn_sensitivity_per_1000kg"])

    taxi_fuel = float(perf["taxi_fuel_kg"]) + float(eff["taxi_fuel_add_kg"]) + taxi_extra_min * 12.0
    final_reserve = float(perf["holding_fuel_kg_hr"]) * 0.5  # 30 min @ 1500 ft holding
    min_5min_hold = float(perf["holding_fuel_kg_hr"]) * (5.0 / 60.0)

    if alternate_required:
        altn_hr = route["altn_eet_min"] / 60.0
        alternate_fuel = (
            altn_hr * float(perf["cruise_fuel_burn_kg_hr"]) * 1.04 * float(eff["cruise_burn_multiplier"])
            + 260.0
        )
    else:
        alternate_fuel = 0.0

    cruise_hr = route["cruise_min"] / 60.0
    base_burn_mult = float(route["ci_fl_burn_mult"]) * float(eff["cruise_burn_multiplier"])
    climb_fuel = float(perf["climb_fuel_kg"]) * float(eff["cruise_burn_multiplier"])
    descent_fuel = float(perf["descent_fuel_kg"])

    # Fixed-point iteration: solve Trip Fuel <-> Mid-Cruise Gross Weight coupling
    trip_fuel = climb_fuel + cruise_hr * float(perf["cruise_fuel_burn_kg_hr"]) * base_burn_mult + descent_fuel
    iterations_used = 0
    weight_factor = 1.0

    for idx in range(1, max_iterations + 1):
        iterations_used = idx
        cont = max(trip_fuel * contingency_pct, min_5min_hold)
        landing_fuel = cont + alternate_fuel + final_reserve + extra_fuel_kg
        mid_cruise_mass = est_zfw_kg + landing_fuel + trip_fuel * 0.5
        mass_delta_tons = (mid_cruise_mass - ref_mass_kg) / 1000.0
        weight_factor = max(0.82, 1.0 + mass_delta_tons * burn_pct_per_ton)

        next_cruise_fuel = cruise_hr * float(perf["cruise_fuel_burn_kg_hr"]) * base_burn_mult * weight_factor
        next_trip = climb_fuel + next_cruise_fuel + descent_fuel
        if abs(next_trip - trip_fuel) < 1.0:
            trip_fuel = next_trip
            break
        trip_fuel = next_trip

    contingency_fuel = max(trip_fuel * contingency_pct, min_5min_hold)
    min_dispatch_tof = trip_fuel + contingency_fuel + alternate_fuel + final_reserve
    takeoff_fuel = min_dispatch_tof + extra_fuel_kg
    block_fuel = takeoff_fuel + taxi_fuel

    avg_burn_per_min = (
        float(perf["cruise_fuel_burn_kg_hr"]) * base_burn_mult * weight_factor / 60.0
    )
    endurance_min = round(takeoff_fuel / max(avg_burn_per_min, 1.0))

    return {
        "taxi_kg": round(taxi_fuel),
        "trip_kg": round(trip_fuel),
        "contingency_kg": round(contingency_fuel),
        "alternate_kg": round(alternate_fuel),
        "final_reserve_kg": round(final_reserve),
        "extra_kg": round(extra_fuel_kg),
        "min_takeoff_fuel_kg": round(min_dispatch_tof),
        "takeoff_fuel_kg": round(takeoff_fuel),
        "block_fuel_kg": round(block_fuel),
        "max_fuel_kg": int(lim["max_fuel_kg"]),
        "within_tank_limit": block_fuel <= lim["max_fuel_kg"],
        "endurance_min": endurance_min,
        "weight_burn_factor": round(weight_factor, 4),
        "total_burn_multiplier": round(base_burn_mult * weight_factor, 4),
        "convergence_iterations": iterations_used,
    }

"""Unit tests for AeroFlow aviation physics models (ISA, Geodesy, METAR/Wind, Iterative Burn, W&B)."""

from __future__ import annotations

import unittest

from aeroflow.data_store import load_aircraft
from aeroflow.physics.atmosphere import (
    density_altitude_ft,
    isa_temperature_c,
    mach_to_tas_kt,
    pressure_altitude_ft,
)
from aeroflow.physics.geodesy import haversine_nm, initial_bearing_deg
from aeroflow.physics.metar import compute_runway_wind_components, parse_metar
from aeroflow.physics.performance import compute_cost_index_cruise, solve_iterative_fuel_plan
from aeroflow.physics.weight_balance import point_in_cg_envelope, solve_weight_balance


class TestAviationPhysics(unittest.TestCase):
    def test_isa_and_mach_kinematics(self) -> None:
        self.assertAlmostEqual(isa_temperature_c(0), 15.0, places=2)
        self.assertAlmostEqual(isa_temperature_c(35000), -54.3, places=1)
        self.assertAlmostEqual(isa_temperature_c(39000), -56.5, places=2)
        tas = mach_to_tas_kt(0.78, 35000, isa_dev_c=0.0)
        self.assertTrue(440.0 <= tas <= 458.0, f"Unexpected FL350 M0.78 TAS: {tas}")
        pa = pressure_altitude_ft(1000, 1003.25)
        self.assertAlmostEqual(pa, 1273.0, places=0)
        da = density_altitude_ft(6903, 1013.25, 25.0)
        self.assertGreater(da, 9000.0)

    def test_geodesy_zbaa_to_zsss(self) -> None:
        dist = haversine_nm(40.0799, 116.6031, 31.1979, 121.3363)
        self.assertTrue(575.0 <= dist <= 595.0, f"Unexpected ZBAA-ZSSS GC dist: {dist}")
        brg = initial_bearing_deg(40.0799, 116.6031, 31.1979, 121.3363)
        self.assertTrue(150.0 <= brg <= 165.0)

    def test_runway_wind_decomposition(self) -> None:
        # Pure 90-deg crosswind: RWY 360, wind 090 @ 20G30KT
        wc = compute_runway_wind_components(360, 90, 20, 30)
        self.assertAlmostEqual(wc["headwind_kt"], 0.0, places=1)
        self.assertAlmostEqual(wc["crosswind_kt"], 20.0, places=1)
        self.assertAlmostEqual(wc["peak_crosswind_kt"], 30.0, places=1)

        parsed = parse_metar("METAR ZGGG 240800Z 11018G28KT 1400 +TSRA BKN008CB 24/22 Q1006", "DEST", 19)
        self.assertTrue(parsed["is_wet_runway"])
        self.assertTrue(parsed["has_thunderstorm"])
        self.assertEqual(parsed["vis_m"], 1400)
        self.assertGreater(parsed["wind_components"]["peak_crosswind_kt"], 25.0)

    def test_iterative_fuel_weight_sensitivity(self) -> None:
        ac = load_aircraft("B737-800")
        ac["effective"] = {"cruise_burn_multiplier": 1.0, "taxi_fuel_add_kg": 0.0}
        mach, mult = compute_cost_index_cruise(ac["performance"], 35, 350, 350)
        self.assertTrue(0.775 <= mach <= 0.802)

        route = {"cruise_min": 120.0, "altn_eet_min": 35.0, "ci_fl_burn_mult": mult}
        light = solve_iterative_fuel_plan(
            aircraft=ac, route=route, alternate_required=True, est_zfw_kg=50000.0,
            contingency_pct=0.05, extra_fuel_kg=0.0, taxi_extra_min=0.0,
        )
        heavy = solve_iterative_fuel_plan(
            aircraft=ac, route=route, alternate_required=True, est_zfw_kg=62000.0,
            contingency_pct=0.05, extra_fuel_kg=2500.0, taxi_extra_min=0.0,
        )
        self.assertGreater(heavy["trip_kg"], light["trip_kg"])
        self.assertGreaterEqual(heavy["convergence_iterations"], 2)

    def test_weight_balance_and_cg_envelope(self) -> None:
        ac = load_aircraft("B737-800")
        ac["effective"] = {"mzfw_kg": 62730, "mtow_kg": 79015, "mlw_kg": 66360}
        balanced = solve_weight_balance(
            aircraft=ac, takeoff_fuel_kg=6800, trip_fuel_kg=3800,
            pax_fwd=48, pax_mid=54, pax_aft=46, cargo_fwd_kg=1200, cargo_aft_kg=1300,
        )
        self.assertTrue(balanced["all_ok"])
        self.assertTrue(16.0 <= balanced["tow_mac"] <= 28.0)

        # Extreme forward overload must breach forward CG limit
        nose_heavy = solve_weight_balance(
            aircraft=ac, takeoff_fuel_kg=6800, trip_fuel_kg=3800,
            pax_fwd=60, pax_mid=30, pax_aft=0, cargo_fwd_kg=5800, cargo_aft_kg=0,
        )
        self.assertFalse(nose_heavy["cg_ok"])
        self.assertFalse(point_in_cg_envelope(5.0, 60000, ac["weight_balance"]["envelope_polygon"]))


if __name__ == "__main__":
    unittest.main()

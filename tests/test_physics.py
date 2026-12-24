"""Unit tests for AeroFlow aviation physics models (ISA, Geodesy, Fail-Closed METAR, Upper-Air, Fuel, W&B)."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from aeroflow.adapters.open_meteo import _interp_pressure_level, project_wind_on_track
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
from aeroflow.physics.weight_balance import (
    point_in_cg_envelope,
    solve_flight_loadsheet,
    solve_payload_manifest,
    solve_weight_balance,
)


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

    def test_runway_wind_and_valid_metar_parsing(self) -> None:
        # Pure 90-deg crosswind: RWY 360, wind 090 @ 20G30KT
        wc = compute_runway_wind_components(360, 90, 20, 30)
        self.assertAlmostEqual(wc["headwind_kt"], 0.0, places=1)
        self.assertAlmostEqual(wc["crosswind_kt"], 20.0, places=1)
        self.assertAlmostEqual(wc["peak_crosswind_kt"], 30.0, places=1)

        ref = datetime(2026, 12, 24, 8, 30, tzinfo=timezone.utc)
        parsed = parse_metar(
            "METAR ZGGG 240800Z 11018G28KT 1400 +TSRA BKN008CB 24/22 Q1006",
            role="DEST",
            runway_hdg_deg=19,
            expected_icao="ZGGG",
            reference_utc=ref,
            max_age_min=90,
        )
        self.assertTrue(parsed["is_valid"])
        self.assertEqual(parsed["data_status"], "VALID")
        self.assertTrue(parsed["is_wet_runway"])
        self.assertTrue(parsed["has_thunderstorm"])
        self.assertEqual(parsed["vis_m"], 1400)
        self.assertGreater(parsed["wind_components"]["peak_crosswind_kt"], 25.0)

        # US statute mile visibility parsing
        us_metar = parse_metar(
            "METAR KJFK 240815Z 31015KT 1 1/2SM -SN OVC012 M01/M03 A3012",
            role="DEST",
            runway_hdg_deg=314,
            expected_icao="KJFK",
            reference_utc=ref,
            max_age_min=90,
        )
        self.assertTrue(us_metar["is_valid"])
        self.assertAlmostEqual(us_metar["vis_m"], 2414, delta=10)
        self.assertTrue(us_metar["has_icing_risk"])

    def test_fail_closed_metar_validation(self) -> None:
        ref = datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc)

        # Empty / malformed -> INVALID and fail-closed vis=0, ceiling=0
        empty = parse_metar("", "DEST", 180, expected_icao="ZSSS", reference_utc=ref)
        self.assertFalse(empty["is_valid"])
        self.assertEqual(empty["data_status"], "INVALID")
        self.assertEqual(empty["vis_m"], 0)
        self.assertEqual(empty["ceiling_m"], 0)

        garbage = parse_metar("NOT A VALID METAR STRING", "DEST", 180, expected_icao="ZSSS", reference_utc=ref)
        self.assertFalse(garbage["is_valid"])
        self.assertEqual(garbage["data_status"], "INVALID")
        self.assertEqual(garbage["vis_m"], 0)

        # ICAO mismatch -> INVALID
        mismatch = parse_metar(
            "METAR ZBAA 241700Z 35010KT CAVOK 04/M06 Q1024",
            "DEST",
            180,
            expected_icao="ZSSS",
            reference_utc=ref,
        )
        self.assertFalse(mismatch["is_valid"])
        self.assertEqual(mismatch["data_status"], "INVALID")

        # Expired METAR (age 210 min > 90 min) -> EXPIRED & fail-closed vis=0
        expired = parse_metar(
            "METAR ZSSS 241400Z 02010KT CAVOK 12/06 Q1018",
            "DEST",
            180,
            expected_icao="ZSSS",
            reference_utc=ref,
            max_age_min=90,
        )
        self.assertFalse(expired["is_valid"])
        self.assertEqual(expired["data_status"], "EXPIRED")
        self.assertEqual(expired["vis_m"], 0)

        # Future clock skew (> 15 min ahead) -> INVALID
        future = parse_metar(
            "METAR ZSSS 241830Z 02010KT CAVOK 12/06 Q1018",
            "DEST",
            180,
            expected_icao="ZSSS",
            reference_utc=ref,
            max_age_min=90,
        )
        self.assertFalse(future["is_valid"])
        self.assertEqual(future["data_status"], "INVALID")

    def test_upper_air_wind_projection_and_interpolation(self) -> None:
        # Pure headwind: track 090, wind from 090 @ 40kt -> -40kt
        self.assertAlmostEqual(project_wind_on_track(90.0, 40.0, 90.0), -40.0, places=1)
        # Pure tailwind: track 090, wind from 270 @ 40kt -> +40kt
        self.assertAlmostEqual(project_wind_on_track(270.0, 40.0, 90.0), 40.0, places=1)
        # Pure crosswind: track 090, wind from 180 @ 40kt -> 0kt
        self.assertAlmostEqual(project_wind_on_track(180.0, 40.0, 90.0), 0.0, places=1)

        # Vector interpolation between 250 hPa (~FL340) and 200 hPa (~FL387) at FL350
        hourly = {
            "temperature_400hPa": [-30.0],
            "wind_speed_400hPa": [45.0],
            "wind_direction_400hPa": [270.0],
            "temperature_300hPa": [-44.0],
            "wind_speed_300hPa": [60.0],
            "wind_direction_300hPa": [270.0],
            "temperature_250hPa": [-52.0],
            "wind_speed_250hPa": [80.0],
            "wind_direction_250hPa": [270.0],
            "temperature_200hPa": [-56.0],
            "wind_speed_200hPa": [100.0],
            "wind_direction_200hPa": [270.0],
        }
        interp = _interp_pressure_level(hourly, 0, 350)
        self.assertTrue(-56.0 <= interp["oat_c"] <= -52.0)
        self.assertTrue(80.0 <= interp["wind_speed_kt"] <= 100.0)
        self.assertAlmostEqual(interp["wind_dir_deg"], 270.0, delta=1.0)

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

    def test_canonical_manifest_and_loadsheet(self) -> None:
        ac = load_aircraft("B737-800")
        ac["effective"] = {"mzfw_kg": 62730, "mtow_kg": 79015, "mlw_kg": 66360}
        manifest = solve_payload_manifest(
            aircraft=ac, pax_fwd=48, pax_mid=54, pax_aft=46,
            cargo_fwd_kg=1200, cargo_aft_kg=1300,
        )
        ls = solve_flight_loadsheet(aircraft=ac, manifest=manifest, takeoff_fuel_kg=6800, trip_fuel_kg=3800)
        self.assertEqual(ls["manifest_hash"], manifest["manifest_hash"])
        self.assertEqual(ls["zfw_kg"], manifest["zfw_kg"])
        self.assertTrue(ls["all_ok"])
        self.assertTrue(16.0 <= ls["tow_mac"] <= 28.0)

        # Extreme forward overload must breach forward CG limit
        nose_heavy = solve_weight_balance(
            aircraft=ac, takeoff_fuel_kg=6800, trip_fuel_kg=3800,
            pax_fwd=60, pax_mid=30, pax_aft=0, cargo_fwd_kg=5800, cargo_aft_kg=0,
        )
        self.assertFalse(nose_heavy["cg_ok"])
        self.assertFalse(point_in_cg_envelope(5.0, 60000, ac["weight_balance"]["envelope_polygon"]))


if __name__ == "__main__":
    unittest.main()

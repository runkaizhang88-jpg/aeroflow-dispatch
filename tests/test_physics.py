"""Unit tests for AeroFlow v2.0 aviation physics models (ISA, Geodesy, METAR/TAF, NOTAM Q-code, ATS Routing, ETP/Drift-Down, RunwayPerf, Step-Climb, Fuel, W&B)."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from aeroflow.adapters.open_meteo import _interp_pressure_level, project_wind_on_track
from aeroflow.data_store import load_aircraft, load_airports, load_navdata_with_meta
from aeroflow.physics.atmosphere import (
    density_altitude_ft,
    isa_temperature_c,
    mach_to_tas_kt,
    pressure_altitude_ft,
)
from aeroflow.physics.geodesy import haversine_nm, initial_bearing_deg
from aeroflow.physics.metar import compute_runway_wind_components, parse_metar
from aeroflow.physics.navigation import (
    build_ats_route,
    check_airspace_and_sigmets,
    compute_etp_and_driftdown,
)
from aeroflow.physics.notam import parse_single_notam, split_notam_bulletins
from aeroflow.physics.performance import (
    compute_cost_index_cruise,
    optimize_step_climb,
    solve_iterative_fuel_plan,
)
from aeroflow.physics.taf import evaluate_taf_window
from aeroflow.physics.takeoff_landing import solve_runway_performance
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

        empty = parse_metar("", "DEST", 180, expected_icao="ZSSS", reference_utc=ref)
        self.assertFalse(empty["is_valid"])
        self.assertEqual(empty["data_status"], "INVALID")
        self.assertEqual(empty["vis_m"], 0)
        self.assertEqual(empty["ceiling_m"], 0)

        garbage = parse_metar("NOT A VALID METAR STRING", "DEST", 180, expected_icao="ZSSS", reference_utc=ref)
        self.assertFalse(garbage["is_valid"])
        self.assertEqual(garbage["data_status"], "INVALID")

        mismatch = parse_metar(
            "METAR ZBAA 241700Z 35010KT CAVOK 04/M06 Q1024",
            "DEST", 180, expected_icao="ZSSS", reference_utc=ref,
        )
        self.assertFalse(mismatch["is_valid"])

        expired = parse_metar(
            "METAR ZSSS 241400Z 02010KT CAVOK 12/06 Q1018",
            "DEST", 180, expected_icao="ZSSS", reference_utc=ref, max_age_min=90,
        )
        self.assertFalse(expired["is_valid"])
        self.assertEqual(expired["data_status"], "EXPIRED")

        future = parse_metar(
            "METAR ZSSS 241830Z 02010KT CAVOK 12/06 Q1018",
            "DEST", 180, expected_icao="ZSSS", reference_utc=ref, max_age_min=90,
        )
        self.assertFalse(future["is_valid"])

    def test_taf_temporal_window_parsing(self) -> None:
        raw_taf = (
            "TAF ZSSS 241500Z 2418/2524 02010KT 8000 SCT030 "
            "TEMPO 2419/2422 1200 TSRA BKN005CB "
            "BECMG 2500/2502 04008KT CAVOK"
        )
        # ETA 24 20:00Z falls inside TEMPO 2419/2422 -> worst_vis=1200, TS=True
        eta_storm = datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)
        res_storm = evaluate_taf_window(raw_taf, eta_utc=eta_storm, window_half_hours=1.0, expected_icao="ZSSS")
        self.assertTrue(res_storm["available"])
        self.assertTrue(res_storm["valid_for_eta"])
        self.assertEqual(res_storm["worst_vis_m"], 1200)
        self.assertLessEqual(res_storm["worst_ceiling_m"], 160)
        self.assertTrue(res_storm["has_thunderstorm"])
        self.assertTrue(res_storm["is_wet_runway"])

        # ETA 25 06:00Z is well after BECMG 2500/2502 CAVOK -> clear
        eta_clear = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)
        res_clear = evaluate_taf_window(raw_taf, eta_utc=eta_clear, window_half_hours=1.0, expected_icao="ZSSS")
        self.assertTrue(res_clear["valid_for_eta"])
        self.assertGreaterEqual(res_clear["worst_vis_m"], 8000)
        self.assertFalse(res_clear["has_thunderstorm"])

        # FM + PROB40 US-style TAF
        fm_taf = "TAF KLAX 241700Z 2418/2524 25010KT P6SM SCT040 FM242100 24014KT 2SM BR OVC006 PROB40 2421/2501 1/2SM FG"
        eta_lax = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)
        res_lax = evaluate_taf_window(fm_taf, eta_utc=eta_lax, window_half_hours=1.0, expected_icao="KLAX")
        self.assertTrue(res_lax["valid_for_eta"])
        self.assertLessEqual(res_lax["worst_vis_m"], 810)  # 1/2 SM ~ 805m

    def test_notam_qcode_parsing_and_expiry(self) -> None:
        ref = datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc)
        raw = (
            "A1001/26 NOTAMN Q) ZGZU/QILAS/I/NBO/A/000/999/2324N11318E005 A) ZGGG B) 2612240000 C) 2612252359 E) RWY 02R ILS U/S\n"
            "A1002/26 NOTAMN Q) ZSHA/QMRLC/IV/NBO/A/000/999/3112N12120E005 A) ZSSS B) 2612200000 C) 2612212359 E) RWY 18L/36R CLSD\n"
            "A1003/26 NOTAMN Q) ZBPE/QRTCA/IV/BO/W/000/350/3950N11635E010 A) ZBAA B) 2612240000 C) 2612262359 E) TEMPO RESTRICTED AREA LDA 2600M"
        )
        items = split_notam_bulletins(raw)
        self.assertEqual(len(items), 3)

        p1 = parse_single_notam(items[0], ref)
        self.assertEqual(p1["qcode"], "QILAS")
        self.assertTrue(p1["ils_unserviceable"])
        self.assertFalse(p1["is_expired"])

        p2 = parse_single_notam(items[1], ref)
        self.assertEqual(p2["qcode"], "QMRLC")
        self.assertTrue(p2["is_expired"])  # Expired Dec 21 vs Dec 24

        p3 = parse_single_notam(items[2], ref)
        self.assertEqual(p3["qcode"], "QRTCA")
        self.assertTrue(p3["airspace_restricted"])
        self.assertEqual(p3["lda_override_m"], 2600)

    def test_ats_airway_dijkstra_hazards_and_antimeridian_etp(self) -> None:
        airports = load_airports()
        navdata, _ = load_navdata_with_meta()
        ats = build_ats_route(airports["ZBAA"], airports["ZSSS"], navdata)
        self.assertEqual(ats["routing_mode"], "ATS_AIRWAY_GRAPH")
        self.assertIn("A461", ats["airway_string"])
        self.assertGreaterEqual(len(ats["fixes"]), 7)
        self.assertTrue(575.0 <= ats["ats_dist_nm"] <= 620.0)

        # Synthetic SIGMET polygon crossing VMB-OBLIK
        fake_sigmet = [
            {
                "id": "SIG-TEST-1",
                "fir_id": "ZBPE",
                "hazard": "SEV_TURB",
                "base_ft": 25000,
                "top_ft": 41000,
                "polygon": [
                    {"lat": 38.5, "lon": 116.5},
                    {"lat": 38.5, "lon": 118.8},
                    {"lat": 37.5, "lon": 118.8},
                    {"lat": 37.5, "lon": 116.5},
                ],
                "raw": "SEV TURB FL250/410",
            }
        ]
        haz = check_airspace_and_sigmets(ats["fixes"], cruise_fl=350, restricted_zones=[], active_sigmets=fake_sigmet)
        self.assertFalse(haz["sigmet_clear"])
        self.assertEqual(len(haz["sigmet_hits"]), 1)

        # Trans-Pacific ZBAA -> KLAX crosses antimeridian; ETP must stay <= 180 min
        ats_pac = build_ats_route(airports["ZBAA"], airports["KLAX"], navdata)
        self.assertEqual(ats_pac["routing_mode"], "ATS_AIRWAY_GRAPH")
        self.assertIn("NOPAC", ats_pac["airway_string"])
        b789 = load_aircraft("B787-9")
        b789["effective"] = {"cruise_burn_multiplier": 1.0}
        etp = compute_etp_and_driftdown(
            fixes=ats_pac["fixes"],
            total_dist_nm=ats_pac["ats_dist_nm"],
            avg_wind_comp_kt=35.0,
            isa_dev_c=0.0,
            aircraft=b789,
            max_mora_ft=int(ats_pac["max_mora_ft"]),
            etops_rule_min=180,
            adequate_airports=airports,
        )
        self.assertTrue(etp["etops_within_rule"], f"Expected ETOPS-180 pass, got {etp['etp_divert_min']}m")
        self.assertTrue(etp["driftdown_terrain_ok"])

        # High terrain MORA 25000 ft exceeds B737 OEI drift-down ceiling
        b738 = load_aircraft("B737-800")
        b738["effective"] = {"cruise_burn_multiplier": 1.0}
        etp_mtn = compute_etp_and_driftdown(
            fixes=ats["fixes"],
            total_dist_nm=ats["ats_dist_nm"],
            avg_wind_comp_kt=0.0,
            isa_dev_c=10.0,
            aircraft=b738,
            max_mora_ft=25000,
        )
        self.assertFalse(etp_mtn["driftdown_terrain_ok"])

    def test_runway_takeoff_landing_performance_and_step_climb(self) -> None:
        airports = load_airports()
        b738 = load_aircraft("B737-800")
        b738["effective"] = {"oew_kg": 41413, "mtow_kg": 79015, "mlw_kg": 66360, "field_length_factor": 1.0}
        dry_wx = {"temp_c": 15, "qnh_hpa": 1013, "is_wet_runway": False, "wind_components": {"headwind_kt": 5, "tailwind_kt": 0}}
        hot_wx = {"temp_c": 38, "qnh_hpa": 1002, "is_wet_runway": True, "wind_components": {"headwind_kt": 0, "tailwind_kt": 6}}

        dry = solve_runway_performance(
            aircraft=b738, dep_apt=airports["ZBAA"], dest_apt=airports["ZSSS"],
            dep_wx=dry_wx, dest_wx=dry_wx, dep_surface="DRY", dest_surface="DRY",
        )
        contam = solve_runway_performance(
            aircraft=b738, dep_apt=airports["ZULS"], dest_apt=airports["ZSSS"],
            dep_wx=hot_wx, dest_wx=hot_wx, dest_notam={"lda_override_m": 2100},
            dep_surface="STANDING_WATER", dest_surface="STANDING_WATER",
            dep_slope_pct=1.0, obstacle_height_ft=900, obstacle_dist_m=3000,
        )
        self.assertLess(contam["operational_mtow_kg"], dry["operational_mtow_kg"])
        self.assertLess(contam["operational_mlw_kg"], dry["operational_mlw_kg"])
        self.assertGreater(contam["req_lda_m"], dry["req_lda_m"])
        self.assertEqual(contam["dep_surface"], "STANDING_WATER")
        self.assertEqual(contam["dest_surface"], "STANDING_WATER")

        # Step-Climb on long-haul B787-9 recommends FL350 -> FL370 with fuel savings
        b789 = load_aircraft("B787-9")
        b789["effective"] = {"max_cruise_fl": 430, "cruise_burn_multiplier": 1.0}
        step = optimize_step_climb(
            aircraft=b789, planned_fl=350, route_dist_nm=5800.0,
            est_tow_kg=232000.0, avg_wind_kt=30.0,
        )
        self.assertTrue(step["step_climb_recommended"])
        self.assertEqual(step["step_fl"], 370)
        self.assertGreater(step["est_fuel_saved_kg"], 200)

    def test_upper_air_8level_interpolation(self) -> None:
        self.assertAlmostEqual(project_wind_on_track(90.0, 40.0, 90.0), -40.0, places=1)
        self.assertAlmostEqual(project_wind_on_track(270.0, 40.0, 90.0), 40.0, places=1)
        self.assertAlmostEqual(project_wind_on_track(180.0, 40.0, 90.0), 0.0, places=1)

        hourly = {
            "temperature_850hPa": [5.0], "wind_speed_850hPa": [15.0], "wind_direction_850hPa": [260.0],
            "temperature_700hPa": [-5.0], "wind_speed_700hPa": [25.0], "wind_direction_700hPa": [265.0],
            "temperature_500hPa": [-20.0], "wind_speed_500hPa": [40.0], "wind_direction_500hPa": [270.0],
            "temperature_400hPa": [-30.0], "wind_speed_400hPa": [45.0], "wind_direction_400hPa": [270.0],
            "temperature_300hPa": [-44.0], "wind_speed_300hPa": [60.0], "wind_direction_300hPa": [270.0],
            "temperature_250hPa": [-52.0], "wind_speed_250hPa": [80.0], "wind_direction_250hPa": [270.0],
            "temperature_200hPa": [-56.0], "wind_speed_200hPa": [100.0], "wind_direction_200hPa": [270.0],
            "temperature_150hPa": [-56.5], "wind_speed_150hPa": [90.0], "wind_direction_150hPa": [270.0],
        }
        interp = _interp_pressure_level(hourly, 0, 350)
        self.assertTrue(-56.0 <= interp["oat_c"] <= -52.0)
        self.assertTrue(80.0 <= interp["wind_speed_kt"] <= 100.0)
        clb_interp = _interp_pressure_level(hourly, 0, 100)
        self.assertTrue(-5.0 <= clb_interp["oat_c"] <= 5.0)

    def test_iterative_fuel_and_canonical_loadsheet(self) -> None:
        ac = load_aircraft("B737-800")
        ac["effective"] = {"cruise_burn_multiplier": 1.0, "taxi_fuel_add_kg": 0.0, "mzfw_kg": 62730, "mtow_kg": 79015, "mlw_kg": 66360}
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

        manifest = solve_payload_manifest(
            aircraft=ac, pax_fwd=48, pax_mid=54, pax_aft=46,
            cargo_fwd_kg=1200, cargo_aft_kg=1300,
        )
        ls = solve_flight_loadsheet(aircraft=ac, manifest=manifest, takeoff_fuel_kg=6800, trip_fuel_kg=3800)
        self.assertEqual(ls["manifest_hash"], manifest["manifest_hash"])
        self.assertTrue(ls["all_ok"])

        nose_heavy = solve_weight_balance(
            aircraft=ac, takeoff_fuel_kg=6800, trip_fuel_kg=3800,
            pax_fwd=60, pax_mid=30, pax_aft=0, cargo_fwd_kg=5800, cargo_aft_kg=0,
        )
        self.assertFalse(nose_heavy["cg_ok"])
        self.assertFalse(point_in_cg_envelope(5.0, 60000, ac["weight_balance"]["envelope_polygon"]))


if __name__ == "__main__":
    unittest.main()

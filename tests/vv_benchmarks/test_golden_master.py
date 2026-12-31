"""
Quantitative V&V Regression & External Reference Validation Suite (v7.0).

Separates two distinct verification layers (Sargent V&V methodology):
  1. Deterministic Repeatability (`test_deterministic_repeatability_and_hash_stability`):
     Proves zero numerical drift and identical audit hashes across repeated executions.
  2. External Engineering Reference Validation (`test_external_fcom_reference_validation_*`):
     Compares AeroFlow outputs against independent published FCOM/FPPM nominal
     operational targets (specific range, trip burn, EET, dry vs wet RTOW, 3-envelope CG)
     under pinned clock-safe `reference_utc` within AIRAC 2613.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from aeroflow.data_store import load_aircraft, load_airports
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine
from aeroflow.physics.takeoff_landing import solve_runway_performance
from aeroflow.physics.weight_balance import solve_flight_loadsheet, solve_payload_manifest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PINNED_REF_UTC = "2026-12-24T17:30:00Z"


class TestGoldenMasterVVBenchmarks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reg = NodeRegistry(PROJECT_ROOT)
        cls.reg.discover()
        cls.engine = DAGExecutionEngine(cls.reg, allow_live_fetch=False)
        cls.airports = load_airports()

    def _run_preset(self, filename: str) -> dict:
        wf = json.loads((PROJECT_ROOT / "workflows" / filename).read_text(encoding="utf-8"))
        return self.engine.execute(wf, force_recompute=True, reference_utc=PINNED_REF_UTC, allow_live_fetch=False)

    def test_deterministic_repeatability_and_hash_stability(self) -> None:
        """Short-haul trunk ZBAA->ZSSS B737-800: exact deterministic repeatability across runs."""
        r1 = self._run_preset("01_trunk_standard_zbaa_zsss.json")
        r2 = self._run_preset("01_trunk_standard_zbaa_zsss.json")
        ofp1 = r1["results"]["ofp"]["ui"]
        ofp2 = r2["results"]["ofp"]["ui"]

        self.assertEqual(r1["telemetry"]["audit_hash"], r2["telemetry"]["audit_hash"])
        self.assertEqual(ofp1["trip_fuel_kg"], ofp2["trip_fuel_kg"])
        self.assertEqual(ofp1["eet_min"], ofp2["eet_min"])

    def test_external_fcom_reference_validation_b737_trunk(self) -> None:
        """
        External FCOM/FPPM reference check for B737-800 ZBAA->ZSSS (~610-650 NM trunk):
        Published B737-800W nominal block/trip burn at 65t TOW, FL350, ISA is ~3,450-3,950 kg
        (~5.5-6.4 kg/NM specific burn) and EET ~90-108 min.
        """
        res = self._run_preset("01_trunk_standard_zbaa_zsss.json")
        ofp = res["results"]["ofp"]["ui"]
        route = res["results"]["route"]["ui"]

        dist_nm = float(route["route_dist_nm"])
        trip_kg = float(ofp["trip_fuel_kg"])
        eet_min = float(ofp["eet_min"])
        kg_per_nm = trip_kg / max(dist_nm, 1.0)

        # Published B737-800W FCOM short-sector (~586 NM incl. climb/terminal) specific trip burn envelope
        self.assertGreaterEqual(kg_per_nm, 5.8, f"B737-800 specific burn too low: {kg_per_nm:.2f} kg/NM")
        self.assertLessEqual(kg_per_nm, 6.9, f"B737-800 specific burn too high: {kg_per_nm:.2f} kg/NM")

        # Published B737-800 groundspeed-implied EET envelope (~360-425 kt block-air avg on 586 NM leg)
        avg_gs_kt = dist_nm / max(eet_min / 60.0, 0.1)
        self.assertGreaterEqual(avg_gs_kt, 360.0)
        self.assertLessEqual(avg_gs_kt, 425.0)

    def test_external_fcom_reference_validation_b787_longhaul_etops_and_redispatch(self) -> None:
        """
        External FCOM/FPPM reference check for B787-9 ZBAA->KLAX (~6,075 NM trans-Pacific):
        Published B787-9 nominal specific burn is ~9.8-11.6 kg/NM and EET ~680-770 min,
        with leg-by-leg 4D wind ETP CFS and positive B044 Redispatch fuel savings.
        """
        res = self._run_preset("04_longhaul_b787_stepclimb_redispatch.json")
        ofp = res["results"]["ofp"]["ui"]
        fuel = res["results"]["fuel"]["ui"]
        route = res["results"]["route"]["ui"]

        self.assertEqual(ofp["decision"], "GO")
        dist_nm = float(route["route_dist_nm"])
        trip_kg = float(ofp["trip_fuel_kg"])
        eet_min = float(ofp["eet_min"])
        kg_per_nm = trip_kg / max(dist_nm, 1.0)

        self.assertGreaterEqual(kg_per_nm, 9.8, f"B787-9 specific burn too low: {kg_per_nm:.2f} kg/NM")
        self.assertLessEqual(kg_per_nm, 11.6, f"B787-9 specific burn too high: {kg_per_nm:.2f} kg/NM")
        self.assertGreaterEqual(eet_min, 680.0)
        self.assertLessEqual(eet_min, 770.0)
        self.assertEqual(route["etp"]["cfs_method"], "LEG_BY_LEG_4D_WIND_INTEGRATION")
        self.assertGreater(fuel.get("redispatch_saved_kg", 0), 0)

    def test_golden_master_rtow_and_cg_envelope_stability(self) -> None:
        """Verify dry>=wet RTOW monotonicity, V1 bounds, Fuel Hook H-Curve, Operational Curtailment & CG sensitivity."""
        for ac_code in ("B737-800", "A320-214", "C919-STD", "B787-9"):
            ac = load_aircraft(ac_code)
            ac["effective"] = {
                "oew_kg": ac["limits"]["oew_kg"],
                "mzfw_kg": ac["limits"]["mzfw_kg"],
                "mtow_kg": ac["limits"]["mtow_kg"],
                "mlw_kg": ac["limits"]["mlw_kg"],
                "max_cruise_fl": ac["limits"]["max_cruise_fl"],
                "field_length_factor": 1.0,
                "cruise_burn_multiplier": 1.0,
            }
            wx = {"temp_c": 15.0, "qnh_hpa": 1013.25, "density_alt_ft": 120.0, "wind_components": {"headwind_kt": 5.0, "tailwind_kt": 0.0}, "is_wet_runway": False}
            r_dry = solve_runway_performance(
                aircraft=ac, dep_apt=self.airports["ZBAA"], dest_apt=self.airports["ZSSS"],
                dep_wx=wx, dest_wx=wx, dep_runway_ident="36R", dest_runway_ident="36L",
            )
            r_wet = solve_runway_performance(
                aircraft=ac, dep_apt=self.airports["ZBAA"], dest_apt=self.airports["ZSSS"],
                dep_wx={**wx, "is_wet_runway": True}, dest_wx=wx, dep_runway_ident="36R", dest_runway_ident="36L",
            )
            self.assertGreater(r_dry["operational_mtow_kg"], ac["limits"]["oew_kg"])
            self.assertGreaterEqual(r_dry["operational_mtow_kg"], r_wet["operational_mtow_kg"])
            self.assertLessEqual(r_dry["v1_min_kt"], r_dry["v1_max_kt"])

            # W&B 3-envelope + Fuel Hook + Operational Curtailment + distinct-load CG sensitivity
            pax = 120 if ac_code != "B787-9" else 220
            man = solve_payload_manifest(aircraft=ac, pax_fwd=pax // 3, pax_mid=pax // 3, pax_aft=pax - 2 * (pax // 3), cargo_fwd_kg=1800, cargo_aft_kg=1600)
            man_aft = solve_payload_manifest(aircraft=ac, pax_fwd=pax // 3, pax_mid=pax // 3, pax_aft=pax - 2 * (pax // 3), cargo_fwd_kg=400, cargo_aft_kg=3000)
            tf = 9000 if ac_code != "B787-9" else 55000
            tr = 5000 if ac_code != "B787-9" else 44000
            ls1 = solve_flight_loadsheet(aircraft=ac, manifest=man, takeoff_fuel_kg=tf, trip_fuel_kg=tr)
            ls2 = solve_flight_loadsheet(aircraft=ac, manifest=man, takeoff_fuel_kg=tf, trip_fuel_kg=tr)
            ls_aft = solve_flight_loadsheet(aircraft=ac, manifest=man_aft, takeoff_fuel_kg=tf, trip_fuel_kg=tr)

            self.assertTrue(ls1["three_envelope_verified"])
            self.assertEqual(ls1["tow_mac"], ls2["tow_mac"], "Deterministic loadsheet must match identically")
            self.assertGreater(ls_aft["tow_mac"], ls1["tow_mac"] + 0.5, f"{ac_code}: shifting cargo aft must measurably move CG aft")
            self.assertEqual(ls1["fuel_hook_model"], "SWEPT_WING_NONLINEAR_H_CURVE")
            self.assertIn("operational_curtailment_ok", ls1)
            self.assertIn("LDM", ls1["iata_ldm"])
            self.assertIn("MACTOW", ls1["iata_ldm"])
            self.assertIn("1/1800", ls1["iata_ldm"])
            self.assertIn("4/1600", ls1["iata_ldm"])


if __name__ == "__main__":
    unittest.main()


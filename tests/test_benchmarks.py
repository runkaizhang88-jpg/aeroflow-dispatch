"""
Commercial OFP Reference Benchmark Validation Suite.

Compares AeroFlow v2.0 end-to-end physics outputs (ATS route distance, EET, trip/block fuel,
and operational CG %MAC) against published Boeing/Airbus FCOM & commercial dispatch OFP
envelopes across 4 canonical narrow-body and wide-body mission profiles, plus aerodynamic
monotonicity verification.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any, Dict

from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_preset(name: str) -> Dict[str, Any]:
    with (PROJECT_ROOT / "workflows" / name).open("r", encoding="utf-8") as f:
        return json.load(f)


class TestCommercialOFPBenchmarks(unittest.TestCase):
    """Benchmark AeroFlow OFP outputs against published industry dispatch reference bands."""

    def setUp(self) -> None:
        self.registry = NodeRegistry(PROJECT_ROOT)
        self.registry.discover()
        self.engine = DAGExecutionEngine(self.registry, allow_live_fetch=False)

    def test_benchmark_b737_800_zbaa_zsss_trunk(self) -> None:
        """
        Reference Benchmark: Boeing 737-800W (CFM56-7B26), ZBAA -> ZSSS (W40 A461 B208),
        ~148 PAX + 2.5t cargo, FL350, CI 35, light headwind (-15 kt).
        Industry OFP reference envelope:
          - Airway Distance: 580 – 630 NM (GC 583 NM)
          - Still-air / light headwind EET: 80 – 102 min (01:20 – 01:42)
          - Trip Fuel: 3,200 – 4,050 kg (typical ~3,550 kg ± 10%)
          - Operational TOW CG: 16% – 28% MAC
        """
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        res = self.engine.execute(wf, force_recompute=True)
        ofp = res["results"]["ofp"]["ui"]
        self.assertEqual(ofp["decision"], "GO")
        self.assertTrue(580.0 <= ofp["route_dist_nm"] <= 630.0, f"dist={ofp['route_dist_nm']}")
        self.assertTrue(80 <= ofp["eet_min"] <= 102, f"eet={ofp['eet_min']}")
        self.assertTrue(3200 <= ofp["trip_fuel_kg"] <= 4050, f"trip={ofp['trip_fuel_kg']}")
        self.assertTrue(16.0 <= ofp["tow_mac"] <= 28.0, f"cg={ofp['tow_mac']}")

    def test_benchmark_a320_214_zbaa_zggg_medium_haul(self) -> None:
        """
        Reference Benchmark: Airbus A320-214 (CFM56-5B4), ZBAA -> ZGGG (A461 W45),
        ~155 PAX, FL350, zero wind, CI 30.
        Industry OFP reference envelope:
          - Airway Distance: 1,020 – 1,100 NM (GC 1,015 NM)
          - EET: 140 – 168 min
          - Trip Fuel: 5,500 – 6,850 kg (~2,350–2,550 kg/hr average)
        """
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        for n in wf["nodes"]:
            if n["id"] == "ac":
                n["params"]["aircraft_code"] = "A320-214"
            elif n["id"] == "sched":
                n["params"]["dest_icao"] = "ZGGG"
                n["params"]["altn_icao"] = "ZGSZ"
                n["params"]["wind_comp_kt"] = 0
                n["params"]["cost_index"] = 30
            elif n["id"] == "wx":
                n["params"]["dest_metar"] = "METAR ZGGG 241700Z 02008KT CAVOK 18/10 Q1016 NOSIG"
                n["params"]["altn_metar"] = "METAR ZGSZ 241700Z 03008KT CAVOK 19/11 Q1016 NOSIG"
        res = self.engine.execute(wf, force_recompute=True)
        ofp = res["results"]["ofp"]["ui"]
        self.assertEqual(ofp["decision"], "GO")
        self.assertTrue(1020.0 <= ofp["route_dist_nm"] <= 1100.0, f"dist={ofp['route_dist_nm']}")
        self.assertTrue(140 <= ofp["eet_min"] <= 168, f"eet={ofp['eet_min']}")
        self.assertTrue(5500 <= ofp["trip_fuel_kg"] <= 6850, f"trip={ofp['trip_fuel_kg']}")

    def test_benchmark_c919_zbaa_zuuu_western_corridor(self) -> None:
        """
        Reference Benchmark: COMAC C919-STD (LEAP-1C), ZBAA -> ZUUU (A461 G212 B213),
        FL350, CI 30, light headwind.
        Industry OFP reference envelope:
          - Airway Distance: 830 – 900 NM (GC 820 NM)
          - EET: 118 – 145 min
          - Trip Fuel: 4,300 – 5,600 kg
        """
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        for n in wf["nodes"]:
            if n["id"] == "ac":
                n["params"]["aircraft_code"] = "C919-STD"
            elif n["id"] == "sched":
                n["params"]["dest_icao"] = "ZUUU"
                n["params"]["altn_icao"] = "ZUCK"
                n["params"]["wind_comp_kt"] = -15
            elif n["id"] == "wx":
                n["params"]["dest_metar"] = "METAR ZUUU 241700Z 02006KT CAVOK 10/06 Q1020 NOSIG"
                n["params"]["altn_metar"] = "METAR ZUCK 241700Z 01005KT CAVOK 11/07 Q1020 NOSIG"
        res = self.engine.execute(wf, force_recompute=True)
        ofp = res["results"]["ofp"]["ui"]
        self.assertEqual(ofp["decision"], "GO")
        self.assertTrue(830.0 <= ofp["route_dist_nm"] <= 900.0, f"dist={ofp['route_dist_nm']}")
        self.assertTrue(118 <= ofp["eet_min"] <= 145, f"eet={ofp['eet_min']}")
        self.assertTrue(4300 <= ofp["trip_fuel_kg"] <= 5600, f"trip={ofp['trip_fuel_kg']}")

    def test_benchmark_b787_9_zbaa_klax_transpacific_stepclimb_redispatch(self) -> None:
        """
        Reference Benchmark: Boeing 787-9 (GEnx-1B74), ZBAA -> KLAX (NOPAC ~6,075 NM),
        270 PAX + 11t cargo, FL350 -> FL370 Step-Climb, +45 kt Pacific jetstream tailwind,
        CCAR-121.631 Redispatch enabled.
        Industry OFP reference envelope:
          - Airway Distance: 5,800 – 6,250 NM
          - Eastbound EET (+45kt tailwind): 670 – 775 min (11h10m – 12h55m)
          - Trip Fuel: 57,000 – 71,000 kg (~5.0–5.8 t/hr average burn)
          - Redispatch + Step-Climb materially reduces Block Fuel vs Constant-FL Standard
        """
        wf = _load_preset("04_longhaul_b787_stepclimb_redispatch.json")
        res_opt = self.engine.execute(wf, force_recompute=True)
        ofp_opt = res_opt["results"]["ofp"]["ui"]
        self.assertEqual(ofp_opt["decision"], "GO")
        self.assertTrue(5800.0 <= ofp_opt["route_dist_nm"] <= 6250.0, f"dist={ofp_opt['route_dist_nm']}")
        self.assertTrue(670 <= ofp_opt["eet_min"] <= 775, f"eet={ofp_opt['eet_min']}")
        self.assertTrue(57000 <= ofp_opt["trip_fuel_kg"] <= 71000, f"trip={ofp_opt['trip_fuel_kg']}")

        # Compare against Constant FL + No Redispatch baseline
        wf_base = copy.deepcopy(wf)
        for n in wf_base["nodes"]:
            if n["id"] == "route":
                n["params"]["enable_step_climb"] = False
            elif n["id"] == "fuel":
                n["params"]["enable_redispatch"] = False
        res_base = self.engine.execute(wf_base, force_recompute=True)
        ofp_base = res_base["results"]["ofp"]["ui"]
        self.assertGreater(ofp_base["block_fuel_kg"], ofp_opt["block_fuel_kg"] + 3000)

    def test_aerodynamic_monotonicity_laws(self) -> None:
        """Verify fundamental physical sensitivities: headwind & higher Cost Index."""
        wf_tail = _load_preset("01_trunk_standard_zbaa_zsss.json")
        wf_head = copy.deepcopy(wf_tail)
        wf_fast = copy.deepcopy(wf_tail)

        for n in wf_tail["nodes"]:
            if n["id"] == "sched":
                n["params"]["wind_comp_kt"] = 40
                n["params"]["cost_index"] = 10
        for n in wf_head["nodes"]:
            if n["id"] == "sched":
                n["params"]["wind_comp_kt"] = -40
                n["params"]["cost_index"] = 10
        for n in wf_fast["nodes"]:
            if n["id"] == "sched":
                n["params"]["wind_comp_kt"] = 40
                n["params"]["cost_index"] = 90

        r_tail = self.engine.execute(wf_tail, force_recompute=True)["results"]["ofp"]["ui"]
        r_head = self.engine.execute(wf_head, force_recompute=True)["results"]["ofp"]["ui"]
        r_fast = self.engine.execute(wf_fast, force_recompute=True)["results"]["ofp"]["ui"]

        # Headwind strictly increases both EET and Trip Fuel
        self.assertGreater(r_head["eet_min"], r_tail["eet_min"])
        self.assertGreater(r_head["trip_fuel_kg"], r_tail["trip_fuel_kg"])

        # Higher Cost Index increases Mach (faster or equal EET) and raises fuel burn
        self.assertGreater(r_fast["cruise_mach"], r_tail["cruise_mach"])
        self.assertLessEqual(r_fast["eet_min"], r_tail["eet_min"])
        self.assertGreater(r_fast["trip_fuel_kg"], r_tail["trip_fuel_kg"])


if __name__ == "__main__":
    unittest.main()

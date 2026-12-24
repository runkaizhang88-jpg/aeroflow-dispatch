"""Integration tests for DAG kernel, fail-closed safety gates, shared ZFW truth, dual-alternate gate, and provenance caching."""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from aeroflow.engine.layout import compute_layered_layout
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, GraphValidationError
from aeroflow.nodes.release_gate import ReleaseGateNode

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_preset(filename: str) -> dict:
    with (PROJECT_ROOT / "workflows" / filename).open("r", encoding="utf-8") as f:
        return json.load(f)


class TestDAGAndSafetyInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = NodeRegistry(PROJECT_ROOT)
        self.registry.discover()
        self.engine = DAGExecutionEngine(self.registry, allow_live_fetch=False)

    def test_plugin_discovery_14_modules(self) -> None:
        schema = self.registry.schemas()
        self.assertEqual(schema["errors"], [])
        self.assertEqual(len(schema["nodes"]), 14)
        node_types = {n["node_type"] for n in schema["nodes"]}
        self.assertIn("PayloadManifest", node_types)
        self.assertIn("UpperAirGrid", node_types)

    def test_standard_trunk_and_incremental_cache(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        res = self.engine.execute(wf, force_recompute=True)
        self.assertEqual(res["telemetry"]["executed_count"], 12)
        self.assertEqual(res["telemetry"]["cached_count"], 0)
        self.assertEqual(res["results"]["gate"]["ui"]["decision"], "GO")
        self.assertGreaterEqual(len(res["results"]["ofp"]["ui"]["navlog"]), 5)
        self.assertGreaterEqual(len(res["provenance_ledger"]), 4)

        # Toggle MEL modifier ON: upstream 5 nodes (sched, ac, wx, ntm, altn) must resolve from cache
        wf_mel = copy.deepcopy(wf)
        for n in wf_mel["nodes"]:
            if n["id"] == "mel":
                n["params"]["enabled"] = True
        res2 = self.engine.execute(wf_mel, force_recompute=False)
        self.assertEqual(res2["telemetry"]["cached_count"], 5)
        self.assertEqual(res2["telemetry"]["executed_count"], 7)
        self.assertTrue(res2["results"]["sched"]["cache_hit"])
        self.assertTrue(res2["results"]["wx"]["cache_hit"])
        self.assertTrue(res2["results"]["ntm"]["cache_hit"])
        self.assertFalse(res2["results"]["mel"]["cache_hit"])
        self.assertEqual(res2["results"]["gate"]["ui"]["decision"], "NO-GO")

    def test_fail_closed_invalid_and_expired_data_cannot_go(self) -> None:
        wf_base = load_preset("01_trunk_standard_zbaa_zsss.json")

        # 1. Malformed destination METAR -> DATA-VAL FAIL & NO-GO
        wf_bad = copy.deepcopy(wf_base)
        for n in wf_bad["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_metar"] = "GARBAGE CORRUPTED WEATHER"
        res_bad = self.engine.execute(wf_bad, force_recompute=True)
        gate_bad = res_bad["results"]["gate"]["ui"]
        self.assertEqual(gate_bad["decision"], "NO-GO")
        fail_codes = {c["code"] for c in gate_bad["checks"] if c["status"] == "FAIL"}
        self.assertIn("DATA-VAL", fail_codes)

        # 2. Expired destination METAR (241200Z vs ref 241730Z = 330m > 90m) -> DATA-VAL FAIL & NO-GO
        wf_exp = copy.deepcopy(wf_base)
        for n in wf_exp["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_metar"] = "METAR ZSSS 241200Z 02010KT CAVOK 12/06 Q1018 NOSIG"
        res_exp = self.engine.execute(wf_exp, force_recompute=True)
        gate_exp = res_exp["results"]["gate"]["ui"]
        self.assertEqual(gate_exp["decision"], "NO-GO")
        self.assertIn("DATA-VAL", {c["code"] for c in gate_exp["checks"] if c["status"] == "FAIL"})

        # 3. ICAO mismatch in METAR (ZBAA pasted into ZSSS) -> DATA-VAL FAIL & NO-GO
        wf_mis = copy.deepcopy(wf_base)
        for n in wf_mis["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_metar"] = "METAR ZBAA 241700Z 02010KT CAVOK 12/06 Q1018 NOSIG"
        res_mis = self.engine.execute(wf_mis, force_recompute=True)
        self.assertEqual(res_mis["results"]["gate"]["ui"]["decision"], "NO-GO")
        self.assertIn("DATA-VAL", {c["code"] for c in res_mis["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

        # 4. NOTAM feed UNAVAILABLE -> DATA-VAL FAIL & NO-GO
        wf_ntm = copy.deepcopy(wf_base)
        for n in wf_ntm["nodes"]:
            if n["id"] == "ntm":
                n["params"]["feed_status"] = "UNAVAILABLE"
        res_ntm = self.engine.execute(wf_ntm, force_recompute=True)
        self.assertEqual(res_ntm["results"]["gate"]["ui"]["decision"], "NO-GO")
        self.assertIn("DATA-VAL", {c["code"] for c in res_ntm["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

        # 5. Strict require_live_weather rejects MANUAL METAR -> DATA-VAL FAIL & NO-GO
        wf_strict = copy.deepcopy(wf_base)
        for n in wf_strict["nodes"]:
            if n["id"] == "gate":
                n["params"]["require_live_weather"] = True
        res_strict = self.engine.execute(wf_strict, force_recompute=True)
        self.assertEqual(res_strict["results"]["gate"]["ui"]["decision"], "NO-GO")
        self.assertIn("DATA-VAL", {c["code"] for c in res_strict["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

    def test_single_weight_truth_between_fuel_and_wb(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        res1 = self.engine.execute(wf, force_recompute=True)
        fuel1 = res1["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        wb1 = res1["results"]["wb"]["outputs"]["loadsheet"]["value"]
        self.assertEqual(fuel1["zfw_kg"], wb1["zfw_kg"])
        self.assertEqual(fuel1["manifest_hash"], wb1["manifest_hash"])

        # Increase payload in PayloadManifest -> both FuelPolicy and WeightBalance must update identically
        wf2 = copy.deepcopy(wf)
        for n in wf2["nodes"]:
            if n["id"] == "manifest":
                n["params"]["pax_fwd"] = 58
                n["params"]["cargo_fwd_kg"] = 3000
        res2 = self.engine.execute(wf2, force_recompute=False)
        fuel2 = res2["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        wb2 = res2["results"]["wb"]["outputs"]["loadsheet"]["value"]
        self.assertEqual(fuel2["zfw_kg"], wb2["zfw_kg"])
        self.assertEqual(fuel2["manifest_hash"], wb2["manifest_hash"])
        self.assertGreater(fuel2["zfw_kg"], fuel1["zfw_kg"])
        self.assertGreater(fuel2["trip_kg"], fuel1["trip_kg"])
        self.assertNotEqual(fuel2["manifest_hash"], fuel1["manifest_hash"])

        # Direct tamper check on ReleaseGate: mismatched manifest_hash must trigger DATA-SYNC FAIL
        gate_inputs = {
            "flight_task": res1["results"]["sched"]["outputs"]["flight_task"]["value"],
            "aircraft": res1["results"]["mel"]["outputs"]["aircraft"]["value"],
            "wx_data": res1["results"]["wx"]["outputs"]["wx_data"]["value"],
            "notam_data": res1["results"]["ntm"]["outputs"]["notam_data"]["value"],
            "route_nav": res1["results"]["route"]["outputs"]["route_nav"]["value"],
            "altn_policy": res1["results"]["altn"]["outputs"]["altn_policy"]["value"],
            "fuel_plan": copy.deepcopy(fuel1),
            "loadsheet": copy.deepcopy(wb1),
        }
        gate_inputs["fuel_plan"]["manifest_hash"] = "tampered_hash"
        gate_inputs["fuel_plan"]["zfw_kg"] = wb1["zfw_kg"] - 1000
        tampered = ReleaseGateNode().execute(gate_inputs, {"dispatcher_id": "TEST", "require_live_weather": False})
        self.assertEqual(tampered["compliance"]["decision"], "NO-GO")
        self.assertIn("DATA-SYNC", {c["code"] for c in tampered["compliance"]["checks"] if c["status"] == "FAIL"})

    def test_dual_alternate_hard_gate_and_furthest_fuel(self) -> None:
        # Preset 02 has storm + ILS U/S and altn2_icao="NONE" -> ALTN-GATE FAIL + MEL-WET FAIL
        wf = load_preset("02_mel_notam_storm_zbaa_zggg.json")
        res = self.engine.execute(wf, force_recompute=True)
        gate = res["results"]["gate"]["ui"]
        self.assertEqual(gate["decision"], "NO-GO")
        fail_codes = {c["code"] for c in gate["checks"] if c["status"] == "FAIL"}
        warn_codes = {c["code"] for c in gate["checks"] if c["status"] == "WARN"}
        self.assertIn("MEL-WET", fail_codes)
        self.assertIn("ALTN-GATE", fail_codes)
        self.assertIn("NTM-ILS", warn_codes)

        # Now supply valid ALTN 2 (VHHH, which is further from ZGGG than ZGSZ) + valid METAR
        wf_dual = copy.deepcopy(wf)
        for n in wf_dual["nodes"]:
            if n["id"] == "sched":
                n["params"]["altn2_icao"] = "VHHH"
            if n["id"] == "wx":
                n["params"]["altn2_metar"] = "METAR VHHH 241700Z 09010KT CAVOK 20/14 Q1014 NOSIG"
        res_dual = self.engine.execute(wf_dual, force_recompute=True)
        altn_out = res_dual["results"]["altn"]["outputs"]["altn_policy"]["value"]
        fuel_out = res_dual["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        gate_dual = res_dual["results"]["gate"]["ui"]
        self.assertTrue(altn_out["two_alternates_required"])
        self.assertTrue(altn_out["policy_legal"])
        self.assertEqual(altn_out["governing_altn_icao"], "VHHH")
        self.assertEqual(fuel_out["governing_altn_icao"], "VHHH")
        self.assertNotIn("ALTN-GATE", {c["code"] for c in gate_dual["checks"] if c["status"] == "FAIL"})

        # Expire ALTN 2 METAR -> DATA-VAL FAIL and ALTN-GATE FAIL
        wf_exp2 = copy.deepcopy(wf_dual)
        for n in wf_exp2["nodes"]:
            if n["id"] == "wx":
                n["params"]["altn2_metar"] = "METAR VHHH 241000Z 09010KT CAVOK 20/14 Q1014 NOSIG"
        res_exp2 = self.engine.execute(wf_exp2, force_recompute=True)
        fail_exp2 = {c["code"] for c in res_exp2["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"}
        self.assertIn("DATA-VAL", fail_exp2)
        self.assertIn("ALTN-GATE", fail_exp2)

    def test_whatif_parallel_branch_diff(self) -> None:
        wf = load_preset("03_whatif_branch_compare.json")
        res = self.engine.execute(wf, force_recompute=True)
        diff = res["results"]["diff"]["ui"]
        self.assertGreater(diff["deltas"]["trip_fuel_kg"], 500)
        self.assertEqual(diff["plan_a"]["decision"], "GO")
        self.assertEqual(diff["plan_b"]["decision"], "CAUTION")

    def test_provenance_clock_bucket_and_refresh_cache_invalidation(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        r1 = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        self.assertEqual(r1["telemetry"]["executed_count"], 12)

        # Same minute bucket -> 100% cache hit
        r2 = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T17:30:45Z")
        self.assertEqual(r2["telemetry"]["cached_count"], 12)
        self.assertEqual(r2["telemetry"]["executed_count"], 0)

        # Next minute bucket -> time-sensitive nodes (wx, ntm) & downstream invalidate; static nodes remain cached
        r3 = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T17:31:05Z")
        self.assertTrue(r3["results"]["sched"]["cache_hit"])
        self.assertTrue(r3["results"]["ac"]["cache_hit"])
        self.assertTrue(r3["results"]["mel"]["cache_hit"])
        self.assertTrue(r3["results"]["manifest"]["cache_hit"])
        self.assertFalse(r3["results"]["wx"]["cache_hit"])
        self.assertFalse(r3["results"]["ntm"]["cache_hit"])
        self.assertNotEqual(r1["telemetry"]["audit_hash"], r3["telemetry"]["audit_hash"])

    def test_type_mismatch_and_cycle_guards(self) -> None:
        bad_type = {
            "nodes": [
                {"id": "w", "type": "WeatherIngest", "params": {}},
                {"id": "m", "type": "MELDeviation", "params": {}},
            ],
            "edges": [{"id": "e1", "source": "w", "source_port": "wx_data", "target": "m", "target_port": "aircraft"}],
        }
        with self.assertRaises(GraphValidationError):
            self.engine.execute(bad_type, force_recompute=True)

        cyclic = {
            "nodes": [
                {"id": "m1", "type": "MELDeviation", "params": {}},
                {"id": "m2", "type": "MELDeviation", "params": {}},
            ],
            "edges": [
                {"id": "e1", "source": "m1", "source_port": "aircraft", "target": "m2", "target_port": "aircraft"},
                {"id": "e2", "source": "m2", "source_port": "aircraft", "target": "m1", "target_port": "aircraft"},
            ],
        }
        with self.assertRaises(GraphValidationError):
            self.engine.execute(cyclic, force_recompute=True)

    def test_layered_auto_layout(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        pos = compute_layered_layout(wf["nodes"], wf["edges"])
        self.assertEqual(len(pos), len(wf["nodes"]))
        self.assertLess(pos["sched"]["x"], pos["ofp"]["x"])


if __name__ == "__main__":
    unittest.main()

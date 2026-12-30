"""Integration tests for DAG kernel v2.0: 15 modules, CCAR-121 rules (TO-ALTN, Redispatch, RVSM, PBN, TAF TEMPO, Dual ALTN), fail-closed gates, and shared ZFW truth."""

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

    def test_plugin_discovery_17_modules(self) -> None:
        schema = self.registry.schemas()
        self.assertEqual(schema["errors"], [])
        self.assertEqual(len(schema["nodes"]), 17)
        node_types = {n["node_type"] for n in schema["nodes"]}
        self.assertIn("PayloadManifest", node_types)
        self.assertIn("UpperAirGrid", node_types)
        self.assertIn("RunwayPerf", node_types)
        self.assertIn("FlightWatch", node_types)
        self.assertIn("DivertDecision", node_types)

    def test_standard_trunk_and_incremental_cache(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        res = self.engine.execute(wf, force_recompute=True)
        self.assertEqual(res["telemetry"]["executed_count"], 13)
        self.assertEqual(res["telemetry"]["cached_count"], 0)
        self.assertEqual(res["results"]["gate"]["ui"]["decision"], "GO")
        self.assertEqual(len(res["results"]["gate"]["ui"]["checks"]), 18)
        self.assertGreaterEqual(len(res["results"]["ofp"]["ui"]["navlog"]), 7)
        self.assertGreaterEqual(len(res["provenance_ledger"]), 5)

        # Toggle MEL modifier ON: upstream nodes unaffected by MEL must resolve from cache
        wf_mel = copy.deepcopy(wf)
        for n in wf_mel["nodes"]:
            if n["id"] == "mel":
                n["params"]["enabled"] = True
        res2 = self.engine.execute(wf_mel, force_recompute=False)
        self.assertEqual(res2["telemetry"]["cached_count"], 5)
        self.assertEqual(res2["telemetry"]["executed_count"], 8)
        self.assertTrue(res2["results"]["sched"]["cache_hit"])
        self.assertTrue(res2["results"]["wx"]["cache_hit"])
        self.assertTrue(res2["results"]["ntm"]["cache_hit"])
        self.assertFalse(res2["results"]["mel"]["cache_hit"])
        self.assertEqual(res2["results"]["gate"]["ui"]["decision"], "NO-GO")

    def test_preset_04_b787_step_climb_redispatch_and_etops(self) -> None:
        wf = load_preset("04_longhaul_b787_stepclimb_redispatch.json")
        res = self.engine.execute(wf, force_recompute=True)
        gate = res["results"]["gate"]["ui"]
        self.assertEqual(gate["decision"], "GO", f"Unexpected fails: {[c for c in gate['checks'] if c['status'] != 'PASS']}")
        fuel = res["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        route = res["results"]["route"]["outputs"]["route_nav"]["value"]
        self.assertTrue(route["step_climb"]["step_climb_recommended"])
        self.assertGreater(fuel["step_climb_saving_kg"], 200)
        self.assertTrue(fuel["redispatch_enabled"])
        self.assertGreater(fuel["redispatch_saved_kg"], 1000)
        self.assertTrue(route["etp"]["etops_within_rule"])
        self.assertIn("rwy", res["results"])

    def test_takeoff_alternate_ccar_121_617_and_rvsm_pbn_gates(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")

        # 1. Departure below 800m visibility without Takeoff Alternate -> TO-ALTN FAIL & NO-GO
        wf_low_dep = copy.deepcopy(wf)
        for n in wf_low_dep["nodes"]:
            if n["id"] == "wx":
                n["params"]["dep_metar"] = "METAR ZBAA 241700Z 35008KT 0500 FG VV001 02/02 Q1022 NOSIG"
            if n["id"] == "sched":
                n["params"]["takeoff_altn_icao"] = "NONE"
        res_low = self.engine.execute(wf_low_dep, force_recompute=True)
        fails_low = {c["code"] for c in res_low["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"}
        self.assertIn("TO-ALTN", fails_low)

        # Supplying valid Takeoff Alternate ZBAD + good METAR clears TO-ALTN
        wf_to_ok = copy.deepcopy(wf_low_dep)
        for n in wf_to_ok["nodes"]:
            if n["id"] == "sched":
                n["params"]["takeoff_altn_icao"] = "ZBAD"
            if n["id"] == "wx":
                n["params"]["to_altn_metar"] = "METAR ZBAD 241700Z 35010KT CAVOK 04/M05 Q1022 NOSIG"
        res_to_ok = self.engine.execute(wf_to_ok, force_recompute=True)
        fails_to_ok = {c["code"] for c in res_to_ok["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"}
        self.assertNotIn("TO-ALTN", fails_to_ok)

        # 2. Non-RVSM MEL (MEL-34-11-01) at FL350 -> FL-RVSM FAIL
        wf_rvsm = copy.deepcopy(wf)
        for n in wf_rvsm["nodes"]:
            if n["id"] == "mel":
                n["params"]["mel_id"] = "MEL-34-11-01"
                n["params"]["enabled"] = True
        res_rvsm = self.engine.execute(wf_rvsm, force_recompute=True)
        fails_rvsm = {c["code"] for c in res_rvsm["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"}
        self.assertIn("FL-RVSM", fails_rvsm)

        # 3. Non-RNP1 MEL (MEL-34-36-01) on RNP1 flight -> FL-RVSM FAIL citing PBN
        wf_pbn = copy.deepcopy(wf)
        for n in wf_pbn["nodes"]:
            if n["id"] == "sched":
                n["params"]["pbn_spec"] = "RNP1"
            if n["id"] == "mel":
                n["params"]["mel_id"] = "MEL-34-36-01"
                n["params"]["enabled"] = True
        res_pbn = self.engine.execute(wf_pbn, force_recompute=True)
        fl_chk = next(c for c in res_pbn["results"]["gate"]["ui"]["checks"] if c["code"] == "FL-RVSM")
        self.assertEqual(fl_chk["status"], "FAIL")
        self.assertIn("RNP1", fl_chk["detail"])

    def test_taf_tempo_degradation_triggers_dual_alternate(self) -> None:
        # Good METAR at ZSSS, but TAF has TEMPO 0600 TSRA OVC002 inside ETA±1h -> activates Dual Alternate!
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        for n in wf["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_taf"] = "TAF ZSSS 241500Z 2417/2523 02010KT 8000 SCT030 TEMPO 2418/2422 0600 TSRA OVC002CB"
        res = self.engine.execute(wf, force_recompute=True)
        altn_out = res["results"]["altn"]["outputs"]["altn_policy"]["value"]
        self.assertTrue(altn_out["two_alternates_required"])
        fails = {c["code"] for c in res["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"}
        self.assertIn("ALTN-GATE", fails)

    def test_fail_closed_invalid_and_expired_data_cannot_go(self) -> None:
        wf_base = load_preset("01_trunk_standard_zbaa_zsss.json")

        wf_bad = copy.deepcopy(wf_base)
        for n in wf_bad["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_metar"] = "GARBAGE CORRUPTED WEATHER"
        res_bad = self.engine.execute(wf_bad, force_recompute=True)
        self.assertEqual(res_bad["results"]["gate"]["ui"]["decision"], "NO-GO")
        self.assertIn("DATA-VAL", {c["code"] for c in res_bad["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

        wf_exp = copy.deepcopy(wf_base)
        for n in wf_exp["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_metar"] = "METAR ZSSS 241200Z 02010KT CAVOK 12/06 Q1018 NOSIG"
        res_exp = self.engine.execute(wf_exp, force_recompute=True)
        self.assertIn("DATA-VAL", {c["code"] for c in res_exp["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

        wf_ntm = copy.deepcopy(wf_base)
        for n in wf_ntm["nodes"]:
            if n["id"] == "ntm":
                n["params"]["feed_status"] = "UNAVAILABLE"
        res_ntm = self.engine.execute(wf_ntm, force_recompute=True)
        self.assertIn("DATA-VAL", {c["code"] for c in res_ntm["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

        wf_strict = copy.deepcopy(wf_base)
        for n in wf_strict["nodes"]:
            if n["id"] == "gate":
                n["params"]["require_live_weather"] = True
        res_strict = self.engine.execute(wf_strict, force_recompute=True)
        self.assertIn("DATA-VAL", {c["code"] for c in res_strict["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

    def test_single_weight_truth_between_fuel_and_wb(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        res1 = self.engine.execute(wf, force_recompute=True)
        fuel1 = res1["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        wb1 = res1["results"]["wb"]["outputs"]["loadsheet"]["value"]
        self.assertEqual(fuel1["zfw_kg"], wb1["zfw_kg"])
        self.assertEqual(fuel1["manifest_hash"], wb1["manifest_hash"])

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
        self.assertGreater(fuel2["trip_kg"], fuel1["trip_kg"])

        gate_inputs = {
            "flight_task": res1["results"]["sched"]["outputs"]["flight_task"]["value"],
            "aircraft": res1["results"]["mel"]["outputs"]["aircraft"]["value"],
            "wx_data": res1["results"]["wx"]["outputs"]["wx_data"]["value"],
            "notam_data": res1["results"]["ntm"]["outputs"]["notam_data"]["value"],
            "route_nav": res1["results"]["route"]["outputs"]["route_nav"]["value"],
            "altn_policy": res1["results"]["altn"]["outputs"]["altn_policy"]["value"],
            "rwy_perf": res1["results"]["rwy"]["outputs"]["rwy_perf"]["value"],
            "fuel_plan": copy.deepcopy(fuel1),
            "loadsheet": copy.deepcopy(wb1),
        }
        gate_inputs["fuel_plan"]["manifest_hash"] = "tampered_hash"
        gate_inputs["fuel_plan"]["zfw_kg"] = wb1["zfw_kg"] - 1000
        tampered = ReleaseGateNode().execute(gate_inputs, {"dispatcher_id": "TEST", "require_live_weather": False})
        self.assertEqual(tampered["compliance"]["decision"], "NO-GO")
        self.assertIn("DATA-SYNC", {c["code"] for c in tampered["compliance"]["checks"] if c["status"] == "FAIL"})

    def test_dual_alternate_hard_gate_and_whatif_diff(self) -> None:
        wf = load_preset("02_mel_notam_storm_zbaa_zggg.json")
        res = self.engine.execute(wf, force_recompute=True)
        gate = res["results"]["gate"]["ui"]
        self.assertEqual(gate["decision"], "NO-GO")
        fail_codes = {c["code"] for c in gate["checks"] if c["status"] == "FAIL"}
        self.assertIn("MEL-WET", fail_codes)
        self.assertIn("ALTN-GATE", fail_codes)

        wf_dual = copy.deepcopy(wf)
        for n in wf_dual["nodes"]:
            if n["id"] == "sched":
                n["params"]["altn2_icao"] = "VHHH"
            if n["id"] == "wx":
                n["params"]["altn2_metar"] = "METAR VHHH 241700Z 09010KT CAVOK 20/14 Q1014 NOSIG"
        res_dual = self.engine.execute(wf_dual, force_recompute=True)
        self.assertEqual(res_dual["results"]["fuel"]["outputs"]["fuel_plan"]["value"]["governing_altn_icao"], "VHHH")
        self.assertNotIn("ALTN-GATE", {c["code"] for c in res_dual["results"]["gate"]["ui"]["checks"] if c["status"] == "FAIL"})

        wf_diff = load_preset("03_whatif_branch_compare.json")
        res_diff = self.engine.execute(wf_diff, force_recompute=True)
        diff = res_diff["results"]["diff"]["ui"]
        self.assertGreater(diff["deltas"]["trip_fuel_kg"], 400)
        self.assertEqual(diff["plan_a"]["decision"], "GO")

    def test_provenance_clock_bucket_and_graph_guards(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        r1 = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        r2 = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T17:30:45Z")
        self.assertEqual(r2["telemetry"]["cached_count"], 13)
        r3 = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T17:31:05Z")
        self.assertTrue(r3["results"]["sched"]["cache_hit"])
        self.assertFalse(r3["results"]["wx"]["cache_hit"])
        self.assertNotEqual(r1["telemetry"]["audit_hash"], r3["telemetry"]["audit_hash"])

        bad_type = {
            "nodes": [
                {"id": "w", "type": "WeatherIngest", "params": {}},
                {"id": "m", "type": "MELDeviation", "params": {}},
            ],
            "edges": [{"id": "e1", "source": "w", "source_port": "wx_data", "target": "m", "target_port": "aircraft"}],
        }
        with self.assertRaises(GraphValidationError):
            self.engine.execute(bad_type, force_recompute=True)

        pos = compute_layered_layout(wf["nodes"], wf["edges"])
        self.assertEqual(len(pos), len(wf["nodes"]))
        self.assertLess(pos["sched"]["x"], pos["ofp"]["x"])


if __name__ == "__main__":
    unittest.main()

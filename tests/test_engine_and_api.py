"""Integration tests for DAG kernel, Merkle hash cache, 12 plugins, workflows, and REST API."""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from aeroflow.api.app import (
    ExecutePayload,
    LayoutPayload,
    auto_layout,
    execute_workflow,
    favicon,
    get_nodes,
    get_workflow,
    health,
    list_workflows,
)
from aeroflow.engine.layout import compute_layered_layout
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, GraphValidationError

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_preset(filename: str) -> dict:
    with (PROJECT_ROOT / "workflows" / filename).open("r", encoding="utf-8") as f:
        return json.load(f)


class TestDAGAndWorkflows(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = NodeRegistry(PROJECT_ROOT)
        self.registry.discover()
        self.engine = DAGExecutionEngine(self.registry)

    def test_plugin_discovery(self) -> None:
        schema = self.registry.schemas()
        self.assertEqual(schema["errors"], [])
        self.assertEqual(len(schema["nodes"]), 12)

    def test_standard_trunk_and_incremental_cache(self) -> None:
        wf = load_preset("01_trunk_standard_zbaa_zsss.json")
        res = self.engine.execute(wf, force_recompute=True)
        self.assertEqual(res["telemetry"]["executed_count"], 11)
        self.assertEqual(res["telemetry"]["cached_count"], 0)
        self.assertEqual(res["results"]["gate"]["ui"]["decision"], "GO")
        self.assertGreaterEqual(len(res["results"]["ofp"]["ui"]["navlog"]), 5)

        # Toggle MEL modifier ON: upstream 5 nodes must resolve from cache
        wf_mel = copy.deepcopy(wf)
        for n in wf_mel["nodes"]:
            if n["id"] == "mel":
                n["params"]["enabled"] = True
        res2 = self.engine.execute(wf_mel, force_recompute=False)
        self.assertEqual(res2["telemetry"]["cached_count"], 5)
        self.assertEqual(res2["telemetry"]["executed_count"], 6)
        self.assertTrue(res2["results"]["sched"]["cache_hit"])
        self.assertTrue(res2["results"]["wx"]["cache_hit"])
        self.assertTrue(res2["results"]["ntm"]["cache_hit"])
        self.assertFalse(res2["results"]["mel"]["cache_hit"])
        self.assertEqual(res2["results"]["gate"]["ui"]["decision"], "NO-GO")

    def test_degraded_dual_mel_notam_storm_interception(self) -> None:
        wf = load_preset("02_mel_notam_storm_zbaa_zggg.json")
        res = self.engine.execute(wf, force_recompute=True)
        gate = res["results"]["gate"]["ui"]
        self.assertEqual(gate["decision"], "NO-GO")
        fail_codes = {c["code"] for c in gate["checks"] if c["status"] == "FAIL"}
        warn_codes = {c["code"] for c in gate["checks"] if c["status"] == "WARN"}
        self.assertIn("MEL-WET", fail_codes)
        self.assertIn("NTM-ILS", warn_codes)

    def test_whatif_parallel_branch_diff(self) -> None:
        wf = load_preset("03_whatif_branch_compare.json")
        res = self.engine.execute(wf, force_recompute=True)
        diff = res["results"]["diff"]["ui"]
        self.assertGreater(diff["deltas"]["trip_fuel_kg"], 500)
        self.assertEqual(diff["plan_a"]["decision"], "GO")
        self.assertEqual(diff["plan_b"]["decision"], "CAUTION")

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

    def test_api_handlers(self) -> None:
        self.assertEqual(health()["status"], "ok")
        self.assertEqual(favicon().status_code, 204)
        self.assertEqual(len(get_nodes()["nodes"]), 12)
        wf_list = list_workflows()["workflows"]
        self.assertEqual(len(wf_list), 3)
        wf = get_workflow(wf_list[0]["id"])
        exec_resp = execute_workflow(ExecutePayload(workflow=wf, force_recompute=True))
        self.assertTrue(exec_resp["ok"])
        layout_resp = auto_layout(LayoutPayload(nodes=wf["nodes"], edges=wf["edges"]))
        self.assertEqual(len(layout_resp), len(wf["nodes"]))


if __name__ == "__main__":
    unittest.main()

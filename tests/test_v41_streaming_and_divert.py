"""
AeroFlow Dispatch v4.1 Verification Suite:
Covers all v4.1 full-upgrade capabilities:
1. Real-time SSE Streaming Execution (`POST /api/execute/stream`), ordered lifecycle events
   (`start`, `node_start`, `node_done`, `coupled_iteration`, `final`), client cancellation
   (`ExecutionCancelledError`), and bounded node cache (`MAX_NODE_CACHE_ENTRIES`).
2. Composable In-Flight Monitoring (`FlightWatchNode`) & Multi-Criteria Diversion
   (`DivertDecisionNode`) DAG nodes: 4D navlog interpolation, MINIMUM/MAYDAY FUEL state
   machine, aligned Watch<->Divert triggers, NOTAM runway-closure disqualification,
   OEI/FL100 depressurization burn penalty, MAYDAY_NEAREST_SUITABLE fallback, and Preset 05.
3. Meteorology & Runway Micro-Precision: METAR `VRB` variable wind conservative handling +
   compound WX (`SHRASN`, `SQ`, `BCFG`) + `WND-LIM` VRB advisory, and directional
   `dest_displaced_threshold_m` deducting landing LDA only while preserving takeoff TORA.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.api.app import create_app
from aeroflow.config import AppSettings
from aeroflow.data_store import load_aircraft, load_airports
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, ExecutionCancelledError, MAX_NODE_CACHE_ENTRIES
from aeroflow.physics.metar import parse_metar
from aeroflow.physics.takeoff_landing import solve_runway_performance
from tests.test_security_and_adapters import asgi_request

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _asgi_stream_request(
    app,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    """ASGI helper matching Uvicorn streaming semantics (does not synthesize premature http.disconnect)."""
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    hdr_list = [(b"content-type", b"application/json"), (b"accept", b"text/event-stream")]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": hdr_list,
        "client": ("127.0.0.1", 50001),
        "server": ("127.0.0.1", 8765),
    }
    sent_once = False
    status_code = 500
    resp_headers: Dict[str, str] = {}
    chunks: List[bytes] = []

    async def _run():
        nonlocal sent_once, status_code
        done_ev = asyncio.Event()

        async def receive():
            nonlocal sent_once
            if not sent_once:
                sent_once = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            await done_ev.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            nonlocal status_code
            if msg["type"] == "http.response.start":
                status_code = msg["status"]
                for k, v in msg.get("headers", []):
                    resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif msg["type"] == "http.response.body":
                if msg.get("body"):
                    chunks.append(msg["body"])
                if not msg.get("more_body", False):
                    done_ev.set()

        await app(scope, receive, send)

    asyncio.run(_run())
    return status_code, resp_headers, b"".join(chunks)


def _mk_ac(code: str = "B737-800") -> dict:
    ac = dict(load_aircraft(code))
    ac["limits"] = dict(ac["limits"])
    ac["performance"] = dict(ac["performance"])
    ac["effective"] = {
        "oew_kg": ac["limits"]["oew_kg"],
        "doi": ac["weight_balance"]["doi"],
        "mzfw_kg": ac["limits"]["mzfw_kg"],
        "mtow_kg": ac["limits"]["mtow_kg"],
        "mlw_kg": ac["limits"]["mlw_kg"],
        "max_cruise_fl": ac["limits"]["max_cruise_fl"],
        "min_runway_m": ac["limits"]["min_runway_m"],
        "cruise_burn_multiplier": 1.0,
        "taxi_fuel_add_kg": 0.0,
        "field_length_factor": 1.0,
        "performance_factor_pct": 0.0,
        "forbid_wet_runway": False,
        "forbid_icing": False,
        "forbid_thunderstorm": False,
        "forbid_etops": False,
        "rvsm_capable": True,
        "etops_certified_min": 120,
        "pbn_specs": ["RNAV5", "RNAV1", "RNP1"],
    }
    ac["active_mels"] = []
    return ac


class TestV41StreamingWatchDivertAndPrecision(unittest.TestCase):
    def test_sse_streaming_endpoint_emits_ordered_events_and_matches_sync_audit_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppSettings(env="development", auth_mode="disabled", allow_live_fetch=False, data_dir=tmp)
            app = create_app(cfg)
            wf = json.loads((PROJECT_ROOT / "workflows" / "05_inflight_watch_and_divert_drill.json").read_text(encoding="utf-8"))

            # 1. Synchronous execution baseline
            st_sync, _, body_sync = asgi_request(app, "POST", "/api/execute", body={"workflow": wf, "force_recompute": True})
            self.assertEqual(st_sync, 200)
            sync_res = json.loads(body_sync.decode("utf-8"))

            # 2. SSE streaming execution
            st_sse, hdrs_sse, body_sse = _asgi_stream_request(
                app, "POST", "/api/execute/stream", body={"workflow": wf, "force_recompute": True}
            )
            self.assertEqual(st_sse, 200)
            self.assertIn("text/event-stream", hdrs_sse.get("content-type", ""))

            raw_text = body_sse.decode("utf-8")
            frames = [
                json.loads(block[len("data:"):].strip())
                for block in raw_text.split("\n\n")
                if block.strip().startswith("data:")
            ]
            event_types = [f["event"] for f in frames]
            self.assertEqual(event_types[0], "start")
            self.assertEqual(event_types[-1], "final")
            self.assertIn("node_start", event_types)
            self.assertIn("node_done", event_types)
            self.assertIn("coupled_iteration", event_types)

            final_res = frames[-1]["result"]
            self.assertEqual(final_res["telemetry"]["audit_hash"], sync_res["telemetry"]["audit_hash"])
            self.assertEqual(final_res["telemetry"]["total_nodes"], 14)

    def test_dag_engine_cancel_event_aborts_immediately_and_cache_cap_bounded(self) -> None:
        reg = NodeRegistry(PROJECT_ROOT)
        reg.discover()
        eng = DAGExecutionEngine(reg, allow_live_fetch=False)
        wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))

        cancel_ev = threading.Event()
        seen_done: list[str] = []

        def on_ev(ev: dict) -> None:
            if ev.get("event") == "node_done":
                seen_done.append(str(ev["node_id"]))
                if len(seen_done) >= 2:
                    cancel_ev.set()

        with self.assertRaises(ExecutionCancelledError):
            eng.execute(wf, force_recompute=True, on_event=on_ev, cancel_event=cancel_ev)

        self.assertEqual(len(seen_done), 2)

        # Verify bounded cache eviction (prevents unbounded RAM growth)
        for i in range(MAX_NODE_CACHE_ENTRIES + 25):
            eng._cache[f"synthetic_{i}"] = {"input_signature": "x", "effective_signature": "y", "outputs": {}}
        eng.execute(wf, force_recompute=False)
        self.assertLessEqual(len(eng._cache), MAX_NODE_CACHE_ENTRIES)

    def test_flight_watch_4d_navlog_fuel_state_machine_and_divert_alignment(self) -> None:
        reg = NodeRegistry(PROJECT_ROOT)
        reg.discover()
        self.assertEqual(len(reg.schemas()["nodes"]), 17)
        eng = DAGExecutionEngine(reg, allow_live_fetch=False)
        wf = json.loads((PROJECT_ROOT / "workflows" / "05_inflight_watch_and_divert_drill.json").read_text(encoding="utf-8"))

        # Case A: Nominal cruise (no excess burn, AUTO weather) -> NOMINAL & CONTINUE
        wf_nom = json.loads(json.dumps(wf))
        for n in wf_nom["nodes"]:
            if n["id"] == "watch":
                n["params"]["actual_burn_delta_kg"] = 0
                n["params"]["dest_wx_drill"] = "AUTO"
        r_nom = eng.execute(wf_nom, force_recompute=True)
        w_nom = r_nom["results"]["watch"]["ui"]
        d_nom = r_nom["results"]["divert"]["ui"]
        self.assertEqual(w_nom["fuel_state"], "NOMINAL")
        self.assertFalse(w_nom["dest_weather_bad"])
        self.assertEqual(d_nom["action"], "CONTINUE")
        self.assertNotEqual(w_nom["nearest_fix"], "ZBAA")

        # Case B: Preset 05 drill (excess burn + BELOW_MINIMA) -> MINIMUM_FUEL + DIVERT
        r_drill = eng.execute(wf, force_recompute=True)
        self.assertEqual(r_drill["results"]["ofp"]["ui"]["decision"], "GO")
        w_drill = r_drill["results"]["watch"]["ui"]
        d_drill = r_drill["results"]["divert"]["ui"]
        self.assertEqual(w_drill["fuel_state"], "MINIMUM_FUEL")
        self.assertTrue(w_drill["dest_weather_bad"])
        self.assertEqual(d_drill["action"], "DIVERT")
        self.assertIsNotNone(d_drill["recommended_icao"])
        best_icao = d_drill["recommended_icao"]

        # Case C: Inject NOTAM runway closure on the winning alternate -> disqualified & reranked!
        wf_ntm = json.loads(json.dumps(wf))
        for n in wf_ntm["nodes"]:
            if n["id"] == "ntm":
                n["params"]["raw_notams"] += f"\nA9991/26 NOTAMN Q) ZSHA/QMRLC/IV/NBO/A/000/999/3100N12000E005 A) {best_icao} B) 2612240000 C) 2612312359 E) RWY CLSD DUE TO EMERGENCY"
        r_ntm = eng.execute(wf_ntm, force_recompute=True)
        d_ntm = r_ntm["results"]["divert"]["ui"]
        self.assertEqual(d_ntm["action"], "DIVERT")
        self.assertNotEqual(d_ntm["recommended_icao"], best_icao)
        closed_rec = next((a for a in d_ntm["alternates"] if a["icao"] == best_icao), None)
        if closed_rec:
            self.assertFalse(closed_rec["feasible"])
            self.assertIn("关闭", closed_rec["disqualify_reason"] or "")

        # Case D: FL100 Depressurization emergency mode increases required diversion fuel significantly
        wf_dep = json.loads(json.dumps(wf))
        for n in wf_dep["nodes"]:
            if n["id"] == "divert":
                n["params"]["emergency_mode"] = "DEPRESSURIZATION_FL100"
        r_dep = eng.execute(wf_dep, force_recompute=True)
        alt_none = next(a for a in d_drill["alternates"] if a["icao"] == best_icao)
        alt_dep = next(a for a in r_dep["results"]["divert"]["ui"]["alternates"] if a["icao"] == best_icao)
        self.assertGreater(alt_dep["divert_trip_kg"], alt_none["divert_trip_kg"] * 1.25)

        # Case E: Extreme fuel exhaustion -> MAYDAY_FUEL & MAYDAY_NEAREST_SUITABLE
        wf_mayday = json.loads(json.dumps(wf))
        for n in wf_mayday["nodes"]:
            if n["id"] == "watch":
                n["params"]["actual_burn_delta_kg"] = 3600
        r_may = eng.execute(wf_mayday, force_recompute=True)
        self.assertEqual(r_may["results"]["watch"]["ui"]["fuel_state"], "MAYDAY_FUEL")
        self.assertEqual(r_may["results"]["divert"]["ui"]["action"], "MAYDAY_NEAREST_SUITABLE")

    def test_vrb_variable_wind_compound_wx_and_release_gate_advisory(self) -> None:
        ref = datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc)
        m_vrb_hi = parse_metar(
            "METAR ZBAA 241700Z VRB09G15KT 4000 SHRASN BKN020 01/00 Q1015",
            role="DEP",
            runway_hdg_deg=360.0,
            expected_icao="ZBAA",
            reference_utc=ref,
        )
        self.assertTrue(m_vrb_hi["is_valid"])
        self.assertTrue(m_vrb_hi["wind_variable"])
        self.assertEqual(m_vrb_hi["wind_components"]["headwind_kt"], 0.0)
        self.assertEqual(m_vrb_hi["wind_components"]["variable_uncertainty_kt"], 15.0)
        self.assertIn("SHRASN", m_vrb_hi["phenomena"])
        self.assertTrue(m_vrb_hi["is_wet_runway"])
        self.assertTrue(m_vrb_hi["has_icing_risk"])

        # ReleaseGate flags WND-LIM WARN on significant VRB wind (>= 6kt) while keeping VRB03KT PASS
        reg = NodeRegistry(PROJECT_ROOT)
        reg.discover()
        eng = DAGExecutionEngine(reg, allow_live_fetch=False)
        wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        for n in wf["nodes"]:
            if n["id"] == "wx":
                n["params"]["dep_metar"] = "METAR ZBAA 241700Z VRB08KT CAVOK 04/M06 Q1024 NOSIG"
        res_vrb = eng.execute(wf, force_recompute=True)
        wnd_chk = next(c for c in res_vrb["results"]["gate"]["ui"]["checks"] if c["code"] == "WND-LIM")
        self.assertEqual(wnd_chk["status"], "WARN")
        self.assertIn("VRB", wnd_chk["detail"])

        for n in wf["nodes"]:
            if n["id"] == "wx":
                n["params"]["dep_metar"] = "METAR ZBAA 241700Z VRB03KT CAVOK 04/M06 Q1024 NOSIG"
        res_calm = eng.execute(wf, force_recompute=True)
        wnd_calm = next(c for c in res_calm["results"]["gate"]["ui"]["checks"] if c["code"] == "WND-LIM")
        self.assertEqual(wnd_calm["status"], "PASS")

    def test_directional_displaced_threshold_reduces_landing_lda_only(self) -> None:
        ac = _mk_ac("B737-800")
        apts = load_airports()
        wx = {
            "density_alt_ft": 100,
            "temp_c": 20.0,
            "qnh_hpa": 1013.25,
            "is_wet_runway": True,
            "wind_components": {"headwind_kt": 0.0, "tailwind_kt": 0.0},
        }
        # Shorten destination runway slightly so displaced threshold bites landing field MLW
        dest_short = {**apts["ZSSS"], "longest_rwy_m": 2400}
        p_base = solve_runway_performance(
            aircraft=ac, dep_apt=apts["ZBAA"], dest_apt=dest_short, dep_wx=wx, dest_wx=wx,
            dest_surface="STANDING_WATER", dest_displaced_threshold_m=0.0,
        )
        p_disp = solve_runway_performance(
            aircraft=ac, dep_apt=apts["ZBAA"], dest_apt=dest_short, dep_wx=wx, dest_wx=wx,
            dest_surface="STANDING_WATER", dest_displaced_threshold_m=500.0,
        )
        # Takeoff TORA & operational MTOW strictly unaffected by destination displaced threshold
        self.assertEqual(p_disp["dep_tora_m"], p_base["dep_tora_m"])
        self.assertEqual(p_disp["operational_mtow_kg"], p_base["operational_mtow_kg"])
        # Destination LDA reduced by exact 500m and landing MLW tightened
        self.assertEqual(p_disp["dest_displaced_threshold_m"], 500)
        self.assertEqual(p_disp["dest_lda_m"], p_base["dest_lda_m"] - 500)
        self.assertLess(p_disp["lfl_mlw_kg"], p_base["lfl_mlw_kg"])


if __name__ == "__main__":
    unittest.main()

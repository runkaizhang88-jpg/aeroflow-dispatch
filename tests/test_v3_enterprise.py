"""
Comprehensive Enterprise Test Suite for AeroFlow Dispatch v3.0 (56 high-boundary tests).

Covers all 6 v3.0 engineering domains:
1. Coupled bidirectional solver convergence, code-hash pinning, production hot-reload lock,
   exact time-window boundary cache expiry, and shared What-If external snapshots.
2. WMM-2025 magnetic variation, China CAAC Metric RVSM & metric-to-imperial transition,
   28-day AIRAC validation, ARINC 424 parsing/import, 4D MCT overflight/wind routing,
   4D SIGMET vertical/temporal clearance & automatic lateral avoidance, 9-level 100hPa GFS.
3. ICAO GRF RWYCC 0-6, multi-flap optimization, Flex temp, packs/anti-ice bleed, CWY/SWY,
   VMBE/tire limits & V1/VR/V2, 3-scenario ETOPS CFS, Tibetan high-altitude O2 escape,
   tail-specific DOW/DOI/PF%, fuel tankering, 3% ERA, Isolated Aerodrome 2h reserve,
   ULD cargo hold limits, and multi-tank dynamic in-flight CG trajectory.
4. CDL penalties, MEL A/B/C/D expiry, MEL mutual conflict matrix, (O)/(M) verification,
   asymmetric BECMG, role-specific PROB30, RVR, VAA/TCA/SWXA advisories, NOTAM E-item NLP,
   ICAO Doc 4444 FPL / AFTN / ACARS, and in-flight Flight Following.
5. Ed25519 asymmetric PKI signatures & DB tamper detection, Chief Dispatcher audited overrides
   vs non-overridable hard safety gates, PBKDF2 login + expiring JWT + JTI revocation,
   multi-tenant airline_id isolation, release delay auto-expiry, concurrent signoff races,
   Prometheus /metrics + X-Request-ID, and idempotent versioned schema migrations.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_security_and_adapters import asgi_request


class _Resp:
    def __init__(self, status_code: int, headers: dict, raw: bytes) -> None:
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in headers.items()}
        self._raw = raw
        self.text = raw.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class TestClient:
    """Zero-dependency ASGI test client compatible with all Starlette/FastAPI versions."""

    def __init__(self, app) -> None:
        self.app = app

    def get(self, path: str, headers: dict | None = None) -> _Resp:
        code, hdrs, raw = asgi_request(self.app, "GET", path, headers=headers)
        return _Resp(code, hdrs, raw)

    def post(self, path: str, json: dict | None = None, headers: dict | None = None) -> _Resp:
        code, hdrs, raw = asgi_request(self.app, "POST", path, headers=headers, body=json)
        return _Resp(code, hdrs, raw)

from aeroflow.adapters.open_meteo import _interp_pressure_level
from aeroflow.api.app import create_app
from aeroflow.config import AppSettings, RBACUser
from aeroflow.data_store import load_aircraft, load_airports, load_navdata_with_meta
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, GraphValidationError
from aeroflow.physics.airspace import (
    evaluate_airac_cycle,
    is_cdr_active,
    magnetic_variation_deg,
    resolve_cruise_flight_level,
)
from aeroflow.physics.arinc424 import parse_arinc424_records
from aeroflow.physics.icao_fpl import generate_icao_fpl
from aeroflow.physics.metar import parse_metar
from aeroflow.physics.navigation import build_ats_route, check_airspace_and_sigmets, compute_etp_and_driftdown
from aeroflow.physics.notam import parse_single_notam
from aeroflow.physics.performance import evaluate_tankering, solve_iterative_fuel_plan
from aeroflow.physics.taf import evaluate_taf_window, screen_special_advisories
from aeroflow.physics.takeoff_landing import solve_runway_performance
from aeroflow.physics.weight_balance import solve_flight_loadsheet, solve_payload_manifest
from aeroflow.security.pki import hash_password, verify_password
from aeroflow.storage.db import DispatchStore, SignoffError

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_preset(name: str) -> dict:
    with (PROJECT_ROOT / "workflows" / name).open("r", encoding="utf-8") as f:
        return json.load(f)


def _node_by_type(wf: dict, ntype: str) -> dict:
    return next(n for n in wf["nodes"] if n["type"] == ntype)


class TestV3CoupledKernelAndDeterminism(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = NodeRegistry(PROJECT_ROOT)
        self.reg.discover()
        self.engine = DAGExecutionEngine(self.reg, allow_live_fetch=False)

    def test_coupled_solver_converges_within_25kg_and_populates_summary(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        res = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        cc = res["coupled_convergence"]
        self.assertEqual(len(cc), 1)
        self.assertTrue(cc[0]["converged"])
        self.assertLessEqual(cc[0]["delta_tow_kg"], 25.0)
        self.assertGreaterEqual(res["telemetry"]["coupled_iterations"], 2)
        self.assertEqual(res["telemetry"]["executed_count"], len(wf["nodes"]))
        self.assertGreater(res["telemetry"]["total_evaluations"], len(wf["nodes"]))

    def test_coupled_solver_computes_payload_reduction_when_runway_limited(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        # Attach RunwayPerf node with severe RWYCC 1 ICE + high obstacle into WeightBalance & ReleaseGate
        wf["nodes"].append(
            {
                "id": "rwy_p", "type": "RunwayPerf", "position": {"x": 650, "y": 500},
                "params": {"dep_surface": "ICE", "obstacle_height_ft": 1500, "obstacle_dist_m": 2500},
            }
        )
        sched_id = _node_by_type(wf, "FlightSchedule")["id"]
        ac_id = _node_by_type(wf, "AircraftConfig")["id"]
        wx_id = _node_by_type(wf, "WeatherIngest")["id"]
        wb_id = _node_by_type(wf, "WeightBalance")["id"]
        gate_id = _node_by_type(wf, "ReleaseGate")["id"]
        wf["edges"].extend([
            {"id": "e_rp_1", "source": sched_id, "source_port": "flight_task", "target": "rwy_p", "target_port": "flight_task"},
            {"id": "e_rp_2", "source": ac_id, "source_port": "aircraft", "target": "rwy_p", "target_port": "aircraft"},
            {"id": "e_rp_3", "source": wx_id, "source_port": "wx_data", "target": "rwy_p", "target_port": "wx_data"},
            {"id": "e_rp_wb", "source": "rwy_p", "source_port": "rwy_perf", "target": wb_id, "target_port": "rwy_perf"},
            {"id": "e_rp_gt", "source": "rwy_p", "source_port": "rwy_perf", "target": gate_id, "target_port": "rwy_perf"},
        ])
        _node_by_type(wf, "PayloadManifest")["params"].update(
            {"pax_fwd": 56, "pax_mid": 56, "pax_aft": 54, "cargo_fwd_kg": 3500, "cargo_aft_kg": 3200}
        )
        res = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        cc = res["coupled_convergence"][0]
        self.assertGreater(cc["recommended_payload_reduction_kg"], 0)
        gate = next(r["ui"] for r in res["results"].values() if r["node_type"] == "ReleaseGate")
        self.assertEqual(gate["decision"], "NO-GO")
        wb_chk = next(c for c in gate["checks"] if c["code"] == "WB-MASS")
        self.assertEqual(wb_chk["status"], "FAIL")
        self.assertIn("建议减载", wb_chk["detail"])

    def test_plugin_code_hash_and_kernel_sha256_pinned_in_audit_hash(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        r1 = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        self.assertTrue(r1["code_manifest"]["kernel_sha256"])
        self.assertIn("FuelPolicy", r1["code_manifest"]["plugins"])
        # Mutating a plugin code digest changes both cache signature and final audit_hash
        orig_hash = self.reg._code_hashes["FuelPolicy"]
        try:
            self.reg._code_hashes["FuelPolicy"] = "deadbeefcafebabe"
            r2 = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T17:30:00Z")
            self.assertNotEqual(r1["telemetry"]["audit_hash"], r2["telemetry"]["audit_hash"])
            self.assertGreater(r2["telemetry"]["executed_count"], 0)
        finally:
            self.reg._code_hashes["FuelPolicy"] = orig_hash

    def test_production_hot_reload_frozen_and_api_returns_403(self) -> None:
        frozen_reg = NodeRegistry(PROJECT_ROOT, frozen=True)
        frozen_reg.discover()
        with self.assertRaises(RuntimeError):
            frozen_reg.discover()

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppSettings(
                env="production",
                api_key="prod-super-secret-key-99999",
                allow_hot_reload=False,
                allow_live_fetch=False,
                data_dir=tmp,
            )
            client = TestClient(create_app(cfg))
            resp = client.post("/api/nodes/reload", headers={"X-API-Key": "prod-super-secret-key-99999"})
            self.assertEqual(resp.status_code, 403)

    def test_exact_time_window_boundary_cache_hit_before_and_miss_at_expiry(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        # METARs in preset 01 are observed at 241700Z with max_age_min=90 -> expire at 241830Z
        r1 = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T18:29:00Z")
        wx_id = _node_by_type(wf, "WeatherIngest")["id"]
        self.assertTrue(r1["results"][wx_id]["ui"]["_meta"]["all_valid"])
        # 30s later (same clock_bucket 2026-12-24T18:29Z -> cache HIT)
        r_hit = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T18:29:30Z")
        self.assertTrue(r_hit["results"][wx_id]["cache_hit"])
        # Exactly past expiry (18:31Z -> EXPIRED -> MUST recompute and fail DATA-VAL!)
        r_exp = self.engine.execute(wf, force_recompute=False, reference_utc="2026-12-24T18:31:00Z")
        self.assertFalse(r_exp["results"][wx_id]["cache_hit"])
        self.assertEqual(r_exp["results"][wx_id]["ui"]["_meta"]["overall_status"], "EXPIRED")

    def test_whatif_parallel_branches_share_external_snapshot_single_upstream_fetch(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        # Duplicate WeatherIngest node in LIVE_NOAA mode to simulate parallel What-If branches
        wx_a = _node_by_type(wf, "WeatherIngest")
        wx_a["params"]["data_mode"] = "LIVE_NOAA"
        wx_b = copy.deepcopy(wx_a)
        wx_b["id"] = "wx_branch_b"
        wf["nodes"].append(wx_b)
        sched_id = _node_by_type(wf, "FlightSchedule")["id"]
        wf["edges"].append(
            {"id": "e_wx_b", "source": sched_id, "source_port": "flight_task", "target": "wx_branch_b", "target_port": "flight_task"}
        )

        call_count = 0

        def fake_fetch(self_adapter, icaos, allow_live=True, force_refresh=False):
            nonlocal call_count
            call_count += 1
            return {
                "stations": {
                    ic: {"metar": {"raw": f"METAR {ic} 241700Z 35010KT CAVOK 05/M05 Q1020", "observed_at_utc": "2026-12-24T17:00:00Z"}}
                    for ic in icaos
                },
                "provenance": {
                    "provider": "mock_noaa", "mode": "LIVE", "status": "OK",
                    "fetched_at_utc": "2026-12-24T17:30:00Z", "dataset_version": "MOCK-1",
                },
            }

        eng_live = DAGExecutionEngine(self.reg, allow_live_fetch=True)
        with patch("aeroflow.adapters.noaa_awc.NOAAWeatherAdapter.fetch_station_weather", new=fake_fetch):
            eng_live.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        self.assertEqual(call_count, 1, "Both parallel WeatherIngest branches must reuse one shared external_snapshot fetch")

    def test_plugin_reload_evicts_old_sys_modules_without_leak(self) -> None:
        reg = NodeRegistry(PROJECT_ROOT, frozen=False)
        reg.discover()
        first_mods = list(reg._loaded_mod_names)
        self.assertGreaterEqual(len(first_mods), 15)
        reg.discover()
        self.assertEqual(len(reg._loaded_mod_names), len(first_mods))
        for m in reg._loaded_mod_names:
            self.assertIn(m, sys.modules)

    def test_invalid_reference_utc_raises_graph_validation_error(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        with self.assertRaises(GraphValidationError):
            self.engine.execute(wf, reference_utc="NOT-A-TIMESTAMP")


class TestV3Airspace4DMCTAndGFS(unittest.TestCase):
    def test_wmm_2025_magnetic_declination_east_asia_west_and_california_east(self) -> None:
        var_bj = magnetic_variation_deg(40.08, 116.60, year=2026.5)
        var_lax = magnetic_variation_deg(33.94, -118.41, year=2026.5)
        self.assertLess(var_bj, -4.0, f"Beijing declination should be West (-): got {var_bj}")
        self.assertGreater(var_bj, -12.0)
        self.assertGreater(var_lax, 8.0, f"LAX declination should be East (+): got {var_lax}")
        self.assertLess(var_lax, 16.0)

    def test_caac_metric_rvsm_eastbound_and_westbound_semicircular_levels(self) -> None:
        east = resolve_cruise_flight_level(
            requested_fl=350, magnetic_track_deg=155, dep_icao="ZBAA", dest_icao="ZSSS", max_cruise_fl=410
        )
        self.assertEqual(east["airspace_system"], "CAAC_METRIC_RVSM")
        self.assertEqual(east["assigned_meters"], 10700)
        self.assertEqual(east["assigned_fl"], 351)
        self.assertFalse(east["metric_to_imperial_transition"])

        west = resolve_cruise_flight_level(
            requested_fl=360, magnetic_track_deg=245, dep_icao="ZBAA", dest_icao="ZUUU", max_cruise_fl=410
        )
        self.assertEqual(west["airspace_system"], "CAAC_METRIC_RVSM")
        self.assertEqual(west["assigned_meters"], 11000)
        self.assertEqual(west["assigned_fl"], 361)

    def test_caac_metric_rvsm_international_departure_flags_metric_to_imperial_transition(self) -> None:
        intl = resolve_cruise_flight_level(
            requested_fl=350, magnetic_track_deg=65, dep_icao="ZBAA", dest_icao="KLAX", max_cruise_fl=430
        )
        self.assertEqual(intl["airspace_system"], "CAAC_METRIC_RVSM")
        self.assertTrue(intl["metric_to_imperial_transition"])

    def test_non_rvsm_aircraft_capped_at_fl280(self) -> None:
        res = resolve_cruise_flight_level(
            requested_fl=350, magnetic_track_deg=160, dep_icao="ZBAA", dest_icao="ZSSS", max_cruise_fl=410, rvsm_capable=False
        )
        self.assertEqual(res["airspace_system"], "NON_RVSM_BELOW_FL290")
        self.assertLessEqual(res["assigned_fl"], 280)

    def test_28day_airac_cycle_current_expired_and_future_validation(self) -> None:
        ref = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        curr = evaluate_airac_cycle("2613", ref)
        self.assertTrue(curr["is_current"])
        self.assertEqual(curr["status"], "CURRENT")

        old = evaluate_airac_cycle("2601", ref)
        self.assertFalse(old["is_current"])
        self.assertEqual(old["status"], "EXPIRED")

        fut = evaluate_airac_cycle("2703", ref)
        self.assertFalse(fut["is_current"])
        self.assertEqual(fut["status"], "NOT_YET_EFFECTIVE")

    def test_arinc424_pipe_and_fixed_width_parser_and_api_import_persists_to_sqlite(self) -> None:
        raw = "\n".join(
            [
                "# Sample ARINC 424 / CIFP records",
                "EA|TSTW1|N38150000|E117100000|4500",
                "D|TSTV1|N36100000|E118200000|5200",
                "ER|W999|10|TSTW1|TF|190|410|RNAV1|ZBPE",
                "ER|W999|20|TSTV1|CF|190|410|RNAV1|ZSHA",
                "PD|ZBAA|TST1D|10|TSTW1|TF|+|6000|250",
            ]
        )
        parsed = parse_arinc424_records(raw, airac_cycle="2613")
        self.assertEqual(parsed["_meta"]["parsed_records"], 5)
        self.assertIn("TSTW1", parsed["waypoints"])
        self.assertEqual(parsed["airways"][0]["airway"], "W999")
        self.assertIn("SID:ZBAA:TST1D", parsed["procedures"])

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppSettings(env="development", allow_live_fetch=False, data_dir=tmp)
            client = TestClient(create_app(cfg))
            resp = client.post("/api/data/import/arinc424", json={"raw_text": raw, "airac_cycle": "2613"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["meta"]["waypoint_count"], 2)
            nav, meta = load_navdata_with_meta()
            self.assertIn("TSTW1", nav["waypoints"])
            self.assertEqual(meta["provider"], "arinc424_imported")

    def test_4d_mct_overflight_fee_and_strong_tailwind_selects_parallel_corridor(self) -> None:
        apts = load_airports()
        nav, _ = load_navdata_with_meta()
        base = build_ats_route(apts["ZBAA"], apts["ZSSS"], nav, auto_avoid_hazards=False)
        self.assertIn("A461", base["airway_string"])
        self.assertGreater(base["overflight_fee_usd"], 0)
        # Inject strong +130 kt tailwind on parallel G204/W55 corridor and -70 kt headwind on A461
        winds = {"OBLIK": -70.0, "DALIM": -70.0, "PANKI": -70.0, "JINAN": 130.0, "XUZHO": 130.0, "NANJG": 130.0}
        mct = build_ats_route(apts["ZBAA"], apts["ZSSS"], nav, wind_by_ident=winds, auto_avoid_hazards=False)
        self.assertIn("G204", mct["airway_string"], "4D MCT should shift to parallel corridor with strong tailwind")

    def test_4d_sigmet_vertical_clearance_fl350_above_fl280_thunderstorm_is_clear(self) -> None:
        apts = load_airports()
        nav, _ = load_navdata_with_meta()
        ats = build_ats_route(apts["ZBAA"], apts["ZSSS"], nav, auto_avoid_hazards=False)
        low_cb_sigmet = [
            {
                "id": "SIG-LOW-CB", "fir": "ZBPE", "hazard": "TS",
                "base_ft": 0, "top_ft": 28000,
                "valid_from_utc": "2026-12-24T16:00:00Z", "valid_to_utc": "2026-12-24T22:00:00Z",
                "polygon": [{"lat": 37.8, "lon": 117.2}, {"lat": 37.8, "lon": 118.8}, {"lat": 36.2, "lon": 118.8}, {"lat": 36.2, "lon": 117.2}],
                "raw": "SIGMET TS TOP FL280",
            }
        ]
        # Cruising at FL350 safely overtops FL280 thunderstorm -> CLEAR!
        hz_high = check_airspace_and_sigmets(
            ats["fixes"], cruise_fl=350, restricted_zones=[], active_sigmets=low_cb_sigmet,
            reference_utc=datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc),
        )
        self.assertTrue(hz_high["sigmet_clear"])
        # Cruising at FL240 penetrates -> HIT!
        hz_low = check_airspace_and_sigmets(
            ats["fixes"], cruise_fl=240, restricted_zones=[], active_sigmets=low_cb_sigmet,
            reference_utc=datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc),
        )
        self.assertFalse(hz_low["sigmet_clear"])

    def test_4d_sigmet_temporal_expiry_before_waypoint_eta_is_clear(self) -> None:
        apts = load_airports()
        nav, _ = load_navdata_with_meta()
        ats = build_ats_route(apts["ZBAA"], apts["ZSSS"], nav, auto_avoid_hazards=False)
        expired_sigmet = [
            {
                "id": "SIG-EXP", "fir": "ZSHA", "hazard": "TURB",
                "base_ft": 20000, "top_ft": 42000,
                "valid_from_utc": "2026-12-24T12:00:00Z", "valid_to_utc": "2026-12-24T17:00:00Z",
                "polygon": [{"lat": 37.8, "lon": 117.2}, {"lat": 37.8, "lon": 118.8}, {"lat": 36.2, "lon": 118.8}, {"lat": 36.2, "lon": 117.2}],
                "raw": "EXPIRED SIGMET",
            }
        ]
        hz = check_airspace_and_sigmets(
            ats["fixes"], cruise_fl=350, restricted_zones=[], active_sigmets=expired_sigmet,
            reference_utc=datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(hz["sigmet_clear"])

    def test_4d_auto_avoidance_reroutes_zbaa_zsss_onto_g204_w55_bypass(self) -> None:
        apts = load_airports()
        nav, _ = load_navdata_with_meta()
        blocking_sig = [
            {
                "id": "SIG-A461", "fir": "ZBPE", "hazard": "TS",
                "base_ft": 0, "top_ft": 43000,
                "valid_from_utc": "2026-12-24T16:00:00Z", "valid_to_utc": "2026-12-24T22:00:00Z",
                "polygon": [{"lat": 37.9, "lon": 117.5}, {"lat": 37.9, "lon": 118.7}, {"lat": 36.4, "lon": 118.7}, {"lat": 36.4, "lon": 117.5}],
                "raw": "ACTIVE TS OVER OBLIK",
            }
        ]
        rerouted = build_ats_route(
            apts["ZBAA"], apts["ZSSS"], nav, cruise_fl=350,
            reference_utc=datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc),
            active_sigmets=blocking_sig, auto_avoid_hazards=True,
        )
        self.assertTrue(rerouted["avoidance_applied"])
        self.assertIn("G204", rerouted["airway_string"])
        self.assertEqual(rerouted["routing_mode"], "ATS_4D_MCT_REROUTED")

    def test_cdr_time_window_active_vs_closed_hours(self) -> None:
        rule = {"open_utc_hour": 14, "close_utc_hour": 22}
        self.assertTrue(is_cdr_active(rule, datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)))
        self.assertFalse(is_cdr_active(rule, datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)))

    def test_open_meteo_9level_100hpa_wind_shear_cat_and_tropopause_fl(self) -> None:
        hourly = {
            "temperature_850hPa": [8.0], "wind_speed_850hPa": [12.0], "wind_direction_850hPa": [270.0],
            "temperature_700hPa": [-2.0], "wind_speed_700hPa": [20.0], "wind_direction_700hPa": [270.0],
            "temperature_500hPa": [-18.0], "wind_speed_500hPa": [35.0], "wind_direction_500hPa": [270.0],
            "temperature_400hPa": [-31.0], "wind_speed_400hPa": [50.0], "wind_direction_400hPa": [270.0],
            "temperature_300hPa": [-46.0], "wind_speed_300hPa": [70.0], "wind_direction_300hPa": [270.0],
            "temperature_250hPa": [-56.0], "wind_speed_250hPa": [110.0], "wind_direction_250hPa": [270.0],
            "temperature_200hPa": [-57.0], "wind_speed_200hPa": [80.0], "wind_direction_200hPa": [270.0],
            "temperature_150hPa": [-57.5], "wind_speed_150hPa": [45.0], "wind_direction_150hPa": [270.0],
            "temperature_100hPa": [-58.0], "wind_speed_100hPa": [25.0], "wind_direction_100hPa": [270.0],
        }
        v_fl330 = _interp_pressure_level(hourly, 0, 330)
        self.assertGreater(v_fl330["wind_shear_kt_kft"], 5.0)
        self.assertEqual(v_fl330["tropopause_fl"], 340)
        v_fl500 = _interp_pressure_level(hourly, 0, 500)
        self.assertAlmostEqual(v_fl500["oat_c"], -57.8, delta=0.5)


class TestV3PerformanceRunwayCFSAndDynamicCG(unittest.TestCase):
    def setUp(self) -> None:
        self.apts = load_airports()
        self.b738 = load_aircraft("B737-800")
        self.b738["effective"] = {
            **self.b738["limits"], "field_length_factor": 1.0, "cruise_burn_multiplier": 1.0,
            "taxi_fuel_add_kg": 0.0, "performance_factor_pct": 0.0, "doi": self.b738["weight_balance"]["doi"],
        }
        self.wx_dry = {
            "temp_c": 15.0, "qnh_hpa": 1013.0, "is_wet_runway": False,
            "wind_components": {"headwind_kt": 5.0, "tailwind_kt": 0.0},
        }

    def test_grf_rwycc_0_wet_ice_strictly_prohibits_dispatch_nogo(self) -> None:
        res = solve_runway_performance(
            aircraft=self.b738, dep_apt=self.apts["ZBAA"], dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, dep_surface="WET_ICE_NIL", dest_surface="DRY",
        )
        self.assertEqual(res["dep_rwycc"], 0)
        self.assertTrue(res["rwycc_prohibited"])

    def test_grf_rwycc_monotonic_mtow_degradation_from_6_down_to_1(self) -> None:
        short_apt = {**self.apts["ZBAA"], "longest_rwy_m": 2400}
        surfs = ["DRY", "WET", "COMPACTED_SNOW", "SLIPPERY_WET", "STANDING_WATER", "ICE"]
        mtows = [
            solve_runway_performance(
                aircraft=self.b738, dep_apt=short_apt, dest_apt=self.apts["ZSSS"],
                dep_wx=self.wx_dry, dest_wx=self.wx_dry, dep_surface=s, dest_surface="DRY", flap_setting="FLAP_5",
            )["fll_mtow_kg"]
            for s in surfs
        ]
        for i in range(len(mtows) - 1):
            self.assertGreaterEqual(mtows[i], mtows[i + 1], f"MTOW must not increase as RWYCC degrades: {mtows}")

    def test_multi_flap_auto_selection_picks_flap15_on_short_runway_and_flap1_high_elevation(self) -> None:
        short_rwy = {**self.apts["ZBAA"], "longest_rwy_m": 2150, "elev_ft": 100}
        hot_high = {**self.apts["ZBAA"], "longest_rwy_m": 4000, "elev_ft": 7500}
        wx_hot = {**self.wx_dry, "temp_c": 32.0}
        r_short = solve_runway_performance(
            aircraft=self.b738, dep_apt=short_rwy, dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, flap_setting="AUTO",
        )
        r_high = solve_runway_performance(
            aircraft=self.b738, dep_apt=hot_high, dest_apt=self.apts["ZSSS"],
            dep_wx=wx_hot, dest_wx=self.wx_dry, flap_setting="AUTO",
        )
        self.assertEqual(r_short["selected_flap"], "FLAP_15")
        self.assertEqual(r_high["selected_flap"], "FLAP_1")

    def test_flex_assumed_temp_computed_when_underweight_and_toga_when_limit_weight(self) -> None:
        light = solve_runway_performance(
            aircraft=self.b738, dep_apt=self.apts["ZBAA"], dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, actual_tow_kg=62000.0,
        )
        self.assertIsNotNone(light["flex_temp_c"])
        self.assertGreater(light["flex_temp_c"], 25)

        heavy = solve_runway_performance(
            aircraft=self.b738, dep_apt=self.apts["ZBAA"], dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, actual_tow_kg=79500.0,
        )
        self.assertIsNone(heavy["flex_temp_c"])

    def test_packs_on_and_engine_wing_anti_ice_bleed_penalties(self) -> None:
        hot_apt = {**self.apts["ZBAA"], "elev_ft": 5500}
        wx_hot = {**self.wx_dry, "temp_c": 30.0}
        no_bleed = solve_runway_performance(
            aircraft=self.b738, dep_apt=hot_apt, dest_apt=self.apts["ZSSS"],
            dep_wx=wx_hot, dest_wx=self.wx_dry, packs_on=False, anti_ice="OFF", flap_setting="FLAP_5",
        )
        full_bleed = solve_runway_performance(
            aircraft=self.b738, dep_apt=hot_apt, dest_apt=self.apts["ZSSS"],
            dep_wx=wx_hot, dest_wx=self.wx_dry, packs_on=True, anti_ice="ENG_WING", flap_setting="FLAP_5",
        )
        self.assertLess(full_bleed["climb_2seg_mtow_kg"], no_bleed["climb_2seg_mtow_kg"])

    def test_clearway_and_stopway_expand_takeoff_performance_limits(self) -> None:
        short_apt = {**self.apts["ZBAA"], "longest_rwy_m": 2200}
        base = solve_runway_performance(
            aircraft=self.b738, dep_apt=short_apt, dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, clearway_m=0, stopway_m=0, flap_setting="FLAP_5",
        )
        plus = solve_runway_performance(
            aircraft=self.b738, dep_apt=short_apt, dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, clearway_m=300, stopway_m=200, flap_setting="FLAP_5",
        )
        self.assertGreater(plus["fll_mtow_kg"], base["fll_mtow_kg"])

    def test_vmbe_brake_energy_tire_speed_and_v1_vr_v2_ordering(self) -> None:
        r = solve_runway_performance(
            aircraft=self.b738, dep_apt=self.apts["ZBAA"], dest_apt=self.apts["ZSSS"],
            dep_wx=self.wx_dry, dest_wx=self.wx_dry, actual_tow_kg=72000.0,
        )
        self.assertGreater(r["vmbe_mtow_kg"], 50000)
        self.assertGreater(r["tire_speed_mtow_kg"], 50000)
        self.assertLessEqual(r["v1_kt"], r["vr_kt"])
        self.assertLess(r["vr_kt"], r["v2_kt"])

    def test_3scenario_etops_cfs_fl100_oei_depressurization_governs(self) -> None:
        b789 = load_aircraft("B787-9")
        b789["effective"] = {**b789["limits"], "cruise_burn_multiplier": 1.0}
        nav, _ = load_navdata_with_meta()
        ats = build_ats_route(self.apts["ZBAA"], self.apts["KLAX"], nav)
        etp = compute_etp_and_driftdown(
            fixes=ats["fixes"], total_dist_nm=ats["ats_dist_nm"], avg_wind_comp_kt=0.0, isa_dev_c=0.0,
            aircraft=b789, max_mora_ft=ats["max_mora_ft"], etops_rule_min=180, adequate_airports=self.apts,
        )
        sc = etp["cfs_scenarios"]
        self.assertEqual(etp["cfs_governing_scenario"], "OEI_DEPRESS_FL100_KG")
        self.assertGreater(sc["OEI_DEPRESS_FL100_KG"], sc["ALL_ENG_DEPRESS_FL100_KG"])
        self.assertGreater(sc["ALL_ENG_DEPRESS_FL100_KG"], sc["OEI_DRIFTDOWN_KG"])

    def test_high_altitude_tibetan_plateau_zuls_oxygen_escape_blocks_standard_o2_airframe(self) -> None:
        nav, _ = load_navdata_with_meta()
        ats = build_ats_route(self.apts["ZUUU"], self.apts["ZULS"], nav)
        etp = compute_etp_and_driftdown(
            fixes=ats["fixes"], total_dist_nm=ats["ats_dist_nm"], avg_wind_comp_kt=0.0, isa_dev_c=0.0,
            aircraft=self.b738, max_mora_ft=ats["max_mora_ft"], etops_rule_min=0, adequate_airports=self.apts,
        )
        self.assertGreater(etp["oxygen_exposure_min"], etp["pax_oxygen_min"])
        self.assertFalse(etp["oxygen_escape_ok"])
        self.assertFalse(etp["high_altitude_o2_ok"])

    def test_tail_specific_dow_doi_and_performance_factor_burn_scaling(self) -> None:
        ac_aged = copy.deepcopy(self.b738)
        ac_aged["effective"]["oew_kg"] = self.b738["limits"]["oew_kg"] + 450
        ac_aged["effective"]["performance_factor_pct"] = 3.0
        m_std = solve_payload_manifest(aircraft=self.b738, pax_fwd=48, pax_mid=54, pax_aft=46, cargo_fwd_kg=1200, cargo_aft_kg=1200)
        m_aged = solve_payload_manifest(aircraft=ac_aged, pax_fwd=48, pax_mid=54, pax_aft=46, cargo_fwd_kg=1200, cargo_aft_kg=1200)
        self.assertEqual(m_aged["zfw_kg"] - m_std["zfw_kg"], 450)

        route = {"climb_min": 21, "cruise_min": 60, "descent_min": 19, "eet_min": 100, "altn_eet_min": 25, "ci_fl_burn_mult": 1.0}
        f_std = solve_iterative_fuel_plan(
            aircraft=self.b738, route=route, alternate_required=True, est_zfw_kg=m_std["zfw_kg"],
            contingency_pct=0.05, extra_fuel_kg=300.0, taxi_extra_min=0.0,
        )
        f_aged = solve_iterative_fuel_plan(
            aircraft=ac_aged, route=route, alternate_required=True, est_zfw_kg=m_std["zfw_kg"],
            contingency_pct=0.05, extra_fuel_kg=300.0, taxi_extra_min=0.0,
        )
        self.assertGreater(f_aged["trip_kg"], f_std["trip_kg"])

    def test_economic_fuel_tankering_profitable_vs_unprofitable_price_spread(self) -> None:
        good = evaluate_tankering(
            dep_fuel_price_usd_kg=0.72, dest_fuel_price_usd_kg=1.15, eet_min=90.0,
            burn_sensitivity_per_1000kg=0.022, max_tanker_margin_kg=3000.0,
        )
        self.assertTrue(good["recommended"])
        self.assertGreater(good["net_savings_usd"], 500.0)

        bad = evaluate_tankering(
            dep_fuel_price_usd_kg=0.95, dest_fuel_price_usd_kg=0.80, eet_min=240.0,
            burn_sensitivity_per_1000kg=0.025, max_tanker_margin_kg=3000.0,
        )
        self.assertFalse(bad["recommended"])
        self.assertEqual(bad["tanker_fuel_kg"], 0)

    def test_era_3pct_and_isolated_aerodrome_2hr_reserve_fuel_policies(self) -> None:
        route = {"climb_min": 21, "cruise_min": 100, "descent_min": 19, "eet_min": 140, "altn_eet_min": 25, "ci_fl_burn_mult": 1.0}
        f5 = solve_iterative_fuel_plan(
            aircraft=self.b738, route=route, alternate_required=True, est_zfw_kg=55000,
            contingency_pct=0.05, extra_fuel_kg=0.0, taxi_extra_min=0.0,
        )
        f3 = solve_iterative_fuel_plan(
            aircraft=self.b738, route=route, alternate_required=True, est_zfw_kg=55000,
            contingency_pct=0.03, extra_fuel_kg=0.0, taxi_extra_min=0.0,
        )
        f_iso = solve_iterative_fuel_plan(
            aircraft=self.b738, route=route, alternate_required=False, est_zfw_kg=55000,
            contingency_pct=0.05, extra_fuel_kg=0.0, taxi_extra_min=0.0, isolated_aerodrome=True,
        )
        self.assertLess(f3["contingency_kg"], f5["contingency_kg"])
        self.assertGreater(f_iso["final_reserve_kg"], f5["final_reserve_kg"] * 3)

    def test_cargo_hold_uld_structural_floor_limit_breach_triggers_nogo(self) -> None:
        reg = NodeRegistry(PROJECT_ROOT)
        reg.discover()
        eng = DAGExecutionEngine(reg, allow_live_fetch=False)
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        # Overload forward hold past 4500 kg narrowbody structural limit
        _node_by_type(wf, "PayloadManifest")["params"]["cargo_fwd_kg"] = 5200
        res = eng.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        gate = next(r["ui"] for r in res["results"].values() if r["node_type"] == "ReleaseGate")
        self.assertEqual(gate["decision"], "NO-GO")
        wb_chk = next(c for c in gate["checks"] if c["code"] == "WB-MASS")
        self.assertEqual(wb_chk["status"], "FAIL")
        self.assertIn("货舱", wb_chk["detail"])

    def test_multi_tank_center_to_wing_burn_and_gear_retraction_inflight_cg_trajectory(self) -> None:
        m = solve_payload_manifest(aircraft=self.b738, pax_fwd=48, pax_mid=54, pax_aft=46, cargo_fwd_kg=1200, cargo_aft_kg=1200)
        # Load 11,500 kg fuel (> 7,830 kg wing tank cap -> forces center tank fuel burn first!)
        sheet = solve_flight_loadsheet(aircraft=self.b738, manifest=m, takeoff_fuel_kg=11500.0, trip_fuel_kg=8000.0)
        self.assertGreaterEqual(len(sheet["inflight_cg_trajectory"]), 4)
        self.assertTrue(sheet["inflight_cg_ok"])
        self.assertNotEqual(sheet["mid_cruise_mac"], sheet["tow_mac"])


class TestV3CCAR121OpsLoopAndFPL(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = NodeRegistry(PROJECT_ROOT)
        self.reg.discover()
        self.engine = DAGExecutionEngine(self.reg, allow_live_fetch=False)

    def test_cdl_fairing_missing_stacks_drag_penalty_without_blocking_legal_dispatch(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        ac_id = _node_by_type(wf, "AircraftConfig")["id"]
        wf["nodes"].append({"id": "cdl_1", "type": "MELDeviation", "position": {"x": 300, "y": 100}, "params": {"mel_id": "CDL-57-10-01", "enabled": True}})
        # Rewire aircraft edges through cdl_1
        for e in wf["edges"]:
            if e["source"] == ac_id and e["source_port"] == "aircraft":
                e["source"] = "cdl_1"
        wf["edges"].append({"id": "e_ac_cdl", "source": ac_id, "source_port": "aircraft", "target": "cdl_1", "target_port": "aircraft"})
        res = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        gate = next(r["ui"] for r in res["results"].values() if r["node_type"] == "ReleaseGate")
        self.assertEqual(gate["decision"], "CAUTION")
        mel_chk = next(c for c in gate["checks"] if c["code"] == "MEL-CFG")
        self.assertIn("CDL", mel_chk["detail"])

    def test_mel_calendar_deadline_cat_c_expired_blocks_dispatch_nogo(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        ac_id = _node_by_type(wf, "AircraftConfig")["id"]
        # CAT C = 10 days -> deferred on Dec 1 is expired on Dec 24
        wf["nodes"].append(
            {"id": "mel_exp", "type": "MELDeviation", "position": {"x": 300, "y": 100},
             "params": {"mel_id": "MEL-21-51-01", "enabled": True, "deferred_utc": "2026-12-01T00:00:00Z"}}
        )
        for e in wf["edges"]:
            if e["source"] == ac_id and e["source_port"] == "aircraft":
                e["source"] = "mel_exp"
        wf["edges"].append({"id": "e_ac_m", "source": ac_id, "source_port": "aircraft", "target": "mel_exp", "target_port": "aircraft"})
        res = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        gate = next(r["ui"] for r in res["results"].values() if r["node_type"] == "ReleaseGate")
        self.assertEqual(gate["decision"], "NO-GO")
        self.assertTrue(any(c["code"] == "MEL-EXP" and c["status"] == "FAIL" for c in gate["checks"]))

    def test_mel_mutual_conflict_pack_plus_apu_triggers_nogo(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        ac_id = _node_by_type(wf, "AircraftConfig")["id"]
        wf["nodes"].append({"id": "m1", "type": "MELDeviation", "position": {"x": 280, "y": 100}, "params": {"mel_id": "MEL-21-51-01", "enabled": True}})
        wf["nodes"].append({"id": "m2", "type": "MELDeviation", "position": {"x": 320, "y": 100}, "params": {"mel_id": "MEL-49-10-01", "enabled": True}})
        for e in wf["edges"]:
            if e["source"] == ac_id and e["source_port"] == "aircraft":
                e["source"] = "m2"
        wf["edges"].append({"id": "e_ac_m1", "source": ac_id, "source_port": "aircraft", "target": "m1", "target_port": "aircraft"})
        wf["edges"].append({"id": "e_m1_m2", "source": "m1", "source_port": "aircraft", "target": "m2", "target_port": "aircraft"})
        res = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        gate = next(r["ui"] for r in res["results"].values() if r["node_type"] == "ReleaseGate")
        self.assertEqual(gate["decision"], "NO-GO")
        self.assertTrue(any(c["code"] == "MEL-CONFLICT" and c["status"] == "FAIL" for c in gate["checks"]))

    def test_mel_unverified_om_procedures_triggers_nogo(self) -> None:
        wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
        ac_id = _node_by_type(wf, "AircraftConfig")["id"]
        wf["nodes"].append(
            {"id": "m_om", "type": "MELDeviation", "position": {"x": 280, "y": 100},
             "params": {"mel_id": "MEL-21-51-01", "enabled": True, "om_verified": False}}
        )
        for e in wf["edges"]:
            if e["source"] == ac_id and e["source_port"] == "aircraft":
                e["source"] = "m_om"
        wf["edges"].append({"id": "e_ac_om", "source": ac_id, "source_port": "aircraft", "target": "m_om", "target_port": "aircraft"})
        res = self.engine.execute(wf, force_recompute=True, reference_utc="2026-12-24T17:30:00Z")
        gate = next(r["ui"] for r in res["results"].values() if r["node_type"] == "ReleaseGate")
        self.assertEqual(gate["decision"], "NO-GO")
        self.assertTrue(any(c["code"] == "MEL-OM" and c["status"] == "FAIL" for c in gate["checks"]))

    def test_asymmetric_becmg_deterioration_active_at_start_improvement_only_after_end(self) -> None:
        # Deteriorating BECMG 18/20 (good -> bad) applies from 18:00Z onwards
        taf_det = "TAF ZSSS 241500Z 2416/2516 02010KT 8000 SCT030 BECMG 2418/2420 0800 FG BKN002"
        ev_det = evaluate_taf_window(taf_det, eta_utc=datetime(2026, 12, 24, 18, 30, tzinfo=timezone.utc), window_half_hours=0.25)
        self.assertLessEqual(ev_det["worst_vis_m"], 800)

        # Improving BECMG 18/20 (bad -> good) MUST NOT take credit at 18:30Z (still during transition!)
        taf_imp = "TAF ZSSS 241500Z 2416/2516 02010KT 0600 FG OVC002 BECMG 2418/2420 8000 CAVOK"
        ev_imp = evaluate_taf_window(taf_imp, eta_utc=datetime(2026, 12, 24, 18, 30, tzinfo=timezone.utc), window_half_hours=0.25)
        self.assertEqual(ev_imp["worst_vis_m"], 600)

    def test_role_differentiated_prob30_ignored_at_dest_enforced_at_alternate(self) -> None:
        taf = "TAF ZSHC 241500Z 2416/2516 02008KT 8000 SCT030 PROB30 2418/2422 0900 BR BKN003"
        eta = datetime(2026, 12, 24, 19, 30, tzinfo=timezone.utc)
        dest_ev = evaluate_taf_window(taf, eta_utc=eta, role="DEST")
        altn_ev = evaluate_taf_window(taf, eta_utc=eta, role="ALTN")
        self.assertGreaterEqual(dest_ev["worst_vis_m"], 8000)
        self.assertLessEqual(altn_ev["worst_vis_m"], 900)

    def test_multi_segment_rvr_parsing_and_special_advisories_vaa_tca_swxa(self) -> None:
        m = parse_metar(
            "METAR ZSSS 241700Z 02010KT 0900 R36L/0550N R36R/0700U FG BKN002 08/08 Q1018",
            role="DEST", reference_utc=datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(m["lowest_rvr_m"], 550)
        self.assertEqual(len(m["rvr_reports"]), 2)

        adv = screen_special_advisories("VA ADVISORY SAKURAJIMA FL350 / TC ADVISORY TYPHOON / SWX ADVISORY HF COM MOD")
        self.assertTrue(adv["vaa_active"])
        self.assertTrue(adv["tca_active"])
        self.assertTrue(adv["swxa_active"])

    def test_notam_e_item_nlp_daily_schedule_military_wip_and_aircraft_exemption(self) -> None:
        raw = (
            "A1001/26 NOTAMN Q) ZBPE/QMRLC/IV/NBO/A/000/999/4005N11636E005 A) ZBAA "
            "B) 2612240000 C) 2612252359 E) RWY 36R/18L CLSD DAILY 0200-0600 DUE WIP EXC B737 MIL EXER"
        )
        # During 03:00Z for A320 -> active closure!
        res_a320 = parse_single_notam(
            raw, reference_utc=datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc), aircraft_code="A320-214"
        )
        self.assertTrue(res_a320["runway_closed"])
        # During 03:00Z for B737 -> exempted by EXC B737!
        res_b737 = parse_single_notam(
            raw, reference_utc=datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc), aircraft_code="B737-800"
        )
        self.assertFalse(res_b737["runway_closed"])
        self.assertTrue(res_b737["exempted_aircraft"])
        # Outside daily schedule (17:30Z) for A320 -> inactive!
        res_off = parse_single_notam(
            raw, reference_utc=datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc), aircraft_code="A320-214"
        )
        self.assertFalse(res_off["runway_closed"])
        self.assertTrue(res_off["schedule_inactive"])

    def test_icao_fpl_items_3_to_19_metric_s1070_non_rvsm_drops_w_and_aftn_acars(self) -> None:
        ofp_metric = {
            "flight_no": "AFL101", "aircraft_code": "B737-800", "registration": "B-5421",
            "dep_icao": "ZBAA", "dest_icao": "ZSSS", "altn_icao": "ZSHC",
            "rvsm_capable": True, "pbn_specs": ["RNAV5", "RNAV1", "RNP1"],
            "airspace_system": "CAAC_METRIC_RVSM", "assigned_meters": 10700, "effective_fl": 351,
            "airway_spec": "W40 A461 B208", "eet_min": 92, "cruise_tas_kt": 452,
            "reference_utc": "2026-12-24T17:30:00Z", "block_fuel_kg": 6100,
        }
        fpl = generate_icao_fpl(ofp_metric)
        self.assertIn("(FPL-AFL101-IS", fpl["icao_fpl"])
        self.assertIn("N0452S1070 W40 A461 B208", fpl["icao_fpl"])
        self.assertIn("WXY", fpl["items"]["item10"])
        self.assertIn("ZCZC", fpl["aftn_message"])
        self.assertIn("ACARS DISPATCH UPLINK", fpl["acars_uplink"])

        # Non-RVSM drops 'W' from Item 10a
        ofp_non_rvsm = {**ofp_metric, "rvsm_capable": False, "airspace_system": "NON_RVSM_BELOW_FL290", "effective_fl": 280}
        fpl2 = generate_icao_fpl(ofp_non_rvsm)
        self.assertNotIn("WXY", fpl2["items"]["item10"])
        self.assertIn("N0452F280", fpl2["icao_fpl"])

    def test_flight_following_nominal_vs_minimum_fuel_redispatch_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DispatchStore(Path(tmp) / "ff.db")
            rel = store.save_release(
                flight_no="AFL898", dep_icao="ZBAA", dest_icao="KLAX", audit_hash="ff123456",
                decision="GO", reference_utc="2026-12-24T17:30:00Z", created_by="disp", actor_role="DISPATCHER",
                workflow={}, ofp_release={
                    "flight_no": "AFL898", "trip_fuel_kg": 60000, "block_fuel_kg": 72000,
                    "redispatch_enabled": True, "navlog": [{"fix": "NOPAC1", "efob_kg": 45000}],
                }, provenance_ledger=[],
            )
            r_ok = store.add_flight_following_report(
                release_id=rel["release_id"], reporter_id="disp", fix_ident="NOPAC1",
                actual_fl=351, actual_efob_kg=45400,
            )
            self.assertEqual(r_ok["flight_following"][0]["status_flag"], "NOMINAL")
            self.assertEqual(r_ok["flight_following"][0]["redispatch_decision"], "CONTINUE_TO_FINAL_DEST")

            r_low = store.add_flight_following_report(
                release_id=rel["release_id"], reporter_id="disp", fix_ident="NOPAC1",
                actual_fl=351, actual_efob_kg=41500,
            )
            self.assertEqual(r_low["flight_following"][0]["status_flag"], "MINIMUM_FUEL_ADVISORY")
            self.assertEqual(r_low["flight_following"][0]["redispatch_decision"], "DIVERT_OR_RECLEAR_DEST1")

    def test_api_release_fpl_export_and_flight_following_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppSettings(env="development", allow_live_fetch=False, data_dir=tmp)
            client = TestClient(create_app(cfg))
            wf = _load_preset("01_trunk_standard_zbaa_zsss.json")
            ex = client.post("/api/execute", json={"workflow": wf, "reference_utc": "2026-12-24T17:30:00Z"}).json()
            ofp = next(r["ui"] for r in ex["results"].values() if r["node_type"] == "OFPBuilder")
            saved = client.post(
                "/api/releases",
                json={"workflow": wf, "ofp_release": ofp, "provenance_ledger": ex["provenance_ledger"], "audit_hash": ex["telemetry"]["audit_hash"]},
            ).json()["release"]
            rid = saved["release_id"]
            fpl = client.get(f"/api/releases/{rid}/fpl")
            self.assertEqual(fpl.status_code, 200)
            self.assertIn("(FPL-AFL102-IS", fpl.json()["icao_fpl"])

            ff = client.post(
                f"/api/releases/{rid}/flight-follow",
                json={"fix_ident": "OBLIK", "actual_fl": 351, "actual_efob_kg": 4200, "notes": "ON TIME"},
            )
            self.assertEqual(ff.status_code, 200)
            self.assertEqual(len(ff.json()["release"]["flight_following"]), 1)


class TestV3EnterpriseSecurityPKIAndConcurrency(unittest.TestCase):
    def test_ed25519_pki_dual_signoff_verifies_and_detects_sqlite_db_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pki.db"
            store = DispatchStore(db_path)
            rel = store.save_release(
                flight_no="AFL101", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="pki99999",
                decision="GO", reference_utc="2026-12-24T17:30:00Z", created_by="disp1", actor_role="DISPATCHER",
                workflow={}, ofp_release={"flight_no": "AFL101", "decision": "GO"}, provenance_ledger=[],
            )
            rid = rel["release_id"]
            store.sign_release(
                release_id=rid, role="DISPATCHER", signer_id="disp1", signer_name="D1",
                license_no="FD-1", expected_audit_hash="pki99999",
            )
            signed = store.sign_release(
                release_id=rid, role="CAPTAIN", signer_id="capt1", signer_name="C1",
                license_no="ATPL-1", expected_audit_hash="pki99999",
            )
            self.assertTrue(signed["pki_all_verified"])
            self.assertTrue(all(s["pki_verified"] for s in signed["signoffs"]))

            # Simulate insider DB tampering on canonical_payload without signer private key
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE signoffs SET canonical_payload = replace(canonical_payload, 'FD-1', 'FORGED-99') WHERE role = 'DISPATCHER'")
            conn.commit()
            conn.close()

            tampered = store.get_release(rid)
            self.assertFalse(tampered["pki_all_verified"])
            self.assertFalse(tampered["signoffs"][0]["pki_verified"])

    def test_chief_dispatcher_override_succeeds_on_data_val_and_upgrades_to_caution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DispatchStore(Path(tmp) / "ovr.db")
            rel = store.save_release(
                flight_no="AFL202", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="ovr12345",
                decision="NO-GO", reference_utc="2026-12-24T17:30:00Z", created_by="disp1", actor_role="DISPATCHER",
                workflow={}, ofp_release={
                    "flight_no": "AFL202", "decision": "NO-GO",
                    "checks": [{"code": "DATA-VAL", "status": "FAIL", "detail": "Feed glitch"}],
                }, provenance_ledger=[],
            )
            updated = store.add_override(
                release_id=rel["release_id"], check_code="DATA-VAL", approver_id="chief1",
                approver_name="Chief Dispatcher", approver_role="CHIEF_DISPATCHER", license_no="FD-CHIEF-01",
                justification="Verified raw AFTN METAR directly with Beijing meteorological office.",
            )
            self.assertEqual(updated["decision"], "CAUTION")
            self.assertEqual(len(updated["overrides"]), 1)

    def test_chief_dispatcher_override_strictly_rejected_on_hard_safety_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DispatchStore(Path(tmp) / "ovr_hard.db")
            rel = store.save_release(
                flight_no="AFL203", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="hard1234",
                decision="NO-GO", reference_utc="2026-12-24T17:30:00Z", created_by="disp1", actor_role="DISPATCHER",
                workflow={}, ofp_release={
                    "flight_no": "AFL203", "decision": "NO-GO",
                    "checks": [{"code": "WB-CG", "status": "FAIL"}, {"code": "RWY-PERF", "status": "FAIL"}, {"code": "FUEL-CAP", "status": "FAIL"}],
                }, provenance_ledger=[],
            )
            for hard_code in ("WB-CG", "RWY-PERF", "FUEL-CAP", "WB-MASS", "NTM-RWY"):
                with self.assertRaises(SignoffError):
                    store.add_override(
                        release_id=rel["release_id"], check_code=hard_code, approver_id="chief1",
                        approver_name="Chief", approver_role="CHIEF_DISPATCHER", license_no="FD-C1",
                        justification="Attempt to override non-overridable structural safety check.",
                    )

    def test_regular_dispatcher_forbidden_403_from_chief_override_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            users = (
                RBACUser("disp1", "Disp", "DISPATCHER", "FD-1", api_key="disp-secret-key-0001"),
                RBACUser("chief1", "Chief", "CHIEF_DISPATCHER", "FD-C1", api_key="chief-secret-key-0001"),
            )
            cfg = AppSettings(env="production", users=users, allow_live_fetch=False, data_dir=tmp)
            client = TestClient(create_app(cfg))
            rel = client.post(
                "/api/releases", headers={"X-API-Key": "disp-secret-key-0001"},
                json={"workflow": {}, "ofp_release": {"flight_no": "AFL1", "decision": "NO-GO", "checks": [{"code": "DATA-VAL", "status": "FAIL"}]}, "audit_hash": "abc12345"},
            ).json()["release"]
            r_forb = client.post(
                f"/api/releases/{rel['release_id']}/override",
                headers={"X-API-Key": "disp-secret-key-0001"},
                json={"check_code": "DATA-VAL", "justification": "Regular dispatcher cannot override"},
            )
            self.assertEqual(r_forb.status_code, 403)
            r_ok = client.post(
                f"/api/releases/{rel['release_id']}/override",
                headers={"X-API-Key": "chief-secret-key-0001"},
                json={"check_code": "DATA-VAL", "justification": "Chief dispatcher verified AFTN source bulletin"},
            )
            self.assertEqual(r_ok.status_code, 200)

    def test_pbkdf2_password_login_expiring_jwt_and_jti_revocation_returns_401(self) -> None:
        pw_hash = hash_password("SecureDispatch!2026", iterations=50_000)
        self.assertTrue(verify_password("SecureDispatch!2026", pw_hash))
        self.assertFalse(verify_password("wrong", pw_hash))

        with tempfile.TemporaryDirectory() as tmp:
            users = (RBACUser("disp_pw", "Disp PW", "DISPATCHER", "FD-88", password_hash=pw_hash),)
            cfg = AppSettings(
                env="production", users=users, session_secret="test-jwt-signing-secret-12345",
                allow_live_fetch=False, data_dir=tmp,
            )
            client = TestClient(create_app(cfg))
            bad = client.post("/api/auth/login", json={"user_id": "disp_pw", "password": "wrong"})
            self.assertEqual(bad.status_code, 401)

            ok = client.post("/api/auth/login", json={"user_id": "disp_pw", "password": "SecureDispatch!2026"})
            self.assertEqual(ok.status_code, 200)
            token = ok.json()["access_token"]
            hdr = {"Authorization": f"Bearer {token}"}

            me = client.get("/api/auth/me", headers=hdr)
            self.assertEqual(me.status_code, 200)
            self.assertEqual(me.json()["user_id"], "disp_pw")

            rev = client.post("/api/auth/revoke", headers=hdr)
            self.assertEqual(rev.status_code, 200)
            self.assertTrue(rev.json()["revoked"])

            after_rev = client.get("/api/auth/me", headers=hdr)
            self.assertEqual(after_rev.status_code, 401)

    def test_multi_tenant_airline_isolation_blocks_cross_airline_release_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            users = (
                RBACUser("u_a", "Airline A Disp", "DISPATCHER", "FD-A", api_key="key-airline-alpha-001", airline_id="AIR_ALPHA"),
                RBACUser("u_b", "Airline B Disp", "DISPATCHER", "FD-B", api_key="key-airline-bravo-001", airline_id="AIR_BRAVO"),
            )
            cfg = AppSettings(env="production", users=users, allow_live_fetch=False, data_dir=tmp)
            client = TestClient(create_app(cfg))

            rel_a = client.post(
                "/api/releases", headers={"X-API-Key": "key-airline-alpha-001"},
                json={"workflow": {}, "ofp_release": {"flight_no": "ALP101", "decision": "GO"}, "audit_hash": "aaa11111"},
            ).json()["release"]

            # Airline B cannot list or fetch Airline A's release
            list_b = client.get("/api/releases", headers={"X-API-Key": "key-airline-bravo-001"}).json()["releases"]
            self.assertEqual(len(list_b), 0)
            get_b = client.get(f"/api/releases/{rel_a['release_id']}", headers={"X-API-Key": "key-airline-bravo-001"})
            self.assertEqual(get_b.status_code, 404)

    def test_release_delay_auto_expiry_blocks_signoff_after_valid_until_utc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "exp.db"
            store = DispatchStore(db_path)
            rel = store.save_release(
                flight_no="AFL303", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="exp12345",
                decision="GO", reference_utc="2026-12-24T17:30:00Z", created_by="disp1", actor_role="DISPATCHER",
                workflow={}, ofp_release={"flight_no": "AFL303", "decision": "GO"}, provenance_ledger=[],
            )
            # Backdate valid_until_utc into the past
            past = (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE releases SET valid_until_utc = ? WHERE release_id = ?", (past, rel["release_id"]))
            conn.commit()
            conn.close()

            fetched = store.get_release(rel["release_id"])
            self.assertTrue(fetched["is_expired"])
            with self.assertRaises(SignoffError):
                store.sign_release(
                    release_id=rel["release_id"], role="DISPATCHER", signer_id="disp1",
                    signer_name="D1", license_no="FD-1", expected_audit_hash="exp12345",
                )

    def test_concurrent_dual_signoff_thread_race_allows_exactly_one_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DispatchStore(Path(tmp) / "race.db")
            rel = store.save_release(
                flight_no="AFL777", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="race1234",
                decision="GO", reference_utc="2026-12-24T17:30:00Z", created_by="disp1", actor_role="DISPATCHER",
                workflow={}, ofp_release={"flight_no": "AFL777", "decision": "GO"}, provenance_ledger=[],
            )
            outcomes: list[str] = []
            lock = threading.Lock()

            def attempt(idx: int) -> None:
                try:
                    store.sign_release(
                        release_id=rel["release_id"], role="DISPATCHER", signer_id=f"disp_{idx}",
                        signer_name=f"D{idx}", license_no=f"FD-{idx}", expected_audit_hash="race1234",
                    )
                    with lock:
                        outcomes.append("OK")
                except SignoffError:
                    with lock:
                        outcomes.append("REJECTED")

            threads = [threading.Thread(target=attempt, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(outcomes.count("OK"), 1)
            self.assertEqual(outcomes.count("REJECTED"), 5)

    def test_prometheus_metrics_endpoint_and_x_request_id_correlation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppSettings(env="development", allow_live_fetch=False, data_dir=tmp)
            client = TestClient(create_app(cfg))
            r_health = client.get("/api/health", headers={"X-Request-ID": "trace-abc-999"})
            self.assertEqual(r_health.headers.get("x-request-id"), "trace-abc-999")
            self.assertIn("003_flight_following_and_revocations", r_health.json()["schema_migrations"])

            r_met = client.get("/metrics")
            self.assertEqual(r_met.status_code, 200)
            self.assertIn("aeroflow_http_requests_total", r_met.text)
            self.assertIn("aeroflow_executions_total", r_met.text)

    def test_schema_migrations_001_002_003_idempotent_on_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "mig.db"
            s1 = DispatchStore(db_path)
            self.assertGreaterEqual(len(s1.schema_versions()), 4)
            self.assertIn("001_initial_schema", s1.schema_versions())
            self.assertIn("004_x509_occ_and_amendments", s1.schema_versions())
            s2 = DispatchStore(db_path)
            self.assertEqual(s2.applied_migrations, [])
            self.assertEqual(s2.schema_versions(), s1.schema_versions())

    def test_production_config_rejects_hot_reload_and_weak_credentials(self) -> None:
        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="strong-secret-key-123456", allow_hot_reload=True).validate()
        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="short").validate()


if __name__ == "__main__":
    unittest.main()

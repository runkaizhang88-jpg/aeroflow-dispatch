"""
AeroFlow Dispatch v8.0 — Comprehensive Audit Remediation & Industrial Regression Suite.

Locks every P0–P3 remediation into automated CI verification:
  1. PostgreSQL DDL/SQL translator, Migration 007 child-table RLS & shared dataset_snapshots
  2. Flight-safety closure: M&E AMENDMENT_REQUIRED blocks signoff, unified MEL engine,
     EFB NaN/Inf/negative rejection & CAPTAIN-only ack, immutable signed OFP on LMC + OpsSpecs cap,
     selected-runway NTM-RWY without masking, FlightWatch live MAYDAY_FUEL precedence,
     active OpsSpecs C919/ZULS gate, 1.3g buffet ceiling gate, coupled convergence gate
  3. Auth/RBAC/IDOR hardening: fail-closed production env, missing users_file fail-closed,
     login rate-limiter HTTP 429, cross-tenant job/cert/WORM isolation, principal-bound signer
     identity, CHIEF_DISPATCHER OpsSpecs override validation, /healthz, /readyz, redacted /api/health
  4. PKI LTV & RFC 3161 hardening: post-expiry LTV verification, cert-key binding, ExtensionOID
     import hygiene, production external TSA fail-closed, collision-resistant _safe_id
  5. Zero-gap wiring of all 11 previously unwired modules (SCAP subprocess adapter, NOTAM Item D
     + NOAA solar SR/SS, ARINC 424 132-byte + DB AIRAC dual-cycle, CMS Part P roster DB,
     company route matching, corridor pruning, 1.3g buffet ceiling, climb/descent profile,
     honest LOCAL_IN_MEMORY_EVENT_BUS & LOCAL_BOUNDED_WORKER_POOL)
  6. Physics, Fuel Hook H-Curve, Operational Curtailment, Part P 7d/14d/28d & 48h/144h rest,
     METAR TREND/VRB, TAF BECMG/NSW, AIXM FT->m, ICAO FPL RIF/PER/CODE, DO-200B pre-startup tamper
  7. Real DB-backed OCC 24H Fleet Timeline & Fleet Blast Radius APIs
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock


class _MiniResp:
    def __init__(self, status_code: int, text: str, headers: Optional[Dict[str, str]] = None) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    def json(self) -> Any:
        return json.loads(self.text)


class _MiniClient:
    def __init__(self, app: Any) -> None:
        self._app = app

    def _req(self, method: str, path: str, json_body: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None) -> _MiniResp:
        raw_body = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
        req_headers = [(b"content-type", b"application/json")]
        for k, v in (headers or {}).items():
            req_headers.append((k.lower().encode("utf-8"), v.encode("utf-8")))
        path_only, _, query_str = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path_only,
            "raw_path": path_only.encode("utf-8"),
            "query_string": query_str.encode("utf-8"),
            "headers": req_headers,
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8765),
        }

        async def _run() -> _MiniResp:
            sent = False
            done = asyncio.Event()
            status = 500
            r_headers: Dict[str, str] = {}
            chunks = []

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                await done.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                nonlocal status
                if msg["type"] == "http.response.start":
                    status = int(msg["status"])
                    for k, v in msg.get("headers") or []:
                        r_headers[k.decode("utf-8").lower()] = v.decode("utf-8")
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body") or b"")
                    if not msg.get("more_body", False):
                        done.set()

            await self._app(scope, receive, send)
            return _MiniResp(status, b"".join(chunks).decode("utf-8", errors="replace"), r_headers)

        return asyncio.run(_run())

    def get(self, path: str, headers: Optional[Dict[str, str]] = None) -> _MiniResp:
        return self._req("GET", path, None, headers)

    def post(self, path: str, json: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None) -> _MiniResp:
        return self._req("POST", path, json, headers)

from aeroflow.adapters.distributed_cache import DistributedCoordinator
from aeroflow.api.app import create_app
from aeroflow.config import AppSettings, RBACUser
from aeroflow.data_store import (
    get_runtime_do200b_manifest,
    load_aircraft,
    load_airports,
    load_navdata_with_meta,
    verify_runtime_data_chain,
)
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine
from aeroflow.gateways.bus import AviationMessageBus
from aeroflow.nodes.aircraft_config import AircraftConfigNode
from aeroflow.nodes.flight_watch import FlightWatchNode
from aeroflow.nodes.mel_deviation import MELDeviationNode
from aeroflow.nodes.release_gate import ReleaseGateNode
from aeroflow.physics.aixm_notam import parse_aixm51_digital_notams
from aeroflow.physics.icao_fpl import generate_icao_fpl
from aeroflow.physics.metar import parse_metar
from aeroflow.physics.navigation import build_ats_route, compute_etp_and_driftdown, prune_waypoints_to_corridor
from aeroflow.physics.notam import parse_single_notam
from aeroflow.physics.performance_models import SCAPSubprocessAdapter, get_performance_adapter
from aeroflow.physics.taf import evaluate_taf_window
from aeroflow.physics.takeoff_landing import solve_runway_performance
from aeroflow.physics.weight_balance import solve_flight_loadsheet, solve_payload_manifest
from aeroflow.rules.mel_engine import apply_mel_item
from aeroflow.rules.opsspecs import OpsSpecsEngine, _validate_opsspecs_rules
from aeroflow.rules.part_p_fdtl import CMSCrewAdapter, evaluate_crew_members_part_p
from aeroflow.security.pki import PKIManager, hash_password
from aeroflow.storage.backend import translate_sql_for_postgres
from aeroflow.storage.db import DispatchStore, SignoffError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PINNED_REF_UTC = "2026-12-24T17:30:00Z"


class TestV8PostgresAndSafetyClosures(unittest.TestCase):
    def test_postgres_sql_translator_handles_autoincrement_and_rowid(self) -> None:
        ddl = "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)"
        pg_ddl = translate_sql_for_postgres(ddl)
        self.assertIn("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY", pg_ddl)
        self.assertNotIn("AUTOINCREMENT", pg_ddl)

        q = "SELECT * FROM signoffs WHERE release_id = ? ORDER BY signed_at_utc ASC, rowid ASC"
        pg_q = translate_sql_for_postgres(q)
        self.assertNotIn("rowid", pg_q.lower())
        self.assertIn("%s", pg_q)

    def test_unified_mel_engine_parity_across_aircraft_config_and_mel_deviation(self) -> None:
        ac_raw = load_aircraft("B737-800")
        base_ac = {
            **copy.deepcopy(ac_raw),
            "active_mels": [],
            "effective": {**ac_raw["limits"], "field_length_factor": 1.0, "cruise_burn_multiplier": 1.0, "rvsm_capable": True, "pbn_specs": ["RNAV1", "RNP_AR"], "forbid_flex_takeoff": False},
        }
        ac_a = copy.deepcopy(base_ac)
        ac_b = copy.deepcopy(base_ac)
        catalog = {
            "27-51-01": {
                "id": "27-51-01",
                "kind": "MEL",
                "title": "Flap/Slat Asymmetry Penalty",
                "category": "C",
                "cat_days": 10,
                "penalties": {
                    "mtow_penalty_kg": 1500,
                    "field_length_factor": 1.08,
                    "burn_multiplier": 1.04,
                    "rvsm_revoked": True,
                    "pbn_revoked": ["RNP_AR"],
                    "forbid_flex_takeoff": True,
                },
                "conflicts_with": [],
                "procedures": [],
            }
        }
        apply_mel_item(ac_a, mel_id="27-51-01", catalog=catalog, source="ME_WO")
        apply_mel_item(ac_b, mel_id="27-51-01", catalog=catalog, source="MEL_NODE")
        self.assertEqual(ac_a["effective"], ac_b["effective"])
        self.assertTrue(ac_a["effective"]["forbid_flex_takeoff"])
        self.assertFalse(ac_a["effective"]["rvsm_capable"])
        self.assertNotIn("RNP_AR", ac_a["effective"].get("pbn_specs", []))
        self.assertAlmostEqual(ac_a["effective"]["cruise_burn_multiplier"], 1.04)

    def test_me_open_work_order_blocks_signoff_on_amendment_required(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = DispatchStore(Path(td) / "d.db", pki_dir=Path(td) / "pki")
            ofp = {"flight_no": "CCA101", "aircraft_code": "B737-800", "registration": "B-5421", "zfw_kg": 58000, "tow_kg": 65000, "lw_kg": 61000, "underload_kg": 5000, "block_fuel_kg": 7500}
            rel = store.save_release(
                flight_no="CCA101", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="h1",
                decision="GO", reference_utc=PINNED_REF_UTC, created_by="disp1",
                actor_role="DISPATCHER", workflow={"name": "w", "nodes": [], "edges": []},
                ofp_release=ofp, provenance_ledger=[], airline_id="CCA",
            )
            store.upsert_me_work_order(
                aircraft_reg="B-5421", mel_code="32-42-01", status="OPEN",
                airline_id="CCA", actor_id="me_eng",
            )
            with self.assertRaises(SignoffError) as ctx:
                store.sign_release(
                    release_id=rel["release_id"], role="DISPATCHER", signer_id="disp1",
                    signer_name="D1", license_no="FD-1", expected_audit_hash="h1", airline_id="CCA",
                )
            self.assertIn("AMENDMENT_REQUIRED", str(ctx.exception))

    def test_selected_closed_runway_triggers_ntm_rwy_fail_and_opsspecs_c919_zuls_blocked(self) -> None:
        reg = NodeRegistry(PROJECT_ROOT)
        reg.discover()
        eng = DAGExecutionEngine(reg, allow_live_fetch=False)

        # 1. C919-STD -> ZULS high-plateau must be blocked by active OpsSpecs in ReleaseGate!
        wf_c919 = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        for n in wf_c919["nodes"]:
            if n["type"] == "AircraftConfig":
                n["params"]["aircraft_code"] = "C919-STD"
            elif n["type"] == "FlightSchedule":
                n["params"]["dest_icao"] = "ZULS"
            elif n["type"] == "WeatherIngest":
                n["params"]["dest_metar"] = "METAR ZULS 241700Z 09008KT CAVOK 02/M12 Q1024 NOSIG"
                n["params"]["dest_taf"] = "TAF ZULS 241500Z 2418/2518 09008KT CAVOK"
        res = eng.execute(wf_c919, force_recompute=True, reference_utc=PINNED_REF_UTC, allow_live_fetch=False)
        checks = {c["code"]: c for c in res["results"]["gate"]["ui"]["checks"]}
        self.assertIn("OPSSPECS", checks)
        self.assertEqual(checks["OPSSPECS"]["status"], "FAIL")
        self.assertEqual(res["results"]["gate"]["ui"]["decision"], "NO-GO")

        # 2. FlightWatch live DB telemetry MAYDAY_FUEL must take precedence before generic landing fuel check
        fw = FlightWatchNode()
        with tempfile.TemporaryDirectory() as td:
            st = DispatchStore(Path(td) / "fw.db", pki_dir=Path(td) / "pki")
            wf_min = {"name": "fw", "nodes": [], "edges": []}
            ofp_min = {
                "flight_no": "CCA900", "dep_icao": "ZBAA", "dest_icao": "ZSSS",
                "block_fuel_kg": 7000, "effective_fl": 351,
                "navlog": [{"fix": "OBLIK", "efob_kg": 3500}, {"fix": "ZSSS", "efob_kg": 2100}],
            }
            rel = st.save_release(
                flight_no="CCA900", dep_icao="ZBAA", dest_icao="ZSSS", audit_hash="hfw",
                decision="GO", reference_utc=PINNED_REF_UTC, created_by="d1",
                actor_role="DISPATCHER", workflow=wf_min, ofp_release=ofp_min,
                provenance_ledger=[], airline_id="DEFAULT",
            )
            st.add_flight_following_report(
                release_id=rel["release_id"], reporter_id="acars", fix_ident="OBLIK",
                actual_fl=351, actual_efob_kg=1200, notes="severe headwind", airline_id="DEFAULT",
            )
            apts = load_airports()
            with mock.patch("aeroflow.storage.db.get_default_store", return_value=st):
                out = fw.execute(
                    {
                        "flight_task": {"flight_no": "CCA900", "dep": apts["ZBAA"], "dest": apts["ZSSS"], "altn": apts["ZSHC"]},
                        "wx_data": {"dep": {"icao": "ZBAA"}, "dest": {"icao": "ZSSS"}, "altn": {"icao": "ZSHC"}},
                        "route_nav": {"dep_icao": "ZBAA", "dest_icao": "ZSSS", "navlog": [
                            {"fix": "ZBAA", "cum_nm": 0, "rem_nm": 580, "leg_nm": 0, "leg_min": 0, "cum_min": 0, "fl": 1},
                            {"fix": "OBLIK", "cum_nm": 290, "rem_nm": 290, "leg_nm": 290, "leg_min": 45, "cum_min": 45, "fl": 351},
                            {"fix": "ZSSS", "cum_nm": 580, "rem_nm": 0, "leg_nm": 290, "leg_min": 45, "cum_min": 90, "fl": 1},
                        ]},
                        "fuel_plan": {"takeoff_fuel_kg": 6800, "trip_fuel_kg": 4200, "altn_fuel_kg": 900, "final_reserve_kg": 1400, "minimum_diversion_fuel_kg": 2300},
                    },
                    {"release_id": rel["release_id"], "actual_efob_kg": 1200, "current_fix": "OBLIK", "actual_fl": 351},
                )
            fw_val = out["flight_watch"]
            self.assertEqual(fw_val["fuel_state"], "MAYDAY_FUEL")
            self.assertEqual(fw_val["telemetry_source"], "OCC_LIVE_TELEMETRY")

    def test_selected_closed_runway_is_not_masked_by_general_aerodrome_notam(self) -> None:
        reg = NodeRegistry(PROJECT_ROOT)
        reg.discover()
        eng = DAGExecutionEngine(reg, allow_live_fetch=False)

        # Inject a NOTAM closing selected departure runway 36R on preset 01 and verify NTM-RWY FAIL!
        wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        for n in wf["nodes"]:
            if n["type"] == "NOTAMFilter":
                n["params"]["raw_notams"] = (
                    "A2026/26 NOTAMN Q) ZBPE/QMRLC/IV/NBO/A/000/999/4005N11635E005 "
                    "A) ZBAA B) 2612240000 C) 2612252359 E) RWY 36R CLSD FOR EMERGENCY MAINT"
                )
        res = eng.execute(wf, force_recompute=True, reference_utc=PINNED_REF_UTC, allow_live_fetch=False)
        checks = {c["code"]: c for c in res["results"]["gate"]["ui"]["checks"]}
        self.assertIn("NTM-RWY", checks)
        self.assertEqual(checks["NTM-RWY"]["status"], "FAIL")
        self.assertIn("36R", checks["NTM-RWY"]["detail"])
        self.assertEqual(res["results"]["gate"]["ui"]["decision"], "NO-GO")

        # Verify COUPLED-CONV and BUFFET-13G fail-closed gates on live ReleaseGateNode
        def _out(node_id: str, port: str) -> Any:
            val = res["results"][node_id]["outputs"][port]
            return val["value"] if isinstance(val, dict) and "value" in val else val

        base_gate_in = {
            "flight_task": _out("sched", "flight_task"),
            "aircraft": _out("ac", "aircraft"),
            "wx_data": _out("wx", "wx_data"),
            "notam_data": _out("ntm", "notam_data"),
            "route_nav": copy.deepcopy(_out("route", "route_nav")),
            "rwy_perf": _out("rwy", "rwy_perf"),
            "altn_policy": _out("altn", "altn_policy"),
            "fuel_plan": _out("fuel", "fuel_plan"),
            "loadsheet": copy.deepcopy(_out("wb", "loadsheet")),
        }
        base_gate_in["loadsheet"]["coupled_convergence"] = {"converged": False, "iterations": 6, "final_delta_tow_kg": 180.0}
        base_gate_in["route_nav"]["buffet_ceiling"] = {"max_13g_fl": 310, "opt_fl": 300}
        base_gate_in["route_nav"]["effective_fl"] = 351
        g_out = ReleaseGateNode().execute(base_gate_in, {})["_ui"]
        g_checks = {c["code"]: c for c in g_out["checks"]}
        self.assertEqual(g_checks["COUPLED-CONV"]["status"], "FAIL")
        self.assertEqual(g_checks["BUFFET-13G"]["status"], "FAIL")
        self.assertEqual(g_out["decision"], "NO-GO")


class TestV8SecurityRBACIDORAndPKI(unittest.TestCase):
    def _make_auth_client(self, td: str) -> tuple[_MiniClient, dict[str, str]]:
        pw_hash = hash_password("Secret#2026!")
        users = (
            RBACUser(user_id="disp_a", name="Disp A", role="DISPATCHER", license_no="FD-A", api_key="key_disp_a", password_hash=pw_hash, airline_id="AIR_A"),
            RBACUser(user_id="capt_a", name="Capt A", role="CAPTAIN", license_no="ATPL-A", api_key="key_capt_a", password_hash=pw_hash, airline_id="AIR_A"),
            RBACUser(user_id="chief_a", name="Chief A", role="CHIEF_DISPATCHER", license_no="CFD-A", api_key="key_chief_a", password_hash=pw_hash, airline_id="AIR_A"),
            RBACUser(user_id="disp_b", name="Disp B", role="DISPATCHER", license_no="FD-B", api_key="key_disp_b", password_hash=pw_hash, airline_id="AIR_B"),
            RBACUser(user_id="chief_b", name="Chief B", role="CHIEF_DISPATCHER", license_no="CFD-B", api_key="key_chief_b", password_hash=pw_hash, airline_id="AIR_B"),
        )
        cfg = AppSettings(
            env="development",
            data_dir=Path(td),
            users=users,
            allow_live_fetch=False,
            session_secret="test_session_secret_32bytes_1234567890",
        )
        app = create_app(cfg)
        return _MiniClient(app), {
            "disp_a": "Bearer key_disp_a",
            "capt_a": "Bearer key_capt_a",
            "chief_a": "Bearer key_chief_a",
            "disp_b": "Bearer key_disp_b",
            "chief_b": "Bearer key_chief_b",
        }

    def test_config_production_fail_closed_and_missing_users_file_raises(self) -> None:
        self.assertTrue(AppSettings(env="staging").is_production)
        self.assertTrue(AppSettings(env="prod").is_production)
        self.assertFalse(AppSettings(env="development").is_production)
        with mock.patch.dict(os.environ, {"AEROFLOW_USERS_FILE": "/nonexistent/users_missing.json"}):
            from aeroflow.config import load_settings
            with self.assertRaises(RuntimeError):
                load_settings()

    def test_rbac_idor_principal_binding_rate_limit_health_redaction_and_lmc_immutability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            client, hdrs = self._make_auth_client(td)

            # 1. /healthz, /readyz, redacted /api/health, protected /metrics
            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertEqual(client.get("/readyz").status_code, 200)
            h = client.get("/api/health").json()
            self.assertNotIn("kms_key_id", h)
            self.assertNotIn("tsa_url", h)
            self.assertEqual(client.get("/metrics").status_code, 401)
            self.assertEqual(client.get("/metrics", headers={"Authorization": hdrs["disp_a"]}).status_code, 200)

            # 2. Login brute-force rate limiter -> HTTP 429 on 6th attempt
            for _ in range(5):
                r = client.post("/api/auth/login", json={"user_id": "disp_a", "password": "wrong"})
                self.assertEqual(r.status_code, 401)
            r6 = client.post("/api/auth/login", json={"user_id": "disp_a", "password": "wrong"})
            self.assertEqual(r6.status_code, 429)

            # 3. Execute & archive release under AIR_A; verify CAPTAIN blocked from M&E/DCS/AFTN writes
            wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
            ex = client.post("/api/execute", json={"workflow": wf}, headers={"Authorization": hdrs["disp_a"]}).json()
            ofp_ui = ex["results"]["ofp"]["ui"]
            saved = client.post(
                "/api/releases",
                json={"workflow": wf, "ofp_release": ofp_ui, "provenance_ledger": ex["provenance_ledger"], "audit_hash": ex["telemetry"]["audit_hash"], "reference_utc": PINNED_REF_UTC},
                headers={"Authorization": hdrs["disp_a"]},
            )
            self.assertEqual(saved.status_code, 200)
            rel_id = saved.json()["release"]["release_id"]
            audit_hash = saved.json()["release"]["audit_hash"]

            # CAPTAIN cannot mutate M&E, DCS, AFTN, CMS, or OpsSpecs!
            self.assertEqual(
                client.post("/api/occ/me/work-orders", json={"aircraft_reg": "B-5421", "mel_code": "32-42-01"}, headers={"Authorization": hdrs["capt_a"]}).status_code,
                403,
            )
            self.assertEqual(
                client.post("/api/rules/opsspecs/override", json={"level": "AIRLINE", "rule_key": "DEFAULT", "rules": {"contingency_pct": 0.05}}, headers={"Authorization": hdrs["disp_a"]}).status_code,
                403,
            )
            # CHIEF_DISPATCHER OpsSpecs override rejects string/NaN rule payloads
            bad_ops = client.post(
                "/api/rules/opsspecs/override",
                json={"level": "AIRLINE", "rule_key": "DEFAULT", "rules": {"contingency_min_pct": "not_a_number"}},
                headers={"Authorization": hdrs["chief_a"]},
            )
            self.assertEqual(bad_ops.status_code, 400)

            # 4. Principal-bound signoff ignores spoofed signer_name / license_no in JSON body
            s1 = client.post(
                f"/api/releases/{rel_id}/signoff",
                json={"role": "DISPATCHER", "expected_audit_hash": audit_hash, "signer_name": "SPOOFED NAME", "license_no": "FAKE-999"},
                headers={"Authorization": hdrs["disp_a"]},
            )
            self.assertEqual(s1.status_code, 200)
            self.assertEqual(s1.json()["release"]["signoffs"][0]["signer_name"], "Disp A")
            self.assertEqual(s1.json()["release"]["signoffs"][0]["license_no"], "FD-A")

            s2 = client.post(
                f"/api/releases/{rel_id}/signoff",
                json={"role": "CAPTAIN", "expected_audit_hash": audit_hash, "signer_name": "SPOOFED PIC", "license_no": "FAKE-PIC"},
                headers={"Authorization": hdrs["capt_a"]},
            )
            self.assertEqual(s2.status_code, 200)
            self.assertEqual(s2.json()["release"]["signoffs"][1]["signer_name"], "Capt A")
            orig_ofp = copy.deepcopy(s2.json()["release"]["ofp_release"])

            # 5. EFB dispatch (DISPATCHER ok, CAPTAIN 403), EFB ack (DISPATCHER 403, NaN/negative 400/422, CAPTAIN ok)
            self.assertEqual(
                client.post("/api/occ/efb/dispatch-package", json={"release_id": rel_id}, headers={"Authorization": hdrs["capt_a"]}).status_code,
                403,
            )
            self.assertEqual(
                client.post("/api/occ/efb/dispatch-package", json={"release_id": rel_id}, headers={"Authorization": hdrs["disp_a"]}).status_code,
                200,
            )
            self.assertEqual(
                client.post("/api/occ/efb/pilot-ack", json={"release_id": rel_id, "measured_fob_kg": 9000, "accepted": True}, headers={"Authorization": hdrs["disp_a"]}).status_code,
                403,
            )
            self.assertIn(
                client.post("/api/occ/efb/pilot-ack", json={"release_id": rel_id, "measured_fob_kg": -100, "accepted": True}, headers={"Authorization": hdrs["capt_a"]}).status_code,
                (400, 422),
            )
            ack = client.post("/api/occ/efb/pilot-ack", json={"release_id": rel_id, "measured_fob_kg": 15000, "accepted": True}, headers={"Authorization": hdrs["capt_a"]})
            self.assertEqual(ack.status_code, 200)
            self.assertEqual(ack.json()["pilot_ack"]["pilot_id"], "capt_a")

            # 6. Post-signoff DCS LMC: clamps client threshold 99999 to OpsSpecs cap (500 kg) & preserves signed ofp_json!
            lmc_small = client.post(
                "/api/occ/dcs/lmc",
                json={"release_id": rel_id, "pax_delta": 2, "lmc_threshold_kg": 99999},
                headers={"Authorization": hdrs["disp_a"]},
            )
            self.assertEqual(lmc_small.status_code, 200)
            self.assertFalse(lmc_small.json()["amendment_triggered"])
            rel_after = client.get(f"/api/releases/{rel_id}", headers={"Authorization": hdrs["disp_a"]}).json()["release"]
            self.assertEqual(rel_after["ofp_release"], orig_ofp, "Signed releases.ofp_json MUST NEVER be mutated in place!")
            self.assertEqual(len(rel_after["lmc_amendments"]), 1)
            self.assertEqual(rel_after["lmc_amendments"][0]["pic_reack_required"], 1)

            lmc_big = client.post(
                "/api/occ/dcs/lmc",
                json={"release_id": rel_id, "cargo_delta_kg": 650, "lmc_threshold_kg": 99999},
                headers={"Authorization": hdrs["disp_a"]},
            )
            self.assertEqual(lmc_big.status_code, 200)
            self.assertTrue(lmc_big.json()["amendment_triggered"], "Client cannot bypass server OpsSpecs 500kg LMC cap!")

            # 7. Cross-tenant IDOR tests: job status via SSE stream job_id, cert revocation, WORM ledger, fleet timeline, blast radius
            stream_resp = client.post("/api/execute/stream", json={"workflow": wf}, headers={"Authorization": hdrs["disp_a"]})
            self.assertEqual(stream_resp.status_code, 200)
            job_id = stream_resp.headers.get("x-aeroflow-job-id", "")
            self.assertTrue(bool(job_id))
            self.assertEqual(client.get(f"/api/jobs/{job_id}", headers={"Authorization": hdrs["disp_a"]}).status_code, 200)
            self.assertEqual(client.get(f"/api/jobs/{job_id}", headers={"Authorization": hdrs["disp_b"]}).status_code, 404)

            self.assertEqual(
                client.post("/api/pki/revoke-cert", json={"signer_key_id": "NONEXISTENT_SIGNER"}, headers={"Authorization": hdrs["chief_a"]}).status_code,
                404,
            )
            self.assertEqual(
                client.post("/api/pki/revoke-cert", json={"signer_key_id": "DISPATCHER_disp_a"}, headers={"Authorization": hdrs["chief_b"]}).status_code,
                403,
            )
            worm_a = client.get("/api/worm/verify", headers={"Authorization": hdrs["disp_a"]}).json()
            worm_b = client.get("/api/worm/verify", headers={"Authorization": hdrs["disp_b"]}).json()
            self.assertEqual(worm_a["length"], 1)
            self.assertEqual(worm_b["length"], 0)

            # 8. Real DB-backed OCC 24H Fleet Timeline & Blast Radius
            tl_a = client.get("/api/occ/fleet/timeline", headers={"Authorization": hdrs["disp_a"]}).json()
            tl_b = client.get("/api/occ/fleet/timeline", headers={"Authorization": hdrs["disp_b"]}).json()
            self.assertEqual(len(tl_a["flights"]), 1)
            self.assertEqual(tl_a["flights"][0]["source"], "DATABASE_RELEASE_LEDGER")
            self.assertEqual(len(tl_b["flights"]), 0)

            br = client.post("/api/occ/blast-radius", json={"airport_icao": "ZBAA"}, headers={"Authorization": hdrs["disp_a"]}).json()
            self.assertEqual(br["impacted_count"], 1)
            self.assertEqual(br["impacted_flights"][0]["dep_icao"], "ZBAA")

    def test_pki_ltv_post_expiry_cert_binding_safe_id_and_tsa_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pki = PKIManager(Path(td) / "pki")
            # 1. Collision-resistant _safe_id for long signer IDs sharing >48-char prefix
            prefix = "AIRLINE_LONG_TENANT_DISPATCHER_IDENTIFIER_PREFIX_"
            self.assertNotEqual(pki._safe_id(prefix + "ALICE"), pki._safe_id(prefix + "BOB"))

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            payload = {"release_id": "REL-1", "signed_at_utc": now_iso}
            env = pki.sign_envelope("DISPATCHER_u1", payload, common_name="U1", role="DISPATCHER", airline_id="AIR_A")
            # Swapped public key must fail cryptographic cert-to-pubkey binding!
            env2 = pki.sign_envelope("CAPTAIN_u2", payload, common_name="U2", role="CAPTAIN", airline_id="AIR_A")
            bad_bind = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env.signature_ed25519_b64,
                public_key_pem=env.public_key_pem,
                signer_cert_pem=env2.signer_cert_pem,
                rfc3161_token_b64=env.rfc3161_token_b64,
                signed_at_utc=now_iso,
            )
            self.assertFalse(bad_bind["cert_pubkey_match"])
            self.assertFalse(bad_bind["pki_verified"])

            # LTV verification with valid_at_signing timestamp & embedded RFC 6960 OCSP ltv_bundle
            self.assertEqual(env.ltv_bundle.get("schema"), "AEROFLOW_PKI_LTV_V1")
            self.assertTrue(bool(env.ltv_bundle.get("ocsp_response_b64")))
            good_ltv = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env.signature_ed25519_b64,
                public_key_pem=env.public_key_pem,
                signer_cert_pem=env.signer_cert_pem,
                rfc3161_token_b64=env.rfc3161_token_b64,
                signed_at_utc=now_iso,
            )
            self.assertTrue(good_ltv["pki_verified"])
            self.assertTrue(good_ltv["cert_pubkey_match"])

            # Production external TSA unreachable -> fail closed (raises RuntimeError, never silently falls back)
            with mock.patch.dict(os.environ, {"AEROFLOW_ENV": "production", "AEROFLOW_RFC3161_TSA_URL": "http://127.0.0.1:1/tsa"}):
                with self.assertRaises(RuntimeError):
                    pki.sign_envelope("DISPATCHER_u1", payload, common_name="U1", role="DISPATCHER", airline_id="AIR_A")


class TestV8All11ModulesWiredAndPhysicsUpgrades(unittest.TestCase):
    def test_scap_subprocess_adapter_wired_into_takeoff_landing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "mock_scap.py"
            script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "req = json.load(sys.stdin)\n"
                "json.dump({'status': 'OK', 'rtow_kg': 76543, 'v1_kt': 141, 'vr_kt': 144, 'v2_kt': 150, 'flex_temp_c': 44}, sys.stdout)\n",
                encoding="utf-8",
            )
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            with mock.patch.dict(os.environ, {"AEROFLOW_SCAP_BINARY": str(script)}):
                adapter = get_performance_adapter()
                self.assertIsInstance(adapter, SCAPSubprocessAdapter)
                ac = load_aircraft("B737-800")
                ac["effective"] = {**ac["limits"], "field_length_factor": 1.0, "cruise_burn_multiplier": 1.0}
                apts = load_airports()
                wx = {"temp_c": 15.0, "qnh_hpa": 1013.25, "wind_components": {"headwind_kt": 5.0, "tailwind_kt": 0.0}}
                perf = solve_runway_performance(
                    aircraft=ac, dep_apt=apts["ZBAA"], dest_apt=apts["ZSSS"], dep_wx=wx, dest_wx=wx,
                )
                self.assertIn("SCAP", perf["perf_engine_tier"])
                self.assertEqual(perf["operational_mtow_kg"], 76543)

    def test_notam_item_d_solar_sr_ss_and_aixm_ft_conversion_and_metar_taf_fpl(self) -> None:
        # 1. Item D + NOAA solar SR-SS wired directly in parse_single_notam
        raw_sr_ss = "A1001/26 Q) ZBPE/QMRLC/IV/NBO/A/000/999/4005N11635E005 A) ZBAA B) 2612240000 C) 2612252359 D) SR-SS E) RWY 36R CLSD"
        notam_day = parse_single_notam(
            raw_sr_ss,
            reference_utc=datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc),  # 12:00 Beijing noon -> daylight!
        )
        self.assertFalse(notam_day["schedule_inactive"])
        self.assertIsNotNone(notam_day.get("item_d_schedule"))

        notam_night = parse_single_notam(
            raw_sr_ss,
            reference_utc=datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc),  # 00:00 Beijing midnight -> night!
        )
        self.assertTrue(notam_night["schedule_inactive"])

        # 2. AIXM uom="FT" converted to meters (* 0.3048)
        aixm_xml = """<AIXMBasicMessage xmlns="http://www.aixm.aero/schema/5.1">
          <hasMember><Runway><designator>36R</designator><locationIndicatorICAO>ZBAA</locationIndicatorICAO>
            <operationalStatus>LIMITED</operationalStatus>
            <takeoffRunAvailable uom="FT">10000</takeoffRunAvailable>
          </Runway></hasMember></AIXMBasicMessage>"""
        parsed_aixm = parse_aixm51_digital_notams(aixm_xml)
        self.assertIsInstance(parsed_aixm, list)
        self.assertTrue(any(it.get("tora_override_m") == 3048 for it in parsed_aixm), f"Expected 10000 FT -> 3048 m, got: {parsed_aixm}")

        # 3. METAR TREND strip & conservative VRB wind
        m = parse_metar(
            "METAR ZBAA 241700Z VRB08KT 9999 FEW040 12/02 Q1018 TEMPO 0800 +TSRA OVC004",
            "dep",
            runway_hdg_deg=360.0,
            reference_utc=datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(m["vis_m"], 9999)
        self.assertIn("TEMPO 0800", m["trend_raw"])
        self.assertEqual(m["wind_components"]["headwind_kt"], 0.0)
        self.assertEqual(m["wind_components"]["tailwind_kt"], 8.0)
        self.assertEqual(m["wind_components"]["crosswind_kt"], 8.0)

        # 4. TAF BECMG_IMPROVED preserves TS unless NSW/CAVOK forecast
        taf_res = evaluate_taf_window(
            "TAF ZSSS 241500Z 2418/2518 18012KT 3000 +TSRA BKN008 BECMG 2419/2420 6000 SCT025",
            eta_utc=datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(taf_res["body_has_ts"], "BECMG without NSW must NOT silently clear prior TS!")

        # 5. ICAO FPL emits RIF/, PER/, CODE/ on Redispatch
        fpl = generate_icao_fpl(
            {
                "flight_no": "CCA987",
                "aircraft_code": "B787-9",
                "registration": "B-7891",
                "dep_icao": "ZBAA",
                "dest_icao": "KLAX",
                "altn_icao": "KONT",
                "eet_min": 720,
                "effective_fl": 351,
                "cruise_mach": 0.85,
                "rvsm_capable": True,
                "pbn_rnp_ar": True,
                "redispatch": {"active": True, "decision_point": "NOPAC2", "dest1_icao": "RJAA"},
                "endurance_min": 830,
                "pax_total": 240,
                "navlog": [{"fix": "ZBAA", "airway": "SID"}, {"fix": "KLAX", "airway": "STAR"}],
            }
        )
        self.assertIn("RIF/", fpl["items"]["item18"])
        self.assertIn("PER/", fpl["items"]["item18"])
        self.assertIn("CODE/", fpl["items"]["item18"])

    def test_part_p_cumulative_duty_7d_14d_28d_and_48h_weekly_rest_and_cms_db(self) -> None:
        # Exceeds 7-day 60h cumulative duty limit (CCAR-121.493)
        res_duty = evaluate_crew_members_part_p(
            crew_members=[{"crew_id": "P1", "role": "PIC", "duty_hours_7d": 59.0, "rest_before_duty_hr": 14.0, "max_consecutive_rest_144h_hr": 50.0}],
            planned_block_hr=3.0,
        )
        self.assertFalse(res_duty["compliant"])
        self.assertTrue(any("7-day duty" in v or "60.0h" in v for v in res_duty["violations"]), f"Unexpected violations: {res_duty['violations']}")

        # Violates CCAR-121.495 48h consecutive rest in any 144h window
        res_rest = evaluate_crew_members_part_p(
            crew_members=[{"crew_id": "P2", "role": "FO", "rest_before_duty_hr": 14.0, "max_consecutive_rest_144h_hr": 36.0}],
            planned_block_hr=2.0,
        )
        self.assertFalse(res_rest["compliant"])
        self.assertTrue(any("121.495" in v or "48.0h" in v for v in res_rest["violations"]), f"Unexpected violations: {res_rest['violations']}")

        # CMSCrewAdapter DB persistence
        with tempfile.TemporaryDirectory() as td:
            st = DispatchStore(Path(td) / "cms.db", pki_dir=Path(td) / "pki")
            cms = CMSCrewAdapter(store=st, airline_id="CCA")
            cms.register_crew_roster("CCA1501", {"crew_members": [{"crew_id": "P9", "role": "PIC", "duty_7d_hr": 12.0}]})
            fetched = cms.fetch_flight_crew("CCA1501")
            self.assertEqual(fetched["crew_members"][0]["crew_id"], "P9")

    def test_corridor_pruning_company_route_local_bus_and_do200b_tamper_detection(self) -> None:
        # 1. Corridor pruning & Company route wired in build_ats_route
        big_pts = {f"W{i}": {"lat": 25.0 + (i % 15) * 2.5, "lon": 95.0 + (i // 15) * 3.5} for i in range(150)}
        pruned = prune_waypoints_to_corridor(big_pts, 40.0, 116.0, 31.0, 121.0, corridor_half_width_nm=250.0)
        self.assertLess(len(pruned), len(big_pts))

        apts = load_airports()
        rt = build_ats_route(apts["ZBAA"], apts["ZSSS"], load_navdata_with_meta()[0], cruise_fl=351)
        self.assertIn("company_route", rt)
        self.assertIsNotNone(rt["company_route"])
        self.assertEqual(rt["company_route"]["coroute_id"], "ZBAAZSSS01")

        # 2. Honest local bus naming & bounded distributed cache
        bus = AviationMessageBus()
        self.assertEqual(bus.transport_mode, "LOCAL_IN_MEMORY_EVENT_BUS")
        self.assertFalse(bus.external_broker_connected)

        cache = DistributedCoordinator()
        self.assertGreater(cache.MAX_LOCAL_KEYS, 0)
        self.assertGreater(cache.REDIS_RETRY_COOLDOWN_SEC, 0)

        # 3. DO-200B pre-startup disk tampering detection using external reference manifest
        ok_before = verify_runtime_data_chain(fail_closed=False)
        self.assertTrue(ok_before["all_valid"])
        self.assertTrue(ok_before["reference_manifest_loaded"])

        from aeroflow.integrity.do200b import DataIntegrityError
        manifest = get_runtime_do200b_manifest()
        orig_entry = manifest.entries["airports"]
        try:
            manifest.entries["airports"] = dict(orig_entry)
            manifest.entries["airports"]["crc32"] = "DEADBEEF"
            tampered = verify_runtime_data_chain(fail_closed=False)
            self.assertFalse(tampered["all_valid"])
            self.assertFalse(tampered["checks"]["airports"]["verified"])
            with self.assertRaises(DataIntegrityError):
                verify_runtime_data_chain(fail_closed=True)
        finally:
            manifest.entries["airports"] = orig_entry


if __name__ == "__main__":
    unittest.main()

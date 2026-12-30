"""
AeroFlow Dispatch v6.0 Industrial Roadmap End-to-End & Unit Regression Suite.

Covers all 6 Modules of `Aeroflow_Dispatch_V5_Industrial_Roadmap`:
  1. Module 1: Runway-end (ICAO, RunwayIdent) DB (36R vs 18L), aircraft-authentic flaps
     (A320 CONF_1F/2/3, B787 FLAP_5/15/20), CCAR-25 3-curve unbalanced field length &
     [V1_min, V1_max] shift with CWY/SWY, UNSURVEYED_RUNWAY fail-closed block, PerformanceEngineAdapter.
  2. Module 2: 2000-ft climb/descent integration, 1.3g buffet OPT/MAX FL, ETOPS leg-by-leg
     wind integration, offline 5 NM DEM Tibetan Plateau oxygen envelope, B044 DEST_1 weather
     invalidation, 3-envelope W&B (ZFW/TOW/LW) + IATA AHM 517/518 LDM export.
  3. Module 3: 132-byte ARINC 424-20+ (DB/PG/PC/UC/UR/AS), AIRAC ACTIVE/STAGED CRC32 cutover,
     Company Route + Great-Circle Corridor pruning, ICAO NOTAM Item D composite time windows,
     AFTN/AMHS FPL -> ACK -> CTOT state machine.
  4. Module 4: 5-Level Versioned OpsSpecs Engine (floor protection), CMS Part P FDTL auto-calc
     (WOCL, 28d/365d caps, 90d recency), EFB bidirectional sync API.
  5. Module 5: Encrypted PKI private keys at rest, external CMS/PKCS#7 RFC 3161 EKU rejection
     of forged DER blobs, strict tenant RLS checkout, decoupled DispatchJobQueue, CCAR-121.695 WORM vault.
  6. Module 6: RTCA DO-200B CRC32 data chain integrity & fail-closed tamper detection.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from aeroflow.api.app import create_app
from aeroflow.config import AppSettings
from aeroflow.data_store import load_aircraft, load_airports
from aeroflow.gateways.bus import AviationMessageBus
from aeroflow.integrity.do200b import DataChainManifest, DataIntegrityError, compute_crc32_hex
from aeroflow.physics.arinc424 import AIRACDualCycleManager, parse_arinc424_full_132
from aeroflow.physics.dem import sample_dem_elevation_ft, solve_depressurization_oxygen_envelope
from aeroflow.physics.navigation import compute_etp_and_driftdown, match_company_route, prune_waypoints_to_corridor
from aeroflow.physics.notam import parse_icao_item_d_schedule
from aeroflow.physics.performance import (
    compute_1_3g_buffet_ceiling,
    compute_cost_index_cruise,
    integrate_climb_descent_profile,
    optimize_redispatch_decision_point,
)
from aeroflow.physics.performance_models import (
    OpenTEMAdapter,
    SCAPSubprocessAdapter,
    get_runway_end_survey,
)
from aeroflow.physics.takeoff_landing import solve_runway_performance
from aeroflow.physics.weight_balance import solve_flight_loadsheet, solve_payload_manifest
from aeroflow.rules.opsspecs import OpsSpecsEngine
from aeroflow.rules.part_p_fdtl import CMSCrewAdapter, evaluate_part_p_fdtl
from aeroflow.security.pki import PKIManager
from aeroflow.storage.backend import StorageBackend
from aeroflow.storage.worm import WORMComplianceArchive
from aeroflow.workers.queue import DispatchJobQueue
from tests.test_security_and_adapters import asgi_request

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_ac(code: str) -> dict:
    ac = load_aircraft(code)
    ac["effective"] = {
        "oew_kg": ac["limits"]["oew_kg"],
        "mzfw_kg": ac["limits"]["mzfw_kg"],
        "mtow_kg": ac["limits"]["mtow_kg"],
        "mlw_kg": ac["limits"]["mlw_kg"],
        "max_cruise_fl": ac["limits"]["max_cruise_fl"],
        "field_length_factor": 1.0,
        "cruise_burn_multiplier": 1.0,
    }
    return ac


class TestV6IndustrialRoadmap(unittest.TestCase):
    # ---------------- Module 1 ----------------
    def test_m1_runway_end_db_opposite_ends_and_no_generic_screen(self) -> None:
        s36r = get_runway_end_survey("ZBAA", "36R")
        s18l = get_runway_end_survey("ZBAA", "18L")
        self.assertEqual(s36r["survey_status"], "SURVEYED")
        self.assertEqual(s18l["survey_status"], "SURVEYED")
        # Opposite ends have opposite slope sign and distinct obstacles / displaced threshold
        self.assertNotEqual(s36r["slope_profile"][0][1], s18l["slope_profile"][0][1])
        self.assertNotEqual(s36r["etod_obstacles"][0]["id"], s18l["etod_obstacles"][0]["id"])
        self.assertEqual(s18l["displaced_threshold_m"], 200)

        # Unsurveyed airport returns UNSURVEYED_RUNWAY with NO fake GENERIC_SCREEN obstacle
        s_unk = get_runway_end_survey("ZZZZ", "09")
        self.assertEqual(s_unk["survey_status"], "UNSURVEYED_RUNWAY")
        self.assertEqual(s_unk["etod_obstacles"], [])

    def test_m1_aircraft_authentic_flaps_and_unbalanced_v1_window_shift(self) -> None:
        apts = load_airports()
        wx = {"temp_c": 28.0, "qnh_hpa": 1008.0, "density_alt_ft": 1900.0, "wind_components": {"headwind_kt": 0.0, "tailwind_kt": 0.0}, "is_wet_runway": False}

        # A320 uses Airbus CONF_1F / CONF_2 / CONF_3
        ac_a320 = _make_ac("A320-214")
        r_a320 = solve_runway_performance(
            aircraft=ac_a320, dep_apt=apts["ZBAA"], dest_apt=apts["ZSSS"],
            dep_wx=wx, dest_wx=wx, dep_runway_ident="36R",
        )
        self.assertIn(r_a320["selected_flap"], ("CONF_1F", "CONF_2", "CONF_3"))
        self.assertEqual(r_a320["perf_engine_tier"], "NON_CERTIFIED_TEM")

        # Short runway (fixed FLAP_5): adding Clearway shifts V1_min downward and expands unbalanced field-length RTOW
        short_apt = {**apts["ZBAA"], "longest_rwy_m": 2050}
        ac_738 = _make_ac("B737-800")
        r_base = solve_runway_performance(
            aircraft=ac_738, dep_apt=short_apt, dest_apt=apts["ZSSS"],
            dep_wx=wx, dest_wx=wx, flap_setting="FLAP_5", clearway_m=0.0, stopway_m=0.0, actual_tow_kg=64000.0,
        )
        r_cwy = solve_runway_performance(
            aircraft=ac_738, dep_apt=short_apt, dest_apt=apts["ZSSS"],
            dep_wx=wx, dest_wx=wx, flap_setting="FLAP_5", clearway_m=300.0, stopway_m=0.0, actual_tow_kg=64000.0,
        )
        self.assertLessEqual(r_cwy["v1_min_kt"], r_base["v1_min_kt"])
        self.assertGreaterEqual(r_cwy["fll_mtow_kg"], r_base["fll_mtow_kg"])

        # SCAPSubprocessAdapter fails closed if binary is not configured
        scap = SCAPSubprocessAdapter(executable_path="/nonexistent/scap_bin")
        self.assertFalse(scap.is_available())
        with self.assertRaises(RuntimeError):
            scap.compute_takeoff_limits({})
        self.assertEqual(OpenTEMAdapter().TIER, "NON_CERTIFIED_TEM")

    # ---------------- Module 2 ----------------
    def test_m2_climb_descent_13g_buffet_etops_dem_and_b044_dest1_gate(self) -> None:
        ac_789 = _make_ac("B787-9")
        # B787-9 CI range is [0, 500]
        m_lo, _ = compute_cost_index_cruise(ac_789["performance"], 0, 370, 370)
        m_mid, _ = compute_cost_index_cruise(ac_789["performance"], 250, 370, 370)
        m_hi, _ = compute_cost_index_cruise(ac_789["performance"], 500, 370, 370)
        self.assertLess(m_lo, m_mid)
        self.assertLess(m_mid, m_hi)

        # 1.3g buffet ceiling drops at heavy mass
        b_heavy = compute_1_3g_buffet_ceiling(ac_789, 250000.0, 0.85)
        b_light = compute_1_3g_buffet_ceiling(ac_789, 165000.0, 0.84)
        self.assertGreaterEqual(b_light["max_fl_buffet"], b_heavy["max_fl_buffet"])

        # 2000-ft climb/descent step integration responds to headwind vs tailwind
        cd_tw = integrate_climb_descent_profile(aircraft=ac_789, start_mass_kg=220000.0, cruise_fl=370, climb_wind_kt=50.0)
        cd_hw = integrate_climb_descent_profile(aircraft=ac_789, start_mass_kg=220000.0, cruise_fl=370, climb_wind_kt=-50.0)
        self.assertGreater(cd_tw["climb_dist_nm"], cd_hw["climb_dist_nm"])

        # ETOPS leg-by-leg integration responds to wind
        fixes = [
            {"ident": "ZBAA", "lat": 40.08, "lon": 116.58, "frac": 0.0, "leg_nm": 0, "mora_ft": 8000},
            {"ident": "NOPAC1", "lat": 52.0, "lon": 165.0, "frac": 0.5, "leg_nm": 2400, "mora_ft": 6000},
            {"ident": "KLAX", "lat": 33.94, "lon": -118.41, "frac": 1.0, "leg_nm": 2800, "mora_ft": 8000},
        ]
        etp_hw = compute_etp_and_driftdown(fixes, 5200.0, -60.0, 0.0, ac_789, 8000, etops_rule_min=180)
        etp_tw = compute_etp_and_driftdown(fixes, 5200.0, 60.0, 0.0, ac_789, 8000, etops_rule_min=180)
        self.assertEqual(etp_hw["cfs_method"], "LEG_BY_LEG_4D_WIND_INTEGRATION")
        self.assertNotEqual(etp_hw["cfs_fuel_required_kg"], etp_tw["cfs_fuel_required_kg"])

        # Offline DEM Tibetan Plateau oxygen escape envelope
        self.assertGreater(sample_dem_elevation_ft(31.0, 90.0), 14000)
        tib_route = [{"lat": 30.57, "lon": 103.95}, {"lat": 30.1, "lon": 97.0}, {"lat": 29.30, "lon": 90.91}]
        o2_std = solve_depressurization_oxygen_envelope(waypoints=tib_route, cruise_fl=340, oxygen_endurance_min=15.0)
        o2_ext = solve_depressurization_oxygen_envelope(waypoints=tib_route, cruise_fl=340, oxygen_endurance_min=140.0)
        self.assertFalse(o2_std["compliant"])
        self.assertTrue(o2_ext["compliant"])

        # B044 Redispatch auto-invalidates if DEST_1 weather is below minima
        apts = load_airports()
        route_dummy = {
            "route_dist_nm": 5200.0, "cruise_tas_kt": 485.0, "avg_wind_comp_kt": 20.0,
            "navlog": [
                {"fix": "ZBAA", "lat": 40.08, "lon": 116.58, "cum_nm": 0},
                {"fix": "PANC", "lat": 61.17, "lon": -149.99, "cum_nm": 3400},
                {"fix": "KLAX", "lat": 33.94, "lon": -118.41, "cum_nm": 5200},
            ],
        }
        rd_bad = optimize_redispatch_decision_point(
            aircraft=ac_789, route=route_dummy, dest1_apt=apts["PANC"],
            contingency_pct=0.05, std_trip_kg=62000.0, altn2_fuel_kg=3500.0, final_reserve_kg=2200.0,
            dest1_wx_ok=False,
        )
        self.assertFalse(rd_bad["optimized"])
        self.assertIn("invalidated", rd_bad["reason"].lower())

        # 3-envelope W&B + IATA LDM export
        man = solve_payload_manifest(aircraft=ac_789, pax_fwd=80, pax_mid=100, pax_aft=80, cargo_fwd_kg=3500, cargo_aft_kg=3500)
        ls = solve_flight_loadsheet(aircraft=ac_789, manifest=man, takeoff_fuel_kg=70000.0, trip_fuel_kg=58000.0)
        self.assertTrue(ls["three_envelope_verified"])
        self.assertIn("LDM", ls["iata_ldm"])

    # ---------------- Module 3 ----------------
    def test_m3_arinc424_132_airac_cutover_coroute_item_d_and_aftn_fsm(self) -> None:
        sample_132 = "\n".join([
            "SCANP ZBAA  GRW36R    12467     N40044800E116350400",
            "SCANDB       BG       1         N40050000E116300000",
            "SCANUCZB    PEK_TMA   1         N40050000E116300000",
        ])
        parsed = parse_arinc424_full_132(sample_132, airac_cycle="2613")
        self.assertIn("do200b_crc32", parsed["_meta"])
        self.assertIn("ZBAA", parsed["runways"])
        self.assertIn("BG", parsed["ndbs"])
        self.assertEqual(len(parsed["airspaces"]), 1)

        # AIRAC Dual-Cycle ACTIVE / STAGED atomic cutover with CRC32
        mgr = AIRACDualCycleManager()
        mgr.stage_cycle(cycle_id="2613", effective_utc="2026-12-03T00:01:00Z", dataset={"cycle": "2613"})
        mgr.stage_cycle(cycle_id="2614", effective_utc="2026-12-31T00:01:00Z", dataset={"cycle": "2614"})
        self.assertFalse(mgr.cutover_if_effective("2026-12-30T23:59:00Z")["cutover"])
        sw = mgr.cutover_if_effective("2026-12-31T00:01:00Z")
        self.assertTrue(sw["cutover"])
        self.assertEqual(sw["active_cycle"], "2614")

        # Company Route & Great-Circle Corridor Pruning
        cr = match_company_route("ZBAA", "ZSSS")
        self.assertIsNotNone(cr)
        self.assertEqual(cr["coroute_id"], "ZBAAZSSS01")
        pruned = prune_waypoints_to_corridor(
            {"NEAR": {"lat": 36.0, "lon": 118.0}, "FAR_EUROPE": {"lat": 51.0, "lon": 0.0}},
            40.08, 116.58, 31.20, 121.34, corridor_half_width_nm=300.0,
        )
        self.assertIn("NEAR", pruned)
        self.assertNotIn("FAR_EUROPE", pruned)

        # ICAO NOTAM Item D Composite Time Window Parser
        wed_10z = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)  # Wednesday 10:00Z
        sat_10z = datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)    # Saturday 10:00Z
        self.assertTrue(parse_icao_item_d_schedule("MON-FRI 0800-1200", wed_10z)["active_at_reference"])
        self.assertFalse(parse_icao_item_d_schedule("MON-FRI 0800-1200", sat_10z)["active_at_reference"])
        self.assertFalse(parse_icao_item_d_schedule("MON WED FRI 0100-0500", wed_10z)["active_at_reference"])
        self.assertFalse(parse_icao_item_d_schedule("DAILY 0000-2359 EXC HOL", wed_10z, is_holiday=True)["active_at_reference"])

        # AFTN/AMHS State Machine
        bus = AviationMessageBus()
        events = []
        bus.subscribe("aftn.receipt.ctot", lambda t, p: events.append((t, p)))
        f = bus.aftn.file_fpl(flight_no="AFL102", dep_icao="ZBAA", dest_icao="ZSSS", eobt_utc="0800", fpl_text="(FPL-AFL102)")
        bus.aftn.apply_receipt(f["filing_id"], "ACK", detail="IFPS/ATMB ACCEPTED")
        f_ctot = bus.aftn.apply_receipt(f["filing_id"], "CTOT", ctot_utc="0825Z", detail="ZSHA-E2 SLOT")
        self.assertEqual(f_ctot["state"], "CTOT_ASSIGNED")
        self.assertEqual(f_ctot["ctot_utc"], "0825Z")
        self.assertEqual(len(events), 1)

    # ---------------- Module 4 ----------------
    def test_m4_opsspecs_5level_floor_cms_part_p_and_efb_api(self) -> None:
        ops = OpsSpecsEngine()
        # Attempt to relax final_reserve_min below statutory 30 min -> floor protects it!
        ops.set_override(level="AIRLINE", key="AIR-CN", rules={"final_reserve_min": 15, "contingency_min_pct": 0.07})
        res = ops.resolve(airline_id="AIR-CN", aircraft_code="B737-800", airport_icao="ZULS")
        self.assertEqual(res["rules"]["final_reserve_min"], 30)
        self.assertEqual(res["rules"]["contingency_min_pct"], 0.07)
        self.assertTrue(res["rules"]["high_plateau_required"])
        self.assertEqual(len(res["ruleset_sha256"]), 16)

        # CMS Part P FDTL auto-calculation
        cms = CMSCrewAdapter()
        cms.register_crew_roster("AFL999", {
            "flight_no": "AFL999", "sectors_planned": 4, "report_hour_local": 3,
            "prior_rest_hr": 9.0, "tz_crossed_hr": 0.0, "flight_hours_28d": 98.0,
            "flight_hours_365d": 700.0, "takeoffs_landings_90d": 2,
        })
        ev = evaluate_part_p_fdtl(roster=cms.fetch_flight_crew("AFL999"), planned_block_hr=4.0)
        self.assertFalse(ev["compliant"])
        self.assertTrue(ev["in_wocl"])
        self.assertGreaterEqual(len(ev["violations"]), 3)

        # EFB bidirectional sync + OpsSpecs API
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["AEROFLOW_DB_PATH"] = str(Path(tmp) / "v6.db")
            os.environ["AEROFLOW_ALLOW_LIVE_FETCH"] = "false"
            try:
                app = create_app()
                wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
                st_ex, _, b_ex = asgi_request(app, "POST", "/api/execute", body={"workflow": wf})
                self.assertEqual(st_ex, 200)
                ex = json.loads(b_ex)
                st_sv, _, b_sv = asgi_request(app, "POST", "/api/releases", body={
                    "workflow": wf, "ofp_release": ex["results"]["ofp"]["ui"],
                    "audit_hash": ex["telemetry"]["audit_hash"], "reference_utc": ex["reference_utc"],
                })
                self.assertEqual(st_sv, 200)
                rid = json.loads(b_sv)["release"]["release_id"]

                st_sign, _, b_sign = asgi_request(
                    app, "POST", f"/api/releases/{rid}/signoff",
                    body={
                        "role": "DISPATCHER",
                        "signer_name": "Disp V6",
                        "license_no": "CAAC-D-600",
                        "expected_audit_hash": ex["telemetry"]["audit_hash"],
                    },
                )
                self.assertEqual(st_sign, 200, b_sign)

                st_efb, _, b_efb = asgi_request(app, "POST", "/api/occ/efb/dispatch-package", body={"release_id": rid})
                self.assertEqual(st_efb, 200)
                self.assertEqual(json.loads(b_efb)["efb_package"]["status"], "SENT_TO_EFB")

                st_ack, _, b_ack = asgi_request(app, "POST", "/api/occ/efb/pilot-ack", body={"release_id": rid, "measured_fob_kg": 7650})
                self.assertEqual(st_ack, 200)
                self.assertEqual(json.loads(b_ack)["pilot_ack"]["measured_fob_kg"], 7650.0)
            finally:
                os.environ.pop("AEROFLOW_DB_PATH", None)

    # ---------------- Module 5 & 6 ----------------
    def test_m5_m6_encrypted_pki_cms_rfc3161_rls_worker_worm_and_do200b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1. Encrypted PKI private keys at rest (NOT plaintext BEGIN PRIVATE KEY!)
            pki = PKIManager(tdir / "pki")
            root_pem = (tdir / "pki" / "root_ca.ed25519.pem").read_text(encoding="utf-8")
            self.assertIn("BEGIN ENCRYPTED PRIVATE KEY", root_pem)

            # 2. Forged raw DER blob without CMS SignedData & TIME_STAMPING EKU is REJECTED
            payload = {"audit_hash": "abc123"}
            sig_info = pki.sign_envelope(signer_key_id="disp01", role="DISPATCHER", payload=payload)
            fake_der = bytes([0x30, 0x30, 0x30, 0x03, 0x02, 0x01, 0x00]) + b"\x00" * 55
            res_forged = pki.verify_rfc3161_token(payload, sig_info.signature_ed25519_b64, base64.b64encode(fake_der).decode("ascii"))
            self.assertFalse(res_forged["valid"])

            # 3. Strict tenant RLS checkout rejects empty tenant
            sb = StorageBackend(tdir / "rls.db")
            with self.assertRaises(PermissionError):
                sb.connect_tenant("")
            c = sb.connect_tenant("AIR-01")
            c.close()

            # 4. Decoupled DispatchJobQueue runs job and streams completion
            q = DispatchJobQueue(max_workers=2)
            jid, evq, _cev, sentinel = q.submit(lambda emit, _c: (emit({"event": "progress", "pct": 50}), {"ok": True})[1])
            seen = []
            while True:
                item = evq.get(timeout=5.0)
                if item is sentinel:
                    break
                seen.append(item["event"])
            self.assertIn("final", seen)
            self.assertEqual(q.get_job_status(jid)["status"], "COMPLETED")

            # 5. CCAR-121.695 WORM Compliance Vault seals immutably and rejects duplicate seal
            worm = WORMComplianceArchive(tdir / "worm")
            sealed = worm.seal_release({"release_id": "REL-V6-001", "flight_no": "AFL102", "decision": "GO"})
            self.assertTrue(sealed["ok"])
            self.assertTrue(worm.verify_release("REL-V6-001")["verified"])
            with self.assertRaises(FileExistsError):
                worm.seal_release({"release_id": "REL-V6-001", "flight_no": "AFL102", "decision": "NO-GO"})

            # 6. RTCA DO-200B CRC32 data chain integrity catches single-byte corruption
            mf = DataChainManifest()
            ds = {"airac": "2613", "waypoints": ["RENOB", "BOBAK"]}
            reg = mf.register_dataset("navdata", ds, version="2613")
            self.assertEqual(len(reg["crc32"]), 8)
            self.assertEqual(reg["crc32"], compute_crc32_hex(json.dumps(ds, sort_keys=True, separators=(",", ":")).encode("utf-8")))
            self.assertTrue(mf.verify("navdata", ds)["verified"])
            with self.assertRaises(DataIntegrityError):
                mf.verify("navdata", {"airac": "2613", "waypoints": ["RENOB", "TAMPERED"]})


if __name__ == "__main__":
    unittest.main()

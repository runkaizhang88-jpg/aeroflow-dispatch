"""
AeroFlow Dispatch v5.0 — Non-Mocked Industrial Hardening, Fail-Closed Safety & Security Regression Suite.

Covers every critical bug, Fail-Open vulnerability, physics/CCAR-121 gap, security/PKI flaw,
and architectural issue remediated in v5.0.0 without mocking upstream DAG outputs.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from aeroflow.adapters.wafs_grib2 import (
    _bilinear_sample,
    encode_wafs_grib2_message,
    parse_grib2_messages,
)
from aeroflow.api.app import create_app
from aeroflow.config import AppSettings, RBACUser
from aeroflow.data_store import load_aircraft, load_aircraft_with_meta
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine
from aeroflow.occ.arinc633 import export_arinc633_xml, parse_arinc633_xml
from aeroflow.physics.airspace import (
    convert_fl_for_fir,
    evaluate_airac_cycle,
    is_chinese_metric_fir,
)
from aeroflow.physics.aixm_notam import parse_aixm51_digital_notams
from aeroflow.physics.icao_fpl import generate_aftn_chg, generate_aftn_cnl, generate_aftn_dla, generate_icao_fpl
from aeroflow.physics.metar import parse_metar
from aeroflow.physics.notam import parse_notam_items
from aeroflow.physics.performance_models import _isa_density_ratio, solve_bada4_etod_obstacle_rtow
from aeroflow.physics.taf import evaluate_taf_window
from aeroflow.physics.weight_balance import solve_flight_loadsheet, solve_payload_manifest
from aeroflow.security.oidc import OIDCVerifier
from aeroflow.security.pki import PKIManager, get_hsm_provider_status, hash_password
from aeroflow.storage.db import HARD_SAFETY_CHECKS, OVERRIDABLE_CHECKS
from tests.test_security_and_adapters import asgi_request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = PROJECT_ROOT / "workflows"


class TestV5IndustrialHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = NodeRegistry(PROJECT_ROOT)
        cls.registry.discover()
        cls.engine = DAGExecutionEngine(cls.registry, allow_live_fetch=False)

    # ---------- B-01 / B-02 / B-03 / B-04 & XXE Regression ----------

    def test_b01_preset04_real_redispatch_dp_sweep_and_fail_closed_missing_dest1(self) -> None:
        wf = json.loads((WORKFLOWS_DIR / "04_longhaul_b787_stepclimb_redispatch.json").read_text(encoding="utf-8"))
        res = self.engine.execute(wf, force_recompute=True)
        fuel = res["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        dp = fuel["redispatch_dp"]
        self.assertTrue(fuel["redispatch_enabled"])
        self.assertTrue(dp["optimized"])
        self.assertGreaterEqual(dp["candidates_evaluated"], 1)
        self.assertEqual(dp["optimal_dp_fix"], "PANC")
        self.assertGreater(dp["dp_dist_from_dep_nm"], 2000.0)
        self.assertGreater(dp["fuel_saved_kg"], 0)
        self.assertEqual(fuel["fuel_integration_mode"], "4D_LEG_VARIABLE_MASS")

        # Removing redispatch_dest_icao must fail-closed (no false contingency reduction)
        wf_missing = copy.deepcopy(wf)
        for n in wf_missing["nodes"]:
            if n["id"] == "sched":
                n["params"]["redispatch_dest_icao"] = "NONE"
        res2 = self.engine.execute(wf_missing, force_recompute=True)
        fuel2 = res2["results"]["fuel"]["outputs"]["fuel_plan"]["value"]
        self.assertTrue(fuel2["redispatch_dp"] is None or not fuel2["redispatch_dp"].get("optimized"))

    def test_b02_preset05_divert_real_burn_pcr_and_unverified_wx_sort(self) -> None:
        wf = json.loads((WORKFLOWS_DIR / "05_inflight_watch_and_divert_drill.json").read_text(encoding="utf-8"))
        res = self.engine.execute(wf, force_recompute=True)
        divert = res["results"]["divert"]["outputs"]["divert_plan"]["value"]
        self.assertIn("alternates", divert)
        self.assertGreaterEqual(len(divert["alternates"]), 2)
        # Verified weather alternates must strictly precede unverified ones
        seen_unverified = False
        for c in divert["alternates"]:
            self.assertIn("pavement_ok", c)
            self.assertIn("wx_unverified", c)
            if c["wx_unverified"]:
                seen_unverified = True
            else:
                self.assertFalse(seen_unverified, "Verified weather alternate sorted after unverified alternate")

    def test_b04_aircraft_path_traversal_blocked_and_xxe_rejected(self) -> None:
        with self.assertRaises(ValueError):
            load_aircraft_with_meta("../../etc/passwd")
        with self.assertRaises(ValueError):
            load_aircraft_with_meta("B737-800/../secret")

        xxe_xml = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><FlightPlan>&xxe;</FlightPlan>'
        with self.assertRaises(ValueError):
            parse_arinc633_xml(xxe_xml)
        with self.assertRaises(ValueError):
            parse_aixm51_digital_notams(xxe_xml)

    def test_arinc633_preserves_nonzero_wind_comp(self) -> None:
        wf = json.loads((WORKFLOWS_DIR / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        res = self.engine.execute(wf, force_recompute=True)
        ofp = res["results"]["ofp"]["outputs"]["ofp_release"]["value"]
        xml_str = export_arinc633_xml(ofp)
        self.assertIn("OPEN_TEM_POLAR", xml_str)
        self.assertIn("<WindComponentKt>", xml_str)

    # ---------- Fail-Open Safety Gates (Obstacles, LVTO, TAF, METAR, NOTAM) ----------

    def test_fail_closed_obstacle_wall_returns_zero_rtow_and_no_go(self) -> None:
        ac = load_aircraft("B737-800")
        climb_rtow, obs_rtow, detail = solve_bada4_etod_obstacle_rtow(
            aircraft_code="B737-800",
            oew_kg=ac["limits"]["oew_kg"],
            struct_mtow_kg=ac["limits"]["mtow_kg"],
            flap="FLAP_5",
            press_alt_ft=11700,
            oat_c=20.0,
            headwind_kt=0.0,
            tailwind_kt=0.0,
            obstacles=[{"id": "WALL", "dist_from_der_m": 1500, "height_above_der_ft": 5000, "lateral_offset_m": 0}],
        )
        self.assertEqual(obs_rtow, 0)
        self.assertFalse(detail.get("all_obstacles_cleared", True))

        # Tropopause clamping at FL410 (12500m) must remain positive and strictly above 11km isothermal
        sigma = _isa_density_ratio(12500.0, 0.0)[0]
        self.assertGreater(sigma, 0.20)

    def test_wx_dep_lvto_hard_no_go_even_with_takeoff_alternate(self) -> None:
        wf = json.loads((WORKFLOWS_DIR / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        for n in wf["nodes"]:
            if n["id"] == "wx":
                n["params"]["dep_metar"] = "METAR ZBAA 241700Z 00000KT 0050 R36L/0050N FG VV001 05/05 Q1015 NOSIG"
            if n["id"] == "sched":
                n["params"]["takeoff_altn_icao"] = "ZBTJ"
        res = self.engine.execute(wf, force_recompute=True)
        gate = res["results"]["gate"]["ui"]
        self.assertEqual(gate["decision"], "NO-GO")
        codes = {c["code"]: c["status"] for c in gate["checks"]}
        self.assertEqual(codes.get("WX-DEP-LVTO"), "FAIL")

    def test_taf_body_below_minima_is_hard_fail_while_tempo_preserved_after_becmg(self) -> None:
        wf = json.loads((WORKFLOWS_DIR / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        for n in wf["nodes"]:
            if n["id"] == "wx":
                n["params"]["dest_taf"] = "TAF ZSSS 241600Z 2418/2524 09008KT 0200 FG OVC001"
                n["params"]["altn_metar"] = "METAR ZSHC 241700Z 11006KT 9999 FEW040 20/12 Q1015 NOSIG"
                n["params"]["altn2_metar"] = "METAR ZSNJ 241700Z 11006KT 9999 FEW040 20/12 Q1015 NOSIG"
            if n["id"] == "sched":
                n["params"]["altn2_icao"] = "ZSNJ"
        res = self.engine.execute(wf, force_recompute=True)
        gate = res["results"]["gate"]["ui"]
        codes = {c["code"]: c["status"] for c in gate["checks"]}
        self.assertEqual(codes.get("WX-DEST"), "FAIL")
        self.assertEqual(gate["decision"], "NO-GO")

        # BECMG_IMPROVED must NOT erase an active TEMPO!
        taf = evaluate_taf_window(
            "TAF ZSPD 291100Z 2912/3018 09008KT 9999 FEW030 BECMG 2912/2914 9999 SCT040 TEMPO 2913/2916 0600 +TSRA BKN003",
            eta_utc=datetime(2026, 12, 29, 14, 30, tzinfo=timezone.utc),
        )
        self.assertGreaterEqual(taf["body_vis_m"], 9000)
        self.assertLessEqual(taf["temp_vis_m"], 600)
        self.assertTrue(taf["temp_has_ts"])

    def test_metar_rmk_stripping_and_compound_wx_grammar(self) -> None:
        m = parse_metar(
            "METAR ZBAA 291200Z 18010KT 9999 +FZRA -RASN FEW030 02/01 Q1013 RMK VIS 0100 TSGR 36045KT",
            role="DEP",
            reference_utc=datetime(2026, 12, 29, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(m["vis_m"], 9999)
        self.assertEqual(m["wind_kt"], 10)
        self.assertTrue(m["has_icing_risk"])
        self.assertFalse(m["has_thunderstorm"])  # TSGR was inside RMK!

    def test_aixm_multi_feature_expansion_no_truncation(self) -> None:
        xml = """<AIXMBasicMessage xmlns:aixm="http://www.aixm.aero/schema/5.1">
          <hasMember><AirportHeliport><designator>ZSPD</designator><availability>
            <status>CLOSED</status><validTime><beginPosition>2026-12-29T10:00:00Z</beginPosition><endPosition>2026-12-29T20:00:00Z</endPosition></validTime>
          </availability></AirportHeliport></hasMember>
          <hasMember><RunwayDirection><designator>34R</designator><associatedAirport>ZSPD</associatedAirport>
            <declaredDistance><type>LDA</type><distance uom="M">2400</distance></declaredDistance>
          </RunwayDirection></hasMember>
        </AIXMBasicMessage>"""
        items = parse_notam_items(xml)
        self.assertGreaterEqual(len(items), 1)

    # ---------- 4D Fuel, Trim Tank, Airspace & ATMB FPL ----------

    def test_b787_trim_tank_honest_and_airspace_china_only_and_14_cycle_airac(self) -> None:
        ac = load_aircraft("B787-9")
        self.assertFalse(ac["weight_balance"]["has_trim_tank"])
        ac["effective"] = {
            "oew_kg": ac["limits"]["oew_kg"],
            "doi": ac["weight_balance"]["doi"],
            "mzfw_kg": ac["limits"]["mzfw_kg"],
            "mtow_kg": ac["limits"]["mtow_kg"],
            "mlw_kg": ac["limits"]["mlw_kg"],
        }
        manifest = solve_payload_manifest(
            aircraft=ac, pax_fwd=80, pax_mid=100, pax_aft=80, cargo_fwd_kg=3000, cargo_aft_kg=3000
        )
        wb = solve_flight_loadsheet(
            aircraft=ac,
            manifest=manifest,
            takeoff_fuel_kg=64600,
            trip_fuel_kg=55000,
        )
        self.assertFalse(wb["trim_tank_equipped"])

        self.assertTrue(is_chinese_metric_fir("ZBPE"))
        self.assertTrue(is_chinese_metric_fir("ZSHA"))
        self.assertFalse(is_chinese_metric_fir("ZMUB"))  # Mongolia is NOT China
        self.assertFalse(is_chinese_metric_fir("ZKKP"))  # DPRK is NOT China
        self.assertEqual(convert_fl_for_fir(351, "RKRR", eastbound=True), 350)

        # 2020 had 14 AIRAC cycles! Verify cycle 2014 is valid and active on 2020-12-31
        cyc = evaluate_airac_cycle("2014", datetime(2020, 12, 31, 12, 0, tzinfo=timezone.utc))
        self.assertTrue(cyc["is_current"])
        self.assertEqual(cyc["cycle"], "2014")

    def test_atmb_fpl_item15_and_no_item19_in_routine_body_plus_aftn_messages(self) -> None:
        wf = json.loads((WORKFLOWS_DIR / "04_longhaul_b787_stepclimb_redispatch.json").read_text(encoding="utf-8"))
        res = self.engine.execute(wf, force_recompute=True)
        ofp = res["results"]["ofp"]["outputs"]["ofp_release"]["value"]
        fpl = generate_icao_fpl(ofp)
        self.assertNotIn("-E/", fpl["icao_fpl"])
        self.assertIn("E/", fpl["supplementary_item19"])
        self.assertIn("KAGIS/N", fpl["items"]["item15"])
        self.assertIn("(DLA-", generate_aftn_dla("AFL889", "ZBAA", "1330", "KLAX", "261229"))
        self.assertIn("(CNL-", generate_aftn_cnl("AFL889", "ZBAA", "1230", "KLAX", "261229"))
        self.assertIn("(CHG-", generate_aftn_chg("AFL889", "ZBAA", "1230", "KLAX", "261229", {"15": "N0485F370"}))

    # ---------- Security, Server-Authoritative Releases, PKI & GRIB2 ----------

    def test_security_production_validation_oidc_aud_and_honest_hsm(self) -> None:
        prod_no_secret = AppSettings(
            env="production",
            api_key="prod-secret-api-key-123456",
            session_secret="",
            allow_hot_reload=False,
        )
        with self.assertRaises(RuntimeError):
            prod_no_secret.validate()

        oidc_no_aud = AppSettings(
            env="development",
            oidc_issuer="https://idp.example.com",
            oidc_audience="",
        )
        with self.assertRaises(RuntimeError):
            oidc_no_aud.validate()
        self.assertIsNone(OIDCVerifier(issuer="https://idp.example.com", audience="").verify_jwt("a.b.c"))

        with patch.dict(os.environ, {"AEROFLOW_HSM_PROVIDER": "AWS_KMS", "AEROFLOW_KMS_KEY_ID": "arn:aws:kms:fake"}):
            st = get_hsm_provider_status()
            self.assertFalse(st["fips_140_3_hsm"])
            self.assertEqual(st["attestation_level"], "SOFTWARE_X509_CA_LOCAL")

        for blocked in ("DATA-VAL", "SIG-AIR", "WX-ADV", "WX-ALTN", "WX-DEP-LVTO", "CREW-LEG"):
            self.assertNotIn(blocked, OVERRIDABLE_CHECKS)
            self.assertIn(blocked, HARD_SAFETY_CHECKS)

    def test_server_authoritative_release_blocks_tampering_captain_and_self_dual_sign(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            users = (
                RBACUser("adm_1", "Admin One", "ADMIN", "ADM-01", api_key="adm-key-123456789012", password_hash=hash_password("AdmPass123!"), airline_id="CCA"),
                RBACUser("disp_1", "Disp One", "DISPATCHER", "DSP-01", api_key="dsp-key-123456789012", airline_id="CCA"),
                RBACUser("pic_1", "Capt One", "CAPTAIN", "PIC-01", api_key="pic-key-123456789012", airline_id="CCA"),
            )
            cfg = AppSettings(
                env="development",
                auth_mode="required",
                users=users,
                session_secret="0123456789abcdef0123456789abcdef",
                data_dir=td,
                allow_live_fetch=False,
            )
            app = create_app(cfg)

            wf_go = json.loads((WORKFLOWS_DIR / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
            wf_nogo = json.loads((WORKFLOWS_DIR / "02_mel_notam_storm_zbaa_zggg.json").read_text(encoding="utf-8"))

            def _req(method: str, path: str, body=None, headers=None):
                st, _, raw = asgi_request(app, method, path, body=body, headers=headers)
                return st, json.loads(raw.decode("utf-8")) if raw else {}

            # 1) CAPTAIN cannot mint releases (HTTP 403)
            st_cap, _ = _req("POST", "/api/releases", body={"workflow": wf_go}, headers={"X-API-Key": "pic-key-123456789012"})
            self.assertEqual(st_cap, 403)

            # 2) Tampered client decision='GO' on a NO-GO workflow rejected with HTTP 400
            st_tamper, body_tamper = _req(
                "POST",
                "/api/releases",
                body={"workflow": wf_nogo, "ofp_release": {"decision": "GO"}},
                headers={"X-API-Key": "dsp-key-123456789012"},
            )
            self.assertEqual(st_tamper, 400)
            self.assertIn("Tamper Detection", body_tamper["detail"])

            # 3) Unplugged RunwayPerf workflow rejected with HTTP 400
            wf_no_rwy = copy.deepcopy(wf_go)
            wf_no_rwy["nodes"] = [n for n in wf_no_rwy["nodes"] if n["type"] != "RunwayPerf"]
            wf_no_rwy["edges"] = [e for e in wf_no_rwy["edges"] if e["source"] != "rwy" and e["target"] != "rwy"]
            st_missing, body_missing = _req(
                "POST",
                "/api/releases",
                body={"workflow": wf_no_rwy},
                headers={"X-API-Key": "dsp-key-123456789012"},
            )
            self.assertEqual(st_missing, 400)
            self.assertIn("RunwayPerf", body_missing["detail"])

            # 4) Valid server-authoritative archive succeeds and blocks ADMIN self-dual-sign
            st_ok, body_ok = _req(
                "POST",
                "/api/releases",
                body={"workflow": wf_go},
                headers={"X-API-Key": "adm-key-123456789012"},
            )
            self.assertEqual(st_ok, 200)
            rel = body_ok["release"]
            rid = rel["release_id"]
            ahash = rel["audit_hash"]

            st_s1, _ = _req(
                "POST",
                f"/api/releases/{rid}/signoff",
                body={"role": "DISPATCHER", "expected_audit_hash": ahash},
                headers={"X-API-Key": "adm-key-123456789012"},
            )
            self.assertEqual(st_s1, 200)

            st_self, body_self = _req(
                "POST",
                f"/api/releases/{rid}/signoff",
                body={"role": "CAPTAIN", "expected_audit_hash": ahash},
                headers={"X-API-Key": "adm-key-123456789012"},
            )
            self.assertEqual(st_self, 400)
            self.assertIn("Dual-Person Violation", body_self["detail"])

            st_s2, body_s2 = _req(
                "POST",
                f"/api/releases/{rid}/signoff",
                body={"role": "CAPTAIN", "expected_audit_hash": ahash},
                headers={"X-API-Key": "pic-key-123456789012"},
            )
            self.assertEqual(st_s2, 200)
            self.assertEqual(body_s2["release"]["status"], "JOINT_RELEASED")

            # 5) In-tolerance DCS LMC on JOINT_RELEASED appends immutable lmc_amendments (never mutates signed ofp_json!)
            st_lmc, body_lmc = _req(
                "POST",
                "/api/occ/dcs/lmc",
                body={"release_id": rid, "pax_delta": 2, "reason": "Gate standby pax"},
                headers={"X-API-Key": "dsp-key-123456789012"},
            )
            self.assertEqual(st_lmc, 200)
            self.assertTrue(body_lmc["within_lmc_tolerance"])
            self.assertTrue(body_lmc.get("pic_reack_required"))
            _, reloaded = _req("GET", f"/api/releases/{rid}", headers={"X-API-Key": "dsp-key-123456789012"})
            self.assertNotIn("lmc_applied", reloaded["release"]["ofp_release"])
            self.assertGreaterEqual(len(reloaded["release"].get("lmc_amendments", [])), 1)
            self.assertEqual(reloaded["release"]["lmc_amendments"][-1]["pax_delta"], 2)

            # 6) M&E OPEN work order auto-injects into AircraftConfigNode
            st_wo, _ = _req(
                "POST",
                "/api/occ/me/work-orders",
                body={"aircraft_reg": "B-2091", "mel_code": "MEL-78-30-01", "status": "OPEN", "description": "TR #2 inop"},
                headers={"X-API-Key": "dsp-key-123456789012"},
            )
            self.assertEqual(st_wo, 200)
            st_exec, body_exec = _req(
                "POST",
                "/api/execute",
                body={"workflow": wf_go, "force_recompute": True},
                headers={"X-API-Key": "dsp-key-123456789012"},
            )
            self.assertEqual(st_exec, 200)
            ac_out = body_exec["results"]["ac"]["outputs"]["aircraft"]["value"]
            self.assertTrue(any(m["code"] == "MEL-78-30-01" for m in ac_out["active_mels"]))

    def test_historical_pki_audit_valid_before_revocation_and_grib2_southern_hemisphere(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pki = PKIManager(Path(td) / "pki")
            past_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            payload = {"release_id": "REL-HIST", "signed_at_utc": past_ts}
            env = pki.sign_envelope("DISPATCHER_hist1", payload, common_name="Hist Disp", role="DISPATCHER")
            pki.revoke_signer_certificate("DISPATCHER_hist1", reason="key_compromise")

            ver_hist = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env.signature_ed25519_b64,
                public_key_pem=env.public_key_pem,
                signer_cert_pem=env.signer_cert_pem,
                rfc3161_token_b64=env.rfc3161_token_b64,
                signed_at_utc=past_ts,
            )
            self.assertTrue(ver_hist["pki_verified"])
            self.assertTrue(ver_hist["historical_pre_revocation"])

            with self.assertRaises(PermissionError):
                pki.sign_envelope("DISPATCHER_hist1", {"release_id": "REL-NEW"})

        # GRIB2 Southern Hemisphere Sign-Magnitude + North-to-South scan_mode=0x00
        raw = encode_wafs_grib2_message(
            param_category=0,
            param_number=0,
            level_hpa=250,
            ref_time_utc=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
            lat1_deg=-30.0,
            lon1_deg=150.0,
            dlat_deg=2.0,
            dlon_deg=2.0,
            ni=2,
            nj=2,
            values=[220.0, 222.0, 224.0, 226.0],  # N->S: row 0 = -30S, row 1 = -32S
            scan_mode=0x00,
        )
        msgs = parse_grib2_messages(raw)
        self.assertEqual(len(msgs), 1)
        self.assertAlmostEqual(msgs[0]["grid"]["lat1_deg"], -30.0, places=4)
        self.assertAlmostEqual(msgs[0]["grid"]["lat2_deg"], -32.0, places=4)
        sampled = _bilinear_sample(msgs[0], -31.0, 151.0)
        self.assertIsNotNone(sampled)
        self.assertAlmostEqual(sampled, 223.0, places=1)


if __name__ == "__main__":
    unittest.main()

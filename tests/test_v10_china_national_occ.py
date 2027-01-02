"""
AeroFlow Dispatch v10.0.0 — China National Unified OCC Comprehensive E2E Test Suite.

Covers all 5 national-scale engineering pillars:
1. 282 airports (257 China civil, 19 high-plateau, 15 general-plateau), 10 CAAC FIRs & 10-aircraft fleet
2. China Metric RVSM (S0890-S1250), Metric<->Imperial border transfer points, CCAR-121.329 OXY-ESC & Preset 05 (ZUUU->ZULS A330-343)
3. Bilingual Chinese/English CAAC NOTAM parser (runway closure, military restricted zone, alternate unavailable, manual hold)
4. Native Chinese National Cryptography (GB/T 32905 SM3, GB/T 32907 SM4-AEAD, GB/T 32918 SM2) & Dual-Crypto PKI + MLPS 2.0 Level 3
5. Xinchuang DB dialects (openGauss/KingbaseES/DM8), Migration 009 & tenant isolation (dispatcher_seats, occ_protocol_events)
6. China OCC External Protocol Bus (TravelSky DCS LDM/CPM/LMC, CAAC ATMB FPL/SAM/SRM/CTOT, ACARS/ADS-B/BeiDou RDSS)
7. DistributedComputePool concurrent fleet blast-radius batch recompute
8. Two-tier CAAC_INSPECTOR / GROUP_AUDITOR read-only regulatory oversight & 5-layer audit verification API
"""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

from aeroflow import __version__
from aeroflow.api.app import create_app
from aeroflow.api.security import RBACUser
from aeroflow.config import AppSettings
from aeroflow.data_store import (
    list_aircraft_codes,
    load_airports,
    verify_runtime_data_chain,
)
from aeroflow.engine.distributed_worker import DistributedComputePool
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine
from aeroflow.occ.china_bus import (
    build_atmb_message,
    evaluate_ctot_impact,
    parse_atmb_message,
    parse_dcs_lmc,
    parse_flight_watch_message,
    parse_sita_cpm,
    parse_sita_ldm,
)
from aeroflow.physics.china_airspace import (
    classify_point_fir,
    detect_metric_imperial_transitions,
    load_china_firs,
    resolve_china_metric_rvsm,
)
from aeroflow.physics.notam import parse_single_notam
from aeroflow.security.gm_crypto import (
    run_gm_self_test,
    sm2_generate_keypair,
    sm2_sign,
    sm2_verify,
    sm3_hex,
    sm4_decrypt_aead,
    sm4_decrypt_block,
    sm4_encrypt_aead,
    sm4_encrypt_block,
)
from aeroflow.security.mlps3 import evaluate_mlps3_compliance
from aeroflow.security.pki import PKIManager
from aeroflow.storage.backend import (
    detect_database_dialect,
    is_pg_wire_compatible,
    translate_sql_for_dm8,
)
from aeroflow.storage.db import DispatchStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PINNED_REF_UTC = "2026-12-24T17:30:00Z"


class _ASGIClient:
    """Zero-dependency synchronous ASGI test client."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> tuple[int, Any]:
        body = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
        raw_headers = [(b"content-type", b"application/json")] if json_body is not None else []
        for k, v in (headers or {}).items():
            raw_headers.append((k.lower().encode("utf-8"), v.encode("utf-8")))
        qs = b""
        clean_path = path
        if "?" in path:
            clean_path, q = path.split("?", 1)
            qs = q.encode("utf-8")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "path": clean_path,
            "raw_path": clean_path.encode("utf-8"),
            "query_string": qs,
            "headers": raw_headers,
            "scheme": "http",
            "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 12345),
        }
        sent = False

        async def receive() -> Dict[str, Any]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        status = 500
        chunks: list[bytes] = []

        async def send(msg: Dict[str, Any]) -> None:
            nonlocal status
            if msg["type"] == "http.response.start":
                status = int(msg["status"])
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        text = b"".join(chunks).decode("utf-8", errors="replace")
        try:
            return status, json.loads(text)
        except Exception:
            return status, text


class TestV10ChinaNationalOCC(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = NodeRegistry(PROJECT_ROOT)
        cls.registry.discover()
        cls.engine = DAGExecutionEngine(cls.registry)

    # 1. National 282 airports, 10 CAAC FIRs, 10-aircraft fleet & DO-200B 14-dataset integrity
    def test_01_national_airports_10_firs_10_fleet_and_do200b_14_datasets(self) -> None:
        self.assertEqual(__version__, "10.0.0")
        apts = load_airports()
        self.assertGreaterEqual(len(apts), 280)
        cn_apts = [a for a in apts.values() if a.get("country") == "CN"]
        hp_apts = [a for a in cn_apts if a.get("plateau_class") == "HIGH_PLATEAU"]
        self.assertGreaterEqual(len(cn_apts), 250)
        self.assertGreaterEqual(len(hp_apts), 18)
        # Verify ZGDY elevation typo fix (212m / 696ft, NOT high plateau)
        self.assertLess(apts["ZGDY"]["elev_ft"], 1000)
        self.assertEqual(apts["ZGDY"]["plateau_class"], "STANDARD")
        # Verify key high-plateau airports present
        for code in ("ZULS", "ZUDC", "ZUBD", "ZUAL", "ZUNZ", "ZURK", "ZUTF", "ZBAD"):
            self.assertIn(code, apts)

        firs = load_china_firs()
        self.assertEqual(len(firs["firs"]), 10)
        self.assertEqual(classify_point_fir(40.08, 116.60)["fir"], "ZBPE")
        self.assertEqual(classify_point_fir(29.30, 90.91)["fir"], "ZUUU")

        fleet = list_aircraft_codes()
        self.assertEqual(len(fleet), 10)
        for code in ("B737-800", "A320-214", "C919-STD", "B787-9", "C909-700", "A320-251N", "A321-251NX", "B737-8M", "A330-343", "A350-941"):
            self.assertIn(code, fleet)

        dqr = verify_runtime_data_chain(fail_closed=True)
        self.assertTrue(dqr["verified"])
        self.assertEqual(dqr["dataset_count"], 14)

    # 2. Metric RVSM, Border Transfer Points, High-Plateau Preset 05 GO & OXY-ESC FAIL on B737-800
    def test_02_metric_rvsm_border_transitions_and_high_plateau_oxygen_escape(self) -> None:
        m_east = resolve_china_metric_rvsm(350, 95.0, in_china_fir=True)
        self.assertEqual(m_east["s_code"], "S1070")
        self.assertEqual(m_east["meters"], 10700)
        m_west = resolve_china_metric_rvsm(340, 270.0, in_china_fir=True)
        self.assertEqual(m_west["s_code"], "S1040")

        trans = detect_metric_imperial_transitions([
            {"ident": "ZGGG", "lat": 23.39, "lon": 113.30},
            {"ident": "VHHH", "lat": 22.31, "lon": 113.91},
        ])
        self.assertGreaterEqual(len(trans), 1)
        self.assertIn(trans[0]["transfer_point"], ("TAMOT", "BEKOL", "SIKOU"))

        # Preset 05: ZUUU -> ZULS on certified A330-343 -> GO with OXY-ESC PASS
        wf5 = json.loads((PROJECT_ROOT / "workflows" / "05_china_high_plateau_a330_zuuu_zuls.json").read_text(encoding="utf-8"))
        ex5 = self.engine.execute(wf5, force_recompute=True, reference_utc=PINNED_REF_UTC, allow_live_fetch=False)
        gate5 = ex5["results"]["gate"]["ui"]
        self.assertEqual(gate5["decision"], "GO", f"Preset 05 failed: {[c for c in gate5['checks'] if c['status'] != 'PASS']}")
        oxy_pass = [c for c in gate5["checks"] if c["code"] == "OXY-ESC"]
        self.assertEqual(len(oxy_pass), 1)
        self.assertEqual(oxy_pass[0]["status"], "PASS")
        ofp5 = ex5["results"]["ofp"]["ui"]
        self.assertEqual(ofp5["dest_plateau_class"], "HIGH_PLATEAU")
        self.assertTrue(ofp5["high_plateau_oxygen_escape"]["compliant"])

        # Negative test: Uncertified B737-800 on ZUUU -> ZULS -> NO-GO (OXY-ESC FAIL)
        wf_bad = copy.deepcopy(wf5)
        for n in wf_bad["nodes"]:
            if n["id"] == "ac":
                n["params"]["aircraft_code"] = "B737-800"
            if n["id"] == "manifest":
                n["params"].update({"pax_fwd": 40, "pax_mid": 45, "pax_aft": 40, "cargo_fwd_kg": 800, "cargo_aft_kg": 800})
        ex_bad = self.engine.execute(wf_bad, force_recompute=True, reference_utc=PINNED_REF_UTC, allow_live_fetch=False)
        gate_bad = ex_bad["results"]["gate"]["ui"]
        self.assertEqual(gate_bad["decision"], "NO-GO")
        oxy_fail = [c for c in gate_bad["checks"] if c["code"] == "OXY-ESC"]
        self.assertEqual(oxy_fail[0]["status"], "FAIL")

    # 3. Bilingual Chinese/English CAAC NOTAM Engine
    def test_03_bilingual_chinese_caac_notam_parsing_and_manual_hold(self) -> None:
        n_rwy = parse_single_notam("A1001/26 ZBAA 跑道 18L/36R 施工关闭 B) 2612240000 C) 2612262359")
        self.assertTrue(n_rwy["runway_closed"])
        self.assertIn("18L", n_rwy["closed_runways"])
        self.assertIn("36R", n_rwy["closed_runways"])

        n_ils = parse_single_notam("A1002/26 ZSSS 跑道 36L 盲降不可用 B) 2612240000 C) 2612262359")
        self.assertTrue(n_ils["ils_unserviceable"])
        self.assertFalse(n_ils["runway_closed"])

        n_mil = parse_single_notam("A1003/26 ZBPE 临时限制区 军航活动 FL200-FL380 B) 2612240000 C) 2612262359")
        self.assertTrue(n_mil["airspace_restricted"])

        n_altn = parse_single_notam("A1004/26 ZSHC 因机位饱和暂停接受备降 B) 2612240000 C) 2612262359")
        self.assertTrue(n_altn.get("alternate_unavailable"))

        n_amb = parse_single_notam("A1005/26 ZGGG 特定机型运行限制具体另行通知 B) 2612240000 C) 2612262359")
        self.assertTrue(n_amb["requires_manual_verification"])

    # 4. Native Chinese National Cryptography (GB/T SM2/SM3/SM4) + Dual-Crypto PKI + MLPS3
    def test_04_gm_crypto_official_vectors_dual_pki_and_mlps3(self) -> None:
        # Official GB/T 32905-2016 SM3 vectors
        self.assertEqual(sm3_hex(b"abc"), "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0")
        self.assertEqual(sm3_hex(b"abcd" * 16), "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732")

        # Official GB/T 32907-2016 SM4 vector + AEAD tamper rejection
        k16 = bytes.fromhex("0123456789abcdeffedcba9876543210")
        pt16 = bytes.fromhex("0123456789abcdeffedcba9876543210")
        ct16 = sm4_encrypt_block(k16, pt16)
        self.assertEqual(ct16.hex(), "681edf34d206965e86b3e94f536e4246")
        self.assertEqual(sm4_decrypt_block(k16, ct16), pt16)
        aead = sm4_encrypt_aead(k16, b"AEROFLOW-SM4-VAULT-TEST", aad=b"signer=disp01")
        self.assertEqual(sm4_decrypt_aead(k16, aead, aad=b"signer=disp01"), b"AEROFLOW-SM4-VAULT-TEST")
        with self.assertRaises(ValueError):
            sm4_decrypt_aead(k16, aead, aad=b"signer=tampered")

        # GB/T 32918-2016 SM2 sign/verify/tamper rejection + self-test
        priv_hex, pub_hex = sm2_generate_keypair()
        msg = b"OFP-RELEASE-CCA4401-ZUUU-ZULS"
        sig = sm2_sign(priv_hex, msg)
        self.assertTrue(sm2_verify(pub_hex, msg, sig))
        self.assertFalse(sm2_verify(pub_hex, msg + b"X", sig))
        self.assertTrue(run_gm_self_test()["passed"])

        # Dual-Crypto PKI (Ed25519 + X.509 + CMS RFC 3161 + GM/T SM2/SM3)
        with tempfile.TemporaryDirectory() as td:
            pki = PKIManager(Path(td) / "pki")
            payload = {"release_id": "REL-GM-1", "audit_hash": "a" * 64, "role": "DISPATCHER"}
            env = pki.sign_payload("disp_gm", payload, common_name="Dispatcher GM", role="DISPATCHER", license_no="FD-GM-01")
            self.assertEqual(len(env["sm3_digest"]), 64)
            self.assertEqual(len(env["sm2_signature_hex"]), 128)
            ver = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env["signature_ed25519_b64"],
                public_key_pem=env["public_key_pem"],
                signer_cert_pem=env["signer_cert_pem"],
                rfc3161_token_b64=env["rfc3161_token_b64"],
                sm2_signature_hex=env["sm2_signature_hex"],
                sm2_public_key_hex=env["sm2_public_key_hex"],
                sm3_digest=env["sm3_digest"],
                signer_key_id="disp_gm",
            )
            self.assertTrue(ver["pki_verified"])
            self.assertTrue(ver["sm2_valid"])
            self.assertTrue(ver["sm3_valid"])

            # Tampered SM2 signature rejected!
            bad_sm2 = ("0" if env["sm2_signature_hex"][0] != "0" else "1") + env["sm2_signature_hex"][1:]
            ver_bad = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env["signature_ed25519_b64"],
                public_key_pem=env["public_key_pem"],
                signer_cert_pem=env["signer_cert_pem"],
                rfc3161_token_b64=env["rfc3161_token_b64"],
                sm2_signature_hex=bad_sm2,
                sm2_public_key_hex=env["sm2_public_key_hex"],
                sm3_digest=env["sm3_digest"],
                signer_key_id="disp_gm",
            )
            self.assertFalse(ver_bad["pki_verified"])
            self.assertFalse(ver_bad["sm2_valid"])

            mlps = evaluate_mlps3_compliance(AppSettings(env="development", allow_live_fetch=False, data_dir=td), pki=pki)
            self.assertEqual(mlps["total_count"], 6)
            self.assertTrue(mlps["gm_self_test"]["passed"])

    # 5. Xinchuang DB Dialects (openGauss / KingbaseES / DM8) & Migration 009 Governance/Bus Isolation
    def test_05_xinchuang_db_dialects_and_migration_009_isolation(self) -> None:
        og = detect_database_dialect("opengauss://user:pw@10.0.0.1:5432/aeroflow")
        self.assertEqual(og["dialect"], "opengauss")
        self.assertTrue(og["xinchuang_compatible"])
        self.assertTrue(is_pg_wire_compatible(og["dialect"]))

        kb = detect_database_dialect("kingbase://user:pw@10.0.0.2:54321/aeroflow")
        self.assertEqual(kb["dialect"], "kingbase")
        self.assertTrue(is_pg_wire_compatible(kb["dialect"]))

        dm = detect_database_dialect("dm8://sysdba:pw@10.0.0.3:5236/aeroflow")
        self.assertEqual(dm["dialect"], "dm8")
        self.assertTrue(dm["xinchuang_compatible"])
        self.assertFalse(is_pg_wire_compatible(dm["dialect"]))
        self.assertIn("IDENTITY", translate_sql_for_dm8("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT)").upper())

        with tempfile.TemporaryDirectory() as td:
            st = DispatchStore(Path(td) / "v10.db", pki_dir=Path(td) / "pki")
            self.assertIn("009_v10_china_occ_governance_bus_and_partitioning", st.schema_versions())
            tenants = st.list_airline_tenants()
            self.assertTrue({"CCA", "CES", "CSN", "CSC"}.issubset({t["airline_id"] for t in tenants}))
            st.upsert_dispatcher_seat(
                seat_id="SEAT-CCA-1", airline_id="CCA", seat_name="North Desk",
                sector_scope="ZBPE", dispatcher_id="d1", dispatcher_name="Disp 1", license_no="FD-1",
            )
            self.assertEqual(len(st.list_dispatcher_seats(airline_id="CCA")), 1)
            self.assertEqual(len(st.list_dispatcher_seats(airline_id="CES")), 0)

    # 6. China OCC External Protocol Bus (TravelSky DCS / CAAC ATMB / ACARS + ADS-B + BeiDou RDSS)
    def test_06_china_occ_external_protocol_bus_codecs_and_ctot(self) -> None:
        ldm = parse_sita_ldm("LDM\nCCA101/24.B5421.Y168.2/4\n-SHA.142/6/2.T4820.1/1620.3/2200.4/1000.PAX/148\nSI LMC +3 PAX +180 KG HOLD 4")
        self.assertEqual(ldm["flight_no"], "CCA101")
        self.assertEqual(ldm["total_pax"], 148)
        self.assertEqual(ldm["total_deadload_kg"], 4820)
        self.assertIsNotNone(ldm["lmc"])

        cpm = parse_sita_cpm("CPM\nCCA987/24.B1358\n-11P/AKE12345CA/LAX/1420/B\n-21P/PMC67890CA/LAX/2850/C")
        self.assertEqual(cpm["uld_count"], 2)
        self.assertEqual(cpm["total_uld_mass_kg"], 4270)

        lmc = parse_dcs_lmc("LMC CCA101 +4 PAX +320KG CARGO HOLD 4")
        self.assertEqual(lmc["pax_delta"], 4)
        self.assertEqual(lmc["cargo_delta_kg"], 320.0)

        sam = parse_atmb_message("SAM CCA101 ZBAA ZSSS EOBT=1800Z CTOT=1955Z REGUL=ZSHA_WX01")
        self.assertEqual(sam["msg_type"], "SAM")
        self.assertEqual(sam["flight_no"], "CCA101")
        impact = evaluate_ctot_impact(
            std_utc="2026-12-24T18:00:00Z",
            ctot_utc="2026-12-24T19:55:00Z",
            valid_until_utc="2026-12-24T19:00:00Z",
            planned_fdp_hr=12.5,
            max_fdp_hr=14.0,
        )
        self.assertEqual(impact["delay_min"], 115)
        self.assertTrue(impact["release_validity_breached"])
        self.assertTrue(impact["fdp_breached"])
        self.assertEqual(impact["recommendation"], "RE_DISPATCH_REQUIRED")

        built_dla = build_atmb_message("DLA", "CCA101", "ZBAA", "ZSSS", "1915", "261224")
        self.assertIn("(DLA-CCA101-ZBAA1915", built_dla)

        bd = parse_flight_watch_message(
            "$BDTXR,CCA4401,ZUUU-ZULS,N29.85,E96.12,S1070,FOB6800,O2OK",
            planned_ofp={"block_fuel_kg": 18000, "planned_burn_kg": 10000, "final_reserve_kg": 2600},
        )
        self.assertEqual(bd["protocol"], "BEIDOU_RDSS")
        self.assertEqual(bd["flight_no"], "CCA4401")
        self.assertEqual(bd["fob_kg"], 6800.0)

        oooi = parse_flight_watch_message("ACARS OOOI CCA4401 OFF 1812Z ZUUU")
        self.assertEqual(oooi["lifecycle_state"], "AIRBORNE")

    # 7. DistributedComputePool Concurrent Batch Fleet Recompute + Full API & Regulator Read-Only Audit
    def test_07_distributed_compute_pool_and_regulator_5layer_audit_api(self) -> None:
        pool = DistributedComputePool(engine=self.engine, max_workers=4)
        wf1 = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
        wf5 = json.loads((PROJECT_ROOT / "workflows" / "05_china_high_plateau_a330_zuuu_zuls.json").read_text(encoding="utf-8"))
        batch = pool.execute_batch_recompute(
            [
                {"release_id": "R1", "flight_no": "AFL102", "previous_decision": "GO", "workflow": wf1},
                {"release_id": "R5", "flight_no": "CCA4401", "previous_decision": "GO", "workflow": wf5},
            ],
            allow_live_fetch=False,
            reference_utc=PINNED_REF_UTC,
        )
        self.assertEqual(batch["total_flights"], 2)
        self.assertEqual(batch["summary"]["go_count"], 2)
        self.assertGreater(batch["flights_per_sec"], 0.0)

        with tempfile.TemporaryDirectory() as td:
            users = (
                RBACUser(user_id="disp1", name="Disp 1", role="DISPATCHER", license_no="FD-1", api_key="k_disp_v10_0123456789abc", airline_id="CCA"),
                RBACUser(user_id="pic1", name="Capt 1", role="CAPTAIN", license_no="ATPL-1", api_key="k_pic_v10_0123456789abcd", airline_id="CCA"),
                RBACUser(user_id="insp1", name="CAAC Insp", role="CAAC_INSPECTOR", license_no="CAAC-01", api_key="k_insp_v10_0123456789abc", airline_id="CCA"),
            )
            cfg = AppSettings(env="development", auth_mode="required", allow_live_fetch=False, data_dir=td, users=users, session_secret="test-v10-secret-0123456789abcdef")
            c = _ASGIClient(create_app(cfg))

            # Archive + dual sign Preset 05 (Ed25519 + GM/T SM2/SM3 + CMS RFC 3161 TSA + WORM)
            st_r, rel_resp = c.request("POST", "/api/releases", json_body={"workflow": wf5, "reference_utc": PINNED_REF_UTC}, headers={"X-API-Key": "k_disp_v10_0123456789abc"})
            self.assertEqual(st_r, 200, f"Save release failed: {rel_resp}")
            rid = rel_resp["release"]["release_id"]
            ahash = rel_resp["release"]["audit_hash"]

            st_d, _ = c.request("POST", f"/api/releases/{rid}/signoff", json_body={"role": "DISPATCHER", "expected_audit_hash": ahash}, headers={"X-API-Key": "k_disp_v10_0123456789abc"})
            self.assertEqual(st_d, 200)
            st_c, _ = c.request("POST", f"/api/releases/{rid}/signoff", json_body={"role": "CAPTAIN", "expected_audit_hash": ahash}, headers={"X-API-Key": "k_pic_v10_0123456789abcd"})
            self.assertEqual(st_c, 200)

            # Blast-radius concurrent batch recompute for ZULS
            st_br, br_resp = c.request("POST", "/api/occ/blast-radius/recompute", json_body={"airport_icao": "ZULS", "reference_utc": PINNED_REF_UTC}, headers={"X-API-Key": "k_disp_v10_0123456789abc"})
            self.assertEqual(st_br, 200)
            self.assertGreaterEqual(br_resp["impacted_count"], 1)
            self.assertGreaterEqual(br_resp["recomputed_count"], 1)

            # CAAC Inspector 5-layer cross-algorithm cryptographic audit verify!
            st_v, ver_resp = c.request("GET", f"/api/regulator/releases/{rid}/audit-verify", headers={"X-API-Key": "k_insp_v10_0123456789abc"})
            self.assertEqual(st_v, 200)
            self.assertTrue(ver_resp["all_verified"])
            alg = ver_resp["algorithms"]
            self.assertTrue(alg["ed25519_all_valid"])
            self.assertTrue(alg["x509_all_valid"])
            self.assertTrue(alg["rfc3161_all_valid"])
            self.assertTrue(alg["gm_sm2_all_valid"])
            self.assertTrue(alg["gm_sm3_all_valid"])
            self.assertTrue(alg["worm_ledger_valid"])

            # CAAC Inspector strictly blocked from mutations (HTTP 403)
            st_ro1, _ = c.request("POST", "/api/releases", json_body={"workflow": wf5, "reference_utc": PINNED_REF_UTC}, headers={"X-API-Key": "k_insp_v10_0123456789abc"})
            self.assertEqual(st_ro1, 403)
            st_ro2, _ = c.request("POST", "/api/bus/dcs/ingest", json_body={"message_type": "LMC", "raw_message": "LMC +1 PAX"}, headers={"X-API-Key": "k_insp_v10_0123456789abc"})
            self.assertEqual(st_ro2, 403)


if __name__ == "__main__":
    unittest.main()

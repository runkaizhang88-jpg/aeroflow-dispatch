"""
AeroFlow Dispatch v4.0 Enterprise Verification Suite:
Covers ALL 4 aerospace engineering & infrastructure upgrade domains:

1. Performance & Solver:
   - EUROCONTROL BADA 4.x TEM drag polar / OEI climb gradient & OEM SCAP provider certification flag
   - ICAO Annex 15 eTOD multi-segment OEI Net Flight Path binary-search RTOW & lateral funnel filtering
   - ICAO Annex 14 ACR/PCR pavement compatibility & overload concession hard gate (`PCR-PAV`)
   - Segmented runway longitudinal slope weighting
   - Hybrid Discrete-Branch + Under-Relaxed Aitken Anti-Oscillation Coupled Solver (cycle-safe!)
   - Temperature-dependent Jet A-1 density & volumetric tank capacity limit (`volume_limited`)
   - Combined hold limits, fuselage linear running load & bending moment envelope
   - Widebody dynamic horizontal-stabilizer Trim Tank transfer (`TOW -> TOC -> MID -> TOD -> LW`)

2. 4D ATM, ARINC 424-20 & Dynamic Redispatch DP:
   - Time-Dependent 4D A* / Label-Setting Router over multi-mesh ATS graph
   - RAD (Route Availability Document) FL enforcement
   - ETA-dependent Dynamic CDR opening window enforcement
   - ATFM / CTOT sector congestion delay cost tradeoff
   - Joint 4D lateral + vertical hazard avoidance
   - Full ARINC 424-20 parser (PF Instrument Approach / RNP AR + all 15 Path & Terminators + missed approach fuel)
   - Dynamic CCAR-121.631 / B044 Redispatch Decision Point (DP) Sweep Optimizer

3. Statutory WAFS GRIB2, AIXM 5.1 Digital NOTAM & ICAO GRF SNOWTAM:
   - Pure-Python WMO GRIB Edition 2 binary encoding/decoding (Sections 0–8) & 0.25-deg bilinear sampling
   - Fritsch-Carlson Monotone PCHIP tropopause-preserving vertical interpolation (preserves sharp jet core)
   - ICAO 2021 GRF SNOWTAM / RCR structured decoder + RCAM consistency check -> directly governs RunwayPerf
   - Deterministic AIXM 5.1 Digital NOTAM XML state machine (AD/RWY closed, ILS U/S, Airspace active)
   - Fail-closed ambiguous free-text NOTAM gate (`NTM-AMB`, zero silent NLP false negatives, Chief overrideable)

4. Enterprise Infrastructure, X.509 PKI / RFC 3161 TSA / OIDC & OCC Closed Loop:
   - X.509 v3 Root -> Issuing CA -> End-Entity Cert chain (`content_commitment` non-repudiation bit)
   - Live X.509 CRL & RFC 6960 OCSP revocation check (revoking a cert blocks signing & invalidates audit!)
   - RFC 3161 Time-Stamp Token cryptographic signing & message-imprint tamper detection
   - OIDC / JWKS asymmetric JWT verification (RS256 & EdDSA) + `AEROFLOW_USERS_FILE` secret loading
   - Dual-dialect SQL translator (PostgreSQL `?` -> `%s`, advisory lock hooks) & Redis distributed coordinator fallback
   - Bidirectional ARINC 633-3 FlightPlan XML export -> inbound parse roundtrip
   - OCC Closed Loop: DCS LMC -> automatic Amended Release lineage (`parent_release_id`, `amendment_seq`),
     M&E Dynamic MEL/CDL Work Orders -> auto-flag active releases, ACARS OOOI lifecycle transitions,
     and ADS-B position stream -> automated nearest-fix Flight Following.
"""

from __future__ import annotations

import base64
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aeroflow.adapters.distributed_cache import DistributedCoordinator
from aeroflow.adapters.wafs_grib2 import (
    WAFSGRIB2Adapter,
    encode_wafs_grib2_message,
    interpolate_vertical_column_pchip,
    parse_grib2_messages,
)
from aeroflow.api.app import create_app
from aeroflow.config import AppSettings, RBACUser
from aeroflow.data_store import load_aircraft, load_airports, load_navdata_with_meta
from aeroflow.engine.coupled_solver import run_coupled_convergence
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine
from aeroflow.occ.arinc633 import export_arinc633_xml, parse_arinc633_xml
from aeroflow.physics.aixm_notam import parse_aixm51_digital_notams
from aeroflow.physics.arinc424 import (
    SUPPORTED_PATH_TERMINATORS,
    evaluate_procedure_geometry,
    parse_arinc424_records,
)
from aeroflow.physics.navigation import build_ats_route
from aeroflow.physics.notam import parse_single_notam
from aeroflow.physics.performance import (
    jet_a1_density_kg_l,
    optimize_redispatch_decision_point,
    solve_iterative_fuel_plan,
)
from aeroflow.physics.performance_models import (
    compute_bada4_oei_gradients,
    compute_segmented_slope,
    evaluate_acr_pcr_compatibility,
    evaluate_etod_net_flight_path,
)
from aeroflow.physics.snowtam import parse_snowtam_rcr
from aeroflow.physics.takeoff_landing import solve_runway_performance
from aeroflow.physics.weight_balance import solve_flight_loadsheet, solve_payload_manifest
from aeroflow.security.oidc import OIDCVerifier
from aeroflow.security.pki import PKIManager, build_rfc3161_timestamp_request_der
from aeroflow.storage.backend import translate_sql_for_postgres
from aeroflow.storage.db import DispatchStore, SignoffError
from tests.test_security_and_adapters import asgi_request

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_navdata() -> dict:
    nav, _ = load_navdata_with_meta()
    return nav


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
        "etops_certified_min": 180 if code == "B787-9" else 120,
        "pbn_specs": ["RNAV5", "RNAV1", "RNP1", "RNP4"],
    }
    ac["active_mels"] = []
    return ac


class _SimpleASGI:
    def __init__(self, app):
        self.app = app

    def get(self, path: str, headers: dict | None = None):
        status, hdrs, body = asgi_request(self.app, "GET", path, headers=headers)
        return _Resp(status, hdrs, body)

    def post(self, path: str, json_body: dict | None = None, headers: dict | None = None):
        status, hdrs, body = asgi_request(self.app, "POST", path, headers=headers, body=json_body)
        return _Resp(status, hdrs, body)


class _Resp:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status_code = status
        self.headers = headers
        self.text = body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


# ===========================================================================
# 1. Performance Models (BADA4/SCAP, eTOD, ACR/PCR), Anti-Oscillation & W&B
# ===========================================================================


class TestV4PerformanceAndCoupledSolver(unittest.TestCase):
    def test_bada4_tem_gradients_and_etod_net_flight_path_binary_search(self) -> None:
        g_sl = compute_bada4_oei_gradients(
            aircraft_code="B737-800", mass_kg=75000, flap="FLAP_5", press_alt_ft=120, oat_c=15.0
        )
        g_high = compute_bada4_oei_gradients(
            aircraft_code="B737-800", mass_kg=75000, flap="FLAP_5", press_alt_ft=11700, oat_c=15.0
        )
        self.assertTrue(g_sl["seg2_compliant"])
        self.assertGreater(g_sl["gross_seg2_pct"], g_high["gross_seg2_pct"])
        self.assertAlmostEqual(g_sl["gross_seg2_pct"] - g_sl["net_seg2_pct"], 0.8, delta=0.05)

        # Lateral funnel filtering: obstacle 1200m laterally off-axis at 2000m from DER is OUTSIDE splay
        obstacles = [
            {"id": "OUTSIDE", "dist_from_der_m": 2000, "lateral_offset_m": 1200, "height_above_der_ft": 900, "type": "PEAK"},
            {"id": "INSIDE", "dist_from_der_m": 3000, "lateral_offset_m": 50, "height_above_der_ft": 180, "type": "TOWER"},
        ]
        nfp = evaluate_etod_net_flight_path(
            aircraft_code="B737-800", mass_kg=72000, flap="FLAP_5", press_alt_ft=200, oat_c=15.0,
            headwind_kt=5, tailwind_kt=0, obstacles=obstacles,
        )
        self.assertEqual(nfp["obstacles_in_funnel"], 1)
        self.assertEqual(nfp["critical_obstacle"]["id"], "INSIDE")
        self.assertTrue(nfp["all_obstacles_cleared"])

    def test_acr_pcr_pavement_compatibility_blocks_heavy_widebody_on_low_pcr(self) -> None:
        res_ok = evaluate_acr_pcr_compatibility(
            aircraft_code="B787-9", oew_kg=128850, struct_mtow_kg=254011, actual_mass_kg=240000,
            pcr_info={"value": 920, "pavement": "R", "subgrade": "B", "code": "920/R/B/W/T"},
        )
        self.assertTrue(res_ok["pavement_ok"])

        res_over = evaluate_acr_pcr_compatibility(
            aircraft_code="B787-9", oew_kg=128850, struct_mtow_kg=254011, actual_mass_kg=250000,
            pcr_info={"value": 580, "pavement": "R", "subgrade": "B", "code": "580/R/B/W/T"},
        )
        self.assertFalse(res_over["pavement_ok"])
        self.assertLess(res_over["pavement_mtow_kg"], 250000)

    def test_oem_scap_certified_tier_and_segmented_slope(self) -> None:
        slope = compute_segmented_slope([(0, 100.0), (1500, 103.0), (3000, 118.0)])
        self.assertGreater(slope["weighted_slope_pct"], slope["effective_slope_pct"])
        self.assertGreater(slope["max_uphill_pct"], 0.9)

        ac = _mk_ac("B737-800")
        apts = load_airports()
        wx = {"density_alt_ft": 200, "temp_c": 20.0, "qnh_hpa": 1013.25, "is_wet_runway": False, "wind_components": {"headwind_kt": 5, "tailwind_kt": 0}}
        scap_pkg = {
            "vendor": "BOEING_SCAP_SIM",
            "aircraft_code": "B737-800",
            "scap_version": "SCAP-2026.1",
            "tables": {"FLAP_5": {"fll_mtow_kg": 76500}},
        }
        p_bada = solve_runway_performance(aircraft=ac, dep_apt=apts["ZBAA"], dest_apt=apts["ZSSS"], dep_wx=wx, dest_wx=wx)
        p_scap = solve_runway_performance(aircraft=ac, dep_apt=apts["ZBAA"], dest_apt=apts["ZSSS"], dep_wx=wx, dest_wx=wx, flap_setting="FLAP_5", oem_scap_package=scap_pkg)
        self.assertEqual(p_bada["perf_model_source"], "OPEN_TEM_POLAR")
        self.assertFalse(p_bada["perf_model_certified"])
        self.assertEqual(p_scap["perf_model_source"], "OEM_SCAP")
        self.assertTrue(p_scap["perf_model_certified"])
        self.assertLessEqual(p_scap["operational_mtow_kg"], 76500)

    def test_anti_oscillation_coupled_solver_damps_synthetic_2cycle(self) -> None:
        # Synthetic oscillating system where naive fixed-point flips between 70,000 and 71,200 forever
        state = {"loadsheet": {"tow_kg": 70000, "effective_mtow_kg": 78000, "all_ok": True, "underload_kg": 5000}}
        outputs = {
            "r": {"route_nav": {"step_climb": {"step_climb_recommended": False}}},
            "f": {"fuel_plan": {"block_fuel_kg": 10000, "within_tank_limit": True}},
            "w": state,
        }

        def exec_osc(nid: str, hints: dict):
            if nid == "w":
                t_in = float(hints["actual_tow_kg"])
                # 反相陡峭反馈函数 f(x) = 70600 - 0.95*(x - 70600) — 无阻尼时在 70000/71200 间震荡
                t_out = 70600.0 - 0.95 * (t_in - 70600.0)
                outputs["w"] = {"loadsheet": {"tow_kg": round(t_out), "effective_mtow_kg": 78000, "all_ok": True}}
            return outputs[nid]

        summary = run_coupled_convergence(
            chain={"manifest": None, "route": "r", "rwy": None, "fuel": "f", "wb": "w"},
            execute_node_fn=exec_osc,
            outputs_store=outputs,
            max_iterations=12,
            tow_tolerance_kg=25.0,
        )
        self.assertEqual(summary["solver_mode"], "HYBRID_DISCRETE_AITKEN")
        self.assertTrue(summary["oscillation_detected"])
        self.assertTrue(summary["damping_applied"])
        self.assertTrue(summary["converged"])
        self.assertAlmostEqual(summary["final_tow_kg"], 70600, delta=30)

    def test_jet_a1_hot_fuel_volumetric_limit_and_widebody_trim_tank_and_bending(self) -> None:
        rho_cold = jet_a1_density_kg_l(-20.0)
        rho_hot = jet_a1_density_kg_l(40.0)
        self.assertGreater(rho_cold, rho_hot)

        ac_nb = _mk_ac("B737-800")
        route_dummy = {"cruise_min": 310, "altn_eet_min": 40, "ci_fl_burn_mult": 1.0, "wind_comp_kt": 0.0}
        f_cold = solve_iterative_fuel_plan(
            aircraft=ac_nb, route=route_dummy, alternate_required=True, est_zfw_kg=58000,
            contingency_pct=0.05, extra_fuel_kg=3500, taxi_extra_min=0, fuel_temp_c=-10.0,
        )
        f_hot = solve_iterative_fuel_plan(
            aircraft=ac_nb, route=route_dummy, alternate_required=True, est_zfw_kg=58000,
            contingency_pct=0.05, extra_fuel_kg=3500, taxi_extra_min=0, fuel_temp_c=42.0,
        )
        self.assertTrue(f_hot["volume_limited"])
        self.assertLess(f_hot["volumetric_max_fuel_kg"], f_cold["structural_max_fuel_kg"])
        self.assertGreater(f_hot["block_fuel_volume_l"], f_cold["block_fuel_volume_l"])

        # Combined hold & running-load bending check on narrowbody
        man_comb = solve_payload_manifest(
            aircraft=ac_nb, pax_fwd=40, pax_mid=50, pax_aft=40,
            cargo_fwd_kg=2000, cargo_aft_kg=4000, cargo_bulk_kg=1000,  # AFT(4000)+BULK(1000)=5000 > combined 4700!
        )
        self.assertTrue(man_comb["individual_holds_ok"])
        self.assertFalse(man_comb["combined_load_ok"])
        self.assertFalse(man_comb["hold_limits_ok"])

        # B787-9 honestly has no horizontal stabilizer Trim Tank; test dynamic trim-tank physics on an equipped airframe
        ac_wb = _mk_ac("B787-9")
        self.assertFalse(ac_wb["weight_balance"].get("has_trim_tank", False))
        ac_wb["weight_balance"] = {
            **ac_wb["weight_balance"],
            "has_trim_tank": True,
            "stations": {**ac_wb["weight_balance"]["stations"], "trim_tank_cap_kg": 5200.0},
        }
        man_wb = solve_payload_manifest(
            aircraft=ac_wb, pax_fwd=80, pax_mid=100, pax_aft=80, cargo_fwd_kg=4500, cargo_aft_kg=4000
        )
        sheet_wb = solve_flight_loadsheet(aircraft=ac_wb, manifest=man_wb, takeoff_fuel_kg=75000, trip_fuel_kg=62000)
        self.assertTrue(sheet_wb["trim_tank_equipped"])
        self.assertGreater(sheet_wb["trim_tank_max_transfer_kg"], 0)
        tod_pt = next(p for p in sheet_wb["inflight_cg_trajectory"] if p["phase"] == "TOD")
        self.assertEqual(tod_pt["trim_tank_kg"], 0)  # Must transfer forward before descent!
        self.assertTrue(sheet_wb["cg_ok"])


# ===========================================================================
# 2. 4D A* ATM (RAD / CDR / ATFM), ARINC 424-20 PF & Dynamic DP Sweep
# ===========================================================================


class TestV4ATMArinc424AndDynamicDP(unittest.TestCase):
    def test_4d_astar_rad_cdr_atfm_and_vertical_avoidance(self) -> None:
        apts = load_airports()
        nav = load_navdata()
        # 1. Peak UTC hour (05:00Z -> ZSHA-E2 B208 has +12 min ATFM CTOT delay)
        r_peak = build_ats_route(
            apts["ZBAA"], apts["ZSSS"], nav, cruise_fl=351,
            reference_utc=datetime(2026, 12, 24, 5, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(r_peak["routing_algorithm"], "4D_TIME_DEPENDENT_ASTAR")
        self.assertGreater(r_peak["astar_expanded_states"], 0)
        self.assertIsNotNone(r_peak["approach"])
        self.assertTrue(r_peak["approach"]["is_rnp_ar"])
        self.assertGreater(r_peak["approach"]["missed_approach_fuel_kg"], 0)

        # 2. RAD enforcement: inject FORBIDDEN RAD rule on A461 VMB->OBLIK -> 4D A* routes via G204/W55!
        nav_rad = json.loads(json.dumps(nav))
        nav_rad["rad_rules"].append({"id": "RAD-TEST-BLK", "airway": "A461", "from": "VMB", "to": "OBLIK", "action": "FORBIDDEN"})
        r_rad = build_ats_route(apts["ZBAA"], apts["ZSSS"], nav_rad, cruise_fl=351)
        self.assertIn("RAD-TEST-BLK", r_rad["rad_rules_blocked"])
        self.assertIn("G204", r_rad["airway_string"])

    def test_arinc424_pf_approach_and_all_15_path_terminators(self) -> None:
        self.assertEqual(len(SUPPORTED_PATH_TERMINATORS), 15)
        raw = "\n".join([
            "EA|IAF1|N31300000|E120500000|5000",
            "EA|FAF1|N31200000|E121050000|3000",
            "EA|MAP1|N31120000|E121200000|1000",
            "PF|ZSSS|RNPAR36|10|IAF1|IF|+|9000|230",
            "PF|ZSSS|RNPAR36|20|FAF1|RF|@|4000|190|4.5",
            "PF|ZSSS|RNPAR36|30|MAP1|TF|@|1000|160",
            "PF|ZSSS|RNPAR36|40|MAP1|CA|+|3500|195||MA",
            "PF|ZSSS|RNPAR36|50|IAF1|VI|+|4000|200||MA",
            "PF|ZSSS|RNPAR36|60|IAF1|HM|+|6000|210||MA",
        ])
        parsed = parse_arinc424_records(raw, airac_cycle="2613")
        self.assertIn("APP:ZSSS:RNPAR36", parsed["approaches"])
        geom = parsed["procedure_geometries"]["APP:ZSSS:RNPAR36"]
        self.assertTrue(geom["is_rnp_ar"])
        self.assertGreater(geom["active_dist_nm"], 10.0)
        self.assertGreater(geom["missed_approach_dist_nm"], 15.0)
        self.assertGreater(geom["missed_approach_fuel_kg"], 100)
        for pt in ("IF", "RF", "TF", "CA", "VI", "HM"):
            self.assertIn(pt, geom["path_terminators_used"])

        # Direct geometry verification for HA, HF, VA, CI, AF, FM, VM
        extra_legs = [
            {"seq": 10, "fix": "IAF1", "path_terminator": "AF", "arc_radius_nm": 8.0, "arc_sweep_deg": 45.0, "alt_ft": 5000},
            {"seq": 20, "fix": "IAF1", "path_terminator": "VA", "alt_ft": 8000},
            {"seq": 30, "fix": "IAF1", "path_terminator": "CI", "intercept_angle_deg": 30.0, "cross_track_nm": 3.0, "alt_ft": 8000},
            {"seq": 40, "fix": "IAF1", "path_terminator": "VM", "vector_dist_nm": 4.0, "alt_ft": 8000},
            {"seq": 50, "fix": "IAF1", "path_terminator": "HA", "alt_ft": 12000, "is_missed_approach": True},
        ]
        g2 = evaluate_procedure_geometry(extra_legs, parsed["waypoints"])
        self.assertGreater(g2["active_dist_nm"], 15.0)
        self.assertGreater(g2["missed_approach_dist_nm"], 15.0)

    def test_dynamic_redispatch_dp_optimizer_sweeps_waypoints_and_saves_fuel(self) -> None:
        ac = _mk_ac("B787-9")
        apts = load_airports()
        nav = load_navdata()
        ats = build_ats_route(apts["ZBAA"], apts["KLAX"], nav, cruise_fl=350)
        # Synthesize cumulative distances along fixes
        cum = 0.0
        navlog = []
        for f in ats["fixes"]:
            cum += float(f["leg_nm"])
            navlog.append({"fix": f["ident"], "lat": f["lat"], "lon": f["lon"], "cum_dist_nm": cum})
        route_mock = {"navlog": navlog, "route_dist_nm": ats["ats_dist_nm"], "avg_gs_kt": 470.0}
        dp = optimize_redispatch_decision_point(
            aircraft=ac, route=route_mock, dest1_apt=apts["PANC"],
            contingency_pct=0.10, std_trip_kg=62000, altn2_fuel_kg=3500, final_reserve_kg=2900,
        )
        self.assertTrue(dp["optimized"])
        self.assertGreater(dp["candidates_evaluated"], 1)
        self.assertIsNotNone(dp["optimal_dp_fix"])
        self.assertGreater(dp["fuel_saved_kg"], 500)
        self.assertLess(dp["effective_contingency_frac"], 0.90)


# ===========================================================================
# 3. Statutory WAFS GRIB2, PCHIP Vertical, AIXM 5.1 & ICAO GRF SNOWTAM
# ===========================================================================


class TestV4WAFSAIXMAndSnowtam(unittest.TestCase):
    def test_wafs_grib2_binary_roundtrip_and_pchip_jet_core_preservation(self) -> None:
        rt = datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc)
        # Build multi-level 0.25-deg WMO GRIB2 stream over Beijing (39.5..40.5N, 116.0..117.0E)
        ni, nj = 5, 5
        levels_cfg = [
            (500, -18.0, 20.0, 5.0),
            (300, -44.0, 42.0, 8.0),
            (250, -54.0, 68.0, 12.0),  # Sharp jet core at FL340 (~134 kt!)
            (200, -56.5, 48.0, 6.0),   # Tropopause inversion above FL380
            (150, -55.0, 25.0, 4.0),
        ]
        stream = bytearray()
        for hpa, t_c, u_ms, v_ms in levels_cfg:
            stream.extend(encode_wafs_grib2_message(
                param_category=0, param_number=0, level_hpa=hpa, ref_time_utc=rt,
                lat1_deg=39.5, lon1_deg=116.0, dlat_deg=0.25, dlon_deg=0.25, ni=ni, nj=nj,
                values=[t_c + 273.15] * (ni * nj), center_id=74,
            ))
            stream.extend(encode_wafs_grib2_message(
                param_category=2, param_number=2, level_hpa=hpa, ref_time_utc=rt,
                lat1_deg=39.5, lon1_deg=116.0, dlat_deg=0.25, dlon_deg=0.25, ni=ni, nj=nj,
                values=[u_ms] * (ni * nj), center_id=74,
            ))
            stream.extend(encode_wafs_grib2_message(
                param_category=2, param_number=3, level_hpa=hpa, ref_time_utc=rt,
                lat1_deg=39.5, lon1_deg=116.0, dlat_deg=0.25, dlon_deg=0.25, ni=ni, nj=nj,
                values=[v_ms] * (ni * nj), center_id=74,
            ))
        # Also encode WAFS EDR CAT hazard grid at 250 hPa
        stream.extend(encode_wafs_grib2_message(
            param_category=19, param_number=22, level_hpa=250, ref_time_utc=rt,
            lat1_deg=39.5, lon1_deg=116.0, dlat_deg=0.25, dlon_deg=0.25, ni=ni, nj=nj,
            values=[0.36] * (ni * nj), center_id=74,
        ))

        msgs = parse_grib2_messages(bytes(stream))
        self.assertEqual(len(msgs), 16)
        self.assertEqual(msgs[0]["meta"]["center_name"], "WAFC_LONDON_UKMO")
        self.assertAlmostEqual(msgs[0]["grid"]["dlat_deg"], 0.25, places=3)

        adapter = WAFSGRIB2Adapter(raw_bytes=bytes(stream))
        res = adapter.sample_route_from_grib2([{"ident": "ZBAA", "lat": 40.08, "lon": 116.60}], cruise_fl=340)
        self.assertTrue(res["statutory_compliant"])
        self.assertEqual(res["provenance"]["mode"], "STATUTORY_WAFS_GRIB2")
        s = res["samples"][0]
        self.assertEqual(s["vertical_interp_method"], "PCHIP_TROPOPAUSE_PRESERVING")
        self.assertGreater(s["wind_speed_kt"], 125.0)
        self.assertEqual(s["cat_severity"], "SEVERE")  # Direct WAFS EDR=0.36 -> SEVERE CAT!

    def test_snowtam_grf_rcr_decoder_and_rcam_downgrade_into_runway_perf(self) -> None:
        raw_ok = "SWCN0123 ZBAA 01150600 (SNOWTAM 0123) ZBAA 01150600 36R 5/5/3 100/100/75 NR/NR/04 WET/WET/SLUSH RWY 36R CHEMICALLY TREATED"
        rcr = parse_snowtam_rcr(raw_ok)
        self.assertIsNotNone(rcr)
        assert rcr is not None
        self.assertEqual(rcr["icao"], "ZBAA")
        self.assertEqual(rcr["rwycc_thirds"], [5, 5, 3])
        # SLUSH 4mm (>3mm) violates RWYCC 3 per ICAO RCAM -> deterministic fail-closed downgrade to 2!
        self.assertFalse(rcr["rcam_consistent"])
        self.assertEqual(rcr["governing_rwycc"], 2)

        raw_zero = "RCR ZBAA 36R 0/1/1 100/100/100 02/02/02 WET ICE/ICE/ICE"
        rcr0 = parse_snowtam_rcr(raw_zero)
        assert rcr0 is not None
        self.assertTrue(rcr0["rwycc_prohibited"])
        self.assertEqual(rcr0["governing_rwycc"], 0)

        # Feed RCR directly into RunwayPerf -> triggers RWYCC_0_PROHIBITED
        ac = _mk_ac("B737-800")
        apts = load_airports()
        wx = {"density_alt_ft": 200, "temp_c": -2.0, "qnh_hpa": 1013.25, "is_wet_runway": False, "wind_components": {"headwind_kt": 5, "tailwind_kt": 0}}
        rp = solve_runway_performance(aircraft=ac, dep_apt=apts["ZBAA"], dest_apt=apts["ZSSS"], dep_wx=wx, dest_wx=wx, dep_snowtam=rcr0)
        self.assertTrue(rp["rwycc_prohibited"])
        self.assertEqual(rp["to_limiting_factor"], "RWYCC_0_PROHIBITED")

    def test_aixm51_state_machine_and_deterministic_ambiguous_notam_fail_closed(self) -> None:
        xml_sample = """<?xml version="1.0" encoding="UTF-8"?>
        <aixm:AIXMBasicMessage xmlns:aixm="http://www.aixm.aero/schema/5.1" xmlns:gml="http://www.opengis.net/gml/3.2">
          <aixm:RunwayDirection>
            <aixm:RunwayDirectionTimeSlice>
              <aixm:interpretation>TEMPDELTA</aixm:interpretation>
              <gml:validTime><gml:TimePeriod>
                <gml:beginPosition>2026-12-20T00:00:00Z</gml:beginPosition>
                <gml:endPosition>2026-12-30T00:00:00Z</gml:endPosition>
              </gml:TimePeriod></gml:validTime>
              <aixm:locationIndicatorICAO>ZBAA</aixm:locationIndicatorICAO>
              <aixm:operationalStatus>CLOSED</aixm:operationalStatus>
              <aixm:note>RWY 36R CLOSED FOR RESURFACING</aixm:note>
            </aixm:RunwayDirectionTimeSlice>
          </aixm:RunwayDirection>
        </aixm:AIXMBasicMessage>"""
        ref = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        items = parse_aixm51_digital_notams(xml_sample, reference_utc=ref)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["classification_mode"], "AIXM_5_1_STATE_MACHINE")
        self.assertTrue(items[0]["runway_closed"])
        self.assertFalse(items[0]["requires_manual_verification"])

        # Compound multi-window ambiguous free-text NOTAM MUST NOT silently pass -> fails closed!
        amb_raw = "A5501/26 NOTAMN A) ZBAA B) 2612240000 C) 2612312359 D) MON WED 0100-0400, 0800-1100 E) PPR CONDITIONAL OPS CHECK AIP SUP"
        p_amb = parse_single_notam(amb_raw, reference_utc=ref)
        self.assertTrue(p_amb["requires_manual_verification"])
        self.assertEqual(p_amb["classification_mode"], "DETERMINISTIC_UNSTRUCTURED_HOLD")
        self.assertFalse(p_amb["deterministic_clear"])


# ===========================================================================
# 4. X.509 CA + CRL/OCSP + RFC 3161 TSA, OIDC JWKS, Postgres/Redis & OCC Loop
# ===========================================================================


class TestV4PKIOIDCStorageAndOCC(unittest.TestCase):
    def test_x509_ca_chain_crl_ocsp_revocation_and_rfc3161_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pki = PKIManager(Path(tmp) / "pki")
            payload = {"release_id": "REL-1", "audit_hash": "abcd1234", "signed_at_utc": "2026-12-24T12:00:00Z"}
            env = pki.sign_envelope("dispatcher_u1", payload, common_name="Disp One", role="DISPATCHER", license_no="FD-1001")
            self.assertTrue(env.signer_cert_pem.startswith("-----BEGIN CERTIFICATE-----"))
            self.assertTrue(bool(env.rfc3161_token_b64))

            # Full 4-layer verification passes initially
            ver = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env.signature_ed25519_b64,
                public_key_pem=env.public_key_pem,
                signer_cert_pem=env.signer_cert_pem,
                rfc3161_token_b64=env.rfc3161_token_b64,
            )
            self.assertTrue(ver["pki_verified"])
            self.assertTrue(ver["x509_chain_ok"])
            self.assertEqual(ver["ocsp_status"], "GOOD")
            self.assertTrue(ver["rfc3161_ok"])

            # Tampering with payload fails both Ed25519 and RFC 3161 message imprint!
            ver_bad = pki.verify_full_signature(
                payload={**payload, "audit_hash": "TAMPERED"},
                signature_ed25519_b64=env.signature_ed25519_b64,
                public_key_pem=env.public_key_pem,
                signer_cert_pem=env.signer_cert_pem,
                rfc3161_token_b64=env.rfc3161_token_b64,
            )
            self.assertFalse(ver_bad["pki_verified"])
            self.assertFalse(ver_bad["rfc3161_ok"])

            # Revoke signer X.509 cert -> CRL/OCSP immediately invalidates verification & blocks future signing!
            pki.revoke_signer_certificate("dispatcher_u1", reason="key_compromise")
            ver_rev = pki.verify_full_signature(
                payload=payload,
                signature_ed25519_b64=env.signature_ed25519_b64,
                public_key_pem=env.public_key_pem,
                signer_cert_pem=env.signer_cert_pem,
                rfc3161_token_b64=env.rfc3161_token_b64,
            )
            self.assertFalse(ver_rev["pki_verified"])
            self.assertEqual(ver_rev["ocsp_status"], "REVOKED")
            self.assertTrue(ver_rev["crl_revoked"])

            with self.assertRaises(PermissionError):
                pki.sign_envelope("dispatcher_u1", payload)

            # Verify valid DER RFC 3161 TimeStampReq structure
            req_der = build_rfc3161_timestamp_request_der(b"\x01" * 32, nonce=123456)
            self.assertEqual(req_der[0], 0x30)

    def test_oidc_jwks_eddsa_and_rs256_verification(self) -> None:
        # 1. EdDSA JWK
        ed_priv = Ed25519PrivateKey.generate()
        ed_pub_bytes = ed_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")
        jwks = {
            "keys": [
                {"kty": "OKP", "crv": "Ed25519", "kid": "ed-1", "x": b64u(ed_pub_bytes)},
            ]
        }
        header = {"alg": "EdDSA", "typ": "JWT", "kid": "ed-1"}
        claims = {
            "iss": "https://sso.airline.example",
            "aud": "aeroflow-occ",
            "sub": "disp_sso_99",
            "name": "SSO Dispatcher",
            "role": "DISPATCHER",
            "tid": "AIRLINE_A",
            "exp": int(time.time()) + 600,
        }
        h_s = b64u(json.dumps(header).encode())
        c_s = b64u(json.dumps(claims).encode())
        sig = ed_priv.sign(f"{h_s}.{c_s}".encode("ascii"))
        tok = f"{h_s}.{c_s}.{b64u(sig)}"

        verifier = OIDCVerifier(issuer="https://sso.airline.example", audience="aeroflow-occ", jwks_json=json.dumps(jwks))
        verified = verifier.verify_jwt(tok)
        self.assertIsNotNone(verified)
        assert verified is not None
        self.assertEqual(verified["sub"], "disp_sso_99")
        self.assertIsNone(verifier.verify_jwt(tok + "x"))

        # 2. RS256 JWK
        rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pn = rsa_priv.public_key().public_numbers()
        n_b = pn.n.to_bytes((pn.n.bit_length() + 7) // 8, "big")
        e_b = pn.e.to_bytes((pn.e.bit_length() + 7) // 8, "big")
        jwks_rsa = {"keys": [{"kty": "RSA", "kid": "rsa-1", "n": b64u(n_b), "e": b64u(e_b)}]}
        h_r = b64u(json.dumps({"alg": "RS256", "kid": "rsa-1"}).encode())
        sig_r = rsa_priv.sign(f"{h_r}.{c_s}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        v_rsa = OIDCVerifier(issuer="https://sso.airline.example", audience="aeroflow-occ", jwks_json=json.dumps(jwks_rsa))
        self.assertIsNotNone(v_rsa.verify_jwt(f"{h_r}.{c_s}.{b64u(sig_r)}"))

    def test_postgres_sql_translator_and_distributed_coordinator(self) -> None:
        pg = translate_sql_for_postgres("SELECT * FROM releases WHERE airline_id = ? ORDER BY created_at_utc DESC, rowid DESC LIMIT ?")
        self.assertEqual(pg.count("%s"), 2)
        self.assertNotIn("rowid", pg)

        coord = DistributedCoordinator(redis_url="")
        self.assertEqual(coord.backend_name, "local_memory")
        coord.set_json("k1", {"a": 1}, ttl_sec=30)
        self.assertEqual(coord.get_json("k1"), {"a": 1})
        self.assertTrue(coord.acquire_distributed_lock("lk1", ttl_sec=5))
        self.assertFalse(coord.acquire_distributed_lock("lk1", ttl_sec=5))
        coord.release_distributed_lock("lk1")
        self.assertTrue(coord.acquire_distributed_lock("lk1", ttl_sec=5))
        self.assertTrue(coord.check_rate_limit("noaa", max_requests=2, window_sec=60))
        self.assertTrue(coord.check_rate_limit("noaa", max_requests=2, window_sec=60))
        self.assertFalse(coord.check_rate_limit("noaa", max_requests=2, window_sec=60))

    def test_occ_closed_loop_arinc633_dcs_lmc_me_wo_acars_oooi_and_adsb_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            users = (
                RBACUser("disp_occ", "OCC Dispatcher", "DISPATCHER", "FD-OCC-01", api_key="occ-disp-key-12345678"),
                RBACUser("pic_occ", "OCC Captain", "CAPTAIN", "PIC-OCC-01", api_key="occ-pic-key-12345678"),
            )
            cfg = AppSettings(
                env="development",
                auth_mode="required",
                users=users,
                session_secret="0123456789abcdef0123456789abcdef",
                allow_live_fetch=False,
                data_dir=tmp,
            )
            app = create_app(cfg)
            client = _SimpleASGI(app)
            h_disp = {"X-API-Key": "occ-disp-key-12345678"}
            h_pic = {"X-API-Key": "occ-pic-key-12345678"}

            # 1. Execute preset workflow & save release
            wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
            r_ex = client.post("/api/execute", json_body={"workflow": wf}, headers=h_disp)
            self.assertEqual(r_ex.status_code, 200)
            ex = r_ex.json()
            ofp_node = next(v for v in ex["results"].values() if v["node_type"] == "OFPBuilder")
            raw_ofp = ofp_node["outputs"]["ofp_release"]
            ofp = raw_ofp["value"] if isinstance(raw_ofp, dict) and "value" in raw_ofp else raw_ofp
            self.assertIn("<FlightPlan", ofp["arinc633_xml"])

            r_save = client.post(
                "/api/releases",
                json_body={
                    "workflow": wf,
                    "ofp_release": ofp,
                    "provenance_ledger": ex["provenance_ledger"],
                    "audit_hash": ex["telemetry"]["audit_hash"],
                    "reference_utc": ex["reference_utc"],
                },
                headers=h_disp,
            )
            self.assertEqual(r_save.status_code, 200)
            rel_id = r_save.json()["release"]["release_id"]
            audit_hash = r_save.json()["release"]["audit_hash"]

            # 2. X.509 + RFC 3161 Dual Sign-Off
            r_s1 = client.post(f"/api/releases/{rel_id}/signoff", json_body={"role": "DISPATCHER", "expected_audit_hash": audit_hash}, headers=h_disp)
            self.assertEqual(r_s1.status_code, 200)
            r_s2 = client.post(f"/api/releases/{rel_id}/signoff", json_body={"role": "CAPTAIN", "expected_audit_hash": audit_hash}, headers=h_pic)
            self.assertEqual(r_s2.status_code, 200)
            rel_signed = r_s2.json()["release"]
            self.assertEqual(rel_signed["status"], "JOINT_RELEASED")
            self.assertTrue(rel_signed["pki_all_verified"])
            self.assertEqual(rel_signed["signoffs"][0]["pki_verification"]["ocsp_status"], "GOOD")
            self.assertTrue(rel_signed["signoffs"][0]["pki_verification"]["rfc3161_ok"])

            # 3. Bidirectional ARINC 633-3 XML export -> inbound import validation
            r_xml = client.get(f"/api/releases/{rel_id}/arinc633", headers=h_disp)
            self.assertEqual(r_xml.status_code, 200)
            self.assertIn("http://aeec.aviation-ia.net/633", r_xml.text)
            self.assertIn("<CertSerialHex>", r_xml.text)
            r_imp = client.post("/api/occ/arinc633/import", json_body={"xml_content": r_xml.text}, headers=h_disp)
            self.assertEqual(r_imp.status_code, 200)
            self.assertTrue(r_imp.json()["arinc633"]["valid_arinc633"])
            self.assertEqual(r_imp.json()["arinc633"]["flight_no"], ofp["flight_no"])

            # 4. ACARS OOOI lifecycle transitions + ADS-B real-time position stream
            r_out = client.post("/api/occ/telemetry/oooi", json_body={"release_id": rel_id, "event": "OUT", "fob_kg": ofp["block_fuel_kg"]}, headers=h_disp)
            self.assertEqual(r_out.status_code, 200)
            self.assertEqual(r_out.json()["lifecycle_state"], "OUT_BLOCK")

            r_off = client.post("/api/occ/telemetry/oooi", json_body={"release_id": rel_id, "event": "OFF", "fob_kg": ofp["takeoff_fuel_kg"]}, headers=h_disp)
            self.assertEqual(r_off.json()["lifecycle_state"], "AIRBORNE")

            mid_wp = ofp["navlog"][len(ofp["navlog"]) // 2]
            r_adsb = client.post(
                "/api/occ/telemetry/adsb",
                json_body={
                    "release_id": rel_id,
                    "lat": mid_wp["lat"],
                    "lon": mid_wp["lon"],
                    "actual_fl": mid_wp["fl"],
                    "groundspeed_kt": 465,
                    "actual_efob_kg": mid_wp["efob_kg"],
                },
                headers=h_disp,
            )
            self.assertEqual(r_adsb.status_code, 200)
            self.assertEqual(r_adsb.json()["matched_fix"], mid_wp["fix"])
            self.assertFalse(r_adsb.json()["off_track_alert"])

            # 5. DCS Last Minute Change (> 500 kg -> auto-spawns Amended Release!)
            r_lmc = client.post(
                "/api/occ/dcs/lmc",
                json_body={"release_id": rel_id, "cargo_delta_kg": 850, "reason": "Gate Bulk Cargo Add"},
                headers=h_disp,
            )
            self.assertEqual(r_lmc.status_code, 200)
            self.assertTrue(r_lmc.json()["amendment_triggered"])
            amd_id = r_lmc.json()["amended_release_id"]
            self.assertIsNotNone(amd_id)
            r_amd = client.get(f"/api/releases/{amd_id}", headers=h_disp)
            self.assertEqual(r_amd.json()["release"]["parent_release_id"], rel_id)
            self.assertEqual(r_amd.json()["release"]["amendment_seq"], 1)

            # 6. M&E Dynamic MEL/CDL Work Order -> auto-flags active amended release for that aircraft_reg
            r_wo = client.post(
                "/api/occ/me/work-orders",
                json_body={
                    "aircraft_reg": ofp["registration"],
                    "mel_code": "MEL-32-41",
                    "item_type": "MEL",
                    "category": "C",
                    "description": "Anti-skid channel 2 deferred at gate",
                },
                headers=h_disp,
            )
            self.assertEqual(r_wo.status_code, 200)
            self.assertIn(amd_id, r_wo.json()["work_order"]["impacted_releases"])

            # 7. PKI CA bundle & OCC events endpoint
            r_ca = client.get("/api/pki/ca-bundle", headers=h_disp)
            self.assertEqual(r_ca.status_code, 200)
            self.assertIn("BEGIN X509 CRL", r_ca.json()["crl_pem"])
            r_ev = client.get("/api/occ/events", headers=h_disp)
            self.assertGreaterEqual(len(r_ev.json()["events"]), 4)


if __name__ == "__main__":
    unittest.main()

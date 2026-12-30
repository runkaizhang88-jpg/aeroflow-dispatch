"""Security, RBAC separation of duties, SQLite WAL Dual Sign-Off, Singleflight/CircuitBreaker resilience, and External Adapter tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from aeroflow.adapters.base import DiskTTLCache
from aeroflow.adapters.noaa_awc import NOAAWeatherAdapter
from aeroflow.adapters.notam_feed import ExternalNOTAMAdapter
from aeroflow.adapters.open_meteo import OpenMeteoUpperAirAdapter
from aeroflow.adapters.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    SingleflightGroup,
    TokenBucketRateLimiter,
)
from aeroflow.api.app import create_app
from aeroflow.config import AppSettings, RBACUser, load_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def asgi_request(
    app,
    method: str,
    path: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    hdr_list: List[Tuple[bytes, bytes]] = []
    if body is not None:
        hdr_list.append((b"content-type", b"application/json"))
    for k, v in (headers or {}).items():
        hdr_list.append((k.lower().encode("latin-1"), v.encode("latin-1")))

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
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
    }

    sent_once = False
    status_code = 500
    resp_headers: Dict[str, str] = {}
    chunks: List[bytes] = []

    async def receive():
        nonlocal sent_once
        if not sent_once:
            sent_once = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(app(scope, receive, send))
    return status_code, resp_headers, b"".join(chunks)


class TestSecurityRBACAndDualSignoff(unittest.TestCase):
    def test_secure_defaults_and_production_fail_fast(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            cfg = load_settings()
            self.assertEqual(cfg.host, "127.0.0.1")
            self.assertEqual(cfg.env, "development")
            self.assertNotIn("*", cfg.cors_origins)

        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="", auth_mode="auto").validate()
        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="short", auth_mode="auto").validate()
        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="a-very-strong-production-secret-key", cors_origins=["*"]).validate()

        valid_prod = AppSettings(
            env="production",
            host="127.0.0.1",
            api_key="a-very-strong-production-secret-key",
            session_secret="0123456789abcdef0123456789abcdef",
            cors_origins=["https://dispatch.example.com"],
        )
        self.assertEqual(valid_prod.validate(), [])

    def test_api_auth_cors_headers_and_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret = "aeroflow-dispatch-secret-2026"
            cfg = AppSettings(
                env="development",
                host="127.0.0.1",
                data_dir=str(tmp),
                cors_origins=["https://ops.example.com"],
                auth_mode="required",
                api_key=secret,
                allow_live_fetch=False,
                max_nodes_per_request=25,
                max_edges_per_request=50,
            )
            app = create_app(cfg)

            code, hdrs, body = asgi_request(app, "GET", "/api/health")
            self.assertEqual(code, 200)
            payload = json.loads(body)
            self.assertEqual(payload["node_count"], 17)
            self.assertEqual(payload["storage_engine"], "sqlite-wal")
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")

            code_unauth, _, _ = asgi_request(app, "GET", "/api/nodes")
            self.assertEqual(code_unauth, 401)

            code_ok, _, body_ok = asgi_request(app, "GET", "/api/nodes", headers={"Authorization": f"Bearer {secret}"})
            self.assertEqual(code_ok, 200)
            self.assertEqual(len(json.loads(body_ok)["nodes"]), 17)

            code_res, _, body_res = asgi_request(app, "GET", "/api/resilience/status", headers={"X-API-Key": secret})
            self.assertEqual(code_res, 200)
            self.assertGreaterEqual(len(json.loads(body_res)["providers"]), 4)

            _, hdrs_pref, _ = asgi_request(
                app, "OPTIONS", "/api/nodes",
                headers={"Origin": "https://ops.example.com", "Access-Control-Request-Method": "GET"},
            )
            self.assertEqual(hdrs_pref.get("access-control-allow-origin"), "https://ops.example.com")

            code_503, _, _ = asgi_request(app, "POST", "/api/data/sync/airports", headers={"X-API-Key": secret}, body={})
            self.assertEqual(code_503, 503)

    def test_rbac_separation_of_duties_and_ccar_121_663_dual_signoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            disp_tok = "token-dispatcher-secret-2026"
            capt_tok = "token-captain-secret-2026"
            view_tok = "token-viewer-secret-2026"
            cfg = AppSettings(
                env="production",
                host="127.0.0.1",
                data_dir=str(tmp),
                cors_origins=["https://dispatch.example.com"],
                auth_mode="required",
                session_secret="0123456789abcdef0123456789abcdef",
                users=(
                    RBACUser("disp01", "Duty Dispatcher A", "DISPATCHER", "CAAC-FD-88201", disp_tok),
                    RBACUser("pic01", "Capt. A. Chen", "CAPTAIN", "CAAC-ATPL-30119", capt_tok),
                    RBACUser("aud01", "Safety Auditor", "VIEWER", "AUD-01", view_tok),
                ),
                allow_live_fetch=False,
            )
            app = create_app(cfg)

            # 1. /api/auth/me resolves exact role
            c_me, _, b_me = asgi_request(app, "GET", "/api/auth/me", headers={"Authorization": f"Bearer {disp_tok}"})
            self.assertEqual(c_me, 200)
            self.assertEqual(json.loads(b_me)["role"], "DISPATCHER")

            # 2. VIEWER can read workflows but gets 403 on /api/execute
            c_wf, _, _ = asgi_request(app, "GET", "/api/workflows", headers={"Authorization": f"Bearer {view_tok}"})
            self.assertEqual(c_wf, 200)
            wf = json.loads((PROJECT_ROOT / "workflows" / "01_trunk_standard_zbaa_zsss.json").read_text(encoding="utf-8"))
            c_v_exec, _, _ = asgi_request(app, "POST", "/api/execute", headers={"Authorization": f"Bearer {view_tok}"}, body={"workflow": wf})
            self.assertEqual(c_v_exec, 403)

            # 3. DISPATCHER executes & persists GO release -> v1 DRAFT
            c_exec, _, b_exec = asgi_request(app, "POST", "/api/execute", headers={"Authorization": f"Bearer {disp_tok}"}, body={"workflow": wf})
            self.assertEqual(c_exec, 200)
            exec_data = json.loads(b_exec)
            audit_hash = exec_data["telemetry"]["audit_hash"]
            ofp_ui = exec_data["results"]["ofp"]["ui"]

            c_save, _, b_save = asgi_request(
                app, "POST", "/api/releases",
                headers={"Authorization": f"Bearer {disp_tok}"},
                body={
                    "workflow": wf,
                    "ofp_release": ofp_ui,
                    "provenance_ledger": exec_data["provenance_ledger"],
                    "audit_hash": audit_hash,
                    "reference_utc": exec_data["reference_utc"],
                },
            )
            self.assertEqual(c_save, 200)
            rel = json.loads(b_save)["release"]
            rid = rel["release_id"]
            self.assertEqual(rel["version"], 1)
            self.assertEqual(rel["status"], "DRAFT")

            # 4. CAPTAIN cannot sign BEFORE DISPATCHER (CCAR-121.663 sequence lock -> 400)
            c_early, _, _ = asgi_request(
                app, "POST", f"/api/releases/{rid}/signoff",
                headers={"Authorization": f"Bearer {capt_tok}"},
                body={"role": "CAPTAIN", "expected_audit_hash": audit_hash},
            )
            self.assertEqual(c_early, 400)

            # 5. DISPATCHER cannot spoof CAPTAIN role (RBAC Separation of Duties -> 403)
            c_spoof, _, _ = asgi_request(
                app, "POST", f"/api/releases/{rid}/signoff",
                headers={"Authorization": f"Bearer {disp_tok}"},
                body={"role": "CAPTAIN", "expected_audit_hash": audit_hash},
            )
            self.assertEqual(c_spoof, 403)

            # 6. DISPATCHER signs with valid audit_hash -> DISPATCHER_SIGNED
            c_ds, _, b_ds = asgi_request(
                app, "POST", f"/api/releases/{rid}/signoff",
                headers={"Authorization": f"Bearer {disp_tok}"},
                body={"role": "DISPATCHER", "expected_audit_hash": audit_hash, "remarks": "Verified IFR"},
            )
            self.assertEqual(c_ds, 200)
            self.assertEqual(json.loads(b_ds)["release"]["status"], "DISPATCHER_SIGNED")

            # 7. CAPTAIN with tampered audit_hash -> 400
            c_bad_hash, _, _ = asgi_request(
                app, "POST", f"/api/releases/{rid}/signoff",
                headers={"Authorization": f"Bearer {capt_tok}"},
                body={"role": "CAPTAIN", "expected_audit_hash": "0000tampered"},
            )
            self.assertEqual(c_bad_hash, 400)

            # 8. CAPTAIN co-signs -> JOINT_RELEASED with 2 cryptographic SHA-256 signatures
            c_cs, _, b_cs = asgi_request(
                app, "POST", f"/api/releases/{rid}/signoff",
                headers={"Authorization": f"Bearer {capt_tok}"},
                body={"role": "CAPTAIN", "expected_audit_hash": audit_hash, "remarks": "Concur"},
            )
            self.assertEqual(c_cs, 200)
            rel_final = json.loads(b_cs)["release"]
            self.assertEqual(rel_final["status"], "JOINT_RELEASED")
            self.assertEqual(len(rel_final["signoffs"]), 2)
            self.assertEqual(len(rel_final["signoffs"][0]["signature_sha256"]), 64)

            # 9. Persisted NO-GO release cannot be signed (fail-closed -> 400)
            wf_nogo = json.loads((PROJECT_ROOT / "workflows" / "02_mel_notam_storm_zbaa_zggg.json").read_text(encoding="utf-8"))
            _, _, b_ng = asgi_request(
                app, "POST", "/api/releases",
                headers={"Authorization": f"Bearer {disp_tok}"},
                body={"workflow": wf_nogo},
            )
            ng_rel = json.loads(b_ng)["release"]
            ng_id = ng_rel["release_id"]
            c_ng_sign, _, _ = asgi_request(
                app, "POST", f"/api/releases/{ng_id}/signoff",
                headers={"Authorization": f"Bearer {disp_tok}"},
                body={"role": "DISPATCHER", "expected_audit_hash": ng_rel["audit_hash"]},
            )
            self.assertEqual(c_ng_sign, 400)

            # 10. Audit events recorded in SQLite WAL
            c_ev, _, b_ev = asgi_request(app, "GET", "/api/audit/events", headers={"Authorization": f"Bearer {view_tok}"})
            self.assertEqual(c_ev, 200)
            events = json.loads(b_ev)["events"]
            self.assertGreaterEqual(len(events), 4)


class TestResilienceAndExternalAdapters(unittest.TestCase):
    def test_singleflight_coalescing_circuit_breaker_and_rate_limiter(self) -> None:
        sf = SingleflightGroup()
        call_count = 0
        lock = threading.Lock()

        def slow_work() -> str:
            nonlocal call_count
            with lock:
                call_count += 1
            time.sleep(0.08)
            return "SHARED_PAYLOAD"

        results: List[str] = []
        threads = [
            threading.Thread(target=lambda: results.append(sf.do("key1", slow_work)))
            for _ in range(10)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(call_count, 1)
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r == "SHARED_PAYLOAD" for r in results))
        self.assertEqual(sf.coalesced_count, 9)

        # Circuit Breaker transitions CLOSED -> OPEN -> HALF_OPEN -> CLOSED
        cb = CircuitBreaker("test_prov", failure_threshold=2, recovery_timeout_sec=0.05)

        def _boom() -> None:
            raise RuntimeError("upstream timeout")

        with self.assertRaises(RuntimeError):
            cb.call(_boom)
        with self.assertRaises(RuntimeError):
            cb.call(_boom)
        self.assertEqual(cb.state(), "OPEN")
        with self.assertRaises(CircuitOpenError):
            cb.call(lambda: "should_not_run")
        time.sleep(0.06)
        self.assertEqual(cb.state(), "HALF_OPEN")
        self.assertEqual(cb.call(lambda: "RECOVERED"), "RECOVERED")
        self.assertEqual(cb.state(), "CLOSED")

        # Token bucket rate limiter
        rl = TokenBucketRateLimiter("test_rl", capacity=2, refill_per_sec=0.1)
        rl.acquire(1.0)
        rl.acquire(1.0)
        from aeroflow.adapters.resilience import RateLimitExceededError
        with self.assertRaises(RateLimitExceededError):
            rl.acquire(1.0)

    def test_noaa_metar_taf_isigmet_and_open_meteo_8level_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = NOAAWeatherAdapter(ttl_sec=60)
            adapter.cache = DiskTTLCache("noaa_awc", cache_dir=Path(tmp))

            offline = adapter.fetch_station_weather(["ZBAA", "ZSSS"], allow_live=False)
            self.assertEqual(offline["provenance"]["status"], "UNAVAILABLE")

            sample_sigmets = [
                {
                    "isigmetId": 991,
                    "firId": "ZBPE",
                    "hazard": "TURB",
                    "base": 25000,
                    "top": 40000,
                    "rawSigmet": "ZBPE SIGMET 1 VALID 241500/241900 SEV TURB",
                    "coords": [
                        {"lat": 38.5, "lon": 116.5},
                        {"lat": 38.5, "lon": 118.5},
                        {"lat": 37.0, "lon": 118.5},
                    ],
                }
            ]
            with patch("aeroflow.adapters.noaa_awc.http_get_text", return_value=json.dumps(sample_sigmets)):
                sig = adapter.fetch_active_sigmets(allow_live=True, force_refresh=True)
                self.assertEqual(sig["provenance"]["status"], "OK")
                self.assertEqual(len(sig["sigmets"]), 1)
                self.assertEqual(sig["sigmets"][0]["hazard"], "TURB")

            # Open-Meteo 8-level 4D payload parsing
            om = OpenMeteoUpperAirAdapter(ttl_sec=60)
            om.cache = DiskTTLCache("open_meteo_gfs", cache_dir=Path(tmp))
            fixes = [{"ident": "VMB", "lat": 38.8, "lon": 117.1, "eta_offset_min": 20}, {"ident": "PIX", "lat": 32.8, "lon": 119.9, "eta_offset_min": 65}]
            ref = datetime(2026, 12, 24, 17, 0, tzinfo=timezone.utc)
            hourly_sample = {"time": ["2026-12-24T17:00", "2026-12-24T18:00"]}
            for hpa, t_val, ws_val in [(850, 4, 15), (700, -5, 25), (500, -20, 40), (400, -30, 55), (300, -44, 75), (250, -53, 95), (200, -57, 110), (150, -56, 90)]:
                hourly_sample[f"temperature_{hpa}hPa"] = [t_val, t_val]
                hourly_sample[f"wind_speed_{hpa}hPa"] = [ws_val, ws_val]
                hourly_sample[f"wind_direction_{hpa}hPa"] = [270, 270]
            with patch("aeroflow.adapters.open_meteo.http_get_text", return_value=json.dumps([{"hourly": hourly_sample}, {"hourly": hourly_sample}])):
                live_om = om.fetch_route_winds(fixes, cruise_fl=350, reference_utc=ref, allow_live=True, force_refresh=True, step_levels=[350, 370])
                self.assertEqual(live_om["provenance"]["status"], "OK")
                self.assertEqual(len(live_om["samples"]), 2)
                self.assertGreaterEqual(len(live_om["climb_profile"]), 3)
                self.assertIn("370", live_om["levels_by_fl"])

            # External NOTAM adapter fails closed when unconfigured
            notam_ad = ExternalNOTAMAdapter(ttl_sec=60)
            notam_ad.cache = DiskTTLCache("ais_notam", cache_dir=Path(tmp))
            with patch.dict("os.environ", {"AEROFLOW_NOTAM_API_URL": "", "AEROFLOW_FAA_CLIENT_ID": ""}, clear=False):
                unconf = notam_ad.fetch_notams(["ZBAA", "ZSSS"], allow_live=True)
                self.assertEqual(unconf["provenance"]["status"], "UNAVAILABLE")
                self.assertEqual(unconf["provenance"]["mode"], "UNCONFIGURED")


if __name__ == "__main__":
    unittest.main()

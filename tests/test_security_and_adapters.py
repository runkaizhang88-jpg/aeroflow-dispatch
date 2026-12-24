"""Security, CORS, API auth, deployment config, and external aviation adapter unit tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from aeroflow.adapters.base import DiskTTLCache
from aeroflow.adapters.noaa_awc import NOAAWeatherAdapter
from aeroflow.adapters.open_meteo import OpenMeteoUpperAirAdapter
from aeroflow.api.app import create_app
from aeroflow.config import AppSettings, load_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def asgi_request(
    app,
    method: str,
    path: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    """Minimal stdlib ASGI harness exercising FastAPI routes, auth dependencies, and middleware."""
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


class TestSecurityAndDeploymentConfig(unittest.TestCase):
    def test_secure_defaults_and_production_fail_fast(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            cfg = load_settings()
            self.assertEqual(cfg.host, "127.0.0.1")
            self.assertEqual(cfg.env, "development")
            self.assertNotIn("*", cfg.cors_origins)
            self.assertIn("http://127.0.0.1:8765", cfg.cors_origins)

        # Production without API key must fail fast
        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="", auth_mode="auto").validate()

        # Production with short key must fail fast
        with self.assertRaises(RuntimeError):
            AppSettings(env="production", api_key="short", auth_mode="auto").validate()

        # Production with wildcard CORS must fail fast
        with self.assertRaises(RuntimeError):
            AppSettings(
                env="production",
                api_key="a-very-strong-production-secret-key",
                cors_origins=["*"],
            ).validate()

        # Production with auth disabled must fail fast
        with self.assertRaises(RuntimeError):
            AppSettings(
                env="production",
                api_key="a-very-strong-production-secret-key",
                auth_mode="disabled",
            ).validate()

        # Valid production config passes with zero warnings
        valid_prod = AppSettings(
            env="production",
            host="127.0.0.1",
            api_key="a-very-strong-production-secret-key",
            cors_origins=["https://dispatch.example.com"],
        )
        self.assertEqual(valid_prod.validate(), [])

    def test_api_auth_cors_headers_and_limits(self) -> None:
        secret = "aeroflow-dispatch-secret-2026"
        cfg = AppSettings(
            env="development",
            host="127.0.0.1",
            cors_origins=["https://ops.example.com"],
            auth_mode="required",
            api_key=secret,
            allow_live_fetch=False,
            max_nodes_per_request=25,
            max_edges_per_request=50,
        )
        app = create_app(cfg)

        # Health endpoint is unauthenticated and emits security headers
        code, hdrs, body = asgi_request(app, "GET", "/api/health")
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["auth_required"])
        self.assertEqual(payload["node_count"], 14)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("cache-control"), "no-store")

        # Protected endpoints reject missing or wrong credentials with 401
        code_unauth, _, _ = asgi_request(app, "GET", "/api/nodes")
        self.assertEqual(code_unauth, 401)
        code_wrong, _, _ = asgi_request(app, "GET", "/api/nodes", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(code_wrong, 401)

        # Valid Bearer token succeeds
        code_ok, _, body_ok = asgi_request(
            app, "GET", "/api/nodes", headers={"Authorization": f"Bearer {secret}"}
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(len(json.loads(body_ok)["nodes"]), 14)

        # Valid X-API-Key header succeeds on provenance endpoint
        code_prov, _, body_prov = asgi_request(
            app, "GET", "/api/data/provenance", headers={"X-API-Key": secret}
        )
        self.assertEqual(code_prov, 200)
        prov_data = json.loads(body_prov)
        self.assertIn("registry_versions", prov_data)
        self.assertIn("airports_meta", prov_data)

        # CORS preflight honors explicit allowlist and rejects untrusted origins
        code_pref, hdrs_pref, _ = asgi_request(
            app,
            "OPTIONS",
            "/api/nodes",
            headers={
                "Origin": "https://ops.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(code_pref, 200)
        self.assertEqual(hdrs_pref.get("access-control-allow-origin"), "https://ops.example.com")

        _, hdrs_evil, _ = asgi_request(
            app,
            "OPTIONS",
            "/api/nodes",
            headers={
                "Origin": "https://untrusted.example.net",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertIsNone(hdrs_evil.get("access-control-allow-origin"))

        # Oversized workflow exceeds max_nodes_per_request -> 413
        big_wf = {"nodes": [{"id": f"n{i}", "type": "FlightSchedule"} for i in range(30)], "edges": []}
        code_413, _, _ = asgi_request(
            app,
            "POST",
            "/api/execute",
            headers={"X-API-Key": secret},
            body={"workflow": big_wf},
        )
        self.assertEqual(code_413, 413)

        # Live airport sync disabled -> 503
        code_503, _, _ = asgi_request(
            app,
            "POST",
            "/api/data/sync/airports",
            headers={"X-API-Key": secret},
            body={},
        )
        self.assertEqual(code_503, 503)


class TestExternalAviationAdapters(unittest.TestCase):
    def test_noaa_awc_adapter_parsing_and_fail_closed_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = NOAAWeatherAdapter(ttl_sec=60)
            adapter.cache = DiskTTLCache("noaa_awc", cache_dir=Path(tmp))

            # Offline mode returns explicit UNAVAILABLE and never fabricates weather
            offline = adapter.fetch_station_weather(["ZBAA", "ZSSS"], allow_live=False)
            self.assertEqual(offline["provenance"]["status"], "UNAVAILABLE")
            self.assertEqual(offline["stations"], {})

            # Mock live JSON payloads from NOAA AWC
            sample_metar = [
                {
                    "icaoId": "ZBAA",
                    "rawOb": "METAR ZBAA 241700Z 35012KT CAVOK 04/M06 Q1024 NOSIG",
                    "obsTime": 1798131600,
                    "fltCat": "VFR",
                },
                {
                    "icaoId": "ZSSS",
                    "rawOb": "METAR ZSSS 241700Z 02010KT 8000 SCT035 12/06 Q1018 NOSIG",
                    "obsTime": 1798131600,
                    "fltCat": "VFR",
                },
            ]
            sample_taf = [
                {
                    "icaoId": "ZSSS",
                    "rawTAF": "TAF ZSSS 241500Z 2418/2524 03010KT 8000 SCT030",
                    "issueTime": "2026-12-24T15:00:00Z",
                }
            ]

            def fake_get(url: str, timeout_sec: float = 10.0) -> str:
                if "/metar?" in url:
                    return json.dumps(sample_metar)
                if "/taf?" in url:
                    return json.dumps(sample_taf)
                raise AssertionError(f"Unexpected URL: {url}")

            with patch("aeroflow.adapters.noaa_awc.http_get_text", side_effect=fake_get):
                live = adapter.fetch_station_weather(["ZBAA", "ZSSS"], allow_live=True, force_refresh=True)
                self.assertEqual(live["provenance"]["status"], "OK")
                self.assertEqual(live["provenance"]["mode"], "LIVE")
                self.assertEqual(live["stations"]["ZBAA"]["metar"]["raw"], sample_metar[0]["rawOb"])
                self.assertEqual(live["stations"]["ZSSS"]["taf"]["raw"], sample_taf[0]["rawTAF"])

    def test_open_meteo_gfs_adapter_parsing_and_fail_closed_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = OpenMeteoUpperAirAdapter(ttl_sec=60)
            adapter.cache = DiskTTLCache("open_meteo_gfs", cache_dir=Path(tmp))
            fixes = [{"ident": "TOC", "lat": 38.0, "lon": 117.5}, {"ident": "WP1", "lat": 35.0, "lon": 119.5}]
            ref = datetime(2026, 12, 24, 17, 0, tzinfo=timezone.utc)

            offline = adapter.fetch_route_winds(fixes, cruise_fl=350, reference_utc=ref, allow_live=False)
            self.assertEqual(offline["provenance"]["status"], "UNAVAILABLE")
            self.assertEqual(offline["samples"], [])

            sample_payload = [
                {
                    "hourly": {
                        "time": ["2026-12-24T17:00"],
                        "temperature_400hPa": [-30.0],
                        "wind_speed_400hPa": [45.0],
                        "wind_direction_400hPa": [280.0],
                        "temperature_300hPa": [-44.0],
                        "wind_speed_300hPa": [70.0],
                        "wind_direction_300hPa": [275.0],
                        "temperature_250hPa": [-53.0],
                        "wind_speed_250hPa": [95.0],
                        "wind_direction_250hPa": [270.0],
                        "temperature_200hPa": [-57.0],
                        "wind_speed_200hPa": [110.0],
                        "wind_direction_200hPa": [268.0],
                    }
                }
                for _ in fixes
            ]

            with patch("aeroflow.adapters.open_meteo.http_get_text", return_value=json.dumps(sample_payload)):
                live = adapter.fetch_route_winds(fixes, cruise_fl=350, reference_utc=ref, allow_live=True, force_refresh=True)
                self.assertEqual(live["provenance"]["status"], "OK")
                self.assertEqual(len(live["samples"]), 2)
                self.assertTrue(-57.0 <= live["samples"][0]["oat_c"] <= -52.0)
                self.assertTrue(95.0 <= live["samples"][0]["wind_speed_kt"] <= 110.0)


if __name__ == "__main__":
    unittest.main()

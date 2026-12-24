# AeroFlow Dispatch

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-38bdf8.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/Engine-FastAPI-10b981.svg)](https://fastapi.tiangolo.com/)
[![Standard](https://img.shields.io/badge/Compliance-CCAR--121%20%2F%20ICAO%20Annex%206-f59e0b.svg)](#safety-invariants--regulatory-coverage)
[![License: MIT](https://img.shields.io/badge/License-MIT-cbd5e1.svg)](LICENSE)

**AeroFlow Dispatch** is a modular, directed-acyclic-graph (DAG) flight dispatch and operational flight planning (OFP) workstation engineered around fail-closed compliance gating, single-source weight truth, live public aviation data adapters with full provenance auditing, and provenance-aware incremental caching.

![AeroFlow Dispatch Studio](docs/screenshots/studio_overview.png)

---

## Core Architecture

Conventional flight dispatch systems couple weather parsing, performance curves, and regulatory checks inside opaque form pipelines. **AeroFlow Dispatch** decomposes operational flight planning into 14 single-responsibility, hot-reloadable DAG modules with deterministic audit trails:

| Subsystem | Design & Capability |
| :--- | :--- |
| **Strongly-Typed DAG Kernel** | Kahn topological sort, cycle detection, and strict aviation socket typing (`FLIGHT_TASK`, `AIRCRAFT`, `PAYLOAD_MANIFEST`, `WX_DATA`, `UPPER_AIR`, `NOTAM_DATA`, `ROUTE_NAV`, `ALTN_POLICY`, `FUEL_PLAN`, `LOADSHEET`, `COMPLIANCE`, `OFP_RELEASE`, `DIFF_REPORT`). |
| **Fail-Closed Safety Gates** | 11-point deterministic `ReleaseGate`: invalid, malformed, ICAO-mismatched, missing, or expired METAR/NOTAM/Upper-Air inputs never default to `CAVOK` and strictly force `NO-GO` (`DATA-VAL`). |
| **Single Weight Source of Truth** | Dedicated `PayloadManifest` node computes canonical ZFW, index, %MAC, and `manifest_hash` shared identically by `FuelPolicy` (iterative weight-to-burn convergence) and `WeightBalance` (`DATA-SYNC` verified). |
| **Dual Alternate Hard Gate** | Enforces CCAR-121.621/625/659 single and dual alternate policy: when destination is below landing minima or under marginal storm/ILS downgrade, requires two distinct, open, weather-valid alternates (`ALTN 1` + `ALTN 2`) and calculates fuel to the furthest governing alternate. |
| **Live Public Aviation Adapters** | Connects directly to NOAA/NWS Aviation Weather Center (live METAR/TAF), Open-Meteo GFS (live `400/300/250/200 hPa` upper-air winds & OAT), and OurAirports (real global aerodrome & bidirectional runway geometry). |
| **Provenance-Aware Merkle Cache** | Per-node cache signatures fold node type, plugin file mtime, params, upstream digests, dataset SHA-256 versions, 1-minute UTC freshness buckets, external refresh epochs, and post-execution provenance digests into the audit hash. |
| **Hardened Deployment & Auth** | Loopback-only default bind (`127.0.0.1`), explicit CORS allowlist (no wildcard `*`), timing-safe `Authorization: Bearer` / `X-API-Key` authentication, security headers, graph payload limits (`HTTP 413`), and production fail-fast startup validation. |

```mermaid
flowchart LR
  S["FlightSchedule (OurAirports)"] --> W["WeatherIngest (NOAA Live / Strict METAR)"]
  S --> U["UpperAirGrid (Open-Meteo GFS)"]
  S --> N["NOTAMFilter (AIS Screening)"]
  S --> A["AlternatePolicy (Single / Dual ALTN)"]
  S --> R["RouteNavlog (Spherical NAVLOG)"]
  W --> A
  N --> A
  U --> R
  AC["AircraftConfig"] --> M["MELDeviation (Stackable)"]
  M --> PM["PayloadManifest (Canonical ZFW)"]
  M --> U
  M --> R
  M --> F["FuelPolicy (Iterative)"]
  PM --> F
  R --> F
  A --> F
  M --> WB["WeightBalance (%MAC)"]
  PM --> WB
  F --> WB
  S & M & W & N & R & A & F & WB --> G["ReleaseGate (11-Point Fail-Closed)"]
  S & M & R & F & WB & G --> O["OFPBuilder (OFP, NAVLOG & Provenance)"]
  O --> D["ScenarioDiff (What-If)"]
```

---

## Real Public Data Sources & Provenance

Every external and reference dataset flows through `aeroflow/adapters/` and is stamped with `provider`, `mode`, `status`, `observed_at_utc`, `fetched_at_utc`, `dataset_version`, and `content_sha256` inside the OFP Provenance Ledger and DAG cache signature.

| Source | License / Terms | Data Type | Update Cadence & Reliability Policy |
| :--- | :--- | :--- | :--- |
| **NOAA / NWS Aviation Weather Center**<br>`https://aviationweather.gov/api/data/` | U.S. Government Work (**Public Domain**) | Real-time global **METAR / SPECI** & **TAF** bulletins with official observation timestamps | Batched single-request polling with custom User-Agent & 300 s cache TTL; never fabricates weather on outage (`UNAVAILABLE` / `EXPIRED` -> `NO-GO`). |
| **Open-Meteo Weather API (GFS)**<br>`https://api.open-meteo.com/v1/forecast` | **CC BY 4.0** (Attribution required; non-commercial free tier up to 10k req/day; commercial/self-hosted supported) | Global synoptic **400 / 300 / 250 / 200 hPa** upper-air winds (kt) & temperatures aloft (°C) | 6-hourly NWP assimilation; `(u, v)` vector interpolation to cruise FL & track wind projection (`+tailwind / -headwind`). |
| **OurAirports Open Data**<br>`https://ourairports.com/data/` | **Public Domain** | Global aerodrome WGS-84 coordinates, elevations, bidirectional runway ends (`LE/HE`), true headings, lengths, surfaces | Synced locally to `data/airports/airports.json` with SHA-256 version digest; on-demand resync via `POST /api/data/sync/airports`. |
| **Reference Airframe / MEL / NOTAM** | Repository MIT Reference Baselines | Representative airframe envelopes (`B737-800`, `A320-214`, `C919-STD`), ATA MEL catalog, and ICAO Annex 15 NOTAM screening (`B)/C)` windows) | Version-hashed in `data/`; modularly replaceable with certified airline AFM/FCOM, ARINC 424, and authorized AIS/FAA NOTAM feeds. |

---

## Quick Start

### 1. Install Dependencies (Python 3.10+)

```bash
pip install -r requirements.txt
```

### 2. Launch Dispatch Studio

```bash
python3 run.py
```

By default, the server binds strictly to `127.0.0.1:8765` with explicit loopback CORS origins. Open `http://127.0.0.1:8765` in a browser (no frontend build step required).

### 3. Run Verification Suite

```bash
python3 -m unittest discover -s tests -v
```

---

## Production Configuration & Security Hardening

Configure runtime security posture via environment variables (`aeroflow/config.py`):

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AEROFLOW_ENV` | `development` | Set to `production` to enforce strict API authentication, disable `/docs`, and block insecure CORS. |
| `AEROFLOW_HOST` | `127.0.0.1` | Bind address. Keep loopback behind a TLS reverse proxy (Nginx/Caddy/Envoy) in production. |
| `AEROFLOW_PORT` | `8765` | Listening port (falls back to `PORT` if set). |
| `AEROFLOW_AUTH_MODE` | `auto` | `auto` (required in production or whenever `AEROFLOW_API_KEY` is set), `required`, or `disabled` (blocked in production). |
| `AEROFLOW_API_KEY` | `""` | Shared secret verified in constant time via `Authorization: Bearer <key>` or `X-API-Key: <key>` (must be ≥ 16 chars in production). |
| `AEROFLOW_CORS_ORIGINS` | `http://127.0.0.1:8765,http://localhost:8765` | Comma-separated explicit allowed origins (wildcard `*` is rejected in production). |
| `AEROFLOW_ALLOW_LIVE_FETCH` | `true` | Set to `false` for fully air-gapped / deterministic offline execution. |
| `AEROFLOW_MAX_NODES` / `AEROFLOW_MAX_EDGES` | `200` / `500` | Request graph size caps (`HTTP 413` on overflow). |

Example hardened startup:

```bash
AEROFLOW_ENV=production \
AEROFLOW_API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
AEROFLOW_CORS_ORIGINS="https://dispatch.example.com" \
python3 run.py
```

---

## Safety Invariants & Regulatory Coverage

- **Fail-Closed Data Integrity (`DATA-VAL`)**: Rejects empty, malformed, ICAO-mismatched, missing-timestamp, future-skewed, or stale METARs (`age > max_age_min`), unavailable NOTAM feeds, and unavailable live upper-air grids.
- **Single Weight Coupling (`DATA-SYNC`)**: `PayloadManifest` feeds both `FuelPolicy` and `WeightBalance`; `ReleaseGate` verifies identical `manifest_hash` and `zfw_kg`.
- **Single & Dual Alternate Policy (`CCAR-121.621 / 121.625 / 121.659`)**: Evaluates 1-2-3 exemption, 1-facility (`+120 m / +1600 m`) vs 2-facility (`+60 m / +800 m`) minima, NOTAM ILS/runway closures, dual alternate designation (`ALTN 1` + `ALTN 2`), and furthest governing alternate fuel.
- **Fuel Policy (`CCAR-121.659 / AC-121-FS-136 / ICAO Annex 6`)**: Fixed-point weight-adjusted calculation of Taxi, Trip, Contingency (`10%` or `5%` with 5-minute floor), Alternate, 30-minute Final Reserve, and Extra fuel.
- **Weight & Balance (`CCAR-121.693 / IATA AHM 560`)**: Zone/hold Index-to-%MAC trim, stabilizer trim recommendation, structural/MEL limiting weight detection, and CG polygon verification across `ZFW`, `TOW`, and `LW`.

---

## Repository Layout

```text
aeroflow-dispatch/
├── aeroflow/
│   ├── adapters/        # Live public data adapters (NOAA AWC, Open-Meteo GFS, OurAirports) + TTL cache
│   ├── api/             # Hardened FastAPI app factory, Bearer/X-API-Key auth, security headers
│   ├── engine/          # DAG kernel: typed sockets, plugin registry, provenance-cached runner, auto-layout
│   ├── physics/         # ISA atmosphere, geodesy, strict METAR/wind vectoring, iterative burn, W&B
│   ├── nodes/           # 14 single-responsibility pluggable dispatch modules
│   ├── config.py        # Runtime security & deployment settings
│   └── data_store.py    # Version-hashed dataset loaders
├── data/
│   ├── aircraft/        # Airframe performance & CG envelopes (B737-800, A320-214, C919-STD)
│   ├── airports/        # Synced OurAirports global commercial hubs & runway geometry
│   └── mel/             # ATA-structured MEL dispatch deviation catalog
├── workflows/           # 4 built-in workflows (Live NOAA+GFS, deterministic trunk, dual-ALTN storm, What-If)
├── web/                 # Zero-build studio UI (HTML, Vanilla CSS, Vanilla JS, OFP/Provenance/Auth modals)
├── tests/               # Physics, DAG safety invariants, security/auth/CORS, and adapter tests
├── run.py               # Server entrypoint
└── pyproject.toml       # Project metadata
```

---

## Data Attribution, Disclaimer & License

- **NOAA / NWS Aviation Weather Center**: Real-time METAR and TAF bulletins (U.S. Government Public Domain).
- **Open-Meteo.com**: Synoptic upper-air pressure-level wind and temperature forecasts derived from national weather models including NOAA NCEP GFS, licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- **OurAirports**: Global airport and runway reference geometry (Public Domain).

> **Operational Disclaimer**: Built for aviation systems engineering, operational simulation, and dispatch software architecture research. Public weather, airport geometry, and built-in airframe reference models are **not certified for live commercial air navigation or legal flight release**.

Licensed under the [MIT License](LICENSE).

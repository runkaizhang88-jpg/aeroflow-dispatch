# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning Engine (`v3.0.0`)**

AeroFlow Dispatch is an enterprise, node-based Directed Acyclic Graph (DAG) flight dispatch and Operational Flight Planning (OFP) workstation engineered around **CCAR-121**, **ICAO Annex 6**, **ICAO Doc 4444**, **ICAO GRF**, and **ARINC 424 / 633** operational principles.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v3.0.0`)

### 1. Bidirectional Coupled Kernel & Deterministic Reproducibility
- **Closed-Loop Coupled Convergence (`aeroflow/engine/coupled_solver.py`)**: Automatically iterates the physical dispatch loop (`RouteNavlog ↔ RunwayPerf ↔ FuelPolicy ↔ WeightBalance`) until `|ΔTOW| ≤ 25 kg`, feeding actual converged takeoff weight back into multi-flap/Flex/V-speed calculations and weight-dependent step-climb optimization, and outputting exact payload reduction recommendations (`recommended_payload_reduction_kg`) when runway-limited.
- **Code-Hash-Pinned Merkle Cache & Audit Hash**: Every plugin file (`aeroflow/nodes/*.py`), core physics/engine kernel (`kernel_sha256`), Python runtime version, dataset snapshot SHA-256, and external provenance digest is folded into cache keys and the release `audit_hash`. Hot-reload is strictly locked (`403`) in production (`AEROFLOW_ALLOW_HOT_RELOAD=false`).
- **Exact Boundary Cache Expiration & Shared What-If Snapshots**: Weather and NOTAM nodes emit `_cache_valid_until_utc` so time-sensitive caches expire at exact METAR staleness or TAF transition boundaries; parallel `ScenarioDiff` branches share an execution-scoped `external_snapshot` to prevent upstream API amplification.

### 2. 4D Airspace, China Metric RVSM, ARINC 424 & 9-Level GFS
- **4D Minimum-Cost Track (MCT) & Auto-Avoidance**: Evaluates wind components, Cost Index time cost, Conditional Routes (CDR), and ICAO Doc 9082 FIR overflight navigation charges across parallel corridors (`W40/A461/B208` vs `G204/W55`, `A461/W45` vs `W19`, `NOPAC` vs `PACOTS`). Automatically reroutes around active 4D restricted airspace and live NOAA SIGMET volumes (`lat/lon` + FL vertical band + waypoint ETA window) with antimeridian-safe geometry.
- **China CAAC Metric RVSM & WMM-2025**: Automatically resolves semicircular China mainland metric RVSM levels (`8900m–12500m`, `300m` separation, e.g., `S1070 / FL351`), flags international metric-to-imperial transitions, and converts True Track to Magnetic Track using WMM-2025 declination (`TT/MT`).
- **ARINC 424 / CIFP Importer & 28-Day AIRAC Validator**: Parses pipe-delimited and 132-column ARINC 424 records (`EA/D/ER/PD/PE` with `IF/TF/CF/DF/RF` path terminators) via `POST /api/data/import/arinc424` into atomic SQLite WAL snapshots, validated against 28-day AIRAC cycles.
- **9-Level 4D Upper-Air Profile (`850–100 hPa`)**: Pulls synoptic pressure surfaces from FL050 to FL530 with 4D space-time `(u, v)` vector interpolation, vertical wind shear CAT risk (`kt/kft`), and WMO tropopause flight level estimation.

### 3. GRF Runway Performance, 3-Scenario ETOPS CFS & Dynamic In-Flight CG
- **ICAO GRF (`RWYCC 0–6`) & Takeoff V-Speeds**: Models Field Length, 2nd-Segment OEI Climb (`≥ 2.4%`), Obstacle Net Clearance, `VMBE` Brake Energy, and Tire Speed limits with Clearway/Stopway (`CWY/SWY`), Packs/Anti-Ice bleed penalties, automatic multi-flap optimization (`FLAP 1 / 5 / 15`), Assumed Temperature (`Flex`) derate, and `V1 / VR / V2` speeds. `RWYCC 0` (wet ice / nil braking) triggers a hard non-overridable `NO-GO`.
- **3-Scenario ETOPS CFS & High-Altitude Oxygen Escape**: Computes dynamic energy OEI drift-down ceiling (`CCAR-121.191`), compares all three ETOPS Critical Fuel Scenarios (`OEI Drift-Down`, `All-Engine FL100 Depressurization`, `OEI + FL100 Depressurization` + 15-min hold + missed approach + anti-ice), and verifies high-altitude plateau oxygen escape endurance (`MORA > 14,000 ft`).
- **Fuel Economics & Dynamic Multi-Tank CG**: Supports tail-specific `DOW/DOI` & airframe `Performance Factor (PF%)`, `3% ERA`, `Isolated Aerodrome (2h)`, `CCAR-121.631 Redispatch`, economic **Fuel Tankering**, ULD/hold structural floor-load limits, landing gear retraction index shift, and continuous `ZFW -> TOW -> MID-CRUISE -> LW` center-to-wing CG envelope verification.

### 4. CCAR-121 Operational Loop, ICAO Doc 4444 FPL & Flight Following
- **16-Point Fail-Closed Release Gate**: Enforces data validity, single-source ZFW sync, RVSM/PBN, NOTAM Q-code + E-item free-text NLP (daily schedules, military exercises, WIP, aircraft exemptions), 4D hazards, wind limits, CCAR-121.617 Takeoff Alternate, asymmetric TAF (`BECMG` deterioration-start / improvement-end, role-differentiated `TEMPO`/`PROB30`), multi-segment RVR, single/dual Destination Alternate, ETP/CFS/O2, MEL/CDL (A/B/C/D calendar expiry, mutual conflict matrix, `(O)/(M)` procedures), fuel capacity, ULD/structural/runway mass limits, dynamic CG, `RWYCC 0`, and `VAA/TCA/SWXA` + AIRAC currency.
- **Downstream Filing & Post-Departure Monitoring**: Compiles standard **ICAO Doc 4444 FPL (`Items 3–19`)**, **AFTN** filing messages, and **ACARS** cockpit dispatch uplinks; enforces release delay auto-expiry (`valid_until_utc`); and provides in-flight **Flight Following** EFOB delta & redispatch tracking (`POST /api/releases/{id}/flight-follow`).

### 5. Enterprise Security, Ed25519 PKI & Observability
- **Non-Repudiable Ed25519 PKI Dual Sign-Off**: `DISPATCHER -> CAPTAIN` joint release (`CCAR-121.663`) and `CHIEF_DISPATCHER` audited overrides (strictly restricted to feed/advisory gates; hard physical gates are non-overridable) are signed with role-isolated Ed25519 asymmetric keypairs + TSA timestamp digests and independently verified on every read to detect database tampering.
- **PBKDF2 Auth, Revocable Expiring Session JWTs & Multi-Tenancy**: Supports `POST /api/auth/login`, `POST /api/auth/revoke` (JTI revocation ledger), 5-tier RBAC (`ADMIN`, `CHIEF_DISPATCHER`, `DISPATCHER`, `CAPTAIN`, `VIEWER`), and strict `airline_id` tenant isolation.
- **Versioned Migrations & Prometheus Metrics**: Forward-migrated SQLite WAL persistence (`001`–`003`) with PostgreSQL/Redis/OIDC configuration hooks, `X-Request-ID` correlation headers, and `GET /metrics` Prometheus exposition.

### 6. Interactive 2D Geographic Dispatch Chart & Automated Verification
- **Strict TypeScript Studio (`frontend/`)**: Interactive pan/zoom **2D Geographic Dispatch Chart** (`frontend/src/geo_chart.ts`) with antimeridian-safe projection, ATS airways, WMO meteorological wind barbs, 4D SIGMET & restricted airspace polygons, ETOPS/alternate range circles, hover tooltips, Vertical Flight Profile SVG, and ICAO FPL / PKI / Flight Following modals.
- **92 Automated Tests**: 85 backend tests (`tests/`) covering physics, 4D MCT, GRF/CFS/CG, CCAR-121 rules, PKI tamper detection, concurrent signoff races, multi-tenancy, and 4-airframe commercial benchmarks (`B737-800`, `A320-214`, `C919-STD`, `B787-9`), plus 7 Node `node:test` frontend unit tests (`frontend/tests/dispatch_ui.test.ts`).

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (typecheck + 7 unit tests + bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all 85 backend tests (offline deterministic mode)
AEROFLOW_ALLOW_LIVE_FETCH=false python3 -m unittest discover -s tests -v

# Start workstation server (http://127.0.0.1:8765)
python3 run.py
```

### Production Container Deployment (Non-Root, Read-Only Rootfs)
```bash
cp .env.example .env
# Configure AEROFLOW_USERS_JSON or AEROFLOW_API_KEY and AEROFLOW_SESSION_SECRET in .env
docker compose up --build -d
```

---

## Key API Endpoints

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Runtime posture, kernel SHA-256, schema migration versions |
| `GET` | `/metrics` | Prometheus text exposition telemetry |
| `POST` | `/api/auth/login` / `/api/auth/revoke` | PBKDF2/API-Key login -> expiring JWT + JTI revocation |
| `POST` | `/api/execute` | Deterministic DAG execution + closed-loop coupled convergence |
| `POST` | `/api/data/import/arinc424` | Parse & persist ARINC 424 / CIFP records into SQLite WAL |
| `POST` | `/api/data/sync/airports` / `navaids` | Concurrency-safe OurAirports catalog sync into SQLite WAL |
| `POST` | `/api/releases` | Archive versioned OFP snapshot with `audit_hash` & `code_manifest` |
| `GET` | `/api/releases/{id}/fpl` | Export ICAO Doc 4444 FPL (`Items 3–19`), AFTN & ACARS uplink |
| `POST` | `/api/releases/{id}/override` | `CHIEF_DISPATCHER` Ed25519-signed audited feed/advisory override |
| `POST` | `/api/releases/{id}/signoff` | `CCAR-121.663` Ed25519 PKI `DISPATCHER -> CAPTAIN` dual sign-off |
| `POST` | `/api/releases/{id}/flight-follow` | Record in-flight position/EFOB & compute redispatch advisory |

---

## Data Sources, Licensing & Operational Disclaimer

- **METAR, TAF & International SIGMETs**: NOAA / NWS Aviation Weather Center (`aviationweather.gov`, Public Domain).
- **9-Level 4D Upper-Air Winds, Shear & Tropopause**: Open-Meteo GFS API (`open-meteo.com`, CC BY 4.0 — commercial or self-hosted endpoints configurable via `AEROFLOW_OPEN_METEO_URL` / `AEROFLOW_OPEN_METEO_API_KEY`).
- **Aerodrome, Runway & Navaid Geometry**: OurAirports (`ourairports.com`, Public Domain) supplemented by ARINC 424 / CIFP import.
- **Operational Disclaimer**: All aerodynamic, performance, navigation, and regulatory modules are engineering reference implementations and are **not certified** for operational air navigation, air traffic filing, or legal commercial flight dispatch release.

## License

MIT License. See [LICENSE](LICENSE).

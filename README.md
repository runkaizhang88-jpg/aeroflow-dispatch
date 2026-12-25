# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning (OFP) Workstation (`v2.0.0`)**

AeroFlow Dispatch is a deterministic, directed-acyclic-graph (DAG) flight planning and dispatch release engine aligned with **CCAR-121 / ICAO Annex 6 / ARINC 424 / ARINC 633**. Every operational discipline—airframe limits, stackable MEL deviations, live NOAA METAR/TAF/SIGMET ingestion, 8-level 4D GFS winds aloft, ICAO Q-code NOTAM screening, Dijkstra ATS airway routing, ETP/OEI drift-down, takeoff & landing runway performance, step-climb & redispatch fuel optimization, unified payload & CG envelope verification, and 14-point fail-closed compliance gating—runs as an isolated, hot-reloadable plugin node with provenance-bound caching and SQLite WAL dual sign-off persistence.

![AeroFlow Dispatch Studio v2.0](docs/screenshots/studio_overview.png)

---

## Core Engineering Capabilities (`v2.0.0`)

### 1. Aviation Physics & Flight Profile Modeling
- **ATS Airway Network & Procedures (`RouteNavlog`)**: Dijkstra shortest-path routing across published trunk waypoints, VOR/DME fixes, ATS airways (`W40`, `A461`, `B208`, `W45`, `G212`, `B213`, `A326`, `A593`, `R220`, `NOPAC`, `J501`, `Q1`), SID/STAR constraints, and MORA terrain floors.
- **ETP, ETOPS & OEI Drift-Down**: Antimeridian-safe wind-adjusted Equal Time Point (ETP) calculation across adequate enroute diversion pairs, ETOPS-120/180 time verification, Critical Fuel Scenario (CFS) check, and One-Engine-Inoperative (OEI) drift-down ceiling clearance (`>= MORA + 2000 ft`).
- **8-Level 4D Winds Aloft & Live SIGMET Intersections (`UpperAirGrid`)**: Samples 8 synoptic pressure levels (`850 / 700 / 500 / 400 / 300 / 250 / 200 / 150 hPa`) interpolated in 4D `(lat, lon, FL, ETA)` covering climb, cruise, step-climb, and descent phases, paired with live NOAA International SIGMET & restricted airspace 2D polygon-segment collision detection.
- **Takeoff & Landing Runway Performance (`RunwayPerf`)**: Computes operational MTOW (`min(Structural, MEL, Field Length, 2nd-Segment OEI Climb Gradient, Obstacle Clearance)`) and operational MLW (`min(Structural, MEL, Landing Field Length, Approach Climb)`) across `DRY`, `WET`, `COMPACTED_SNOW`, and `STANDING_WATER` surfaces with density altitude, slope, and NOTAM LDA overrides.
- **Step-Climb & Cost Index Fuel Optimization (`FuelPolicy`)**: Evaluates optimal `+2000 ft` step-climb altitude transitions using multi-level 4D winds, iteratively solves weight-dependent fuel burn to convergence, and shares a single canonical ZFW & `manifest_hash` from `PayloadManifest` with `WeightBalance`.

### 2. CCAR-121 / ICAO Annex 6 Regulatory Compliance
- **14-Point Fail-Closed Release Gate (`ReleaseGate`)**: Invalid, malformed, ICAO-mismatched, expired, or unavailable weather/NOTAM/upper-air feeds strictly block release (`DATA-VAL FAIL -> NO-GO`).
- **Strict ICAO TAF Temporal Windows**: Parses `FM`, `BECMG`, `TEMPO`, `PROB30`, and `PROB40` groups and evaluates worst-case minima across `ETA ± 1h` for destination and alternates.
- **ICAO Annex 15 Q-Code NOTAM Screening**: Decodes Q-lines (`QMRLC`, `QICXX`, `QILAS`, `QRTCA`, etc.), automatically filters expired windows against `reference_utc`, and propagates ILS outages, runway closures, and LDA reductions into minima and runway performance.
- **Full Operational Scenarios**:
  - **CCAR-121.617** Takeoff Alternate enforcement when departure minima fall below landing minimums.
  - **CCAR-121.621 / 121.625** 1-2-3 Rule, single/dual alternate activation, and governing furthest-alternate fuel calculation.
  - **CCAR-121.631** Redispatch / Reclearance contingency optimization on long-haul missions.
  - **RVSM (`FL290–FL410`) & PBN (`RNAV5 / RNAV1 / RNP1 / RNP4`)** capability validation coupled with MEL degradation (`MEL-34-11-01`, `MEL-34-36-01`).

### 3. Production Architecture, RBAC & Resilience
- **SQLite WAL Persistence (`aeroflow/storage/db.py`)**: Persists immutable versioned OFP releases, atomic `dataset_snapshots` (eliminating local JSON write races and supporting read-only container root filesystems), and an append-only `audit_events` log under `AEROFLOW_DATA_DIR`.
- **RBAC & CCAR-121.663 Joint-Responsibility Dual Sign-Off**: Role-based authentication (`ADMIN | DISPATCHER | CAPTAIN | VIEWER`) enforces strict separation of duties and sequential dual sign-off (`DISPATCHER` -> `CAPTAIN`) cryptographically bound via SHA-256 to the exact DAG `audit_hash`. `NO-GO` releases are hard-blocked from sign-off.
- **External Provider Resilience (`aeroflow/adapters/resilience.py`)**: Per-provider **Singleflight** request coalescing, **Circuit Breaker** (`CLOSED / OPEN / HALF_OPEN`), and **Token-Bucket Rate Limiter**, plus configurable commercial/self-hosted endpoints (`AEROFLOW_OPEN_METEO_URL`, `AEROFLOW_OPEN_METEO_API_KEY`, `AEROFLOW_NOTAM_API_URL`).

### 4. Strict TypeScript Workbench & Containerized Delivery
- **Modular Strict TypeScript Frontend (`frontend/src/*.ts`)**: Type-checked via `tsc --noEmit` (`strict: true`) and bundled with `esbuild` to `web/dist/app.js`. Includes an SVG **Vertical Flight Profile Chart** (Cruise, Step-Climb, OEI Drift-Down, MORA floor, ETP marker), `RunwayPerf` card, Provider Resilience telemetry panel, and Versioned Releases & Dual Sign-Off drawer.
- **Multi-Stage Hardened Docker Image**: Non-root `aeroflow` user, read-only container rootfs (`read_only: true` in `docker-compose.yml`), persistent `/var/lib/aeroflow` volume, and `/api/health` liveness check.

---

## Modular Plugin Inventory (15 Nodes)

| Category | Node Type | Role |
| :--- | :--- | :--- |
| **Inputs** | `AircraftConfig`, `FlightSchedule`, `PayloadManifest` | Airframe limits (B737-800, A320-214, C919-STD, B787-9), mission task (ALTN2, T/O ALTN, Redispatch, PBN), unified ZFW/CG manifest |
| **Modifiers** | `MELDeviation` | Stackable ATA MEL penalties (ceiling, burn, MTOW/MLW, wet-runway ban, Non-RVSM, Non-RNP1, ETOPS ban) |
| **Environment** | `WeatherIngest`, `UpperAirGrid`, `NOTAMFilter` | Live NOAA METAR/TAF + ETA±1h windows, 8-level 4D GFS + live NOAA ISIGMETs, ICAO Q-code NOTAM & pluggable AIS API |
| **Navigation & Policy** | `AlternatePolicy`, `RouteNavlog` | CCAR-121.617/621/625 alternate gates, Dijkstra ATS airway routing, Step-Climb, ETP/OEI drift-down, SIGMET/restricted polygon check |
| **Performance & Fuel** | `RunwayPerf`, `FuelPolicy`, `WeightBalance` | Field-length/2nd-seg/obstacle/contaminated MTOW & MLW, iterative fuel + Redispatch, dynamic CG envelope & trim |
| **Release & Analysis** | `ReleaseGate`, `OFPBuilder`, `ScenarioDiff` | 14-point fail-closed gate, ARINC 633 OFP + vertical profile + NAVLOG, parallel What-If delta comparison |

---

## Live Public Data Sources & Attribution

| Data Category | Provider | License / Terms | Operational Role |
| :--- | :--- | :--- | :--- |
| Surface METAR, TAF & International SIGMETs | **NOAA / NWS Aviation Weather Center** (`aviationweather.gov`) | U.S. Government Public Domain | Real-time terminal minima, ETA±1h forecasts, convective/turbulence/icing SIGMET polygons |
| 8-Level 4D Pressure-Level Winds & OAT | **Open-Meteo** (`open-meteo.com`, NOAA GFS model) | **CC BY 4.0** (free tier non-commercial `<= 10k req/day`; commercial/self-hosted configurable via `AEROFLOW_OPEN_METEO_URL`) | Climb, cruise, step-climb, and descent wind/temperature profiles |
| Aerodrome, Runway & Navaid Geometry | **OurAirports** (`ourairports.com`) | Public Domain | Global hub coordinates, runway lengths/headings, VOR/DME navaid snapshots (atomic SQLite sync) |
| NOTAM Feed | **ICAO Q-Code Parser + Pluggable FAA/AIS Adapter** | Configurable API (`AEROFLOW_NOTAM_API_URL`) | Fail-closed when unconfigured; decodes ICAO Q-lines & validity windows |

> **Operational Disclaimer**: AeroFlow Dispatch uses open-access public aviation datasets and engineering performance models for research, simulation, and workflow prototyping. It is **not** a certified Flight Planning System (FPS) or legal dispatch release authority.

---

## Quick Start

### Local Development
```bash
pip install -r requirements.txt
python3 run.py
```
Open the server URL (`http://127.0.0.1:8765` by default). To rebuild the strict TypeScript frontend after modifying `frontend/src/*.ts`:
```bash
cd frontend
npm ci
npm run check
```

### Production Container Deployment (Docker Compose)
```bash
cp .env.example .env
# Edit .env to configure AEROFLOW_USERS_JSON (RBAC roles) or AEROFLOW_API_KEY, and AEROFLOW_CORS_ORIGINS
docker compose up --build -d
```

---

## Verification & Commercial OFP Benchmarks

Run the full 29-test automated suite (physics, 15-node DAG invariants, CCAR-121 rules, RBAC separation of duties, CCAR-121.663 dual sign-off, Singleflight/CircuitBreaker resilience, and commercial OFP reference benchmarks across `B737-800`, `A320-214`, `C919-STD`, and `B787-9`):

```bash
AEROFLOW_ALLOW_LIVE_FETCH=false python3 -m unittest discover -s tests -v
cd frontend && npm run check
```

---

## License

Released under the [MIT License](LICENSE).

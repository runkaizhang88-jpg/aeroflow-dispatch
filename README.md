# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning Engine (`v4.0.0`)**

AeroFlow Dispatch is an enterprise, node-based Directed Acyclic Graph (DAG) flight dispatch and Operational Flight Planning (OFP) workstation engineered around **CCAR-121**, **ICAO Annex 3 / 6 / 14 / 15**, **ICAO Doc 4444**, **ICAO GRF**, **AIXM 5.1**, and **ARINC 424-20 / 633-3** operational standards.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v4.0.0`)

### 1. BADA 4 / OEM SCAP Performance, ICAO eTOD & Anti-Oscillation Coupled Solver
- **EUROCONTROL BADA 4.x TEM & OEM SCAP Interface (`aeroflow/physics/performance_models.py`)**: Replaces simplified drag/climb formulas with BADA 4 Total-Energy-Model (TEM) polynomial drag polars, thrust lapse rates, and multi-segment OEI climb gradients (`B737-800`, `A320-214`, `C919-STD`, `B787-9`), plus an **OEM SCAP** binary/JSON certified performance package loader (`perf_model_certified` provenance flag).
- **ICAO Annex 15 eTOD Obstacles, Segmented Runway Slope & Annex 14 ACR/PCR**: Evaluates multi-segment OEI Net Flight Path obstacle clearance inside the ICAO lateral funnel (`±(90m + 0.125·D)`) via binary-search RTOW, computes takeoff-weighted segmented runway slopes, and enforces **ACR/PCR** pavement strength compatibility (`PCR-PAV` hard non-overridable gate).
- **Hybrid Discrete-Branch + Under-Relaxed Aitken Coupled Solver (`aeroflow/engine/coupled_solver.py`)**: Eliminates non-convex fixed-point limit-cycle oscillation at discrete state boundaries (step-climb switching, multi-flap switching, runway-limited payload reduction) by locking discrete branches and applying under-relaxed Aitken Δ² acceleration until `|ΔTOW| ≤ 25 kg`.
- **Temperature-Dependent Fuel Volume, Combined Hold Bending & Dynamic Trim Tank**: Models Jet A-1 density variation (`ρ(T)`) to detect hot-fuel volumetric tank limits (`volume_limited`), enforces narrowbody/widebody combined hold limits and fuselage linear running-load bending envelopes, and simulates widebody horizontal-stabilizer **Trim Tank** aft transfer during cruise and forward return prior to TOD (`TOW → TOC → MID → TOD → LW`).

### 2. Full-Network Time-Dependent 4D A* ATM, ARINC 424-20 & Dynamic Redispatch DP
- **Time-Dependent 4D A* / Label-Setting Router (`aeroflow/physics/navigation.py`)**: Replaces static corridor lookup with a full-network 4D graph search over multi-mesh ATS airways, evaluating waypoint ETA-dependent wind vectors, Cost Index time cost, **RAD** (Route Availability Document) FL rules, dynamic **CDR** opening windows, **ATFM / CTOT** sector congestion delays, ICAO Doc 9082 FIR overflight fees, and joint 4D lateral + vertical hazard avoidance.
- **China CAAC Metric RVSM & WMM-2025**: Resolves semicircular China mainland metric RVSM levels (`8900m–12500m`, `300m` separation, e.g. `S1070 / FL351`), flags metric-to-imperial transitions, and computes WMM-2025 True/Magnetic track (`TT/MT`).
- **ARINC 424-20 Complete Parser (`aeroflow/physics/arinc424.py`)**: Parses `EA/D/ER/PD/PE` plus **`PF` Instrument Approaches & RNP AR** across **all 15 Path & Terminators** (`IF, TF, CF, DF, RF, AF, CA, VA, VI, CI, FM, VM, HM, HF, HA`) to compute exact SID/STAR/Approach and missed-approach geometry & fuel.
- **Dynamic CCAR-121.631 / B044 Redispatch DP Optimizer (`aeroflow/physics/performance.py`)**: Sweeps all feasible enroute waypoints as candidate Decision Points (DP) to minimize total block fuel while balancing contingency reduction against DP → Destination-1 diversion margins.

### 3. Statutory ICAO Annex 3 WAFS GRIB2, AIXM 5.1 Digital NOTAM & GRF SNOWTAM
- **Pure-Python WMO GRIB Edition 2 Binary Decoder & PCHIP Vertical Profile (`aeroflow/adapters/wafs_grib2.py`)**: Decodes binary 0.25° WAFC London/Washington **WAFS GRIB2** streams (Sections 0–8, Template 5.0 simple packing, UGRD/VGRD/TMP/EDR CAT/Icing grids) via `AEROFLOW_WAFS_GRIB2_PATH`. Applies Fritsch-Carlson **Monotone Cubic Hermite (PCHIP)** vertical interpolation to preserve sharp jet-stream shear maxima and WMO tropopause inversions without linear smearing or Runge overshoot. Clearly segregates `STATUTORY_WAFS_GRIB2` from advisory `OPEN_METEO_GFS_ADVISORY`.
- **Deterministic AIXM 5.1 Digital NOTAM State Machine (`aeroflow/physics/aixm_notam.py`)**: Evaluates structured AIXM 5.1 XML `TEMPDELTA` / `BASELINE` timeslices for Airport/Runway closures, ILS/NAVAID unserviceability, and Airspace activation without NLP ambiguity.
- **ICAO 2021 GRF SNOWTAM / RCR Decoder (`aeroflow/physics/snowtam.py`)**: Parses standard GRF Runway Condition Reports (`RWYCC` thirds, `%` coverage, depth `mm`, contaminant descriptors), cross-verifies against the ICAO RCAM matrix with fail-closed downgrade, and feeds directly into `RunwayPerf` (`RWYCC 0` triggers hard `NO-GO`).
- **Zero-Silent-False-Negative Ambiguity Gate (`NTM-AMB`)**: Unstructured free-text NOTAMs containing complex multi-window schedules, conditional exemptions, or unparsed operational hazards never silently pass; they fail closed (`requires_manual_verification = true`) until reviewed and overridden with audit trace by a `CHIEF_DISPATCHER`.

### 4. Enterprise Persistence, X.509 CA PKI / RFC 3161 TSA, OIDC & OCC Closed Loop
- **Dual-Dialect Storage (PostgreSQL + SQLite WAL) & Distributed Redis Coordination (`aeroflow/storage/backend.py`, `aeroflow/adapters/distributed_cache.py`)**: Transparently switches between single-node SQLite WAL and multi-replica **PostgreSQL** (`AEROFLOW_DATABASE_URL`, with `pg_advisory_xact_lock` per `airline_id` and forward migrations `001`–`004`), paired with a native RESP2 **Redis** distributed lock, shared cache, and rate-limiter coordinator (`AEROFLOW_REDIS_URL`).
- **X.509 v3 CA Chain, Live CRL/OCSP & RFC 3161 TSA (`aeroflow/security/pki.py`)**: Issues Root CA → Issuing CA → End-Entity signer certificates with `content_commitment` (non-repudiation) key usage, enforces live X.509 CRL & RFC 6960 OCSP revocation checks on every sign-off and audit read, embeds cryptographic **RFC 3161 Time-Stamp Tokens** (local TSA or external `AEROFLOW_RFC3161_TSA_URL`), and exposes an HSM/KMS provider boundary (`local_software_ca | pkcs11_hsm | aws_kms | gcp_kms`).
- **Enterprise OIDC / JWKS SSO & Secret-Mounted RBAC (`aeroflow/security/oidc.py`)**: Verifies asymmetric `RS256`, `ES256`, and `EdDSA` OIDC Bearer tokens against configured JWKS (`AEROFLOW_OIDC_ISSUER`, `AEROFLOW_OIDC_AUDIENCE`, `AEROFLOW_OIDC_JWKS_JSON`), alongside `AEROFLOW_USERS_FILE` secret mounts, revocable PBKDF2 session JWTs, 5-tier RBAC, and `airline_id` tenant isolation.
- **OCC Closed-Loop Integration (`aeroflow/occ/arinc633.py`, `aeroflow/storage/db.py`)**:
  - **Bidirectional ARINC 633-3 XML** export (`GET /api/releases/{id}/arinc633`) and inbound schema validation (`POST /api/occ/arinc633/import`) alongside ICAO Doc 4444 FPL (`Items 3–19`), AFTN, and ACARS uplink.
  - **DCS Last Minute Changes (LMC)** (`POST /api/occ/dcs/lmc`): updates mass/underload in-envelope or automatically spawns an **Amended Release** (`parent_release_id`, `amendment_seq + 1`) requiring fresh X.509 co-signatures when threshold or limits are exceeded.
  - **M&E Dynamic MEL/CDL Work Orders** (`GET/POST /api/occ/me/work-orders`): registers tail-specific open defects and automatically flags active pre-departure releases as `AMENDMENT_REQUIRED`.
  - **ACARS OOOI & ADS-B Event Bus** (`POST /api/occ/telemetry/oooi`, `POST /api/occ/telemetry/adsb`, `GET /api/occ/events`): drives operational flight lifecycle transitions (`PLANNED → RELEASED → OUT_BLOCK → AIRBORNE → LANDED → IN_BLOCK`) and automated nearest-fix Flight Following with off-track and EFOB delta alerts.

### 5. Interactive 2D Geographic Dispatch Studio & Automated Verification
- **Strict TypeScript Studio (`frontend/`)**: Pan/zoom **2D Geographic Dispatch Chart** (antimeridian-safe projection, ATS airways, WMO wind barbs, 4D SIGMET & restricted airspace polygons, ETOPS rings), Vertical Flight Profile SVG, **ICAO FPL & ARINC 633-3 XML** viewer, **X.509 / OCSP / RFC 3161** verification badges, and **ACARS OOOI / DCS LMC** live OCC controls.
- **107 Automated Tests**: 100 backend tests (`tests/`) covering BADA4/SCAP, eTOD/ACR-PCR, anti-oscillation solver, 4D A* RAD/ATFM/CDR, ARINC 424-20 PF + 15 path terminators, dynamic DP sweep, WMO GRIB2 + PCHIP, AIXM 5.1, GRF SNOWTAM, X.509 CRL/OCSP + RFC 3161, OIDC JWKS, OCC closed loop, concurrency, and 4-airframe commercial benchmarks, plus 7 Node `node:test` frontend unit tests.

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (typecheck + 7 unit tests + bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all 100 backend tests (offline deterministic mode)
AEROFLOW_ALLOW_LIVE_FETCH=false python3 -m unittest discover -s tests -v

# Start workstation server (http://127.0.0.1:8765)
python3 run.py
```

### Production Container Deployment (Non-Root, Read-Only Rootfs)
```bash
cp .env.example .env
# Configure OIDC JWKS or AEROFLOW_USERS_FILE and AEROFLOW_SESSION_SECRET in .env

# Single-node SQLite WAL deployment:
docker compose up --build -d

# Multi-replica enterprise stack with PostgreSQL 16 + Redis 7:
docker compose --profile enterprise up --build -d
```

---

## Key API Endpoints

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Runtime posture, kernel SHA-256, storage backend (`sqlite`/`postgresql`), Redis & OIDC status, migrations `001–004` |
| `GET` | `/metrics` | Prometheus text exposition telemetry |
| `POST` | `/api/auth/login` / `/api/auth/revoke` | PBKDF2/API-Key login → expiring JWT + JTI revocation (or direct OIDC Bearer JWT) |
| `POST` | `/api/execute` | Deterministic DAG execution + Hybrid Discrete-Branch Aitken coupled convergence |
| `POST` | `/api/data/import/arinc424` | Parse & persist ARINC 424-20 (`EA/D/ER/PD/PE/PF`) records into database snapshot |
| `POST` | `/api/data/sync/airports` / `navaids` | Concurrency-safe OurAirports catalog sync into persistent snapshot |
| `POST` | `/api/releases` | Archive versioned OFP snapshot with `audit_hash` & `code_manifest` |
| `GET` | `/api/releases/{id}/fpl` | Export ICAO Doc 4444 FPL (`Items 3–19`), AFTN & ACARS uplink |
| `GET` | `/api/releases/{id}/arinc633` | Export bidirectional **ARINC 633-3 FlightPlan XML** (with X.509 sign-off block) |
| `POST` | `/api/occ/arinc633/import` | Parse & validate inbound **ARINC 633-3 XML** FlightPlan |
| `POST` | `/api/releases/{id}/override` | `CHIEF_DISPATCHER` X.509-signed audited feed/advisory override (incl. `NTM-AMB`) |
| `POST` | `/api/releases/{id}/signoff` | `CCAR-121.663` X.509 + RFC 3161 TSA `DISPATCHER → CAPTAIN` dual sign-off |
| `GET` / `POST` | `/api/pki/ca-bundle` / `/api/pki/revoke-cert` | Export X.509 Root/Issuing CA + CRL bundle; revoke compromised signer certificates |
| `POST` | `/api/occ/dcs/lmc` | Ingest DCS Last Minute Change; auto-spawn **Amended Release** if out of tolerance |
| `GET` / `POST` | `/api/occ/me/work-orders` | Register & query tail-specific M&E dynamic MEL/CDL defect work orders |
| `POST` | `/api/occ/telemetry/oooi` / `adsb` | Ingest ACARS OOOI milestones & ADS-B telemetry for automated Flight Following |
| `GET` | `/api/occ/events` | Audit trail of all OCC integration events (DCS, M&E, ACARS, ADS-B, ARINC 633) |

---

## Data Sources, Licensing & Certification Boundary

- **Statutory Upper-Air (Optional Operator Feed)**: ICAO Annex 3 WAFS GRIB2 0.25° binary streams (`AEROFLOW_WAFS_GRIB2_PATH`, WAFC London / WAFC Washington) — requires operator SADIS / WIFS subscription.
- **Advisory Upper-Air Fallback**: Open-Meteo GFS API (`open-meteo.com`, CC BY 4.0; commercial/self-hosted endpoint configurable via `AEROFLOW_OPEN_METEO_URL` / `AEROFLOW_OPEN_METEO_API_KEY`). Explicitly flagged `ADVISORY` when WAFS GRIB2 is absent.
- **METAR, TAF & International SIGMETs**: NOAA / NWS Aviation Weather Center (`aviationweather.gov`, Public Domain).
- **Aerodrome, Runway & Navaid Baseline**: OurAirports (`ourairports.com`, Public Domain) supplemented by ARINC 424-20 import and reference eTOD/PCR runway surveys (`AIRPORT_RUNWAY_SURVEY_DB`).
- **Operational & Certification Disclaimer**: All BADA 4 TEM parameters, OEM SCAP loaders, eTOD/PCR runway surveys, WAFS GRIB2/AIXM 5.1 decoders, and software X.509 CA/TSA modules are engineering reference implementations and integration interfaces. Legal commercial dispatch release requires operator-licensed OEM SCAP/AFM data, certified AIRAC/eTOD aeronautical databases, statutory WAFC/AIS feeds, and FIPS 140-3 HSM-backed CA / accredited RFC 3161 TSA credentials.

## License

MIT License. See [LICENSE](LICENSE).

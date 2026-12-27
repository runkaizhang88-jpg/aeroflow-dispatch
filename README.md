# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning Engine (`v4.1.0`)**

AeroFlow Dispatch is an enterprise, node-based Directed Acyclic Graph (DAG) flight dispatch, Operational Flight Planning (OFP), and in-flight operational monitoring workstation engineered around **CCAR-121**, **ICAO Annex 3 / 6 / 14 / 15**, **ICAO Doc 4444**, **ICAO GRF**, **AIXM 5.1**, and **ARINC 424-20 / 633-3** operational standards.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v4.1.0`)

### 1. Real-Time SSE Streaming DAG Kernel & Anti-Oscillation Coupled Solver
- **Cancelable SSE Streaming Execution (`POST /api/execute/stream`, `aeroflow/engine/runner.py`)**: Streams live per-node lifecycle frames (`start`, `node_start`, `node_done`, `node_error`, `coupled_iteration`, `final`) over Server-Sent Events with client-disconnect cancellation (`ExecutionCancelledError`), configurable stream timeout (`AEROFLOW_STREAM_TIMEOUT_SEC`), and bounded FIFO Merkle cache (`MAX_NODE_CACHE_ENTRIES = 512`).
- **Hybrid Discrete-Branch + Under-Relaxed Aitken Coupled Solver (`aeroflow/engine/coupled_solver.py`)**: Eliminates non-convex fixed-point limit-cycle oscillation at discrete state boundaries (`RouteNavlog ↔ RunwayPerf ↔ FuelPolicy ↔ WeightBalance`) until `|ΔTOW| ≤ 25 kg`.
- **EUROCONTROL BADA 4.x TEM, OEM SCAP, ICAO eTOD & ACR/PCR (`aeroflow/physics/performance_models.py`, `takeoff_landing.py`)**: Polynomial drag polars, thrust lapse, multi-segment OEI Net Flight Path binary-search RTOW inside the ICAO lateral funnel (`±(90m + 0.125·D)`), segmented runway slope weighting, directional **displaced threshold** (`dest_displaced_threshold_m` deducted from landing LDA only, preserving takeoff TORA), **ACR/PCR** pavement hard gate (`PCR-PAV`), multi-flap auto-selection, Flex temperature, `V1/VR/V2`, Jet A-1 density/volume limits, combined hold bending, and widebody **Trim Tank** dynamic CG transfer.

### 2. Composable In-Flight Monitoring & Multi-Criteria Diversion Nodes (17 Modules)
- **`FlightWatch` (`aeroflow/nodes/flight_watch.py`)**: Interpolates aircraft position, altitude, wind, and EFOB along the exact **4D ATS navlog segments** (antimeridian-safe), enforces **ICAO Annex 6 §4.3.7 / CCAR-121.657** `NOMINAL → MINIMUM FUEL → MAYDAY FUEL` fuel states, monitors live destination minima (RVR/visibility/ceiling) and **Redispatch DP** reclearance feasibility.
- **`DivertDecision` (`aeroflow/nodes/divert_decision.py`)**: Strictly aligned with `FlightWatch` criteria; evaluates planned alternates, ETP enroute alternates, user candidates, and nearby registry aerodromes from live 4D position across **fuel reachability** (including OEI `+16%` & FL100 depressurization `+34%` emergency burn multipliers), **runway length & ACR/PCR**, **NOTAM runway closure / ILS U/S degradation**, and **weather minima**, producing a ranked table and explicit directive (`CONTINUE` / `DIVERT → ICAO` / `MAYDAY_NEAREST_SUITABLE`).
- **6 Built-In Preset Scenarios (`workflows/`)**: Including `05_inflight_watch_and_divert_drill.json` for end-to-end pre-flight dispatch + mid-flight diversion drills.

### 3. Full-Network Time-Dependent 4D A* ATM, ARINC 424-20 & Dynamic Redispatch DP
- **Time-Dependent 4D A* / Label-Setting Router (`aeroflow/physics/navigation.py`)**: Full-network ATS graph search evaluating waypoint ETA wind vectors, Cost Index time cost, **RAD** FL rules, dynamic **CDR** opening windows, **ATFM / CTOT** sector delays, ICAO Doc 9082 FIR overflight fees, China CAAC Metric RVSM (`8900m–12500m`), WMM-2025 magnetic variation, and 4D lateral/vertical hazard avoidance.
- **Complete ARINC 424-20 Parser (`aeroflow/physics/arinc424.py`)**: Supports `EA/D/ER/PD/PE` + **`PF` Instrument Approaches & RNP AR** across **all 15 Path & Terminators** (`IF, TF, CF, DF, RF, AF, CA, VA, VI, CI, FM, VM, HM, HF, HA`) with missed-approach fuel.
- **Dynamic CCAR-121.631 / B044 Redispatch DP Optimizer (`aeroflow/physics/performance.py`)**: Sweeps all feasible enroute waypoints to find the minimum-block-fuel Decision Point.

### 4. Statutory WAFS GRIB2, AIXM 5.1 Digital NOTAM, GRF SNOWTAM & METAR Precision
- **Pure-Python WMO GRIB2 Decoder & PCHIP Vertical Profile (`aeroflow/adapters/wafs_grib2.py`)**: Decodes 0.25° WAFC London/Washington binary GRIB2 streams (`AEROFLOW_WAFS_GRIB2_PATH`) with Fritsch-Carlson monotone PCHIP vertical interpolation preserving sharp jet cores and WMO tropopause inversions (`STATUTORY_WAFS_GRIB2` vs advisory GFS).
- **AIXM 5.1 Digital NOTAM State Machine & ICAO GRF SNOWTAM/RCR (`aixm_notam.py`, `snowtam.py`, `notam.py`)**: Deterministic XML timeslice parsing, RCAM cross-verification with fail-closed downgrade into `RunwayPerf`, and zero-silent-false-negative `NTM-AMB` gate for ambiguous free-text NOTAMs.
- **Strict Fail-Closed METAR/TAF Parser (`metar.py`, `taf.py`)**: Enforces timestamp freshness, `VRB` variable-wind conservative uncertainty advisory (`WND-LIM WARN` when `VRB ≥ 6 kt`, zero artificial headwind credit), compound weather codes (`SHRASN`, `SQ`, `BLSN`, `BCFG`), multi-segment RVR, and asymmetric TAF `BECMG` / role-differentiated `TEMPO` / `PROB30`.

### 5. Enterprise Persistence, X.509 CA PKI / RFC 3161 TSA, OIDC & OCC Closed Loop
- **PostgreSQL + SQLite WAL & Redis Coordination (`storage/backend.py`, `adapters/distributed_cache.py`)**: Transparent SQLite WAL / PostgreSQL (`pg_advisory_xact_lock`, migrations `001–004`) and native RESP2 Redis distributed locks, shared cache, and atomic rate limiting.
- **X.509 v3 CA Chain, Live CRL/OCSP, RFC 3161 TSA & OIDC JWKS (`security/pki.py`, `security/oidc.py`)**: Root → Issuing → Signer certificates with `content_commitment` non-repudiation bit, live CRL/OCSP revocation enforcement, cryptographic RFC 3161 Time-Stamp Tokens, HSM/KMS provider boundary, `RS256/ES256/EdDSA` OIDC JWKS verification, and `AEROFLOW_USERS_FILE` secret mounts.
- **OCC Closed Loop (`occ/arinc633.py`, `storage/db.py`)**: Bidirectional **ARINC 633-3 XML** export/import, **ICAO Doc 4444 FPL / AFTN / ACARS**, **DCS LMC** auto-spawning Amended Releases, **M&E** dynamic MEL/CDL work orders, and **ACARS OOOI / ADS-B** lifecycle & Flight Following event bus.

### 6. Interactive TypeScript Studio, Power-User Canvas UX & Automated Verification
- **Strict TypeScript Studio (`frontend/`)**: Live SSE per-node execution pulsing & progress bar, **floating right-click context menus** (canvas & node cards: duplicate, disconnect, delete, auto-layout), **`Tab` / `Ctrl+K` / double-click** ranked quick-search overlay with keyboard `↑`/`↓`/`Enter`, pan/zoom **2D Geographic Dispatch Chart**, Vertical Flight Profile SVG, CG Envelope SVG, inline `FlightWatch` & `DivertDecision` instruments, and FPL / ARINC 633 / X.509 / OCC modals.
- **115 Automated Tests**: 105 backend unit & integration tests (`tests/`) + 10 Node `node:test` frontend unit tests (`frontend/tests/dispatch_ui.test.ts`), verified in GitHub Actions across Node 22 and Python 3.11 / 3.12.

---

## CCAR-121 / ICAO Annex Regulatory Traceability Matrix

| Regulation / Standard | AeroFlow Module Implementation | Engineering Boundary / Assumptions |
| :--- | :--- | :--- |
| **CCAR-121.189 / 191 / 195** | BADA 4.x TEM drag/thrust, ICAO eTOD lateral-funnel OEI NFP binary-search RTOW, segmented slope, directional displaced-threshold LDA, CWY/SWY, multi-flap, Flex, V-speeds | Reference BADA 4 parameters & eTOD runway surveys; legal dispatch requires OEM SCAP package (`oem_scap_package`) and certified AIP eTOD |
| **ICAO Annex 14 (GRF & ACR/PCR)** | SNOWTAM RCR decoder + RCAM fail-closed downgrade, RWYCC 0–6 (`RWYCC 0` hard `NO-GO`), ACR/PCR overload concession (`PCR-PAV` hard gate) | Reference airport PCR catalog; operator AIP PCR & live SNOWTAM feed required in production |
| **CCAR-121.617 / 619 / 621 / 625** | Takeoff alternate, 1-2-3 rule, asymmetric TAF (`BECMG`/`TEMPO`/`PROB30`), multi-segment RVR, single/dual destination alternate hard gates | Minima follow standard CAT I/II tables; operator OpsSpecs (C055/C070) thresholds configurable per carrier |
| **CCAR-121.631 / B044 / 121.657** | Weight-iterative trip fuel, 5%/3% ERA/10% contingency, isolated aerodrome 2h, dynamic Redispatch DP sweep, tankering, Jet A-1 `ρ(T)` volumetric limit, 3-scenario ETOPS CFS | Reference 4-airframe profiles (`B737-800`, `A320-214`, `C919-STD`, `B787-9`); tail-specific AFM burn curves recommended for fleet rollout |
| **ICAO Annex 6 §4.3.7** | Composable `FlightWatch` & `DivertDecision` nodes + ACARS OOOI / ADS-B Flight Following: aligned `MINIMUM FUEL` / `MAYDAY FUEL` & multi-criteria diversion scoring | Diversion weather checks live/cached `wx_data` and marks unqueried nearby aerodromes explicitly |
| **ICAO Annex 3 / Annex 15** | Pure-Python WMO GRIB2 0.25° decoder + PCHIP vertical profile; AIXM 5.1 Digital NOTAM state machine; fail-closed `NTM-AMB` ambiguity gate; VRB wind advisory | Statutory WAFS requires operator SADIS/WIFS GRIB2 stream (`AEROFLOW_WAFS_GRIB2_PATH`); Open-Meteo fallback is explicitly flagged `ADVISORY` |
| **CCAR-121.663 / 121.695** | X.509 v3 Root→Issuing→EE non-repudiation (`content_commitment`) dual sign-off, live CRL/OCSP, RFC 3161 TSA, immutable release lineage & DCS LMC amendments | Default software CA/TSA for turnkey verification; production legal non-repudiation requires FIPS 140-3 HSM/KMS and accredited external RFC 3161 TSA |

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (typecheck + 10 unit tests + bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all 105 backend tests (offline deterministic mode)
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
| `POST` | `/api/execute` | Deterministic synchronous DAG execution + Hybrid Aitken coupled convergence |
| `POST` | `/api/execute/stream` | **Cancelable SSE streaming DAG execution** (live per-node + coupled iteration telemetry) |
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

## License

MIT License. See [LICENSE](LICENSE).

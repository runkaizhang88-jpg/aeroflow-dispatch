# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning Engine (`v7.0.0`)**

AeroFlow Dispatch is an enterprise, node-based Directed Acyclic Graph (DAG) flight dispatch, Operational Flight Planning (OFP), and in-flight operational monitoring workstation engineered around **CCAR-121 / CCAR-25**, **ICAO Annex 3 / 6 / 14 / 15**, **ICAO Doc 4444**, **ICAO GRF**, **AIXM 5.1**, **ARINC 424-20 / 633-3**, **IATA AHM 517/518**, and **RTCA DO-200B** operational standards.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v7.0.0`)

### 1. Runway-End Performance, CCAR-25 3-Curve Unbalanced Field Length & Coupled Solver
- **Runway-End Survey DB & CCAR-25.109/113 3-Curve Takeoff Solver (`aeroflow/physics/performance_models.py`, `takeoff_landing.py`)**: Composite `(ICAO, RunwayIdent)` runway-end database (36R vs 18L independent TORA/TODA/ASDA/LDA, directional slopes, eTOD Area 2a/2b obstacles, PCR; zero fake `GENERIC_SCREEN` fallback; unsurveyed runways fail closed in production); aircraft-specific flap tables (`CONF_1F/2/3`, `FLAP_1/5/15`, `FLAP_5/15/20`); numerical ground-roll integration for AEO/OEI/ASD (2.0 s recognition + wet reverse credit) outputting `[V1_min, V1_max]`; `PerformanceEngineAdapter` ABC (`OpenTEMAdapter` vs `SCAPSubprocessAdapter`).
- **2,000-ft Climb/Descent, 1.3g Buffet OPT/MAX FL, ETOPS Leg Integration, Track-Normal DEM Plateau O2 & 3-Envelope W&B (`performance.py`, `dem.py`, `weight_balance.py`)**: Altitude-step climb/descent integration, aerodynamic 1.3g buffet ceiling, leg-by-leg ETOPS 3-scenario CFS wind/icing integration, offline 5 NM **perpendicular track-normal ±10 NM corridor** DEM bidirectional depressurization escape ETP solver (forward vs turnback), DEST_1 weather-gated B044 Redispatch, independent `zfw_envelope` / `tow_envelope` / `lw_envelope` verification, and **IATA AHM 517/518 Loadsheet & LDM** export.
- **ARINC 424-20+ 132-Byte Parser, AIRAC Dual-Cycle Cutover, Company Routes, Item D NOTAM & Persistent AFTN (`arinc424.py`, `notam.py`, `storage/db.py`)**: Full 132-byte record parser (`EA/D/DB/ER/PG/PC/PD/PE/PF/UC/UR/AS`), zero-downtime `ACTIVE/STAGED` AIRAC cutover with runtime **RTCA DO-200B CRC32/SHA-256** verification, ATMB Company Routes + Great-Circle Corridor pruning, ICAO NOTAM Item D composite time windows, and DB-persisted tenant-isolated AFTN/AMHS `FILED -> ACK/REJ/MAN/CTOT` state machine with automatic OCC recompute alerts.
- **Live-Wired 5-Level OpsSpecs, Per-Crew Part P FDTL, EFB Pre-Flight Safety Gates, Hash-Chained WORM & Bounded Worker Queue (`rules/`, `workers/`, `storage/worm.py`, `integrity/do200b.py`)**: DB-persisted 5-level OpsSpecs engine with statutory lower/upper bounds wired directly into `FuelPolicyNode` and `ReleaseGateNode`; per-crewmember CCAR-121 Part P FDTL (2D reporting-hour × sectors table, 7d/28d/365d caps, acclimatization, Fail-Closed in production and High-Plateau/RNP AR) wired into `CREW-LEG`; DB-persisted EFB packages blocking `NO-GO` and unsigned `DRAFT` releases plus hard `FUEL_SHORTFALL_BLOCKED` gate when `measured_fob_kg < block_fuel_kg`; automatic cross-release SHA-256 hash-chained WORM sealing on `JOINT_RELEASED` (`LOCAL_DEV_READONLY_HASH_CHAIN` or fail-closed real `boto3` S3 Object Lock `COMPLIANCE`); `connect_tenant` RLS on all tenant DB paths; TTL-bounded `DispatchJobQueue` wired into `/api/execute/stream` with honest mode reporting (`/api/system/integrity`); and Sargent V&V suite separating deterministic repeatability from external FCOM/FPPM reference validation.
- **Pydantic v2 Port Contracts & Hybrid Coupled Solver (`aeroflow/contracts/ports.py`, `aeroflow/engine/runner.py`, `coupled_solver.py`)**: Every DAG node output is schema-validated at runtime; post-convergence LRU cache commit guarantees bit-identical `audit_hash` across cold and warm replays.
- **Open TEM Performance, ICAO eTOD & ACR/PCR (`aeroflow/physics/performance_models.py`, `takeoff_landing.py`)**: Reference Total-Energy Model (`OPEN_TEM_POLAR`, tropopause-clamped ISA) + optional OEM SCAP import, fail-closed OEI Net Flight Path binary-search RTOW (returns `0 kg` / `NO-GO` when empty aircraft cannot clear obstacles — zero artificial floor clamping), segmented slope, separated `TORA` vs displaced-threshold `LDA`, CCAR-121.195 dispatch landing factors (60% dry / 115% wet) separated from arrival GRF LDTA, DEP & DEST ACR/PCR hard gate (`PCR-PAV`), multi-flap auto-selection, Flex temperature, `V1/VR/V2`, Jet A-1 density/volume limits, and airframe-accurate Trim Tank gating (`has_trim_tank`).

### 2. 18-Point Fail-Closed CCAR-121 Gate & 4D RK2 Fuel Integration
- **18 Statutory Fail-Closed Checks (`aeroflow/nodes/release_gate.py`)**: Mandatory `RunwayPerf` and `NOTAMFilter` inputs; hard `NO-GO` on departure low-visibility takeoff (`WX-DEP-LVTO`), body TAF below destination minima (`WX-DEST`), TAF forecast wind breach, expired AIRAC, infeasible obstacle/climb/landing RTOW, destination ACR/PCR breach, and CCAR-121 Part P crew FDP/rest/qualification (`CREW-LEG`).
- **4D Leg-by-Leg Variable-Mass Fuel Integration (`aeroflow/physics/performance.py`)**: RK2 midpoint variable-mass burn along the full 4D ATS navlog (`4D_LEG_VARIABLE_MASS`) with true 2D vector wind projection, directed one-way airways, mainland-China-only Metric RVSM (`ZB/ZG/ZH/ZJ/ZL/ZP/ZS/ZU/ZW/ZY`) with cross-border `FL351 ↔ FL350` transition, exact 28-day AIRAC epoch math (14-cycle years accurate), and dynamic CCAR-121.631 / B044 Redispatch DP sweep.
- **ATMB / IFPS-Compliant ICAO Doc 4444 FPL (`aeroflow/physics/icao_fpl.py`)**: Metric/imperial Item 15 speed/level groups (`KxxxxSxxxx` / `NxxxxFxxx`), Item 19 excluded from routine AFTN FPL body (stored in supplementary fields), plus `DLA`, `CNL`, and `CHG` AFTN message generators.

### 3. Composable In-Flight Monitoring & Multi-Criteria Diversion (17 Modules)
- **`FlightWatch` (`aeroflow/nodes/flight_watch.py`)**: Tracks 4D ATS navlog trajectory (or live OCC `ACARS OOOI / ADS-B` telemetry via `release_id`), enforces **ICAO Annex 6 §4.3.7 / CCAR-121.657** `NOMINAL → MINIMUM FUEL → MAYDAY FUEL`, monitors destination minima and Redispatch DP reclearance.
- **`DivertDecision` (`aeroflow/nodes/divert_decision.py`)**: Strictly aligned with `FlightWatch`; evaluates planned/ETP/nearby aerodromes across fuel reachability, runway length & ACR/PCR, NOTAM runway closure / ILS U/S, and weather minima (sorting unverified weather below verified aerodromes).

### 4. Statutory WAFS GRIB2, AIXM 5.1 Digital NOTAM, GRF SNOWTAM & METAR/TAF Precision
- **WMO GRIB2 Decoder & PCHIP Vertical Profile (`aeroflow/adapters/wafs_grib2.py`)**: Pure-Python Template 5.0 decoder with bit-exact WMO 32-bit Sign-Magnitude coordinates (Southern/Western Hemispheres) and S→N / N→S scan modes, optional `eccodes` bridge for Template 5.40 JPEG2000, and Fritsch-Carlson monotone PCHIP vertical interpolation (`STATUTORY_WAFS_GRIB2` vs advisory GFS).
- **XXE-Safe AIXM 5.1 Digital NOTAM & GRF SNOWTAM (`aixm_notam.py`, `snowtam.py`, `notam.py`)**: Multi-feature AIXM expansion (no truncation), per-airport flight exposure window overlap checks, multi-runway partial vs full closure distinction, and fail-closed `NTM-AMB` ambiguity gate.
- **Hardened METAR/TAF Parser (`metar.py`, `taf.py`)**: Strips `RMK` tails before weather/visibility/wind extraction, parses ICAO Annex 3 compound weather (`+FZRA`, `+TSGR`, `-RASN`), preserves `TEMPO`/`PROB40` independently from `BECMG_IMPROVED`, and enforces ETA TAF wind/minima for legs > 2h.

### 5. Server-Authoritative Persistence, X.509 PKI, PostgreSQL RLS, Redis & OCC Closed Loop
- **Server-Authoritative `POST /api/releases` (`aeroflow/api/app.py`)**: Restricted to `DISPATCHER / CHIEF_DISPATCHER / ADMIN`; validates all 10 mandatory CCAR-121 DAG nodes, re-executes the workflow server-side, and rejects tampered client `decision` or `audit_hash` with HTTP 400.
- **Dual-Person PKI & Historical Audit (`security/pki.py`, `storage/db.py`)**: X.509 v3 Root → Issuing → Signer CA chain (`SOFTWARE_X509_CA_LOCAL` honestly reported unless hardware signer registered), dual-person enforcement (same `signer_id` cannot self-co-sign `DISPATCHER` + `CAPTAIN`), historical pre-revocation CRL validity (`signed_at < revoked_at`), ASN.1 DER RFC 3161 response & imprint verification, strict OIDC `aud` enforcement, and fail-fast production `AEROFLOW_SESSION_SECRET` (≥ 32 chars).
- **PostgreSQL Pooling + RLS + Redis Coordination (`storage/backend.py`, `migrations.py`, `adapters/resilience.py`)**: Optional `psycopg_pool`, migration `005` enabling real PostgreSQL Row Level Security (`ENABLE ROW LEVEL SECURITY` + `CREATE POLICY`), batch `IN (...)` queries (zero N+1), and active `DISTRIBUTED_COORDINATOR` rate-limiting wired into `ProviderGuard`.
- **Full OCC Closed Loop**: In-tolerance DCS LMC persists directly to `releases.ofp_json`; out-of-tolerance LMC re-executes the DAG to mint a recalculated Amended Release; `AircraftConfigNode` auto-ingests OPEN tail-specific M&E MEL/CDL work orders; XXE-safe bidirectional **ARINC 633-3 XML**.

### 6. OCC Multi-Flight Desk, True 2D Vector Wind Barbs & Password Login
- **Strict TypeScript Studio (`frontend/`)**: **OCC Multi-Flight Desk** modal (active release queue + one-click fleet batch execute), **Username + Password Login** (`POST /api/auth/login` Session JWT) alongside Bearer/API Key, **2D Geographic Dispatch Chart** with true 2D vector wind barbs `(wind_dir_deg, wind_speed_kt)`, ETOPS rings centered on actual enroute ETOPS alternates, and regional coastline reference layer.

---

## CCAR-121 / ICAO Annex Regulatory Traceability & Engineering Boundaries

| Regulation / Standard | AeroFlow Module Implementation | Engineering Boundary / Assumptions |
| :--- | :--- | :--- |
| **CCAR-121.189 / 191 / 195** | Open TEM (`OPEN_TEM_POLAR`), fail-closed eTOD OEI NFP binary-search RTOW, segmented slope, separated TORA/LDA, CCAR-121.195 60%/115% dispatch factors vs arrival GRF LDTA | Reference polar & runway surveys; legal dispatch requires OEM SCAP package (`oem_scap_package`) and certified AIP eTOD |
| **ICAO Annex 14 (GRF & ACR/PCR)** | SNOWTAM RCR decoder + RCAM downgrade, RWYCC 0–6 (`RWYCC 0` hard `NO-GO`), DEP & DEST ACR/PCR hard gate (`PCR-PAV`) | Reference airport PCR catalog; operator AIP PCR & live SNOWTAM feed required in production |
| **CCAR-121.617 / 619 / 623 / 625** | `WX-DEP-LVTO` hard gate, takeoff alternate, 1-2-3 rule, body vs conditional `TEMPO`/`BECMG` TAF, multi-segment RVR, single/dual destination alternate gates | Standard CAT I/II tables; operator OpsSpecs (C055/C070) thresholds configurable per carrier |
| **CCAR-121.631 / B044 / 121.657** | 4D RK2 leg-by-leg variable-mass trip fuel, 5%/3% ERA/10% contingency, isolated aerodrome 2h, dynamic Redispatch DP sweep, tankering, Jet A-1 `ρ(T)`, 3-scenario ETOPS CFS | Reference 4-airframe profiles (`B737-800`, `A320-214`, `C919-STD`, `B787-9`); tail-specific AFM burn curves recommended for fleet rollout |
| **CCAR-121.663 / 121.695** | Server-authoritative release archival, dual-person X.509 v3 CA chain (`SOFTWARE_X509_CA_LOCAL`), historical CRL/OCSP, RFC 3161 DER verification, immutable DCS LMC amendments | Local software CA/TSA out of the box; production legal non-repudiation requires FIPS 140-3 HSM/KMS and accredited external RFC 3161 TSA |
| **ICAO Annex 3 / Annex 15** | Pure-Python WMO GRIB2 Template 5.0 (Sign-Magnitude + N→S/S→N) + optional `eccodes` Template 5.40 + PCHIP; XXE-safe AIXM 5.1 multi-feature NOTAMs | Statutory WAFS requires operator SADIS/WIFS GRIB2 stream (`AEROFLOW_WAFS_GRIB2_PATH`); Open-Meteo fallback is explicitly flagged `ADVISORY` |

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (typecheck + unit tests + bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all backend tests (offline deterministic mode)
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

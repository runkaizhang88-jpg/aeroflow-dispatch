# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning Engine (`v8.0.0`)**

AeroFlow Dispatch is an enterprise, node-based Directed Acyclic Graph (DAG) flight dispatch, Operational Flight Planning (OFP), and in-flight operational monitoring workstation engineered around **CCAR-121 / CCAR-25**, **ICAO Annex 3 / 6 / 14 / 15**, **ICAO Doc 4444**, **ICAO GRF**, **AIXM 5.1**, **ARINC 424-20 / 633-3**, **IATA AHM 517/518/583**, and **RTCA DO-200B** operational standards.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v8.0.0`)

### 1. Zero-Gap Live Runtime Wiring & Real PostgreSQL 16 Multi-Tenant FORCE RLS
- **PostgreSQL 16 Verified in CI (`storage/backend.py`, `migrations.py`, `storage/db.py`)**: Full ANSI `ON CONFLICT` upserts, `BIGINT GENERATED ALWAYS AS IDENTITY` DDL translation, Migration `007` adding `airline_id` + `FORCE ROW LEVEL SECURITY` to all child tables (`signoffs`, `release_overrides`, `flight_following_reports`, `lmc_amendments`, `worm_chain_ledger`, `cms_crew_rosters`) while keeping shared `dataset_snapshots` readable across tenants; transaction-scoped `set_config('app.airline_id', ..., true)` with zero `IDLE IN TRANSACTION` pool leaks; verified against real `postgres:16-alpine` under a `NOSUPERUSER NOBYPASSRLS` application role in GitHub Actions CI.
- **Zero Zombie Modules**: Every aviation subsystem is wired into live runtime paths: `get_performance_adapter()` (`SCAPSubprocessAdapter` when `AEROFLOW_SCAP_BINARY` is set, else `OpenTEMAdapter`), ICAO NOTAM Item D + NOAA astronomical solar `SR-SS` inside `parse_single_notam()`, 1.3g aerodynamic buffet ceiling inside `optimize_step_climb()` and `ReleaseGate` (`BUFFET-13G`), `parse_arinc424_full_132()` + DB-backed `AIRACDualCycleManager` (`/api/data/airac/*`), persistent `CMSCrewAdapter` (`/api/occ/cms/roster`), ATMB `COMPANY_ROUTES` + Great-Circle Corridor pruning in `build_ats_route()`, and honest transport/worker reporting (`LOCAL_IN_MEMORY_EVENT_BUS` / `LOCAL_BOUNDED_WORKER_POOL`).

### 2. Runway-End Performance, Swept-Wing Fuel Hook W&B & 20-Point Fail-Closed Gate
- **CCAR-25.109/113 Unbalanced Field Solver (`performance_models.py`, `takeoff_landing.py`)**: Composite `(ICAO, RunwayIdent)` runway-end database (independent opposing ends, directional slopes, eTOD obstacles, ACR/PCR; zero fake `GENERIC_SCREEN` fallback); aircraft-authentic flap schedules fed into `coupled_solver.py`; dynamic $V_{MCG}(h, T)$ and brake-energy $V_{MBE}$ coupled into $[V_{1,\min}, V_{1,\max}]$ with CCAR-25.107(e)(1) $V_R \ge V_{MCG}$ floor; CS-25.109(c) wet/contaminated $\le$ dry FLL monotonicity; binary-search Flex assumed-temperature solver (prohibited on RWYCC < 6 or `forbid_flex_takeoff` MEL); curved EOSID bank-angle climb penalty (`ZULS`/`ZUCK`/`ZPPP`); destination landing runway slope accountability.
- **Swept-Wing Fuel Hook H-Curve & Operational Curtailment (`weight_balance.py`)**: Zero-anchored nonlinear wing-tank Fuel Hook trajectory, inner Operational Curtailment CG envelope (`±1.0% MAC`), per-airframe Boeing/COMAC vs Airbus THS stab trim notation, and real hold weights + seat-scaled crew count in **IATA AHM 583 LDM**.
- **20-Point Fail-Closed CCAR-121 Gate (`nodes/release_gate.py`, `rules/mel_engine.py`, `rules/opsspecs.py`, `rules/part_p_fdtl.py`)**: Unified `apply_mel_item()` shared between `AircraftConfigNode` and `MELDeviationNode`; active 5-level `OpsSpecs` enforcement (`OPSSPECS` blocking unauthorized high-plateau/ETOPS/B044/RVSM); `NTM-RWY` selected-runway closure gate without masking; `COUPLED-CONV` & `BUFFET-13G` gates; CCAR-121.493 cumulative duty limits (`7d ≤ 60h`, `14d ≤ 110h`, `28d ≤ 210h`) & CCAR-121.495 weekly consecutive rest (`≥ 48h` in 144h); `FlightWatch` live DB telemetry `MAYDAY_FUEL` precedence.

### 3. Hardened METAR/TAF, AIXM 5.1, WAFS GRIB2, ICAO FPL & External DO-200B Reference Manifest
- **METAR/TAF/AIXM/FPL Precision (`metar.py`, `taf.py`, `aixm_notam.py`, `icao_fpl.py`)**: METAR strips `TREND` (`TEMPO`/`BECMG`/`NOSIG`) from current conditions and applies conservative `VRB` wind accountability; TAF `BECMG_IMPROVED` preserves prior thunderstorms unless `NSW`/`CAVOK` is explicitly forecast; AIXM `uom="FT"` converts accurately to meters; ICAO Doc 4444 FPL emits `RIF/` on active Redispatch, `PER/`, `CODE/`, and dynamic Item 10a (`R`/`W`).
- **RTCA DO-200B Pre-Startup Tamper Detection (`data/do200b_reference_manifest.json`, `data_store.py`)**: External committed CRC32/SHA-256 reference manifest verified at startup, in `/readyz`, and across DAG execution so pre-startup disk tampering fails closed.

### 4. Production Security, Multi-Tenant RBAC/IDOR Defense, X.509 PKI LTV & Immutable Signed Releases
- **RBAC, Principal Binding & Brute-Force Defense (`config.py`, `api/security.py`, `api/app.py`)**: Fail-closed production posture for non-dev environments; missing `AEROFLOW_USERS_FILE` fails closed at startup; bounded login rate limiter (5 failures / 60s → HTTP 429); shared `OIDCVerifier` JWKS cache; strict role separation (`CAPTAIN` blocked from M&E/DCS/AFTN/CMS/EFB-dispatch writes; `DISPATCHER` blocked from cockpit EFB ack; `CHIEF_DISPATCHER` required for OpsSpecs overrides, cert revocations & AIRAC activation); server-authoritative principal identity binding on sign-offs & EFB acks; tenant-scoped `/api/jobs/{id}`, `/api/pki/revoke-cert`, and `/api/worm/verify`; K8s `/healthz` & `/readyz` probes and redacted `/api/health`.
- **X.509 PKI LTV & Immutable Signed Releases (`security/pki.py`, `storage/db.py`)**: Cryptographic cert-to-public-key binding, collision-resistant signer ID hashing, embedded RFC 6960 OCSP + CRL SHA-256 LTV bundles (`AEROFLOW_PKI_LTV_V1`), fail-closed external RFC 3161 TSA in production, non-blocking signing outside DB locks, M&E `AMENDMENT_REQUIRED` sign-off lockout, and append-only `lmc_amendments` preserving signed `releases.ofp_json` immutability under server-authoritative OpsSpecs LMC caps.

### 5. Real DB-Backed OCC Desk, 24H Fleet Gantt & Fleet Blast Radius Analyzer
- **Strict TypeScript Studio (`frontend/`)**: Real DB-backed **24H UTC Fleet Gantt Timeline** (`GET /api/occ/fleet/timeline`, zero fabricated placeholder flights), interactive **Fleet Blast Radius Analyzer** (`POST /api/occ/blast-radius` for runway closures / tail AOG defects), principal-locked sign-off forms, immutable LMC ledger viewer, 2D Geographic Chart with true 2D vector wind barbs & ETOPS rings, and 15 automated frontend unit tests.

---

## CCAR-121 / ICAO Annex Regulatory Traceability & Engineering Boundaries

| Regulation / Standard | AeroFlow Module Implementation | Engineering Boundary / Assumptions |
| :--- | :--- | :--- |
| **CCAR-121.189 / 191 / 195** | Open TEM (`OpenTEMAdapter`) + live `SCAPSubprocessAdapter`, CCAR-25.109/113 3-curve FLL with $V_{MCG}(h,T)$/VMBE, CS-25.109(c) wet $\le$ dry, curved EOSID, eTOD NFP, DEP & DEST ACR/PCR | Certified dispatch requires operator IATA SCAP binary (`AEROFLOW_SCAP_BINARY`) and certified AIP eTOD |
| **ICAO Annex 14 (GRF & ACR/PCR)** | SNOWTAM RCR decoder + RCAM downgrade, RWYCC 0–6 (`RWYCC 0` hard `NO-GO`), DEP & DEST ACR/PCR hard gate (`PCR-PAV`) | Reference airport PCR catalog; operator AIP PCR & live SNOWTAM feed required in production |
| **CCAR-121.617 / 619 / 623 / 625** | `WX-DEP-LVTO`, takeoff alternate, 1-2-3 rule, asymmetric `BECMG`/`TEMPO`/`NSW` TAF, METAR `TREND` & `VRB`, single/dual destination alternate gates | Carrier OpsSpecs persisted in DB (`opsspecs_rules`) with statutory lower/upper bounds |
| **CCAR-121.483 / 493 / 495 (Part P)** | Per-crewmember 2D FDP table, cumulative 7d/28d/365d flight time & 7d/14d/28d duty time caps, 48h/144h weekly rest, persistent CMS roster (`cms_crew_rosters`) | Operator CMS feed required for live production roster synchronization |
| **CCAR-121.631 / B044 / 121.657** | 4D RK2 leg-by-leg variable-mass trip fuel, 1.3g buffet ceiling, dynamic B044 Redispatch DP sweep, 3-scenario ETOPS CFS, swept-wing Fuel Hook & Operational Curtailment W&B | Reference 4-airframe profiles (`B737-800`, `A320-214`, `C919-STD`, `B787-9`); tail AFM tables recommended for fleet rollout |
| **CCAR-121.663 / 121.695** | Server-authoritative releases, dual-person X.509 v3 CA + LTV bundles (`AEROFLOW_PKI_LTV_V1`), RFC 3161 TSA, immutable signed OFP + `lmc_amendments`, DB WORM hash chain | Local software CA/TSA out of the box; production legal non-repudiation requires FIPS 140-3 HSM/KMS and accredited external RFC 3161 TSA |
| **ICAO Annex 3 / Annex 15 / DO-200B** | Pure-Python WMO GRIB2 + optional `eccodes` + PCHIP; XXE-safe AIXM 5.1 (`FT->m`), Item D + NOAA solar `SR-SS` NOTAMs; external DO-200B CRC32/SHA-256 reference manifest | Statutory WAFS requires operator SADIS/WIFS GRIB2 stream (`AEROFLOW_WAFS_GRIB2_PATH`); Open-Meteo fallback is explicitly flagged `ADVISORY` |

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (typecheck + 15 unit tests + bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all backend & V&V benchmark tests (offline deterministic mode)
AEROFLOW_ALLOW_LIVE_FETCH=false python3 -m unittest discover -s tests -v

# Start workstation server (http://127.0.0.1:8765)
python3 run.py
```

### Production Container Deployment (Non-Root, Read-Only Rootfs, Locked Dependencies)
```bash
cp .env.example .env
# Configure OIDC JWKS or AEROFLOW_USERS_FILE and AEROFLOW_SESSION_SECRET in .env

# Single-node SQLite WAL deployment:
docker compose up --build -d

# Multi-replica enterprise stack (aeroflow-enterprise + PostgreSQL 16 + Redis 7):
docker compose --profile enterprise up --build -d
```

---

## Key API Endpoints

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/healthz` / `/readyz` / `/api/health` | K8s liveness probe, DB + DO-200B readiness probe, and redacted runtime posture (migrations `001–007`) |
| `GET` | `/metrics` | Authenticated Prometheus text exposition telemetry |
| `POST` | `/api/auth/login` / `/api/auth/revoke` | Brute-force-guarded PBKDF2/API-Key login → expiring JWT + JTI revocation (or direct OIDC Bearer JWT) |
| `POST` | `/api/execute` / `/api/execute/stream` | Deterministic DAG execution & cancelable asyncio-native SSE stream (`X-AeroFlow-Job-Id`) |
| `GET` | `/api/jobs/{job_id}` | Tenant-isolated background execution job status |
| `POST` | `/api/data/import/arinc424` | Full 132-byte ARINC 424-20+ parser persisted into database navdata snapshot |
| `POST` / `GET` | `/api/data/airac/{stage,activate,cycles}` | Zero-downtime DB-backed AIRAC 28-day dual-cycle staging & cutover (`CHIEF_DISPATCHER`) |
| `POST` / `GET` | `/api/releases` / `/api/releases/{id}` | Server-authoritative versioned OFP archival with immutable signed `ofp_json` & `lmc_amendments` |
| `GET` | `/api/releases/{id}/fpl` / `arinc633` | Export ICAO Doc 4444 FPL (`RIF/`/`PER/`/`CODE/`), AFTN, ACARS & bidirectional ARINC 633-3 XML |
| `POST` | `/api/releases/{id}/signoff` / `override` | Principal-bound `CCAR-121.663` X.509 LTV + RFC 3161 TSA dual sign-off & Chief Dispatcher override |
| `GET` / `POST` | `/api/pki/ca-bundle` / `/api/pki/revoke-cert` | Export X.509 Root/Issuing CA + CRL bundle; tenant-isolated signer certificate revocation |
| `GET` | `/api/worm/verify` | Tenant-scoped cryptographic verification of DB WORM hash-chain ledger & sealed vault files |
| `POST` | `/api/rules/opsspecs/override` | `CHIEF_DISPATCHER` 5-level OpsSpecs override with strict type/finite/statutory floor validation |
| `POST` / `GET` | `/api/occ/cms/roster` | Persist & query Crew Management System (CMS) Part P FDTL rosters per flight |
| `POST` | `/api/occ/efb/dispatch-package` / `pilot-ack` | RBAC-gated EFB release dispatch (`DISPATCHER`) & cockpit FOB shortfall gate (`CAPTAIN`) |
| `POST` | `/api/occ/dcs/lmc` / `/api/occ/me/work-orders` | Immutable DCS LMC ledger (OpsSpecs-capped) & tail M&E MEL/CDL work orders (`AMENDMENT_REQUIRED`) |
| `GET` / `POST` | `/api/occ/fleet/timeline` / `/api/occ/blast-radius` | Real DB-backed 24H Fleet Gantt Timeline & airport/runway/tail Fleet Blast Radius Analyzer |

---

## License

MIT License. See [LICENSE](LICENSE).


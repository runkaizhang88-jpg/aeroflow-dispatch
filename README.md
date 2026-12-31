# AeroFlow Dispatch

**Industrial Modular DAG Flight Dispatch & Operational Flight Planning Engine (`v9.0.0`)**

AeroFlow Dispatch is an enterprise, node-based Directed Acyclic Graph (DAG) flight dispatch, Operational Flight Planning (OFP), and in-flight operational monitoring workstation engineered around **CCAR-121-R7 / CCAR-25**, **ICAO Annex 3 / 6 / 14 / 15**, **ICAO Doc 4444**, **ICAO GRF**, **AIXM 5.1**, **ARINC 424-20 / 633-3**, **IATA AHM 517/518/560/583**, **NOAA WMM-2025**, and **RTCA DO-200B** operational standards.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v9.0.0`)

### 1. Zero-Defect Deployment, PostgreSQL 16 FORCE RLS & Migration 008
- **PostgreSQL 16 Multi-Tenant Storage (`storage/backend.py`, `migrations.py`, `storage/db.py`, `docker/postgres/init-rls-role.sql`)**: Automated bootstrap of `NOSUPERUSER NOBYPASSRLS` application role (`aeroflow_app`) verified at startup; Migration `008` adding persistent `flight_legs` and `notam_state` tables plus indexed operational columns (`altn_icao`, `altn2_icao`, `takeoff_altn_icao`, `dest1_icao`, `dep_runway`, `dest_runway`, `std_utc`, `dof_utc`); PostgreSQL advisory lock serializing concurrent multi-replica migrations; real `SELECT 1` DB readiness probe; cumulative transactional DCS LMC tracking under lock (never mutating signed `ofp_json`); `wo_id`-indexed M&E work order close/reopen lifecycle; atomic dual-cycle AIRAC staging/cutover; zero-SQLite-lock `_NoOpLock` on PostgreSQL; verified end-to-end against live `postgres:16-alpine` in GitHub Actions CI.
- **Zero-Gap Live Runtime Wiring**: Lazy ASGI factory (`aeroflow/api/app.py`), fixed `NOTAMFilterNode` external API contract (`raw_notams`), 256-bit full SHA-256 Merkle DAG audit digests (`runner.py`), expanded kernel SHA-256 coverage across all 8 core packages (`registry.py`), strict dangling-edge rejection, per-tenant cache/epoch isolation, per-OFP coupled solver attribution, and Redis-py TLS/ACL pooled coordination (`distributed_cache.py`).

### 2. High-Fidelity Aviation Physics, NOAA WMM-2025 & 4D Optimization
- **CCAR-25.109/113 Unbalanced Field & Contaminant Physics (`performance_models.py`, `takeoff_landing.py`)**: Corrected total certified aircraft RTO brake-stack capacities (B737-800 220 MJ, A320-214 210 MJ, C919-STD 220 MJ, B787-9 660 MJ), authentic CCAR-25.109/113 35 ft AEO / 15 ft wet OEI screens, CS-25 AMC 25.1591 hydrodynamic displacement drag + icy-runway traction-scaled reverse thrust credit (strict monotonic RWYCC 6→1 degradation), gust/VRB-aware selected-runway wind components, binary-search Flex assumed-temperature solver, curved EOSID climb penalties, eTOD Net Flight Path, and DEP/DEST ACR/PCR gates.
- **Exact ICAO Doc 7488 Atmosphere, Geodesy, WMM-2025 & 5-Track DEM (`atmosphere.py`, `geodesy.py`, `airspace.py`, `dem.py`, `navigation.py`)**: Exact nonlinear barometric pressure altitude, **NOAA WMM-2025** 12th-degree spherical harmonic magnetic declination (`< 0.5°` global accuracy), antimeridian-safe 5-track ±10 NM geodesic corridor DEM with monotonic depressurization oxygen escape, temperature-compensated cruise drag polar, real `BUFFET-13G` & `COUPLED-CONV` gates, and asymmetric swept-wing Fuel Hook + IATA AHM 560 RSS operational curtailment + MRW/tail-tipping/lateral CG envelopes (`weight_balance.py`).

### 3. Hardened METAR/TAF/NOTAM/AIXM/SNOWTAM, WAFS GRIB2 & CCAR-121-R7 Compliance
- **Aviation Weather & AIS Parsers (`metar.py`, `taf.py`, `notam.py`, `aixm_notam.py`, `snowtam.py`, `wafs_grib2.py`)**: Fractional SM (`M1/4SM`, `1 1/2SM`), FT→m RVR & NOTAM TORA conversion, `TAF CNL`/`NIL` fail-closed handling, multi-runway closures (`18L/36R`, `18L/R`), Item C `EST` + Item D daily/month-wrap schedules, AIXM 5.1 `uom="FL"`/`"FT"`/`"M"` decoding, SNOWTAM 8-hour staleness expiry, GRIB2 S-to-N / N-to-S regional sub-grid support, and 520+ seeded fuzz test cases with zero crashes.
- **CCAR-121-R7 Part P FDTL, Fail-Closed MEL & ICAO FPL (`part_p_fdtl.py`, `mel_engine.py`, `release_gate.py`, `icao_fpl.py`, `arinc633.py`)**: Authentic **CCAR-121-R7 Table P-1** (9 report-hour bands × 7 sectors, WOCL 9.0h / daytime 14.0h), strict Table P-3 rest-facility gating (zero extension when `rest_facility_class="NONE"`), CCAR-121.465 dispatcher duty (`≤ 10h`), fail-closed `unknown_mels` (`MEL-UNK`), CCAR-121 next-day 00:00Z calendar-day MEL deadlines, default `om_verified=False`, non-overridable `WX-DEST`, `RNP_AR -> T1` + `RIF/` + FIR boundary `EET/` in ICAO Doc 4444 FPL, and `AEROFLOW-633-3-SUBSET` XML with `<ETOPS>` & `<PerformanceSummary>`.

### 4. Cryptographic CMS RFC 3161 TSA, SSRF Defense, RBAC Isolation & Fail-Closed DO-200B
- **Real ASN.1 DER CMS `SignedData` + `TSTInfo` Verifier (`security/pki.py`, `storage/worm.py`)**: Full cryptographic CMS `SignerInfo`, `messageImprint`, nonce, and X.509 trust-anchor verification (zero raw-substring shortcuts), fail-closed missing cert/TSA, persisted RFC 6960 OCSP LTV bundle verification, explicit production PKI passphrase enforcement, S3 Object Lock `ContentMD5` + `SHA256` checksums with live read-back verification, and CCAR-121.687 `JOINT_RELEASED` pre-departure release expiry.
- **Enterprise API, OIDC, SSRF & DO-200B Hardening (`adapters/base.py`, `security/oidc.py`, `api/security.py`, `api/app.py`, `data_store.py`)**: Centralized SSRF URL/IP/redirect guard (`safe_urlopen`), constant-time PBKDF2 dummy hashing + dual IP/user login rate limiting, strict OIDC role allowlist & JWKS `use`/`alg`/`kid` validation, `PLATFORM_ADMIN`/`ADMIN` isolation on global navdata/AIRAC routes, strict production `CAPTAIN`-only EFB ACK, directed ancestor reachability check blocking disconnected statutory node bypasses on `POST /api/releases`, sanitized `X-Request-ID`, and fail-closed DO-200B verification when `data/do200b_reference_manifest.json` is missing.

### 5. Air-Gapped OCC Studio Frontend
- **Zero-CDN Strict TypeScript Workbench (`web/index.html`, `frontend/`)**: Zero external Google Fonts CDN calls for air-gapped OCC intranet operation, single-quote XSS escaping + CSS color injection sanitizer (`safeCssColor`), `AbortController` SSE cancellation, aligned CCAR-121 override allowlist, selected runway + STD display in the DB-backed 24H Fleet Gantt & Blast Radius Analyzer, and 17 automated frontend unit tests.

---

## CCAR-121 / ICAO Annex Regulatory Traceability & Engineering Boundaries

| Regulation / Standard | AeroFlow Module Implementation | Engineering Boundary / Assumptions |
| :--- | :--- | :--- |
| **CCAR-121.189 / 191 / 195** | Open TEM (`OpenTEMAdapter`) + live `SCAPSubprocessAdapter`, CCAR-25.109/113 3-curve FLL with $V_{MCG}(h,T)$/VMBE, CS-25 AMC 25.1591 contaminant drag & icy reverse-thrust taper, curved EOSID, eTOD NFP, DEP & DEST ACR/PCR | Certified dispatch requires operator IATA SCAP binary (`AEROFLOW_SCAP_BINARY`) and certified AIP eTOD |
| **ICAO Annex 14 (GRF & ACR/PCR)** | SNOWTAM RCR decoder (8h validity) + RCAM downgrade, monotonic RWYCC 6→0 (`RWYCC 0` hard `NO-GO`), DEP & DEST ACR/PCR hard gate (`PCR-PAV`) | Reference airport PCR catalog; operator AIP PCR & live SNOWTAM feed required in production |
| **CCAR-121.617 / 619 / 623 / 625** | `WX-DEP-LVTO`, takeoff alternate LDA, distinct-runway 1-2-3 rule, asymmetric `BECMG`/`TEMPO`/`CNL` TAF, fractional-SM & RVR FT→m METAR, single/dual destination alternate gates, non-overridable `WX-DEST` | Carrier OpsSpecs persisted in DB (`opsspecs_rules`) with statutory bounds |
| **CCAR-121-R7 Part P & 121.465** | Authentic Table P-1 9×7 FDP matrix, Table P-2 unacclimatized caps, Table P-3 strict bunk-class gating, cumulative 7d/28d/365d flight & 7d/14d/28d duty caps, dispatcher 10h duty limit, persistent CMS roster (`cms_crew_rosters`) | Operator CMS feed required for live production roster synchronization |
| **CCAR-121.631 / B044 / 121.657** | 4D RK2 leg-by-leg variable-mass trip fuel, live `BUFFET-13G` 1.3g ceiling, dynamic B044 Redispatch DP sweep with fail-closed `DEST1` weather, 3-scenario ETOPS CFS, swept-wing Fuel Hook + IATA AHM 560 RSS curtailment + MRW/tail-tipping/lateral CG | Reference 4-airframe profiles (`B737-800`, `A320-214`, `C919-STD`, `B787-9`); tail AFM tables recommended for fleet rollout |
| **CCAR-121.663 / 121.687 / 121.695** | Server-authoritative releases with directed statutory reachability check, X.509 v3 CA + LTV bundles + full ASN.1 DER CMS RFC 3161 TSA verification, pre-departure `JOINT_RELEASED` expiry, immutable signed OFP + cumulative `lmc_amendments`, DB/S3 WORM chain | Local software CA/TSA out of the box; production legal non-repudiation requires FIPS 140-3 HSM/KMS and accredited external RFC 3161 TSA |
| **ICAO Annex 3 / Annex 15 / DO-200B** | Pure-Python WMO GRIB2 + optional `eccodes` + PCHIP; XXE-safe AIXM 5.1 (`FL`/`FT`/`M`), Item D + NOAA solar `SR-SS` NOTAMs; fail-closed external DO-200B CRC32/SHA-256 reference manifest | Statutory WAFS requires operator SADIS/WIFS GRIB2 stream (`AEROFLOW_WAFS_GRIB2_PATH`); Open-Meteo fallback is explicitly flagged `ADVISORY` |

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (typecheck + 17 unit tests + bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all backend, security, fuzzing & V&V benchmark tests (offline deterministic mode)
AEROFLOW_ALLOW_LIVE_FETCH=false python3 -m unittest discover -s tests -v

# Start workstation server (http://127.0.0.1:8765)
python3 run.py
```

### Production Container Deployment (Non-Root, Read-Only Rootfs, NOBYPASSRLS PG 16)
```bash
cp .env.example .env
# Configure OIDC JWKS or AEROFLOW_USERS_FILE, AEROFLOW_SESSION_SECRET, and AEROFLOW_PKI_KEY_PASSPHRASE in .env

# Single-node SQLite WAL deployment:
docker compose up --build -d

# Multi-replica enterprise stack (aeroflow-enterprise + PostgreSQL 16 NOBYPASSRLS + Redis 7):
docker compose --profile enterprise up --build -d
```

---

## Key API Endpoints

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/healthz` / `/readyz` / `/api/health` | K8s liveness probe, `SELECT 1` DB + DO-200B readiness probe, and production-redacted health posture (migrations `001–008`) |
| `GET` | `/metrics` | Authenticated Prometheus text exposition telemetry with execution latency histogram buckets |
| `POST` | `/api/auth/login` / `/api/auth/revoke` | Constant-time PBKDF2 + dual IP/user brute-force-guarded login → expiring JWT + JTI revocation (or OIDC Bearer JWT) |
| `POST` | `/api/execute` / `/api/execute/stream` | Deterministic DAG execution (64-hex SHA-256) & cancelable asyncio-native SSE stream (`X-AeroFlow-Job-Id`) |
| `GET` | `/api/jobs/{job_id}` | Tenant-isolated background execution job status |
| `POST` | `/api/data/import/arinc424` | Full 132-byte ARINC 424-20+ parser persisted into DB navdata snapshot (`PLATFORM_ADMIN` / `ADMIN`) |
| `POST` / `GET` | `/api/data/airac/{stage,activate,cycles}` | Atomic DB-backed AIRAC 28-day dual-cycle staging & cutover (`PLATFORM_ADMIN` / `ADMIN`) |
| `POST` / `GET` | `/api/releases` / `/api/releases/{id}` | Server-authoritative versioned OFP archival with directed statutory reachability check & cumulative `lmc_amendments` |
| `GET` | `/api/releases/{id}/fpl` / `arinc633` | Export ICAO Doc 4444 FPL (`T1`/`RIF/`/`PER/`/`CODE/`/FIR `EET/`), AFTN, ACARS & `AEROFLOW-633-3-SUBSET` XML |
| `POST` | `/api/releases/{id}/signoff` / `override` | Principal-bound `CCAR-121.663` X.509 LTV + CMS RFC 3161 TSA dual sign-off & strict Chief Dispatcher override |
| `GET` / `POST` | `/api/pki/ca-bundle` / `/api/pki/revoke-cert` | Export X.509 Root/Issuing CA + CRL bundle; tenant-isolated signer certificate revocation |
| `GET` | `/api/worm/verify` | Tenant-scoped cryptographic verification of DB WORM hash-chain ledger & S3/local vault |
| `POST` | `/api/rules/opsspecs/override` | `CHIEF_DISPATCHER` 5-level OpsSpecs override with strict validation & tenant cache invalidation |
| `POST` / `GET` | `/api/occ/cms/roster` | Persist & query Crew Management System (CMS) CCAR-121-R7 Part P FDTL rosters per flight |
| `POST` | `/api/occ/efb/dispatch-package` / `pilot-ack` | RBAC-gated EFB release dispatch (`DISPATCHER`) & strict cockpit FOB shortfall gate (`CAPTAIN`) |
| `POST` | `/api/occ/dcs/lmc` / `/api/occ/me/work-orders` | Cumulative locked DCS LMC ledger & `wo_id`-managed tail M&E MEL/CDL work orders |
| `GET` / `POST` | `/api/occ/fleet/timeline` / `/api/occ/blast-radius` | Indexed DB-backed 24H Fleet Gantt Timeline & full-alternate/runway/tail Fleet Blast Radius Analyzer |

---

## License

MIT License. See [LICENSE](LICENSE).


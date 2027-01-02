# AeroFlow Dispatch

**China National Unified Modular DAG Flight Dispatch & OCC Platform (`v10.0.0`)**

AeroFlow Dispatch is a nationwide, multi-airline, air-gap-ready flight dispatch, Operational Flight Planning (OFP), and real-time Operations Control Center (OCC) platform engineered around **CCAR-121-R7 / CCAR-25**, **AC-121-FS-2015-21R1 (High-Plateau Ops)**, **GB/T 32905/32907/32918 (GM/T SM2/SM3/SM4)**, **GB/T 22239-2019 (MLPS 2.0 Level 3)**, **ICAO Annex 3 / 6 / 14 / 15**, **ICAO Doc 4444**, **AIXM 5.1**, **ARINC 424-20 / 633-3**, **IATA AHM 560**, **NOAA WMM-2025**, and **RTCA DO-200B** standards.

![AeroFlow Dispatch Studio Overview](docs/screenshots/studio_overview.png)

---

## Core Architecture (`v10.0.0` — China National Unified OCC)

### 1. China National Airspace, 282 Airports, 10 CAAC FIRs & 10-Aircraft Fleet
- **Full Domestic Coverage (`data/airports/airports.json`, `data/airspace/china_firs.json`, `data/navdata/airways.json`)**: **282 verified airports** (**257 Chinese civil & joint-use airports**, **19 high-plateau ≥2438 m**, **15 general-plateau 1500–2438 m** + 25 major international/HK/MO/TW hubs) across all **10 CAAC FIRs** (`ZBPE`, `ZSHA`, `ZGZU`, `ZHWH`, `ZJSA`, `ZPKM`, `ZUUU`, `ZLHW`, `ZWUQ`, `ZYSH`), 91 waypoints, and 103 trunk & high-plateau airway segments (`L888`, `B213`, `B215`, `W40`, `A461`, `B208`, `A593`, `G212`, `R343`).
- **10 Mainstream & Domestic Chinese Airframes (`data/aircraft/*.json`, `performance_models.py`)**: `C909-700`, `C919-STD`, `B737-800`, `B737-8M`, `A320-214`, `A320-251N`, `A321-251NX`, `A330-343`, `A350-941`, and `B787-9` — each calibrated with aerodynamic drag polars, certified total RTO brake-stack `VMBE`, GRF `RWYCC 6→1` traction scaling, IATA AHM 560 RSS CG curtailment, and cabin oxygen endurance (`15–60 min`).
- **Metric RVSM, High-Plateau Oxygen Escape & Bilingual NOTAM (`china_airspace.py`, `notam.py`, `release_gate.py`)**: Exact CAAC Metric RVSM (`S0890`–`S1250`, 300 m separation) with official international Metric↔Imperial border transfer points (`AGAVO`, `SADLI`, `TAMOT`, `BEKOL`, `SIKOU`, `IKUBA`, `BUMBO`, `NIXAL`, `SARIN`, `PURPA`, `SAGAG`, `BIPOP`), **CCAR-121.329 `OXY-ESC`** critical-point depressurization oxygen escape gate (verified on flagship Preset 05 `ZUUU→ZULS` A330-343), and bilingual Chinese/English CAAC NOTAM parsing (`跑道关闭`, `盲降不可用`, `临时限制区/军航活动`, `暂停接受备降`).

### 2. Native Chinese National Cryptography (GM/T SM2/SM3/SM4), Dual-Crypto PKI & MLPS 2.0 Level 3
- **Verified GB/T National Cryptography (`security/gm_crypto.py`, `security/pki.py`)**: Pure-Python, zero-C-dependency portable **GB/T 32905-2016 SM3**, **GB/T 32907-2016 SM4-CTR-HMAC-SM3 AEAD**, and **GB/T 32918-2016 SM2 (`sm2p256v1`)** passing official national test vectors (~3–6 ms per sign/verify). Configurable `AEROFLOW_CRYPTO_SUITE=DUAL` signs and verifies **both** international `X.509 Ed25519 + CMS RFC 3161 TSA` **and** domestic `GM/T SM2 + SM3` on every dispatcher/captain dual sign-off.
- **Automated MLPS 2.0 Level 3 & DO-200B Compliance (`security/mlps3.py`, `data_store.py`)**: Live 6-domain 等保 2.0 三级 / 密评 / AC-121-FS assessment (`/api/system/compliance/mlps3`) with honest production-gap reporting, plus fail-closed RTCA DO-200B CRC32/SHA-256 verification across all **14 committed aeronautical datasets**.

### 3. National-Scale Distributed Compute, Xinchuang DBs, Migration 009 & Two-Tier Governance
- **Control-Plane / Compute-Plane Decoupling (`engine/distributed_worker.py`, `aeroflow/worker.py`)**: Hybrid **Redis Streams (`XADD`/`XREADGROUP`/`XACK`)** + bounded priority concurrent worker pool (`EMERGENCY_DIVERT` > `BLAST_RADIUS_RECOMPUTE` > `RELEASE_COMPUTE` > `WHATIF_DIFF`) powering nationwide concurrent storm/closure fleet blast-radius recomputation (`POST /api/occ/blast-radius/recompute`).
- **PostgreSQL 16 FORCE RLS + Xinchuang DB Compatibility (`storage/backend.py`, `migrations.py`, `storage/db.py`)**: Migration `009` adds `airline_tenants`, `dispatcher_seats` (`FORCE RLS`), `occ_protocol_events` (`FORCE RLS`), and `caac_regulatory_inspections`. Supports `postgresql://`, **`opengauss://`**, **`kingbase://`**, and **`dm8://` (Dameng DM8)** dialect translation, PgBouncer transaction pooling (`docker/pgbouncer/pgbouncer.ini`), monthly range partitioning DDL (`docker/postgres/init-partitioning-and-ha.sql`), and read-only **`CAAC_INSPECTOR` / `GROUP_AUDITOR`** regulatory oversight APIs.

### 4. Domestic China OCC External Protocol Bus (`occ/china_bus.py`)
- **TravelSky DCS Type-B**: `LDM` (Load Distribution), `CPM` (Container/Pallet ULD), and `LMC` telex codecs wired into transactional cumulative `apply_dcs_lmc` checks.
- **CAAC ATMB NTFM / AFTN / AMHS**: `FPL`/`CHG`/`DLA`/`CNL`/`DEP`/`ARR` + `SAM`/`SRM`/`SLC` CTOT slot messages with automated CCAR-121.687 release-validity & Part P FDP breach evaluation.
- **Real-Time Flight Following**: `ACARS OOOI`, `ACARS POS`, `ADS-B` JSON, and **BeiDou RDSS (`$BDTXR` / 北斗短报文)** plateau telemetry with live fuel-burn variance alerts.

### 5. Air-Gapped 3-Mode National OCC Workstation & Multi-Arch Xinchuang Delivery
- **Unified 3-Mode Frontend (`web/index.html`, `frontend/src/national_occ.ts`)**: Instant switching between **`DAG 编排`** (17-module visual DAG studio + 2D chart + vertical profile), **`OCC 统一席位`** (national 10-FIR KPI bar, high-plateau & CTOT risk queue, 24H fleet Gantt, concurrent blast-radius recompute, live DCS/ATMB/BeiDou protocol bus injector), and **`局方监管`** (multi-airline compliance matrix, MLPS3 + GM/T self-test dashboard, 5-layer cross-algorithm release audit verifier). Zero external CDN/Google Fonts links; 21 automated frontend unit tests.
- **Multi-Arch & K8s Delivery (`Dockerfile`, `docker-compose.national.yml`, `deploy/k8s/national-occ-deployment.yaml`)**: `linux/amd64` + `linux/arm64` (Kunpeng/Phytium/Kylin/UOS ready), non-root read-only rootfs, API + Worker HPA manifests, PgBouncer, Redis Streams, and MinIO S3 Object Lock WORM.

---

## Quick Start

### Local Development
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Build & verify TypeScript frontend (strict tsc + 21 unit tests + esbuild bundle)
cd frontend && npm ci && npm run check && cd ..

# Run all backend, GM/T crypto, national OCC, fuzzing & V&V benchmark tests
AEROFLOW_ALLOW_LIVE_FETCH=false python3 -m unittest discover -s tests -v

# Start workstation server (http://127.0.0.1:8765)
python3 run.py
```

### National-Scale Distributed Deployment (Multi-Arch Docker / K8s)
```bash
cp .env.example .env
# Single-node SQLite WAL:
docker compose up --build -d

# Full China National OCC cluster (2x API + Stateless Worker Pool + PG 16 + PgBouncer + Redis Streams + MinIO WORM):
docker compose -f docker-compose.national.yml up --build -d

# Kubernetes production manifests (API HPA 2->20, Worker HPA 4->50, NetworkPolicy, PDB):
kubectl apply -f deploy/k8s/national-occ-deployment.yaml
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


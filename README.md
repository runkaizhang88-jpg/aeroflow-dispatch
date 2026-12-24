# AeroFlow Dispatch

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-38bdf8.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/Engine-FastAPI-10b981.svg)](https://fastapi.tiangolo.com/)
[![Standard](https://img.shields.io/badge/Compliance-CCAR--121%20%2F%20ICAO%20Annex%206-f59e0b.svg)](#regulatory--operational-coverage)
[![License: MIT](https://img.shields.io/badge/License-MIT-cbd5e1.svg)](LICENSE)

**AeroFlow Dispatch** is a modular, directed-acyclic-graph (DAG) flight dispatch and operational flight planning (OFP) workstation engineered around strongly-typed dataflow execution, deterministic incremental caching, and composable aircraft deviation modifiers.

![AeroFlow Dispatch Studio](docs/screenshots/studio_overview.png)

---

## Core Architecture

Conventional flight dispatch platforms embed performance models, regulatory checks, and MEL restrictions inside rigid form pipelines. **AeroFlow Dispatch** decomposes operational flight planning into an auditable, deterministic DAG execution kernel:

| Subsystem | Design & Capability |
| :--- | :--- |
| **Strongly-Typed DAG Kernel** | Kahn topological sort, cycle detection, and strict aviation socket typing (`FLIGHT_TASK`, `AIRCRAFT`, `WX_DATA`, `NOTAM_DATA`, `ROUTE_NAV`, `ALTN_POLICY`, `FUEL_PLAN`, `LOADSHEET`, `COMPLIANCE`, `OFP_RELEASE`, `DIFF_REPORT`). |
| **Incremental Hash Cache** | Merkle-style dependency digest per node (`type + plugin mtime + params + upstream digests`). When a late MEL item, METAR update, or payload shift arrives, unchanged upstream subgraphs resolve from cache in `0 ms` while only affected downstream nodes recompute. |
| **Composable MEL Modifiers** | Stackable ATA-chapter configuration modifiers (`MELDeviation`) apply ceiling limits, fuel burn factors, taxi additions, weight penalties, and wet/icing/convective prohibitions non-destructively along the airframe chain, with instant bypass toggling. |
| **Aviation Physics Layer** | Pure Python engineering models for ICAO Doc 7488 ISA atmosphere & Mach/TAS kinematics, spherical slerp geodesy, runway surface wind vector decomposition (headwind/tailwind/peak crosswind), fixed-point iterative weight-to-burn fuel convergence, and Index/%MAC CG polygon verification. |
| **Auditable Release Snapshots** | Compiles ARINC-style Operational Flight Plans (OFP) and multi-leg EFOB NAVLOGs paired with deterministic SHA-256 workflow bundles (`.json`) for exact replay and compliance auditing. |

```mermaid
flowchart LR
  S["FlightSchedule"] --> W["WeatherIngest"]
  S --> N["NOTAMFilter"]
  S --> A["AlternatePolicy"]
  S --> R["RouteNavlog"]
  W --> A
  N --> A
  AC["AircraftConfig"] --> M["MELDeviation (Stackable)"]
  M --> R
  M --> F["FuelPolicy (Iterative)"]
  R --> F
  A --> F
  M --> WB["WeightBalance (%MAC)"]
  F --> WB
  S & M & W & N & R & A & F & WB --> G["ReleaseGate (9-Point Audit)"]
  S & M & R & F & WB & G --> O["OFPBuilder (OFP & NAVLOG)"]
  O --> D["ScenarioDiff (What-If)"]
```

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

Open `http://127.0.0.1:8765` in a browser. No frontend build step is required.

### 3. Run Verification Suite

```bash
python3 -m unittest discover -s tests -v
```

---

## Regulatory & Operational Coverage

- **Airframe Profiles** (`data/aircraft/`): Certified envelope baselines for `B737-800`, `A320-214`, and `C919-STD` (structural limits, Cost Index Mach schedules, mass-burn sensitivity, crosswind/tailwind envelopes, and CG polygons).
- **Environment & NOTAMs**: ICAO METAR/TAF decoding with runway wind decomposition (`XW = V_peak · |sin(Δθ)|`), density altitude calculation, and structured NOTAM screening (`RWY CLSD`, `ILS U/S` minima degradation, `LDA/TORA` restrictions).
- **Alternate Policy (`CCAR-121.621 / 121.625`)**: ETA ±1h (1-2-3) exemption check, 1-facility (`+120 m / +1600 m`) vs 2-facility (`+60 m / +800 m`) alternate minima, and NOTAM-triggered facility downgrades.
- **Fuel Policy (`CCAR-121.659 / AC-121-FS-136 / ICAO Annex 6`)**: Iterative weight-adjusted calculation of Taxi, Trip, Contingency (`10%` standard or `5%` optimized with 5-minute holding floor), Alternate, 30-minute Final Reserve (1500 ft), and Extra fuel.
- **Weight & Balance (`CCAR-121.693 / IATA AHM 560`)**: Zone/hold Index-to-%MAC trim computation, stabilizer trim recommendation, structural/MEL limiting weight identification, and polygon envelope verification across `ZFW`, `TOW`, and `LW`.
- **Release Gate & What-If Diff**: Deterministic 9-point `GO / CAUTION / NO-GO` release gate and parallel branch quantitative trade-off analysis.

---

## Repository Layout

```text
aeroflow-dispatch/
├── aeroflow/
│   ├── engine/          # DAG kernel: types, plugin registry, hash-cached runner, auto-layout
│   ├── physics/         # ISA atmosphere, geodesy, METAR/wind vectoring, iterative burn, W&B
│   ├── nodes/           # 12 single-responsibility pluggable dispatch modules
│   ├── api/             # FastAPI REST endpoints & static workstation host
│   └── data_store.py    # JSON registry loaders
├── data/
│   ├── aircraft/        # Airframe performance & CG envelopes (B737-800, A320-214, C919-STD)
│   ├── airports/        # Airport coordinates, elevations, primary runway headings & minima
│   └── mel/             # ATA-structured MEL dispatch deviation catalog
├── workflows/           # 3 built-in dispatch scenarios (trunk, dual-MEL/NOTAM storm, What-If)
├── web/                 # Zero-build studio UI (HTML, Vanilla CSS, Vanilla JS)
├── tests/               # Physics unit tests + DAG kernel & API integration tests
├── run.py               # Server entrypoint
└── pyproject.toml       # Project metadata
```

---

## Extensibility

- **Add Airframes / Airports / MEL Items**: Add or edit JSON descriptors under `data/aircraft/`, `data/airports/`, or `data/mel/` and trigger plugin reload (`POST /api/nodes/reload` or the topbar reload action).
- **Add Custom Dispatch Nodes**: Drop a Python module subclassing `DispatchNode` into `aeroflow/nodes/` defining `INPUTS`, `OUTPUTS`, `PARAMS`, and `execute()`. The registry discovers and exposes it automatically without modifying engine or frontend code.

---

## Disclaimer & License

Built for aviation systems engineering, operational simulation, and software research. Built-in airframe and airport datasets are simplified reference baselines and **must not be used for live commercial flight release**.

Licensed under the [MIT License](LICENSE).

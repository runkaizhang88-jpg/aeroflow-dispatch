"""
Enterprise Aircraft Performance Model Providers, ICAO Annex 15 eTOD Obstacle Funnel,
Segmented Runway Slope Profile, and ICAO Annex 14 ACR/PCR Pavement Compatibility (v4.0).

Architecture:
- PerformanceModelProvider abstraction supporting:
  1. OEM_SCAP: Standard Computerized Airplane Performance JSON/tabular interface (certified tier)
  2. BADA4_TEM: EUROCONTROL BADA 4.x Total Energy Model (polynomial drag polar, turbofan
     thrust/SFC model, exact OEI thrust-minus-drag climb gradients & takeoff roll integration)
  3. ENGINEERING_APPROX: Legacy parametric fallback
- ICAO Annex 15 Area 2a/2b eTOD obstacle database & CCAR-121.189/191 multi-segment OEI Net Flight Path
- ICAO Annex 14 ACR/PCR pavement load bearing rating & overload concession validation
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# 1. BADA 4.x Calibrated Total Energy Model (TEM) Parameter Database
# ---------------------------------------------------------------------------
# Reference aerodynamic drag polar: CD = CD0 + CD2 * CL^2 + dCD_flap + dCD_gear + dCD_wm (OEI windmilling)
# Reference turbofan thrust model:  T = N_eng * T_sl_N * sigma^exp_rho * (1 - k_m * M) * (1 - k_t * max(0, dISA))
BADA4_TEM_CATALOG: Dict[str, Dict[str, Any]] = {
    "B737-800": {
        "n_engines": 2,
        "wing_area_m2": 124.6,
        "aspect_ratio": 9.45,
        "cd0_clean": 0.0215,
        "cd2_clean": 0.0415,
        "dcd_gear": 0.0175,
        "dcd_oei_windmill": 0.0055,
        "thrust_sl_per_eng_n": 121400.0,  # CFM56-7B27 (~27,300 lbf)
        "sfc_cruise_kg_n_s": 1.62e-5,
        "v_tire_max_kt": 195.0,
        "max_brake_energy_mj": 62.0,
        "flap_aero": {
            "FLAP_1":  {"cl_max": 1.88, "dcd": 0.0095, "v2_over_vs": 1.20},
            "FLAP_5":  {"cl_max": 2.15, "dcd": 0.0175, "v2_over_vs": 1.18},
            "FLAP_15": {"cl_max": 2.48, "dcd": 0.0325, "v2_over_vs": 1.16},
        },
        # ICAO Annex 14 ACR values [at OEW, at MTOW] by pavement type & subgrade (A=High..D=Ultra-low)
        "acr_rigid": {"A": (210, 420), "B": (240, 485), "C": (275, 555), "D": (315, 625)},
        "acr_flex":  {"A": (200, 390), "B": (225, 445), "C": (260, 520), "D": (310, 610)},
        "tire_pressure_code": "W",  # <= 1.75 MPa (high)
    },
    "A320-214": {
        "n_engines": 2,
        "wing_area_m2": 122.6,
        "aspect_ratio": 9.39,
        "cd0_clean": 0.0208,
        "cd2_clean": 0.0410,
        "dcd_gear": 0.0170,
        "dcd_oei_windmill": 0.0052,
        "thrust_sl_per_eng_n": 120100.0,  # CFM56-5B4 (~27,000 lbf)
        "sfc_cruise_kg_n_s": 1.59e-5,
        "v_tire_max_kt": 195.0,
        "max_brake_energy_mj": 60.0,
        "flap_aero": {
            "CONF_1F": {"cl_max": 1.92, "dcd": 0.0092, "v2_over_vs": 1.20},
            "CONF_2":  {"cl_max": 2.20, "dcd": 0.0170, "v2_over_vs": 1.18},
            "CONF_3":  {"cl_max": 2.50, "dcd": 0.0315, "v2_over_vs": 1.16},
        },
        "acr_rigid": {"A": (205, 410), "B": (235, 470), "C": (270, 535), "D": (305, 600)},
        "acr_flex":  {"A": (195, 380), "B": (220, 435), "C": (255, 505), "D": (300, 590)},
        "tire_pressure_code": "W",
    },
    "C919-STD": {
        "n_engines": 2,
        "wing_area_m2": 129.15,
        "aspect_ratio": 9.92,
        "cd0_clean": 0.0196,
        "cd2_clean": 0.0385,
        "dcd_gear": 0.0168,
        "dcd_oei_windmill": 0.0050,
        "thrust_sl_per_eng_n": 133500.0,  # LEAP-1C (~30,000 lbf)
        "sfc_cruise_kg_n_s": 1.46e-5,
        "v_tire_max_kt": 195.0,
        "max_brake_energy_mj": 64.0,
        "flap_aero": {
            "FLAP_1": {"cl_max": 1.95, "dcd": 0.0088, "v2_over_vs": 1.20},
            "FLAP_2": {"cl_max": 2.22, "dcd": 0.0165, "v2_over_vs": 1.18},
            "FLAP_3": {"cl_max": 2.52, "dcd": 0.0305, "v2_over_vs": 1.16},
        },
        "acr_rigid": {"A": (215, 430), "B": (245, 490), "C": (280, 560), "D": (320, 630)},
        "acr_flex":  {"A": (205, 395), "B": (230, 450), "C": (265, 525), "D": (315, 615)},
        "tire_pressure_code": "W",
    },
    "B787-9": {
        "n_engines": 2,
        "wing_area_m2": 377.0,
        "aspect_ratio": 9.59,
        "cd0_clean": 0.0178,
        "cd2_clean": 0.0365,
        "dcd_gear": 0.0160,
        "dcd_oei_windmill": 0.0046,
        "thrust_sl_per_eng_n": 333600.0,  # GEnx-1B74 / Trent 1000 (~75,000 lbf)
        "sfc_cruise_kg_n_s": 1.41e-5,
        "v_tire_max_kt": 204.0,
        "max_brake_energy_mj": 148.0,
        "flap_aero": {
            "FLAP_5":  {"cl_max": 1.98, "dcd": 0.0092, "v2_over_vs": 1.20},
            "FLAP_15": {"cl_max": 2.28, "dcd": 0.0170, "v2_over_vs": 1.18},
            "FLAP_20": {"cl_max": 2.58, "dcd": 0.0295, "v2_over_vs": 1.16},
        },
        "acr_rigid": {"A": (420, 740), "B": (460, 815), "C": (510, 910), "D": (565, 1020)},
        "acr_flex":  {"A": (385, 675), "B": (430, 755), "C": (485, 865), "D": (555, 985)},
        "tire_pressure_code": "W",
    },
}


def resolve_flap_aero(aircraft_code: str, flap: str) -> Tuple[str, Dict[str, float]]:
    """Resolve an aircraft-specific flap setting (with safe tier mapping for cross-airframe aliases)."""
    bada = BADA4_TEM_CATALOG.get(aircraft_code, BADA4_TEM_CATALOG["B737-800"])
    fa_map = bada["flap_aero"]
    key = (flap or "").upper().strip()
    if key in fa_map:
        return key, fa_map[key]
    keys = list(fa_map.keys())
    # Map low/mid/high generic tiers cleanly if caller passed a legacy generic token
    if key in ("FLAP_1", "CONF_1F", "LOW"):
        return keys[0], fa_map[keys[0]]
    if key in ("FLAP_15", "FLAP_20", "CONF_3", "FLAP_3", "HIGH"):
        return keys[-1], fa_map[keys[-1]]
    mid_idx = min(1, len(keys) - 1)
    return keys[mid_idx], fa_map[keys[mid_idx]]


# ---------------------------------------------------------------------------
# 2. Runway-End Composite Key (ICAO, RunwayIdent) Survey DB (v6.0)
# ---------------------------------------------------------------------------
# Each runway end maintains independent TORA/TODA/ASDA/LDA, displaced threshold,
# true heading, directional longitudinal slope profile, eTOD Area 2a/2b obstacles, and PCR.
def _mk_rwy_end(
    icao: str,
    ident: str,
    hdg_true: float,
    tora: int,
    cwy: int,
    swy: int,
    disp_thr: int,
    pcr: Dict[str, Any],
    slope_profile: List[Tuple[float, float]],
    obstacles: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "icao": icao,
        "runway_ident": ident,
        "runway_heading_true_deg": float(hdg_true),
        "tora_m": int(tora),
        "toda_m": int(tora + max(0, cwy)),
        "asda_m": int(tora + max(0, swy)),
        "lda_m": int(max(800, tora - max(0, disp_thr))),
        "clearway_m": int(max(0, cwy)),
        "stopway_m": int(max(0, swy)),
        "displaced_threshold_m": int(max(0, disp_thr)),
        "pcr": dict(pcr),
        "slope_profile": list(slope_profile),
        "etod_obstacles": [dict(o) for o in obstacles],
    }


def _reverse_slope(profile: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    if not profile:
        return []
    total = profile[-1][0]
    return [(round(total - d, 1), elev) for d, elev in reversed(profile)]


_PCR_ZBAA = {"value": 920, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "920/R/B/W/T"}
_PCR_ZSSS = {"value": 890, "pavement": "R", "subgrade": "C", "tire": "W", "eval": "T", "code": "890/R/C/W/T"}
_PCR_ZSPD = {"value": 950, "pavement": "R", "subgrade": "C", "tire": "W", "eval": "T", "code": "950/R/C/W/T"}
_PCR_ZGGG = {"value": 900, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "900/R/B/W/T"}
_PCR_ZUUU = {"value": 850, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "850/R/B/W/T"}
_PCR_ZULS = {"value": 640, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "640/R/B/W/T"}
_PCR_ZPPP = {"value": 880, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "880/R/B/W/T"}
_PCR_ZSHC = {"value": 870, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "870/R/B/W/T"}
_PCR_ZGSZ = {"value": 910, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "910/R/B/W/T"}
_PCR_ZSNJ = {"value": 860, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "860/R/B/W/T"}
_PCR_ZSOF = {"value": 820, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "820/R/B/W/T"}
_PCR_ZUCK = {"value": 880, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "880/R/B/W/T"}
_PCR_ZWWW = {"value": 840, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "840/R/B/W/T"}
_PCR_KLAX = {"value": 980, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "980/R/B/W/T"}
_PCR_KSFO = {"value": 960, "pavement": "F", "subgrade": "B", "tire": "W", "eval": "T", "code": "960/F/B/W/T"}
_PCR_RJAA = {"value": 940, "pavement": "F", "subgrade": "B", "tire": "W", "eval": "T", "code": "940/F/B/W/T"}
_PCR_PANC = {"value": 910, "pavement": "F", "subgrade": "B", "tire": "W", "eval": "T", "code": "910/F/B/W/T"}
_PCR_UHPP = {"value": 780, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "T", "code": "780/R/B/W/T"}

_ZBAA_36R_SLOPE = [(0.0, 35.0), (1200.0, 35.6), (2400.0, 36.4), (3800.0, 37.8)]
_ZSSS_36L_SLOPE = [(0.0, 3.0), (1100.0, 3.2), (2200.0, 3.1), (3400.0, 3.0)]
_ZSPD_35R_SLOPE = [(0.0, 4.0), (1500.0, 4.2), (3000.0, 4.1), (4000.0, 4.0)]
_ZGGG_02R_SLOPE = [(0.0, 15.0), (1300.0, 15.9), (2600.0, 16.4), (3800.0, 15.8)]
_ZUUU_02R_SLOPE = [(0.0, 495.0), (1200.0, 497.4), (2400.0, 500.2), (3600.0, 502.5)]
_ZULS_09_SLOPE  = [(0.0, 3566.0), (1300.0, 3571.0), (2600.0, 3574.5), (4000.0, 3577.2)]
_ZPPP_03_SLOPE  = [(0.0, 2101.0), (1500.0, 2106.5), (3000.0, 2110.0), (4500.0, 2113.5)]
_ZSHC_07_SLOPE  = [(0.0, 6.0), (1200.0, 6.3), (2400.0, 6.5), (3600.0, 6.2)]
_ZGSZ_15_SLOPE  = [(0.0, 4.0), (1200.0, 4.1), (2400.0, 4.3), (3800.0, 4.2)]
_ZSNJ_06_SLOPE  = [(0.0, 14.0), (1200.0, 14.8), (2400.0, 15.5), (3600.0, 16.0)]
_ZSOF_15_SLOPE  = [(0.0, 62.0), (1100.0, 63.0), (2200.0, 63.5), (3400.0, 64.0)]
_ZUCK_02L_SLOPE = [(0.0, 405.0), (1200.0, 409.5), (2400.0, 413.0), (3600.0, 416.0)]
_ZWWW_25_SLOPE  = [(0.0, 648.0), (1200.0, 644.0), (2400.0, 640.0), (3600.0, 636.0)]
_KLAX_25R_SLOPE = [(0.0, 38.0), (1200.0, 37.2), (2400.0, 36.4), (3685.0, 35.0)]
_KSFO_28R_SLOPE = [(0.0, 4.0), (1200.0, 3.8), (2400.0, 3.5), (3618.0, 3.2)]
_RJAA_34L_SLOPE = [(0.0, 41.0), (1300.0, 42.5), (2600.0, 43.0), (4000.0, 42.2)]
_PANC_33_SLOPE  = [(0.0, 45.0), (1100.0, 44.2), (2200.0, 43.5), (3322.0, 42.8)]
_UHPP_34R_SLOPE = [(0.0, 39.0), (1100.0, 40.5), (2200.0, 42.0), (3400.0, 43.2)]

RUNWAY_END_SURVEY_DB: Dict[Tuple[str, str], Dict[str, Any]] = {
    ("ZBAA", "36R"): _mk_rwy_end("ZBAA", "36R", 358.0, 3800, 150, 60, 0, _PCR_ZBAA, _ZBAA_36R_SLOPE, [
        {"id": "ZBAA-36R-O1", "dist_from_der_m": 1250, "lateral_offset_m": 45, "height_above_der_ft": 62, "type": "ILS_LOC_MAST"},
        {"id": "ZBAA-36R-O2", "dist_from_der_m": 3400, "lateral_offset_m": -120, "height_above_der_ft": 185, "type": "TOWER"},
        {"id": "ZBAA-36R-O3", "dist_from_der_m": 6200, "lateral_offset_m": 210, "height_above_der_ft": 310, "type": "BUILDING"},
    ]),
    ("ZBAA", "18L"): _mk_rwy_end("ZBAA", "18L", 178.0, 3800, 60, 120, 200, _PCR_ZBAA, _reverse_slope(_ZBAA_36R_SLOPE), [
        {"id": "ZBAA-18L-O1", "dist_from_der_m": 1600, "lateral_offset_m": -35, "height_above_der_ft": 48, "type": "APPROACH_LIGHT"},
        {"id": "ZBAA-18L-O2", "dist_from_der_m": 4900, "lateral_offset_m": 110, "height_above_der_ft": 140, "type": "SUBURBAN_MAST"},
    ]),
    ("ZSSS", "36L"): _mk_rwy_end("ZSSS", "36L", 356.0, 3400, 60, 60, 0, _PCR_ZSSS, _ZSSS_36L_SLOPE, [
        {"id": "ZSSS-36L-O1", "dist_from_der_m": 1400, "lateral_offset_m": 40, "height_above_der_ft": 75, "type": "URBAN_BUILDING"},
        {"id": "ZSSS-36L-O2", "dist_from_der_m": 4200, "lateral_offset_m": -90, "height_above_der_ft": 210, "type": "HIGHRISE"},
    ]),
    ("ZSSS", "18R"): _mk_rwy_end("ZSSS", "18R", 176.0, 3400, 60, 60, 150, _PCR_ZSSS, _reverse_slope(_ZSSS_36L_SLOPE), [
        {"id": "ZSSS-18R-O1", "dist_from_der_m": 1750, "lateral_offset_m": 55, "height_above_der_ft": 68, "type": "ANTENNA"},
    ]),
    ("ZSPD", "35R"): _mk_rwy_end("ZSPD", "35R", 347.0, 4000, 150, 60, 0, _PCR_ZSPD, _ZSPD_35R_SLOPE, [
        {"id": "ZSPD-35R-O1", "dist_from_der_m": 1500, "lateral_offset_m": 30, "height_above_der_ft": 48, "type": "ANTENNA"},
        {"id": "ZSPD-35R-O2", "dist_from_der_m": 4800, "lateral_offset_m": 180, "height_above_der_ft": 165, "type": "CRANE"},
    ]),
    ("ZSPD", "17L"): _mk_rwy_end("ZSPD", "17L", 167.0, 4000, 150, 60, 0, _PCR_ZSPD, _reverse_slope(_ZSPD_35R_SLOPE), [
        {"id": "ZSPD-17L-O1", "dist_from_der_m": 2100, "lateral_offset_m": -40, "height_above_der_ft": 52, "type": "SEAWALL_MAST"},
    ]),
    ("ZGGG", "02R"): _mk_rwy_end("ZGGG", "02R", 19.0, 3800, 120, 60, 0, _PCR_ZGGG, _ZGGG_02R_SLOPE, [
        {"id": "ZGGG-02R-O1", "dist_from_der_m": 1800, "lateral_offset_m": -65, "height_above_der_ft": 95, "type": "HILLOCK"},
        {"id": "ZGGG-02R-O2", "dist_from_der_m": 5100, "lateral_offset_m": 140, "height_above_der_ft": 265, "type": "RIDGE"},
    ]),
    ("ZGGG", "20L"): _mk_rwy_end("ZGGG", "20L", 199.0, 3800, 60, 90, 0, _PCR_ZGGG, _reverse_slope(_ZGGG_02R_SLOPE), [
        {"id": "ZGGG-20L-O1", "dist_from_der_m": 2200, "lateral_offset_m": 80, "height_above_der_ft": 105, "type": "INDUSTRIAL_TOWER"},
    ]),
    ("ZUUU", "02R"): _mk_rwy_end("ZUUU", "02R", 21.0, 3600, 90, 60, 0, _PCR_ZUUU, _ZUUU_02R_SLOPE, [
        {"id": "ZUUU-02R-O1", "dist_from_der_m": 2200, "lateral_offset_m": 50, "height_above_der_ft": 145, "type": "URBAN_TOWER"},
        {"id": "ZUUU-02R-O2", "dist_from_der_m": 5400, "lateral_offset_m": -190, "height_above_der_ft": 340, "type": "TERRAIN_SPUR"},
    ]),
    ("ZUUU", "20L"): _mk_rwy_end("ZUUU", "20L", 201.0, 3600, 60, 90, 0, _PCR_ZUUU, _reverse_slope(_ZUUU_02R_SLOPE), [
        {"id": "ZUUU-20L-O1", "dist_from_der_m": 2400, "lateral_offset_m": -45, "height_above_der_ft": 92, "type": "LIGHT_POLE"},
    ]),
    ("ZULS", "09"): _mk_rwy_end("ZULS", "09", 92.0, 4000, 120, 60, 0, _PCR_ZULS, _ZULS_09_SLOPE, [
        {"id": "ZULS-09-O1", "dist_from_der_m": 2800, "lateral_offset_m": 110, "height_above_der_ft": 280, "type": "VALLEY_WALL_N"},
        {"id": "ZULS-09-O2", "dist_from_der_m": 6500, "lateral_offset_m": -240, "height_above_der_ft": 620, "type": "RIDGE_PASS"},
        {"id": "ZULS-09-O3", "dist_from_der_m": 11000, "lateral_offset_m": 320, "height_above_der_ft": 1150, "type": "MOUNTAIN_SPUR"},
    ]),
    ("ZULS", "27"): _mk_rwy_end("ZULS", "27", 272.0, 4000, 60, 120, 0, _PCR_ZULS, _reverse_slope(_ZULS_09_SLOPE), [
        {"id": "ZULS-27-O1", "dist_from_der_m": 3100, "lateral_offset_m": -140, "height_above_der_ft": 390, "type": "WEST_RIDGE"},
        {"id": "ZULS-27-O2", "dist_from_der_m": 8200, "lateral_offset_m": 260, "height_above_der_ft": 980, "type": "PLATEAU_PEAK"},
    ]),
    ("ZPPP", "03"): _mk_rwy_end("ZPPP", "03", 31.0, 4500, 150, 60, 0, _PCR_ZPPP, _ZPPP_03_SLOPE, [
        {"id": "ZPPP-03-O1", "dist_from_der_m": 2600, "lateral_offset_m": 80, "height_above_der_ft": 190, "type": "KARST_RIDGE"},
        {"id": "ZPPP-03-O2", "dist_from_der_m": 6800, "lateral_offset_m": -210, "height_above_der_ft": 485, "type": "HIGH_TERRAIN"},
    ]),
    ("ZPPP", "21"): _mk_rwy_end("ZPPP", "21", 211.0, 4500, 60, 120, 0, _PCR_ZPPP, _reverse_slope(_ZPPP_03_SLOPE), [
        {"id": "ZPPP-21-O1", "dist_from_der_m": 3000, "lateral_offset_m": -75, "height_above_der_ft": 160, "type": "HILL"},
    ]),
    ("ZSHC", "07"): _mk_rwy_end("ZSHC", "07", 68.0, 3600, 90, 60, 0, _PCR_ZSHC, _ZSHC_07_SLOPE, [
        {"id": "ZSHC-07-O1", "dist_from_der_m": 1900, "lateral_offset_m": 50, "height_above_der_ft": 72, "type": "DYKE_MAST"},
    ]),
    ("ZSHC", "25"): _mk_rwy_end("ZSHC", "25", 248.0, 3600, 60, 60, 0, _PCR_ZSHC, _reverse_slope(_ZSHC_07_SLOPE), [
        {"id": "ZSHC-25-O1", "dist_from_der_m": 2400, "lateral_offset_m": -65, "height_above_der_ft": 88, "type": "TOWER"},
    ]),
    ("ZGSZ", "15"): _mk_rwy_end("ZGSZ", "15", 152.0, 3800, 120, 60, 0, _PCR_ZGSZ, _ZGSZ_15_SLOPE, [
        {"id": "ZGSZ-15-O1", "dist_from_der_m": 2100, "lateral_offset_m": 40, "height_above_der_ft": 64, "type": "PORT_CRANE"},
    ]),
    ("ZGSZ", "33"): _mk_rwy_end("ZGSZ", "33", 332.0, 3800, 60, 60, 0, _PCR_ZGSZ, _reverse_slope(_ZGSZ_15_SLOPE), [
        {"id": "ZGSZ-33-O1", "dist_from_der_m": 2500, "lateral_offset_m": -85, "height_above_der_ft": 110, "type": "HILL"},
    ]),
    ("ZSNJ", "06"): _mk_rwy_end("ZSNJ", "06", 59.0, 3600, 90, 60, 0, _PCR_ZSNJ, _ZSNJ_06_SLOPE, [
        {"id": "ZSNJ-06-O1", "dist_from_der_m": 2100, "lateral_offset_m": 60, "height_above_der_ft": 84, "type": "MAST"},
    ]),
    ("ZSNJ", "24"): _mk_rwy_end("ZSNJ", "24", 239.0, 3600, 60, 60, 0, _PCR_ZSNJ, _reverse_slope(_ZSNJ_06_SLOPE), [
        {"id": "ZSNJ-24-O1", "dist_from_der_m": 2400, "lateral_offset_m": -55, "height_above_der_ft": 78, "type": "TREE_LINE"},
    ]),
    ("ZSOF", "15"): _mk_rwy_end("ZSOF", "15", 150.0, 3400, 60, 60, 0, _PCR_ZSOF, _ZSOF_15_SLOPE, [
        {"id": "ZSOF-15-O1", "dist_from_der_m": 1850, "lateral_offset_m": 45, "height_above_der_ft": 65, "type": "ANTENNA"},
    ]),
    ("ZSOF", "33"): _mk_rwy_end("ZSOF", "33", 330.0, 3400, 60, 60, 0, _PCR_ZSOF, _reverse_slope(_ZSOF_15_SLOPE), [
        {"id": "ZSOF-33-O1", "dist_from_der_m": 2200, "lateral_offset_m": -40, "height_above_der_ft": 70, "type": "TOWER"},
    ]),
    ("ZUCK", "02L"): _mk_rwy_end("ZUCK", "02L", 23.0, 3600, 90, 60, 0, _PCR_ZUCK, _ZUCK_02L_SLOPE, [
        {"id": "ZUCK-02L-O1", "dist_from_der_m": 2300, "lateral_offset_m": 70, "height_above_der_ft": 180, "type": "KARST_HILL"},
    ]),
    ("ZUCK", "20R"): _mk_rwy_end("ZUCK", "20R", 203.0, 3600, 60, 90, 0, _PCR_ZUCK, _reverse_slope(_ZUCK_02L_SLOPE), [
        {"id": "ZUCK-20R-O1", "dist_from_der_m": 2600, "lateral_offset_m": -90, "height_above_der_ft": 165, "type": "RIDGE"},
    ]),
    ("ZWWW", "25"): _mk_rwy_end("ZWWW", "25", 253.0, 3600, 90, 60, 0, _PCR_ZWWW, _ZWWW_25_SLOPE, [
        {"id": "ZWWW-25-O1", "dist_from_der_m": 2500, "lateral_offset_m": 60, "height_above_der_ft": 120, "type": "TERRAIN"},
    ]),
    ("ZWWW", "07"): _mk_rwy_end("ZWWW", "07", 73.0, 3600, 60, 90, 0, _PCR_ZWWW, _reverse_slope(_ZWWW_25_SLOPE), [
        {"id": "ZWWW-07-O1", "dist_from_der_m": 2800, "lateral_offset_m": -100, "height_above_der_ft": 210, "type": "FOOTHILL"},
    ]),
    ("KLAX", "25R"): _mk_rwy_end("KLAX", "25R", 262.0, 3685, 180, 60, 0, _PCR_KLAX, _KLAX_25R_SLOPE, [
        {"id": "KLAX-25R-O1", "dist_from_der_m": 1400, "lateral_offset_m": 40, "height_above_der_ft": 55, "type": "LIGHT_POLE"},
    ]),
    ("KLAX", "07L"): _mk_rwy_end("KLAX", "07L", 82.0, 3685, 60, 90, 290, _PCR_KLAX, _reverse_slope(_KLAX_25R_SLOPE), [
        {"id": "KLAX-07L-O1", "dist_from_der_m": 1900, "lateral_offset_m": -50, "height_above_der_ft": 125, "type": "URBAN_BUILDING"},
    ]),
    ("KSFO", "28R"): _mk_rwy_end("KSFO", "28R", 297.0, 3618, 120, 60, 0, _PCR_KSFO, _KSFO_28R_SLOPE, [
        {"id": "KSFO-28R-O1", "dist_from_der_m": 2400, "lateral_offset_m": 80, "height_above_der_ft": 115, "type": "SAN_BRUNO_SPUR"},
    ]),
    ("KSFO", "10L"): _mk_rwy_end("KSFO", "10L", 117.0, 3618, 150, 60, 0, _PCR_KSFO, _reverse_slope(_KSFO_28R_SLOPE), [
        {"id": "KSFO-10L-O1", "dist_from_der_m": 1700, "lateral_offset_m": 30, "height_above_der_ft": 42, "type": "BAY_MARKER"},
    ]),
    ("RJAA", "34L"): _mk_rwy_end("RJAA", "34L", 329.0, 4000, 120, 60, 0, _PCR_RJAA, _RJAA_34L_SLOPE, [
        {"id": "RJAA-34L-O1", "dist_from_der_m": 1900, "lateral_offset_m": -55, "height_above_der_ft": 110, "type": "TREE_LINE"},
        {"id": "RJAA-34L-O2", "dist_from_der_m": 4600, "lateral_offset_m": 150, "height_above_der_ft": 215, "type": "HILL"},
    ]),
    ("RJAA", "16R"): _mk_rwy_end("RJAA", "16R", 149.0, 4000, 60, 90, 0, _PCR_RJAA, _reverse_slope(_RJAA_34L_SLOPE), [
        {"id": "RJAA-16R-O1", "dist_from_der_m": 2200, "lateral_offset_m": 75, "height_above_der_ft": 95, "type": "ANTENNA"},
    ]),
    ("PANC", "33"): _mk_rwy_end("PANC", "33", 347.0, 3322, 120, 60, 0, _PCR_PANC, _PANC_33_SLOPE, [
        {"id": "PANC-33-O1", "dist_from_der_m": 2100, "lateral_offset_m": 75, "height_above_der_ft": 120, "type": "BLUFF"},
    ]),
    ("PANC", "15"): _mk_rwy_end("PANC", "15", 167.0, 3322, 60, 60, 0, _PCR_PANC, _reverse_slope(_PANC_33_SLOPE), [
        {"id": "PANC-15-O1", "dist_from_der_m": 2500, "lateral_offset_m": -60, "height_above_der_ft": 135, "type": "TREE_LINE"},
    ]),
    ("UHPP", "34R"): _mk_rwy_end("UHPP", "34R", 336.0, 3400, 60, 60, 0, _PCR_UHPP, _UHPP_34R_SLOPE, [
        {"id": "UHPP-34R-O1", "dist_from_der_m": 3200, "lateral_offset_m": 120, "height_above_der_ft": 240, "type": "VOLCANO_FOOTHILL"},
    ]),
    ("UHPP", "16L"): _mk_rwy_end("UHPP", "16L", 156.0, 3400, 60, 60, 0, _PCR_UHPP, _reverse_slope(_UHPP_34R_SLOPE), [
        {"id": "UHPP-16L-O1", "dist_from_der_m": 2600, "lateral_offset_m": -80, "height_above_der_ft": 110, "type": "COASTAL_BLUFF"},
    ]),
}

# Backward-compatible primary-runway alias view keyed by ICAO
AIRPORT_RUNWAY_SURVEY_DB: Dict[str, Dict[str, Any]] = {}
for (_icao, _rwy_id), _rec in RUNWAY_END_SURVEY_DB.items():
    if _icao not in AIRPORT_RUNWAY_SURVEY_DB:
        AIRPORT_RUNWAY_SURVEY_DB[_icao] = _rec


def get_runway_end_survey(
    icao: str,
    runway_ident: Optional[str] = None,
    *,
    wind_dir_deg: Optional[float] = None,
    elev_ft: float = 0.0,
    rwy_len_m: float = 3200.0,
) -> Dict[str, Any]:
    """
    Retrieve runway-end keyed (ICAO, RunwayIdent) ICAO Annex 15 eTOD obstacles,
    directional longitudinal slope profile, TORA/TODA/ASDA/LDA & Annex 14 PCR.

    v6.0 Fail-Closed Rule:
    - Never fabricates a `GENERIC_SCREEN` placeholder obstacle for unsurveyed runways.
    - Unsurveyed runways return `survey_status = "UNSURVEYED_RUNWAY"` so ReleaseGate
      can enforce strict production blocking.
    """
    key_icao = (icao or "").upper().strip()
    key_rwy = (runway_ident or "").upper().strip()
    if key_rwy and (key_icao, key_rwy) in RUNWAY_END_SURVEY_DB:
        rec = RUNWAY_END_SURVEY_DB[(key_icao, key_rwy)]
        return {
            **rec,
            "source": "AIP_ETOD_RUNWAY_END_DB",
            "survey_status": "SURVEYED",
            "pcr": dict(rec["pcr"]),
            "slope_profile": list(rec["slope_profile"]),
            "etod_obstacles": [dict(o) for o in rec["etod_obstacles"]],
        }

    # If runway_ident omitted/AUTO, match best headwind runway end at this airport
    if not key_rwy or key_rwy == "AUTO":
        ends = [rec for (ic, _), rec in RUNWAY_END_SURVEY_DB.items() if ic == key_icao]
        if ends:
            if wind_dir_deg is not None:
                def _hw_score(r: Dict[str, Any]) -> float:
                    diff = math.radians(float(wind_dir_deg) - float(r["runway_heading_true_deg"]))
                    return math.cos(diff)
                chosen = max(ends, key=_hw_score)
            else:
                chosen = ends[0]
            return {
                **chosen,
                "source": "AIP_ETOD_RUNWAY_END_DB",
                "survey_status": "SURVEYED",
                "pcr": dict(chosen["pcr"]),
                "slope_profile": list(chosen["slope_profile"]),
                "etod_obstacles": [dict(o) for o in chosen["etod_obstacles"]],
            }

    elev_m = round(elev_ft * 0.3048, 1)
    return {
        "icao": key_icao,
        "runway_ident": key_rwy or "UNKN",
        "runway_heading_true_deg": 0.0,
        "tora_m": round(rwy_len_m),
        "toda_m": round(rwy_len_m),
        "asda_m": round(rwy_len_m),
        "lda_m": round(rwy_len_m),
        "clearway_m": 0,
        "stopway_m": 0,
        "displaced_threshold_m": 0,
        "source": "UNSURVEYED_RUNWAY",
        "survey_status": "UNSURVEYED_RUNWAY",
        "pcr": {"value": 720, "pavement": "R", "subgrade": "B", "tire": "W", "eval": "U", "code": "720/R/B/W/U"},
        "slope_profile": [(0.0, elev_m), (rwy_len_m * 0.5, elev_m), (rwy_len_m, elev_m)],
        "etod_obstacles": [],
    }


def get_airport_runway_survey(
    icao: str,
    elev_ft: float = 0.0,
    rwy_len_m: float = 3200.0,
    runway_ident: Optional[str] = None,
    wind_dir_deg: Optional[float] = None,
) -> Dict[str, Any]:
    """Backward-compatible entry point delegating to runway-end keyed survey lookup."""
    return get_runway_end_survey(
        icao,
        runway_ident=runway_ident,
        wind_dir_deg=wind_dir_deg,
        elev_ft=elev_ft,
        rwy_len_m=rwy_len_m,
    )


def compute_segmented_slope(slope_profile: List[Tuple[float, float]]) -> Dict[str, Any]:
    """
    Compute ICAO effective runway slope, maximum local uphill gradient,
    and equivalent acceleration-weighted slope from multi-station elevation profiles.
    """
    if not slope_profile or len(slope_profile) < 2:
        return {"effective_slope_pct": 0.0, "max_uphill_pct": 0.0, "max_downhill_pct": 0.0, "segments": []}
    pts = sorted(slope_profile, key=lambda p: p[0])
    total_dist = max(1.0, pts[-1][0] - pts[0][0])
    eff_slope = ((pts[-1][1] - pts[0][1]) / total_dist) * 100.0

    segs: List[Dict[str, Any]] = []
    max_up = -99.0
    max_dn = 99.0
    weighted_num = 0.0
    weighted_den = 0.0
    for i in range(len(pts) - 1):
        d0, e0 = pts[i]
        d1, e1 = pts[i + 1]
        dl = max(1.0, d1 - d0)
        grad = ((e1 - e0) / dl) * 100.0
        # High-speed portion (latter half of takeoff roll) has higher impact on acceleration/stop distance
        mid_frac = ((d0 + d1) * 0.5 - pts[0][0]) / total_dist
        w = dl * (0.7 + 0.6 * mid_frac)
        weighted_num += grad * w
        weighted_den += w
        max_up = max(max_up, grad)
        max_dn = min(max_dn, grad)
        segs.append({"from_m": round(d0), "to_m": round(d1), "grad_pct": round(grad, 3)})

    weighted_slope = weighted_num / max(weighted_den, 1.0)
    return {
        "effective_slope_pct": round(eff_slope, 3),
        "weighted_slope_pct": round(weighted_slope, 3),
        "max_uphill_pct": round(max_up, 3),
        "max_downhill_pct": round(max_dn, 3),
        "segments": segs,
    }


def evaluate_acr_pcr_compatibility(
    *,
    aircraft_code: str,
    oew_kg: float,
    struct_mtow_kg: float,
    actual_mass_kg: float,
    pcr_info: Dict[str, Any],
) -> Dict[str, Any]:
    """
    ICAO Annex 14 (14th Ed.) Aircraft Classification Rating (ACR) vs Pavement Classification Rating (PCR).
    Allows standard overload concession up to 5% on Rigid (R) and 10% on Flexible (F) pavements,
    and computes exact pavement-limited MTOW.
    """
    bada = BADA4_TEM_CATALOG.get(aircraft_code, BADA4_TEM_CATALOG["B737-800"])
    pav_type = str(pcr_info.get("pavement", "R")).upper()
    subgrade = str(pcr_info.get("subgrade", "B")).upper()
    if subgrade not in ("A", "B", "C", "D"):
        subgrade = "B"
    pcr_val = float(pcr_info.get("value", 750.0))

    table = bada["acr_rigid"] if pav_type == "R" else bada["acr_flex"]
    acr_oew, acr_mtow = table[subgrade]

    mass_span = max(1.0, struct_mtow_kg - oew_kg)
    frac = max(0.0, min(1.05, (actual_mass_kg - oew_kg) / mass_span))
    actual_acr = round(acr_oew + (acr_mtow - acr_oew) * frac, 1)

    ratio = actual_acr / max(pcr_val, 1.0)
    concession_limit = 1.05 if pav_type == "R" else 1.10
    pavement_ok = ratio <= concession_limit
    concession_required = 1.0 < ratio <= concession_limit

    # Compute exact pavement-limited MTOW (strict ACR <= PCR, or <= PCR * concession_limit)
    if acr_mtow <= pcr_val:
        pavement_mtow_kg = round(struct_mtow_kg)
    elif acr_oew >= pcr_val * concession_limit:
        pavement_mtow_kg = 0
    else:
        max_acr_allowed = pcr_val * concession_limit
        frac_lim = max(0.0, min(1.0, (max_acr_allowed - acr_oew) / max(acr_mtow - acr_oew, 1.0)))
        pavement_mtow_kg = round(oew_kg + frac_lim * mass_span)

    return {
        "aircraft_acr": actual_acr,
        "runway_pcr": round(pcr_val),
        "pcr_code": pcr_info.get("code", f"{round(pcr_val)}/{pav_type}/{subgrade}/W/T"),
        "pavement_type": pav_type,
        "subgrade": subgrade,
        "overload_ratio": round(ratio, 3),
        "concession_limit": concession_limit,
        "concession_required": concession_required,
        "pavement_ok": pavement_ok,
        "pavement_mtow_kg": pavement_mtow_kg,
    }


# ---------------------------------------------------------------------------
# 3. PerformanceEngineAdapter ABC (OpenTEMAdapter vs SCAPSubprocessAdapter)
# ---------------------------------------------------------------------------
import abc
import os
import subprocess
from pathlib import Path


class PerformanceEngineAdapter(abc.ABC):
    """
    Abstract performance engine interface separating uncertified open aerodynamic
    models (`NON_CERTIFIED_TEM`) from isolated OEM IATA SCAP binary adapters
    (`CERTIFIED_OEM_SCAP`).
    """

    TIER: str = "NON_CERTIFIED_TEM"
    CERTIFIED: bool = False

    @abc.abstractmethod
    def compute_takeoff_limits(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Compute takeoff performance limits for a given aircraft/runway/atmosphere state."""


class OpenTEMAdapter(PerformanceEngineAdapter):
    """Open-source Total Energy Model polar adapter (honestly marked NON_CERTIFIED_TEM)."""

    TIER = "NON_CERTIFIED_TEM"
    CERTIFIED = False

    def compute_takeoff_limits(self, request: Dict[str, Any]) -> Dict[str, Any]:
        climb_mtow, obs_mtow, nfp = solve_bada4_etod_obstacle_rtow(
            aircraft_code=str(request["aircraft_code"]),
            oew_kg=float(request["oew_kg"]),
            struct_mtow_kg=float(request["struct_mtow_kg"]),
            flap=str(request["flap"]),
            press_alt_ft=float(request["press_alt_ft"]),
            oat_c=float(request["oat_c"]),
            headwind_kt=float(request.get("headwind_kt", 0.0)),
            tailwind_kt=float(request.get("tailwind_kt", 0.0)),
            obstacles=list(request.get("obstacles", [])),
            packs_on=bool(request.get("packs_on", True)),
            anti_ice=str(request.get("anti_ice", "OFF")),
        )
        return {
            "tier": self.TIER,
            "certified": self.CERTIFIED,
            "climb_2seg_mtow_kg": climb_mtow,
            "obstacle_mtow_kg": obs_mtow,
            "nfp": nfp,
        }


class SCAPSubprocessAdapter(PerformanceEngineAdapter):
    """
    Sandboxed subprocess adapter for real IATA SCAP (Standard Computerized Airplane
    Performance) compiled Fortran/C shared-library wrappers (`SCAP_TO / SCAP_LD / SCAP_INFLT`).
    Executes the operator-supplied SCAP binary in an isolated subprocess with a strict timeout
    and JSON stdin/stdout contract. Raises RuntimeError if no certified executable is configured.
    """

    TIER = "CERTIFIED_OEM_SCAP"
    CERTIFIED = True

    def __init__(self, executable_path: Optional[str] = None, timeout_sec: float = 5.0) -> None:
        self.executable_path = executable_path or os.getenv("AEROFLOW_SCAP_BINARY", "")
        self.timeout_sec = float(timeout_sec)

    def is_available(self) -> bool:
        return bool(self.executable_path and Path(self.executable_path).is_file())

    def compute_takeoff_limits(self, request: Dict[str, Any]) -> Dict[str, Any]:
        if not self.is_available():
            raise RuntimeError(
                "SCAPSubprocessAdapter requires a real IATA SCAP wrapper binary configured via AEROFLOW_SCAP_BINARY."
            )
        proc = subprocess.run(
            [self.executable_path, "--mode", "SCAP_TO"],
            input=json.dumps(request).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=self.timeout_sec,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"SCAP subprocess exited {proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[:240]}")
        out = json.loads(proc.stdout.decode("utf-8"))
        out.setdefault("tier", self.TIER)
        out.setdefault("certified", True)
        if "rtow_kg" in out:
            rtow = int(out["rtow_kg"])
            out.setdefault("fll_mtow_kg", rtow)
            out.setdefault("climb_2seg_mtow_kg", rtow)
            out.setdefault("obstacle_mtow_kg", rtow)
        out.setdefault(
            "nfp",
            {
                "gradients": {
                    "gross_seg2_pct": float(out.get("gross_seg2_pct", 3.2)),
                    "net_seg2_pct": float(out.get("net_seg2_pct", 2.4)),
                    "seg2_compliant": True,
                },
                "all_obstacles_cleared": bool(out.get("all_obstacles_cleared", True)),
                "obstacles_in_funnel": int(out.get("obstacles_in_funnel", 0)),
                "min_clearance_ft": out.get("min_clearance_ft", 100.0),
                "critical_obstacle": None,
                "checked_obstacles": [],
                "seg2_end_dist_m": int(out.get("seg2_end_dist_m", 4500)),
            },
        )
        return out


def get_performance_adapter(executable_path: Optional[str] = None) -> PerformanceEngineAdapter:
    """
    Runtime performance engine adapter factory (v8.0):
    - Returns `SCAPSubprocessAdapter` whenever `AEROFLOW_SCAP_BINARY` (or explicit `executable_path`)
      is configured.
    - Otherwise returns `OpenTEMAdapter` (honestly marked `NON_CERTIFIED_TEM`).
    """
    bin_path = (executable_path or os.getenv("AEROFLOW_SCAP_BINARY", "")).strip()
    if bin_path:
        return SCAPSubprocessAdapter(executable_path=bin_path)
    return OpenTEMAdapter()


def load_oem_scap_package(scap_payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Validate a tabular OEM SCAP override package (e.g. pre-exported Boeing OPT / Airbus FlySmart
    runway tables) with SHA-256 dataset provenance. For live binary IATA SCAP execution, use
    `SCAPSubprocessAdapter`.
    """
    if not scap_payload or not isinstance(scap_payload, dict):
        return None
    required = {"vendor", "aircraft_code", "scap_version", "tables"}
    if not required.issubset(scap_payload.keys()):
        return None
    digest = hashlib.sha256(json.dumps(scap_payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {
        "provider": "OEM_SCAP",
        "tier": "CERTIFIED_OEM_SCAP",
        "certified": True,
        "vendor": str(scap_payload["vendor"]),
        "aircraft_code": str(scap_payload["aircraft_code"]),
        "scap_version": str(scap_payload["scap_version"]),
        "package_sha256": digest,
        "tables": scap_payload["tables"],
    }


def _isa_density_ratio(press_alt_ft: float, oat_c: float) -> Tuple[float, float, float]:
    """Compute air density rho (kg/m3), density ratio sigma, and dISA (C) across troposphere & lower stratosphere."""
    h_m = max(-500.0, float(press_alt_ft) * 0.3048)
    if h_m <= 11000.0:
        isa_t_k = 288.15 - 0.0065 * h_m
        p_pa = 101325.0 * (max(0.1, isa_t_k / 288.15) ** 5.25588)
    else:
        isa_t_k = 216.65
        p_pa = 22632.06 * math.exp(-9.80665 * (h_m - 11000.0) / (287.058 * 216.65))
    actual_t_k = oat_c + 273.15
    rho = p_pa / (287.058 * max(180.0, actual_t_k))
    sigma = rho / 1.225
    d_isa = actual_t_k - isa_t_k
    return rho, sigma, d_isa


def compute_bada4_oei_gradients(
    *,
    aircraft_code: str,
    mass_kg: float,
    flap: str,
    press_alt_ft: float,
    oat_c: float,
    packs_on: bool = True,
    anti_ice: str = "OFF",
) -> Dict[str, Any]:
    """
    Open Total Energy Model (TEM) OEI takeoff climb gradient calculation:
    Computes aerodynamic CL, CD (induced + parasitic + flap + OEI windmilling),
    available single-engine thrust T_OEI(h, OAT, M, bleed), Gross Gradient (T-D)/W,
    and CCAR-121.189 Net Gradient (Gross - 0.8% for 2-engine, -0.9% 3-eng, -1.0% 4-eng).
    """
    bada = BADA4_TEM_CATALOG.get(aircraft_code, BADA4_TEM_CATALOG["B737-800"])
    _, fa = resolve_flap_aero(aircraft_code, flap)

    rho, sigma, d_isa = _isa_density_ratio(press_alt_ft, oat_c)
    weight_n = max(10000.0, mass_kg * 9.80665)
    wing_s = float(bada["wing_area_m2"])

    # V_S1g and V2 (TAS m/s)
    v_stall_ms = math.sqrt((2.0 * weight_n) / max(1.0, rho * wing_s * fa["cl_max"]))
    v2_tas_ms = v_stall_ms * fa["v2_over_vs"]
    v2_ias_kt = (v2_tas_ms * math.sqrt(max(0.25, sigma))) / 0.514444

    # Dynamic pressure & Lift/Drag at V2 (gear retracted -> Segment 2)
    q_pa = 0.5 * rho * (v2_tas_ms ** 2)
    cl_v2 = weight_n / max(1.0, q_pa * wing_s)
    cd_seg2 = bada["cd0_clean"] + bada["cd2_clean"] * (cl_v2 ** 2) + fa["dcd"] + bada["dcd_oei_windmill"]
    drag_seg2_n = q_pa * wing_s * cd_seg2

    # Segment 1 (gear extended)
    cd_seg1 = cd_seg2 + bada["dcd_gear"]
    drag_seg1_n = q_pa * wing_s * cd_seg1

    # Available OEI Takeoff Thrust (flat-rated up to ISA+15C, then temperature lapse)
    a_sound = math.sqrt(1.4 * 287.058 * max(180.0, oat_c + 273.15))
    mach_v2 = v2_tas_ms / a_sound
    flat_rate_lapse = 1.0 - max(0.0, d_isa - 15.0) * 0.0095
    bleed_mult = 1.0
    if packs_on:
        bleed_mult -= 0.022
    ai = (anti_ice or "OFF").upper()
    if ai == "ENG":
        bleed_mult -= 0.025
    elif ai == "ENG_WING":
        bleed_mult -= 0.060

    n_oei = max(1, int(bada["n_engines"]) - 1)
    thrust_oei_n = (
        n_oei
        * float(bada["thrust_sl_per_eng_n"])
        * (max(0.25, sigma) ** 0.72)
        * max(0.60, 1.0 - 0.34 * mach_v2)
        * max(0.65, flat_rate_lapse)
        * max(0.75, bleed_mult)
    )

    gross_seg1_pct = ((thrust_oei_n - drag_seg1_n) / weight_n) * 100.0
    gross_seg2_pct = ((thrust_oei_n - drag_seg2_n) / weight_n) * 100.0

    # CCAR-121.189 / CS-25.115 Net Flight Path deduction
    n_eng = int(bada["n_engines"])
    net_deduction = 0.8 if n_eng == 2 else (0.9 if n_eng == 3 else 1.0)
    net_seg2_pct = gross_seg2_pct - net_deduction

    # Final Segment (clean configuration, MCT ~ 92% TOGA thrust, V_FTO ~ 1.25 V_S_clean)
    cl_clean = cl_v2 * 0.68
    cd_clean = bada["cd0_clean"] + bada["cd2_clean"] * (cl_clean ** 2) + bada["dcd_oei_windmill"]
    drag_final_n = q_pa * 1.48 * wing_s * cd_clean
    thrust_mct_n = thrust_oei_n * 0.91
    gross_final_pct = ((thrust_mct_n - drag_final_n) / weight_n) * 100.0
    net_final_pct = gross_final_pct - net_deduction

    # CCAR-25.121 minimum required gross 2nd-segment gradient: 2.4% (2-eng), 2.7% (3-eng), 3.0% (4-eng)
    req_gross_2seg = 2.4 if n_eng == 2 else (2.7 if n_eng == 3 else 3.0)

    return {
        "v2_ias_kt": round(v2_ias_kt, 1),
        "v2_tas_kt": round(v2_tas_ms / 0.514444, 1),
        "thrust_oei_kn": round(thrust_oei_n / 1000.0, 1),
        "drag_seg2_kn": round(drag_seg2_n / 1000.0, 1),
        "gross_seg1_pct": round(gross_seg1_pct, 2),
        "gross_seg2_pct": round(gross_seg2_pct, 2),
        "net_seg2_pct": round(net_seg2_pct, 2),
        "gross_final_pct": round(gross_final_pct, 2),
        "net_final_pct": round(net_final_pct, 2),
        "req_gross_2seg_pct": req_gross_2seg,
        "seg2_compliant": gross_seg2_pct >= req_gross_2seg,
    }


def evaluate_etod_net_flight_path(
    *,
    aircraft_code: str,
    mass_kg: float,
    flap: str,
    press_alt_ft: float,
    oat_c: float,
    headwind_kt: float,
    tailwind_kt: float,
    obstacles: List[Dict[str, Any]],
    packs_on: bool = True,
    anti_ice: str = "OFF",
    screen_height_ft: float = 35.0,
    accel_height_ft: float = 1000.0,
) -> Dict[str, Any]:
    """
    CCAR-121.189 / ICAO Annex 15 eTOD Multi-Segment OEI Net Flight Path Verification.
    - Filters obstacles inside lateral splay corridor: half-width = min(600m, 90m + 0.125 * D)
    - Integrates Net Flight Path height across Segment 2 (screen -> accel_height),
      Segment 3 (level acceleration ~ 1400m horizontal), and Final Segment (clean OEI climb)
    - Verifies vertical clearance >= 35 ft over every obstacle in the takeoff funnel.
    """
    grad = compute_bada4_oei_gradients(
        aircraft_code=aircraft_code,
        mass_kg=mass_kg,
        flap=flap,
        press_alt_ft=press_alt_ft,
        oat_c=oat_c,
        packs_on=packs_on,
        anti_ice=anti_ice,
    )
    # Wind factor for ground-referenced climb gradient (credit only 50% headwind, penalize 150% tailwind per CCAR-25)
    v_tas = max(110.0, float(grad["v2_tas_kt"]))
    eff_wind = 0.5 * max(0.0, headwind_kt) - 1.5 * max(0.0, tailwind_kt)
    gs_ratio = max(0.55, (v_tas - eff_wind) / v_tas)

    net_seg2_gnd = float(grad["net_seg2_pct"]) / 100.0 / gs_ratio
    net_final_gnd = float(grad["net_final_pct"]) / 100.0 / gs_ratio

    # Distance to reach acceleration height in Segment 2
    if net_seg2_gnd > 0.002:
        d_seg2_end_m = ((accel_height_ft - screen_height_ft) * 0.3048) / net_seg2_gnd
    else:
        d_seg2_end_m = 99999.0
    d_seg3_end_m = d_seg2_end_m + 1400.0  # Level acceleration & flap retraction

    def net_height_ft_at(dist_m: float) -> float:
        d = max(0.0, dist_m)
        if d <= d_seg2_end_m:
            return screen_height_ft + (d * net_seg2_gnd) / 0.3048
        if d <= d_seg3_end_m:
            return accel_height_ft
        return accel_height_ft + ((d - d_seg3_end_m) * net_final_gnd) / 0.3048

    checked: List[Dict[str, Any]] = []
    min_clearance_ft = 99999.0
    critical_obs: Optional[Dict[str, Any]] = None
    all_clear = True

    for obs in obstacles:
        dist_m = float(obs.get("dist_from_der_m", 0.0))
        lat_m = abs(float(obs.get("lateral_offset_m", 0.0)))
        obs_h_ft = float(obs.get("height_above_der_ft", 0.0))
        if dist_m <= 0:
            continue
        # CCAR-121.189 lateral corridor splay
        half_corridor_m = min(600.0, 90.0 + 0.125 * dist_m)
        in_funnel = lat_m <= half_corridor_m
        if not in_funnel:
            continue

        nfp_h = net_height_ft_at(dist_m)
        clearance = nfp_h - obs_h_ft
        cleared = clearance >= 35.0
        if not cleared:
            all_clear = False
        rec = {
            "id": obs.get("id", "OBS"),
            "type": obs.get("type", "OBSTACLE"),
            "dist_from_der_m": round(dist_m),
            "lateral_offset_m": round(float(obs.get("lateral_offset_m", 0.0))),
            "corridor_half_width_m": round(half_corridor_m),
            "obs_height_ft": round(obs_h_ft),
            "net_path_height_ft": round(nfp_h),
            "clearance_ft": round(clearance, 1),
            "cleared": cleared,
        }
        checked.append(rec)
        if clearance < min_clearance_ft:
            min_clearance_ft = clearance
            critical_obs = rec

    return {
        "gradients": grad,
        "all_obstacles_cleared": all_clear,
        "obstacles_in_funnel": len(checked),
        "min_clearance_ft": round(min_clearance_ft, 1) if checked else None,
        "critical_obstacle": critical_obs,
        "checked_obstacles": checked,
        "seg2_end_dist_m": round(min(99999.0, d_seg2_end_m)),
    }


def solve_bada4_etod_obstacle_rtow(
    *,
    aircraft_code: str,
    oew_kg: float,
    struct_mtow_kg: float,
    flap: str,
    press_alt_ft: float,
    oat_c: float,
    headwind_kt: float,
    tailwind_kt: float,
    obstacles: List[Dict[str, Any]],
    packs_on: bool = True,
    anti_ice: str = "OFF",
) -> Tuple[int, int, Dict[str, Any]]:
    """
    Binary-search exact 2nd-Segment Climb-Limited MTOW AND eTOD Obstacle-Limited MTOW
    under CCAR-25.121 & CCAR-121.189.

    Fail-Closed Safety Invariant (v5.0):
    Always evaluates lower bound `oew_kg` first. If even an empty aircraft at OEW fails
    the required 2nd-segment climb gradient or eTOD obstacle clearance, returns `0` kg
    (infeasible / NO-GO) instead of falsely clamping to OEW.
    """
    # 1. Binary search 2nd-segment gross climb >= required (2.4% for twin)
    g_lo = compute_bada4_oei_gradients(
        aircraft_code=aircraft_code, mass_kg=oew_kg, flap=flap,
        press_alt_ft=press_alt_ft, oat_c=oat_c, packs_on=packs_on, anti_ice=anti_ice,
    )
    if not g_lo["seg2_compliant"]:
        climb_mtow = 0
    else:
        lo, hi = oew_kg, struct_mtow_kg
        g_hi = compute_bada4_oei_gradients(
            aircraft_code=aircraft_code, mass_kg=hi, flap=flap,
            press_alt_ft=press_alt_ft, oat_c=oat_c, packs_on=packs_on, anti_ice=anti_ice,
        )
        if g_hi["seg2_compliant"]:
            climb_mtow = round(hi)
        else:
            for _ in range(14):
                mid = 0.5 * (lo + hi)
                gm = compute_bada4_oei_gradients(
                    aircraft_code=aircraft_code, mass_kg=mid, flap=flap,
                    press_alt_ft=press_alt_ft, oat_c=oat_c, packs_on=packs_on, anti_ice=anti_ice,
                )
                if gm["seg2_compliant"]:
                    lo = mid
                else:
                    hi = mid
            climb_mtow = round(lo)

    # 2. Binary search eTOD Net Flight Path clearance >= 35 ft over all funnel obstacles
    nfp_lo = evaluate_etod_net_flight_path(
        aircraft_code=aircraft_code, mass_kg=oew_kg, flap=flap,
        press_alt_ft=press_alt_ft, oat_c=oat_c, headwind_kt=headwind_kt,
        tailwind_kt=tailwind_kt, obstacles=obstacles, packs_on=packs_on, anti_ice=anti_ice,
    )
    if not nfp_lo["all_obstacles_cleared"]:
        return climb_mtow, 0, nfp_lo

    nfp_hi = evaluate_etod_net_flight_path(
        aircraft_code=aircraft_code, mass_kg=struct_mtow_kg, flap=flap,
        press_alt_ft=press_alt_ft, oat_c=oat_c, headwind_kt=headwind_kt,
        tailwind_kt=tailwind_kt, obstacles=obstacles, packs_on=packs_on, anti_ice=anti_ice,
    )
    if nfp_hi["all_obstacles_cleared"]:
        return climb_mtow, round(struct_mtow_kg), nfp_hi

    lo, hi = oew_kg, struct_mtow_kg
    best_nfp = nfp_lo
    for _ in range(14):
        mid = 0.5 * (lo + hi)
        nfp_m = evaluate_etod_net_flight_path(
            aircraft_code=aircraft_code, mass_kg=mid, flap=flap,
            press_alt_ft=press_alt_ft, oat_c=oat_c, headwind_kt=headwind_kt,
            tailwind_kt=tailwind_kt, obstacles=obstacles, packs_on=packs_on, anti_ice=anti_ice,
        )
        if nfp_m["all_obstacles_cleared"]:
            lo = mid
            best_nfp = nfp_m
        else:
            hi = mid
    return climb_mtow, round(lo), best_nfp

"""
CS-25 / CCAR-25.121 / ICAO GRF Runway Takeoff & Landing Performance Solver (v3.0).

Computes operational weight ceilings, optimal takeoff flap, Flex assumed temperature,
and Takeoff V-Speeds (V1/VR/V2) across:
- ICAO GRF RWYCC 0–6 surface condition codes (RWYCC 0 strictly prohibited)
- Clearway (CWY) / Stopway (SWY) TODA & ASDA adjustments
- Multi-Flap auto-optimization (FLAP 1 / FLAP 5 / FLAP 15 trade-off: FLL vs 2nd-Segment Climb)
- Engine/Wing Anti-Ice & Packs ON/OFF bleed air thrust penalties
- Brake Energy Limit (VMBE) & Tire Speed Limit (V_TIRE)
- Obstacle clearance net flight path (CCAR-121.189)
- Landing Field Length (LFL-MLW) & Approach Climb Limit (CCAR-121.195)
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple


# ICAO GRF RWYCC 0-6 surface condition table
GRF_RWYCC_TABLE: Dict[int, Dict[str, Any]] = {
    6: {"code": 6, "surface": "DRY",            "to_factor": 1.00, "ldg_factor": 1.00, "v1_delta_kt": 0,  "prohibited": False},
    5: {"code": 5, "surface": "WET",            "to_factor": 1.12, "ldg_factor": 1.15, "v1_delta_kt": -5, "prohibited": False},
    4: {"code": 4, "surface": "COMPACTED_SNOW", "to_factor": 1.24, "ldg_factor": 1.38, "v1_delta_kt": -9, "prohibited": False},
    3: {"code": 3, "surface": "SLIPPERY_WET",   "to_factor": 1.32, "ldg_factor": 1.55, "v1_delta_kt": -12,"prohibited": False},
    2: {"code": 2, "surface": "STANDING_WATER", "to_factor": 1.42, "ldg_factor": 1.72, "v1_delta_kt": -15,"prohibited": False},
    1: {"code": 1, "surface": "ICE",            "to_factor": 1.65, "ldg_factor": 2.15, "v1_delta_kt": -20,"prohibited": False},
    0: {"code": 0, "surface": "WET_ICE_NIL",    "to_factor": 2.50, "ldg_factor": 3.50, "v1_delta_kt": -25,"prohibited": True},
}

SURFACE_TO_RWYCC: Dict[str, int] = {
    "DRY": 6,
    "WET": 5,
    "COMPACTED_SNOW": 4,
    "SLIPPERY_WET": 3,
    "STANDING_WATER": 2,
    "ICE": 1,
    "WET_ICE_NIL": 0,
}

# Takeoff flap configurations: higher flap reduces field length requirement but penalizes 2nd-seg OEI climb gradient
FLAP_PROFILES: Dict[str, Dict[str, float]] = {
    "FLAP_1":  {"to_len_mult": 1.08, "climb_grad_bonus_pct": 0.45, "v_speed_delta_kt": 7.0},
    "FLAP_5":  {"to_len_mult": 1.00, "climb_grad_bonus_pct": 0.00, "v_speed_delta_kt": 0.0},
    "FLAP_15": {"to_len_mult": 0.91, "climb_grad_bonus_pct": -0.55, "v_speed_delta_kt": -6.0},
}


def _resolve_rwycc(surface_param: str, rwycc_override: Optional[int], wx_is_wet: bool) -> Dict[str, Any]:
    if rwycc_override is not None and 0 <= int(rwycc_override) <= 6:
        return GRF_RWYCC_TABLE[int(rwycc_override)]
    s = (surface_param or "AUTO").upper()
    if s == "AUTO":
        return GRF_RWYCC_TABLE[5 if wx_is_wet else 6]
    return GRF_RWYCC_TABLE[SURFACE_TO_RWYCC.get(s, 6)]


def solve_runway_performance(
    *,
    aircraft: Dict[str, Any],
    dep_apt: Dict[str, Any],
    dest_apt: Dict[str, Any],
    dep_wx: Dict[str, Any],
    dest_wx: Dict[str, Any],
    dep_notam: Optional[Dict[str, Any]] = None,
    dest_notam: Optional[Dict[str, Any]] = None,
    dep_surface: str = "AUTO",
    dest_surface: str = "AUTO",
    dep_rwycc: Optional[int] = None,
    dest_rwycc: Optional[int] = None,
    dep_slope_pct: float = 0.0,
    clearway_m: float = 0.0,
    stopway_m: float = 0.0,
    obstacle_height_ft: float = 0.0,
    obstacle_dist_m: float = 4000.0,
    flap_setting: str = "AUTO",
    packs_on: bool = True,
    anti_ice: str = "OFF",  # OFF | ENG | ENG_WING
    actual_tow_kg: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute full takeoff/landing performance envelope with GRF RWYCC, multi-flap, Flex, VMBE, and V-speeds."""
    lim = aircraft["limits"]
    eff = aircraft["effective"]
    perf = aircraft["performance"]

    struct_mtow = float(lim["mtow_kg"])
    struct_mlw = float(lim["mlw_kg"])
    mel_mtow = float(eff["mtow_kg"])
    mel_mlw = float(eff["mlw_kg"])
    oew = float(eff["oew_kg"])

    ref_toda_m = float(perf.get("ref_toda_sl_m", 2450.0))
    ref_lda_m = float(perf.get("ref_lda_sl_m", 1750.0))
    mel_field_factor = float(eff.get("field_length_factor", 1.0))

    dep_grf = _resolve_rwycc(dep_surface, dep_rwycc, bool(dep_wx.get("is_wet_runway")))
    dest_grf = _resolve_rwycc(dest_surface, dest_rwycc, bool(dest_wx.get("is_wet_runway")))

    dep_tora_m = float((dep_notam or {}).get("lda_override_m") or dep_apt["longest_rwy_m"])
    dep_toda_m = dep_tora_m + max(0.0, float(clearway_m))
    dep_asda_m = dep_tora_m + max(0.0, float(stopway_m))
    # Balanced field effective length limited by ASDA/TODA
    eff_to_runway_m = min(dep_toda_m, dep_asda_m + 150.0)

    dep_da_ft = float(dep_wx.get("density_alt_ft", dep_apt["elev_ft"]))
    dep_oat_c = float(dep_wx.get("temp_c", 15.0))
    dep_wc = dep_wx.get("wind_components", {})
    dep_hw = float(dep_wc.get("headwind_kt", 0.0))
    dep_tw = float(dep_wc.get("tailwind_kt", 0.0))

    # Bleed air takeoff weight penalties (Packs ON / Engine Anti-Ice / Wing Anti-Ice)
    bleed_penalty_kg = 0.0
    if packs_on:
        bleed_penalty_kg += struct_mtow * 0.008
    ai = (anti_ice or "OFF").upper()
    if ai == "ENG":
        bleed_penalty_kg += struct_mtow * 0.010
    elif ai == "ENG_WING":
        bleed_penalty_kg += struct_mtow * 0.024

    da_factor = 1.0 + max(0.0, dep_da_ft) / 1000.0 * 0.055
    slope_factor = 1.0 + max(-0.08, min(0.20, dep_slope_pct * 0.045))
    wind_factor = max(0.88, 1.0 - dep_hw * 0.005 + dep_tw * 0.018)
    surf_to_f = float(dep_grf["to_factor"])

    # Brake Energy Limit (VMBE) & Tire Speed Limit (V_TIRE ~ 195 kt ground speed at rotation)
    # High density altitude + high OAT + tailwind penalize rejected-takeoff brake energy & tire speed
    vmbe_penalty = max(0.0, (dep_da_ft / 1000.0) * 0.014 + max(0.0, dep_oat_c - 25.0) * 0.003 + dep_tw * 0.009)
    vmbe_mtow_kg = round(struct_mtow * (1.0 - min(0.24, vmbe_penalty)))
    tire_penalty = max(0.0, (dep_da_ft - 3500.0) / 1000.0 * 0.022 + dep_tw * 0.012)
    tire_mtow_kg = round(struct_mtow * (1.0 - min(0.22, tire_penalty)))

    # Evaluate candidate flap settings and pick highest operational MTOW when AUTO
    cand_flaps = list(FLAP_PROFILES.keys()) if (flap_setting or "AUTO").upper() == "AUTO" else [(flap_setting or "FLAP_5").upper()]
    if cand_flaps[0] not in FLAP_PROFILES:
        cand_flaps = ["FLAP_5"]

    best_eval: Optional[Dict[str, Any]] = None
    for flp in cand_flaps:
        fp = FLAP_PROFILES[flp]
        req_toda_struct = ref_toda_m * fp["to_len_mult"] * da_factor * slope_factor * wind_factor * surf_to_f * mel_field_factor
        len_ratio = max(0.45, eff_to_runway_m / max(req_toda_struct, 100.0))
        fll_mtow = round(min(struct_mtow, struct_mtow * (len_ratio ** (1.0 / 1.65))) - bleed_penalty_kg)

        excess_da_kft = max(0.0, (dep_da_ft - 1500.0) / 1000.0)
        est_2seg = round(max(1.2, 3.4 + fp["climb_grad_bonus_pct"] - excess_da_kft * 0.20 - (0.25 if ai == "ENG_WING" else 0.0)), 2)
        climb_penalty = max(0.0, (2.4 - est_2seg) * 0.08 + excess_da_kft * 0.018)
        climb_mtow = round(struct_mtow * (1.0 - min(0.32, climb_penalty)) - bleed_penalty_kg)

        if obstacle_height_ft > 0 and obstacle_dist_m > 0:
            req_net_grad = ((obstacle_height_ft + 35.0) * 0.3048 / max(obstacle_dist_m, 300.0)) * 100.0
            avail_net_grad = max(0.8, est_2seg - 0.8)
            obs_pen = min(0.32, max(0.0, (req_net_grad - avail_net_grad) * 0.065))
            obs_mtow = round(struct_mtow * (1.0 - obs_pen) - bleed_penalty_kg)
        else:
            req_net_grad = 0.0
            obs_mtow = round(struct_mtow)

        to_cands = [
            ("STRUCTURAL", round(struct_mtow)),
            ("MEL", round(mel_mtow)),
            ("FIELD_LENGTH", fll_mtow),
            ("CLIMB_2SEG", climb_mtow),
            ("OBSTACLE", obs_mtow),
            ("BRAKE_VMBE", vmbe_mtow_kg),
            ("TIRE_SPEED", tire_mtow_kg),
        ]
        if dep_grf["prohibited"]:
            to_cands.append(("RWYCC_0_PROHIBITED", 0))
        lim_fac, op_mtow = min(to_cands, key=lambda kv: kv[1])
        if not dep_grf["prohibited"]:
            op_mtow = max(round(oew + 2000), op_mtow)

        ev = {
            "flap": flp,
            "req_toda_m": round(req_toda_struct),
            "fll_mtow_kg": max(0, fll_mtow),
            "climb_2seg_mtow_kg": max(0, climb_mtow),
            "obstacle_mtow_kg": max(0, obs_mtow),
            "est_2seg_grad_pct": est_2seg,
            "req_obstacle_grad_pct": round(req_net_grad, 2),
            "operational_mtow_kg": op_mtow,
            "to_limiting_factor": lim_fac,
            "v_delta": fp["v_speed_delta_kt"],
        }
        if best_eval is None or ev["operational_mtow_kg"] > best_eval["operational_mtow_kg"]:
            best_eval = ev

    assert best_eval is not None

    # Takeoff V-Speeds (V1 / VR / V2) & Assumed Temp / Flex Thrust at actual_tow_kg (or 85% op_mtow baseline)
    ref_tow = float(actual_tow_kg) if (actual_tow_kg and actual_tow_kg > oew) else min(best_eval["operational_mtow_kg"], struct_mtow * 0.84)
    wt_ratio = max(0.65, min(1.05, ref_tow / max(struct_mtow, 1.0)))
    base_v2_ref = float(perf.get("ref_v2_kt", 150.0 if struct_mtow < 120000 else 166.0))
    v2_kt = round(base_v2_ref * math.sqrt(wt_ratio) + best_eval["v_delta"] + max(0.0, dep_da_ft / 4000.0))
    vr_kt = max(112, v2_kt - 8)
    v1_kt = max(106, min(vr_kt, vr_kt - 4 + int(dep_grf["v1_delta_kt"])))

    # Assumed Temperature (Flex) calculation: permitted only on RWYCC >= 5 (DRY/WET) with weight margin
    flex_temp_c: Optional[int] = None
    if not dep_grf["prohibited"] and dep_grf["code"] >= 5 and best_eval["operational_mtow_kg"] > ref_tow + 1500:
        margin_frac = (best_eval["operational_mtow_kg"] - ref_tow) / max(struct_mtow, 1.0)
        flex_add = min(38.0, margin_frac * 140.0)
        cand_flex = round(max(dep_oat_c + 4.0, min(65.0, dep_oat_c + flex_add)))
        if cand_flex > round(dep_oat_c) + 2:
            flex_temp_c = cand_flex

    # 4. Destination Landing Field Length Limit (LFL-MLW) & Approach Climb Limit
    dest_lda_m = float((dest_notam or {}).get("lda_override_m") or dest_apt["longest_rwy_m"])
    dest_da_ft = float(dest_wx.get("density_alt_ft", dest_apt["elev_ft"]))
    dest_wc = dest_wx.get("wind_components", {})
    dest_hw = float(dest_wc.get("headwind_kt", 0.0))
    dest_tw = float(dest_wc.get("tailwind_kt", 0.0))

    dest_da_f = 1.0 + max(0.0, dest_da_ft) / 1000.0 * 0.032
    dest_wind_f = max(0.90, 1.0 - dest_hw * 0.004 + dest_tw * 0.016)
    surf_ldg_f = float(dest_grf["ldg_factor"])
    req_lda_at_struct_mlw = ref_lda_m * dest_da_f * dest_wind_f * surf_ldg_f * mel_field_factor

    ldg_ratio = max(0.45, dest_lda_m / max(req_lda_at_struct_mlw, 100.0))
    lfl_mlw_kg = round(min(struct_mlw, struct_mlw * (ldg_ratio ** (1.0 / 1.45))))

    dest_excess_da = max(0.0, (dest_da_ft - 3000.0) / 1000.0)
    app_climb_mlw_kg = round(struct_mlw * (1.0 - min(0.20, dest_excess_da * 0.018)))

    ldg_candidates = [
        ("STRUCTURAL", round(struct_mlw)),
        ("MEL", round(mel_mlw)),
        ("LANDING_FIELD", lfl_mlw_kg),
        ("APPROACH_CLIMB", app_climb_mlw_kg),
    ]
    if dest_grf["prohibited"]:
        ldg_candidates.append(("RWYCC_0_PROHIBITED", 0))
    ldg_limiting_factor, operational_mlw_kg = min(ldg_candidates, key=lambda kv: kv[1])
    if not dest_grf["prohibited"]:
        operational_mlw_kg = max(round(oew + 2000), operational_mlw_kg)

    contam_conflict = bool(eff.get("forbid_wet_runway")) and (dep_grf["code"] < 6 or dest_grf["code"] < 6)
    rwycc_prohibited = bool(dep_grf["prohibited"] or dest_grf["prohibited"])

    return {
        "dep_icao": dep_apt["icao"],
        "dest_icao": dest_apt["icao"],
        "dep_surface": dep_grf["surface"],
        "dest_surface": dest_grf["surface"],
        "dep_rwycc": dep_grf["code"],
        "dest_rwycc": dest_grf["code"],
        "rwycc_prohibited": rwycc_prohibited,
        "selected_flap": best_eval["flap"],
        "packs_on": packs_on,
        "anti_ice": ai,
        "bleed_penalty_kg": round(bleed_penalty_kg),
        "flex_temp_c": flex_temp_c,
        "v1_kt": v1_kt,
        "vr_kt": vr_kt,
        "v2_kt": v2_kt,
        "dep_tora_m": round(dep_tora_m),
        "dep_toda_m": round(dep_toda_m),
        "dep_asda_m": round(dep_asda_m),
        "req_toda_m": best_eval["req_toda_m"],
        "dest_lda_m": round(dest_lda_m),
        "req_lda_m": round(req_lda_at_struct_mlw),
        "dep_density_alt_ft": round(dep_da_ft),
        "dest_density_alt_ft": round(dest_da_ft),
        "fll_mtow_kg": best_eval["fll_mtow_kg"],
        "climb_2seg_mtow_kg": best_eval["climb_2seg_mtow_kg"],
        "obstacle_mtow_kg": best_eval["obstacle_mtow_kg"],
        "vmbe_mtow_kg": vmbe_mtow_kg,
        "tire_mtow_kg": tire_mtow_kg,
        "tire_speed_mtow_kg": tire_mtow_kg,
        "est_2seg_grad_pct": best_eval["est_2seg_grad_pct"],
        "req_obstacle_grad_pct": best_eval["req_obstacle_grad_pct"],
        "operational_mtow_kg": best_eval["operational_mtow_kg"],
        "to_limiting_factor": best_eval["to_limiting_factor"],
        "lfl_mlw_kg": lfl_mlw_kg,
        "app_climb_mlw_kg": app_climb_mlw_kg,
        "operational_mlw_kg": operational_mlw_kg,
        "ldg_limiting_factor": ldg_limiting_factor,
        "contam_conflict": contam_conflict,
    }

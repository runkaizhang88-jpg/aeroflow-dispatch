"""
CS-25 / CCAR-25.121 / CCAR-121.189 / ICAO GRF Runway Takeoff & Landing Performance Solver (v4.0).

Upgrades over v3.0:
- Pluggable Performance Provider: CERTIFIED OEM SCAP interface + EUROCONTROL BADA 4.x TEM
  aerodynamic drag polar & OEI thrust-minus-drag solver (explicit certification provenance).
- ICAO Annex 15 eTOD Obstacle Funnel & Multi-Segment OEI Net Flight Path (binary-search exact RTOW).
- ICAO Annex 14 ACR/PCR Pavement Compatibility & Overload Concession Validation.
- Multi-segment Runway Longitudinal Slope Profile integration.
- Direct ICAO GRF SNOWTAM (RCR) runway-third ingestion (governing worst third).
- Multi-Flap auto-optimization (FLAP 1 / 5 / 15), Flex assumed temp, Packs/Anti-Ice bleed,
  VMBE Brake Energy, Tire Speed Limit, and V1/VR/V2 speeds.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from aeroflow.physics.performance_models import (
    compute_segmented_slope,
    evaluate_acr_pcr_compatibility,
    get_airport_runway_survey,
    load_oem_scap_package,
    solve_bada4_etod_obstacle_rtow,
)


# ICAO GRF RWYCC 0-6 surface condition table
GRF_RWYCC_TABLE: Dict[int, Dict[str, Any]] = {
    6: {"code": 6, "surface": "DRY",            "to_factor": 1.00, "ldg_factor": 1.00, "v1_delta_kt": 0,   "prohibited": False},
    5: {"code": 5, "surface": "WET",            "to_factor": 1.12, "ldg_factor": 1.15, "v1_delta_kt": -5,  "prohibited": False},
    4: {"code": 4, "surface": "COMPACTED_SNOW", "to_factor": 1.24, "ldg_factor": 1.38, "v1_delta_kt": -9,  "prohibited": False},
    3: {"code": 3, "surface": "SLIPPERY_WET",   "to_factor": 1.32, "ldg_factor": 1.55, "v1_delta_kt": -12, "prohibited": False},
    2: {"code": 2, "surface": "STANDING_WATER", "to_factor": 1.42, "ldg_factor": 1.72, "v1_delta_kt": -15, "prohibited": False},
    1: {"code": 1, "surface": "ICE",            "to_factor": 1.65, "ldg_factor": 2.15, "v1_delta_kt": -20, "prohibited": False},
    0: {"code": 0, "surface": "WET_ICE_NIL",    "to_factor": 2.50, "ldg_factor": 3.50, "v1_delta_kt": -25, "prohibited": True},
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

# Takeoff flap configurations: higher flap reduces field length requirement but penalizes 2nd-seg OEI climb
FLAP_PROFILES: Dict[str, Dict[str, float]] = {
    "FLAP_1":  {"to_len_mult": 1.08, "climb_grad_bonus_pct": 0.45, "v_speed_delta_kt": 7.0},
    "FLAP_5":  {"to_len_mult": 1.00, "climb_grad_bonus_pct": 0.00, "v_speed_delta_kt": 0.0},
    "FLAP_15": {"to_len_mult": 0.91, "climb_grad_bonus_pct": -0.55, "v_speed_delta_kt": -6.0},
}


def _resolve_rwycc(
    surface_param: str,
    rwycc_override: Optional[int],
    wx_is_wet: bool,
    snowtam_rcr: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if rwycc_override is not None and 0 <= int(rwycc_override) <= 6:
        return GRF_RWYCC_TABLE[int(rwycc_override)]
    # Structured ICAO GRF SNOWTAM RCR overrides AUTO weather heuristic
    if snowtam_rcr and snowtam_rcr.get("governing_rwycc") is not None and (surface_param or "AUTO").upper() == "AUTO":
        code = max(0, min(6, int(snowtam_rcr["governing_rwycc"])))
        return GRF_RWYCC_TABLE[code]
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
    dep_snowtam: Optional[Dict[str, Any]] = None,
    dest_snowtam: Optional[Dict[str, Any]] = None,
    oem_scap_package: Optional[Dict[str, Any]] = None,
    pcr_override: Optional[Dict[str, Any]] = None,
    dest_displaced_threshold_m: float = 0.0,
) -> Dict[str, Any]:
    """
    Compute full CCAR-121.189/191/195 takeoff & landing performance envelope using
    OEM SCAP (if attached) or BADA 4.x TEM + eTOD Net Flight Path + ACR/PCR + GRF RWYCC.
    """
    lim = aircraft["limits"]
    eff = aircraft["effective"]
    perf = aircraft["performance"]
    ac_code = str(aircraft.get("code", "B737-800"))

    struct_mtow = float(lim["mtow_kg"])
    struct_mlw = float(lim["mlw_kg"])
    mel_mtow = float(eff["mtow_kg"])
    mel_mlw = float(eff["mlw_kg"])
    oew = float(eff["oew_kg"])

    scap_mod = load_oem_scap_package(oem_scap_package)
    perf_model_source = "OEM_SCAP" if scap_mod else "OPEN_TEM_POLAR"
    perf_model_certified = bool(scap_mod is not None)

    ref_toda_m = float(perf.get("ref_toda_sl_m", 2450.0))
    ref_lda_m = float(perf.get("ref_lda_sl_m", 1750.0))
    mel_field_factor = float(eff.get("field_length_factor", 1.0))

    # Resolve ICAO GRF RWYCC (SNOWTAM RCR takes precedence when AUTO)
    dep_grf = _resolve_rwycc(dep_surface, dep_rwycc, bool(dep_wx.get("is_wet_runway")), dep_snowtam)
    dest_grf = _resolve_rwycc(dest_surface, dest_rwycc, bool(dest_wx.get("is_wet_runway")), dest_snowtam)

    # Strict TORA vs LDA separation: takeoff TORA uses tora_override_m (never landing lda_override_m!)
    dep_tora_m = float((dep_notam or {}).get("tora_override_m") or dep_apt["longest_rwy_m"])
    dep_toda_m = dep_tora_m + max(0.0, float(clearway_m))
    dep_asda_m = dep_tora_m + max(0.0, float(stopway_m))
    eff_to_runway_m = min(dep_toda_m, dep_asda_m + 150.0)

    # Fetch ICAO Annex 15 eTOD obstacles, segmented slope profile & Annex 14 PCR
    dep_survey = get_airport_runway_survey(dep_apt["icao"], float(dep_apt.get("elev_ft", 0.0)), dep_tora_m)
    slope_analysis = compute_segmented_slope(dep_survey["slope_profile"])
    # Combine surveyed weighted slope with any explicit manual slope override
    eff_slope_pct = float(dep_slope_pct) if abs(float(dep_slope_pct)) > 1e-4 else float(slope_analysis["weighted_slope_pct"])

    # Build eTOD obstacle list (AIP eTOD catalog + any manual obstacle input)
    obstacles: List[Dict[str, Any]] = list(dep_survey["etod_obstacles"])
    if obstacle_height_ft > 0 and obstacle_dist_m > 0:
        obstacles.append(
            {
                "id": "MANUAL-OBS",
                "dist_from_der_m": float(obstacle_dist_m),
                "lateral_offset_m": 0.0,
                "height_above_der_ft": float(obstacle_height_ft),
                "type": "USER_SPECIFIED",
            }
        )

    dep_da_ft = float(dep_wx.get("density_alt_ft", dep_apt["elev_ft"]))
    dep_press_alt_ft = float(dep_apt.get("elev_ft", 0.0)) + (1013.25 - float(dep_wx.get("qnh_hpa", 1013.25))) * 27.0
    dep_oat_c = float(dep_wx.get("temp_c", 15.0))
    dep_wc = dep_wx.get("wind_components", {})
    dep_hw = float(dep_wc.get("headwind_kt", 0.0))
    dep_tw = float(dep_wc.get("tailwind_kt", 0.0))

    # ICAO Annex 14 ACR/PCR Pavement Compatibility Check (Departure AND Destination)
    pcr_info = pcr_override or dep_survey["pcr"]
    ref_mass_for_pcr = float(actual_tow_kg) if (actual_tow_kg and actual_tow_kg > oew) else struct_mtow * 0.88
    acr_pcr = evaluate_acr_pcr_compatibility(
        aircraft_code=ac_code,
        oew_kg=oew,
        struct_mtow_kg=struct_mtow,
        actual_mass_kg=ref_mass_for_pcr,
        pcr_info=pcr_info,
    )
    pavement_mtow_kg = int(acr_pcr["pavement_mtow_kg"])

    # Bleed air takeoff weight penalties for field length
    bleed_penalty_kg = 0.0
    if packs_on:
        bleed_penalty_kg += struct_mtow * 0.008
    ai = (anti_ice or "OFF").upper()
    if ai == "ENG":
        bleed_penalty_kg += struct_mtow * 0.010
    elif ai == "ENG_WING":
        bleed_penalty_kg += struct_mtow * 0.024

    da_factor = 1.0 + max(0.0, dep_da_ft) / 1000.0 * 0.055
    slope_factor = 1.0 + max(-0.08, min(0.22, eff_slope_pct * 0.048))
    wind_factor = max(0.88, 1.0 - dep_hw * 0.005 + dep_tw * 0.018)
    surf_to_f = float(dep_grf["to_factor"])

    # Brake Energy Limit (VMBE) & Tire Speed Limit (V_TIRE)
    vmbe_penalty = max(0.0, (dep_da_ft / 1000.0) * 0.014 + max(0.0, dep_oat_c - 25.0) * 0.003 + dep_tw * 0.009)
    vmbe_mtow_kg = round(struct_mtow * (1.0 - min(0.24, vmbe_penalty)))
    tire_penalty = max(0.0, (dep_da_ft - 3500.0) / 1000.0 * 0.022 + dep_tw * 0.012)
    tire_mtow_kg = round(struct_mtow * (1.0 - min(0.22, tire_penalty)))

    cand_flaps = list(FLAP_PROFILES.keys()) if (flap_setting or "AUTO").upper() == "AUTO" else [(flap_setting or "FLAP_5").upper()]
    if cand_flaps[0] not in FLAP_PROFILES:
        cand_flaps = ["FLAP_5"]

    best_eval: Optional[Dict[str, Any]] = None
    all_flap_evals: List[Dict[str, Any]] = []
    for flp in cand_flaps:
        fp = FLAP_PROFILES[flp]
        req_toda_struct = ref_toda_m * fp["to_len_mult"] * da_factor * slope_factor * wind_factor * surf_to_f * mel_field_factor
        len_ratio = max(0.15, eff_to_runway_m / max(req_toda_struct, 100.0))
        fll_mtow = max(0, round(min(struct_mtow, struct_mtow * (len_ratio ** (1.0 / 1.65))) - bleed_penalty_kg))
        if fll_mtow < oew:
            fll_mtow = 0

        # Exact Open TEM Polar OEI 2nd-Segment Climb & CCAR-121.189 eTOD Net Flight Path Binary Search
        climb_mtow, obs_mtow, nfp = solve_bada4_etod_obstacle_rtow(
            aircraft_code=ac_code,
            oew_kg=oew,
            struct_mtow_kg=struct_mtow,
            flap=flp,
            press_alt_ft=dep_press_alt_ft,
            oat_c=dep_oat_c,
            headwind_kt=dep_hw,
            tailwind_kt=dep_tw,
            obstacles=obstacles,
            packs_on=packs_on,
            anti_ice=ai,
        )

        # If certified OEM SCAP table is loaded, honor SCAP flap overrides
        if scap_mod and flp in scap_mod["tables"]:
            tbl = scap_mod["tables"][flp]
            if "fll_mtow_kg" in tbl:
                fll_mtow = min(fll_mtow, int(tbl["fll_mtow_kg"]))
            if "climb_2seg_mtow_kg" in tbl:
                climb_mtow = min(climb_mtow, int(tbl["climb_2seg_mtow_kg"]))
            if "obstacle_mtow_kg" in tbl:
                obs_mtow = min(obs_mtow, int(tbl["obstacle_mtow_kg"]))

        to_cands = [
            ("STRUCTURAL", round(struct_mtow)),
            ("MEL", round(mel_mtow)),
            ("FIELD_LENGTH", fll_mtow),
            ("CLIMB_2SEG", climb_mtow),
            ("OBSTACLE_ETOD", obs_mtow),
            ("BRAKE_VMBE", vmbe_mtow_kg),
            ("TIRE_SPEED", tire_mtow_kg),
            ("PAVEMENT_ACR_PCR", pavement_mtow_kg),
        ]
        if dep_grf["prohibited"]:
            to_cands.append(("RWYCC_0_PROHIBITED", 0))
        lim_fac, op_mtow = min(to_cands, key=lambda kv: kv[1])
        # FAIL-CLOSED (v5.0): NEVER clamp infeasible op_mtow upward to oew+2000!
        op_mtow = max(0, op_mtow)

        grad_info = nfp["gradients"]
        crit_obs = nfp.get("critical_obstacle")
        req_obs_grad = 0.0
        if crit_obs and crit_obs["dist_from_der_m"] > 0:
            req_obs_grad = round(((crit_obs["obs_height_ft"] + 35.0) * 0.3048 / crit_obs["dist_from_der_m"]) * 100.0, 2)

        ev = {
            "flap": flp,
            "req_toda_m": round(req_toda_struct),
            "fll_mtow_kg": max(0, fll_mtow),
            "climb_2seg_mtow_kg": max(0, climb_mtow),
            "obstacle_mtow_kg": max(0, obs_mtow),
            "est_2seg_grad_pct": grad_info["gross_seg2_pct"],
            "net_2seg_grad_pct": grad_info["net_seg2_pct"],
            "req_obstacle_grad_pct": req_obs_grad,
            "operational_mtow_kg": op_mtow,
            "to_limiting_factor": lim_fac,
            "v_delta": fp["v_speed_delta_kt"],
            "nfp": nfp,
        }
        all_flap_evals.append({"flap": flp, "op_mtow_kg": op_mtow, "limiting": lim_fac, "gross_2seg_pct": grad_info["gross_seg2_pct"]})
        if best_eval is None or ev["operational_mtow_kg"] > best_eval["operational_mtow_kg"]:
            best_eval = ev

    assert best_eval is not None

    # Takeoff V-Speeds (V1 / VR / V2) & Assumed Temp / Flex Thrust at actual_tow_kg
    ref_tow = float(actual_tow_kg) if (actual_tow_kg and actual_tow_kg > oew) else min(max(oew, best_eval["operational_mtow_kg"]), struct_mtow * 0.84)
    wt_ratio = max(0.65, min(1.05, ref_tow / max(struct_mtow, 1.0)))
    base_v2_ref = float(perf.get("ref_v2_kt", 150.0 if struct_mtow < 120000 else 166.0))
    v2_kt = round(base_v2_ref * math.sqrt(wt_ratio) + best_eval["v_delta"] + max(0.0, dep_da_ft / 4000.0))
    vr_kt = max(112, v2_kt - 8)
    v1_kt = max(106, min(vr_kt, vr_kt - 4 + int(dep_grf["v1_delta_kt"])))

    flex_temp_c: Optional[int] = None
    if not dep_grf["prohibited"] and dep_grf["code"] >= 5 and best_eval["operational_mtow_kg"] > ref_tow + 1500:
        margin_frac = (best_eval["operational_mtow_kg"] - ref_tow) / max(struct_mtow, 1.0)
        flex_add = min(38.0, margin_frac * 140.0)
        cand_flex = round(max(dep_oat_c + 4.0, min(65.0, dep_oat_c + flex_add)))
        if cand_flex > round(dep_oat_c) + 2:
            flex_temp_c = cand_flex

    # Destination Landing Field Length Limit (CCAR-121.195 Dispatch 60%/115% vs Arrival GRF LDTA)
    base_dest_rwy_m = float((dest_notam or {}).get("lda_override_m") or dest_apt["longest_rwy_m"])
    disp_thr_m = max(0.0, float(dest_displaced_threshold_m or dest_apt.get("displaced_threshold_m", 0.0)))
    if (dest_notam or {}).get("lda_override_m"):
        dest_lda_m = base_dest_rwy_m
    else:
        dest_lda_m = max(800.0, base_dest_rwy_m - disp_thr_m)

    # Destination ACR/PCR pavement check (evaluated at MLW baseline)
    dest_survey = get_airport_runway_survey(dest_apt["icao"], float(dest_apt.get("elev_ft", 0.0)), dest_lda_m)
    dest_acr_pcr = evaluate_acr_pcr_compatibility(
        aircraft_code=ac_code,
        oew_kg=oew,
        struct_mtow_kg=struct_mtow,
        actual_mass_kg=min(struct_mlw, max(oew, ref_mass_for_pcr * 0.90)),
        pcr_info=dest_survey["pcr"],
    )

    dest_da_ft = float(dest_wx.get("density_alt_ft", dest_apt["elev_ft"]))
    dest_wc = dest_wx.get("wind_components", {})
    dest_hw = float(dest_wc.get("headwind_kt", 0.0))
    dest_tw = float(dest_wc.get("tailwind_kt", 0.0))

    dest_da_f = 1.0 + max(0.0, dest_da_ft) / 1000.0 * 0.032
    dest_wind_f = max(0.90, 1.0 - dest_hw * 0.004 + dest_tw * 0.016)

    # CCAR-121.195 Dispatch Planning Landing Factor:
    # ref_lda_m is already the 60% factored dry dispatch length (ALD / 0.60);
    # Wet dispatch requires 115% of dry dispatch length; contaminated uses max(1.15, GRF LDTA * 1.15)
    unfactored_dry_ald_m = ref_lda_m * 0.60 * dest_da_f * dest_wind_f * mel_field_factor
    dispatch_dry_req_m = unfactored_dry_ald_m / 0.60
    dispatch_wet_req_m = dispatch_dry_req_m * 1.15
    grf_ldta_req_m = unfactored_dry_ald_m * float(dest_grf["ldg_factor"]) * 1.15
    if dest_grf["code"] == 6:
        req_lda_at_struct_mlw = dispatch_dry_req_m
        ldg_basis = "CCAR-121.195_DRY_60PCT"
    elif dest_grf["code"] == 5:
        req_lda_at_struct_mlw = dispatch_wet_req_m
        ldg_basis = "CCAR-121.195_WET_115PCT"
    else:
        req_lda_at_struct_mlw = max(dispatch_wet_req_m, grf_ldta_req_m)
        ldg_basis = f"GRF_LDTA_RWYCC_{dest_grf['code']}_115PCT"

    ldg_ratio = max(0.15, dest_lda_m / max(req_lda_at_struct_mlw, 100.0))
    lfl_mlw_kg = max(0, round(min(struct_mlw, struct_mlw * (ldg_ratio ** (1.0 / 1.45)))))
    if lfl_mlw_kg < oew:
        lfl_mlw_kg = 0

    dest_excess_da = max(0.0, (dest_da_ft - 3000.0) / 1000.0)
    app_climb_mlw_kg = round(struct_mlw * (1.0 - min(0.20, dest_excess_da * 0.018)))

    ldg_candidates = [
        ("STRUCTURAL", round(struct_mlw)),
        ("MEL", round(mel_mlw)),
        ("LANDING_FIELD", lfl_mlw_kg),
        ("APPROACH_CLIMB", app_climb_mlw_kg),
        ("DEST_PAVEMENT_ACR_PCR", int(dest_acr_pcr["pavement_mtow_kg"])),
    ]
    if dest_grf["prohibited"]:
        ldg_candidates.append(("RWYCC_0_PROHIBITED", 0))
    ldg_limiting_factor, operational_mlw_kg = min(ldg_candidates, key=lambda kv: kv[1])
    # FAIL-CLOSED (v5.0): NEVER clamp infeasible operational_mlw_kg upward to oew+2000!
    operational_mlw_kg = max(0, operational_mlw_kg)

    contam_conflict = bool(eff.get("forbid_wet_runway")) and (dep_grf["code"] < 6 or dest_grf["code"] < 6)
    rwycc_prohibited = bool(dep_grf["prohibited"] or dest_grf["prohibited"])
    nfp_best = best_eval["nfp"]
    both_pavements_ok = bool(acr_pcr["pavement_ok"]) and bool(dest_acr_pcr["pavement_ok"])

    return {
        "dep_icao": dep_apt["icao"],
        "dest_icao": dest_apt["icao"],
        "perf_model_source": perf_model_source,
        "perf_model_certified": perf_model_certified,
        "scap_package_sha256": scap_mod["package_sha256"] if scap_mod else None,
        "etod_source": dep_survey["source"],
        "dep_surface": dep_grf["surface"],
        "dest_surface": dest_grf["surface"],
        "dep_rwycc": dep_grf["code"],
        "dest_rwycc": dest_grf["code"],
        "rwycc_prohibited": rwycc_prohibited,
        "snowtam_applied": bool(dep_snowtam or dest_snowtam),
        "selected_flap": best_eval["flap"],
        "flap_evaluations": all_flap_evals,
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
        "segmented_slope_pct": round(eff_slope_pct, 3),
        "slope_profile": slope_analysis,
        "req_toda_m": best_eval["req_toda_m"],
        "dest_displaced_threshold_m": round(disp_thr_m),
        "dest_lda_m": round(dest_lda_m),
        "req_lda_m": round(req_lda_at_struct_mlw),
        "landing_factor_basis": ldg_basis,
        "arrival_grf_ldta_m": round(grf_ldta_req_m),
        "dep_density_alt_ft": round(dep_da_ft),
        "dest_density_alt_ft": round(dest_da_ft),
        "fll_mtow_kg": best_eval["fll_mtow_kg"],
        "climb_2seg_mtow_kg": best_eval["climb_2seg_mtow_kg"],
        "obstacle_mtow_kg": best_eval["obstacle_mtow_kg"],
        "vmbe_mtow_kg": vmbe_mtow_kg,
        "tire_mtow_kg": tire_mtow_kg,
        "tire_speed_mtow_kg": tire_mtow_kg,
        "pavement_mtow_kg": pavement_mtow_kg,
        "acr_pcr": acr_pcr,
        "dest_acr_pcr": dest_acr_pcr,
        "pavement_ok": both_pavements_ok,
        "est_2seg_grad_pct": best_eval["est_2seg_grad_pct"],
        "net_2seg_grad_pct": best_eval["net_2seg_grad_pct"],
        "req_obstacle_grad_pct": best_eval["req_obstacle_grad_pct"],
        "etod_obstacles_checked": nfp_best["obstacles_in_funnel"],
        "etod_min_clearance_ft": nfp_best["min_clearance_ft"],
        "critical_obstacle": nfp_best["critical_obstacle"],
        "oei_net_flight_path": {
            "all_obstacles_cleared": nfp_best["all_obstacles_cleared"],
            "seg2_end_dist_m": nfp_best["seg2_end_dist_m"],
            "gradients": nfp_best["gradients"],
        },
        "operational_mtow_kg": best_eval["operational_mtow_kg"],
        "to_limiting_factor": best_eval["to_limiting_factor"],
        "lfl_mlw_kg": lfl_mlw_kg,
        "app_climb_mlw_kg": app_climb_mlw_kg,
        "operational_mlw_kg": operational_mlw_kg,
        "ldg_limiting_factor": ldg_limiting_factor,
        "contam_conflict": contam_conflict,
    }

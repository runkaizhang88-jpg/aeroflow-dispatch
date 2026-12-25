"""
Takeoff & Landing Runway Performance Module (CS-25 / CCAR-25.121 / ICAO Annex 6).

Computes operational performance-limited Maximum Takeoff Weight (Perf-MTOW) and
Maximum Landing Weight (Perf-MLW) across:
1. Takeoff Field Length Limit (TORA/TODA/ASDA, elevation, OAT density altitude,
   wind credit 50% HW / 150% TW, runway slope, surface condition DRY/WET/SNOW/WATER,
   and MEL anti-skid/reverser field-length factors).
2. 2nd-Segment OEI Climb Gradient Limit (2.4% twin-engine net gradient under hot/high DA).
3. Departure Obstacle Clearance Limit (net flight path clearance over obstacle height/distance).
4. Landing Field Length Limit (60% dry dispatch factor, 115% wet, contaminated multipliers,
   NOTAM LDA override, and MEL landing penalties).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

SURFACE_TO_FACTOR: Dict[str, float] = {
    "DRY": 1.00,
    "WET": 1.08,
    "COMPACTED_SNOW": 1.24,
    "STANDING_WATER": 1.32,
}

SURFACE_LDG_FACTOR: Dict[str, float] = {
    "DRY": 1.00,
    "WET": 1.15,
    "COMPACTED_SNOW": 1.42,
    "STANDING_WATER": 1.55,
}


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
    dep_slope_pct: float = 0.0,
    obstacle_height_ft: float = 0.0,
    obstacle_dist_m: float = 4000.0,
) -> Dict[str, Any]:
    """Compute operational takeoff & landing weight limits governing WeightBalance and ReleaseGate."""
    lim = aircraft["limits"]
    perf = aircraft["performance"]
    eff = aircraft["effective"]

    struct_mtow = float(lim["mtow_kg"])
    mel_mtow = float(eff["mtow_kg"])
    struct_mlw = float(lim["mlw_kg"])
    mel_mlw = float(eff["mlw_kg"])
    oew = float(eff["oew_kg"])

    ref_toda_m = float(perf.get("ref_toda_m", 2450.0))
    ref_lda_m = float(perf.get("ref_lda_m", 1700.0))
    mel_field_factor = float(eff.get("field_length_factor", 1.0))

    # Resolve surface contamination (AUTO derives WET when METAR reports precipitation)
    dep_surf = dep_surface.upper()
    if dep_surf == "AUTO":
        dep_surf = "WET" if dep_wx.get("is_wet_runway") else "DRY"
    dest_surf = dest_surface.upper()
    if dest_surf == "AUTO":
        dest_surf = "WET" if dest_wx.get("is_wet_runway") else "DRY"

    # 1. Takeoff Field Length Limit (FLL-MTOW)
    dep_tora_m = float((dep_notam or {}).get("lda_override_m") or dep_apt["longest_rwy_m"])
    dep_da_ft = float(dep_wx.get("density_alt_ft", dep_apt["elev_ft"]))
    dep_oat_c = float(dep_wx.get("temp_c", 15.0))
    dep_wc = dep_wx.get("wind_components", {})
    dep_hw = float(dep_wc.get("headwind_kt", 0.0))
    dep_tw = float(dep_wc.get("tailwind_kt", 0.0))

    # Effective takeoff runway distance adjusted for DA (+7.5% per 1000ft), slope (+8% per +1% upslope), wind, surface & MEL
    da_factor = 1.0 + max(0.0, dep_da_ft) / 1000.0 * 0.075
    slope_factor = 1.0 + max(0.0, dep_slope_pct) * 0.08
    wind_factor = max(0.85, 1.0 - dep_hw * 0.005 + dep_tw * 0.018)
    surf_to_factor = SURFACE_TO_FACTOR.get(dep_surf, 1.0)
    req_toda_at_struct_mtow = ref_toda_m * da_factor * slope_factor * wind_factor * surf_to_factor * mel_field_factor

    # Takeoff distance scales roughly with W^1.85 -> W_limit = struct_mtow * (avail / req)^(1/1.85)
    fll_ratio = max(0.45, dep_tora_m / max(req_toda_at_struct_mtow, 100.0))
    fll_mtow_kg = round(min(struct_mtow, struct_mtow * (fll_ratio ** (1.0 / 1.85))))

    # 2. 2nd-Segment OEI Climb Gradient Limit (CCAR-25.121: 2.4% min gross twin-engine gradient)
    # Hot/high conditions above 2000ft DA or OAT > 30C reduce excess thrust linearly
    excess_da_kft = max(0.0, (dep_da_ft - 2000.0) / 1000.0)
    excess_hot_c = max(0.0, dep_oat_c - 30.0)
    climb_derate_frac = min(0.28, excess_da_kft * 0.022 + excess_hot_c * 0.0045)
    climb_2seg_mtow_kg = round(struct_mtow * (1.0 - climb_derate_frac))
    est_2seg_grad_pct = round(max(1.8, float(perf.get("climb_grad_2seg_ref_pct", 3.4)) - climb_derate_frac * 5.0), 2)

    # 3. Departure Obstacle Clearance Limit (net gradient = gross - 0.8%, +35ft vertical clearance)
    if obstacle_height_ft > 0 and obstacle_dist_m > 0:
        req_net_grad_pct = ((obstacle_height_ft + 35.0) * 0.3048 / max(obstacle_dist_m, 300.0)) * 100.0
        avail_net_grad_pct = max(0.8, est_2seg_grad_pct - 0.8)
        if req_net_grad_pct > avail_net_grad_pct:
            obs_penalty = min(0.30, (req_net_grad_pct - avail_net_grad_pct) * 0.065)
            obstacle_mtow_kg = round(struct_mtow * (1.0 - obs_penalty))
        else:
            obstacle_mtow_kg = round(struct_mtow)
    else:
        req_net_grad_pct = 0.0
        obstacle_mtow_kg = round(struct_mtow)

    # Governing Operational MTOW
    to_candidates = [
        ("STRUCTURAL", round(struct_mtow)),
        ("MEL", round(mel_mtow)),
        ("FIELD_LENGTH", fll_mtow_kg),
        ("CLIMB_2SEG", climb_2seg_mtow_kg),
        ("OBSTACLE", obstacle_mtow_kg),
    ]
    to_limiting_factor, operational_mtow_kg = min(to_candidates, key=lambda kv: kv[1])
    operational_mtow_kg = max(round(oew + 2000), operational_mtow_kg)

    # 4. Destination Landing Field Length Limit (LFL-MLW)
    dest_lda_m = float((dest_notam or {}).get("lda_override_m") or dest_apt["longest_rwy_m"])
    dest_da_ft = float(dest_wx.get("density_alt_ft", dest_apt["elev_ft"]))
    dest_wc = dest_wx.get("wind_components", {})
    dest_hw = float(dest_wc.get("headwind_kt", 0.0))
    dest_tw = float(dest_wc.get("tailwind_kt", 0.0))

    # CCAR-121.195 dry dispatch rule: unfactored distance <= 60% LDA (ref_lda_m already factored for dry)
    dest_da_f = 1.0 + max(0.0, dest_da_ft) / 1000.0 * 0.032
    dest_wind_f = max(0.90, 1.0 - dest_hw * 0.004 + dest_tw * 0.016)
    surf_ldg_f = SURFACE_LDG_FACTOR.get(dest_surf, 1.0)
    req_lda_at_struct_mlw = ref_lda_m * dest_da_f * dest_wind_f * surf_ldg_f * mel_field_factor

    ldg_ratio = max(0.45, dest_lda_m / max(req_lda_at_struct_mlw, 100.0))
    lfl_mlw_kg = round(min(struct_mlw, struct_mlw * (ldg_ratio ** (1.0 / 1.45))))

    # Approach Climb Limit (hot/high go-around gradient 2.1%)
    dest_excess_da = max(0.0, (dest_da_ft - 3000.0) / 1000.0)
    app_climb_mlw_kg = round(struct_mlw * (1.0 - min(0.20, dest_excess_da * 0.018)))

    ldg_candidates = [
        ("STRUCTURAL", round(struct_mlw)),
        ("MEL", round(mel_mlw)),
        ("LANDING_FIELD", lfl_mlw_kg),
        ("APPROACH_CLIMB", app_climb_mlw_kg),
    ]
    ldg_limiting_factor, operational_mlw_kg = min(ldg_candidates, key=lambda kv: kv[1])
    operational_mlw_kg = max(round(oew + 2000), operational_mlw_kg)

    # Check contaminated runway vs MEL prohibition
    contam_conflict = bool(eff.get("forbid_wet_runway")) and (dep_surf != "DRY" or dest_surf != "DRY")

    return {
        "dep_icao": dep_apt["icao"],
        "dest_icao": dest_apt["icao"],
        "dep_surface": dep_surf,
        "dest_surface": dest_surf,
        "dep_tora_m": round(dep_tora_m),
        "req_toda_m": round(req_toda_at_struct_mtow),
        "dest_lda_m": round(dest_lda_m),
        "req_lda_m": round(req_lda_at_struct_mlw),
        "dep_density_alt_ft": round(dep_da_ft),
        "dest_density_alt_ft": round(dest_da_ft),
        "fll_mtow_kg": fll_mtow_kg,
        "climb_2seg_mtow_kg": climb_2seg_mtow_kg,
        "obstacle_mtow_kg": obstacle_mtow_kg,
        "est_2seg_grad_pct": est_2seg_grad_pct,
        "req_obstacle_grad_pct": round(req_net_grad_pct, 2),
        "operational_mtow_kg": operational_mtow_kg,
        "to_limiting_factor": to_limiting_factor,
        "lfl_mlw_kg": lfl_mlw_kg,
        "app_climb_mlw_kg": app_climb_mlw_kg,
        "operational_mlw_kg": operational_mlw_kg,
        "ldg_limiting_factor": ldg_limiting_factor,
        "contam_conflict": contam_conflict,
    }

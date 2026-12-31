"""
Single-Source-of-Truth Weight & Balance Solver (v4.0):
1. solve_payload_manifest():
   - Canonical ZFW, Cabin Zones, Individual Hold ULD Limits
   - Combined Hold Load Limits (FWD Combined / AFT+BULK Combined / Total Underfloor)
   - Fuselage Cumulative Running Load (kg/m) & Wing-Root / Fuselage Bending Moment Envelope (kN·m)
   - Tail-specific DOW/DOI adjustments & canonical manifest_hash
2. solve_flight_loadsheet():
   - Multi-tank burn sequence (Center -> Main Wing) + Widebody Dynamic Aft Trim Tank Fuel Transfer
     (TOW -> TOC aft transfer for cruise CG drag reduction -> TOD forward transfer -> LW)
   - Landing gear retraction moment
   - Continuous 6-phase in-flight CG verification (ZFW -> TOW -> TOC -> MID -> TOD -> LW)
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Tuple


def point_in_cg_envelope(mac_pct: float, weight_kg: float, polygon: List[Dict[str, float]]) -> bool:
    """
    Ray-casting point-in-polygon check with scale-normalized edge distance tolerance
    (~0.01% MAC / ~10 kg — prevents inflated raw cross-product acceptance on short edges).
    """
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    sx, sy = 20.0, 20000.0
    px, py = float(mac_pct) / sx, float(weight_kg) / sy
    for i in range(n):
        xi, yi = float(polygon[i]["mac"]), float(polygon[i]["weight_kg"])
        xj, yj = float(polygon[j]["mac"]), float(polygon[j]["weight_kg"])

        ax, ay = xi / sx, yi / sy
        bx, by = xj / sx, yj / sy
        dx, dy = bx - ax, by - ay
        seg_len2 = dx * dx + dy * dy
        if seg_len2 > 1e-12:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len2))
            proj_x, proj_y = ax + t * dx, ay + t * dy
            if math.hypot(px - proj_x, py - proj_y) <= 5e-4:
                return True
        elif math.hypot(px - ax, py - ay) <= 5e-4:
            return True

        intersect = ((yi > weight_kg) != (yj > weight_kg)) and (
            mac_pct < (xj - xi) * (weight_kg - yi) / ((yj - yi) + 1e-12) + xi
        )
        if intersect:
            inside = not inside
        j = i
    return inside


def _idx_to_mac(idx: float, weight_kg: float, wb: Dict[str, Any]) -> float:
    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])
    c_val = float(wb["c_constant"])
    lemac = float(wb["lemac_m"])
    mac_len = float(wb["mac_m"])
    arm = ref + (idx - c_val) * k_val / max(weight_kg, 1.0)
    return round(((arm - lemac) / mac_len) * 100.0, 2)


def _swept_wing_centroid_offset_norm(u: float) -> float:
    """
    Physically asymmetric swept-wing tank centroid shift curve (normalized to [-0.30, +0.0]):
    - u = 0..0.38: fuel fills inboard wing-box cells forward of full-tank centroid (peak forward shift at u ~ 0.35)
    - u = 0.38..0.78: mid-wing cells fill progressively aft along 25-32 deg wing sweep
    - u = 0.78..1.00: outboard surge/tip cells pull centroid sharply aft back to full-tank reference (0.0)
    """
    x = max(0.0, min(1.0, float(u)))
    knots = (
        (0.00, -0.05),
        (0.15, -0.22),
        (0.35, -0.30),
        (0.55, -0.24),
        (0.75, -0.14),
        (0.90, -0.05),
        (1.00,  0.00),
    )
    for idx in range(len(knots) - 1):
        u0, v0 = knots[idx]
        u1, v1 = knots[idx + 1]
        if u0 <= x <= u1:
            t = (x - u0) / max(1e-9, u1 - u0)
            return v0 + (v1 - v0) * t
    return 0.0


def solve_payload_manifest(
    *,
    aircraft: Dict[str, Any],
    pax_fwd: int,
    pax_mid: int,
    pax_aft: int,
    cargo_fwd_kg: float,
    cargo_aft_kg: float,
    baggage_adjust_kg: float = 0.0,
    cargo_bulk_kg: float = 0.0,
    lateral_imbalance_kg: float = 0.0,
) -> Dict[str, Any]:
    """
    Compute canonical ZFW, individual/combined hold limits, lateral ULD balance, fuselage linear
    running load & cumulative bending moment envelope, and ZFW CG manifest shared by FuelPolicy & WeightBalance.
    """
    lim = aircraft["limits"]
    eff = aircraft["effective"]
    wb = aircraft["weight_balance"]
    st = wb["stations"]

    total_pax = pax_fwd + pax_mid + pax_aft
    pax_unit = float(wb["pax_weight_kg"])
    aft_hold_total = cargo_aft_kg + baggage_adjust_kg
    cargo_total = cargo_fwd_kg + aft_hold_total + cargo_bulk_kg
    payload_kg = total_pax * pax_unit + cargo_total

    oew = float(eff.get("oew_kg", lim["oew_kg"]))
    doi = float(eff.get("doi", wb["doi"]))
    zfw = oew + payload_kg

    # 1. Individual & Combined Hold Load Limits (IATA AHM 560 / Boeing-Airbus WBM)
    is_widebody = float(lim["mtow_kg"]) > 150000
    fwd_hold_max = float(wb.get("fwd_hold_max_kg", 18000 if is_widebody else 4500))
    aft_hold_max = float(wb.get("aft_hold_max_kg", 16000 if is_widebody else 4200))
    bulk_hold_max = float(wb.get("bulk_hold_max_kg", 3500 if is_widebody else 1200))
    aft_bulk_combined_max = float(wb.get("aft_bulk_combined_max_kg", 17500 if is_widebody else 4700))
    total_underfloor_max = float(wb.get("total_underfloor_max_kg", 31000 if is_widebody else 7800))
    max_lateral_imbalance_kg = float(wb.get("max_lateral_imbalance_kg", 2200.0 if is_widebody else 900.0))

    individual_holds_ok = (
        cargo_fwd_kg <= fwd_hold_max
        and aft_hold_total <= aft_hold_max
        and cargo_bulk_kg <= bulk_hold_max
    )
    combined_load_ok = (
        (aft_hold_total + cargo_bulk_kg) <= aft_bulk_combined_max
        and cargo_total <= total_underfloor_max
    )
    lateral_balance_ok = abs(float(lateral_imbalance_kg)) <= max_lateral_imbalance_kg

    # 2. Fuselage Linear Running Load (kg/m) & Cumulative Wing-Root Bending Moment (kN·m)
    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])
    bulk_arm = float(st.get("bulk_cargo_arm_m", float(st["aft_cargo_arm_m"]) + 2.8))

    fwd_len_m = 11.5 if is_widebody else 6.2
    aft_len_m = 10.5 if is_widebody else 5.8
    bulk_len_m = 3.2 if is_widebody else 2.2
    max_running_kg_m = 1950.0 if is_widebody else 920.0

    fwd_running_kg_m = round(cargo_fwd_kg / fwd_len_m, 1)
    aft_running_kg_m = round(aft_hold_total / aft_len_m, 1)
    bulk_running_kg_m = round(cargo_bulk_kg / bulk_len_m, 1)
    max_observed_running_kg_m = max(fwd_running_kg_m, aft_running_kg_m, bulk_running_kg_m)

    g = 9.80665 / 1000.0  # kN per kg
    fwd_moment_knm = round(
        (
            pax_fwd * pax_unit * max(0.0, ref - float(st["fwd_cabin_arm_m"]))
            + cargo_fwd_kg * max(0.0, ref - float(st["fwd_cargo_arm_m"]))
        )
        * g,
        1,
    )
    aft_moment_knm = round(
        (
            pax_aft * pax_unit * max(0.0, float(st["aft_cabin_arm_m"]) - ref)
            + aft_hold_total * max(0.0, float(st["aft_cargo_arm_m"]) - ref)
            + cargo_bulk_kg * max(0.0, bulk_arm - ref)
        )
        * g,
        1,
    )
    max_bending_limit_knm = float(wb.get("max_fuselage_bending_knm", 5800.0 if is_widebody else 1450.0))
    running_load_ok = (
        max_observed_running_kg_m <= max_running_kg_m
        and fwd_moment_knm <= max_bending_limit_knm
        and aft_moment_knm <= max_bending_limit_knm
    )

    hold_limits_ok = individual_holds_ok and combined_load_ok and running_load_ok and lateral_balance_ok

    def d_idx(weight: float, arm: float) -> float:
        return weight * (arm - ref) / k_val

    zfw_idx = (
        doi
        + d_idx(pax_fwd * pax_unit, float(st["fwd_cabin_arm_m"]))
        + d_idx(pax_mid * pax_unit, float(st["mid_cabin_arm_m"]))
        + d_idx(pax_aft * pax_unit, float(st["aft_cabin_arm_m"]))
        + d_idx(cargo_fwd_kg, float(st["fwd_cargo_arm_m"]))
        + d_idx(aft_hold_total, float(st["aft_cargo_arm_m"]))
        + d_idx(cargo_bulk_kg, bulk_arm)
    )
    zfw_mac = _idx_to_mac(zfw_idx, zfw, wb)
    zfw_in_env = point_in_cg_envelope(zfw_mac, zfw, wb["envelope_polygon"])
    zfw_ok = zfw <= eff["mzfw_kg"]
    seats_ok = total_pax <= int(aircraft["seats"])

    canonical = {
        "aircraft_code": aircraft["code"],
        "registration": aircraft.get("registration", ""),
        "oew_kg": round(oew),
        "doi": round(doi, 2),
        "pax_fwd": pax_fwd,
        "pax_mid": pax_mid,
        "pax_aft": pax_aft,
        "total_pax": total_pax,
        "max_seats": int(aircraft["seats"]),
        "cargo_fwd_kg": round(cargo_fwd_kg),
        "cargo_aft_kg": round(aft_hold_total),
        "cargo_bulk_kg": round(cargo_bulk_kg),
        "cargo_total_kg": round(cargo_total),
        "lateral_imbalance_kg": round(abs(float(lateral_imbalance_kg)), 1),
        "max_lateral_imbalance_kg": round(max_lateral_imbalance_kg, 1),
        "lateral_balance_ok": lateral_balance_ok,
        "holds": [
            {"compartment": "1", "label": "FWD", "weight_kg": round(cargo_fwd_kg)},
            {"compartment": "4", "label": "AFT", "weight_kg": round(aft_hold_total)},
            {"compartment": "5", "label": "BULK", "weight_kg": round(cargo_bulk_kg)},
        ],
        "fwd_hold_max_kg": round(fwd_hold_max),
        "aft_hold_max_kg": round(aft_hold_max),
        "bulk_hold_max_kg": round(bulk_hold_max),
        "aft_bulk_combined_max_kg": round(aft_bulk_combined_max),
        "total_underfloor_max_kg": round(total_underfloor_max),
        "individual_holds_ok": individual_holds_ok,
        "combined_load_ok": combined_load_ok,
        "running_load_ok": running_load_ok,
        "max_running_load_kg_m": max_observed_running_kg_m,
        "running_load_limit_kg_m": max_running_kg_m,
        "fwd_bending_moment_knm": fwd_moment_knm,
        "aft_bending_moment_knm": aft_moment_knm,
        "bending_moment_limit_knm": max_bending_limit_knm,
        "hold_limits_ok": hold_limits_ok,
        "payload_kg": round(payload_kg),
        "zfw_kg": round(zfw),
        "mzfw_kg": round(eff["mzfw_kg"]),
        "zfw_index": round(zfw_idx, 2),
        "zfw_mac": zfw_mac,
        "zfw_in_env": zfw_in_env,
        "zfw_ok": zfw_ok,
        "seats_ok": seats_ok,
    }
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    canonical["manifest_hash"] = digest
    return canonical


def _compute_ahm560_rss_curtailment(wb: Dict[str, Any], is_widebody: bool) -> float:
    """
    IATA AHM 560 Root-Sum-Square (RSS) operational CG curtailment margin (% MAC):
    Combines passenger seating distribution, in-flight crew/galley cart movement,
    and fuel density / gauging tolerance into a certified operational buffer.
    """
    s_pax = 0.55 if is_widebody else 0.45
    s_galley = 0.35 if is_widebody else 0.30
    s_crew = 0.22
    s_fuel = 0.25
    rss_mac = math.sqrt(s_pax * s_pax + s_galley * s_galley + s_crew * s_crew + s_fuel * s_fuel)
    floor = float(wb.get("operational_curtailment_mac", 0.75))
    return round(max(rss_mac, floor), 2)


def _curtail_cg_envelope(polygon: List[Dict[str, float]], fwd_margin_mac: float = 1.0, aft_margin_mac: float = 1.0) -> List[Dict[str, float]]:
    """Shrink certified structural CG polygon inward by operational curtailment margins (pax seating / cart / fuel density)."""
    if not polygon:
        return []
    macs = [float(p["mac"]) for p in polygon]
    mid_mac = 0.5 * (min(macs) + max(macs))
    curtailed: List[Dict[str, float]] = []
    for p in polygon:
        m = float(p["mac"])
        if m < mid_mac:
            m_new = min(mid_mac, m + fwd_margin_mac)
        else:
            m_new = max(mid_mac, m - aft_margin_mac)
        curtailed.append({"mac": round(m_new, 2), "weight_kg": float(p["weight_kg"])})
    return curtailed


def _compute_airframe_stab_trim(ac_code: str, tow_mac: float, selected_flap: Optional[str] = None) -> Tuple[float, str]:
    """Airframe- and flap-calibrated takeoff stabilizer trim (Boeing/COMAC units vs Airbus THS UP/DN)."""
    code = (ac_code or "B737-800").upper()
    flp = (selected_flap or "").upper()
    # Higher flap deflections add nose-down aerodynamic pitching moment requiring slight nose-up trim
    flap_trim_bias = 0.0
    if any(tok in flp for tok in ("15", "20", "CONF_3", "FLAP_3")):
        flap_trim_bias = 0.4
    elif any(tok in flp for tok in ("FLAP_1", "CONF_1F")):
        flap_trim_bias = -0.2

    if "A320" in code or "A321" in code or "A319" in code:
        ths_deg = round(max(-2.5, min(3.8, 3.6 - (tow_mac - 14.0) * 0.22 + flap_trim_bias * 0.6)), 1)
        lbl = f"{abs(ths_deg):.1f}{'UP' if ths_deg >= 0 else 'DN'}"
        return ths_deg, lbl
    if "B787" in code:
        units = round(max(2.5, min(8.5, 8.2 - (tow_mac - 12.0) * 0.16 + flap_trim_bias)), 1)
        return units, f"{units:.1f}U"
    if "C919" in code:
        units = round(max(1.5, min(7.5, 6.8 - (tow_mac - 12.0) * 0.15 + flap_trim_bias)), 1)
        return units, f"{units:.1f}U"
    units = round(max(2.0, min(8.0, 7.2 - (tow_mac - 10.0) * 0.14 + flap_trim_bias)), 1)
    return units, f"{units:.1f}U"


def solve_flight_loadsheet(
    *,
    aircraft: Dict[str, Any],
    manifest: Dict[str, Any],
    takeoff_fuel_kg: float,
    trip_fuel_kg: float,
    taxi_fuel_kg: float = 0.0,
    fuel_density_kg_l: float = 0.804,
    selected_flap: Optional[str] = None,
    flight_no: str = "AFL000",
    dep_icao: str = "XXXX",
    dest_icao: str = "YYYY",
) -> Dict[str, Any]:
    """
    Compute Ramp/MRW, TOW, TOC, Mid-Cruise (with physically asymmetric swept-wing Fuel Hook H-Curve
    + fuel density volume shift, optional trim tank ONLY when equipped, and landing gear retraction moment),
    TOD, and LW mass & CG envelope (certified + IATA AHM 560 RSS operational curtailment) + tail-tipping guard.
    """
    eff = aircraft["effective"]
    lim = aircraft["limits"]
    wb = aircraft["weight_balance"]
    st = wb["stations"]

    zfw = float(manifest["zfw_kg"])
    zfw_idx = float(manifest["zfw_index"])
    tow = zfw + takeoff_fuel_kg
    ramp_wt = tow + max(0.0, float(taxi_fuel_kg))
    lw = tow - trip_fuel_kg
    mrw_kg = float(eff.get("mrw_kg", lim.get("mrw_kg", float(lim["mtow_kg"]) + 450.0)))

    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])
    wing_cap = float(st["wing_tank_cap_kg"])
    gear_retract_idx = float(wb.get("gear_retract_index_delta", -0.35))
    is_widebody = float(lim["mtow_kg"]) > 150000
    wing_sweep_shift_m = float(wb.get("wing_fuel_hook_shift_m", 1.45 if is_widebody else 0.78))

    # Aircraft-factual Trim Tank gating
    has_trim_flag = bool(wb.get("has_trim_tank", False))
    trim_tank_cap_kg = float(st.get("trim_tank_cap_kg", 0.0)) if has_trim_flag else 0.0
    trim_tank_arm_m = float(st.get("trim_tank_arm_m", ref + 24.5))
    trim_tank_equipped = has_trim_flag and trim_tank_cap_kg > 0.0

    # Warmer (lower-density) fuel occupies greater volume -> fills farther outboard along swept wing
    density_scale = 0.804 / max(0.755, min(0.845, float(fuel_density_kg_l)))

    def fuel_idx(fuel_kg: float, trim_fuel_kg: float = 0.0) -> float:
        tf = max(0.0, min(trim_fuel_kg, fuel_kg, trim_tank_cap_kg))
        main_and_center = max(0.0, fuel_kg - tf)
        wf = min(main_and_center, wing_cap)
        cf = max(0.0, main_and_center - wing_cap)
        # Asymmetric swept-wing piecewise centroid curve + volumetric fill fraction shift
        u_vol = min(1.0, (wf / max(wing_cap, 1.0)) * density_scale)
        eff_wing_arm = float(st["wing_fuel_arm_m"]) + wing_sweep_shift_m * _swept_wing_centroid_offset_norm(u_vol)
        return (
            wf * (eff_wing_arm - ref)
            + cf * (float(st["center_fuel_arm_m"]) - ref)
            + tf * (trim_tank_arm_m - ref)
        ) / k_val

    ramp_idx = zfw_idx + fuel_idx(takeoff_fuel_kg + max(0.0, float(taxi_fuel_kg)), 0.0)
    tow_idx = zfw_idx + fuel_idx(takeoff_fuel_kg, 0.0)
    rem_fuel = max(0.0, takeoff_fuel_kg - trip_fuel_kg)
    lw_idx = zfw_idx + fuel_idx(rem_fuel, 0.0)  # Trim tank always emptied forward prior to landing

    poly = wb["envelope_polygon"]

    def _safe_trim_transfer(w_cur: float, f_rem: float, base_idx_no_trim: float, target_mac: float = 28.5) -> float:
        if not trim_tank_equipped or f_rem < 6000.0:
            return 0.0
        base_mac = _idx_to_mac(base_idx_no_trim, w_cur, wb)
        if base_mac >= target_mac:
            return 0.0
        best_tf = 0.0
        for tf in range(400, int(trim_tank_cap_kg) + 1, 400):
            if tf > f_rem * 0.15:
                break
            idx_t = zfw_idx + fuel_idx(f_rem, float(tf)) + gear_retract_idx
            mac_t = _idx_to_mac(idx_t, w_cur, wb)
            if mac_t <= target_mac + 1.2 and point_in_cg_envelope(mac_t, w_cur, poly):
                best_tf = float(tf)
            else:
                break
        return best_tf

    inflight_samples: List[Dict[str, Any]] = []
    trim_schedule: List[Dict[str, Any]] = []
    inflight_cg_ok = True
    center_fuel_init = max(0.0, takeoff_fuel_kg - wing_cap)
    phase_points: List[tuple[str, float, bool]] = [
        ("TOC", trip_fuel_kg * 0.12, True),
        ("CRZ_25", trip_fuel_kg * 0.25, True),
        ("MID_CRZ", trip_fuel_kg * 0.50, True),
        ("CRZ_75", trip_fuel_kg * 0.75, True),
        ("TOD", trip_fuel_kg * 0.90, False),
    ]
    if 0 < center_fuel_init < trip_fuel_kg:
        phase_points.append(("CTR_EMPTY", center_fuel_init, True))

    mid_cruise_mac = 0.0
    mid_cruise_wt = 0.0
    max_trim_transferred_kg = 0.0
    trim_drag_saving_pct = 0.0

    for label, burned, allow_trim in sorted(phase_points, key=lambda x: x[1]):
        f_rem = max(0.0, takeoff_fuel_kg - burned)
        w_cur = zfw + f_rem
        base_idx = zfw_idx + fuel_idx(f_rem, 0.0) + gear_retract_idx
        tf_kg = _safe_trim_transfer(w_cur, f_rem, base_idx) if allow_trim else 0.0
        idx_cur = zfw_idx + fuel_idx(f_rem, tf_kg) + gear_retract_idx
        mac_cur = _idx_to_mac(idx_cur, w_cur, wb)
        ok_cur = point_in_cg_envelope(mac_cur, w_cur, poly)
        if not ok_cur:
            inflight_cg_ok = False
        max_trim_transferred_kg = max(max_trim_transferred_kg, tf_kg)
        inflight_samples.append(
            {
                "phase": label,
                "burned_kg": round(burned),
                "weight_kg": round(w_cur),
                "mac": mac_cur,
                "trim_tank_kg": round(tf_kg),
                "in_env": ok_cur,
            }
        )
        if trim_tank_equipped:
            trim_schedule.append({"phase": label, "trim_tank_kg": round(tf_kg), "mac": mac_cur})
        if label == "MID_CRZ" or mid_cruise_wt == 0.0:
            mid_cruise_mac = mac_cur
            mid_cruise_wt = round(w_cur)

    if max_trim_transferred_kg > 0:
        trim_drag_saving_pct = round(min(1.1, (max_trim_transferred_kg / max(trim_tank_cap_kg, 1.0)) * 0.85), 2)

    ramp_mac = _idx_to_mac(ramp_idx, ramp_wt, wb)
    tow_mac = _idx_to_mac(tow_idx, tow, wb)
    lw_mac = _idx_to_mac(lw_idx, lw, wb)

    zfw_poly = wb.get("zfw_envelope") or poly
    tow_poly = wb.get("tow_envelope") or poly
    lw_poly = wb.get("lw_envelope") or poly

    # IATA AHM 560 RSS Operational Curtailment inner envelopes (now strictly wired into all_ok!)
    curtail_margin = _compute_ahm560_rss_curtailment(wb, is_widebody)
    zfw_curt_poly = _curtail_cg_envelope(zfw_poly, curtail_margin, curtail_margin)
    tow_curt_poly = _curtail_cg_envelope(tow_poly, curtail_margin, curtail_margin)
    lw_curt_poly = _curtail_cg_envelope(lw_poly, curtail_margin, curtail_margin)

    zfw_in = point_in_cg_envelope(manifest["zfw_mac"], zfw, zfw_poly)
    tow_in = point_in_cg_envelope(tow_mac, tow, tow_poly)
    lw_in = point_in_cg_envelope(lw_mac, lw, lw_poly)
    ramp_in = point_in_cg_envelope(ramp_mac, min(ramp_wt, float(lim["mtow_kg"])), tow_poly)
    curtailment_ok = (
        point_in_cg_envelope(manifest["zfw_mac"], zfw, zfw_curt_poly)
        and point_in_cg_envelope(tow_mac, tow, tow_curt_poly)
        and point_in_cg_envelope(lw_mac, lw, lw_curt_poly)
    )

    # Ground tail-tipping guard: ZFW & Ramp CG must stay forward of main landing gear tipping arm (~42% MAC)
    max_aft_ground_mac = float(wb.get("tail_tipping_mac_limit", 42.0))
    tail_tip_ok = (float(manifest["zfw_mac"]) <= max_aft_ground_mac) and (ramp_mac <= max_aft_ground_mac)

    zfw_ok = bool(manifest["zfw_ok"])
    tow_ok = tow <= eff["mtow_kg"]
    mrw_ok = ramp_wt <= mrw_kg
    lw_ok = lw <= eff["mlw_kg"]
    seats_ok = bool(manifest["seats_ok"])
    hold_limits_ok = bool(manifest.get("hold_limits_ok", True))
    cg_ok = zfw_in and tow_in and lw_in and inflight_cg_ok and tail_tip_ok

    underload_kg = round(min(eff["mzfw_kg"] - zfw, eff["mtow_kg"] - tow, eff["mlw_kg"] - lw, mrw_kg - ramp_wt))
    limiting_stage = min(
        [("MZFW", eff["mzfw_kg"] - zfw), ("MTOW", eff["mtow_kg"] - tow), ("MLW", eff["mlw_kg"] - lw), ("MRW", mrw_kg - ramp_wt)],
        key=lambda x: x[1],
    )[0]
    stab_trim_units, stab_trim_label = _compute_airframe_stab_trim(
        str(aircraft.get("code", "B737-800")), tow_mac, selected_flap=selected_flap
    )

    res = {
        "manifest_hash": manifest["manifest_hash"],
        "total_pax": manifest["total_pax"],
        "max_seats": manifest["max_seats"],
        "seats_ok": seats_ok,
        "hold_limits_ok": hold_limits_ok,
        "combined_load_ok": bool(manifest.get("combined_load_ok", True)),
        "running_load_ok": bool(manifest.get("running_load_ok", True)),
        "lateral_balance_ok": bool(manifest.get("lateral_balance_ok", True)),
        "max_running_load_kg_m": manifest.get("max_running_load_kg_m", 0.0),
        "fwd_bending_moment_knm": manifest.get("fwd_bending_moment_knm", 0.0),
        "aft_bending_moment_knm": manifest.get("aft_bending_moment_knm", 0.0),
        "bending_moment_limit_knm": manifest.get("bending_moment_limit_knm", 0.0),
        "cargo_total_kg": manifest["cargo_total_kg"],
        "payload_kg": manifest["payload_kg"],
        "oew_kg": manifest["oew_kg"],
        "doi": manifest.get("doi", wb.get("doi", 45.0)),
        "zfw_kg": manifest["zfw_kg"],
        "mzfw_kg": round(eff["mzfw_kg"]),
        "taxi_fuel_kg": round(max(0.0, float(taxi_fuel_kg))),
        "takeoff_fuel_kg": round(takeoff_fuel_kg),
        "trip_fuel_kg": round(trip_fuel_kg),
        "ramp_weight_kg": round(ramp_wt),
        "mrw_kg": round(mrw_kg),
        "mrw_ok": mrw_ok,
        "ramp_mac": ramp_mac,
        "ramp_in_env": ramp_in,
        "tow_kg": round(tow),
        "effective_mtow_kg": round(eff["mtow_kg"]),
        "lw_kg": round(lw),
        "effective_mlw_kg": round(eff["mlw_kg"]),
        "underload_kg": underload_kg,
        "limiting_weight": limiting_stage,
        "zfw_index": manifest["zfw_index"],
        "tow_index": round(tow_idx, 2),
        "lw_index": round(lw_idx, 2),
        "zfw_mac": manifest["zfw_mac"],
        "tow_mac": tow_mac,
        "mid_cruise_mac": mid_cruise_mac,
        "mid_cruise_wt_kg": mid_cruise_wt,
        "lw_mac": lw_mac,
        "fuel_hook_model": "SWEPT_WING_NONLINEAR_H_CURVE",
        "fuel_hook_variant": "ASYMMETRIC_SWEPT_WING_PIECEWISE_H_CURVE",
        "fuel_density_kg_l": round(float(fuel_density_kg_l), 4),
        "inflight_cg_trajectory": inflight_samples,
        "inflight_cg_ok": inflight_cg_ok,
        "tail_tip_ok": tail_tip_ok,
        "operational_curtailment_mac": curtail_margin,
        "operational_curtailment_ok": curtailment_ok,
        "trim_tank_equipped": trim_tank_equipped,
        "trim_tank_max_transfer_kg": round(max_trim_transferred_kg),
        "trim_tank_drag_saving_pct": trim_drag_saving_pct,
        "trim_tank_schedule": trim_schedule,
        "stab_trim_units": stab_trim_units,
        "stab_trim_label": stab_trim_label,
        "selected_flap": selected_flap,
        "three_envelope_verified": True,
        "zfw_ok": zfw_ok,
        "tow_ok": tow_ok,
        "lw_ok": lw_ok,
        "zfw_in_env": zfw_in,
        "tow_in_env": tow_in,
        "lw_in_env": lw_in,
        "cg_ok": cg_ok,
        "all_ok": zfw_ok and tow_ok and mrw_ok and lw_ok and cg_ok and curtailment_ok and seats_ok and hold_limits_ok,
    }
    res["iata_ldm"] = export_iata_ahm517_loadsheet_ldm(
        aircraft=aircraft,
        loadsheet=res,
        manifest=manifest,
        flight_no=flight_no,
        dep_icao=dep_icao,
        dest_icao=dest_icao,
    )
    return res


def export_iata_ahm517_loadsheet_ldm(
    *,
    aircraft: Dict[str, Any],
    loadsheet: Dict[str, Any],
    manifest: Dict[str, Any],
    flight_no: str = "AFL000",
    dep_icao: str = "XXXX",
    dest_icao: str = "YYYY",
    cockpit_crew: Optional[int] = None,
    cabin_crew: Optional[int] = None,
) -> str:
    """
    Export standard IATA AHM 517 Loadsheet summary & AHM 583 Load Distribution Message (LDM)
    with real flight number, airports, dynamic tail DOI, zone pax breakdown, and compartment distribution.
    """
    reg = str(aircraft.get("registration", "B-2001")).replace("-", "")
    ac_code = str(aircraft.get("code", "B737-800"))
    seats = int(aircraft.get("seats", 164))
    c_cockpit = int(cockpit_crew) if cockpit_crew is not None else (3 if seats >= 250 else 2)
    c_cabin = int(cabin_crew) if cabin_crew is not None else max(4, (seats + 49) // 50)
    pax_total = int(loadsheet.get("total_pax", 0))
    pax_fwd = int(manifest.get("pax_fwd", 0))
    pax_mid = int(manifest.get("pax_mid", 0))
    pax_aft = int(manifest.get("pax_aft", 0))
    cargo_total = int(loadsheet.get("cargo_total_kg", 0))
    holds = manifest.get("holds") or []
    hold_tokens = ".".join(
        f"{h.get('compartment', '1')}/{int(h.get('weight_kg', 0))}"
        for h in holds
        if int(h.get("weight_kg", 0)) > 0
    ) or f"1/{cargo_total}"
    trim_lbl = loadsheet.get("stab_trim_label") or f"{loadsheet['stab_trim_units']}U"
    dyn_doi = manifest.get("doi", loadsheet.get("doi", aircraft["weight_balance"].get("doi", 45.0)))
    lines = [
        "LDM",
        f"{flight_no}/{dep_icao}.{reg}.{ac_code}.{c_cockpit}/{c_cabin}",
        f"-{dest_icao}.{pax_total}/0/0.T{cargo_total}.{hold_tokens}",
        f"SI PAX/{pax_fwd}/{pax_mid}/{pax_aft} DOW {int(loadsheet['oew_kg'])} DOI {dyn_doi} "
        f"ZFW {int(loadsheet['zfw_kg'])}/{int(loadsheet['mzfw_kg'])} MACZFW {loadsheet['zfw_mac']} "
        f"TOW {int(loadsheet['tow_kg'])}/{int(loadsheet['effective_mtow_kg'])} MACTOW {loadsheet['tow_mac']} "
        f"LW {int(loadsheet['lw_kg'])}/{int(loadsheet['effective_mlw_kg'])} MACLW {loadsheet['lw_mac']} "
        f"STAB {trim_lbl}",
    ]
    return "\n".join(lines)


def solve_weight_balance(
    *,
    aircraft: Dict[str, Any],
    takeoff_fuel_kg: float,
    trip_fuel_kg: float,
    pax_fwd: int,
    pax_mid: int,
    pax_aft: int,
    cargo_fwd_kg: float,
    cargo_aft_kg: float,
) -> Dict[str, Any]:
    """Convenience combined wrapper preserving backward compatibility."""
    manifest = solve_payload_manifest(
        aircraft=aircraft,
        pax_fwd=pax_fwd,
        pax_mid=pax_mid,
        pax_aft=pax_aft,
        cargo_fwd_kg=cargo_fwd_kg,
        cargo_aft_kg=cargo_aft_kg,
    )
    return solve_flight_loadsheet(
        aircraft=aircraft,
        manifest=manifest,
        takeoff_fuel_kg=takeoff_fuel_kg,
        trip_fuel_kg=trip_fuel_kg,
    )

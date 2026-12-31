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
from typing import Any, Dict, List, Optional, Tuple


def point_in_cg_envelope(mac_pct: float, weight_kg: float, polygon: List[Dict[str, float]]) -> bool:
    """Ray-casting point-in-polygon check with numerical boundary tolerance."""
    n = len(polygon)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(polygon[i]["mac"]), float(polygon[i]["weight_kg"])
        xj, yj = float(polygon[j]["mac"]), float(polygon[j]["weight_kg"])

        if min(xi, xj) - 0.05 <= mac_pct <= max(xi, xj) + 0.05 and min(yi, yj) - 5 <= weight_kg <= max(yi, yj) + 5:
            if abs((xj - xi) * (weight_kg - yi) - (yj - yi) * (mac_pct - xi)) < 250.0:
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
) -> Dict[str, Any]:
    """
    Compute canonical ZFW, individual/combined hold limits, fuselage linear running load &
    cumulative bending moment envelope, and ZFW CG manifest shared by FuelPolicy & WeightBalance.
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
    # Combined Load Limits (e.g., AFT + BULK combined structural limit & total underfloor limit)
    aft_bulk_combined_max = float(wb.get("aft_bulk_combined_max_kg", 17500 if is_widebody else 4700))
    total_underfloor_max = float(wb.get("total_underfloor_max_kg", 31000 if is_widebody else 7800))

    individual_holds_ok = (
        cargo_fwd_kg <= fwd_hold_max
        and aft_hold_total <= aft_hold_max
        and cargo_bulk_kg <= bulk_hold_max
    )
    combined_load_ok = (
        (aft_hold_total + cargo_bulk_kg) <= aft_bulk_combined_max
        and cargo_total <= total_underfloor_max
    )

    # 2. Fuselage Linear Running Load (kg/m) & Cumulative Wing-Root Bending Moment (kN·m)
    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])
    bulk_arm = float(st.get("bulk_cargo_arm_m", float(st["aft_cargo_arm_m"]) + 2.8))

    # Compartment lengths (m) for underfloor cargo hold linear running-load intensity check (kg/m)
    # Main-deck passengers are verified via cumulative fuselage bending moment, NOT underfloor cargo floor rails.
    fwd_len_m = 11.5 if is_widebody else 6.2
    aft_len_m = 10.5 if is_widebody else 5.8
    bulk_len_m = 3.2 if is_widebody else 2.2
    max_running_kg_m = 1950.0 if is_widebody else 920.0

    fwd_running_kg_m = round(cargo_fwd_kg / fwd_len_m, 1)
    aft_running_kg_m = round(aft_hold_total / aft_len_m, 1)
    bulk_running_kg_m = round(cargo_bulk_kg / bulk_len_m, 1)
    max_observed_running_kg_m = max(fwd_running_kg_m, aft_running_kg_m, bulk_running_kg_m)

    # Cumulative fuselage bending moment about wing-box reference station (ref_arm_m)
    # Forward bending moment (positive nose-down load forward of wing box)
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

    hold_limits_ok = individual_holds_ok and combined_load_ok and running_load_ok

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


def _compute_airframe_stab_trim(ac_code: str, tow_mac: float) -> Tuple[float, str]:
    """Airframe-calibrated takeoff stabilizer trim table (Boeing/COMAC units vs Airbus THS deg)."""
    code = (ac_code or "B737-800").upper()
    if "A320" in code or "A321" in code or "A319" in code:
        # Airbus A320 THS: ~+1.8 UP at 18% MAC -> ~-1.6 DN at 36% MAC
        ths_deg = round(max(-2.5, min(3.8, 3.6 - (tow_mac - 14.0) * 0.22)), 1)
        lbl = f"{abs(ths_deg):.1f}{'UP' if ths_deg >= 0 else 'DN'}"
        return ths_deg, lbl
    if "B787" in code:
        units = round(max(2.5, min(8.5, 8.2 - (tow_mac - 12.0) * 0.16)), 1)
        return units, f"{units:.1f}U"
    if "C919" in code:
        units = round(max(1.5, min(7.5, 6.8 - (tow_mac - 12.0) * 0.15)), 1)
        return units, f"{units:.1f}U"
    # B737-800 default
    units = round(max(2.0, min(8.0, 7.2 - (tow_mac - 10.0) * 0.14)), 1)
    return units, f"{units:.1f}U"


def solve_flight_loadsheet(
    *,
    aircraft: Dict[str, Any],
    manifest: Dict[str, Any],
    takeoff_fuel_kg: float,
    trip_fuel_kg: float,
) -> Dict[str, Any]:
    """
    Compute TOW, TOC, Mid-Cruise (with swept-wing nonlinear Fuel Hook H-Curve, optional
    horizontal stabilizer trim tank ONLY when equipped, and landing gear retraction moment),
    TOD, and LW mass & CG envelope (certified + operational curtailment) continuously.
    """
    eff = aircraft["effective"]
    lim = aircraft["limits"]
    wb = aircraft["weight_balance"]
    st = wb["stations"]

    zfw = float(manifest["zfw_kg"])
    zfw_idx = float(manifest["zfw_index"])
    tow = zfw + takeoff_fuel_kg
    lw = tow - trip_fuel_kg

    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])
    wing_cap = float(st["wing_tank_cap_kg"])
    gear_retract_idx = float(wb.get("gear_retract_index_delta", -0.35))
    is_widebody = float(lim["mtow_kg"]) > 150000
    # Swept-wing Fuel Hook (H-Curve) arm shift (m): inboard root tank is forward, outboard tip tank is aft
    wing_sweep_shift_m = float(wb.get("wing_fuel_hook_shift_m", 1.45 if is_widebody else 0.78))

    # Aircraft-factual Trim Tank gating: B787-9, B737-800, A320-214, C919 do NOT have tail trim tanks!
    has_trim_flag = bool(wb.get("has_trim_tank", False))
    trim_tank_cap_kg = float(st.get("trim_tank_cap_kg", 0.0)) if has_trim_flag else 0.0
    trim_tank_arm_m = float(st.get("trim_tank_arm_m", ref + 24.5))
    trim_tank_equipped = has_trim_flag and trim_tank_cap_kg > 0.0

    def fuel_idx(fuel_kg: float, trim_fuel_kg: float = 0.0) -> float:
        tf = max(0.0, min(trim_fuel_kg, fuel_kg, trim_tank_cap_kg))
        main_and_center = max(0.0, fuel_kg - tf)
        wf = min(main_and_center, wing_cap)
        cf = max(0.0, main_and_center - wing_cap)
        # Nonlinear Swept-Wing Fuel Hook (H-Curve): zero-anchored at u=0 and u=1 (full wing tank centroid),
        # curving forward during mid-fill inboard loading before shifting aft as outboard tip tanks fill
        u = wf / max(wing_cap, 1.0)
        eff_wing_arm = float(st["wing_fuel_arm_m"]) + wing_sweep_shift_m * (u * (u - 1.0))
        return (
            wf * (eff_wing_arm - ref)
            + cf * (float(st["center_fuel_arm_m"]) - ref)
            + tf * (trim_tank_arm_m - ref)
        ) / k_val

    tow_idx = zfw_idx + fuel_idx(takeoff_fuel_kg, 0.0)
    rem_fuel = max(0.0, takeoff_fuel_kg - trip_fuel_kg)
    lw_idx = zfw_idx + fuel_idx(rem_fuel, 0.0)  # Trim tank always emptied forward prior to landing

    poly = wb["envelope_polygon"]

    def _safe_trim_transfer(w_cur: float, f_rem: float, base_idx_no_trim: float, target_mac: float = 28.5) -> float:
        """Compute safe aft trim-tank mass (kg) to shift cruise CG aft toward target_mac without leaving envelope."""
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

    # In-flight CG trajectory sampling: TOC (12%), 25%, MID (50%), 75%, TOD (90%)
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

    tow_mac = _idx_to_mac(tow_idx, tow, wb)
    lw_mac = _idx_to_mac(lw_idx, lw, wb)

    zfw_poly = wb.get("zfw_envelope") or poly
    tow_poly = wb.get("tow_envelope") or poly
    lw_poly = wb.get("lw_envelope") or poly

    # Operational Curtailment inner envelopes (+/-1.0% MAC safety buffer for cabin movement & density variance)
    curtail_margin = float(wb.get("operational_curtailment_mac", 1.0))
    zfw_curt_poly = _curtail_cg_envelope(zfw_poly, curtail_margin, curtail_margin)
    tow_curt_poly = _curtail_cg_envelope(tow_poly, curtail_margin, curtail_margin)
    lw_curt_poly = _curtail_cg_envelope(lw_poly, curtail_margin, curtail_margin)

    zfw_in = point_in_cg_envelope(manifest["zfw_mac"], zfw, zfw_poly)
    tow_in = point_in_cg_envelope(tow_mac, tow, tow_poly)
    lw_in = point_in_cg_envelope(lw_mac, lw, lw_poly)
    curtailment_ok = (
        point_in_cg_envelope(manifest["zfw_mac"], zfw, zfw_curt_poly)
        and point_in_cg_envelope(tow_mac, tow, tow_curt_poly)
        and point_in_cg_envelope(lw_mac, lw, lw_curt_poly)
    )

    zfw_ok = bool(manifest["zfw_ok"])
    tow_ok = tow <= eff["mtow_kg"]
    lw_ok = lw <= eff["mlw_kg"]
    seats_ok = bool(manifest["seats_ok"])
    hold_limits_ok = bool(manifest.get("hold_limits_ok", True))
    cg_ok = zfw_in and tow_in and lw_in and inflight_cg_ok

    underload_kg = round(min(eff["mzfw_kg"] - zfw, eff["mtow_kg"] - tow, eff["mlw_kg"] - lw))
    limiting_stage = min(
        [("MZFW", eff["mzfw_kg"] - zfw), ("MTOW", eff["mtow_kg"] - tow), ("MLW", eff["mlw_kg"] - lw)],
        key=lambda x: x[1],
    )[0]
    stab_trim_units, stab_trim_label = _compute_airframe_stab_trim(str(aircraft.get("code", "B737-800")), tow_mac)

    res = {
        "manifest_hash": manifest["manifest_hash"],
        "total_pax": manifest["total_pax"],
        "max_seats": manifest["max_seats"],
        "seats_ok": seats_ok,
        "hold_limits_ok": hold_limits_ok,
        "combined_load_ok": bool(manifest.get("combined_load_ok", True)),
        "running_load_ok": bool(manifest.get("running_load_ok", True)),
        "max_running_load_kg_m": manifest.get("max_running_load_kg_m", 0.0),
        "fwd_bending_moment_knm": manifest.get("fwd_bending_moment_knm", 0.0),
        "aft_bending_moment_knm": manifest.get("aft_bending_moment_knm", 0.0),
        "bending_moment_limit_knm": manifest.get("bending_moment_limit_knm", 0.0),
        "cargo_total_kg": manifest["cargo_total_kg"],
        "payload_kg": manifest["payload_kg"],
        "oew_kg": manifest["oew_kg"],
        "zfw_kg": manifest["zfw_kg"],
        "mzfw_kg": round(eff["mzfw_kg"]),
        "takeoff_fuel_kg": round(takeoff_fuel_kg),
        "trip_fuel_kg": round(trip_fuel_kg),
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
        "inflight_cg_trajectory": inflight_samples,
        "inflight_cg_ok": inflight_cg_ok,
        "operational_curtailment_mac": curtail_margin,
        "operational_curtailment_ok": curtailment_ok,
        "trim_tank_equipped": trim_tank_equipped,
        "trim_tank_max_transfer_kg": round(max_trim_transferred_kg),
        "trim_tank_drag_saving_pct": trim_drag_saving_pct,
        "trim_tank_schedule": trim_schedule,
        "stab_trim_units": stab_trim_units,
        "stab_trim_label": stab_trim_label,
        "three_envelope_verified": True,
        "zfw_ok": zfw_ok,
        "tow_ok": tow_ok,
        "lw_ok": lw_ok,
        "zfw_in_env": zfw_in,
        "tow_in_env": tow_in,
        "lw_in_env": lw_in,
        "cg_ok": cg_ok,
        "all_ok": zfw_ok and tow_ok and lw_ok and cg_ok and seats_ok and hold_limits_ok,
    }
    res["iata_ldm"] = export_iata_ahm517_loadsheet_ldm(aircraft=aircraft, loadsheet=res, manifest=manifest)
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
    with real compartment cargo distribution and seat-scaled crew complement.
    """
    reg = str(aircraft.get("registration", "B-2001")).replace("-", "")
    ac_code = str(aircraft.get("code", "B737-800"))
    seats = int(aircraft.get("seats", 164))
    c_cockpit = int(cockpit_crew) if cockpit_crew is not None else (3 if seats >= 250 else 2)
    c_cabin = int(cabin_crew) if cabin_crew is not None else max(4, (seats + 49) // 50)
    pax_total = int(loadsheet.get("total_pax", 0))
    cargo_total = int(loadsheet.get("cargo_total_kg", 0))
    holds = manifest.get("holds") or []
    hold_tokens = ".".join(
        f"{h.get('compartment', '1')}/{int(h.get('weight_kg', 0))}"
        for h in holds
        if int(h.get("weight_kg", 0)) > 0
    ) or f"1/{cargo_total}"
    trim_lbl = loadsheet.get("stab_trim_label") or f"{loadsheet['stab_trim_units']}U"
    lines = [
        "LDM",
        f"{flight_no}/{dep_icao}.{reg}.{ac_code}.{c_cockpit}/{c_cabin}",
        f"-{dest_icao}.{pax_total}/0/0.T{cargo_total}.{hold_tokens}",
        f"SI DOW {int(loadsheet['oew_kg'])} DOI {aircraft['weight_balance'].get('doi', 45.0)} "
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

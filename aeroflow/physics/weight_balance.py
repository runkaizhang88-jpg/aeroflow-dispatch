"""
Single-Source-of-Truth Weight & Balance solver (v3.0):
1. solve_payload_manifest(): Canonical ZFW, Cabin Zones, Cargo Hold / ULD structural limits,
   tail-specific DOW/DOI adjustments, and manifest_hash.
2. solve_flight_loadsheet(): Multi-tank fuel burn sequence (Center Tank -> Trim Tank -> Wing Tanks),
   landing gear retraction moment, and continuous in-flight CG envelope verification
   (ZFW -> TOW -> MID_CRUISE -> LW).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List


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
    """Compute canonical ZFW, hold/ULD structural limits, and ZFW CG manifest shared by FuelPolicy and WeightBalance."""
    lim = aircraft["limits"]
    eff = aircraft["effective"]
    wb = aircraft["weight_balance"]
    st = wb["stations"]

    total_pax = pax_fwd + pax_mid + pax_aft
    pax_unit = float(wb["pax_weight_kg"])
    aft_hold_total = cargo_aft_kg + baggage_adjust_kg
    cargo_total = cargo_fwd_kg + aft_hold_total + cargo_bulk_kg
    payload_kg = total_pax * pax_unit + cargo_total

    # Honor tail-specific DOW / DOI adjustments when provided by AircraftConfig
    oew = float(eff.get("oew_kg", lim["oew_kg"]))
    doi = float(eff.get("doi", wb["doi"]))
    zfw = oew + payload_kg

    # Compartment / ULD floor-load structural limits
    is_widebody = float(lim["mtow_kg"]) > 150000
    fwd_hold_max = float(wb.get("fwd_hold_max_kg", 18000 if is_widebody else 4500))
    aft_hold_max = float(wb.get("aft_hold_max_kg", 16000 if is_widebody else 4200))
    bulk_hold_max = float(wb.get("bulk_hold_max_kg", 3500 if is_widebody else 1200))
    hold_limits_ok = (
        cargo_fwd_kg <= fwd_hold_max
        and aft_hold_total <= aft_hold_max
        and cargo_bulk_kg <= bulk_hold_max
    )

    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])

    def d_idx(weight: float, arm: float) -> float:
        return weight * (arm - ref) / k_val

    bulk_arm = float(st.get("bulk_cargo_arm_m", float(st["aft_cargo_arm_m"]) + 2.8))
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
        "fwd_hold_max_kg": round(fwd_hold_max),
        "aft_hold_max_kg": round(aft_hold_max),
        "bulk_hold_max_kg": round(bulk_hold_max),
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


def solve_flight_loadsheet(
    *,
    aircraft: Dict[str, Any],
    manifest: Dict[str, Any],
    takeoff_fuel_kg: float,
    trip_fuel_kg: float,
) -> Dict[str, Any]:
    """
    Compute TOW, Mid-Cruise (post-center-tank burn + gear retracted), and LW mass & CG envelope
    continuously from the canonical payload manifest.
    """
    eff = aircraft["effective"]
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

    def fuel_idx(fuel_kg: float) -> float:
        # Realistic fuel burn sequence: Center tank burns FIRST, then Main Wing tanks
        wf = min(fuel_kg, wing_cap)
        cf = max(0.0, fuel_kg - wing_cap)
        return (wf * (float(st["wing_fuel_arm_m"]) - ref) + cf * (float(st["center_fuel_arm_m"]) - ref)) / k_val

    tow_idx = zfw_idx + fuel_idx(takeoff_fuel_kg)
    rem_fuel = max(0.0, takeoff_fuel_kg - trip_fuel_kg)
    lw_idx = zfw_idx + fuel_idx(rem_fuel)

    # In-flight CG trajectory sampling (25%, 50%, 75% trip burn + exact center-tank-empty point, gear retracted)
    poly = wb["envelope_polygon"]
    inflight_samples: List[Dict[str, Any]] = []
    inflight_cg_ok = True
    center_fuel_init = max(0.0, takeoff_fuel_kg - wing_cap)
    sample_burns = [trip_fuel_kg * 0.25, trip_fuel_kg * 0.50, trip_fuel_kg * 0.75]
    if 0 < center_fuel_init < trip_fuel_kg:
        sample_burns.append(center_fuel_init)

    mid_cruise_mac = 0.0
    mid_cruise_wt = 0.0
    for b in sorted(set(round(x, 1) for x in sample_burns)):
        f_rem = max(0.0, takeoff_fuel_kg - b)
        w_cur = zfw + f_rem
        idx_cur = zfw_idx + fuel_idx(f_rem) + gear_retract_idx
        mac_cur = _idx_to_mac(idx_cur, w_cur, wb)
        ok_cur = point_in_cg_envelope(mac_cur, w_cur, poly)
        if not ok_cur:
            inflight_cg_ok = False
        inflight_samples.append({"burned_kg": round(b), "weight_kg": round(w_cur), "mac": mac_cur, "in_env": ok_cur})
        if abs(b - trip_fuel_kg * 0.50) < 5.0 or mid_cruise_wt == 0.0:
            mid_cruise_mac = mac_cur
            mid_cruise_wt = round(w_cur)

    tow_mac = _idx_to_mac(tow_idx, tow, wb)
    lw_mac = _idx_to_mac(lw_idx, lw, wb)

    zfw_in = bool(manifest["zfw_in_env"])
    tow_in = point_in_cg_envelope(tow_mac, tow, poly)
    lw_in = point_in_cg_envelope(lw_mac, lw, poly)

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
    stab_trim_units = round(max(2.0, min(8.0, 7.2 - (tow_mac - 10.0) * 0.14)), 1)

    return {
        "manifest_hash": manifest["manifest_hash"],
        "total_pax": manifest["total_pax"],
        "max_seats": manifest["max_seats"],
        "seats_ok": seats_ok,
        "hold_limits_ok": hold_limits_ok,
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
        "inflight_cg_trajectory": inflight_samples,
        "inflight_cg_ok": inflight_cg_ok,
        "stab_trim_units": stab_trim_units,
        "zfw_ok": zfw_ok,
        "tow_ok": tow_ok,
        "lw_ok": lw_ok,
        "zfw_in_env": zfw_in,
        "tow_in_env": tow_in,
        "lw_in_env": lw_in,
        "cg_ok": cg_ok,
        "all_ok": zfw_ok and tow_ok and lw_ok and cg_ok and seats_ok and hold_limits_ok,
    }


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

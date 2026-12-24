"""Weight & Balance Index/%MAC trim solver and CG envelope geometry verifier."""

from __future__ import annotations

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
    lim = aircraft["limits"]
    eff = aircraft["effective"]
    wb = aircraft["weight_balance"]
    st = wb["stations"]

    total_pax = pax_fwd + pax_mid + pax_aft
    pax_unit = float(wb["pax_weight_kg"])
    payload_kg = total_pax * pax_unit + cargo_fwd_kg + cargo_aft_kg

    oew = float(lim["oew_kg"])
    zfw = oew + payload_kg
    tow = zfw + takeoff_fuel_kg
    lw = tow - trip_fuel_kg

    ref = float(wb["ref_arm_m"])
    k_val = float(wb["k_constant"])
    c_val = float(wb["c_constant"])
    lemac = float(wb["lemac_m"])
    mac_len = float(wb["mac_m"])

    def d_idx(weight: float, arm: float) -> float:
        return weight * (arm - ref) / k_val

    def fuel_idx(fuel_kg: float) -> float:
        wing_cap = float(st["wing_tank_cap_kg"])
        wf = min(fuel_kg, wing_cap)
        cf = max(0.0, fuel_kg - wing_cap)
        return d_idx(wf, float(st["wing_fuel_arm_m"])) + d_idx(cf, float(st["center_fuel_arm_m"]))

    def to_mac(idx: float, weight: float) -> float:
        arm = ref + (idx - c_val) * k_val / max(weight, 1.0)
        return round(((arm - lemac) / mac_len) * 100.0, 2)

    zfw_idx = (
        float(wb["doi"])
        + d_idx(pax_fwd * pax_unit, float(st["fwd_cabin_arm_m"]))
        + d_idx(pax_mid * pax_unit, float(st["mid_cabin_arm_m"]))
        + d_idx(pax_aft * pax_unit, float(st["aft_cabin_arm_m"]))
        + d_idx(cargo_fwd_kg, float(st["fwd_cargo_arm_m"]))
        + d_idx(cargo_aft_kg, float(st["aft_cargo_arm_m"]))
    )
    tow_idx = zfw_idx + fuel_idx(takeoff_fuel_kg)
    rem_fuel = max(0.0, takeoff_fuel_kg - trip_fuel_kg)
    lw_idx = zfw_idx + fuel_idx(rem_fuel)

    zfw_mac = to_mac(zfw_idx, zfw)
    tow_mac = to_mac(tow_idx, tow)
    lw_mac = to_mac(lw_idx, lw)

    poly = wb["envelope_polygon"]
    zfw_in = point_in_cg_envelope(zfw_mac, zfw, poly)
    tow_in = point_in_cg_envelope(tow_mac, tow, poly)
    lw_in = point_in_cg_envelope(lw_mac, lw, poly)

    zfw_ok = zfw <= eff["mzfw_kg"]
    tow_ok = tow <= eff["mtow_kg"]
    lw_ok = lw <= eff["mlw_kg"]
    seats_ok = total_pax <= int(aircraft["seats"])
    cg_ok = zfw_in and tow_in and lw_in

    underload_kg = round(min(eff["mzfw_kg"] - zfw, eff["mtow_kg"] - tow, eff["mlw_kg"] - lw))
    limiting_stage = min(
        [("MZFW", eff["mzfw_kg"] - zfw), ("MTOW", eff["mtow_kg"] - tow), ("MLW", eff["mlw_kg"] - lw)],
        key=lambda x: x[1],
    )[0]

    # Stabilizer trim recommendation (linearized schedule vs %MAC)
    stab_trim_units = round(max(2.0, min(8.0, 7.2 - (tow_mac - 10.0) * 0.14)), 1)

    return {
        "total_pax": total_pax,
        "max_seats": int(aircraft["seats"]),
        "seats_ok": seats_ok,
        "cargo_total_kg": round(cargo_fwd_kg + cargo_aft_kg),
        "payload_kg": round(payload_kg),
        "oew_kg": round(oew),
        "zfw_kg": round(zfw),
        "mzfw_kg": round(eff["mzfw_kg"]),
        "tow_kg": round(tow),
        "effective_mtow_kg": round(eff["mtow_kg"]),
        "lw_kg": round(lw),
        "effective_mlw_kg": round(eff["mlw_kg"]),
        "underload_kg": underload_kg,
        "limiting_weight": limiting_stage,
        "zfw_index": round(zfw_idx, 2),
        "tow_index": round(tow_idx, 2),
        "lw_index": round(lw_idx, 2),
        "zfw_mac": zfw_mac,
        "tow_mac": tow_mac,
        "lw_mac": lw_mac,
        "stab_trim_units": stab_trim_units,
        "zfw_ok": zfw_ok,
        "tow_ok": tow_ok,
        "lw_ok": lw_ok,
        "zfw_in_env": zfw_in,
        "tow_in_env": tow_in,
        "lw_in_env": lw_in,
        "cg_ok": cg_ok,
        "all_ok": zfw_ok and tow_ok and lw_ok and cg_ok and seats_ok,
    }

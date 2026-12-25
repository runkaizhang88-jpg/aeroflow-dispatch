"""
ATS Airway Graph 4D Minimum-Cost Track (MCT) Router, Automatic 4D SIGMET/Airspace Avoidance,
WMM-2025 True/Magnetic Track Conversion, and Wind-Adjusted ETP + 3-Scenario ETOPS CFS /
Dynamic Energy OEI Drift-Down / High-Altitude Oxygen Verification.
"""

from __future__ import annotations

import heapq
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from aeroflow.adapters.base import parse_iso_utc
from aeroflow.physics.airspace import (
    estimate_segment_overflight_fee_usd,
    is_cdr_active,
    magnetic_variation_deg,
    true_to_magnetic_deg,
)
from aeroflow.physics.geodesy import build_route_fixes, haversine_nm, initial_bearing_deg


# ---------------- 2D/4D Polygon & Segment Intersection Geometry ----------------


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_seg(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
    return min(ax, bx) - 1e-9 <= px <= max(ax, bx) + 1e-9 and min(ay, by) - 1e-9 <= py <= max(ay, by) + 1e-9


def _segments_intersect(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0):
        return True
    if abs(o1) < 1e-9 and _on_seg(ax, ay, bx, by, cx, cy):
        return True
    if abs(o2) < 1e-9 and _on_seg(ax, ay, bx, by, dx, dy):
        return True
    if abs(o3) < 1e-9 and _on_seg(cx, cy, dx, dy, ax, ay):
        return True
    if abs(o4) < 1e-9 and _on_seg(cx, cy, dx, dy, bx, by):
        return True
    return False


def point_in_polygon(lat: float, lon: float, polygon: List[Dict[str, float]]) -> bool:
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = float(polygon[i]["lat"]), float(polygon[i]["lon"])
        yj, xj = float(polygon[j]["lat"]), float(polygon[j]["lon"])
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def segment_intersects_polygon(
    lat1: float, lon1: float, lat2: float, lon2: float, polygon: List[Dict[str, float]]
) -> bool:
    if len(polygon) < 3:
        return False
    # Antimeridian-safe unwrapping into [0, 360) when segment crosses 180 deg meridian
    if abs(lon2 - lon1) > 180.0:
        lon1 = lon1 % 360.0
        lon2 = lon2 % 360.0
        polygon = [{"lat": float(p["lat"]), "lon": float(p["lon"]) % 360.0} for p in polygon]
    if point_in_polygon(lat1, lon1, polygon) or point_in_polygon(lat2, lon2, polygon):
        return True
    mid_lat, mid_lon = (lat1 + lat2) / 2.0, (lon1 + lon2) / 2.0
    if point_in_polygon(mid_lat, mid_lon, polygon):
        return True
    n = len(polygon)
    for i in range(n):
        a = polygon[i]
        b = polygon[(i + 1) % n]
        if _segments_intersect(
            lon1, lat1, lon2, lat2,
            float(a["lon"]), float(a["lat"]), float(b["lon"]), float(b["lat"]),
        ):
            return True
    return False


def _segment_hits_4d_hazard(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    leg_fl: int,
    leg_eta_utc: Optional[datetime],
    restricted_zones: List[Dict[str, Any]],
    active_sigmets: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """True 4D check: 2D polygon intersection + vertical band + valid UTC time window."""
    r_hits: List[Dict[str, Any]] = []
    s_hits: List[Dict[str, Any]] = []
    cruise_ft = leg_fl * 100

    for zone in restricted_zones:
        if not (int(zone.get("min_fl", 0)) <= leg_fl <= int(zone.get("max_fl", 999))):
            continue
        hrs = zone.get("active_utc_hours")
        if leg_eta_utc is not None and isinstance(hrs, list) and len(hrs) == 2:
            if not (int(hrs[0]) <= leg_eta_utc.hour < int(hrs[1])):
                continue
        if segment_intersects_polygon(lat1, lon1, lat2, lon2, zone.get("polygon", [])):
            r_hits.append(zone)

    for sig in active_sigmets:
        base_ft = int(sig.get("base_ft", 0))
        top_ft = int(sig.get("top_ft", 45000))
        if not (base_ft <= cruise_ft <= top_ft):
            continue
        if leg_eta_utc is not None:
            vf = parse_iso_utc(sig.get("valid_from_utc"))
            vt = parse_iso_utc(sig.get("valid_to_utc"))
            if vf and leg_eta_utc < vf:
                continue
            if vt and leg_eta_utc > vt:
                continue
        if segment_intersects_polygon(lat1, lon1, lat2, lon2, sig.get("polygon", [])):
            s_hits.append(sig)

    return r_hits, s_hits


# ---------------- 4D Minimum-Cost Track (MCT) & Auto-Avoidance Router ----------------


def _dijkstra_mct(
    dep_icao: str,
    dest_icao: str,
    waypoints: Dict[str, Dict[str, Any]],
    airways: List[Dict[str, Any]],
    *,
    cruise_fl: int,
    cruise_tas_kt: float,
    cost_index: float,
    mtow_kg: float,
    reference_utc: Optional[datetime],
    wind_by_ident: Optional[Dict[str, float]] = None,
    avoid_edges: Optional[Set[Tuple[str, str]]] = None,
) -> Optional[List[Tuple[str, str, Dict[str, Any]]]]:
    """
    4D Minimum-Cost Track Dijkstra router minimizing:
      Edge Cost ($) = Fuel Burn Cost ($0.85/kg) + Time Cost (CI) + FIR Overflight Fee ($)
    Respects airway FL bounds, CDR active windows, and optional 4D hazard-avoided edges.
    """
    avoid = avoid_edges or set()
    wind_map = wind_by_ident or {}
    ref_dt = reference_utc or datetime.now(timezone.utc)

    adj: Dict[str, List[Tuple[str, float, Dict[str, Any]]]] = {}
    for seg in airways:
        u, v = seg["from"], seg["to"]
        if u not in waypoints or v not in waypoints:
            continue
        if not is_cdr_active(seg.get("cdr"), ref_dt):
            continue
        if not (int(seg.get("min_fl", 0)) <= cruise_fl <= int(seg.get("max_fl", 600))):
            # Allow climb/descent terminal segments even if cruise_fl slightly above terminal max
            if u != dep_icao and v != dest_icao and v != dep_icao and u != dest_icao:
                continue

        d_nm = haversine_nm(waypoints[u]["lat"], waypoints[u]["lon"], waypoints[v]["lat"], waypoints[v]["lon"])
        fir = seg.get("fir") or waypoints[v].get("fir") or "DEFAULT"
        fee_usd = estimate_segment_overflight_fee_usd(fir, d_nm, mtow_kg)

        for a, b in ((u, v), (v, u)):
            w_comp = wind_map.get(b, wind_map.get(a, 0.0))
            gs_kt = max(240.0, cruise_tas_kt + w_comp)
            leg_hr = d_nm / gs_kt
            # Economic cost objective: burn cost proxy + CI time cost + FIR overflight fee
            fuel_cost_usd = leg_hr * (2400.0 * (mtow_kg / 79000.0)) * 0.85
            time_cost_usd = leg_hr * 60.0 * max(cost_index, 1.0) * 0.45
            penalty = 1e6 if (a, b) in avoid else 0.0
            cost = fuel_cost_usd + time_cost_usd + fee_usd + penalty
            adj.setdefault(a, []).append((b, cost, {**seg, "dist_nm": d_nm, "fir": fir, "fee_usd": fee_usd}))

    if dep_icao not in adj or dest_icao not in waypoints:
        return None

    pq: List[Tuple[float, str, List[Tuple[str, str, Dict[str, Any]]]]] = [(0.0, dep_icao, [])]
    best_cost: Dict[str, float] = {dep_icao: 0.0}
    while pq:
        cost, curr, path = heapq.heappop(pq)
        if curr == dest_icao:
            return path
        if cost > best_cost.get(curr, float("inf")):
            continue
        for nxt, edge_cost, meta in adj.get(curr, []):
            nc = cost + edge_cost
            if nc < best_cost.get(nxt, float("inf")):
                best_cost[nxt] = nc
                heapq.heappush(pq, (nc, nxt, path + [(curr, nxt, meta)]))
    return None


def build_ats_route(
    dep: Dict[str, Any],
    dest: Dict[str, Any],
    navdata: Dict[str, Any],
    climb_frac: float = 0.16,
    descent_frac: float = 0.18,
    *,
    cruise_fl: int = 350,
    cruise_tas_kt: float = 450.0,
    cost_index: float = 35.0,
    mtow_kg: float = 79015.0,
    reference_utc: Optional[datetime] = None,
    wind_by_ident: Optional[Dict[str, float]] = None,
    active_sigmets: Optional[List[Dict[str, Any]]] = None,
    auto_avoid_hazards: bool = True,
) -> Dict[str, Any]:
    """
    Build a 4D Minimum-Cost Track (MCT) ATS airway route with automatic 4D SIGMET/restricted
    airspace avoidance, ARINC 424 path terminators, WMM-2025 magnetic variation, and FIR fees.
    """
    waypoints = navdata.get("waypoints", {})
    airways = navdata.get("airways", [])
    restricted_zones = navdata.get("restricted_airspace", [])
    sigmets = active_sigmets or []
    sids = navdata.get("sids", {})
    stars = navdata.get("stars", {})

    dep_icao = dep["icao"]
    dest_icao = dest["icao"]
    sid_info = sids.get(dep_icao)
    star_info = stars.get(dest_icao)
    ref_dt = reference_utc or datetime.now(timezone.utc)

    path = _dijkstra_mct(
        dep_icao, dest_icao, waypoints, airways,
        cruise_fl=cruise_fl, cruise_tas_kt=cruise_tas_kt, cost_index=cost_index,
        mtow_kg=mtow_kg, reference_utc=ref_dt, wind_by_ident=wind_by_ident,
    )

    avoidance_applied = False
    avoided_hazards: List[str] = []

    # If 4D hazards intersect the primary MCT path and auto_avoid_hazards is active, attempt clean lateral reroute
    if path and auto_avoid_hazards and (sigmets or restricted_zones):
        bad_edges: Set[Tuple[str, str]] = set()
        cum_min = 0.0
        for u, v, meta in path:
            wu, wv = waypoints[u], waypoints[v]
            cum_min += (meta["dist_nm"] / max(cruise_tas_kt, 300.0)) * 60.0
            eta_dt = ref_dt + timedelta(minutes=cum_min)
            rh, sh = _segment_hits_4d_hazard(
                wu["lat"], wu["lon"], wv["lat"], wv["lon"],
                cruise_fl, eta_dt, restricted_zones, sigmets,
            )
            if rh or sh:
                bad_edges.add((u, v))
                bad_edges.add((v, u))
                for z in rh:
                    avoided_hazards.append(f"R:{z['id']}")
                for s in sh:
                    avoided_hazards.append(f"SIG:{s.get('hazard', 'HAZ')}")

        if bad_edges:
            alt_path = _dijkstra_mct(
                dep_icao, dest_icao, waypoints, airways,
                cruise_fl=cruise_fl, cruise_tas_kt=cruise_tas_kt, cost_index=cost_index,
                mtow_kg=mtow_kg, reference_utc=ref_dt, wind_by_ident=wind_by_ident,
                avoid_edges=bad_edges,
            )
            if alt_path:
                # Verify alt_path genuinely avoided the hazard edges (didn't just pay the 1e6 penalty)
                alt_edges = {(u, v) for u, v, _ in alt_path}
                if not (alt_edges & bad_edges):
                    path = alt_path
                    avoidance_applied = True

    if path:
        idents = [dep_icao] + [v for _, v, _ in path]
        seg_dists = [0.0] + [meta["dist_nm"] for _, _, meta in path]
        total_nm = sum(seg_dists)
        total_overflight_usd = round(sum(meta["fee_usd"] for _, _, meta in path), 2)
        firs_crossed: List[str] = []
        for _, _, meta in path:
            if meta["fir"] not in firs_crossed:
                firs_crossed.append(meta["fir"])

        fixes: List[Dict[str, Any]] = []
        cum = 0.0
        airway_chain: List[str] = []
        max_mora_ft = 0
        required_pbn = "RNAV5"
        pbn_rank = {"RNAV5": 1, "RNAV1": 2, "RNP1": 3, "RNP4": 4}

        for idx, ident in enumerate(idents):
            pt = waypoints[ident]
            cum += seg_dists[idx]
            frac = cum / max(total_nm, 1.0)
            mora = int(pt.get("mora_ft", 8000))
            max_mora_ft = max(max_mora_ft, mora)
            mag_var = magnetic_variation_deg(pt["lat"], pt["lon"], year=ref_dt.year + ref_dt.timetuple().tm_yday / 365.0)

            if idx == 0:
                phase = "DEP"
                awy_lbl = sid_info["name"].split()[0] if sid_info else "SID"
                pt_term = "IF"
            elif idx == len(idents) - 1:
                phase = "DEST"
                awy_lbl = star_info["name"] if star_info else "STAR"
                pt_term = path[idx - 1][2].get("path_terminator", "TF")
            else:
                awy_meta = path[idx - 1][2]
                awy_lbl = awy_meta["airway"]
                pt_term = awy_meta.get("path_terminator", "TF")
                if not airway_chain or airway_chain[-1] != awy_lbl:
                    airway_chain.append(awy_lbl)
                seg_pbn = awy_meta.get("pbn", "RNAV5")
                if pbn_rank.get(seg_pbn, 1) > pbn_rank.get(required_pbn, 1):
                    required_pbn = seg_pbn
                if idx == 1:
                    phase = "CLB"
                elif idx == len(idents) - 2:
                    phase = "DES"
                else:
                    phase = "CRZ"

            fixes.append(
                {
                    "ident": ident,
                    "phase": phase,
                    "airway": awy_lbl,
                    "path_terminator": pt_term,
                    "fir": pt.get("fir", "DEFAULT"),
                    "frac": round(frac, 4),
                    "leg_nm": round(seg_dists[idx], 1),
                    "lat": pt["lat"],
                    "lon": pt["lon"],
                    "mag_var_deg": mag_var,
                    "mora_ft": mora,
                    "nav_type": pt.get("type", "FIX"),
                }
            )

        return {
            "routing_mode": "ATS_4D_MCT_REROUTED" if avoidance_applied else "ATS_AIRWAY_GRAPH",
            "airway_string": " ".join(airway_chain) or "DCT",
            "sid": sid_info,
            "star": star_info,
            "required_pbn": required_pbn,
            "max_mora_ft": max_mora_ft,
            "ats_dist_nm": round(total_nm, 1),
            "overflight_fee_usd": total_overflight_usd,
            "firs_crossed": firs_crossed,
            "avoidance_applied": avoidance_applied,
            "avoided_hazards": sorted(set(avoided_hazards)),
            "fixes": fixes,
        }

    # Fallback: great-circle slerp fixes when no published corridor exists
    raw_fixes = build_route_fixes(dep, dest, climb_frac, descent_frac)
    gc_nm = haversine_nm(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
    fixes = []
    for i, f in enumerate(raw_fixes):
        prev_frac = raw_fixes[i - 1]["frac"] if i > 0 else 0.0
        mag_var = magnetic_variation_deg(f["lat"], f["lon"], year=ref_dt.year)
        fixes.append(
            {
                **f,
                "airway": "SID" if i == 0 else ("STAR" if i == len(raw_fixes) - 1 else "DCT"),
                "path_terminator": "IF" if i == 0 else "TF",
                "fir": "DEFAULT",
                "leg_nm": round(gc_nm * (f["frac"] - prev_frac), 1),
                "mag_var_deg": mag_var,
                "mora_ft": 10000,
                "nav_type": "SYNTH",
            }
        )
    return {
        "routing_mode": "GREAT_CIRCLE_FALLBACK",
        "airway_string": "DCT",
        "sid": sid_info,
        "star": star_info,
        "required_pbn": "RNAV5",
        "max_mora_ft": 10000,
        "ats_dist_nm": round(gc_nm, 1),
        "overflight_fee_usd": estimate_segment_overflight_fee_usd("DEFAULT", gc_nm, mtow_kg),
        "firs_crossed": ["DEFAULT"],
        "avoidance_applied": False,
        "avoided_hazards": [],
        "fixes": fixes,
    }


def check_airspace_and_sigmets(
    fixes: List[Dict[str, Any]],
    cruise_fl: int,
    restricted_zones: List[Dict[str, Any]],
    active_sigmets: List[Dict[str, Any]],
    *,
    reference_utc: Optional[datetime] = None,
    navlog: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Full 4D intersection check (lat/lon + segment FL altitude band + fix ETA UTC validity window)."""
    restricted_hits: List[Dict[str, Any]] = []
    sigmet_hits: List[Dict[str, Any]] = []
    nav_by_fix = {lg["fix"]: lg for lg in (navlog or [])}

    for i in range(1, len(fixes)):
        a, b = fixes[i - 1], fixes[i]
        seg_label = f"{a['ident']}-{b['ident']}"
        lg = nav_by_fix.get(b["ident"])
        leg_fl = int(lg["fl"]) if lg and lg.get("phase") not in ("DEP", "DEST") else cruise_fl
        eta_dt = (
            reference_utc + timedelta(minutes=int(lg.get("cum_min", 0)))
            if (reference_utc is not None and lg is not None)
            else reference_utc
        )

        rh, sh = _segment_hits_4d_hazard(
            a["lat"], a["lon"], b["lat"], b["lon"],
            leg_fl, eta_dt, restricted_zones, active_sigmets,
        )
        for zone in rh:
            if not any(h["id"] == zone["id"] for h in restricted_hits):
                restricted_hits.append(
                    {
                        "id": zone["id"],
                        "name": zone.get("name", zone["id"]),
                        "segment": seg_label,
                        "band": f"FL{zone.get('min_fl', 0)}-FL{zone.get('max_fl', 999)}",
                    }
                )
        for sig in sh:
            if not any(h["id"] == sig["id"] for h in sigmet_hits):
                sigmet_hits.append(
                    {
                        "id": sig["id"],
                        "fir": sig.get("fir_id", ""),
                        "hazard": sig.get("hazard", "HAZARD"),
                        "segment": seg_label,
                        "band_ft": f"{int(sig.get('base_ft', 0))}-{int(sig.get('top_ft', 45000))}ft",
                        "raw": sig.get("raw", "")[:140],
                    }
                )

    return {
        "restricted_hits": restricted_hits,
        "sigmet_hits": sigmet_hits,
        "airspace_clear": len(restricted_hits) == 0,
        "sigmet_clear": len(sigmet_hits) == 0,
    }


# ---------------- Antimeridian-Safe ETP, Dynamic Energy OEI Drift-Down, 3-Scenario ETOPS CFS & High-Alt Oxygen ----------------


def _interp_latlon(lat0: float, lon0: float, lat1: float, lon1: float, t: float) -> Tuple[float, float]:
    """Shortest-arc latitude/longitude interpolation safe across the 180-degree antimeridian."""
    lat = lat0 + (lat1 - lat0) * t
    dlon = ((lon1 - lon0 + 540.0) % 360.0) - 180.0
    lon = ((lon0 + dlon * t + 540.0) % 360.0) - 180.0
    return lat, lon


def compute_etp_and_driftdown(
    fixes: List[Dict[str, Any]],
    total_dist_nm: float,
    avg_wind_comp_kt: float,
    isa_dev_c: float,
    aircraft: Dict[str, Any],
    max_mora_ft: int,
    etops_rule_min: int = 0,
    adequate_airports: Optional[Dict[str, Dict[str, Any]]] = None,
    icing_expected: bool = False,
) -> Dict[str, Any]:
    """
    Compute:
    1. Antimeridian-safe wind-adjusted Equal Time Point (ETP) across adequate enroute diversion pairs.
    2. CCAR-121.191/193 dynamic energy OEI drift-down profile (gross-to-net gradient margin, icing drag, MORA + 2000 ft).
    3. Full 3-Scenario ETOPS Critical Fuel Scenario (CFS):
       - Scenario A: OEI drift-down + anti-ice + 15m hold @ 1500ft + missed approach
       - Scenario B: All-Engine Cabin Depressurization to FL100 + anti-ice + 15m hold + missed approach
       - Scenario C: OEI + Cabin Depressurization to FL100 (most severe combined penalty)
    4. High-Altitude Oxygen Escape verification (terrain MORA > 14,000 ft -> verify descent to FL100 within pax O2 endurance).
    """
    lim = aircraft["limits"]
    perf = aircraft["performance"]
    oei_tas = float(lim.get("oei_tas_kt", 340.0))
    gs_back = max(210.0, oei_tas - avg_wind_comp_kt * 0.75)
    gs_fwd = max(210.0, oei_tas + avg_wind_comp_kt * 0.75)

    dep_icao = fixes[0]["ident"]
    dest_icao = fixes[-1]["ident"]
    etp_pair = f"{dep_icao} / {dest_icao}"
    etp_dist_from_dep_nm = total_dist_nm * gs_back / (gs_back + gs_fwd)
    etp_divert_dist_nm = etp_dist_from_dep_nm

    if total_dist_nm > 400 and adequate_airports:
        enr_apts = [
            a for a in adequate_airports.values()
            if int(a.get("longest_rwy_m", 0)) >= int(lim.get("min_runway_m", 2200))
        ]
        if enr_apts:
            worst_nearest_nm = 0.0
            worst_frac = 0.5
            worst_pair = etp_pair
            for k in range(1, 36):
                frac = k / 36.0
                lat, lon = fixes[0]["lat"], fixes[0]["lon"]
                for i in range(1, len(fixes)):
                    if fixes[i]["frac"] >= frac:
                        f0, f1 = fixes[i - 1], fixes[i]
                        t = max(0.0, min(1.0, (frac - f0["frac"]) / max(f1["frac"] - f0["frac"], 1e-6)))
                        lat, lon = _interp_latlon(f0["lat"], f0["lon"], f1["lat"], f1["lon"], t)
                        break
                dists = sorted((haversine_nm(lat, lon, a["lat"], a["lon"]), a["icao"]) for a in enr_apts)
                if dists[0][0] > worst_nearest_nm:
                    worst_nearest_nm = dists[0][0]
                    worst_frac = frac
                    p2 = dists[1][1] if len(dists) > 1 else dest_icao
                    worst_pair = f"{dists[0][1]} / {p2}"
            if worst_nearest_nm < etp_divert_dist_nm:
                etp_divert_dist_nm = worst_nearest_nm
                etp_dist_from_dep_nm = total_dist_nm * worst_frac
                etp_pair = worst_pair

    etp_frac = max(0.0, min(1.0, etp_dist_from_dep_nm / max(total_dist_nm, 1.0)))
    etp_divert_min = round((etp_divert_dist_nm / gs_back) * 60.0)

    etp_lat, etp_lon = fixes[0]["lat"], fixes[0]["lon"]
    for i in range(1, len(fixes)):
        if fixes[i]["frac"] >= etp_frac:
            f0, f1 = fixes[i - 1], fixes[i]
            span = max(f1["frac"] - f0["frac"], 1e-6)
            t = max(0.0, min(1.0, (etp_frac - f0["frac"]) / span))
            lat_i, lon_i = _interp_latlon(f0["lat"], f0["lon"], f1["lat"], f1["lon"], t)
            etp_lat = round(lat_i, 4)
            etp_lon = round(lon_i, 4)
            break

    # Dynamic energy OEI drift-down net ceiling (CCAR-121.191: gross gradient minus 1.1% net margin + icing drag)
    base_oei_ceil = float(lim.get("oei_ceiling_ft", 22000.0))
    isa_penalty_ft = max(0.0, isa_dev_c) * 220.0
    mel_burn = float(aircraft.get("effective", {}).get("cruise_burn_multiplier", 1.0))
    drag_penalty_ft = max(0.0, (mel_burn - 1.0) * 18000.0)
    icing_penalty_ft = 1200.0 if icing_expected else 0.0
    net_gradient_margin_ft = 800.0  # CCAR-121.191 gross-to-net 1.1% equivalent altitude margin
    oei_driftdown_ceil_ft = max(
        11000,
        round(base_oei_ceil - isa_penalty_ft - drag_penalty_ft - icing_penalty_ft - net_gradient_margin_ft),
    )
    required_clearance_ft = max_mora_ft + 2000
    driftdown_terrain_ok = oei_driftdown_ceil_ft >= required_clearance_ft

    # 3-Scenario ETOPS Critical Fuel Scenario (CFS) + 15-min hold @ 1500ft + missed approach + anti-ice (+4%)
    base_burn = float(perf["cruise_fuel_burn_kg_hr"])
    hold_15m_kg = float(perf["holding_fuel_kg_hr"]) * 0.25
    missed_app_kg = round(base_burn * 0.12)
    anti_ice_mult = 1.06 if icing_expected else 1.03  # ETOPS always protects ice accretion margin
    divert_hr_oei = etp_divert_min / 60.0
    divert_hr_fl100 = (etp_divert_dist_nm / max(240.0, 315.0 - avg_wind_comp_kt * 0.45))  # lower TAS @ FL100

    # Scenario A: OEI Drift-Down cruise (~1.14x burn at OEI ceiling)
    cfs_a_kg = round(base_burn * 1.14 * anti_ice_mult * divert_hr_oei + hold_15m_kg + missed_app_kg)
    # Scenario B: All-Engine Depressurization at FL100 (~1.26x specific fuel burn due to dense air)
    cfs_b_kg = round(base_burn * 1.26 * anti_ice_mult * divert_hr_fl100 + hold_15m_kg + missed_app_kg)
    # Scenario C: OEI + Depressurization at FL100 (~1.34x burn + APU/anti-ice)
    cfs_c_kg = round(base_burn * 1.34 * anti_ice_mult * divert_hr_fl100 + hold_15m_kg + missed_app_kg)

    cfs_scenarios = {
        "OEI_DRIFTDOWN_KG": cfs_a_kg,
        "ALL_ENG_DEPRESS_FL100_KG": cfs_b_kg,
        "OEI_DEPRESS_FL100_KG": cfs_c_kg,
    }
    governing_cfs_scenario, cfs_divert_kg = max(cfs_scenarios.items(), key=lambda kv: kv[1])

    # High-Altitude Oxygen Escape Check (High-plateau routes with MORA > 14,000 ft)
    pax_o2_endurance_min = int(lim.get("pax_oxygen_min", 22))
    high_terrain_fixes = [f for f in fixes if int(f.get("mora_ft", 8000)) > 14000]
    high_terrain_nm = sum(float(f.get("leg_nm", 0.0)) for f in high_terrain_fixes)
    est_oxygen_exposure_min = round((high_terrain_nm / max(300.0, oei_tas)) * 60.0) if high_terrain_fixes else 0
    oxygen_escape_ok = est_oxygen_exposure_min <= pax_o2_endurance_min

    etops_required = etops_rule_min > 0 or (total_dist_nm > 1500 and etp_divert_min > 60)
    etops_within_rule = True
    if etops_rule_min > 0:
        etops_within_rule = etp_divert_min <= etops_rule_min

    return {
        "etp_pair": etp_pair,
        "etp_dist_from_dep_nm": round(etp_dist_from_dep_nm, 1),
        "etp_divert_dist_nm": round(etp_divert_dist_nm, 1),
        "etp_frac": round(etp_frac, 3),
        "etp_lat": etp_lat,
        "etp_lon": etp_lon,
        "oei_tas_kt": round(oei_tas),
        "oei_gs_back_kt": round(gs_back),
        "oei_gs_fwd_kt": round(gs_fwd),
        "etp_divert_min": etp_divert_min,
        "oei_driftdown_ceiling_ft": oei_driftdown_ceil_ft,
        "max_enroute_mora_ft": max_mora_ft,
        "required_clearance_ft": required_clearance_ft,
        "driftdown_terrain_ok": driftdown_terrain_ok,
        "etops_rule_min": etops_rule_min,
        "etops_required": etops_required,
        "etops_within_rule": etops_within_rule,
        "cfs_fuel_required_kg": cfs_divert_kg,
        "cfs_governing_scenario": governing_cfs_scenario,
        "cfs_scenarios": cfs_scenarios,
        "pax_oxygen_min": pax_o2_endurance_min,
        "oxygen_exposure_min": est_oxygen_exposure_min,
        "oxygen_escape_ok": oxygen_escape_ok,
        "high_altitude_o2_ok": oxygen_escape_ok,
    }

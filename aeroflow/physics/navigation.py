"""
ATS Airway Graph Routing (Dijkstra), Airspace / Live SIGMET Polygon Intersection,
Equal Time Point (ETP / ETOPS), and Single-Engine (OEI) Drift-Down Solver.
"""

from __future__ import annotations

import heapq
import math
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.physics.geodesy import build_route_fixes, haversine_nm, initial_bearing_deg


# ---------------- 2D Geometry: Polygon & Segment Intersection ----------------


def point_in_polygon(lat: float, lon: float, polygon: List[Dict[str, float]]) -> bool:
    """Ray-casting point-in-polygon check in (lon, lat) space."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]["lon"], polygon[i]["lat"]
        xj, yj = polygon[j]["lon"], polygon[j]["lat"]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-9) + xi):
            inside = not inside
        j = i
    return inside


def _ccw(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> bool:
    return (cy - ay) * (bx - ax) > (by - ay) * (cx - ax)


def _segments_intersect(a1: Tuple[float, float], a2: Tuple[float, float], b1: Tuple[float, float], b2: Tuple[float, float]) -> bool:
    return (_ccw(a1[0], a1[1], b1[0], b1[1], b2[0], b2[1]) != _ccw(a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])) and (
        _ccw(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1]) != _ccw(a1[0], a1[1], a2[0], a2[1], b2[0], b2[1])
    )


def segment_intersects_polygon(
    lat1: float, lon1: float, lat2: float, lon2: float, polygon: List[Dict[str, float]]
) -> bool:
    if len(polygon) < 3:
        return False
    if point_in_polygon(lat1, lon1, polygon) or point_in_polygon(lat2, lon2, polygon):
        return True
    # Sample midpoint too for long segments
    if point_in_polygon((lat1 + lat2) * 0.5, (lon1 + lon2) * 0.5, polygon):
        return True
    a1, a2 = (lon1, lat1), (lon2, lat2)
    n = len(polygon)
    for i in range(n):
        p1 = (polygon[i]["lon"], polygon[i]["lat"])
        p2 = (polygon[(i + 1) % n]["lon"], polygon[(i + 1) % n]["lat"])
        if _segments_intersect(a1, a2, p1, p2):
            return True
    return False


# ---------------- ATS Airway Graph Pathfinder ----------------


def build_ats_route(
    dep: Dict[str, Any],
    dest: Dict[str, Any],
    navdata: Dict[str, Any],
    climb_frac: float = 0.2,
    descent_frac: float = 0.2,
) -> Dict[str, Any]:
    """
    Find shortest published ATS airway sequence between dep and dest via Dijkstra.
    Falls back cleanly to great-circle interpolated fixes when no ATS corridor connects the pair.
    """
    waypoints = navdata.get("waypoints", {})
    airways = navdata.get("airways", [])
    dep_id = dep["icao"].upper()
    dest_id = dest["icao"].upper()

    adj: Dict[str, List[Tuple[str, float, str, str]]] = {}
    for seg in airways:
        u, v = seg["from"].upper(), seg["to"].upper()
        if u not in waypoints or v not in waypoints:
            continue
        d = haversine_nm(waypoints[u]["lat"], waypoints[u]["lon"], waypoints[v]["lat"], waypoints[v]["lon"])
        awy = seg["airway"]
        pbn = seg.get("pbn", "RNAV5")
        adj.setdefault(u, []).append((v, d, awy, pbn))
        adj.setdefault(v, []).append((u, d, awy, pbn))

    # Dijkstra shortest path on published ATS graph
    path_nodes: Optional[List[Tuple[str, str, str]]] = None  # (ident, incoming_airway, pbn)
    if dep_id in adj and dest_id in adj:
        pq: List[Tuple[float, str]] = [(0.0, dep_id)]
        dist: Dict[str, float] = {dep_id: 0.0}
        prev: Dict[str, Tuple[str, str, str]] = {}
        while pq:
            cur_d, u = heapq.heappop(pq)
            if cur_d > dist.get(u, float("inf")):
                continue
            if u == dest_id:
                break
            for v, w, awy, pbn in adj.get(u, []):
                nd = cur_d + w
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = (u, awy, pbn)
                    heapq.heappush(pq, (nd, v))

        if dest_id in prev:
            rev: List[Tuple[str, str, str]] = []
            curr = dest_id
            while curr != dep_id:
                p_u, awy, pbn = prev[curr]
                rev.append((curr, awy, pbn))
                curr = p_u
            rev.append((dep_id, "SID", "RNAV1"))
            rev.reverse()
            path_nodes = rev

    sid_info = (navdata.get("sids") or {}).get(dep_id)
    star_info = (navdata.get("stars") or {}).get(dest_id)

    if path_nodes and len(path_nodes) >= 3:
        # Compute cumulative ATS airway distance
        total_nm = 0.0
        seg_dists: List[float] = [0.0]
        for i in range(1, len(path_nodes)):
            u_pt = waypoints[path_nodes[i - 1][0]]
            v_pt = waypoints[path_nodes[i][0]]
            d = haversine_nm(u_pt["lat"], u_pt["lon"], v_pt["lat"], v_pt["lon"])
            total_nm += d
            seg_dists.append(d)

        fixes: List[Dict[str, Any]] = []
        cum = 0.0
        airway_chain: List[str] = []
        required_pbn = "RNAV5"
        pbn_rank = {"RNAV5": 1, "RNAV1": 2, "RNP4": 3, "RNP1": 4}
        max_mora_ft = 0

        for idx, (ident, awy, pbn) in enumerate(path_nodes):
            pt = waypoints[ident]
            cum += seg_dists[idx]
            frac = cum / max(total_nm, 1.0)
            mora = int(pt.get("mora_ft", 8000))
            max_mora_ft = max(max_mora_ft, mora)
            if pbn_rank.get(pbn, 1) > pbn_rank.get(required_pbn, 1):
                required_pbn = pbn
            if idx == 0:
                phase = "DEP"
                awy_lbl = sid_info["name"].split("/")[0].strip() if sid_info else "SID"
            elif idx == len(path_nodes) - 1:
                phase = "DEST"
                awy_lbl = star_info["name"] if star_info else "STAR"
            elif idx == 1:
                phase = "CLB"
                awy_lbl = awy
            elif idx == len(path_nodes) - 2:
                phase = "DES"
                awy_lbl = awy
            else:
                phase = "CRZ"
                awy_lbl = awy
            if awy not in ("SID", "STAR") and (not airway_chain or airway_chain[-1] != awy):
                airway_chain.append(awy)

            fixes.append(
                {
                    "ident": ident,
                    "phase": phase,
                    "airway": awy_lbl,
                    "frac": round(frac, 4),
                    "leg_nm": round(seg_dists[idx], 1),
                    "lat": pt["lat"],
                    "lon": pt["lon"],
                    "mora_ft": mora,
                    "nav_type": pt.get("type", "FIX"),
                }
            )

        return {
            "routing_mode": "ATS_AIRWAY_GRAPH",
            "airway_string": " ".join(airway_chain) or "DCT",
            "sid": sid_info,
            "star": star_info,
            "required_pbn": required_pbn,
            "max_mora_ft": max_mora_ft,
            "ats_dist_nm": round(total_nm, 1),
            "fixes": fixes,
        }

    # Fallback: great-circle slerp fixes when no published corridor exists between the pair
    raw_fixes = build_route_fixes(dep, dest, climb_frac, descent_frac)
    gc_nm = haversine_nm(dep["lat"], dep["lon"], dest["lat"], dest["lon"])
    fixes = []
    for i, f in enumerate(raw_fixes):
        prev_frac = raw_fixes[i - 1]["frac"] if i > 0 else 0.0
        fixes.append(
            {
                **f,
                "airway": "SID" if i == 0 else ("STAR" if i == len(raw_fixes) - 1 else "DCT"),
                "leg_nm": round(gc_nm * (f["frac"] - prev_frac), 1),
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
        "fixes": fixes,
    }


def check_airspace_and_sigmets(
    fixes: List[Dict[str, Any]],
    cruise_fl: int,
    restricted_zones: List[Dict[str, Any]],
    active_sigmets: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Intersect route legs and cruise altitude against restricted airspace & live NOAA SIGMETs."""
    restricted_hits: List[Dict[str, Any]] = []
    sigmet_hits: List[Dict[str, Any]] = []
    cruise_ft = cruise_fl * 100

    for i in range(1, len(fixes)):
        a, b = fixes[i - 1], fixes[i]
        seg_label = f"{a['ident']}-{b['ident']}"

        for zone in restricted_zones:
            if int(zone.get("min_fl", 0)) <= cruise_fl <= int(zone.get("max_fl", 999)):
                if segment_intersects_polygon(a["lat"], a["lon"], b["lat"], b["lon"], zone.get("polygon", [])):
                    if not any(h["id"] == zone["id"] for h in restricted_hits):
                        restricted_hits.append(
                            {
                                "id": zone["id"],
                                "name": zone.get("name", zone["id"]),
                                "segment": seg_label,
                                "band": f"FL{zone.get('min_fl', 0)}-FL{zone.get('max_fl', 999)}",
                            }
                        )

        for sig in active_sigmets:
            base_ft = int(sig.get("base_ft", 0))
            top_ft = int(sig.get("top_ft", 45000))
            if base_ft <= cruise_ft <= top_ft:
                if segment_intersects_polygon(a["lat"], a["lon"], b["lat"], b["lon"], sig.get("polygon", [])):
                    if not any(h["id"] == sig["id"] for h in sigmet_hits):
                        sigmet_hits.append(
                            {
                                "id": sig["id"],
                                "fir": sig.get("fir_id", ""),
                                "hazard": sig.get("hazard", "HAZARD"),
                                "segment": seg_label,
                                "band_ft": f"{base_ft}-{top_ft}ft",
                                "raw": sig.get("raw", "")[:140],
                            }
                        )

    return {
        "restricted_hits": restricted_hits,
        "sigmet_hits": sigmet_hits,
        "airspace_clear": len(restricted_hits) == 0,
        "sigmet_clear": len(sigmet_hits) == 0,
    }


# ---------------- ETP (Equal Time Point) & OEI Drift-Down ----------------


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
) -> Dict[str, Any]:
    """
    Compute wind-adjusted Equal Time Point (ETP) for the critical enroute diversion pair
    and verify One-Engine-Inoperative (OEI) drift-down ceiling against MORA + 2000 ft.
    For long-haul/ETOPS flights, automatically identifies the worst-case gap between
    enroute adequate diversion airports along the route corridor.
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

    # For long-haul routes (> 1200 NM), evaluate nearest adequate diversion airport along sampled route points
    if total_dist_nm > 1200 and adequate_airports:
        enr_apts = [
            a for a in adequate_airports.values()
            if int(a.get("longest_rwy_m", 0)) >= int(lim.get("min_runway_m", 2200))
        ]
        if enr_apts:
            worst_nearest_nm = 0.0
            worst_frac = 0.5
            worst_pair = etp_pair
            # Sample 36 evenly spaced points along route fixes (antimeridian-safe)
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

    base_oei_ceil = float(lim.get("oei_ceiling_ft", 22000.0))
    isa_penalty_ft = max(0.0, isa_dev_c) * 220.0
    mel_burn = float(aircraft.get("effective", {}).get("cruise_burn_multiplier", 1.0))
    drag_penalty_ft = max(0.0, (mel_burn - 1.0) * 18000.0)
    oei_driftdown_ceil_ft = max(12000, round(base_oei_ceil - isa_penalty_ft - drag_penalty_ft))
    required_clearance_ft = max_mora_ft + 2000
    driftdown_terrain_ok = oei_driftdown_ceil_ft >= required_clearance_ft

    oei_burn_hr = float(perf["cruise_fuel_burn_kg_hr"]) * 1.15
    cfs_divert_kg = round(oei_burn_hr * (etp_divert_min / 60.0) + float(perf["holding_fuel_kg_hr"]) * 0.25 + 350.0)

    etops_required = etops_rule_min > 0 or etp_divert_min > 60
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
    }

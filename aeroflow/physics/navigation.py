"""
Time-Dependent 4D A* / Label-Setting ATS Airway Router (v4.0),
RAD (Route Availability Document), Dynamic ETA-Based CDR Windows, ATFM/CTOT Sector Delay Optimization,
Joint Lateral + Vertical 4D SIGMET/Airspace Avoidance, ARINC 424 PF Approach Integration,
WMM-2025 True/Magnetic Track Conversion, Wind-Adjusted ETP, 3-Scenario ETOPS CFS & High-Altitude Oxygen.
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
)
from aeroflow.physics.arinc424 import evaluate_procedure_geometry
from aeroflow.physics.geodesy import build_route_fixes, haversine_nm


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


def _hour_in_window(hr: int, start_h: int, end_h: int) -> bool:
    """Handle both daytime [start, end) and midnight-crossing [22, 4) UTC hour windows."""
    s, e = int(start_h), int(end_h)
    if s <= e:
        return s <= hr < e
    return hr >= s or hr < e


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
    """True 4D check: 2D polygon intersection + vertical band + valid UTC time window (including midnight wrap & NOTAM validity)."""
    r_hits: List[Dict[str, Any]] = []
    s_hits: List[Dict[str, Any]] = []
    cruise_ft = leg_fl * 100

    for zone in restricted_zones:
        if not (int(zone.get("min_fl", 0)) <= leg_fl <= int(zone.get("max_fl", 999))):
            continue
        if leg_eta_utc is not None:
            vf = parse_iso_utc(zone.get("valid_from_utc"))
            vt = parse_iso_utc(zone.get("valid_to_utc"))
            if vf and leg_eta_utc < vf:
                continue
            if vt and leg_eta_utc > vt:
                continue
            hrs = zone.get("active_utc_hours")
            if isinstance(hrs, list) and len(hrs) == 2:
                if not _hour_in_window(leg_eta_utc.hour, int(hrs[0]), int(hrs[1])):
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


# ---------------- RAD (Route Availability Document) & ATFM/CTOT Sector Rules ----------------


def _check_rad_rule(
    seg: Dict[str, Any],
    u: str,
    v: str,
    fl: int,
    eta_dt: datetime,
    dep_icao: str,
    dest_icao: str,
    rad_rules: List[Dict[str, Any]],
) -> Tuple[bool, Optional[str]]:
    """Evaluate EUROCONTROL/CAAC-style Route Availability Document (RAD) constraints on edge (u->v, FL, ETA)."""
    awy = seg.get("airway", "")
    for rule in rad_rules:
        if rule.get("airway") and rule["airway"] != awy:
            continue
        if rule.get("from") and rule.get("to"):
            if not ((rule["from"] == u and rule["to"] == v) or (rule["from"] == v and rule["to"] == u and not rule.get("directional"))):
                continue
        if rule.get("city_pair") and rule["city_pair"] != f"{dep_icao}-{dest_icao}":
            continue
        hrs = rule.get("active_utc_hours")
        if isinstance(hrs, list) and len(hrs) == 2:
            if not _hour_in_window(eta_dt.hour, int(hrs[0]), int(hrs[1])):
                continue
        action = str(rule.get("action", "")).upper()
        if action == "FORBIDDEN":
            return False, rule.get("id")
        if action == "FORBIDDEN_BELOW" and fl < int(rule.get("forbidden_below_fl", 0)):
            return False, rule.get("id")
        if action == "PERMITTED_ONLY":
            if not (int(rule.get("min_fl", 0)) <= fl <= int(rule.get("max_fl", 600))):
                return False, rule.get("id")
    return True, None


def _estimate_atfm_delay_min(
    seg: Dict[str, Any],
    eta_dt: datetime,
    atfm_sectors: List[Dict[str, Any]],
) -> Tuple[int, Optional[str]]:
    """Return expected ATFM / CTOT sector delay (minutes) for traversing an airway at ETA UTC."""
    awy = seg.get("airway", "")
    fir = seg.get("fir", "")
    for sec in atfm_sectors:
        if sec.get("fir") and sec["fir"] != fir:
            continue
        awys = sec.get("airways") or []
        if awys and awy not in awys:
            continue
        hrs = sec.get("peak_utc_hours")
        if isinstance(hrs, list) and len(hrs) == 2:
            if not _hour_in_window(eta_dt.hour, int(hrs[0]), int(hrs[1])):
                continue
        return int(sec.get("expected_ctot_delay_min", 0)), str(sec.get("sector", fir))
    return 0, None


# ---------------- Time-Dependent 4D A* / Label-Setting Router ----------------


def _astar_4d_label_setting(
    dep_icao: str,
    dest_icao: str,
    waypoints: Dict[str, Dict[str, Any]],
    airways: List[Dict[str, Any]],
    *,
    cruise_fl: int,
    cruise_tas_kt: float,
    cost_index: float,
    mtow_kg: float,
    reference_utc: datetime,
    wind_by_ident: Optional[Dict[str, float]] = None,
    wind_vec_by_ident: Optional[Dict[str, Tuple[float, float]]] = None,
    rad_rules: Optional[List[Dict[str, Any]]] = None,
    atfm_sectors: Optional[List[Dict[str, Any]]] = None,
    restricted_zones: Optional[List[Dict[str, Any]]] = None,
    active_sigmets: Optional[List[Dict[str, Any]]] = None,
    auto_avoid_hazards: bool = True,
    candidate_fls: Optional[List[int]] = None,
    cruise_fuel_burn_kg_hr: Optional[float] = None,
) -> Tuple[Optional[List[Tuple[str, str, int, Dict[str, Any]]]], Dict[str, Any]]:
    """
    Time-Dependent 4D A* / Label-Setting Router over state space (node, flight_level, ETA_t).

    Minimizes Total Trip Economic Cost ($):
      Fuel Cost ($0.85/kg) + Time Cost (CI) + FIR Overflight Fee ($) + ATFM/CTOT Delay Cost ($)
      + Vertical Step-Climb Transition Penalty + 4D Hazard Avoidance (lateral OR vertical!).
    Uses actual aircraft cruise fuel flow and charges each congested ATFM sector at most ONCE.
    """
    from aeroflow.adapters.open_meteo import project_wind_on_track
    from aeroflow.physics.geodesy import initial_bearing_deg

    wind_map = wind_by_ident or {}
    wind_vec_map = wind_vec_by_ident or {}
    rads = rad_rules or []
    atfm = atfm_sectors or []
    rzones = restricted_zones or []
    sigmets = active_sigmets or []
    burn_hr = float(cruise_fuel_burn_kg_hr) if (cruise_fuel_burn_kg_hr and cruise_fuel_burn_kg_hr > 0) else (2400.0 * (mtow_kg / 79000.0))

    fl_levels = sorted(set(candidate_fls or [cruise_fl]))
    if cruise_fl not in fl_levels:
        fl_levels.append(cruise_fl)
        fl_levels.sort()

    adj: Dict[str, List[Tuple[str, float, Dict[str, Any]]]] = {}
    for seg in airways:
        u, v = seg["from"], seg["to"]
        if u not in waypoints or v not in waypoints:
            continue
        d_nm = haversine_nm(waypoints[u]["lat"], waypoints[u]["lon"], waypoints[v]["lat"], waypoints[v]["lon"])
        fir = seg.get("fir") or waypoints[v].get("fir") or "DEFAULT"
        fee_usd = estimate_segment_overflight_fee_usd(fir, d_nm, mtow_kg)
        one_way = bool(seg.get("one_way", False)) or str(seg.get("direction", "")).upper() in ("ONE_WAY", "FORWARD")
        meta = {**seg, "dist_nm": d_nm, "fir": fir, "fee_usd": fee_usd}
        adj.setdefault(u, []).append((v, d_nm, meta))
        if not one_way:
            adj.setdefault(v, []).append((u, d_nm, meta))

    if dep_icao not in adj or dest_icao not in waypoints:
        return None, {"expanded_states": 0, "rad_blocked": [], "cdr_closed": 0, "atfm_alerts": [], "avoided_hazards": []}

    dest_pt = waypoints[dest_icao]
    min_cost_per_nm = (
        (1.0 / (cruise_tas_kt + 120.0))
        * (burn_hr * 0.85 + 60.0 * max(cost_index, 1.0) * 0.45)
    )

    def heuristic(ident: str) -> float:
        pt = waypoints[ident]
        return haversine_nm(pt["lat"], pt["lon"], dest_pt["lat"], dest_pt["lon"]) * min_cost_per_nm * 0.85

    # Priority queue items: (f_score, g_cost, elapsed_min, curr_node, curr_fl, path, paid_sector_ids, paid_sector_labels)
    start_h = heuristic(dep_icao)
    pq: List[Tuple[float, float, float, str, int, List[Tuple[str, str, int, Dict[str, Any]]], frozenset, frozenset]] = [
        (start_h, 0.0, 0.0, dep_icao, cruise_fl, [], frozenset(), frozenset())
    ]
    best_g: Dict[Tuple[str, int], float] = {(dep_icao, cruise_fl): 0.0}

    expanded = 0
    rad_blocked: Set[str] = set()
    cdr_closed = 0
    avoided_hazards: Set[str] = set()

    while pq:
        _, g_cost, elapsed_min, curr, curr_fl, path, paid_sector_ids, paid_labels = heapq.heappop(pq)
        if curr == dest_icao:
            atfm_alerts = sorted(paid_labels)
            return path, {
                "expanded_states": expanded,
                "rad_blocked": sorted(rad_blocked),
                "cdr_closed": cdr_closed,
                "atfm_alerts": atfm_alerts,
                "avoided_hazards": sorted(avoided_hazards),
            }

        if g_cost > best_g.get((curr, curr_fl), float("inf")) + 1e-6:
            continue
        expanded += 1
        eta_curr = reference_utc + timedelta(minutes=elapsed_min)

        for nxt, d_nm, meta in adj.get(curr, []):
            if not is_cdr_active(meta.get("cdr"), eta_curr):
                cdr_closed += 1
                continue

            next_fls = [curr_fl]
            if curr != dep_icao and nxt != dest_icao and len(fl_levels) > 1:
                for fl_c in fl_levels:
                    if fl_c != curr_fl and abs(fl_c - curr_fl) <= 40:
                        next_fls.append(fl_c)

            wu, wv = waypoints[curr], waypoints[nxt]
            seg_trk = initial_bearing_deg(wu["lat"], wu["lon"], wv["lat"], wv["lon"])
            for nxt_fl in next_fls:
                if not (int(meta.get("min_fl", 0)) <= nxt_fl <= int(meta.get("max_fl", 600))):
                    if curr != dep_icao and nxt != dest_icao:
                        continue

                rad_ok, rad_id = _check_rad_rule(meta, curr, nxt, nxt_fl, eta_curr, dep_icao, dest_icao, rads)
                if not rad_ok:
                    if rad_id:
                        rad_blocked.add(rad_id)
                    continue

                wvec = wind_vec_map.get(nxt) or wind_vec_map.get(curr)
                if wvec is not None:
                    w_comp = project_wind_on_track(wvec[0], wvec[1], seg_trk)
                else:
                    w_comp = wind_map.get(nxt, wind_map.get(curr, 0.0))
                gs_kt = max(240.0, cruise_tas_kt + w_comp)
                leg_hr = d_nm / gs_kt
                leg_min = leg_hr * 60.0
                eta_mid = reference_utc + timedelta(minutes=elapsed_min + leg_min * 0.5)

                rh, sh = _segment_hits_4d_hazard(
                    wu["lat"], wu["lon"], wv["lat"], wv["lon"],
                    nxt_fl, eta_mid, rzones, sigmets,
                )
                hazard_pen = 0.0
                if rh or sh:
                    for z in rh:
                        avoided_hazards.add(f"R:{z['id']}")
                    for s in sh:
                        avoided_hazards.add(f"SIG:{s.get('hazard', 'HAZ')}")
                    if auto_avoid_hazards:
                        hazard_pen = 1e6

                # P0-15 FIX: Dedup ATFM delay by canonical `sec_id` (not formatted label!) so sector is charged once!
                delay_min, sec_id = _estimate_atfm_delay_min(meta, eta_mid, atfm)
                new_paid_ids = paid_sector_ids
                new_paid_labels = paid_labels
                if sec_id and delay_min > 0 and sec_id not in paid_sector_ids:
                    new_paid_ids = paid_sector_ids | {sec_id}
                    new_paid_labels = paid_labels | {f"{sec_id}(+{delay_min}m)"}
                else:
                    delay_min = 0

                alt_dev_pen = 1.0 + abs(nxt_fl - cruise_fl) * 0.0012
                step_climb_pen = 95.0 if nxt_fl != curr_fl else 0.0

                fuel_cost_usd = leg_hr * burn_hr * 0.85 * alt_dev_pen
                time_cost_usd = (leg_min + delay_min) * max(cost_index, 1.0) * 0.45
                atfm_fuel_usd = (delay_min / 60.0) * (burn_hr * 0.72) * 0.85 * 0.35
                edge_cost = fuel_cost_usd + time_cost_usd + atfm_fuel_usd + meta["fee_usd"] + step_climb_pen + hazard_pen

                ng = g_cost + edge_cost
                if ng < best_g.get((nxt, nxt_fl), float("inf")):
                    best_g[(nxt, nxt_fl)] = ng
                    step_meta = {
                        **meta,
                        "assigned_fl": nxt_fl,
                        "atfm_delay_min": delay_min,
                        "hazard_hit": bool(rh or sh),
                    }
                    nf = ng + heuristic(nxt)
                    heapq.heappush(
                        pq,
                        (
                            nf, ng, elapsed_min + leg_min + delay_min, nxt, nxt_fl,
                            path + [(curr, nxt, nxt_fl, step_meta)], new_paid_ids, new_paid_labels,
                        ),
                    )

    return None, {"expanded_states": expanded, "rad_blocked": sorted(rad_blocked), "cdr_closed": cdr_closed, "atfm_alerts": [], "avoided_hazards": sorted(avoided_hazards)}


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
    wind_vec_by_ident: Optional[Dict[str, Tuple[float, float]]] = None,
    active_sigmets: Optional[List[Dict[str, Any]]] = None,
    extra_restricted_zones: Optional[List[Dict[str, Any]]] = None,
    auto_avoid_hazards: bool = True,
    max_cruise_fl: int = 410,
    cruise_fuel_burn_kg_hr: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Build a Time-Dependent 4D A* / Label-Setting ATS Airway Route with:
    - Directed/bidirectional multi-mesh graph search + RAD + ETA-dependent CDR
    - True per-edge 2D wind projection + ATFM/CTOT sector delay cost trade-off
    - Joint 4D lateral + vertical SIGMET/NOTAM/restricted airspace avoidance
    - ARINC 424 PF approach & missed-approach geometry evaluation
    """
    waypoints = navdata.get("waypoints", {})
    airways = navdata.get("airways", [])
    restricted_zones = list(navdata.get("restricted_airspace", [])) + list(extra_restricted_zones or [])
    rad_rules = navdata.get("rad_rules", [])
    atfm_sectors = navdata.get("atfm_sectors", [])
    sigmets = active_sigmets or []
    sids = navdata.get("sids", {})
    stars = navdata.get("stars", {})
    approaches = navdata.get("approaches", {})

    dep_icao = dep["icao"]
    dest_icao = dest["icao"]
    sid_info = sids.get(dep_icao)
    star_info = stars.get(dest_icao)
    app_info = approaches.get(dest_icao)
    ref_dt = reference_utc or datetime.now(timezone.utc)

    # 1. Great-Circle Corridor Spatial Pruning for large (>120 waypoint) 4D A* graphs
    corridor_pruned_count = 0
    if len(waypoints) > 120:
        pruned_wps = prune_waypoints_to_corridor(
            waypoints,
            float(dep["lat"]),
            float(dep["lon"]),
            float(dest["lat"]),
            float(dest["lon"]),
            corridor_half_width_nm=400.0,
        )
        if dep_icao in waypoints:
            pruned_wps[dep_icao] = waypoints[dep_icao]
        if dest_icao in waypoints:
            pruned_wps[dest_icao] = waypoints[dest_icao]
        corridor_pruned_count = max(0, len(waypoints) - len(pruned_wps))
        search_waypoints = pruned_wps
    else:
        search_waypoints = waypoints

    # 2. Preferential CAAC ATMB / Company Route lookup (validated against 4D hazards & RAD!)
    coroute = match_company_route(dep_icao, dest_icao)
    coroute_meta: Optional[Dict[str, Any]] = None
    coroute_path: Optional[List[Tuple[str, str, int, Dict[str, Any]]]] = None
    if coroute:
        cr_wps = list(coroute.get("waypoints") or [])
        cr_awys = list(coroute.get("airways") or ["DCT"])
        if len(cr_wps) >= 2 and all(w in waypoints for w in cr_wps):
            # Build segment metadata along the published company route and verify 4D hazards & RAD
            cr_blocked = False
            cr_segs: List[Tuple[str, str, int, Dict[str, Any]]] = []
            elapsed_m = 0.0
            for idx_w in range(len(cr_wps) - 1):
                u, v = cr_wps[idx_w], cr_wps[idx_w + 1]
                wu, wv = waypoints[u], waypoints[v]
                d_nm = haversine_nm(wu["lat"], wu["lon"], wv["lat"], wv["lon"])
                fir = wv.get("fir") or wu.get("fir") or "DEFAULT"
                awy_name = cr_awys[min(idx_w, len(cr_awys) - 1)]
                # Check if published airway edge exists to inherit exact PBN/RAD/CDR metadata
                matched_edge = next(
                    (e for e in airways if (e["from"] == u and e["to"] == v) or (not e.get("one_way") and e["from"] == v and e["to"] == u)),
                    None,
                )
                seg_meta = dict(matched_edge or {"airway": awy_name, "pbn": "RNAV1", "path_terminator": "TF"})
                seg_meta["dist_nm"] = d_nm
                seg_meta["fir"] = seg_meta.get("fir") or fir
                seg_meta["fee_usd"] = estimate_segment_overflight_fee_usd(seg_meta["fir"], d_nm, mtow_kg)
                seg_meta["atfm_delay_min"] = 0
                eta_mid = ref_dt + timedelta(minutes=elapsed_m + (d_nm / max(260.0, cruise_tas_kt)) * 30.0)
                if not is_cdr_active(seg_meta.get("cdr"), eta_mid):
                    cr_blocked = True
                    break
                rad_ok, _ = _check_rad_rule(seg_meta, u, v, cruise_fl, eta_mid, dep_icao, dest_icao, rad_rules)
                if not rad_ok:
                    cr_blocked = True
                    break
                rh, sh = _segment_hits_4d_hazard(
                    wu["lat"], wu["lon"], wv["lat"], wv["lon"],
                    cruise_fl, eta_mid, restricted_zones, sigmets,
                )
                if (rh or sh) and auto_avoid_hazards:
                    cr_blocked = True
                    break
                seg_meta["hazard_hit"] = bool(rh or sh)
                seg_meta["assigned_fl"] = cruise_fl
                cr_segs.append((u, v, cruise_fl, seg_meta))
                elapsed_m += (d_nm / max(260.0, cruise_tas_kt)) * 60.0
            if not cr_blocked and cr_segs:
                coroute_path = cr_segs
                coroute_meta = {
                    "coroute_id": coroute["coroute_id"],
                    "authority": coroute["authority"],
                    "status": "APPLIED",
                }
            else:
                coroute_meta = {
                    "coroute_id": coroute["coroute_id"],
                    "authority": coroute["authority"],
                    "status": "BYPASSED_FOR_4D_AVOIDANCE",
                }

    # Allow 4D vertical avoidance levels (+/- 20 FL within aircraft ceiling) when hazards exist
    cand_fls = [cruise_fl]
    if auto_avoid_hazards and (sigmets or restricted_zones):
        for delta in (-40, -20, 20, 40):
            fl_c = cruise_fl + delta
            if 250 <= fl_c <= max_cruise_fl:
                cand_fls.append(fl_c)

    path, diag = _astar_4d_label_setting(
        dep_icao, dest_icao, search_waypoints, airways,
        cruise_fl=cruise_fl, cruise_tas_kt=cruise_tas_kt, cost_index=cost_index,
        mtow_kg=mtow_kg, reference_utc=ref_dt, wind_by_ident=wind_by_ident,
        wind_vec_by_ident=wind_vec_by_ident,
        rad_rules=rad_rules, atfm_sectors=atfm_sectors,
        restricted_zones=restricted_zones, active_sigmets=sigmets,
        auto_avoid_hazards=auto_avoid_hazards, candidate_fls=cand_fls,
        cruise_fuel_burn_kg_hr=cruise_fuel_burn_kg_hr,
    )
    # If 4D A* found no airway graph path (e.g. partial navdata), fall back to verified company route
    if path is None and coroute_path is not None:
        path = coroute_path
    elif path is not None and coroute_meta and coroute_meta["status"] == "APPLIED":
        # Check whether 4D A* chose the same preferential corridor or found a lower-cost 4D MCT track
        astar_idents = [dep_icao] + [v for _, v, _, _ in path]
        if astar_idents != list(coroute.get("waypoints") or []):
            coroute_meta["status"] = "EVALUATED_MCT_OPTIMIZED"

    # Compute ARINC 424 PF Approach & Missed Approach geometry when catalogued
    approach_geom: Optional[Dict[str, Any]] = None
    if app_info and isinstance(app_info, dict) and app_info.get("legs"):
        approach_geom = {
            "name": app_info.get("name", "PF_APP"),
            "pbn": app_info.get("pbn", "RNP1"),
            **evaluate_procedure_geometry(app_info["legs"], waypoints),
        }

    if path:
        idents = [dep_icao] + [v for _, v, _, _ in path]
        seg_dists = [0.0] + [meta["dist_nm"] for _, _, _, meta in path]
        total_nm = sum(seg_dists)
        total_overflight_usd = round(sum(meta["fee_usd"] for _, _, _, meta in path), 2)
        total_atfm_delay_min = sum(int(meta.get("atfm_delay_min", 0)) for _, _, _, meta in path)
        any_hazard_unavoided = any(bool(meta.get("hazard_hit")) for _, _, _, meta in path)
        avoidance_applied = bool(diag["avoided_hazards"]) and not any_hazard_unavoided
        vertical_transitions = [
            {"at_fix": u, "from_fl": path[i - 1][2], "to_fl": fl}
            for i, (u, _, fl, _) in enumerate(path)
            if i > 0 and fl != path[i - 1][2]
        ]

        firs_crossed: List[str] = []
        for _, _, _, meta in path:
            if meta["fir"] not in firs_crossed:
                firs_crossed.append(meta["fir"])

        fixes: List[Dict[str, Any]] = []
        cum = 0.0
        airway_chain: List[str] = []
        max_mora_ft = 0
        required_pbn = "RNAV5"
        pbn_rank = {"RNAV5": 1, "RNAV1": 2, "RNP1": 3, "RNP4": 4, "RNP_AR": 5}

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
                seg_fl = cruise_fl
            elif idx == len(idents) - 1:
                phase = "DEST"
                awy_lbl = star_info["name"] if star_info else "STAR"
                pt_term = path[idx - 1][3].get("path_terminator", "TF")
                seg_fl = path[idx - 1][2]
            else:
                awy_meta = path[idx - 1][3]
                awy_lbl = awy_meta["airway"]
                pt_term = awy_meta.get("path_terminator", "TF")
                seg_fl = path[idx - 1][2]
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
                    "planned_fl": seg_fl,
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
            "routing_algorithm": "4D_TIME_DEPENDENT_ASTAR",
            "routing_mode": "ATS_4D_MCT_REROUTED" if avoidance_applied else "ATS_AIRWAY_GRAPH",
            "airway_string": " ".join(airway_chain) or "DCT",
            "company_route": coroute_meta,
            "corridor_pruned_count": corridor_pruned_count,
            "sid": sid_info,
            "star": star_info,
            "approach": approach_geom,
            "required_pbn": required_pbn,
            "max_mora_ft": max_mora_ft,
            "ats_dist_nm": round(total_nm, 1),
            "overflight_fee_usd": total_overflight_usd,
            "firs_crossed": firs_crossed,
            "atfm_delay_min": total_atfm_delay_min,
            "atfm_sector_alerts": diag["atfm_alerts"],
            "rad_rules_checked": len(rad_rules),
            "rad_rules_blocked": diag["rad_blocked"],
            "cdr_edges_closed": diag["cdr_closed"],
            "astar_expanded_states": diag["expanded_states"],
            "vertical_transitions": vertical_transitions,
            "avoidance_applied": avoidance_applied,
            "avoided_hazards": diag["avoided_hazards"],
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
                "planned_fl": cruise_fl,
                "fir": "DEFAULT",
                "leg_nm": round(gc_nm * (f["frac"] - prev_frac), 1),
                "mag_var_deg": mag_var,
                "mora_ft": 10000,
                "nav_type": "SYNTH",
            }
        )
    return {
        "routing_algorithm": "GREAT_CIRCLE_FALLBACK",
        "routing_mode": "GREAT_CIRCLE_FALLBACK",
        "airway_string": "DCT",
        "company_route": coroute_meta,
        "corridor_pruned_count": corridor_pruned_count,
        "sid": sid_info,
        "star": star_info,
        "approach": approach_geom,
        "required_pbn": "RNAV5",
        "max_mora_ft": 10000,
        "ats_dist_nm": round(gc_nm, 1),
        "overflight_fee_usd": estimate_segment_overflight_fee_usd("DEFAULT", gc_nm, mtow_kg),
        "firs_crossed": ["DEFAULT"],
        "atfm_delay_min": 0,
        "atfm_sector_alerts": [],
        "rad_rules_checked": len(rad_rules),
        "rad_rules_blocked": [],
        "cdr_edges_closed": 0,
        "astar_expanded_states": diag["expanded_states"],
        "vertical_transitions": [],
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
        if lg and lg.get("phase") not in ("DEP", "DEST"):
            leg_fl = int(lg["fl"])
        else:
            leg_fl = int(cruise_fl)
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
    est_tow_kg: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Compute wind-adjusted ETP, still-air ETOPS threshold circle compliance (CCAR-121.161 / ICAO Annex 6),
    CCAR-121.191 dynamic OEI drift-down, actual-mass 3-Scenario ETOPS CFS & high-altitude O2 escape.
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
    # CCAR-121.161 / ICAO Annex 6: ETOPS rule-time circle uses STILL-AIR OEI cruise speed,
    # whereas wind-adjusted ETP time is used for fuel/time endurance planning.
    etops_still_air_divert_min = round((etp_divert_dist_nm / max(210.0, oei_tas)) * 60.0)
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
    mtow_ref = max(float(lim.get("mtow_kg", 79000.0)), 1.0)
    est_mass_for_ceil = float(est_tow_kg) if (est_tow_kg is not None and est_tow_kg > 0) else (mtow_ref * 0.82)
    mass_ratio_etp = est_mass_for_ceil / mtow_ref
    weight_relief_ft = min(6500.0, max(0.0, (0.85 - mass_ratio_etp) * 22000.0))
    isa_penalty_ft = max(0.0, isa_dev_c) * 220.0
    mel_burn = float(aircraft.get("effective", {}).get("cruise_burn_multiplier", 1.0))
    drag_penalty_ft = max(0.0, (mel_burn - 1.0) * 18000.0)
    icing_penalty_ft = 1200.0 if icing_expected else 0.0
    net_gradient_margin_ft = 800.0
    oei_driftdown_ceil_ft = max(
        11000,
        round(base_oei_ceil + weight_relief_ft - isa_penalty_ft - drag_penalty_ft - icing_penalty_ft - net_gradient_margin_ft),
    )
    required_clearance_ft = max_mora_ft + 2000
    driftdown_terrain_ok = oei_driftdown_ceil_ft >= required_clearance_ft

    # Leg-by-leg ETOPS 3-scenario CFS integration using actual coupled ETP mass
    base_burn = float(perf["cruise_fuel_burn_kg_hr"])
    ref_mass = float(perf.get("ref_cruise_mass_kg", float(lim["mtow_kg"]) * 0.80))
    burn_sens = float(perf.get("burn_sensitivity_per_1000kg", 0.015))
    hold_15m_kg = float(perf["holding_fuel_kg_hr"]) * 0.25
    missed_app_kg = round(base_burn * 0.12)
    icing_drag_mult = 1.075 if icing_expected else 1.025  # Anti-ice bleed + airframe ice accretion
    isa_burn_mult = 1.0 + max(0.0, isa_dev_c) * 0.0028

    def _integrate_etops_diversion_kg(
        *,
        divert_fl: int,
        tas_kt: float,
        wind_scale: float,
        oei_drag_factor: float,
        alt_sfc_factor: float,
        start_mass_kg: float,
    ) -> int:
        n_steps = 8
        leg_nm = max(1.0, etp_divert_dist_nm / n_steps)
        mass = start_mass_kg
        total_burn = 0.0
        for _ in range(n_steps):
            gs_leg = max(210.0, tas_kt - avg_wind_comp_kt * wind_scale)
            dt_hr = leg_nm / gs_leg
            m_factor = 1.0 + ((mass - ref_mass) / 1000.0) * burn_sens
            ff_hr = base_burn * max(0.70, m_factor) * oei_drag_factor * alt_sfc_factor * icing_drag_mult * isa_burn_mult
            df = ff_hr * dt_hr
            total_burn += df
            mass = max(ref_mass * 0.65, mass - df)
        # Add 5% ETOPS wind/temperature forecasting conservatism + 15-min hold + missed approach
        return round(total_burn * 1.05 + hold_15m_kg + missed_app_kg)

    # Compute actual mass at ETP (coupled TOW minus burn from DEP -> ETP) instead of static 0.82*MTOW
    if est_tow_kg is not None and est_tow_kg > 0:
        burn_to_etp_kg = base_burn * (etp_dist_from_dep_nm / max(320.0, 450.0 + avg_wind_comp_kt))
        est_etp_mass_kg = max(float(aircraft["effective"]["oew_kg"]), float(est_tow_kg) - burn_to_etp_kg)
    else:
        est_etp_mass_kg = float(lim["mtow_kg"]) * 0.82
    oei_fl = max(100, round(oei_driftdown_ceil_ft / 100.0))
    # (A) OEI Driftdown to OEI ceiling: single-engine windmilling drag (+7.5%) + moderate altitude penalty
    cfs_a_kg = _integrate_etops_diversion_kg(
        divert_fl=oei_fl, tas_kt=oei_tas, wind_scale=0.75,
        oei_drag_factor=1.075, alt_sfc_factor=1.0 + max(0.0, (350 - oei_fl) * 0.00055),
        start_mass_kg=est_etp_mass_kg,
    )
    # (B) All-Engine Depressurization at FL100: dense air parasitic drag + higher low-altitude SFC
    cfs_b_kg = _integrate_etops_diversion_kg(
        divert_fl=100, tas_kt=325.0, wind_scale=0.45,
        oei_drag_factor=1.00, alt_sfc_factor=1.22,
        start_mass_kg=est_etp_mass_kg,
    )
    # (C) OEI + Depressurization at FL100: combined OEI drag + FL100 low-altitude SFC
    cfs_c_kg = _integrate_etops_diversion_kg(
        divert_fl=100, tas_kt=310.0, wind_scale=0.45,
        oei_drag_factor=1.085, alt_sfc_factor=1.23,
        start_mass_kg=est_etp_mass_kg,
    )

    cfs_scenarios = {
        "OEI_DRIFTDOWN_KG": cfs_a_kg,
        "ALL_ENG_DEPRESS_FL100_KG": cfs_b_kg,
        "OEI_DEPRESS_FL100_KG": cfs_c_kg,
    }
    governing_cfs_scenario, cfs_divert_kg = max(cfs_scenarios.items(), key=lambda kv: kv[1])

    # CCAR-121.329/333 Offline 5 NM DEM Corridor Depressurization Oxygen Envelope
    from aeroflow.physics.dem import solve_depressurization_oxygen_envelope

    pax_o2_endurance_min = int(lim.get("pax_oxygen_min", lim.get("cabin_oxygen_supply_min", 22)))
    dem_o2 = solve_depressurization_oxygen_envelope(
        waypoints=fixes,
        cruise_fl=int(lim.get("opt_cruise_fl", 350)),
        oxygen_endurance_min=float(pax_o2_endurance_min),
        tas_descent_kt=max(290.0, oei_tas),
    )
    # Preserve conservative MORA floor fallback if synthetic fixes declare high MORA outside DEM tiles
    # (Critical-Point escape flies at most half the continuous high-terrain span forward or turnback)
    high_terrain_fixes = [f for f in fixes if int(f.get("mora_ft", 8000)) > 14000]
    mora_nm = sum(float(f.get("leg_nm", 0.0)) for f in high_terrain_fixes)
    mora_exp_min = round(((mora_nm * 0.5) / max(300.0, oei_tas)) * 60.0) if high_terrain_fixes else 0
    est_oxygen_exposure_min = round(max(float(dem_o2["time_above_10000ft_min"]), float(mora_exp_min)), 1)
    oxygen_escape_ok = est_oxygen_exposure_min <= pax_o2_endurance_min

    etops_required = etops_rule_min > 0 or (total_dist_nm > 1500 and etops_still_air_divert_min > 60)
    etops_within_rule = True
    if etops_rule_min > 0:
        etops_within_rule = etops_still_air_divert_min <= etops_rule_min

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
        "etops_still_air_divert_min": etops_still_air_divert_min,
        "max_divert_min": max(etp_divert_min, etops_still_air_divert_min),
        "etp_mass_kg": round(est_etp_mass_kg),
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
        "cfs_method": "LEG_BY_LEG_4D_WIND_INTEGRATION",
        "pax_oxygen_min": pax_o2_endurance_min,
        "oxygen_exposure_min": est_oxygen_exposure_min,
        "oxygen_escape_ok": oxygen_escape_ok,
        "high_altitude_o2_ok": oxygen_escape_ok,
        "dem_oxygen_envelope": dem_o2,
    }


# ---------------------------------------------------------------------------
# Company Route / ATMB Preferential City-Pair Layer & Great-Circle Corridor Pruning (v6.0)
# ---------------------------------------------------------------------------
COMPANY_ROUTES: Dict[Tuple[str, str], Dict[str, Any]] = {
    ("ZBAA", "ZSSS"): {
        "coroute_id": "ZBAAZSSS01",
        "authority": "CAAC_ATMB_PREFERENTIAL",
        "airways": ["W40", "A461", "B208"],
        "waypoints": ["ZBAA", "LADIX", "VMB", "OBLIK", "DALIM", "PANKI", "PIX", "XUTGU", "ZSSS"],
        "preferred_fl": 351,
    },
    ("ZBAA", "ZGGG"): {
        "coroute_id": "ZBAAZGGG01",
        "authority": "CAAC_ATMB_PREFERENTIAL",
        "airways": ["A461", "W45"],
        "waypoints": ["ZBAA", "BOTPU", "SHX", "ZHO", "WHA", "LKO", "YIN", "ATAGA", "ZGGG"],
        "preferred_fl": 351,
    },
    ("ZUUU", "ZULS"): {
        "coroute_id": "ZUUUZULS01",
        "authority": "CAAC_ATMB_HIGH_PLATEAU",
        "airways": ["B213"],
        "waypoints": ["ZUUU", "KGD", "LINZ", "ZULS"],
        "preferred_fl": 341,
    },
    ("ZBAA", "KLAX"): {
        "coroute_id": "ZBAAKLAX01",
        "authority": "PACOTS_NOPAC_PREFERENTIAL",
        "airways": ["A326", "A593", "R220", "NOPAC", "J501", "Q1"],
        "waypoints": ["ZBAA", "DANGI", "KAGIS", "COMET", "NOPAC1", "NOPAC2", "PANC", "SEA", "SFO", "KLAX"],
        "preferred_fl": 350,
    },
}


def match_company_route(dep_icao: str, dest_icao: str) -> Optional[Dict[str, Any]]:
    """Lookup CAAC ATMB / Company Preferential Route for a city pair before free-route 4D A*."""
    rec = COMPANY_ROUTES.get(((dep_icao or "").upper(), (dest_icao or "").upper()))
    return dict(rec) if rec else None


def prune_waypoints_to_corridor(
    waypoints: Dict[str, Dict[str, Any]],
    dep_lat: float,
    dep_lon: float,
    dest_lat: float,
    dest_lon: float,
    *,
    corridor_half_width_nm: float = 350.0,
) -> Dict[str, Dict[str, Any]]:
    """
    Great-Circle Corridor spatial pruning for large-scale (10k+ waypoint) 4D A* graphs:
    retains only waypoints whose detour `d(dep, wp) + d(wp, dest) <= d(dep, dest) + 2 * corridor_half_width_nm`,
    bounding state-space expansion to sub-second latency.
    """
    gc_nm = haversine_nm(dep_lat, dep_lon, dest_lat, dest_lon)
    max_sum = gc_nm + 2.0 * max(50.0, float(corridor_half_width_nm))
    pruned: Dict[str, Dict[str, Any]] = {}
    for ident, wp in waypoints.items():
        lat = float(wp.get("lat", 0.0))
        lon = float(wp.get("lon", 0.0))
        if haversine_nm(dep_lat, dep_lon, lat, lon) + haversine_nm(lat, lon, dest_lat, dest_lon) <= max_sum:
            pruned[ident] = wp
    return pruned

"""
China National Unified Airspace Engine (v10.0.0):
- CAAC 10-FIR Registry & Point-in-FIR Classification (ZBPE, ZSHA, ZGZU, ZHWH, ZJSA,
  ZPKM, ZUUU, ZLHW, ZWUQ, ZYSH) + Adjacent Imperial FIRs (VHHK, VMMC, RCAA) & INTL
- CAAC Metric RVSM Flight Level Allocation Scheme (S0890..S1250, 300m separation)
  and ICAO Imperial RVSM fallback with exact meters / feet / S-code / ICAO FPL tokens
- Metric <-> Imperial RVSM FIR Boundary Transition Detector with official CAAC transfer points
  (AGAVO, SADLI, TAMOT, BEKOL, SIKOU, IKUBA, BUMBO, NIXAL, SARIN, PURPA, SAGAG, BIPOP)
- CCAR-121.329 / AC-121-FS-2015-21R1 High-Plateau Depressurization Emergency Descent &
  Horizontal Oxygen Escape Profile Evaluator
"""

from __future__ import annotations

import functools
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.physics.dem import sample_dem_elevation_ft
from aeroflow.physics.geodesy import haversine_nm, slerp_point

_DATA_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "airspace" / "china_firs.json"

# Representative CAAC hub anchors (lat, lon) used to cleanly disambiguate overlapping FIR bounding boxes.
_FIR_HUB_ANCHORS: Dict[str, Tuple[Tuple[float, float], ...]] = {
    "ZBPE": (
        (40.0773, 116.5967),  # ZBAA Beijing Capital
        (39.5013, 116.4140),  # ZBAD Beijing Daxing
        (39.1244, 117.3462),  # ZBTJ Tianjin
        (37.7469, 112.6284),  # ZBYN Taiyuan
        (40.8514, 111.8240),  # ZBHH Hohhot
        (38.2807, 114.6973),  # ZBSJ Shijiazhuang
        (49.2050, 119.8250),  # ZBLA Hulunbuir
    ),
    "ZSHA": (
        (31.1434, 121.8052),  # ZSPD Shanghai Pudong
        (31.1981, 121.3343),  # ZSSS Shanghai Hongqiao
        (30.2361, 120.4289),  # ZSHC Hangzhou
        (31.7350, 118.8659),  # ZSNJ Nanjing
        (36.3661, 120.0972),  # ZSQD Qingdao
        (24.5440, 118.1277),  # ZSAM Xiamen
        (25.9351, 119.6633),  # ZSFZ Fuzhou
        (31.9872, 116.9758),  # ZSOF Hefei
        (28.8650, 115.9000),  # ZSCN Nanchang
        (36.8572, 117.2160),  # ZSJN Jinan
    ),
    "ZGZU": (
        (23.3924, 113.2988),  # ZGGG Guangzhou
        (22.6395, 113.8033),  # ZGSZ Shenzhen
        (28.1892, 113.2196),  # ZGHA Changsha
        (22.6083, 108.1724),  # ZGNN Nanning
        (25.2181, 110.0392),  # ZGKL Guilin
        (22.0064, 113.3761),  # ZGSD Zhuhai
        (29.1028, 110.4431),  # ZGDY Zhangjiajie
    ),
    "ZHWH": (
        (30.7838, 114.2081),  # ZHHH Wuhan
        (34.5197, 113.8409),  # ZHCC Zhengzhou
        (31.6292, 110.3400),  # ZHSN Shennongjia
        (30.5517, 111.4800),  # ZHYC Yichang
    ),
    "ZJSA": (
        (19.9349, 110.4590),  # ZJHK Haikou
        (18.3029, 109.4120),  # ZJSY Sanya
        (19.1386, 110.4590),  # ZJQH Boao
    ),
    "ZPKM": (
        (25.1103, 102.9367),  # ZPPP Kunming
        (26.6775, 100.2449),  # ZPLJ Lijiang
        (27.7936, 99.6772),   # ZPDQ Shangri-La
        (21.9739, 100.7596),  # ZPJH Xishuangbanna
        (25.6500, 100.3194),  # ZPDL Dali
        (24.4019, 98.5333),   # ZPMS Mangshi
    ),
    "ZUUU": (
        (30.5583, 103.9460),  # ZUUU Chengdu Shuangliu
        (30.3125, 104.4413),  # ZUTF Chengdu Tianfu
        (29.7123, 106.6519),  # ZUCK Chongqing
        (26.5418, 106.8040),  # ZUGY Guiyang
        (29.2980, 90.9120),   # ZULS Lhasa
        (29.3163, 100.0603),  # ZUDC Daocheng Yading
        (30.5536, 97.1083),   # ZUBD Qamdo Bangda
        (32.0979, 80.0540),   # ZUAL Ngari Gunsa
        (29.3033, 94.3353),   # ZUNZ Nyingchi
        (29.3509, 89.2992),   # ZURK Xigaze
        (30.1425, 101.7387),  # ZUKD Kangding
        (32.8533, 103.6822),  # ZUJZ Jiuzhai
    ),
    "ZLHW": (
        (34.4422, 108.7624),  # ZLXY Xi'an
        (36.5152, 103.6200),  # ZLLL Lanzhou
        (36.5277, 102.0402),  # ZLXN Xining
        (38.3228, 106.3932),  # ZLIC Yinchuan
        (32.8364, 97.0364),   # ZLYS Yushu
        (36.4006, 94.7861),   # ZLGM Golmud
        (40.1611, 94.8092),   # ZLDH Dunhuang
        (34.9183, 102.3719),  # ZLXH Xiahe
        (37.1258, 97.2692),   # ZLDL Delingha
    ),
    "ZWUQ": (
        (43.9136, 87.4794),   # ZWWW Urumqi
        (39.5423, 76.0202),   # ZWSH Kashgar
        (41.6150, 86.1389),   # ZWKL Korla
        (41.2625, 80.2917),   # ZWAK Aksu
        (37.0385, 79.8649),   # ZWTN Hotan
        (43.9558, 81.3303),   # ZWYN Yining
        (47.7503, 88.0861),   # ZWAT Altay
        (41.6780, 82.9870),   # ZWKC Kuqa
    ),
    "ZYSH": (
        (41.6398, 123.4837),  # ZYTX Shenyang
        (38.9657, 121.5386),  # ZYTL Dalian
        (45.6234, 126.2500),  # ZYHB Harbin
        (43.9962, 125.6850),  # ZYCC Changchun
        (44.5241, 129.5690),  # ZYMD Mudanjiang
        (42.8828, 129.4510),  # ZYYJ Yanji
        (46.8434, 130.4650),  # ZYJM Jiamusi
    ),
}

# Lower-terrain / valley diversion sanctuaries surrounding the Tibetan & Southwest China plateau
# where cabin altitude can safely descend to <= 10,000 ft MSL (or land safely below 10,000 ft).
_PLATEAU_DIVERSION_SANCTUARIES: Tuple[Dict[str, Any], ...] = (
    {"icao": "ZUUU", "name": "Chengdu Shuangliu",  "lat": 30.5583, "lon": 103.9460, "elev_ft": 1625},
    {"icao": "ZUTF", "name": "Chengdu Tianfu",     "lat": 30.3125, "lon": 104.4413, "elev_ft": 1529},
    {"icao": "ZUCK", "name": "Chongqing Jiangbei", "lat": 29.7123, "lon": 106.6519, "elev_ft": 1365},
    {"icao": "ZPPP", "name": "Kunming Changshui",  "lat": 25.1103, "lon": 102.9367, "elev_ft": 6903},
    {"icao": "ZPLJ", "name": "Lijiang Sanyi",      "lat": 26.6775, "lon": 100.2449, "elev_ft": 7359},
    {"icao": "ZPDL", "name": "Dali Fengyi",        "lat": 25.6500, "lon": 100.3194, "elev_ft": 7060},
    {"icao": "ZUNZ", "name": "Nyingchi Mainling",  "lat": 29.3033, "lon": 94.3353,  "elev_ft": 9675},
    {"icao": "ZLXN", "name": "Xining Caojiabao",   "lat": 36.5277, "lon": 102.0402, "elev_ft": 7119},
    {"icao": "ZLLL", "name": "Lanzhou Zhongchuan", "lat": 36.5152, "lon": 103.6200, "elev_ft": 6388},
    {"icao": "ZLGM", "name": "Golmud",             "lat": 36.4006, "lon": 94.7861,  "elev_ft": 9334},
    {"icao": "ZWTN", "name": "Hotan",              "lat": 37.0385, "lon": 79.8649,  "elev_ft": 4672},
    {"icao": "ZWSH", "name": "Kashgar",            "lat": 39.5423, "lon": 76.0202,  "elev_ft": 4529},
    {"icao": "ZWAK", "name": "Aksu",               "lat": 41.2625, "lon": 80.2917,  "elev_ft": 3816},
    {"icao": "ZWKL", "name": "Korla",              "lat": 41.6150, "lon": 86.1389,  "elev_ft": 3045},
    {"icao": "ZWWW", "name": "Urumqi Tianshan",    "lat": 43.9136, "lon": 87.4794,  "elev_ft": 2125},
)


@functools.lru_cache(maxsize=1)
def load_china_firs() -> Dict[str, Any]:
    """Load and cache the CAAC 10-FIR airspace, Metric RVSM, and transfer-point registry."""
    with _DATA_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def _match_adjacent_imperial_fir(lat: float, lon: float, adjacent_firs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Detect Hong Kong (VHHK), Macao (VMMC), and Taipei (RCAA) Imperial RVSM FIRs accurately."""
    # Macao ATZ (VMMC) — southwest of Pearl River Estuary
    if 22.05 <= lat <= 22.23 and 113.48 <= lon <= 113.68:
        rec = adjacent_firs.get("VMMC", {})
        return {
            "fir": "VMMC",
            "name": rec.get("name", "Macao ATZ"),
            "name_zh": "澳门航空交通管制区",
            "caac_bureau": "ADJACENT_IMPERIAL",
            "acc_callsign": "Macao Tower / Hong Kong Approach",
            "metric_rvsm": False,
            "in_china_fir": False,
            "is_adjacent_fir": True,
            "transition_alt_ft": int(rec.get("transition_alt_ft", 9000)),
            "high_plateau_corridor": False,
        }
    # Hong Kong FIR (VHHK) — south of Shenzhen border (~22.48N) and South China Sea sector
    if (19.0 <= lat <= 22.48 and 113.68 <= lon <= 117.50) or (20.5 <= lat <= 22.35 and 113.48 <= lon <= 113.68):
        rec = adjacent_firs.get("VHHK", {})
        return {
            "fir": "VHHK",
            "name": rec.get("name", "Hong Kong FIR"),
            "name_zh": "香港飞行情报区",
            "caac_bureau": "ADJACENT_IMPERIAL",
            "acc_callsign": "Hong Kong Radar",
            "metric_rvsm": False,
            "in_china_fir": False,
            "is_adjacent_fir": True,
            "transition_alt_ft": int(rec.get("transition_alt_ft", 9000)),
            "high_plateau_corridor": False,
        }
    # Taipei FIR (RCAA) — east of Taiwan Strait midline (keeping Fuzhou/Xiamen inside ZSHA)
    if (21.5 <= lat <= 26.5 and 120.10 <= lon <= 124.20) or (21.5 <= lat <= 25.4 and 119.80 <= lon <= 124.20):
        rec = adjacent_firs.get("RCAA", {})
        return {
            "fir": "RCAA",
            "name": rec.get("name", "Taipei FIR"),
            "name_zh": "台北飞行情报区",
            "caac_bureau": "ADJACENT_IMPERIAL",
            "acc_callsign": "Taipei Control",
            "metric_rvsm": False,
            "in_china_fir": False,
            "is_adjacent_fir": True,
            "transition_alt_ft": int(rec.get("transition_alt_ft", 11000)),
            "high_plateau_corridor": False,
        }
    return None


def classify_point_fir(lat: float, lon: float) -> Dict[str, Any]:
    """
    Classify a WGS-84 coordinate `(lat, lon)` into its matching CAAC Mainland FIR
    (`ZBPE`, `ZSHA`, `ZGZU`, `ZHWH`, `ZJSA`, `ZPKM`, `ZUUU`, `ZLHW`, `ZWUQ`, `ZYSH`),
    adjacent Imperial FIR (`VHHK`, `VMMC`, `RCAA`), or `INTL`.
    """
    la = float(lat)
    lo = float(lon)
    data = load_china_firs()
    firs: Dict[str, Dict[str, Any]] = data.get("firs", {})
    adjacent: Dict[str, Dict[str, Any]] = data.get("adjacent_firs", {})

    adj_hit = _match_adjacent_imperial_fir(la, lo, adjacent)
    if adj_hit is not None:
        return adj_hit

    candidates: List[str] = []
    for fir_code, rec in firs.items():
        bbox = rec.get("bbox") or {}
        if (
            float(bbox.get("lat_min", 999.0)) <= la <= float(bbox.get("lat_max", -999.0))
            and float(bbox.get("lon_min", 999.0)) <= lo <= float(bbox.get("lon_max", -999.0))
        ):
            candidates.append(fir_code)

    if candidates:
        if len(candidates) == 1:
            chosen = candidates[0]
        else:
            def _fir_anchor_dist(code: str) -> float:
                anchors = _FIR_HUB_ANCHORS.get(code)
                if anchors:
                    return min(haversine_nm(la, lo, alat, alon) for alat, alon in anchors)
                bb = firs[code]["bbox"]
                clat = 0.5 * (float(bb["lat_min"]) + float(bb["lat_max"]))
                clon = 0.5 * (float(bb["lon_min"]) + float(bb["lon_max"]))
                return haversine_nm(la, lo, clat, clon)

            chosen = min(candidates, key=_fir_anchor_dist)

        rec = firs[chosen]
        return {
            "fir": chosen,
            "name": rec.get("name", chosen),
            "name_zh": rec.get("name_zh", rec.get("name", chosen)),
            "caac_bureau": rec.get("caac_bureau", ""),
            "acc_callsign": rec.get("acc_callsign", ""),
            "metric_rvsm": bool(rec.get("metric_rvsm", True)),
            "in_china_fir": True,
            "is_adjacent_fir": False,
            "transition_alt_m": int(rec.get("transition_alt_m", 3000)),
            "transition_lvl_m": int(rec.get("transition_lvl_m", 3600)),
            "high_plateau_corridor": bool(rec.get("high_plateau_corridor", False)),
        }

    return {
        "fir": "INTL",
        "name": "International / Adjacent Imperial FIR",
        "name_zh": "国际/境外英制飞行情报区",
        "caac_bureau": "INTL",
        "acc_callsign": "International Control",
        "metric_rvsm": False,
        "in_china_fir": False,
        "is_adjacent_fir": False,
        "transition_alt_ft": 18000,
        "high_plateau_corridor": False,
    }


def resolve_china_metric_rvsm(
    planned_fl: int,
    track_deg: float,
    in_china_fir: bool = True,
) -> Dict[str, Any]:
    """
    Snap `planned_fl` to the exact CAAC Metric RVSM level (`S0890`..`S1250`, 300m separation,
    eastbound 0-179 deg vs westbound 180-359 deg) when `in_china_fir=True`, or standard
    ICAO Imperial RVSM (FL290..FL410, 1000 ft separation) when `in_china_fir=False`.
    Reports exact meters, feet, FL, S-code, and ICAO FPL Field 15 level token.
    """
    trk = float(track_deg) % 360.0
    eastbound = 0.0 <= trk < 180.0
    direction = "EASTBOUND" if eastbound else "WESTBOUND"
    req_fl = int(planned_fl)

    if in_china_fir:
        levels = load_china_firs().get("metric_rvsm_levels", [])
        dir_levels = [lv for lv in levels if str(lv.get("direction", "")).upper() == direction]
        if not dir_levels:
            dir_levels = list(levels)
        chosen = min(dir_levels, key=lambda lv: (abs(int(lv["fl"]) - req_fl), int(lv["fl"])))
        s_code = str(chosen["code"])
        meters = int(chosen["meters"])
        feet = int(chosen["feet"])
        fl_val = int(chosen["fl"])
        return {
            "in_china_fir": True,
            "metric_rvsm": True,
            "system": "CAAC_METRIC_RVSM",
            "direction": direction,
            "track_deg": round(trk, 1),
            "planned_fl": req_fl,
            "assigned_fl": fl_val,
            "fl": fl_val,
            "meters": meters,
            "feet": feet,
            "s_code": s_code,
            "code": s_code,
            "icao_fpl_level": s_code,
            "separation_m": 300,
            "separation_ft": 984,
        }

    # Standard ICAO Imperial RVSM (FL290..FL410) + above-RVSM FL430 (EAST) / FL450 (WEST)
    valid_fls = [fl for fl in range(290, 411, 10) if ((fl // 10) % 2 == 1) == eastbound]
    if req_fl >= 420:
        valid_fls.append(430 if eastbound else 450)
    chosen_fl = min(valid_fls, key=lambda f: (abs(f - req_fl), f))
    feet = chosen_fl * 100
    meters = round(feet * 0.3048)
    fpl_tok = f"F{chosen_fl:03d}"
    return {
        "in_china_fir": False,
        "metric_rvsm": False,
        "system": "ICAO_IMPERIAL_RVSM",
        "direction": direction,
        "track_deg": round(trk, 1),
        "planned_fl": req_fl,
        "assigned_fl": chosen_fl,
        "fl": chosen_fl,
        "meters": meters,
        "feet": feet,
        "s_code": None,
        "code": fpl_tok,
        "icao_fpl_level": fpl_tok,
        "separation_m": None,
        "separation_ft": 1000 if chosen_fl <= 410 else 2000,
    }


def _classify_waypoint_fir(wp: Dict[str, Any], known_china_firs: set[str], known_adjacent_firs: set[str]) -> Dict[str, Any]:
    """Classify a waypoint dict into its FIR, combining geometric truth with explicit non-China FIR labels."""
    res = classify_point_fir(float(wp["lat"]), float(wp["lon"]))
    explicit_fir = str(wp.get("fir") or "").strip().upper()
    if explicit_fir and not res["metric_rvsm"] and res["fir"] == "INTL" and explicit_fir not in known_china_firs:
        res = {**res, "fir": explicit_fir}
    elif explicit_fir in known_adjacent_firs and res["fir"] != explicit_fir:
        adj = load_china_firs().get("adjacent_firs", {}).get(explicit_fir, {})
        res = {
            "fir": explicit_fir,
            "name": adj.get("name", explicit_fir),
            "metric_rvsm": False,
            "in_china_fir": False,
            "is_adjacent_fir": True,
        }
    return res


def _locate_fir_crossing_point(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    start_metric: bool,
) -> Tuple[float, float]:
    """Binary-search along the great-circle segment to locate the Metric <-> Imperial FIR boundary point."""
    lo_f, hi_f = 0.0, 1.0
    for _ in range(12):
        mid_f = 0.5 * (lo_f + hi_f)
        mlat, mlon = slerp_point(lat1, lon1, lat2, lon2, mid_f)
        if bool(classify_point_fir(mlat, mlon)["metric_rvsm"]) == start_metric:
            lo_f = mid_f
        else:
            hi_f = mid_f
    return slerp_point(lat1, lon1, lat2, lon2, 0.5 * (lo_f + hi_f))


def detect_metric_imperial_transitions(waypoints: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Detect every route segment crossing between China Metric RVSM FIRs and international /
    Hong Kong / Macao / Taipei Imperial RVSM FIRs, identifying the nearest official CAAC
    transfer point (`AGAVO`, `SADLI`, `TAMOT`, `BEKOL`, `SIKOU`, `IKUBA`, `BUMBO`, `NIXAL`,
    `SARIN`, `PURPA`, `SAGAG`, `BIPOP`).
    """
    if not waypoints or len(waypoints) < 2:
        return []

    data = load_china_firs()
    known_china = set(data.get("firs", {}).keys())
    known_adj = set(data.get("adjacent_firs", {}).keys())
    transfer_points: List[Dict[str, Any]] = list(data.get("metric_imperial_transfer_points", []))

    transitions: List[Dict[str, Any]] = []
    classified = [_classify_waypoint_fir(wp, known_china, known_adj) for wp in waypoints]

    for i in range(len(waypoints) - 1):
        prev_wp, curr_wp = waypoints[i], waypoints[i + 1]
        prev_cls, curr_cls = classified[i], classified[i + 1]
        prev_metric = bool(prev_cls["metric_rvsm"])
        curr_metric = bool(curr_cls["metric_rvsm"])
        if prev_metric == curr_metric:
            continue

        cross_lat, cross_lon = _locate_fir_crossing_point(
            float(prev_wp["lat"]),
            float(prev_wp["lon"]),
            float(curr_wp["lat"]),
            float(curr_wp["lon"]),
            prev_metric,
        )

        # Pick nearest official transfer point by great-circle distance from crossing point
        best_tp = None
        best_dist_nm = float("inf")
        for tp in transfer_points:
            d = haversine_nm(cross_lat, cross_lon, float(tp["lat"]), float(tp["lon"]))
            if d < best_dist_nm:
                best_dist_nm = d
                best_tp = tp

        trans_type = "METRIC_TO_IMPERIAL" if prev_metric else "IMPERIAL_TO_METRIC"
        transitions.append(
            {
                "segment_index": i,
                "from_waypoint": str(prev_wp.get("ident") or f"WP{i}"),
                "to_waypoint": str(curr_wp.get("ident") or f"WP{i + 1}"),
                "from_fir": str(prev_cls["fir"]),
                "to_fir": str(curr_cls["fir"]),
                "transition_type": trans_type,
                "crossing_lat": round(cross_lat, 4),
                "crossing_lon": round(cross_lon, 4),
                "transfer_point": str(best_tp["id"]) if best_tp else "BOUNDARY",
                "transfer_point_lat": float(best_tp["lat"]) if best_tp else round(cross_lat, 4),
                "transfer_point_lon": float(best_tp["lon"]) if best_tp else round(cross_lon, 4),
                "transfer_point_dist_nm": round(best_dist_nm, 1) if best_tp else 0.0,
                "official_from_fir": str(best_tp["from_fir"]) if best_tp else str(prev_cls["fir"]),
                "official_to_fir": str(best_tp["to_fir"]) if best_tp else str(curr_cls["fir"]),
                "procedure": (
                    "CAAC Metric RVSM -> ICAO Imperial RVSM level transition at FIR boundary"
                    if prev_metric
                    else "ICAO Imperial RVSM -> CAAC Metric RVSM level transition at FIR boundary"
                ),
            }
        )

    return transitions


def _sample_route_mora_profile(
    route_waypoints: List[Dict[str, Any]],
    dep_airport: Dict[str, Any],
    dest_airport: Dict[str, Any],
    step_nm: float = 15.0,
) -> List[Dict[str, Any]]:
    """Build dense point-by-point route samples with local terrain MORA (ft) and cumulative distance."""
    pts_in = list(route_waypoints) if route_waypoints and len(route_waypoints) >= 2 else []
    if len(pts_in) < 2:
        pts_in = [
            {
                "ident": str((dep_airport or {}).get("icao", "DEP")),
                "lat": float((dep_airport or {}).get("lat", 0.0)),
                "lon": float((dep_airport or {}).get("lon", 0.0)),
            },
            {
                "ident": str((dest_airport or {}).get("icao", "DEST")),
                "lat": float((dest_airport or {}).get("lat", 0.0)),
                "lon": float((dest_airport or {}).get("lon", 0.0)),
            },
        ]

    dep_lat = float((dep_airport or {}).get("lat", pts_in[0]["lat"]))
    dep_lon = float((dep_airport or {}).get("lon", pts_in[0]["lon"]))
    dep_elev = float((dep_airport or {}).get("elev_ft", 0.0) or 0.0)
    dest_lat = float((dest_airport or {}).get("lat", pts_in[-1]["lat"]))
    dest_lon = float((dest_airport or {}).get("lon", pts_in[-1]["lon"]))
    dest_elev = float((dest_airport or {}).get("elev_ft", 0.0) or 0.0)

    samples: List[Dict[str, Any]] = []
    cum_nm = 0.0
    for i in range(len(pts_in) - 1):
        a = pts_in[i]
        b = pts_in[i + 1]
        lat1, lon1 = float(a["lat"]), float(a["lon"])
        lat2, lon2 = float(b["lat"]), float(b["lon"])
        mora1 = float(a["mora_ft"]) if a.get("mora_ft") is not None else None
        mora2 = float(b["mora_ft"]) if b.get("mora_ft") is not None else None
        seg_nm = max(0.1, haversine_nm(lat1, lon1, lat2, lon2))
        n_steps = max(1, int(math.ceil(seg_nm / max(5.0, float(step_nm)))))

        start_k = 0 if i == 0 else 1
        for k in range(start_k, n_steps + 1):
            frac = k / float(n_steps)
            la, lo = slerp_point(lat1, lon1, lat2, lon2, frac)
            dist_from_dep = cum_nm + seg_nm * frac

            dem_mora = float(sample_dem_elevation_ft(la, lo)) + 2000.0
            # Avoid Gaussian DEM kernel bleed artificially inflating low-elevation basin airports (< 8000 ft)
            for apt_lat, apt_lon, apt_elev in ((dep_lat, dep_lon, dep_elev), (dest_lat, dest_lon, dest_elev)):
                if apt_elev < 8000.0:
                    d_apt = haversine_nm(la, lo, apt_lat, apt_lon)
                    if d_apt < 30.0:
                        blend = d_apt / 30.0
                        dem_mora = (apt_elev + 2000.0) * (1.0 - blend) + dem_mora * blend

            if mora1 is not None and mora2 is not None:
                wp_mora = mora1 + (mora2 - mora1) * frac
                local_mora = max(dem_mora, wp_mora)
            elif mora1 is not None:
                local_mora = max(dem_mora, mora1)
            elif mora2 is not None:
                local_mora = max(dem_mora, mora2)
            else:
                local_mora = dem_mora

            samples.append(
                {
                    "lat": round(la, 4),
                    "lon": round(lo, 4),
                    "mora_ft": round(local_mora),
                    "dist_from_dep_nm": round(dist_from_dep, 1),
                }
            )
        cum_nm += seg_nm
    return samples


def evaluate_high_plateau_oxygen_escape(
    route_waypoints: List[Dict[str, Any]],
    cruise_fl: int,
    aircraft_limits: Dict[str, Any],
    dep_airport: Dict[str, Any],
    dest_airport: Dict[str, Any],
) -> Dict[str, Any]:
    """
    CCAR-121.329 / AC-121-FS-2015-21R1 High-Plateau Depressurization & Cabin Oxygen Escape Analysis.

    - Triggers when either departure/destination airport `elev_ft >= 8000 ft` OR any route segment
      reaches MORA >= 14,000 ft (Tibetan / Southwest China high-plateau corridor).
    - Models point-by-point emergency depressurization descent (2,800 fpm from cruise FL toward
      safe oxygen-free level 10,000 ft / 3,000 m, constrained by local terrain MORA + 1,000 ft buffer).
    - Where terrain remains above 10,000 ft, computes horizontal escape time at 320 kt TAS to the
      nearest lower-terrain sanctuary (route point with MORA <= 10,000 ft or diversion sanctuary
      airport <= 10,000 ft, or destination/departure aerodrome).
    - Validates both `cabin_oxygen_supply_min` margin and `high_plateau_certified` status.
    """
    dep_elev_ft = float((dep_airport or {}).get("elev_ft", 0.0) or 0.0)
    dest_elev_ft = float((dest_airport or {}).get("elev_ft", 0.0) or 0.0)
    available_o2_min = float((aircraft_limits or {}).get("cabin_oxygen_supply_min", 15.0))
    aircraft_certified = bool((aircraft_limits or {}).get("high_plateau_certified", False))

    samples = _sample_route_mora_profile(route_waypoints, dep_airport, dest_airport, step_nm=15.0)
    max_mora_ft = max((float(s["mora_ft"]) for s in samples), default=0.0)

    airport_high_plateau = (dep_elev_ft >= 8000.0) or (dest_elev_ft >= 8000.0)
    is_high_plateau_ops = bool(airport_high_plateau or (max_mora_ft >= 14000.0))

    if not is_high_plateau_ops:
        return {
            "applicable": False,
            "is_high_plateau_ops": False,
            "compliant": True,
            "aircraft_certified": aircraft_certified,
            "required_oxygen_min": 0.0,
            "available_oxygen_min": round(available_o2_min, 1),
            "margin_min": round(available_o2_min, 1),
            "max_route_mora_ft": round(max_mora_ft),
            "dep_elev_ft": round(dep_elev_ft),
            "dest_elev_ft": round(dest_elev_ft),
            "critical_point": None,
            "regulation": "CCAR-121.329 / AC-121-FS-2015-21R1",
            "reason": "Standard terrain corridor (airports < 8,000 ft and route MORA < 14,000 ft); high-plateau oxygen escape not applicable.",
        }

    cruise_alt_ft = max(14000.0, float(cruise_fl) * 100.0)
    safe_o2_alt_ft = 10000.0
    descent_rate_fpm = 2800.0
    escape_tas_kt = 320.0
    buffer_ft = 1000.0

    # Baseline unobstructed rapid descent time from cruise FL to 10,000 ft MSL
    free_descent_min = max(0.0, (cruise_alt_ft - safe_o2_alt_ft) / descent_rate_fpm)

    # Candidate escape destinations:
    # 1. Any route sample with MORA <= 10,000 ft (low-terrain corridor escape)
    # 2. Curated lower-terrain diversion sanctuaries (elev_ft <= 10,000 ft)
    # 3. Departure & destination airports (with high-altitude approach margin if elev_ft >= 10,000 ft)
    low_route_samples = [s for s in samples if float(s["mora_ft"]) <= safe_o2_alt_ft]
    endpoint_targets: List[Dict[str, Any]] = []
    for role, apt in (("DEP", dep_airport), ("DEST", dest_airport)):
        if apt and apt.get("lat") is not None and apt.get("lon") is not None:
            endpoint_targets.append(
                {
                    "id": str(apt.get("icao") or role),
                    "lat": float(apt["lat"]),
                    "lon": float(apt["lon"]),
                    "elev_ft": float(apt.get("elev_ft", 0.0) or 0.0),
                }
            )

    worst_req_min = 0.0
    critical_point: Optional[Dict[str, Any]] = None

    for s in samples:
        la = float(s["lat"])
        lo = float(s["lon"])
        mora_ft = float(s["mora_ft"])
        constrained_alt_ft = max(safe_o2_alt_ft, mora_ft + buffer_ft)

        if mora_ft <= safe_o2_alt_ft:
            req_min = free_descent_min
            best_escape_nm = 0.0
            best_sanctuary = "IN_PLACE_DESCENT"
        else:
            best_req_for_pt = float("inf")
            best_escape_nm = 0.0
            best_sanctuary = "DIVERSION"

            # Option A: escape along route to nearest sample with MORA <= 10,000 ft
            for ls in low_route_samples:
                d_nm = abs(float(s["dist_from_dep_nm"]) - float(ls["dist_from_dep_nm"]))
                stepdown_min = min(4.0, max(0.0, (min(cruise_alt_ft, constrained_alt_ft) - safe_o2_alt_ft) / descent_rate_fpm) * 0.45)
                t_cand = max(free_descent_min, (d_nm / escape_tas_kt) * 60.0 + stepdown_min)
                if t_cand < best_req_for_pt:
                    best_req_for_pt = t_cand
                    best_escape_nm = d_nm
                    best_sanctuary = "ROUTE_LOW_TERRAIN"

            # Option B: lateral/enroute escape to nearest lower-terrain diversion sanctuary (<= 10,000 ft)
            for sanc in _PLATEAU_DIVERSION_SANCTUARIES:
                d_nm = haversine_nm(la, lo, float(sanc["lat"]), float(sanc["lon"]))
                stepdown_min = min(4.0, max(0.0, (min(cruise_alt_ft, constrained_alt_ft) - safe_o2_alt_ft) / descent_rate_fpm) * 0.45)
                t_cand = max(free_descent_min, (d_nm / escape_tas_kt) * 60.0 + stepdown_min)
                if t_cand < best_req_for_pt:
                    best_req_for_pt = t_cand
                    best_escape_nm = d_nm
                    best_sanctuary = str(sanc["icao"])

            # Option C: continue to destination or return to departure aerodrome
            for ep in endpoint_targets:
                d_nm = haversine_nm(la, lo, ep["lat"], ep["lon"])
                # High-plateau airport >= 10,000 ft requires approach-to-landing margin on oxygen
                approach_margin_min = 3.5 if ep["elev_ft"] >= safe_o2_alt_ft else 2.0
                t_cand = max(free_descent_min, (d_nm / escape_tas_kt) * 60.0 + approach_margin_min)
                if t_cand < best_req_for_pt:
                    best_req_for_pt = t_cand
                    best_escape_nm = d_nm
                    best_sanctuary = ep["id"]

            req_min = best_req_for_pt if math.isfinite(best_req_for_pt) else free_descent_min

        if req_min >= worst_req_min:
            worst_req_min = req_min
            critical_point = {
                "lat": round(la, 4),
                "lon": round(lo, 4),
                "mora_ft": round(mora_ft),
                "constrained_alt_ft": round(constrained_alt_ft),
                "escape_nm": round(best_escape_nm, 1),
                "sanctuary": best_sanctuary,
                "dist_from_dep_nm": float(s["dist_from_dep_nm"]),
                "required_oxygen_min": round(req_min, 1),
            }

    req_o2_rounded = round(worst_req_min, 1)
    margin_min = round(available_o2_min - req_o2_rounded, 1)
    o2_sufficient = margin_min >= 0.0
    compliant = bool(aircraft_certified and o2_sufficient)

    if compliant:
        reason = (
            f"High-plateau CCAR-121.329 oxygen escape compliant: aircraft certified, "
            f"required {req_o2_rounded:.1f} min <= available {available_o2_min:.1f} min "
            f"(margin +{margin_min:.1f} min via {critical_point['sanctuary'] if critical_point else 'N/A'})."
        )
    else:
        issues: List[str] = []
        if not aircraft_certified:
            issues.append("aircraft lacks CAAC high-plateau certification (high_plateau_certified=False)")
        if not o2_sufficient:
            issues.append(
                f"cabin oxygen endurance insufficient ({available_o2_min:.1f} min available < {req_o2_rounded:.1f} min required, deficit {margin_min:.1f} min)"
            )
        reason = "High-plateau CCAR-121.329 NON-COMPLIANT: " + "; ".join(issues) + "."

    return {
        "applicable": True,
        "is_high_plateau_ops": True,
        "compliant": compliant,
        "aircraft_certified": aircraft_certified,
        "required_oxygen_min": req_o2_rounded,
        "available_oxygen_min": round(available_o2_min, 1),
        "margin_min": margin_min,
        "max_route_mora_ft": round(max_mora_ft),
        "dep_elev_ft": round(dep_elev_ft),
        "dest_elev_ft": round(dest_elev_ft),
        "emergency_descent_rate_fpm": int(descent_rate_fpm),
        "escape_tas_kt": int(escape_tas_kt),
        "safe_altitude_ft": int(safe_o2_alt_ft),
        "critical_point": critical_point,
        "regulation": "CCAR-121.329 / AC-121-FS-2015-21R1",
        "reason": reason,
    }

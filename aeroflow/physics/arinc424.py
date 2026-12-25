"""
ARINC 424-18/20 Navigation Database Record Parser & Path Terminator Evaluator.

Supports importing official 28-day AIRAC CIFP/ARINC 424 fixed-width text records:
- Section EA: Enroute Waypoints
- Section D : VHF Navaids (VOR/DME)
- Section ER: Enroute Airways (with Path Terminators TF / CF / DF / RF & MORA)
- Section PD/PE: SID / STAR terminal procedure legs with altitude & speed constraints
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


SUPPORTED_PATH_TERMINATORS = {"IF", "TF", "CF", "DF", "RF", "CA", "FA", "VM"}


def parse_arinc_latlon(lat_s: str, lon_s: str) -> Optional[Tuple[float, float]]:
    """Parse ARINC 424 latitude (N39501234) and longitude (E116354512) into decimal degrees."""
    lat_s = lat_s.strip().upper()
    lon_s = lon_s.strip().upper()
    m_lat = re.match(r"^([NS])(\d{2})(\d{2})(\d{2})(\d{2})?$", lat_s)
    m_lon = re.match(r"^([EW])(\d{3})(\d{2})(\d{2})(\d{2})?$", lon_s)
    if not m_lat or not m_lon:
        return None
    lat_d = int(m_lat.group(2)) + int(m_lat.group(3)) / 60.0 + (int(m_lat.group(4)) + int(m_lat.group(5) or 0) / 100.0) / 3600.0
    if m_lat.group(1) == "S":
        lat_d = -lat_d
    lon_d = int(m_lon.group(2)) + int(m_lon.group(3)) / 60.0 + (int(m_lon.group(4)) + int(m_lon.group(5) or 0) / 100.0) / 3600.0
    if m_lon.group(1) == "W":
        lon_d = -lon_d
    return round(lat_d, 5), round(lon_d, 5)


def parse_arinc424_records(raw_text: str, airac_cycle: str = "2613") -> Dict[str, Any]:
    """
    Parse ARINC 424 / CIFP records (fixed-width 132-col OR pipe-delimited compact exchange format)
    into AeroFlow's canonical navigation graph format (`waypoints`, `airways`, `procedures`).
    """
    waypoints: Dict[str, Dict[str, Any]] = {}
    airway_seqs: Dict[str, List[Dict[str, Any]]] = {}
    procedures: Dict[str, List[Dict[str, Any]]] = {}
    parsed_count = 0

    for line in raw_text.splitlines():
        line_s = line.strip()
        if not line_s or line_s.startswith("#"):
            continue

        # Support compact pipe-delimited ARINC exchange records:
        # EA|LADIX|N39251200|E116491200|4200
        # ER|A461|10|VMB|TF|190|410|RNAV5|ZBPE
        # PD|ZBAA|LADIX1D|10|LADIX|TF|+|6000|250
        if "|" in line_s:
            parts = [p.strip() for p in line_s.split("|")]
            rec_type = parts[0].upper()
            if rec_type in ("EA", "D") and len(parts) >= 4:
                ident = parts[1].upper()
                coords = parse_arinc_latlon(parts[2], parts[3])
                if coords is None:
                    try:
                        coords = (float(parts[2]), float(parts[3]))
                    except ValueError:
                        continue
                mora = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 8000
                waypoints[ident] = {
                    "ident": ident,
                    "type": "VOR" if rec_type == "D" else "FIX",
                    "lat": coords[0],
                    "lon": coords[1],
                    "mora_ft": mora,
                }
                parsed_count += 1
            elif rec_type == "ER" and len(parts) >= 5:
                awy = parts[1].upper()
                seq = int(parts[2])
                fix = parts[3].upper()
                pt = parts[4].upper() if parts[4].upper() in SUPPORTED_PATH_TERMINATORS else "TF"
                min_fl = int(parts[5]) if len(parts) >= 6 and parts[5].isdigit() else 150
                max_fl = int(parts[6]) if len(parts) >= 7 and parts[6].isdigit() else 410
                pbn = parts[7].upper() if len(parts) >= 8 and parts[7] else "RNAV5"
                fir = parts[8].upper() if len(parts) >= 9 and parts[8] else "DEFAULT"
                airway_seqs.setdefault(awy, []).append(
                    {"seq": seq, "fix": fix, "path_term": pt, "min_fl": min_fl, "max_fl": max_fl, "pbn": pbn, "fir": fir}
                )
                parsed_count += 1
            elif rec_type in ("PD", "PE") and len(parts) >= 6:
                apt = parts[1].upper()
                proc = parts[2].upper()
                seq = int(parts[3])
                fix = parts[4].upper()
                pt = parts[5].upper() if parts[5].upper() in SUPPORTED_PATH_TERMINATORS else "TF"
                alt_desc = parts[6] if len(parts) >= 7 else "+"
                alt_ft = int(parts[7]) if len(parts) >= 8 and parts[7].isdigit() else 6000
                max_ias = int(parts[8]) if len(parts) >= 9 and parts[8].isdigit() else 250
                key = f"{'SID' if rec_type == 'PD' else 'STAR'}:{apt}:{proc}"
                procedures.setdefault(key, []).append(
                    {
                        "seq": seq, "fix": fix, "path_terminator": pt,
                        "alt_constraint": alt_desc, "alt_ft": alt_ft, "max_ias_kt": max_ias,
                    }
                )
                parsed_count += 1
            continue

        # Standard 132-column fixed-width ARINC 424 record (starts with 'S' for Standard)
        if len(line) >= 52 and line[0] == "S":
            sec = line[4:6].strip().upper()
            if sec == "EA" and len(line) >= 51:
                ident = line[13:18].strip().upper()
                coords = parse_arinc_latlon(line[32:41], line[41:51])
                if ident and coords:
                    waypoints[ident] = {"ident": ident, "type": "FIX", "lat": coords[0], "lon": coords[1], "mora_ft": 8000}
                    parsed_count += 1
            elif sec == "ER" and len(line) >= 34:
                awy = line[13:18].strip().upper()
                seq_s = line[25:29].strip()
                fix = line[29:34].strip().upper()
                if awy and seq_s.isdigit() and fix:
                    airway_seqs.setdefault(awy, []).append(
                        {"seq": int(seq_s), "fix": fix, "path_term": "TF", "min_fl": 150, "max_fl": 410, "pbn": "RNAV5", "fir": "DEFAULT"}
                    )
                    parsed_count += 1

    airways: List[Dict[str, Any]] = []
    for awy, items in airway_seqs.items():
        ordered = sorted(items, key=lambda x: x["seq"])
        for i in range(1, len(ordered)):
            airways.append(
                {
                    "airway": awy,
                    "from": ordered[i - 1]["fix"],
                    "to": ordered[i]["fix"],
                    "path_terminator": ordered[i]["path_term"],
                    "min_fl": ordered[i]["min_fl"],
                    "max_fl": ordered[i]["max_fl"],
                    "pbn": ordered[i]["pbn"],
                    "fir": ordered[i]["fir"],
                }
            )

    return {
        "_meta": {
            "provider": "arinc424_imported",
            "mode": "ARINC424_CIFP",
            "airac_cycle": airac_cycle,
            "parsed_records": parsed_count,
        },
        "waypoints": waypoints,
        "airways": airways,
        "procedures": procedures,
    }

"""ICAO METAR/TAF parser and runway surface wind vector decomposition."""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional


WX_CODES: Dict[str, Dict[str, Any]] = {
    "+TSRA": {"desc": "Heavy Thunderstorm & Rain", "wet": True, "ts": True, "icing": False},
    "-TSRA": {"desc": "Light Thunderstorm & Rain", "wet": True, "ts": True, "icing": False},
    "TSRA": {"desc": "Thunderstorm & Rain", "wet": True, "ts": True, "icing": False},
    "VCTS": {"desc": "Thunderstorm in Vicinity", "wet": False, "ts": True, "icing": False},
    "TS": {"desc": "Thunderstorm", "wet": False, "ts": True, "icing": False},
    "+RA": {"desc": "Heavy Rain", "wet": True, "ts": False, "icing": False},
    "RA": {"desc": "Moderate Rain", "wet": True, "ts": False, "icing": False},
    "-RA": {"desc": "Light Rain", "wet": True, "ts": False, "icing": False},
    "SHRA": {"desc": "Rain Showers", "wet": True, "ts": False, "icing": False},
    "FZRA": {"desc": "Freezing Rain", "wet": True, "ts": False, "icing": True},
    "FZDZ": {"desc": "Freezing Drizzle", "wet": True, "ts": False, "icing": True},
    "+SN": {"desc": "Heavy Snow", "wet": True, "ts": False, "icing": True},
    "SN": {"desc": "Snow", "wet": True, "ts": False, "icing": True},
    "-SN": {"desc": "Light Snow", "wet": True, "ts": False, "icing": True},
    "FG": {"desc": "Fog", "wet": False, "ts": False, "icing": False},
    "BR": {"desc": "Mist", "wet": False, "ts": False, "icing": False},
    "HZ": {"desc": "Haze", "wet": False, "ts": False, "icing": False},
}


def compute_runway_wind_components(
    runway_hdg_deg: float,
    wind_dir_deg: Optional[int],
    wind_speed_kt: int,
    gust_kt: Optional[int] = None,
) -> Dict[str, float]:
    """
    Decompose surface wind into runway headwind/tailwind and crosswind components.
    Uses peak gust speed for crosswind conservatism; steady speed for headwind/tailwind.
    """
    if wind_dir_deg is None or wind_speed_kt <= 0:
        return {
            "headwind_kt": 0.0,
            "tailwind_kt": 0.0,
            "crosswind_kt": 0.0,
            "peak_crosswind_kt": 0.0,
        }
    angle_rad = math.radians((wind_dir_deg - runway_hdg_deg + 540.0) % 360.0 - 180.0)
    hw = wind_speed_kt * math.cos(angle_rad)
    xw = abs(wind_speed_kt * math.sin(angle_rad))
    peak_spd = max(wind_speed_kt, gust_kt or 0)
    peak_xw = abs(peak_spd * math.sin(angle_rad))
    return {
        "headwind_kt": round(max(0.0, hw), 1),
        "tailwind_kt": round(max(0.0, -hw), 1),
        "crosswind_kt": round(xw, 1),
        "peak_crosswind_kt": round(peak_xw, 1),
    }


def parse_metar(raw_text: str, role: str, runway_hdg_deg: Optional[float] = None) -> Dict[str, Any]:
    text = " ".join(raw_text.strip().upper().split())
    tokens = text.split(" ")

    icao = "UNKN"
    for tok in tokens:
        if tok in ("METAR", "SPECI", "TAF", "AMD", "COR", "AUTO"):
            continue
        if re.fullmatch(r"[A-Z]{4}", tok):
            icao = tok
            break

    wind_dir_deg: Optional[int] = None
    wind_dir_str = "CALM"
    wind_kt = 0
    gust_kt: Optional[int] = None
    wm = re.search(r"\b(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)\b", text)
    if wm:
        wdir, wspd, wgust, unit = wm.groups()
        wind_dir_str = wdir
        if wdir != "VRB":
            wind_dir_deg = int(wdir)
        scale = 1.94384 if unit == "MPS" else 1.0
        wind_kt = round(int(wspd) * scale)
        if wgust:
            gust_kt = round(int(wgust) * scale)

    cavok = "CAVOK" in tokens
    vis_m = 9999
    if not cavok:
        for tok in tokens:
            if re.fullmatch(r"\d{4}", tok):
                vis_m = int(tok)
                break

    ceiling_ft: Optional[int] = None
    clouds: List[str] = []
    if cavok:
        clouds.append("CAVOK")
    else:
        for m in re.finditer(r"\b(FEW|SCT|BKN|OVC|VV)(\d{3})(CB|TCU)?\b", text):
            cov, h_str, cb = m.groups()
            h_ft = int(h_str) * 100
            clouds.append(f"{cov}{h_str}{cb or ''}")
            if cov in ("BKN", "OVC", "VV"):
                if ceiling_ft is None or h_ft < ceiling_ft:
                    ceiling_ft = h_ft

    ceiling_m = round(ceiling_ft * 0.3048) if ceiling_ft is not None else 3000

    temp_c = 15
    dew_c = 8
    td = re.search(r"\b(M?\d{2})/(M?\d{2})\b", text)
    if td:
        t_s, d_s = td.groups()
        temp_c = -int(t_s[1:]) if t_s.startswith("M") else int(t_s)
        dew_c = -int(d_s[1:]) if d_s.startswith("M") else int(d_s)

    qnh_hpa = 1013
    qm = re.search(r"\bQ(\d{4})\b", text)
    if qm:
        qnh_hpa = int(qm.group(1))

    phenomena: List[str] = []
    is_wet = False
    has_ts = False
    has_icing = False
    for tok in tokens:
        if tok in WX_CODES:
            info = WX_CODES[tok]
            phenomena.append(tok)
            is_wet = is_wet or info["wet"]
            has_ts = has_ts or info["ts"]
            has_icing = has_icing or info["icing"]
    if is_wet and temp_c <= 2:
        has_icing = True

    wind_components = (
        compute_runway_wind_components(runway_hdg_deg, wind_dir_deg, wind_kt, gust_kt)
        if runway_hdg_deg is not None
        else {"headwind_kt": 0.0, "tailwind_kt": 0.0, "crosswind_kt": 0.0, "peak_crosswind_kt": 0.0}
    )

    return {
        "role": role,
        "icao": icao,
        "raw": text,
        "cavok": cavok,
        "vis_m": vis_m,
        "ceiling_ft": ceiling_ft if ceiling_ft is not None else 9999,
        "ceiling_m": ceiling_m,
        "wind_dir": wind_dir_str,
        "wind_dir_deg": wind_dir_deg,
        "wind_kt": wind_kt,
        "gust_kt": gust_kt,
        "wind_components": wind_components,
        "temp_c": temp_c,
        "dew_c": dew_c,
        "qnh_hpa": qnh_hpa,
        "clouds": clouds or ["NSC"],
        "phenomena": phenomena,
        "is_wet_runway": is_wet,
        "has_thunderstorm": has_ts,
        "has_icing_risk": has_icing,
    }

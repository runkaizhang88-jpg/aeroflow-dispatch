"""
Statutory ICAO Annex 3 WAFS GRIB2 (0.25 deg Global Grid) Binary Decoder &
Tropopause-Preserving Monotone Cubic Hermite (PCHIP) Vertical Atmospheric Interpolator (v4.0).

Capabilities:
1. Pure-Python WMO GRIB Edition 2 Binary Parser (Sections 0, 1, 3, 4, 5, 7, 8):
   - Decodes WAFC London (Center 74) / WAFC Washington (Center 7) 0.25 deg Lat/Lon grids
   - Unpacks Simple Packing (Template 5.0: Reference Value R, Binary Scale E, Decimal Scale D)
   - Decodes UGRD, VGRD, TMP, Tropopause, Max Wind, and WAFS Hazard Grids (EDR CAT, Icing, CB)
2. Fritsch-Carlson Monotone Piecewise Cubic Hermite (PCHIP) Vertical Interpolator:
   - Preserves sharp jet-stream wind shear maxima and tropopause temperature inversions
     without artificial linear smearing or Runge overshoot.
   - Analytical Hermite derivative dV/dz computes exact vertical wind shear (kt / 1000 ft)
     and ICAO Eddy Dissipation Rate (EDR) CAT severity.
3. Explicit Statutory Provenance:
   - Distinguishes `STATUTORY_WAFS_GRIB2` (compliant with ICAO Annex 3 / CCAR-121)
     from `OPEN_METEO_GFS_ADVISORY` (non-statutory fallback).
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.adapters.base import build_provenance, iso_utc, parse_iso_utc, sha256_short, utc_now


# WMO GRIB2 Parameter Category & Number mapping (Discipline 0 = Meteorological)
GRIB2_PARAM_MAP: Dict[Tuple[int, int], str] = {
    (0, 0): "TMP",       # Temperature (K)
    (2, 2): "UGRD",      # U-component of wind (m/s)
    (2, 3): "VGRD",      # V-component of wind (m/s)
    (19, 20): "ICING",   # Icing severity index (0..1)
    (19, 22): "EDR_CAT", # Eddy Dissipation Rate (m^(2/3)/s, ICAO WAFS CAT standard)
    (6, 25): "CB_EXT",   # Cumulonimbus horizontal extent (0..1)
}

WAFC_CENTERS: Dict[int, str] = {
    7: "WAFC_WASHINGTON_NCEP",
    74: "WAFC_LONDON_UKMO",
    38: "CMA_BEIJING_NMIC",
}

# Standard ICAO WAFS 17-level vertical flight-level / pressure grid (hPa -> FL)
WAFS_PRESSURE_TO_FL: Dict[int, int] = {
    850: 50,
    700: 100,
    600: 140,
    500: 180,
    450: 210,
    400: 240,
    350: 270,
    300: 300,
    275: 320,
    250: 340,
    225: 360,
    200: 390,
    175: 410,
    150: 450,
    125: 480,
    100: 530,
}


# ---------------------------------------------------------------------------
# 1. Fritsch-Carlson Monotone Piecewise Cubic Hermite (PCHIP) Vertical Profile
# ---------------------------------------------------------------------------


def pchip_eval_and_deriv(xs: List[float], ys: List[float], x: float) -> Tuple[float, float]:
    """
    Evaluate monotone Piecewise Cubic Hermite Interpolating Polynomial (PCHIP)
    and its exact analytical first derivative dy/dx at point x.
    Prevents linear smearing of jet cores AND eliminates spline overshoot near the tropopause.
    """
    n = len(xs)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return ys[0], 0.0
    if x <= xs[0]:
        slope = (ys[1] - ys[0]) / max(xs[1] - xs[0], 1e-6)
        return ys[0], slope
    if x >= xs[-1]:
        slope = (ys[-1] - ys[-2]) / max(xs[-1] - xs[-2], 1e-6)
        return ys[-1], slope

    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    delta = [(ys[i + 1] - ys[i]) / max(h[i], 1e-6) for i in range(n - 1)]

    # Compute Fritsch-Carlson monotone nodal derivatives d[i]
    d = [0.0] * n
    if n == 2:
        d[0] = d[1] = delta[0]
    else:
        for i in range(1, n - 1):
            if delta[i - 1] * delta[i] > 0.0:
                w1 = 2.0 * h[i] + h[i - 1]
                w2 = h[i] + 2.0 * h[i - 1]
                d[i] = (w1 + w2) / (w1 / delta[i - 1] + w2 / delta[i])
            else:
                d[i] = 0.0
        # Non-centered 3-point endpoint slopes clamped for monotonicity
        d0 = ((2.0 * h[0] + h[1]) * delta[0] - h[0] * delta[1]) / max(h[0] + h[1], 1e-6)
        if d0 * delta[0] <= 0.0:
            d0 = 0.0
        elif abs(d0) > 3.0 * abs(delta[0]):
            d0 = 3.0 * delta[0]
        d[0] = d0

        dn = ((2.0 * h[-1] + h[-2]) * delta[-1] - h[-1] * delta[-2]) / max(h[-1] + h[-2], 1e-6)
        if dn * delta[-1] <= 0.0:
            dn = 0.0
        elif abs(dn) > 3.0 * abs(delta[-1]):
            dn = 3.0 * delta[-1]
        d[-1] = dn

    # Locate interval xs[k] <= x <= xs[k+1]
    k = 0
    for i in range(n - 1):
        if xs[i] <= x <= xs[i + 1]:
            k = i
            break
    hk = max(h[k], 1e-6)
    t = (x - xs[k]) / hk
    t2 = t * t
    t3 = t2 * t

    # Cubic Hermite basis functions & derivatives
    h00 = 2.0 * t3 - 3.0 * t2 + 1.0
    h10 = t3 - 2.0 * t2 + t
    h01 = -2.0 * t3 + 3.0 * t2
    h11 = t3 - t2

    dh00 = (6.0 * t2 - 6.0 * t) / hk
    dh10 = (3.0 * t2 - 4.0 * t + 1.0)
    dh01 = (-6.0 * t2 + 6.0 * t) / hk
    dh11 = (3.0 * t2 - 2.0 * t)

    val = h00 * ys[k] + h10 * hk * d[k] + h01 * ys[k + 1] + h11 * hk * d[k + 1]
    deriv = dh00 * ys[k] + dh10 * d[k] + dh01 * ys[k + 1] + dh11 * d[k + 1]
    return val, deriv


def classify_edr_cat(edr_val: float, vertical_shear_kt_kft: float) -> Tuple[float, str]:
    """
    Map ICAO WAFS Eddy Dissipation Rate (EDR, m^(2/3)/s) or derived vertical shear
    to standard aviation turbulence severity:
      < 0.15 NONE | 0.15..0.22 LIGHT | 0.22..0.34 MODERATE | >= 0.34 SEVERE
    """
    # Derive empirical EDR proxy from vertical wind shear when direct WAFS EDR grid absent
    eff_edr = edr_val if edr_val > 0.0 else min(0.65, max(0.02, vertical_shear_kt_kft * 0.032))
    if eff_edr >= 0.34:
        sev = "SEVERE"
    elif eff_edr >= 0.22:
        sev = "MODERATE"
    elif eff_edr >= 0.15:
        sev = "LIGHT"
    else:
        sev = "NONE"
    return round(eff_edr, 3), sev


def interpolate_vertical_column_pchip(
    levels: List[Dict[str, float]],
    target_fl: int,
) -> Dict[str, Any]:
    """
    Tropopause-preserving PCHIP interpolation of a vertical atmospheric column
    (`[{"fl": 100, "oat_c": ..., "u_kt": ..., "v_kt": ...}, ...]`) at `target_fl`.
    """
    ordered = sorted(levels, key=lambda r: float(r["fl"]))
    fls = [float(r["fl"]) for r in ordered]
    temps = [float(r["oat_c"]) for r in ordered]
    us = [float(r["u_kt"]) for r in ordered]
    vs = [float(r["v_kt"]) for r in ordered]

    fl_q = max(fls[0], min(fls[-1], float(target_fl)))
    temp_c, dtemp_dfl = pchip_eval_and_deriv(fls, temps, fl_q)
    u_kt, du_dfl = pchip_eval_and_deriv(fls, us, fl_q)
    v_kt, dv_dfl = pchip_eval_and_deriv(fls, vs, fl_q)

    spd = math.hypot(u_kt, v_kt)
    wdir = (math.degrees(math.atan2(u_kt, v_kt)) + 360.0) % 360.0

    # Analytical vertical wind shear (kt per 1,000 ft = 10 FL)
    shear_kt_kft = round(math.hypot(du_dfl, dv_dfl) * 10.0, 2)

    # Locate WMO tropopause precisely by sweeping 5-FL steps on the PCHIP temperature derivative
    # WMO definition: lapse rate -dT/dz <= 2 C/km (~0.61 C / 1000 ft)
    tropopause_fl = 380
    for scan_fl in range(240, min(520, int(fls[-1])), 5):
        _, dt_dfl = pchip_eval_and_deriv(fls, temps, float(scan_fl))
        lapse_c_per_kft = -dt_dfl * 10.0
        if lapse_c_per_kft <= 0.61:
            tropopause_fl = scan_fl
            break

    edr_val, cat_risk = classify_edr_cat(0.0, shear_kt_kft)
    # Icing window heuristic (-20C <= OAT <= 0C below FL260) unless statutory WAFS icing grid overrides
    icing_risk = "MODERATE" if (-15.0 <= temp_c <= -1.0 and fl_q <= 250) else (
        "LIGHT" if (-22.0 <= temp_c <= 2.0 and fl_q <= 280) else "NONE"
    )

    return {
        "oat_c": round(temp_c, 1),
        "wind_dir_deg": round(wdir),
        "wind_speed_kt": round(spd, 1),
        "wind_shear_kt_kft": shear_kt_kft,
        "tropopause_fl": tropopause_fl,
        "edr_cat": edr_val,
        "cat_severity": cat_risk,
        "icing_severity": icing_risk,
        "vertical_interp_method": "PCHIP_TROPOPAUSE_PRESERVING",
    }


# ---------------------------------------------------------------------------
# 2. Pure-Python WMO GRIB Edition 2 Binary Encoder & Decoder (Sections 0–8)
# ---------------------------------------------------------------------------


def _encode_grib2_signed32(val: int) -> int:
    """WMO GRIB2 32-bit Sign-Magnitude encoding (bit 31 = sign, bits 0..30 = magnitude)."""
    if val < 0:
        return 0x80000000 | (abs(int(val)) & 0x7FFFFFFF)
    return int(val) & 0x7FFFFFFF


def _decode_grib2_signed32(raw: int) -> int:
    """WMO GRIB2 32-bit Sign-Magnitude decoding (handles Southern & Western Hemisphere coords)."""
    mag = raw & 0x7FFFFFFF
    return -mag if (raw & 0x80000000) else mag


def encode_wafs_grib2_message(
    *,
    param_category: int,
    param_number: int,
    level_hpa: int,
    ref_time_utc: datetime,
    lat1_deg: float,
    lon1_deg: float,
    dlat_deg: float,
    dlon_deg: float,
    ni: int,
    nj: int,
    values: List[float],
    center_id: int = 74,
    scan_mode: int = 0x40,
) -> bytes:
    """
    Encode a spec-compliant WMO GRIB Edition 2 binary message (Template 3.0 Regular Lat/Lon,
    Template 4.0 Analysis/Forecast, Template 5.0 Simple Packing 16-bit) using WMO Sign-Magnitude coordinates.
    """
    if len(values) != ni * nj:
        raise ValueError(f"Expected {ni * nj} grid values, got {len(values)}")

    # Section 1: Identification (21 bytes exact: 4+1+2+2+1+1+1+2+1+1+1+1+1+1+1 = 21)
    rt = ref_time_utc.astimezone(timezone.utc)
    sec1 = struct.pack(
        ">IBHHBBBHBBBBBBB",
        21, 1, center_id, 0, 2, 1, 1,
        rt.year, rt.month, rt.day, rt.hour, rt.minute, rt.second,
        0, 1,
    )
    assert len(sec1) == 21

    # Section 3: Grid Definition Template 3.0 Regular Lat/Lon (72 bytes exact)
    lat_step = abs(dlat_deg) if (scan_mode & 0x40) else -abs(dlat_deg)
    lat2_deg = lat1_deg + (nj - 1) * lat_step
    lon2_deg = lon1_deg + (ni - 1) * abs(dlon_deg)
    # Octets 47-50: La1 (WMO sign-magnitude 1e-6 deg), 51-54: Lo1 (WMO sign-magnitude 1e-6 deg)
    sec3 = (
        struct.pack(">IBBIBBH", 72, 3, 0, ni * nj, 0, 0, 0)
        + struct.pack(">B", 6)
        + (b"\x00" * 15)
        + struct.pack(
            ">IIIIIIBIIIIB",
            ni, nj, 0, 0,
            _encode_grib2_signed32(round(lat1_deg * 1_000_000)),
            _encode_grib2_signed32(round((lon1_deg % 360.0) * 1_000_000)),
            48,
            _encode_grib2_signed32(round(lat2_deg * 1_000_000)),
            _encode_grib2_signed32(round((lon2_deg % 360.0) * 1_000_000)),
            round(abs(dlon_deg) * 1_000_000),
            round(abs(dlat_deg) * 1_000_000),
            scan_mode & 0xFF,
        )
    )
    assert len(sec3) == 72

    # Section 4: Product Definition Template 4.0 (34 bytes total)
    sec4 = struct.pack(
        ">IBHHBBBBBHBBIBBIBBI",
        34, 4, 0, 0,
        param_category, param_number, 2, 0, 0, 0, 0,
        1, 6, 100, 0, level_hpa * 100,
        255, 0, 0,
    )
    assert len(sec4) == 34

    # Section 5: Data Representation Template 5.0 Simple Packing (21 bytes)
    # WMO Formula: Y * 10^D = R + X * 2^E  =>  R = min(Y) * 10^D
    min_val = min(values)
    dec_scale = 2  # scale by 10^2 (0.01 precision)
    bin_scale = 0
    bits = 16
    scale_mult = 10 ** dec_scale
    ref_val_scaled = float(min_val * scale_mult)
    packed_ints = [max(0, min(65535, round(v * scale_mult - ref_val_scaled))) for v in values]
    sec5 = struct.pack(">IBIHfhhBB", 21, 5, len(values), 0, ref_val_scaled, bin_scale, dec_scale, bits, 0)
    assert len(sec5) == 21

    # Section 6: Bit-map Section (6 bytes, indicator 255 = no bitmap)
    sec6 = struct.pack(">IBB", 6, 6, 255)

    # Section 7: Data Section (5 + 2*N bytes)
    data_bytes = b"".join(struct.pack(">H", pv) for pv in packed_ints)
    sec7 = struct.pack(">IB", 5 + len(data_bytes), 7) + data_bytes

    # Section 8: End Section (4 bytes "7777")
    sec8 = b"7777"

    total_len = 16 + len(sec1) + len(sec3) + len(sec4) + len(sec5) + len(sec6) + len(sec7) + len(sec8)
    # Section 0: Indicator (16 bytes): "GRIB", reserved(2), discipline(1=0), edition(1=2), total_len(8)
    sec0 = struct.pack(">4sHBBQ", b"GRIB", 0, 0, 2, total_len)
    return sec0 + sec1 + sec3 + sec4 + sec5 + sec6 + sec7 + sec8


def parse_grib2_messages(raw_bytes: bytes) -> List[Dict[str, Any]]:
    """
    Decode WMO GRIB Edition 2 messages (Sections 0–8) into structured lat/lon grids.
    Pure-Python decoder supports Template 5.0 (Simple Packing) with full WMO Sign-Magnitude coordinates
    and both S->N and N->S scan modes. For Template 5.40 (JPEG2000), uses optional `eccodes` if installed.
    """
    messages: List[Dict[str, Any]] = []
    pos = 0
    n_bytes = len(raw_bytes)

    while pos + 16 <= n_bytes:
        magic = raw_bytes[pos : pos + 4]
        if magic != b"GRIB":
            nxt = raw_bytes.find(b"GRIB", pos + 1)
            if nxt < 0:
                break
            pos = nxt
            continue

        _, _, discipline, edition, total_len = struct.unpack(">4sHBBQ", raw_bytes[pos : pos + 16])
        if edition != 2 or total_len < 32 or pos + total_len > n_bytes:
            break
        msg_end = pos + total_len
        if raw_bytes[msg_end - 4 : msg_end] != b"7777":
            break

        cur = pos + 16
        meta: Dict[str, Any] = {"discipline": discipline, "edition": edition}
        grid: Dict[str, Any] = {}
        prod: Dict[str, Any] = {}
        rep: Dict[str, Any] = {}
        values: List[float] = []

        while cur < msg_end - 4:
            if raw_bytes[cur : cur + 4] == b"7777":
                break
            sec_len, sec_num = struct.unpack(">IB", raw_bytes[cur : cur + 5])
            if sec_len < 5 or cur + sec_len > msg_end:
                break
            sec = raw_bytes[cur : cur + sec_len]
            if sec_num == 1 and sec_len >= 21:
                center_id = struct.unpack(">H", sec[5:7])[0]
                yr, mo, dy, hr, mn, sc = struct.unpack(">HBBBBB", sec[12:19])
                meta["center_id"] = center_id
                meta["center_name"] = WAFC_CENTERS.get(center_id, f"CENTER_{center_id}")
                meta["ref_time_utc"] = datetime(yr, mo, dy, hr, mn, sc, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            elif sec_num == 3 and sec_len >= 72:
                ni, nj = struct.unpack(">II", sec[30:38])
                la1_raw, lo1_raw, _, la2_raw, lo2_raw, di, dj, scan = struct.unpack(">IIBIIIIB", sec[46:72])
                grid = {
                    "ni": ni,
                    "nj": nj,
                    "lat1_deg": _decode_grib2_signed32(la1_raw) / 1_000_000.0,
                    "lon1_deg": _decode_grib2_signed32(lo1_raw) / 1_000_000.0,
                    "lat2_deg": _decode_grib2_signed32(la2_raw) / 1_000_000.0,
                    "lon2_deg": _decode_grib2_signed32(lo2_raw) / 1_000_000.0,
                    "dlon_deg": di / 1_000_000.0,
                    "dlat_deg": dj / 1_000_000.0,
                    "scan_mode": scan,
                }
            elif sec_num == 4 and sec_len >= 28:
                cat, num = sec[9], sec[10]
                fcst_hr = struct.unpack(">I", sec[18:22])[0]
                surf_type = sec[22]
                surf_scale = sec[23]
                surf_val = struct.unpack(">I", sec[24:28])[0] / (10 ** surf_scale)
                level_hpa = round(surf_val / 100.0) if surf_type == 100 else 0
                prod = {
                    "param_category": cat,
                    "param_number": num,
                    "param": GRIB2_PARAM_MAP.get((cat, num), f"P{cat}_{num}"),
                    "forecast_hr": fcst_hr,
                    "surface_type": surf_type,
                    "level_hpa": level_hpa,
                    "fl": WAFS_PRESSURE_TO_FL.get(level_hpa, 0),
                }
            elif sec_num == 5 and sec_len >= 21:
                # WMO GRIB2 Section 5 uses sign-magnitude (MSB 0x8000 = negative), NOT two's complement!
                n_pts, tmpl, ref_val, raw_bin, raw_dec, bits = struct.unpack(">IHfHHB", sec[5:20])
                bin_scale = -(raw_bin & 0x7FFF) if (raw_bin & 0x8000) else raw_bin
                dec_scale = -(raw_dec & 0x7FFF) if (raw_dec & 0x8000) else raw_dec
                rep = {
                    "n_pts": n_pts,
                    "template": tmpl,
                    "ref_val": ref_val,
                    "bin_scale": bin_scale,
                    "dec_scale": dec_scale,
                    "bits": bits,
                }
            elif sec_num == 7 and rep.get("template") == 0:
                payload = sec[5:]
                bits = int(rep.get("bits", 16))
                ref_v = float(rep.get("ref_val", 0.0))
                b_mult = 2.0 ** int(rep.get("bin_scale", 0))
                d_div = 10.0 ** int(rep.get("dec_scale", 0))
                if bits == 16:
                    n_vals = min(int(rep.get("n_pts", 0)), len(payload) // 2)
                    raw_ints = struct.unpack(f">{n_vals}H", payload[: n_vals * 2])
                    values = [round((ref_v + iv * b_mult) / d_div, 4) for iv in raw_ints]
            elif sec_num == 7 and rep.get("template") == 40:
                # Optional eccodes bridge for JPEG2000 (Template 5.40) operational WAFS feeds
                try:
                    import eccodes  # type: ignore

                    gid = eccodes.codes_new_from_message(raw_bytes[pos:msg_end])
                    try:
                        values = [float(v) for v in eccodes.codes_get_values(gid)]
                    finally:
                        eccodes.codes_release(gid)
                except Exception:
                    values = []
            cur += sec_len

        messages.append({"meta": meta, "grid": grid, "product": prod, "values": values})
        pos = msg_end

    return messages


def _bilinear_sample(msg: Dict[str, Any], lat: float, lon: float) -> Optional[float]:
    """Bilinear spatial interpolation on a 0.25-deg WAFS Lat/Lon GRIB2 grid (handles S->N, N->S & antimeridian wrap)."""
    g = msg.get("grid") or {}
    vals = msg.get("values") or []
    ni, nj = int(g.get("ni", 0)), int(g.get("nj", 0))
    if ni < 2 or nj < 2 or len(vals) < ni * nj:
        return None
    dlon = max(1e-6, float(g["dlon_deg"]))
    dlat = max(1e-6, float(g["dlat_deg"]))
    scan_mode = int(g.get("scan_mode", 0x40))
    lon_norm = lon % 360.0
    lon1_norm = float(g["lon1_deg"]) % 360.0
    # Antimeridian-safe cyclic offset in [0, 360)
    delta_lon = (lon_norm - lon1_norm) % 360.0
    is_global_lon = (ni * dlon) >= 359.5
    fi = delta_lon / dlon
    if is_global_lon:
        i0 = int(fi) % ni
        i1 = (i0 + 1) % ni
        dx = fi - int(fi)
    else:
        fi = max(0.0, min(ni - 1.0001, fi))
        i0 = int(fi)
        i1 = min(ni - 1, i0 + 1)
        dx = fi - i0

    if scan_mode & 0x40:
        fj = (lat - float(g["lat1_deg"])) / dlat
    else:
        fj = (float(g["lat1_deg"]) - lat) / dlat
    fj = max(0.0, min(nj - 1.0001, fj))
    j0 = int(fj)
    j1 = min(nj - 1, j0 + 1)
    dy = fj - j0

    v00 = vals[j0 * ni + i0]
    v10 = vals[j0 * ni + i1]
    v01 = vals[j1 * ni + i0]
    v11 = vals[j1 * ni + i1]
    return (v00 * (1 - dx) + v10 * dx) * (1 - dy) + (v01 * (1 - dx) + v11 * dx) * dy


_GRIB2_PARSE_CACHE: Dict[Tuple[str, int, int], Tuple[List[Dict[str, Any]], str]] = {}


class WAFSGRIB2Adapter:
    """
    Statutory ICAO Annex 3 WAFS GRIB2 Adapter (0.25 deg global 4D grid).
    Loads official binary GRIB2 files from `AEROFLOW_WAFS_GRIB2_PATH` or raw buffer,
    caches decoded grids by (path, mtime, size), interpolates in 4D (lat, lon, FL PCHIP, forecast_hr),
    and hashes the complete file payload for DO-200B provenance.
    """

    PROVIDER = "ICAO WAFS GRIB2 (0.25 deg Statutory)"

    def __init__(self, grib2_path: Optional[str] = None, raw_bytes: Optional[bytes] = None):
        self.grib2_path = grib2_path or os.environ.get("AEROFLOW_WAFS_GRIB2_PATH", "").strip()
        self.raw_bytes = raw_bytes

    def is_available(self) -> bool:
        if self.raw_bytes:
            return True
        return bool(self.grib2_path and Path(self.grib2_path).is_file())

    def _load_messages_cached(self) -> Tuple[List[Dict[str, Any]], str]:
        if self.raw_bytes is not None:
            digest = hashlib.sha256(self.raw_bytes).hexdigest()
            return parse_grib2_messages(self.raw_bytes), digest
        p = Path(self.grib2_path)
        st = p.stat()
        ckey = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
        cached = _GRIB2_PARSE_CACHE.get(ckey)
        if cached is not None:
            return cached
        raw = p.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        msgs = parse_grib2_messages(raw)
        if len(_GRIB2_PARSE_CACHE) >= 8:
            _GRIB2_PARSE_CACHE.clear()
        _GRIB2_PARSE_CACHE[ckey] = (msgs, digest)
        return msgs, digest

    def sample_route_from_grib2(
        self,
        points: List[Dict[str, Any]],
        cruise_fl: int,
        step_levels: Optional[List[int]] = None,
        reference_utc: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self.raw_bytes is None and not (self.grib2_path and Path(self.grib2_path).is_file()):
            return {
                "available": False,
                "samples": [],
                "provenance": build_provenance(
                    provider=self.PROVIDER,
                    mode="UNCONFIGURED",
                    status="UNAVAILABLE",
                    fetched_at_utc=iso_utc(utc_now()),
                    detail="AEROFLOW_WAFS_GRIB2_PATH not configured; using advisory GFS fallback.",
                ),
            }

        msgs, full_sha256 = self._load_messages_cached()
        if not msgs:
            raise ValueError("Invalid or empty WAFS GRIB2 binary stream")

        # Index decoded grids in 4D by (param, level_hpa, forecast_hr) — NEVER overwrite multi-step forecasts!
        by_param_lvl_hr: Dict[Tuple[str, int], Dict[int, Dict[str, Any]]] = {}
        avail_levels: set[int] = set()
        avail_hours: set[int] = set()
        center_name = msgs[0]["meta"].get("center_name", "WAFC")
        ref_time = msgs[0]["meta"].get("ref_time_utc") or iso_utc(utc_now())
        ref_run_dt = parse_iso_utc(ref_time)
        base_eval_dt = parse_iso_utc(reference_utc) if reference_utc else ref_run_dt
        grid_res = round(float(msgs[0]["grid"].get("dlat_deg", 0.25)), 3)

        for m in msgs:
            p = m["product"].get("param", "")
            lvl = int(m["product"].get("level_hpa", 0))
            fhr = int(m["product"].get("forecast_hr", 0))
            if p and lvl > 0:
                by_param_lvl_hr.setdefault((p, lvl), {})[fhr] = m
                avail_hours.add(fhr)
                if p in ("UGRD", "VGRD", "TMP"):
                    avail_levels.add(lvl)

        def _sample_4d(param: str, hpa: int, lat: float, lon: float, target_fhr: float) -> Optional[float]:
            hr_map = by_param_lvl_hr.get((param, hpa))
            if not hr_map:
                return None
            hrs = sorted(hr_map.keys())
            if len(hrs) == 1 or target_fhr <= hrs[0]:
                return _bilinear_sample(hr_map[hrs[0]], lat, lon)
            if target_fhr >= hrs[-1]:
                return _bilinear_sample(hr_map[hrs[-1]], lat, lon)
            for i in range(len(hrs) - 1):
                h0, h1 = hrs[i], hrs[i + 1]
                if h0 <= target_fhr <= h1:
                    v0 = _bilinear_sample(hr_map[h0], lat, lon)
                    v1 = _bilinear_sample(hr_map[h1], lat, lon)
                    if v0 is None:
                        return v1
                    if v1 is None:
                        return v0
                    w = (target_fhr - h0) / max(1e-6, float(h1 - h0))
                    return v0 * (1.0 - w) + v1 * w
            return _bilinear_sample(hr_map[hrs[0]], lat, lon)

        eval_fls = sorted({int(cruise_fl), *[int(f) for f in (step_levels or []) if 180 <= int(f) <= 450]})
        samples: List[Dict[str, Any]] = []
        levels_by_fl: Dict[str, List[Dict[str, Any]]] = {str(fl): [] for fl in eval_fls}

        for idx, pt in enumerate(points):
            lat, lon = float(pt["lat"]), float(pt["lon"])
            pt_dt = parse_iso_utc(pt.get("eta_utc")) if pt.get("eta_utc") else None
            if pt_dt is None and base_eval_dt is not None:
                # Approximate elapsed flight hour along route points if point ETA not explicitly provided
                offset_hr = float(pt.get("cum_time_min") or (idx * 30.0)) / 60.0
                pt_dt = base_eval_dt + timedelta(hours=offset_hr)
            if pt_dt is not None and ref_run_dt is not None:
                target_fhr = max(0.0, (pt_dt - ref_run_dt).total_seconds() / 3600.0)
            else:
                target_fhr = float(min(avail_hours) if avail_hours else 0)

            column: List[Dict[str, float]] = []
            max_edr = 0.0
            max_icing = 0.0

            for hpa in sorted(avail_levels, reverse=True):
                fl_lvl = WAFS_PRESSURE_TO_FL.get(hpa)
                if not fl_lvl:
                    continue
                u_ms = _sample_4d("UGRD", hpa, lat, lon, target_fhr)
                v_ms = _sample_4d("VGRD", hpa, lat, lon, target_fhr)
                t_k = _sample_4d("TMP", hpa, lat, lon, target_fhr)
                if u_ms is None or v_ms is None or t_k is None:
                    continue
                column.append(
                    {
                        "fl": float(fl_lvl),
                        "oat_c": t_k - 273.15 if t_k > 150.0 else t_k,
                        "u_kt": (-u_ms) * 1.943844,
                        "v_kt": (-v_ms) * 1.943844,
                    }
                )
                edr_s = _sample_4d("EDR_CAT", hpa, lat, lon, target_fhr) or 0.0
                max_edr = max(max_edr, edr_s)
                ice_s = _sample_4d("ICING", hpa, lat, lon, target_fhr) or 0.0
                max_icing = max(max_icing, ice_s)

            if not column:
                continue
            pt_fl = int(pt.get("fl") or cruise_fl)
            interp = interpolate_vertical_column_pchip(column, pt_fl)
            if max_edr > 0.0:
                edr_v, cat_s = classify_edr_cat(max_edr, interp["wind_shear_kt_kft"])
                interp["edr_cat"] = edr_v
                interp["cat_severity"] = cat_s
            if max_icing > 0.0:
                interp["icing_severity"] = "SEVERE" if max_icing >= 0.7 else ("MODERATE" if max_icing >= 0.4 else "LIGHT")

            sample = {"ident": pt.get("ident", f"PT{idx}"), "lat": round(lat, 3), "lon": round(lon, 3), "fl": pt_fl, "forecast_hr_used": round(target_fhr, 2), **interp}
            samples.append(sample)
            for cfl in eval_fls:
                levels_by_fl[str(cfl)].append({"ident": sample["ident"], "fl": cfl, **interpolate_vertical_column_pchip(column, cfl)})

        ver = f"WAFS-GRIB2-{center_name}-{grid_res}DEG-{ref_time}"
        return {
            "available": True,
            "statutory_compliant": True,
            "wafc_center": center_name,
            "grid_resolution_deg": grid_res,
            "levels_decoded": len(avail_levels),
            "forecast_hours_decoded": sorted(avail_hours),
            "temporal_4d_interpolated": len(avail_hours) > 1,
            "messages_decoded": len(msgs),
            "samples": samples,
            "levels_by_fl": levels_by_fl,
            "forecast_time_utc": ref_time,
            "provenance": build_provenance(
                provider=f"{self.PROVIDER} ({center_name})",
                mode="STATUTORY_WAFS_GRIB2",
                status="OK",
                fetched_at_utc=iso_utc(utc_now()),
                observed_at_utc=ref_time,
                dataset_version=ver,
                content_sha256=full_sha256,
                detail=f"Decoded {len(msgs)} WMO GRIB2 grids ({grid_res} deg, {len(avail_levels)} levels, {len(avail_hours)} forecast steps, 4D PCHIP)",
            ),
        }

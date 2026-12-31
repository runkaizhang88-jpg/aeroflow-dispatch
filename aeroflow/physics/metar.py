"""
Strict fail-closed ICAO METAR/TAF parser, timestamp/freshness validator,
and runway surface wind vector decomposition.

Safety invariant:
Malformed, empty, ICAO-mismatched, missing-timestamp, or expired weather data MUST NOT
silently default to CAVOK/VMC. It returns explicit validation errors and conservative
fail-closed minima (vis_m=0, ceiling_m=0) so the ReleaseGate enforces NO-GO.
"""

from __future__ import annotations

import calendar
import hashlib
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, parse_iso_utc, utc_now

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
    "-SHRA": {"desc": "Light Rain Showers", "wet": True, "ts": False, "icing": False},
    "+SHRA": {"desc": "Heavy Rain Showers", "wet": True, "ts": False, "icing": False},
    "DZ": {"desc": "Drizzle", "wet": True, "ts": False, "icing": False},
    "-DZ": {"desc": "Light Drizzle", "wet": True, "ts": False, "icing": False},
    "FZRA": {"desc": "Freezing Rain", "wet": True, "ts": False, "icing": True},
    "FZDZ": {"desc": "Freezing Drizzle", "wet": True, "ts": False, "icing": True},
    "+SN": {"desc": "Heavy Snow", "wet": True, "ts": False, "icing": True},
    "SN": {"desc": "Snow", "wet": True, "ts": False, "icing": True},
    "-SN": {"desc": "Light Snow", "wet": True, "ts": False, "icing": True},
    "SHSN": {"desc": "Snow Showers", "wet": True, "ts": False, "icing": True},
    "SHRASN": {"desc": "Rain & Snow Showers", "wet": True, "ts": False, "icing": True},
    "SNRA": {"desc": "Snow & Rain Mix", "wet": True, "ts": False, "icing": True},
    "VCSH": {"desc": "Showers in Vicinity", "wet": False, "ts": False, "icing": False},
    "BLSN": {"desc": "Blowing Snow", "wet": True, "ts": False, "icing": True},
    "DRSN": {"desc": "Drifting Snow", "wet": True, "ts": False, "icing": True},
    "FG": {"desc": "Fog", "wet": False, "ts": False, "icing": False},
    "BCFG": {"desc": "Patches of Fog", "wet": False, "ts": False, "icing": False},
    "PRFG": {"desc": "Partial Fog", "wet": False, "ts": False, "icing": False},
    "MIFG": {"desc": "Shallow Fog", "wet": False, "ts": False, "icing": False},
    "FZFG": {"desc": "Freezing Fog", "wet": False, "ts": False, "icing": True},
    "BR": {"desc": "Mist", "wet": False, "ts": False, "icing": False},
    "HZ": {"desc": "Haze", "wet": False, "ts": False, "icing": False},
    "SQ": {"desc": "Squalls", "wet": False, "ts": True, "icing": False},
    "SS": {"desc": "Sandstorm", "wet": False, "ts": False, "icing": False},
    "DS": {"desc": "Duststorm", "wet": False, "ts": False, "icing": False},
    "SA": {"desc": "Sand", "wet": False, "ts": False, "icing": False},
    "DU": {"desc": "Widespread Dust", "wet": False, "ts": False, "icing": False},
}

SM_TO_M = 1609.34


def compute_runway_wind_components(
    runway_hdg_deg: float,
    wind_dir_deg: Optional[int],
    wind_speed_kt: int,
    gust_kt: Optional[int] = None,
    wind_variable: bool = False,
) -> Dict[str, Any]:
    """Decompose surface wind into runway headwind/tailwind and crosswind components."""
    if wind_dir_deg is None or wind_speed_kt <= 0:
        peak_vrb = float(max(wind_speed_kt, gust_kt or 0)) if (wind_variable and wind_speed_kt > 0) else 0.0
        # ICAO conservative accountability for VRB wind: grant ZERO headwind credit and assume full speed
        # may act as worst-case tailwind or crosswind during takeoff/landing roll.
        vrb_spd = float(wind_speed_kt) if (wind_variable and wind_speed_kt > 0) else 0.0
        return {
            "headwind_kt": 0.0,
            "tailwind_kt": round(vrb_spd, 1),
            "crosswind_kt": round(vrb_spd, 1),
            "peak_crosswind_kt": round(peak_vrb, 1),
            "wind_variable": bool(wind_variable),
            "variable_uncertainty_kt": round(peak_vrb, 1),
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
        "wind_variable": False,
        "variable_uncertainty_kt": 0.0,
    }


def resolve_metar_timestamp(ddhhmmz: str, reference_utc: datetime) -> Optional[datetime]:
    """Resolve ICAO DDHHMMZ observation timestamp relative to reference_utc (handles month rollover)."""
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{2})Z", ddhhmmz)
    if not m:
        return None
    day, hour, minute = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    ref = reference_utc.astimezone(timezone.utc)
    candidates: List[datetime] = []
    for month_offset in (-1, 0, 1):
        year = ref.year
        month = ref.month + month_offset
        if month < 1:
            month = 12
            year -= 1
        elif month > 12:
            month = 1
            year += 1
        max_day = calendar.monthrange(year, month)[1]
        if day <= max_day:
            candidates.append(datetime(year, month, day, hour, minute, tzinfo=timezone.utc))

    if not candidates:
        return None
    return min(candidates, key=lambda dt: abs((dt - ref).total_seconds()))


def _parse_visibility_m(tokens: List[str], full_text: str) -> Optional[int]:
    if "CAVOK" in tokens:
        return 9999
    # Metric 4-digit visibility token (excluding QNH/time/runway-range)
    for idx, tok in enumerate(tokens):
        if re.fullmatch(r"\d{4}", tok):
            val = int(tok)
            if 0 <= val <= 9999:
                return val
        if re.fullmatch(r"\d{4}[NSEW]{1,2}", tok):
            return int(tok[:4])
    # Statute miles (US/Canada METARs like 10SM, P6SM, 3SM, 1 1/2SM, 1/2SM)
    sm_mixed = re.search(r"\b(\d+)\s+(\d+)/(\d+)SM\b", full_text)
    if sm_mixed:
        miles = int(sm_mixed.group(1)) + int(sm_mixed.group(2)) / max(int(sm_mixed.group(3)), 1)
        return min(9999, round(miles * SM_TO_M))
    sm_frac = re.search(r"\b(\d+)/(\d+)SM\b", full_text)
    if sm_frac:
        miles = int(sm_frac.group(1)) / max(int(sm_frac.group(2)), 1)
        return min(9999, round(miles * SM_TO_M))
    sm_int = re.search(r"\bP?(\d+)SM\b", full_text)
    if sm_int:
        return min(9999, round(int(sm_int.group(1)) * SM_TO_M))
    return None


def parse_metar(
    raw_text: str,
    role: str,
    runway_hdg_deg: Optional[float] = None,
    expected_icao: Optional[str] = None,
    reference_utc: Optional[datetime] = None,
    max_age_min: int = 90,
    explicit_observed_utc: Optional[str] = None,
    provenance_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Parse and strictly validate an ICAO METAR/SPECI report.

    Returns fail-closed status ('VALID' | 'EXPIRED' | 'INVALID') alongside full provenance.
    """
    ref = (reference_utc or utc_now()).astimezone(timezone.utc)
    text = " ".join((raw_text or "").strip().upper().split())
    # Strip RMK AND TREND (TEMPO/BECMG/NOSIG) tail before scanning core METAR observation groups
    no_rmk = re.split(r"\bRMK\b", text, maxsplit=1)[0].strip() if text else ""
    trend_split = re.split(r"\b(TEMPO|BECMG|NOSIG)\b", no_rmk, maxsplit=1) if no_rmk else [""]
    main_text = trend_split[0].strip()
    trend_raw = "".join(trend_split[1:]).strip() if len(trend_split) > 1 else None
    tokens = main_text.split(" ") if main_text else []
    errors: List[str] = []

    if not text:
        errors.append("EMPTY_REPORT")

    # 1. Station ICAO
    icao = "UNKN"
    skip_words = {"METAR", "SPECI", "TAF", "AMD", "COR", "AUTO", "NIL"}
    for tok in tokens:
        if tok in skip_words:
            continue
        if re.fullmatch(r"[A-Z]{4}", tok):
            icao = tok
            break

    if icao == "UNKN":
        errors.append("MISSING_ICAO")
    elif expected_icao and icao != expected_icao.upper():
        errors.append(f"ICAO_MISMATCH (got {icao}, expected {expected_icao.upper()})")

    # 2. Observation timestamp & freshness check
    obs_dt = parse_iso_utc(explicit_observed_utc) if explicit_observed_utc else None
    ts_token = None
    for tok in tokens:
        if re.fullmatch(r"\d{6}Z", tok):
            ts_token = tok
            if obs_dt is None:
                obs_dt = resolve_metar_timestamp(tok, ref)
            break

    age_min: Optional[float] = None
    is_expired = False
    is_future = False
    if obs_dt is None:
        errors.append("MISSING_OR_INVALID_TIMESTAMP")
    else:
        age_min = round((ref - obs_dt).total_seconds() / 60.0, 1)
        if age_min > max_age_min:
            is_expired = True
            errors.append(f"STALE_WEATHER ({age_min:.0f}m > {max_age_min}m limit)")
        elif age_min < -15.0:
            is_future = True
            errors.append(f"FUTURE_TIMESTAMP ({age_min:.0f}m ahead of reference UTC)")

    # 3. Surface wind (required for valid METAR)
    wind_dir_deg: Optional[int] = None
    wind_dir_str = "MISSING"
    wind_kt = 0
    gust_kt: Optional[int] = None
    wm = re.search(r"\b(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)\b", main_text)
    if wm:
        wdir, wspd, wgust, unit = wm.groups()
        wind_dir_str = wdir
        if wdir != "VRB":
            wind_dir_deg = int(wdir)
        scale = 1.94384 if unit == "MPS" else 1.0
        wind_kt = round(int(wspd) * scale)
        if wgust:
            gust_kt = round(int(wgust) * scale)
    else:
        errors.append("MISSING_WIND_GROUP")

    # 4. Visibility & CAVOK (required — NO silent fallback to 9999m! Parsed strictly from pre-RMK body)
    cavok = "CAVOK" in tokens
    parsed_vis = _parse_visibility_m(tokens, main_text)
    if parsed_vis is None:
        errors.append("MISSING_VISIBILITY")
        vis_m = 0  # Fail-closed conservative value
    else:
        vis_m = parsed_vis

    # 5. Clouds / Ceiling
    ceiling_ft: Optional[int] = None
    clouds: List[str] = []
    if cavok:
        clouds.append("CAVOK")
    else:
        for m in re.finditer(r"\b(FEW|SCT|BKN|OVC|VV)(\d{3})(CB|TCU)?\b", main_text):
            cov, h_str, cb = m.groups()
            h_ft = int(h_str) * 100
            clouds.append(f"{cov}{h_str}{cb or ''}")
            if cov in ("BKN", "OVC", "VV"):
                if ceiling_ft is None or h_ft < ceiling_ft:
                    ceiling_ft = h_ft
        for clr_tok in ("NSC", "NCD", "SKC", "CLR"):
            if clr_tok in tokens:
                clouds.append(clr_tok)

    # Determine status before applying fail-closed floors
    structural_errors = [e for e in errors if not e.startswith("STALE_WEATHER")]
    is_valid_format = len(structural_errors) == 0 and not is_future
    if not is_valid_format:
        data_status = "INVALID"
    elif is_expired:
        data_status = "EXPIRED"
    else:
        data_status = "VALID"

    # Fail-closed defense-in-depth: expired or invalid observations NEVER expose CAVOK/VMC minima
    if data_status != "VALID":
        vis_m = 0
        ceiling_m = 0
    else:
        ceiling_m = round(ceiling_ft * 0.3048) if ceiling_ft is not None else 3000

    # 6. Temperature / Dewpoint & QNH
    temp_c = 15
    dew_c = 8
    td = re.search(r"\b(M?\d{2})/(M?\d{2})\b", main_text)
    if td:
        t_s, d_s = td.groups()
        temp_c = -int(t_s[1:]) if t_s.startswith("M") else int(t_s)
        dew_c = -int(d_s[1:]) if d_s.startswith("M") else int(d_s)

    qnh_hpa = 1013
    qm = re.search(r"\bQ(\d{4})\b", main_text)
    am = re.search(r"\bA(\d{4})\b", main_text)
    if qm:
        qnh_hpa = int(qm.group(1))
    elif am:
        qnh_hpa = round((int(am.group(1)) / 100.0) * 33.8639)

    # 7. ICAO Annex 3 Compound Weather Phenomena Grammar (+FZRA, +TSGR, -RASN, +SHRASN, VCTS, etc.)
    _icao_wx_re = re.compile(
        r"^([+-]|VC)?(MI|PR|BC|DR|BL|SH|TS|FZ)?((?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)+)$"
    )
    phenomena: List[str] = []
    is_wet = False
    has_ts = False
    has_icing = False
    for tok in tokens:
        if tok in skip_words or tok == icao or tok in ("CAVOK", "NOSIG", "NSC", "NCD", "SKC", "CLR"):
            continue
        if tok in WX_CODES:
            info = WX_CODES[tok]
            phenomena.append(tok)
            is_wet = is_wet or info["wet"]
            has_ts = has_ts or info["ts"]
            has_icing = has_icing or info["icing"]
            continue
        m_wx = _icao_wx_re.fullmatch(tok)
        if m_wx:
            inten, desc, body_wx = m_wx.group(1) or "", m_wx.group(2) or "", m_wx.group(3) or ""
            # Avoid matching plain 4-letter ICAO/words with no weather semantics
            parts = [body_wx[i : i + 2] for i in range(0, len(body_wx), 2)]
            if not inten and not desc and len(parts) == 1 and parts[0] not in ("RA", "DZ", "SN", "SG", "PL", "GR", "GS", "FG", "BR", "HZ", "SQ", "FC", "SS", "DS", "VA"):
                continue
            phenomena.append(tok)
            if desc == "TS" or "SQ" in parts or "FC" in parts:
                has_ts = True
            if inten != "VC" and any(p in ("RA", "DZ", "SN", "SG", "PL", "GR", "GS", "UP") for p in parts):
                is_wet = True
            if desc == "FZ" or any(p in ("SN", "SG", "PL", "IC", "GR", "GS") for p in parts):
                has_icing = True
    if any("CB" in c for c in clouds):
        has_ts = True
    if is_wet and temp_c <= 2:
        has_icing = True

    # 7b. Multi-segment Runway Visual Range (RVR: e.g., R36L/0550N, R18R/0400V0800U, R04R/2400FT)
    rvr_reports: List[Dict[str, Any]] = []
    for rm in re.finditer(r"\bR(\d{2}[LRC]?)/([MP]?)(\d{4})(?:V([MP]?)(\d{4}))?(FT)?([UDN]?)\b", main_text):
        rwy_id = rm.group(1)
        val1 = int(rm.group(3))
        is_ft = bool(rm.group(6))
        rvr_m = round(val1 * 0.3048) if is_ft else val1
        rvr_reports.append({"runway": rwy_id, "rvr_m": rvr_m, "trend": rm.group(7) or "N", "raw": rm.group(0)})
    lowest_rvr_m = min((r["rvr_m"] for r in rvr_reports), default=None)

    wind_variable = wind_dir_str == "VRB"
    wind_components = (
        compute_runway_wind_components(runway_hdg_deg, wind_dir_deg, wind_kt, gust_kt, wind_variable=wind_variable)
        if runway_hdg_deg is not None
        else {
            "headwind_kt": 0.0,
            "tailwind_kt": 0.0,
            "crosswind_kt": 0.0,
            "peak_crosswind_kt": 0.0,
            "wind_variable": wind_variable,
            "variable_uncertainty_kt": float(max(wind_kt, gust_kt or 0)) if wind_variable else 0.0,
        }
    )

    expires_iso = iso_utc(obs_dt + timedelta(minutes=max_age_min)) if obs_dt else None
    raw_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else "EMPTY"
    prov_base = provenance_meta or {}
    provenance = build_provenance(
        provider=str(prov_base.get("provider", "manual_metar")),
        mode=str(prov_base.get("mode", "MANUAL")),
        status=data_status,
        fetched_at_utc=prov_base.get("fetched_at_utc") or iso_utc(ref),
        observed_at_utc=iso_utc(obs_dt),
        expires_at_utc=expires_iso,
        dataset_version=str(prov_base.get("dataset_version") or f"METAR-{ts_token or 'NOTS'}-{raw_sha[:6]}"),
        content_sha256=raw_sha,
        detail="; ".join(errors) if errors else "Validated ICAO observation",
    )

    return {
        "role": role,
        "icao": icao,
        "expected_icao": expected_icao,
        "raw": text,
        "data_status": data_status,
        "is_valid": data_status == "VALID",
        "is_expired": is_expired,
        "validation_errors": errors,
        "observed_at_utc": iso_utc(obs_dt),
        "expires_at_utc": expires_iso,
        "age_min": age_min,
        "max_age_min": max_age_min,
        "cavok": cavok,
        "vis_m": vis_m,
        "rvr_reports": rvr_reports,
        "lowest_rvr_m": lowest_rvr_m,
        "ceiling_ft": ceiling_ft if (ceiling_ft is not None and is_valid_format) else (0 if not is_valid_format else 9999),
        "ceiling_m": ceiling_m,
        "wind_dir": wind_dir_str,
        "wind_dir_deg": wind_dir_deg,
        "wind_variable": wind_variable,
        "wind_kt": wind_kt,
        "gust_kt": gust_kt,
        "wind_components": wind_components,
        "temp_c": temp_c,
        "dew_c": dew_c,
        "qnh_hpa": qnh_hpa,
        "clouds": clouds or (["INVALID"] if not is_valid_format else ["NSC"]),
        "phenomena": phenomena,
        "is_wet_runway": is_wet,
        "has_thunderstorm": has_ts,
        "has_icing_risk": has_icing,
        "trend_raw": trend_raw,
        "provenance": provenance,
    }

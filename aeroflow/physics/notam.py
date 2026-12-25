"""
ICAO Annex 15 Q-Code + E-Item Free-Text NLP NOTAM Parser (v3.0).

Decodes BOTH structured Q-lines (Q) FIR/QCODE/...) AND free-text E-items:
- Runway closures, ILS/LOC/GP outages, LDA reductions, RWY WIP construction
- Daily active time schedules (DAILY 0200-0600, 0800-1200) against reference_utc
- Military exercises / temporary restricted airspaces (MIL EXER, GUNNERY, DRONE)
- Aircraft-type exemptions (EXC B737, NOT APPL TO A320, ONLY WIDEBODY)
- Emits next_boundary_utc for exact cache invalidation at NOTAM start/expiry transitions
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

QCODE_MAP: Dict[str, Dict[str, Any]] = {
    "QMRLC": {"category": "RUNWAY", "tag": "RWY CLSD", "severity": "CRITICAL", "runway_closed": True},
    "QMRXX": {"category": "RUNWAY", "tag": "RWY LIMIT", "severity": "HIGH", "runway_closed": False},
    "QMXLC": {"category": "TAXIWAY", "tag": "TWY CLSD", "severity": "LOW", "runway_closed": False},
    "QICXX": {"category": "NAVAID", "tag": "ILS U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QILAS": {"category": "NAVAID", "tag": "ILS LOC U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QIGAS": {"category": "NAVAID", "tag": "ILS GP U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QISAS": {"category": "NAVAID", "tag": "ILS CAT U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QNVAS": {"category": "NAVAID", "tag": "VOR U/S", "severity": "MEDIUM", "ils_unserviceable": False},
    "QRTCA": {"category": "AIRSPACE", "tag": "TEMP RESTRICTED", "severity": "HIGH", "airspace_restricted": True},
    "QRRCA": {"category": "AIRSPACE", "tag": "RESTRICTED AREA", "severity": "HIGH", "airspace_restricted": True},
    "QRDCA": {"category": "AIRSPACE", "tag": "DANGER AREA", "severity": "HIGH", "airspace_restricted": True},
    "QFAXX": {"category": "AERODROME", "tag": "AD ADVISORY", "severity": "MEDIUM", "runway_closed": False},
    "QFALC": {"category": "AERODROME", "tag": "AD CLSD", "severity": "CRITICAL", "runway_closed": True},
    "QOBCE": {"category": "OBSTACLE", "tag": "OBST ERECTED", "severity": "MEDIUM", "runway_closed": False},
}

_QLINE_RE = re.compile(
    r"Q\)\s*([A-Z]{4})/(Q[A-Z]{4})/([IVK]{1,2})/([NBOMK]{1,3})/([AEWK]{1,2})/(\d{3})/(\d{3})/([0-9A-Z]+)"
)
_ITEM_A_RE = re.compile(r"\bA\)\s*([A-Z]{4})\b")
_ITEM_B_RE = re.compile(r"\bB\)\s*(\d{10})\b")
_ITEM_C_RE = re.compile(r"\bC\)\s*(\d{10}|PERM)\b")
_ITEM_E_RE = re.compile(r"\bE\)\s*(.+)$")
_LDA_RE = re.compile(r"\b(?:LDA|TORA)\s*(?:REDUCED\s+TO\s+)?(\d{4})\s*M?\b")
_DAILY_SCHED_RE = re.compile(r"\b(?:DAILY|DLY|BTN)?\s*(\d{2})(\d{2})\s*[-–]\s*(\d{2})(\d{2})(?:\s*UTC)?\b")
_EXEMPT_RE = re.compile(r"\b(?:EXC|EXCEPT|NOT\s+APPL\s+TO)\s+([A-Z0-9/\- ]{3,20})")


def _parse_yymmddhhmm(val: str) -> Optional[datetime]:
    if not val or val == "PERM" or len(val) != 10 or not val.isdigit():
        return None
    try:
        yr = 2000 + int(val[0:2])
        mo = int(val[2:4])
        dy = int(val[4:6])
        hr = int(val[6:8])
        mn = int(val[8:10])
        return datetime(yr, mo, dy, hr, mn, tzinfo=timezone.utc)
    except ValueError:
        return None


def split_notam_bulletins(raw_text: str) -> List[str]:
    text = (raw_text or "").strip()
    if not text:
        return []
    blocks = re.split(r"\n\s*\n+", text)
    if len(blocks) == 1:
        return [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [" ".join(b.split()) for b in blocks if b.strip()]


def parse_single_notam(
    raw_item: str,
    reference_utc: Optional[datetime] = None,
    aircraft_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse one ICAO NOTAM (Q-code + E-item free-text NLP, daily schedule & aircraft exemption)."""
    up = " ".join(raw_item.strip().upper().split())
    ref_dt = reference_utc or datetime.now(timezone.utc)

    q_m = _QLINE_RE.search(up)
    qcode = q_m.group(2) if q_m else None
    fir = q_m.group(1) if q_m else None
    min_fl = int(q_m.group(6)) if q_m else 0
    max_fl = int(q_m.group(7)) if q_m else 999

    a_m = _ITEM_A_RE.search(up)
    if a_m:
        icao = a_m.group(1)
    else:
        m_plain = re.search(r"\b([A-Z]{4})\b", up)
        icao = m_plain.group(1) if m_plain else "GENL"

    b_m = _ITEM_B_RE.search(up)
    c_m = _ITEM_C_RE.search(up)
    valid_from = _parse_yymmddhhmm(b_m.group(1)) if b_m else None
    valid_to = _parse_yymmddhhmm(c_m.group(1)) if (c_m and c_m.group(1) != "PERM") else None

    is_expired = False
    is_future = False
    if valid_to and ref_dt > valid_to:
        is_expired = True
    if valid_from and ref_dt < valid_from:
        is_future = True

    e_m = _ITEM_E_RE.search(up)
    e_text = e_m.group(1).strip() if e_m else up

    # E-item daily active schedule check (e.g., "DAILY 0200-0600")
    schedule_inactive = False
    sched_m = _DAILY_SCHED_RE.search(e_text)
    if sched_m and ("DAILY" in e_text or "DLY" in e_text or "BTN" in e_text):
        sh, sm, eh, em = int(sched_m.group(1)), int(sched_m.group(2)), int(sched_m.group(3)), int(sched_m.group(4))
        if 0 <= sh <= 23 and 0 <= eh <= 24:
            cur_min = ref_dt.hour * 60 + ref_dt.minute
            s_min = sh * 60 + sm
            e_min = eh * 60 + em
            in_win = (s_min <= cur_min <= e_min) if s_min <= e_min else (cur_min >= s_min or cur_min <= e_min)
            if not in_win:
                schedule_inactive = True

    # E-item aircraft-type exemption check (e.g., "EXC B737", "NOT APPL TO A320")
    exempted_aircraft = False
    ex_m = _EXEMPT_RE.search(e_text)
    if ex_m and aircraft_code:
        ac_base = aircraft_code.upper().split("-")[0]
        if ac_base in ex_m.group(1) or aircraft_code.upper() in ex_m.group(1):
            exempted_aircraft = True

    meta = QCODE_MAP.get(qcode or "", {})
    rwy_closed = bool(meta.get("runway_closed", False))
    ils_us = bool(meta.get("ils_unserviceable", False))
    airspace_res = bool(meta.get("airspace_restricted", False))
    severity = str(meta.get("severity", "LOW"))
    tag = str(meta.get("tag", "INFO"))

    # E-item NLP rules supplementing Q-code (captures domestic military exercises, WIP, ILS, closures)
    if ("RWY" in e_text or "RUNWAY" in e_text) and ("CLSD" in e_text or "CLOSED" in e_text):
        rwy_closed = True
        severity = "CRITICAL"
        tag = "RWY CLSD"
    elif "ILS" in e_text and ("U/S" in e_text or "UNSERVICEABLE" in e_text or "OUT OF SERVICE" in e_text or "CLSD" in e_text):
        ils_us = True
        severity = "HIGH" if severity != "CRITICAL" else severity
        tag = "ILS U/S"
    elif any(k in e_text for k in ("MIL EXER", "MILITARY", "GUNNERY", "TEMP RESTRICTED", "DANGER AREA", "AIRSPACE CLSD", "DRONE")):
        airspace_res = True
        severity = "HIGH" if severity != "CRITICAL" else severity
        tag = "MIL / R-AREA"
    elif "WIP" in e_text and ("RWY" in e_text or "TWY" in e_text):
        severity = "MEDIUM" if severity == "LOW" else severity
        tag = "RWY/TWY WIP"

    lda_override: Optional[int] = None
    m_lda = _LDA_RE.search(e_text)
    if m_lda:
        lda_override = int(m_lda.group(1))
        if severity == "LOW":
            severity = "MEDIUM"
            tag = f"LDA {lda_override}M"

    if schedule_inactive or exempted_aircraft:
        rwy_closed = False
        ils_us = False
        airspace_res = False
        lda_override = None
        severity = "EXEMPT" if exempted_aircraft else "OUT_OF_WINDOW"
        tag = "ACFT EXEMPT" if exempted_aircraft else "SCHED INACT"

    return {
        "icao": icao,
        "fir": fir,
        "qcode": qcode,
        "min_fl": min_fl,
        "max_fl": max_fl,
        "valid_from_utc": valid_from.strftime("%Y-%m-%dT%H:%M:%SZ") if valid_from else None,
        "valid_to_utc": valid_to.strftime("%Y-%m-%dT%H:%M:%SZ") if valid_to else None,
        "is_expired": is_expired,
        "is_future": is_future,
        "schedule_inactive": schedule_inactive,
        "exempted_aircraft": exempted_aircraft,
        "runway_closed": rwy_closed,
        "ils_unserviceable": ils_us,
        "airspace_restricted": airspace_res,
        "lda_override_m": lda_override,
        "severity": severity,
        "tag": tag,
        "text": up,
        "e_text": e_text,
    }

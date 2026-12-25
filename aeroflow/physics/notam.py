"""
ICAO Annex 15 Q-Code & Structured NOTAM Parser.

Supports both full ICAO multi-line NOTAM format (Q)/A)/B)/C)/D)/E)) and compact single-line
operational bulletins, decoding standard 5-letter Q-codes:
- QMRLC / QMRLT : Runway Closed / Limited
- QMRXX         : Runway operational restriction (LDA/TORA reduction)
- QICXX / QILAS / QILCS / QIGAS : ILS / Localizer / Glideslope Unserviceable
- QPIXX / QPICH : Instrument Approach Procedure Unserviceable / Minima Raised
- QRTCA / QRRCA / QRDCA : Temporary Restricted / Danger Area Activated
- QNVAS / QNMAS : VOR / DME Unserviceable
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

QCODE_MAP: Dict[str, Dict[str, str]] = {
    "QMRLC": {"category": "RUNWAY_CLOSED", "severity": "CRITICAL", "tag": "RWY CLSD (QMRLC)"},
    "QMRLT": {"category": "RUNWAY_LIMITED", "severity": "HIGH", "tag": "RWY LTD (QMRLT)"},
    "QMRXX": {"category": "RUNWAY_LIMITED", "severity": "HIGH", "tag": "RWY RESTR (QMRXX)"},
    "QICXX": {"category": "ILS_US", "severity": "HIGH", "tag": "ILS U/S (QICXX)"},
    "QILAS": {"category": "ILS_US", "severity": "HIGH", "tag": "LOC U/S (QILAS)"},
    "QILCS": {"category": "ILS_US", "severity": "HIGH", "tag": "LOC U/S (QILCS)"},
    "QIGAS": {"category": "ILS_US", "severity": "HIGH", "tag": "GS U/S (QIGAS)"},
    "QPIXX": {"category": "APPROACH_US", "severity": "HIGH", "tag": "IAP U/S (QPIXX)"},
    "QRTCA": {"category": "AIRSPACE_RESTRICTED", "severity": "HIGH", "tag": "TEMP RESTRICTED (QRTCA)"},
    "QRRCA": {"category": "AIRSPACE_RESTRICTED", "severity": "HIGH", "tag": "RESTRICTED AREA (QRRCA)"},
    "QRDCA": {"category": "AIRSPACE_RESTRICTED", "severity": "HIGH", "tag": "DANGER AREA (QRDCA)"},
    "QFAXX": {"category": "AERODROME_ADVISORY", "severity": "INFO", "tag": "AD INFO (QFAXX)"},
    "QMXLC": {"category": "TAXIWAY_CLOSED", "severity": "INFO", "tag": "TWY CLSD (QMXLC)"},
    "QNVAS": {"category": "NAVAID_US", "severity": "HIGH", "tag": "VOR U/S (QNVAS)"},
}


def parse_notam_dt(yymmddhhmm: str) -> Optional[datetime]:
    if not re.fullmatch(r"\d{10}", yymmddhhmm):
        return None
    try:
        return datetime(
            2000 + int(yymmddhhmm[0:2]),
            int(yymmddhhmm[2:4]),
            int(yymmddhhmm[4:6]),
            int(yymmddhhmm[6:8]),
            int(yymmddhhmm[8:10]),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def split_notam_bulletins(raw_text: str) -> List[str]:
    """Split multi-line ICAO NOTAM text (Q)/A)/B)/C)/E)) or one-per-line bulletins into items."""
    text = (raw_text or "").strip()
    if not text:
        return []
    # If text uses ICAO Q) blocks, split on NOTAM IDs or blank lines
    if re.search(r"\bQ\)\s*[A-Z]{4}/Q[A-Z]{4}", text, flags=re.IGNORECASE):
        blocks = re.split(r"\n\s*\n|(?=\n[A-Z]\d{4}/\d{2}\s+NOTAM)", text)
        return [" ".join(b.strip().upper().split()) for b in blocks if b.strip()]
    return [ln.strip().upper() for ln in text.splitlines() if ln.strip()]


def parse_single_notam(raw_item: str, ref_dt: datetime) -> Dict[str, Any]:
    """Decode one ICAO NOTAM bulletin into structured Q-code, validity window, and operational constraints."""
    ln = " ".join(raw_item.strip().upper().split())
    ref = ref_dt.astimezone(timezone.utc)

    # 1. Q-line decoding: Q) FIR/QCODE/TRAFFIC/PURPOSE/SCOPE/LOWER/UPPER/COORD
    qcode: Optional[str] = None
    fir: Optional[str] = None
    lower_fl: Optional[int] = None
    upper_fl: Optional[int] = None
    qm = re.search(r"\bQ\)\s*([A-Z]{4})/(Q[A-Z]{4})/([A-Z]+)/([A-Z]+)/([A-Z]+)/(\d{3})/(\d{3})", ln)
    if qm:
        fir = qm.group(1)
        qcode = qm.group(2)
        lower_fl = int(qm.group(6))
        upper_fl = int(qm.group(7))

    # 2. A) ICAO location or fallback token
    icao = "GEN"
    am = re.search(r"\bA\)\s*([A-Z]{4})\b", ln)
    if am:
        icao = am.group(1)
    else:
        skip = {"NOTAM", "NOTAMN", "NOTAMR", "CLSD", "FROM", "RWY", "TWY", "TORA", "TODA", "ASDA", "INFO", "PERM", "OPEN", "ALL"}
        for tok in ln.split():
            if re.fullmatch(r"[A-Z]{4}", tok) and tok not in skip:
                icao = tok
                break

    # 3. B) / C) validity windows
    b_match = re.search(r"\bB\)\s*(\d{10})\b", ln)
    c_match = re.search(r"\bC\)\s*(\d{10}|PERM)\b", ln)
    start_dt = parse_notam_dt(b_match.group(1)) if b_match else None
    end_dt = None
    is_perm = False
    if c_match:
        if c_match.group(1) == "PERM":
            is_perm = True
        else:
            end_dt = parse_notam_dt(c_match.group(1))

    is_expired = end_dt is not None and end_dt < ref
    is_future = start_dt is not None and start_dt > ref

    # 4. Operational classification (Q-code primary, natural-language E) fallback)
    qinfo = QCODE_MAP.get(qcode or "")
    rwy_closed = False
    ils_us = False
    lda_override_m: Optional[int] = None
    airspace_restricted = False
    severity = "INFO"
    tag = "ADVISORY"

    if qinfo:
        severity = qinfo["severity"]
        tag = qinfo["tag"]
        if qinfo["category"] == "RUNWAY_CLOSED":
            rwy_closed = True
        elif qinfo["category"] in ("ILS_US", "APPROACH_US"):
            ils_us = True
        elif qinfo["category"] == "AIRSPACE_RESTRICTED":
            airspace_restricted = True

    # Natural-language / E) confirmation & LDA extraction
    if re.search(r"\bRWY\b.*\b(CLSD|CLOSED)\b", ln):
        rwy_closed = True
        severity = "CRITICAL"
        tag = f"RWY CLSD ({qcode})" if qcode else "RWY CLSD"
    elif re.search(r"\b(?:ILS|LOC|GP|GS)\b.*\b(U/S|UNSERVICEABLE|OUT OF SERVICE)\b", ln):
        ils_us = True
        severity = "HIGH"
        tag = f"ILS U/S ({qcode})" if qcode else "ILS U/S"

    lda_m = re.search(r"\b(?:LDA|TORA)\s*(?:REDUCED\s*TO\s*)?(\d{4})\s*M\b", ln)
    if lda_m:
        lda_override_m = int(lda_m.group(1))
        severity = "HIGH"
        tag = f"LDA {lda_override_m}M"

    if is_expired:
        severity = "EXPIRED"
        tag = "EXPIRED"

    return {
        "icao": icao,
        "fir": fir,
        "qcode": qcode,
        "lower_fl": lower_fl,
        "upper_fl": upper_fl,
        "is_expired": is_expired,
        "is_future": is_future,
        "is_perm": is_perm,
        "runway_closed": rwy_closed,
        "ils_unserviceable": ils_us,
        "lda_override_m": lda_override_m,
        "airspace_restricted": airspace_restricted,
        "severity": severity,
        "tag": tag,
        "text": ln,
    }

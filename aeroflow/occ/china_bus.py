"""
China National Unified OCC Standard External Protocol Bus (v10.0.0).

Zero-dependency, production-grade parsers, encoders, and operational evaluators for
China domestic airline OCC external integrations:
1. TravelSky DCS / SITA Type-B Codec:
   - `parse_sita_ldm`: IATA AHM 583 / TravelSky Load Distribution Message (LDM) + embedded LMC
   - `parse_sita_cpm`: IATA AHM 587 Container/Pallet Distribution Message (CPM)
   - `parse_dcs_lmc`: Structured JSON / KV / SITA telex Last Minute Change (LMC) -> `DispatchStore.apply_dcs_lmc`
2. CAAC ATMB NTFM / AFTN / AMHS Gateway:
   - `parse_atmb_message`: ICAO Doc 4444 (FPL/CHG/DLA/CNL/DEP/ARR) & NTFM Slot (SAM/SRM/SLC & KV)
   - `evaluate_ctot_impact`: Exact CTOT delay, CCAR-121.687 release validity & CCAR-121 Part P FDP evaluator
   - `build_atmb_message`: Sanitized ICAO/ATMB/NTFM message encoder (round-trip safe)
3. ACARS OOOI / POS, ADS-B JSON & BeiDou Short Message (北斗短报文 RDSS) Flight Following Ingestor:
   - `parse_flight_watch_message`: Unified flight-watch normalizer + OFP fuel deviation & reserve alert engine

All entrypoints sanitize untrusted telexes, enforce strict size/numeric bounds, and never raise
unhandled exceptions on malformed input.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union

from aeroflow.adapters.base import iso_utc, parse_iso_utc

_MAX_TELEX_CHARS = 65536
_STANDARD_PAX_WEIGHT_KG = 84.0  # Matches DispatchStore.apply_dcs_lmc & CCAR-121 standard mass
_DEFAULT_RELEASE_VALIDITY_MIN = 60.0  # CCAR-121.687 standard dispatch release validity window
_FT_PER_METER = 3.280839895013123

_CONTENT_CODE_LABELS: Dict[str, str] = {
    "B": "BAGGAGE",
    "BF": "BAGGAGE_FIRST",
    "BC": "BAGGAGE_BUSINESS",
    "BY": "BAGGAGE_ECONOMY",
    "BT": "BAGGAGE_TRANSFER",
    "C": "CARGO",
    "M": "MAIL",
    "E": "EMPTY_ULD",
    "X": "EMPTY_BLOCKED",
    "O": "COMAT",
    "P": "PALLET_MISC",
    "T": "TRANSIT",
}

_OOOI_TO_LIFECYCLE: Dict[str, str] = {
    "OUT": "RELEASED",
    "OFF": "AIRBORNE",
    "ON": "COMPLETED",
    "IN": "COMPLETED",
}

_OOOI_TO_STAGE: Dict[str, str] = {
    "OUT": "OUT_BLOCK",
    "OFF": "AIRBORNE",
    "ON": "LANDED",
    "IN": "IN_BLOCK",
}

_OOOI_PRECEDENCE = ("OUT", "OFF", "ON", "IN")

_AFTN_ACTION_MAP: Dict[str, str] = {
    "FPL": "FILED",
    "CHG": "CHG",
    "DLA": "DLA",
    "CNL": "CNL",
    "DEP": "DEP",
    "ARR": "ARR",
    "ACK": "ACK",
    "REJ": "REJ",
    "MAN": "MAN",
    "SAM": "CTOT",
    "SRM": "CTOT",
    "SLC": "ACK",
}


# ---------------------------------------------------------------------------
# Internal sanitization & parsing primitives
# ---------------------------------------------------------------------------


def _sanitize_text(raw_text: Any, *, max_chars: int = _MAX_TELEX_CHARS) -> Tuple[str, List[str]]:
    """Sanitize raw telex input: strip unsafe control chars, normalize newlines, enforce size cap."""
    warnings: List[str] = []
    if raw_text is None:
        return "", warnings
    if isinstance(raw_text, bytes):
        try:
            text = raw_text.decode("utf-8", errors="replace")
        except Exception:
            text = ""
    elif isinstance(raw_text, (dict, list)):
        try:
            text = json.dumps(raw_text, ensure_ascii=False)
        except Exception:
            text = ""
    elif isinstance(raw_text, str):
        text = raw_text
    else:
        text = str(raw_text)

    if len(text) > max_chars:
        text = text[:max_chars]
        warnings.append(f"Input truncated to {max_chars} characters for safety.")

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Remove C0 control chars except \n and \t, and remove DEL (0x7f)
    cleaned_chars = [ch for ch in text if ch in ("\n", "\t") or (ord(ch) >= 0x20 and ord(ch) != 0x7F)]
    return "".join(cleaned_chars).strip(), warnings


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(str(val).strip())
        if not math.isfinite(f):
            return None
        return f
    except (ValueError, TypeError):
        return None


def _safe_int(val: Any) -> Optional[int]:
    f = _safe_float(val)
    if f is None:
        return None
    return int(round(f))


def _normalize_hhmm(raw: Optional[str]) -> Optional[str]:
    """Validate and normalize a UTC HHMM / HH:MM / HHMMZ time string into 4-digit HHMM."""
    if not raw:
        return None
    s = re.sub(r"[^0-9]", "", str(raw).strip().upper().rstrip("Z"))
    if len(s) == 6:
        s = s[:4]
    if len(s) != 4:
        return None
    hh = int(s[:2])
    mm = int(s[2:4])
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}{mm:02d}"
    return None


def _sanitize_token(raw: str, *, pattern: str = r"[^A-Z0-9/_-]", max_len: int = 32) -> str:
    cleaned = re.sub(pattern, "", str(raw or "").strip().upper())
    return cleaned[:max_len]


def _parse_coord_token(token: str, *, is_lon: bool) -> Optional[float]:
    """
    Parse aviation coordinate tokens:
    - Decimal with hemisphere prefix/suffix: N29.85, E96.12, 29.85N, S33.9461, W118.4085
    - ICAO/ACARS DDMM.m / DDDMM.m / DDMM / DDDMM: N3512.4, E11725.8, N3512, E11725
    - Signed decimal string: 29.85, -118.4085
    """
    s = str(token or "").strip().upper()
    if not s:
        return None

    # Chinese prefixes
    s = s.replace("北纬", "N").replace("南纬", "S").replace("东经", "E").replace("西经", "W")
    hemi: Optional[str] = None
    if s[0] in ("N", "S", "E", "W"):
        hemi = s[0]
        num_str = s[1:]
    elif s[-1] in ("N", "S", "E", "W"):
        hemi = s[-1]
        num_str = s[:-1]
    else:
        num_str = s

    num_str = num_str.strip()
    if not num_str:
        return None

    # Reject impossible hemisphere/axis mismatch
    if hemi in ("N", "S") and is_lon:
        return None
    if hemi in ("E", "W") and not is_lon:
        return None

    max_deg = 180.0 if is_lon else 90.0

    # Check DDMM(.m) / DDDMM(.m) vs decimal degrees
    m_dm = re.fullmatch(r"(\d{4,5})(\.\d+)?", num_str)
    if m_dm and hemi is not None:
        int_part = m_dm.group(1)
        frac_part = m_dm.group(2) or ""
        deg_len = 3 if (is_lon and len(int_part) == 5) else 2
        if not is_lon and len(int_part) == 5:
            # DDMMSS style? Treat DDMM.m only for 4 digits on lat; handle DDMMSS if 6 digits
            return None
        deg = int(int_part[:deg_len])
        minutes = float(int_part[deg_len:] + frac_part)
        if minutes >= 60.0:
            return None
        val = deg + minutes / 60.0
    else:
        # Check DDMMSS / DDDMMSS
        m_dms = re.fullmatch(r"(\d{6,7})", num_str)
        if m_dms and hemi is not None:
            digits = m_dms.group(1)
            deg_len = 3 if (is_lon and len(digits) == 7) else 2
            deg = int(digits[:deg_len])
            minutes = int(digits[deg_len : deg_len + 2])
            seconds = int(digits[deg_len + 2 : deg_len + 4])
            if minutes >= 60 or seconds >= 60:
                return None
            val = deg + minutes / 60.0 + seconds / 3600.0
        else:
            f = _safe_float(num_str)
            if f is None:
                return None
            val = f

    if hemi in ("S", "W"):
        val = -abs(val)
    elif hemi in ("N", "E"):
        val = abs(val)

    if abs(val) > max_deg:
        return None
    return round(val, 5)


def _parse_flight_header_line(line: str) -> Dict[str, Any]:
    """Parse IATA LDM/CPM flight header like `CCA101/24.B5421.Y168.2/4` or `CCA987/24.B1358`."""
    out: Dict[str, Any] = {
        "flight_no": None,
        "dof_day": None,
        "dof_day_int": None,
        "reg": None,
        "aircraft_config": None,
        "crew": None,
    }
    parts = [p.strip() for p in line.split(".") if p.strip()]
    if not parts:
        return out

    # Part 0: FLIGHT/DD or FLIGHT
    m_flt = re.match(r"^([A-Z0-9]{2,3}\d{1,5}[A-Z]?)(?:/(\d{1,2}))?$", parts[0].upper())
    if m_flt:
        out["flight_no"] = m_flt.group(1)
        if m_flt.group(2):
            day_i = int(m_flt.group(2))
            if 1 <= day_i <= 31:
                out["dof_day"] = f"{day_i:02d}"
                out["dof_day_int"] = day_i
    else:
        return out

    for tok in parts[1:]:
        tu = tok.upper()
        # Crew ratio: e.g. 2/4, 3/8, 2/4/0
        m_crew = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{1,2}))?", tu)
        if m_crew and out["crew"] is None:
            out["crew"] = {
                "cockpit": int(m_crew.group(1)),
                "cabin": int(m_crew.group(2)),
                "extra": int(m_crew.group(3)) if m_crew.group(3) else 0,
                "raw": tu,
            }
            continue
        # Cabin config: e.g. Y168, C12Y156, F8C24W24Y150
        if re.fullmatch(r"(?:[FCWJY]\d{1,3})+", tu) and out["aircraft_config"] is None:
            out["aircraft_config"] = tu
            continue
        # Aircraft registration: e.g. B5421, B-5421, B1358, N12345
        if re.fullmatch(r"[A-Z]{1,2}-?[A-Z0-9]{3,6}", tu) and out["reg"] is None:
            out["reg"] = tu
            continue
    return out


# ---------------------------------------------------------------------------
# 1. TravelSky DCS / SITA Type-B Codec (LDM, CPM, LMC)
# ---------------------------------------------------------------------------


def parse_dcs_lmc(raw_text: Union[str, Dict[str, Any]]) -> Dict[str, Any]:
    """
    Parse structured JSON, key-value, Chinese OCC, or SITA Type-B telex Last Minute Change (LMC)
    adjustments into a validated payload ready for `DispatchStore.apply_dcs_lmc`.
    """
    warnings: List[str] = []
    errors: List[str] = []

    def _empty_result(ok: bool = False, reason: str = "DCS Gate LMC") -> Dict[str, Any]:
        return {
            "ok": ok,
            "message_type": "LMC",
            "flight_no": None,
            "dof_day": None,
            "pax_delta": 0,
            "cargo_delta_kg": 0.0,
            "baggage_delta_kg": 0.0,
            "hold_code": None,
            "reason": reason,
            "estimated_mass_delta_kg": 0.0,
            "apply_payload": {
                "pax_delta": 0,
                "cargo_delta_kg": 0.0,
                "baggage_delta_kg": 0.0,
                "reason": reason,
            },
            "warnings": warnings,
            "errors": errors,
        }

    # Case 1: Dict or JSON string
    parsed_json: Optional[Dict[str, Any]] = None
    if isinstance(raw_text, dict):
        parsed_json = raw_text
    else:
        text, sanitize_warns = _sanitize_text(raw_text)
        warnings.extend(sanitize_warns)
        if not text:
            errors.append("Empty LMC message.")
            return _empty_result(ok=False)
        if text.startswith("{") and text.endswith("}"):
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    parsed_json = obj
            except Exception as exc:
                errors.append(f"Malformed JSON LMC payload: {exc}")
                return _empty_result(ok=False)

    if parsed_json is not None:
        pax_raw = parsed_json.get("pax_delta", parsed_json.get("pax", 0))
        cargo_raw = parsed_json.get("cargo_delta_kg", parsed_json.get("cargo_kg", parsed_json.get("cargo", 0.0)))
        bag_raw = parsed_json.get(
            "baggage_delta_kg",
            parsed_json.get("bag_delta_kg", parsed_json.get("baggage_kg", parsed_json.get("bag_kg", 0.0))),
        )
        pax_delta = _safe_int(pax_raw)
        cargo_delta = _safe_float(cargo_raw)
        bag_delta = _safe_float(bag_raw)
        if pax_delta is None or cargo_delta is None or bag_delta is None:
            errors.append("Non-numeric or non-finite LMC delta field in structured payload.")
            return _empty_result(ok=False)

        hold_raw = parsed_json.get("hold_code", parsed_json.get("hold", parsed_json.get("cpt")))
        hold_code = _sanitize_token(str(hold_raw), pattern=r"[^A-Z0-9]", max_len=8) if hold_raw is not None and str(hold_raw).strip() else None
        reason_raw = str(parsed_json.get("reason") or "DCS Gate LMC").strip()
        reason_clean, _ = _sanitize_text(reason_raw, max_chars=240)
        reason_clean = reason_clean or "DCS Gate LMC"
        flight_no = _sanitize_token(str(parsed_json.get("flight_no") or ""), pattern=r"[^A-Z0-9]", max_len=12) or None

        est_mass = round(pax_delta * _STANDARD_PAX_WEIGHT_KG + cargo_delta + bag_delta, 1)
        return {
            "ok": True,
            "message_type": "LMC",
            "flight_no": flight_no,
            "dof_day": str(parsed_json.get("dof_day")) if parsed_json.get("dof_day") is not None else None,
            "pax_delta": int(pax_delta),
            "cargo_delta_kg": round(float(cargo_delta), 2),
            "baggage_delta_kg": round(float(bag_delta), 2),
            "hold_code": hold_code,
            "reason": reason_clean,
            "estimated_mass_delta_kg": est_mass,
            "apply_payload": {
                "pax_delta": int(pax_delta),
                "cargo_delta_kg": round(float(cargo_delta), 2),
                "baggage_delta_kg": round(float(bag_delta), 2),
                "reason": reason_clean,
            },
            "warnings": warnings,
            "errors": errors,
        }

    # Case 2: SITA telex / KV / Chinese text LMC
    flat = re.sub(r"\s+", " ", text).strip()
    upper = flat.upper()

    # Handle explicit NIL / NONE LMC
    if re.search(r"\bLMC\s+(?:NIL|NONE|0)\b", upper):
        reason = flat
        return _empty_result(ok=True, reason=reason)

    flight_no: Optional[str] = None
    dof_day: Optional[str] = None
    m_flt = re.search(r"\b(?:LMC\s+|FLIGHT[=:]\s*)([A-Z]{2,3}\d{2,5}[A-Z]?)(?:/(\d{1,2}))?\b", upper)
    if m_flt:
        flight_no = m_flt.group(1)
        if m_flt.group(2):
            day_i = int(m_flt.group(2))
            if 1 <= day_i <= 31:
                dof_day = f"{day_i:02d}"

    pax_delta = 0
    cargo_delta = 0.0
    baggage_delta = 0.0
    hold_code: Optional[str] = None
    matched_any = False

    # Extract hold code: HOLD 4 / CPT 4 / HOLD=4 / HOLD:4 / H4 / 货舱:4
    m_hold = re.search(r"(?:\b(?:HOLD|CPT|COMPARTMENT)\s*[:=#]?\s*|货舱\s*[:：=]?\s*)([A-Z0-9]{1,4})\b", upper)
    if m_hold:
        hold_code = m_hold.group(1)
    else:
        m_hold_zh = re.search(r"货舱\s*[:：=]?\s*([A-Za-z0-9]{1,4})", flat)
        if m_hold_zh:
            hold_code = m_hold_zh.group(1).upper()

    # Track matched spans so we don't double-count weights
    used_spans: List[Tuple[int, int]] = []

    def _overlaps(span: Tuple[int, int]) -> bool:
        return any(not (span[1] <= s or span[0] >= e) for s, e in used_spans)

    # 2a. Key-value / Chinese PAX delta: PAX=+3, PAX:-2, 旅客:+3, +3 PAX, -2PAX, +2A/+1C
    for m in re.finditer(r"(?:\bPAX\s*[:=]\s*|旅客\s*[:：=]\s*)([+-]?\d{1,4})\b", flat, re.IGNORECASE):
        if not _overlaps(m.span()):
            pax_delta += int(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    for m in re.finditer(r"([+-]?\d{1,4})\s*(?:PAX|PASSENGERS?)\b", upper):
        if not _overlaps(m.span()):
            pax_delta += int(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    # Adult/Child shorthand like +2A -1C (explicitly signed to avoid matching flight/hold codes)
    for m in re.finditer(r"([+-]\d{1,3})\s*([AC])\b", upper):
        if not _overlaps(m.span()):
            pax_delta += int(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    # 2b. Explicit baggage delta: BAG=+45, 行李:+45kg, +80 KG BAG, +80KG BAGGAGE, -40KG B
    for m in re.finditer(
        r"(?:\b(?:BAG|BAGGAGE)\s*[:=]\s*|行李\s*[:：=]\s*)([+-]?\d+(?:\.\d+)?)\s*(?:KG|K)?\b",
        flat,
        re.IGNORECASE,
    ):
        if not _overlaps(m.span()):
            baggage_delta += float(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    for m in re.finditer(
        r"([+-]?\d+(?:\.\d+)?)\s*(?:KG|K)?\s*(?:BAGGAGE|BAG|B)(?=\s|$|[.,;/])",
        upper,
    ):
        if not _overlaps(m.span()):
            # Avoid mis-matching aircraft reg like B5421; regex requires leading number so safe
            baggage_delta += float(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    # 2c. Explicit cargo/mail delta: CARGO=+180, 货邮:+180kg, +180 KG CARGO, +180KG C, +120KG MAIL
    for m in re.finditer(
        r"(?:\b(?:CARGO|FREIGHT|MAIL|DEADLOAD)\s*[:=]\s*|货邮\s*[:：=]\s*|货物\s*[:：=]\s*)([+-]?\d+(?:\.\d+)?)\s*(?:KG|K)?\b",
        flat,
        re.IGNORECASE,
    ):
        if not _overlaps(m.span()):
            cargo_delta += float(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    for m in re.finditer(
        r"([+-]?\d+(?:\.\d+)?)\s*(?:KG|K)?\s*(?:CARGO|FREIGHT|MAIL|C)(?=\s|$|[.,;/])",
        upper,
    ):
        if not _overlaps(m.span()):
            cargo_delta += float(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    # 2d. Generic unlabeled weight delta (e.g. `+180 KG HOLD 4` -> cargo_delta_kg)
    for m in re.finditer(r"([+-]?\d+(?:\.\d+)?)\s*KG\b", upper):
        if not _overlaps(m.span()):
            cargo_delta += float(m.group(1))
            used_spans.append(m.span())
            matched_any = True

    # Extract explicit reason if given via REASON=... / 原因:...
    reason = flat
    m_reason = re.search(r"(?:\bREASON\s*[:=]\s*|原因\s*[:：=]\s*)(.+)$", flat, re.IGNORECASE)
    if m_reason:
        reason = m_reason.group(1).strip()
    elif upper.startswith("SI "):
        reason = flat[3:].strip()
    reason = reason[:240] or "DCS Gate LMC"

    if not matched_any:
        errors.append("No recognizable LMC passenger, cargo, or baggage delta found.")
        return _empty_result(ok=False, reason=reason)

    est_mass = round(pax_delta * _STANDARD_PAX_WEIGHT_KG + cargo_delta + baggage_delta, 1)
    return {
        "ok": True,
        "message_type": "LMC",
        "flight_no": flight_no,
        "dof_day": dof_day,
        "pax_delta": int(pax_delta),
        "cargo_delta_kg": round(cargo_delta, 2),
        "baggage_delta_kg": round(baggage_delta, 2),
        "hold_code": hold_code,
        "reason": reason,
        "estimated_mass_delta_kg": est_mass,
        "apply_payload": {
            "pax_delta": int(pax_delta),
            "cargo_delta_kg": round(cargo_delta, 2),
            "baggage_delta_kg": round(baggage_delta, 2),
            "reason": reason,
        },
        "warnings": warnings,
        "errors": errors,
    }


def parse_sita_ldm(raw_text: str) -> Dict[str, Any]:
    """
    Parse IATA AHM 583 / TravelSky SITA Type-B Load Distribution Message (LDM).

    Example:
        LDM
        CCA101/24.B5421.Y168.2/4
        -SHA.142/6/2.T4820.1/1620.3/2200.4/1000.PAX/148.PAD/0/0
        SI LMC +3 PAX +180 KG HOLD 4
    """
    text, warnings = _sanitize_text(raw_text)
    errors: List[str] = []

    base_out: Dict[str, Any] = {
        "ok": False,
        "message_type": "LDM",
        "flight_no": None,
        "dof_day": None,
        "dof_day_int": None,
        "reg": None,
        "aircraft_config": None,
        "crew": None,
        "dest_iata": None,
        "destinations": [],
        "adult": 0,
        "child": 0,
        "infant": 0,
        "total_pax": 0,
        "souls_on_board": 0,
        "cabin_pax": {"adult": 0, "child": 0, "infant": 0, "total_pax": 0, "souls_on_board": 0},
        "pax_reported": None,
        "pad": [],
        "holds": {},
        "total_deadload_kg": 0,
        "holds_sum_kg": 0,
        "deadload_consistent": True,
        "si_notes": [],
        "lmc": None,
        "warnings": warnings,
        "errors": errors,
    }

    if not text:
        errors.append("Empty LDM message.")
        return base_out

    raw_lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    # Locate LDM identifier if SITA header precedes it
    start_idx = 0
    for idx, ln in enumerate(raw_lines):
        if ln.upper() == "LDM" or ln.upper().startswith("LDM "):
            start_idx = idx + 1
            break

    lines = raw_lines[start_idx:] if start_idx < len(raw_lines) else raw_lines

    header_parsed = False
    dest_records: List[str] = []
    si_notes: List[str] = []
    in_si = False

    for ln in lines:
        u = ln.upper()
        if u == "SI" or u.startswith("SI ") or u.startswith("SI."):
            in_si = True
            note = ln[2:].lstrip(" .:-").strip()
            if note:
                si_notes.append(note)
            continue
        if in_si:
            si_notes.append(ln)
            continue
        if ln.startswith("-"):
            dest_records.append(ln)
            continue
        if not header_parsed:
            hdr = _parse_flight_header_line(ln)
            if hdr.get("flight_no"):
                base_out.update(hdr)
                header_parsed = True
                continue
        # Continuation line for previous destination record (e.g., `.3/2200.4/1000`)
        if dest_records and (ln.startswith(".") or re.match(r"^[0-9A-Z]+/\d+", u)):
            dest_records[-1] = dest_records[-1] + ("" if ln.startswith(".") else ".") + ln
        else:
            warnings.append(f"Unrecognized LDM line ignored: {ln[:80]}")

    if not header_parsed:
        errors.append("Missing or invalid LDM flight header line (expected e.g. CCA101/24.B5421.Y168.2/4).")

    total_adult = 0
    total_child = 0
    total_infant = 0
    total_pax_reported: Optional[int] = None
    total_deadload_declared: Optional[int] = None
    holds_agg: Dict[Union[int, str], int] = {}
    pad_all: List[int] = []
    destinations_parsed: List[Dict[str, Any]] = []

    for rec_line in dest_records:
        tokens = [t.strip() for t in rec_line.lstrip("-").split(".") if t.strip()]
        if not tokens:
            continue
        dest_code = _sanitize_token(tokens[0], pattern=r"[^A-Z0-9]", max_len=4)
        if not dest_code:
            warnings.append(f"Invalid destination code in LDM record: {rec_line[:60]}")
            continue

        leg_adult = 0
        leg_child = 0
        leg_infant = 0
        leg_pax_rep: Optional[int] = None
        leg_deadload: Optional[int] = None
        leg_holds: Dict[Union[int, str], int] = {}
        leg_pad: List[int] = []
        pax_token_seen = False

        for tok in tokens[1:]:
            tu = tok.upper()
            # PAX/148 or PAX/12/136
            if tu.startswith("PAX/"):
                nums = [_safe_int(x) for x in tu[4:].split("/") if x != ""]
                valid_nums = [n for n in nums if n is not None and n >= 0]
                if valid_nums:
                    leg_pax_rep = sum(valid_nums)
                continue
            # PAD/0/0 (Passengers Available for Disembarkation / non-rev)
            if tu.startswith("PAD/"):
                nums = [_safe_int(x) for x in tu[4:].split("/") if x != ""]
                leg_pad.extend([n for n in nums if n is not None and n >= 0])
                continue
            # Total deadload: T4820
            m_tot = re.fullmatch(r"T(\d+)", tu)
            if m_tot:
                leg_deadload = int(m_tot.group(1))
                continue
            # Compartment weight: e.g. 1/1620, 3/2200, 4/1000, 5B/320
            # Distinguish from pax breakdown (first slash token after dest_code, or 3+ slash fields)
            if not pax_token_seen and re.fullmatch(r"\d+(?:/\d+){0,3}", tu):
                parts_n = [int(x) for x in tu.split("/")]
                if len(parts_n) == 1:
                    leg_adult = parts_n[0]
                elif len(parts_n) == 2:
                    leg_adult, leg_child = parts_n[0], parts_n[1]
                elif len(parts_n) == 3:
                    leg_adult, leg_child, leg_infant = parts_n[0], parts_n[1], parts_n[2]
                else:
                    # Male/Female/Child/Infant format
                    leg_adult = parts_n[0] + parts_n[1]
                    leg_child = parts_n[2]
                    leg_infant = parts_n[3]
                pax_token_seen = True
                continue
            # Hold weight: `<hold_id>/<weight_kg>`
            m_hold = re.fullmatch(r"([0-9]{1,2}[A-Z]?)/(\d+)", tu)
            if m_hold:
                h_raw, wt_str = m_hold.group(1), m_hold.group(2)
                h_key: Union[int, str] = int(h_raw) if h_raw.isdigit() else h_raw
                wt = int(wt_str)
                leg_holds[h_key] = leg_holds.get(h_key, 0) + wt
                continue
            # Known optional LDM indicators (BAG, C, M, E, NIL)
            if tu in ("NIL", "0") or tu.startswith(("B/", "C/", "M/", "E/", "O/")):
                continue
            warnings.append(f"Unrecognized LDM token '{tok}' in leg {dest_code}.")

        leg_total_pax = leg_adult + leg_child
        if leg_total_pax == 0 and leg_pax_rep is not None:
            leg_total_pax = leg_pax_rep
        leg_holds_sum = sum(leg_holds.values())
        leg_eff_deadload = leg_deadload if leg_deadload is not None else leg_holds_sum

        destinations_parsed.append(
            {
                "dest_iata": dest_code,
                "adult": leg_adult,
                "child": leg_child,
                "infant": leg_infant,
                "total_pax": leg_total_pax,
                "souls_on_board": leg_total_pax + leg_infant,
                "pax_reported": leg_pax_rep,
                "pad": leg_pad,
                "holds": leg_holds,
                "total_deadload_kg": leg_eff_deadload,
            }
        )

        total_adult += leg_adult
        total_child += leg_child
        total_infant += leg_infant
        if leg_pax_rep is not None:
            total_pax_reported = (total_pax_reported or 0) + leg_pax_rep
        if leg_deadload is not None:
            total_deadload_declared = (total_deadload_declared or 0) + leg_deadload
        for hk, hv in leg_holds.items():
            holds_agg[hk] = holds_agg.get(hk, 0) + hv
        pad_all.extend(leg_pad)

    if not destinations_parsed:
        errors.append("Missing LDM destination load line (expected line starting with '-<IATA>.').")

    total_pax = total_adult + total_child
    if total_pax == 0 and total_pax_reported is not None:
        total_pax = total_pax_reported
    elif total_pax_reported is not None and total_pax_reported != total_pax:
        warnings.append(
            f"LDM PAX count discrepancy: adult+child={total_pax} vs PAX/{total_pax_reported}."
        )

    souls_on_board = total_pax + total_infant
    holds_sum_kg = sum(holds_agg.values())
    total_deadload_kg = total_deadload_declared if total_deadload_declared is not None else holds_sum_kg
    deadload_consistent = (total_deadload_declared is None) or (total_deadload_declared == holds_sum_kg) or (not holds_agg)
    if not deadload_consistent:
        warnings.append(
            f"LDM deadload mismatch: declared T{total_deadload_declared} kg vs sum of holds {holds_sum_kg} kg."
        )

    # Parse any embedded LMC in SI notes
    embedded_lmc: Optional[Dict[str, Any]] = None
    lmc_lines = [n for n in si_notes if re.search(r"\bLMC\b|临近更改", n, re.IGNORECASE)]
    if lmc_lines:
        lmc_parsed = parse_dcs_lmc(" ".join(lmc_lines))
        if lmc_parsed.get("ok"):
            if not lmc_parsed.get("flight_no") and base_out.get("flight_no"):
                lmc_parsed["flight_no"] = base_out["flight_no"]
            if not lmc_parsed.get("dof_day") and base_out.get("dof_day"):
                lmc_parsed["dof_day"] = base_out["dof_day"]
            embedded_lmc = lmc_parsed

    base_out.update(
        {
            "ok": len(errors) == 0 and header_parsed and len(destinations_parsed) > 0,
            "dest_iata": destinations_parsed[0]["dest_iata"] if destinations_parsed else None,
            "destinations": destinations_parsed,
            "adult": total_adult,
            "child": total_child,
            "infant": total_infant,
            "total_pax": total_pax,
            "souls_on_board": souls_on_board,
            "cabin_pax": {
                "adult": total_adult,
                "child": total_child,
                "infant": total_infant,
                "total_pax": total_pax,
                "souls_on_board": souls_on_board,
            },
            "pax_reported": total_pax_reported,
            "pad": pad_all,
            "holds": holds_agg,
            "total_deadload_kg": total_deadload_kg,
            "holds_sum_kg": holds_sum_kg,
            "deadload_consistent": deadload_consistent,
            "si_notes": si_notes,
            "lmc": embedded_lmc,
        }
    )
    return base_out


def parse_sita_cpm(raw_text: str) -> Dict[str, Any]:
    """
    Parse IATA AHM 587 Container/Pallet Distribution Message (CPM).

    Example:
        CPM
        CCA987/24.B1358
        -11P/AKE12345CA/LAX/1420/B
        -21P/PMC67890CA/LAX/2850/C
    """
    text, warnings = _sanitize_text(raw_text)
    errors: List[str] = []

    out: Dict[str, Any] = {
        "ok": False,
        "message_type": "CPM",
        "flight_no": None,
        "dof_day": None,
        "dof_day_int": None,
        "reg": None,
        "ulds": [],
        "uld_count": 0,
        "total_uld_mass_kg": 0,
        "weight_by_content": {},
        "si_notes": [],
        "warnings": warnings,
        "errors": errors,
    }

    if not text:
        errors.append("Empty CPM message.")
        return out

    raw_lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    start_idx = 0
    for idx, ln in enumerate(raw_lines):
        if ln.upper() == "CPM" or ln.upper().startswith("CPM "):
            start_idx = idx + 1
            break
    lines = raw_lines[start_idx:] if start_idx < len(raw_lines) else raw_lines

    header_parsed = False
    si_notes: List[str] = []
    in_si = False
    ulds: List[Dict[str, Any]] = []
    weight_by_content: Dict[str, int] = {}

    for ln in lines:
        u = ln.upper()
        if u == "SI" or u.startswith("SI ") or u.startswith("SI."):
            in_si = True
            note = ln[2:].lstrip(" .:-").strip()
            if note:
                si_notes.append(note)
            continue
        if in_si:
            si_notes.append(ln)
            continue

        if ln.startswith("-"):
            # One line may contain multiple `-pos/...` segments
            segments = [seg.strip() for seg in re.split(r"(?:^|\s+)-(?=[0-9A-Z])", ln) if seg.strip()]
            for seg in segments:
                seg_clean = seg.lstrip("-").strip()
                parts = [p.strip() for p in seg_clean.split("/") if p.strip() != ""]
                if len(parts) < 2:
                    warnings.append(f"Incomplete CPM segment ignored: -{seg_clean[:60]}")
                    continue
                position = _sanitize_token(parts[0], pattern=r"[^A-Z0-9]", max_len=8)
                uld_id = _sanitize_token(parts[1], pattern=r"[^A-Z0-9]", max_len=16)
                if uld_id in ("NIL", "NONE", "X", "N"):
                    ulds.append(
                        {
                            "position": position,
                            "uld_id": uld_id,
                            "uld_type": None,
                            "destination": None,
                            "weight_kg": 0,
                            "content_code": "E",
                            "content_type": _CONTENT_CODE_LABELS["E"],
                            "special_codes": [],
                        }
                    )
                    continue

                dest: Optional[str] = None
                weight_kg: Optional[int] = None
                content_code: Optional[str] = None
                special_codes: List[str] = []

                # Standard layout: POS/ULD_ID/DEST/WEIGHT/CONTENT[/SPECIAL...]
                if len(parts) >= 3 and re.fullmatch(r"[A-Z]{3,4}", parts[2].upper()):
                    dest = parts[2].upper()
                    rest = parts[3:]
                else:
                    rest = parts[2:]

                for tok in rest:
                    # Strip optional dot-separated special load tags (e.g., `B.DGR.WET`)
                    sub_toks = [st.strip().upper() for st in tok.split(".") if st.strip()]
                    for st in sub_toks:
                        m_wt = re.fullmatch(r"(\d+(?:\.\d+)?)(?:KG|K)?", st)
                        if m_wt and weight_kg is None:
                            weight_kg = int(round(float(m_wt.group(1))))
                        elif content_code is None and (st in _CONTENT_CODE_LABELS or re.fullmatch(r"[BCMEOPT]", st)):
                            content_code = st
                        else:
                            special_codes.append(st)

                if weight_kg is None:
                    warnings.append(f"CPM ULD {uld_id} at {position} missing numeric weight; defaulted to 0 kg.")
                    weight_kg = 0

                cc = content_code or "C"
                base_cc = cc[0] if cc and cc not in _CONTENT_CODE_LABELS else cc
                content_type = _CONTENT_CODE_LABELS.get(cc, _CONTENT_CODE_LABELS.get(base_cc, "OTHER"))
                uld_type = uld_id[:3] if re.match(r"^[A-Z]{3}\d+", uld_id) else None

                ulds.append(
                    {
                        "position": position,
                        "uld_id": uld_id,
                        "uld_type": uld_type,
                        "destination": dest,
                        "weight_kg": weight_kg,
                        "content_code": cc,
                        "content_type": content_type,
                        "special_codes": special_codes,
                    }
                )
                weight_by_content[cc] = weight_by_content.get(cc, 0) + weight_kg
            continue

        if not header_parsed:
            hdr = _parse_flight_header_line(ln)
            if hdr.get("flight_no"):
                out["flight_no"] = hdr["flight_no"]
                out["dof_day"] = hdr["dof_day"]
                out["dof_day_int"] = hdr["dof_day_int"]
                out["reg"] = hdr["reg"]
                header_parsed = True
                continue

        warnings.append(f"Unrecognized CPM line ignored: {ln[:80]}")

    if not header_parsed:
        errors.append("Missing or invalid CPM flight header line (expected e.g. CCA987/24.B1358).")
    if not ulds:
        errors.append("No ULD position records found in CPM message.")

    total_mass = sum(int(u["weight_kg"]) for u in ulds)
    out.update(
        {
            "ok": len(errors) == 0,
            "ulds": ulds,
            "uld_count": len(ulds),
            "total_uld_mass_kg": total_mass,
            "weight_by_content": weight_by_content,
            "si_notes": si_notes,
        }
    )
    return out


# ---------------------------------------------------------------------------
# 2. CAAC ATMB NTFM / AFTN / AMHS Gateway
# ---------------------------------------------------------------------------


def _parse_field18_kv(text: str) -> Dict[str, str]:
    """Parse ICAO Field 18 key/value tokens like `PBN/A1B1 DOF/261224 REG/B5421 NEW_EOBT/1915`."""
    result: Dict[str, str] = {}
    matches = list(re.finditer(r"\b([A-Z][A-Z0-9_]{1,15})/", text))
    for i, m in enumerate(matches):
        key = m.group(1)
        val_start = m.end()
        val_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        result[key] = text[val_start:val_end].strip()
    return result


def parse_atmb_message(raw_text: str) -> Dict[str, Any]:
    """
    Parse ICAO Doc 4444 / CAAC ATMB AFTN/AMHS ATS messages (`FPL`, `CHG`, `DLA`, `CNL`, `DEP`, `ARR`,
    `ACK`, `REJ`, `MAN`) and NTFM ATFM slot messages (`SAM`, `SRM`, `SLC`, ADEXP or Chinese NTFM KV).
    """
    text, warnings = _sanitize_text(raw_text)
    errors: List[str] = []

    out: Dict[str, Any] = {
        "ok": False,
        "protocol": "ATMB_AFTN",
        "msg_type": None,
        "aftn_action": None,
        "flight_no": None,
        "flight_rules": None,
        "flight_type": None,
        "aircraft_type": None,
        "wake_turbulence": None,
        "equipment": None,
        "dep_icao": None,
        "dest_icao": None,
        "alternates": [],
        "eobt_hhmm": None,
        "new_eobt_hhmm": None,
        "ctot_hhmm": None,
        "new_ctot_hhmm": None,
        "effective_ctot_hhmm": None,
        "atd_hhmm": None,
        "ata_hhmm": None,
        "eet_hhmm": None,
        "dof_yymmdd": None,
        "reg": None,
        "speed_level": None,
        "route": None,
        "regulation_id": None,
        "slot_status": None,
        "amendments": {},
        "other_info": {},
        "warnings": warnings,
        "errors": errors,
    }

    if not text:
        errors.append("Empty ATMB/NTFM message.")
        return out

    # 1. Check parenthesized ICAO Doc 4444 ATS message `(TYPE-...)`
    m_icao = re.search(r"\((FPL|CHG|DLA|CNL|DEP|ARR|ACK|REJ|MAN)-(.+)\)", text, re.DOTALL | re.IGNORECASE)
    if m_icao:
        msg_type = m_icao.group(1).upper()
        body = m_icao.group(2).strip()
        out["msg_type"] = msg_type
        out["aftn_action"] = _AFTN_ACTION_MAP.get(msg_type)
        out["protocol"] = "ICAO_AFTN_AMHS"

        # Split top-level hyphen-delimited ICAO fields (handle both multiline `-FIELD` and single-line `-`)
        # First normalize newlines before `-` so splitting is uniform
        norm_body = re.sub(r"\s*\n\s*-", "-", body)
        norm_body = re.sub(r"\s*\n\s*", " ", norm_body)
        fields = [f.strip() for f in norm_body.split("-") if f.strip()]

        if not fields:
            errors.append(f"Empty ICAO {msg_type} field payload.")
            return out

        # Field 7: Aircraft ID (may have `/SSR` suffix)
        out["flight_no"] = _sanitize_token(fields[0].split("/")[0], pattern=r"[^A-Z0-9]", max_len=12) or None

        if msg_type == "FPL":
            # (FPL-ACID-RULES_TYPE-ACFT/WAKE-EQUIP-DEP+EOBT-SPD_LVL ROUTE-DEST+EET ALTN...-OTHER)
            if len(fields) >= 2 and re.fullmatch(r"[IVYZ][SNMGX]", fields[1].upper()):
                out["flight_rules"] = fields[1][0].upper()
                out["flight_type"] = fields[1][1].upper()
                rem = fields[2:]
            else:
                rem = fields[1:]

            for fld in rem:
                fu = fld.upper()
                # Field 9: e.g. B738/M or A320/M or 2B738/M
                m_ac = re.fullmatch(r"(?:\d{1,2})?([A-Z0-9]{2,5})/([LMHJ])", fu)
                if m_ac and out["aircraft_type"] is None:
                    out["aircraft_type"] = m_ac.group(1)
                    out["wake_turbulence"] = m_ac.group(2)
                    continue
                # Field 13: Departure ICAO + EOBT e.g. ZBAA1800
                m_dep = re.fullmatch(r"([A-Z]{4})(\d{4})", fu)
                if m_dep and out["dep_icao"] is None:
                    out["dep_icao"] = m_dep.group(1)
                    out["eobt_hhmm"] = _normalize_hhmm(m_dep.group(2))
                    continue
                # Field 16: Destination ICAO + EET (+ optional alternates) e.g. ZSSS0155 ZSHC ZSNJ
                m_dest = re.match(r"^([A-Z]{4})(\d{4})(?:\s+(.*))?$", fu)
                if m_dest and out["dep_icao"] is not None and out["dest_icao"] is None:
                    out["dest_icao"] = m_dest.group(1)
                    out["eet_hhmm"] = m_dest.group(2)
                    if m_dest.group(3):
                        out["alternates"] = [
                            t for t in m_dest.group(3).split() if re.fullmatch(r"[A-Z]{4}", t)
                        ]
                    continue
                # Field 15: Speed/Level + Route e.g. K0850S1070 ELKUR W40... or N0450F350 ...
                m_rte = re.match(r"^([KNM]\d{3,4}[FSAM]\d{3,4})(?:\s+(.*))?$", fu)
                if m_rte and out["speed_level"] is None:
                    out["speed_level"] = m_rte.group(1)
                    out["route"] = (m_rte.group(2) or "DCT").strip()
                    continue
                # Field 18: Key/Value other info (DOF/, REG/, PBN/, RMK/...)
                if re.search(r"\b(?:DOF|REG|PBN|OPR|EET|SEL|STS|NAV|COM|DAT|RMK|NEW_EOBT|CTOT)/", fu):
                    kv = _parse_field18_kv(fu)
                    out["other_info"].update(kv)
                    continue
                # Field 10: Equipment/Surveillance e.g. SDE2E3FGHIJ1RWXYZ/LB1
                if "/" in fu and out["equipment"] is None and out["dep_icao"] is None:
                    out["equipment"] = fu
                    continue

        else:
            # CHG / DLA / CNL / DEP / ARR / ACK / REJ / MAN
            # Typical: (DLA-CCA101-ZBAA1800-ZSSS-DOF/261224-NEW_EOBT/1915)
            # Or:      (ARR-CCA101-ZBAA1812-ZSSS2005)
            # Or:      (CHG-CCA101-ZBAA1800-ZSSS-DOF/261224-15/K0840S1010 ...)
            for fld in fields[1:]:
                fu = fld.upper()
                # CHG field amendment: e.g. `15/K0840S1010 ...`, `16/ZSSS0200 ZSHC`, `8/IS`
                m_chg = re.match(r"^(\d{1,2})/(.+)$", fu)
                if m_chg and msg_type == "CHG":
                    out["amendments"][m_chg.group(1)] = m_chg.group(2).strip()
                    continue
                # Key/value field like `DOF/261224` or `NEW_EOBT/1915` or `CTOT/1945`
                if re.search(r"\b[A-Z][A-Z0-9_]{1,15}/", fu) and not re.match(r"^[A-Z]{4}\d{4}$", fu):
                    kv = _parse_field18_kv(fu)
                    out["other_info"].update(kv)
                    continue
                # ICAO + HHMM
                m_ap_tm = re.fullmatch(r"([A-Z]{4})(\d{4})?", fu)
                if m_ap_tm:
                    icao = m_ap_tm.group(1)
                    hhmm = _normalize_hhmm(m_ap_tm.group(2)) if m_ap_tm.group(2) else None
                    if out["dep_icao"] is None:
                        out["dep_icao"] = icao
                        if msg_type == "DEP":
                            out["atd_hhmm"] = hhmm
                        else:
                            out["eobt_hhmm"] = hhmm
                    elif out["dest_icao"] is None:
                        out["dest_icao"] = icao
                        if msg_type == "ARR":
                            out["ata_hhmm"] = hhmm
                        elif hhmm and out["eet_hhmm"] is None:
                            out["eet_hhmm"] = hhmm
                    continue

        # Promote well-known Field 18 keys
        oi = out["other_info"]
        if "DOF" in oi:
            dof_digits = re.sub(r"[^0-9]", "", oi["DOF"])
            if len(dof_digits) == 6:
                out["dof_yymmdd"] = dof_digits
        if "REG" in oi:
            out["reg"] = _sanitize_token(oi["REG"].split()[0], pattern=r"[^A-Z0-9-]", max_len=12)
        if "NEW_EOBT" in oi:
            out["new_eobt_hhmm"] = _normalize_hhmm(oi["NEW_EOBT"])
        elif msg_type == "DLA" and out["eobt_hhmm"]:
            # Standard ICAO DLA puts the new EOBT directly in Field 13
            out["new_eobt_hhmm"] = out["eobt_hhmm"]
        if "CTOT" in oi:
            out["ctot_hhmm"] = _normalize_hhmm(oi["CTOT"])
            out["effective_ctot_hhmm"] = out["ctot_hhmm"]
        if "REGUL" in oi:
            out["regulation_id"] = _sanitize_token(oi["REGUL"].split()[0], pattern=r"[^A-Z0-9_-]", max_len=32)

        if not out["flight_no"]:
            errors.append(f"Could not extract flight_no from ICAO {msg_type} message.")
        out["ok"] = len(errors) == 0
        return out

    # 2. Check NTFM / ATFM Slot Messages (`SAM`, `SRM`, `SLC`, ADEXP, or Chinese NTFM KV)
    upper = text.upper()
    kv_map: Dict[str, str] = {}

    # 2a. ADEXP `-KEY VALUE` lines (e.g. `-TITLE SAM`, `-ARCID CCA101`, `-CTOT 1945`, `-NEWCTOT 2010`)
    for m in re.finditer(r"(?:^|\s)-([A-Z_]{2,16})\s+([A-Z0-9_/:.-]+)", upper):
        kv_map[m.group(1)] = m.group(2).strip()

    # 2b. Key=Value / Key:Value / Key/Value tokens (including Chinese NTFM KV format `CTOT=1945Z`, `REGUL=ZSHA_WX01`)
    for m in re.finditer(r"\b([A-Z][A-Z0-9_]{1,15})\s*[=:/]\s*([A-Z0-9_.-]+)", upper):
        k = m.group(1)
        v = m.group(2).strip()
        # Avoid overriding a clean value with an accidental slash split
        if k not in kv_map:
            kv_map[k] = v

    # Chinese labels fallback
    zh_aliases = {
        "航班": "FLIGHT",
        "起飞": "ADEP",
        "落地": "ADES",
        "流控原因": "REGUL",
        "流控": "REGUL",
        "原因": "REASON",
    }
    for zh_k, en_k in zh_aliases.items():
        m_zh = re.search(rf"{zh_k}\s*[:：=]\s*([A-Za-z0-9_.-]+)", text)
        if m_zh and en_k not in kv_map:
            kv_map[en_k] = m_zh.group(1).upper()

    # Determine NTFM message type
    msg_type: Optional[str] = None
    if kv_map.get("TITLE") in ("SAM", "SRM", "SLC"):
        msg_type = kv_map["TITLE"]
    else:
        m_slot_kw = re.search(r"\b(SAM|SRM|SLC)\b", upper)
        if m_slot_kw:
            msg_type = m_slot_kw.group(1)
        elif "NEWCTOT" in kv_map or "NEW_CTOT" in kv_map:
            msg_type = "SRM"
        elif "CTOT" in kv_map or "REGUL" in kv_map or "REGULATION" in kv_map:
            msg_type = "SAM"
        elif "SLOT_CANCEL" in upper or "CANCEL" in upper:
            msg_type = "SLC"

    if msg_type is None:
        errors.append("Unrecognized ATMB/NTFM message format (expected ICAO FPL/CHG/DLA/CNL/DEP/ARR or NTFM SAM/SRM/SLC).")
        return out

    out["protocol"] = "CAAC_NTFM"
    out["msg_type"] = msg_type
    out["aftn_action"] = _AFTN_ACTION_MAP.get(msg_type)
    out["slot_status"] = {"SAM": "ALLOCATED", "SRM": "REVISED", "SLC": "CANCELLED"}.get(msg_type)

    # Extract callsign / flight_no
    flight_no = (
        kv_map.get("ARCID")
        or kv_map.get("FLIGHT")
        or kv_map.get("FLT")
        or kv_map.get("CALLSIGN")
        or kv_map.get("ACID")
    )
    if not flight_no:
        # Look for positional callsign right after SAM/SRM/SLC e.g. `SAM CCA101 ZBAA ZSSS ...`
        m_pos_flt = re.search(r"\b(?:SAM|SRM|SLC)\s+([A-Z]{2,3}\d{2,5}[A-Z]?)\b", upper)
        if m_pos_flt:
            flight_no = m_pos_flt.group(1)
    out["flight_no"] = _sanitize_token(flight_no or "", pattern=r"[^A-Z0-9]", max_len=12) or None

    # Extract ADEP / ADES
    dep_icao = kv_map.get("ADEP") or kv_map.get("DEP") or kv_map.get("ORIG")
    dest_icao = kv_map.get("ADES") or kv_map.get("DEST") or kv_map.get("ARR")
    if not dep_icao or not dest_icao:
        # Look for positional ICAO pair e.g. `SAM CCA101 ZBAA ZSSS`
        m_pair = re.search(r"\b([A-Z]{4})\s+([A-Z]{4})\b", re.sub(r"\b(?:SAM|SRM|SLC|NTFM|CTOT|EOBT|EOBD|ADEP|ADES|REGUL|TITLE|ARCID|NEWCTOT)\b", " ", upper))
        if m_pair:
            dep_icao = dep_icao or m_pair.group(1)
            dest_icao = dest_icao or m_pair.group(2)
    out["dep_icao"] = dep_icao if dep_icao and re.fullmatch(r"[A-Z]{4}", dep_icao) else None
    out["dest_icao"] = dest_icao if dest_icao and re.fullmatch(r"[A-Z]{4}", dest_icao) else None

    # Times & DOF & Regulation
    out["eobt_hhmm"] = _normalize_hhmm(kv_map.get("EOBT"))
    out["ctot_hhmm"] = _normalize_hhmm(kv_map.get("CTOT"))
    out["new_ctot_hhmm"] = _normalize_hhmm(kv_map.get("NEWCTOT") or kv_map.get("NEW_CTOT"))
    out["effective_ctot_hhmm"] = out["new_ctot_hhmm"] or out["ctot_hhmm"]

    dof_raw = kv_map.get("EOBD") or kv_map.get("DOF")
    if dof_raw:
        dof_digits = re.sub(r"[^0-9]", "", dof_raw)
        if len(dof_digits) == 8:
            dof_digits = dof_digits[2:]
        if len(dof_digits) == 6:
            out["dof_yymmdd"] = dof_digits

    out["regulation_id"] = (
        _sanitize_token(
            kv_map.get("REGUL") or kv_map.get("REGULATION") or kv_map.get("REG") or "",
            pattern=r"[^A-Z0-9_-]",
            max_len=32,
        )
        or None
    )
    out["other_info"] = kv_map

    if msg_type in ("SAM", "SRM") and not out["effective_ctot_hhmm"]:
        warnings.append(f"NTFM {msg_type} message did not contain a valid CTOT/NEWCTOT HHMM time.")

    out["ok"] = True
    return out


def _resolve_utc_time(raw_time: str, anchor_dt: Optional[datetime] = None) -> Optional[datetime]:
    """Parse either ISO-8601 UTC or HHMM(Z)/HH:MM(Z) anchored to `anchor_dt` with midnight rollover."""
    if not raw_time:
        return None
    dt = parse_iso_utc(raw_time)
    if dt is not None:
        return dt
    hhmm = _normalize_hhmm(raw_time)
    if hhmm is None:
        return None
    base = anchor_dt or datetime.now(timezone.utc)
    candidate = base.replace(hour=int(hhmm[:2]), minute=int(hhmm[2:]), second=0, microsecond=0)
    if anchor_dt is not None:
        diff_hr = (candidate - anchor_dt).total_seconds() / 3600.0
        if diff_hr < -12.0:
            candidate += timedelta(days=1)
        elif diff_hr > 18.0:
            candidate -= timedelta(days=1)
    return candidate


def evaluate_ctot_impact(
    std_utc: str,
    ctot_utc: str,
    valid_until_utc: Optional[str] = None,
    planned_fdp_hr: float = 0.0,
    max_fdp_hr: float = 14.0,
) -> Dict[str, Any]:
    """
    Evaluate CAAC ATMB NTFM CTOT slot delay impact against:
    - CCAR-121.687 dispatch release validity window (`valid_until_utc`, default STD + 60 min)
    - CCAR-121 Part P Flight Duty Period (`planned_fdp_hr` + delay <= `max_fdp_hr`)

    Returns exact `delay_min`, breach flags, and recommendation:
    `RE_DISPATCH_REQUIRED` | `SLOT_WARNING` | `WITHIN_WINDOW`.
    """
    std_dt = _resolve_utc_time(std_utc)
    ctot_dt = _resolve_utc_time(ctot_utc, anchor_dt=std_dt)
    if std_dt is None or ctot_dt is None:
        return {
            "ok": False,
            "error": "Invalid std_utc or ctot_utc timestamp (expected ISO-8601 UTC or HHMMZ).",
            "delay_min": 0.0,
            "release_validity_breached": False,
            "fdp_breached": False,
            "recommendation": "SLOT_WARNING",
            "reasons": ["Unable to parse STD or CTOT timestamp."],
            "regulatory_refs": ["CCAR-121.687", "CCAR-121-P"],
        }

    p_fdp = _safe_float(planned_fdp_hr)
    m_fdp = _safe_float(max_fdp_hr)
    p_fdp = max(0.0, p_fdp if p_fdp is not None else 0.0)
    m_fdp = max(1.0, m_fdp if m_fdp is not None else 14.0)

    delay_min = round((ctot_dt - std_dt).total_seconds() / 60.0, 1)
    effective_delay_min = max(0.0, delay_min)

    valid_dt = _resolve_utc_time(valid_until_utc, anchor_dt=std_dt) if valid_until_utc else (std_dt + timedelta(minutes=_DEFAULT_RELEASE_VALIDITY_MIN))
    if valid_dt is None:
        valid_dt = std_dt + timedelta(minutes=_DEFAULT_RELEASE_VALIDITY_MIN)

    validity_margin_min = round((valid_dt - ctot_dt).total_seconds() / 60.0, 1)
    release_validity_breached = ctot_dt > valid_dt

    projected_fdp_hr = round(p_fdp + effective_delay_min / 60.0, 2)
    fdp_margin_hr = round(m_fdp - projected_fdp_hr, 2)
    fdp_breached = projected_fdp_hr > m_fdp

    reasons: List[str] = []
    if release_validity_breached:
        reasons.append(
            f"CTOT ({iso_utc(ctot_dt)}) exceeds CCAR-121.687 release validity ({iso_utc(valid_dt)}) by {abs(validity_margin_min):.1f} min."
        )
    if fdp_breached:
        reasons.append(
            f"Projected crew FDP ({projected_fdp_hr:.2f} hr) exceeds CCAR-121 Part P limit ({m_fdp:.2f} hr) by {abs(fdp_margin_hr):.2f} hr."
        )

    if release_validity_breached or fdp_breached:
        recommendation = "RE_DISPATCH_REQUIRED"
    elif delay_min >= 30.0 or validity_margin_min <= 15.0 or (p_fdp > 0.0 and fdp_margin_hr <= 0.5):
        recommendation = "SLOT_WARNING"
        if delay_min >= 30.0:
            reasons.append(f"ATFM CTOT delay is {delay_min:.1f} min; monitor APU/taxi fuel and release window.")
        if validity_margin_min <= 15.0:
            reasons.append(f"Only {validity_margin_min:.1f} min remaining before CCAR-121.687 release expiration.")
        if p_fdp > 0.0 and fdp_margin_hr <= 0.5:
            reasons.append(f"Crew FDP margin tightened to {fdp_margin_hr:.2f} hr.")
    else:
        recommendation = "WITHIN_WINDOW"
        reasons.append(f"CTOT delay ({delay_min:+.1f} min) is within release validity and crew FDP limits.")

    return {
        "ok": True,
        "std_utc": iso_utc(std_dt),
        "ctot_utc": iso_utc(ctot_dt),
        "valid_until_utc": iso_utc(valid_dt),
        "delay_min": delay_min,
        "validity_margin_min": validity_margin_min,
        "release_validity_breached": release_validity_breached,
        "planned_fdp_hr": round(p_fdp, 2),
        "max_fdp_hr": round(m_fdp, 2),
        "projected_fdp_hr": projected_fdp_hr,
        "fdp_margin_hr": fdp_margin_hr,
        "fdp_breached": fdp_breached,
        "recommendation": recommendation,
        "reasons": reasons,
        "regulatory_refs": ["CCAR-121.687", "CCAR-121-P"],
    }


def build_atmb_message(
    msg_type: str,
    flight_no: str,
    dep_icao: str,
    dest_icao: str,
    eobt_hhmm: str,
    dof_yymmdd: str,
    ctot_hhmm: Optional[str] = None,
    extra: str = "",
) -> str:
    """
    Build a sanitized, round-trip-valid ICAO Doc 4444 / CAAC ATMB or NTFM telex message.
    Supports: `FPL`, `DLA`, `CHG`, `CNL`, `DEP`, `ARR`, `SAM`, `SRM`, `SLC`.
    """
    mt = _sanitize_token(msg_type, pattern=r"[^A-Z]", max_len=6) or "FPL"
    flt = _sanitize_token(flight_no, pattern=r"[^A-Z0-9]", max_len=12) or "UNKNOWN"
    dep = _sanitize_token(dep_icao, pattern=r"[^A-Z]", max_len=4) or "ZZZZ"
    dest = _sanitize_token(dest_icao, pattern=r"[^A-Z]", max_len=4) or "ZZZZ"
    eobt = _normalize_hhmm(eobt_hhmm) or "0000"
    dof = re.sub(r"[^0-9]", "", str(dof_yymmdd or ""))
    if len(dof) == 8:
        dof = dof[2:]
    if len(dof) != 6:
        dof = datetime.now(timezone.utc).strftime("%y%m%d")
    ctot = _normalize_hhmm(ctot_hhmm) if ctot_hhmm else None
    # Strip parens/control chars from extra to prevent ICAO telex injection
    extra_clean, _ = _sanitize_text(extra, max_chars=512)
    extra_clean = re.sub(r"[()\r\n]+", " ", extra_clean).strip()

    if mt in ("SAM", "SRM", "SLC"):
        lines = [
            f"-TITLE {mt}",
            f"-ARCID {flt}",
            f"-ADEP {dep}",
            f"-ADES {dest}",
            f"-EOBD {dof}",
            f"-EOBT {eobt}",
        ]
        if mt == "SAM" and ctot:
            lines.append(f"-CTOT {ctot}")
        elif mt == "SRM" and ctot:
            lines.append(f"-NEWCTOT {ctot}")
        if extra_clean:
            if extra_clean.startswith("-"):
                lines.append(extra_clean)
            else:
                lines.append(f"-RMK {extra_clean}")
        return "\n".join(lines)

    if mt == "FPL":
        # Allow callers to supply route/acft/other info in extra, or provide clean defaults
        acft = "B738/M"
        equip = "SDE2E3FGHIJ1RWXYZ/LB1"
        route = "K0850S1070 DCT"
        eet = "0200"
        f18_parts = [f"DOF/{dof}"]
        if ctot:
            f18_parts.append(f"CTOT/{ctot}")
        if extra_clean:
            f18_parts.append(extra_clean)
        return (
            f"(FPL-{flt}-IS\n"
            f"-{acft}-{equip}\n"
            f"-{dep}{eobt}\n"
            f"-{route}\n"
            f"-{dest}{eet}\n"
            f"-{' '.join(f18_parts)})"
        )

    if mt == "DLA":
        tail = f"-DOF/{dof}"
        if extra_clean:
            tail += f"-{extra_clean}" if not extra_clean.startswith("-") else extra_clean
        elif ctot:
            tail += f"-NEW_EOBT/{ctot}"
        return f"(DLA-{flt}-{dep}{eobt}-{dest}{tail})"

    if mt == "CHG":
        tail = f"-DOF/{dof}"
        if extra_clean:
            tail += f"-{extra_clean}" if not extra_clean.startswith("-") else extra_clean
        return f"(CHG-{flt}-{dep}{eobt}-{dest}{tail})"

    if mt == "CNL":
        tail = f"-DOF/{dof}"
        if extra_clean:
            tail += f"-{extra_clean}" if not extra_clean.startswith("-") else extra_clean
        return f"(CNL-{flt}-{dep}{eobt}-{dest}{tail})"

    if mt == "DEP":
        tail = f"-DOF/{dof}"
        if extra_clean:
            tail += f" {extra_clean}"
        return f"(DEP-{flt}-{dep}{eobt}-{dest}{tail})"

    if mt == "ARR":
        tail = f"-DOF/{dof}"
        if extra_clean:
            tail += f" {extra_clean}"
        return f"(ARR-{flt}-{dep}-{dest}{eobt}{tail})"

    # Generic ICAO fallback
    tail = f"-DOF/{dof}" + (f"-{extra_clean}" if extra_clean else "")
    return f"({mt}-{flt}-{dep}{eobt}-{dest}{tail})"


# ---------------------------------------------------------------------------
# 3. ACARS OOOI / POS, ADS-B JSON & BeiDou Short Message (北斗短报文) Ingestor
# ---------------------------------------------------------------------------


def _evaluate_fuel_vs_ofp(
    fob_kg: Optional[float],
    planned_ofp: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compare live `fob_kg` against `planned_ofp` (`planned_burn_kg`, `final_reserve_kg`, `block_fuel_kg`)."""
    if fob_kg is None or not isinstance(planned_ofp, dict) or not planned_ofp:
        return {
            "fuel_evaluated": False,
            "expected_fob_kg": None,
            "fuel_delta_kg": None,
            "fuel_deviation_pct": None,
            "burn_deviation_pct": None,
            "reserve_margin_kg": None,
            "fuel_alert": "NOMINAL",
            "recommended_action": "MONITOR_NORMAL",
            "advisory": "No OFP baseline or live FOB available for fuel deviation evaluation.",
        }

    block_fuel = _safe_float(planned_ofp.get("block_fuel_kg"))
    takeoff_fuel = _safe_float(planned_ofp.get("takeoff_fuel_kg"))
    taxi_fuel = _safe_float(planned_ofp.get("taxi_fuel_kg", planned_ofp.get("taxi_kg", 0.0))) or 0.0
    planned_burn = _safe_float(planned_ofp.get("planned_burn_kg"))
    trip_fuel = _safe_float(planned_ofp.get("trip_fuel_kg", planned_ofp.get("trip_kg")))
    altn_fuel = _safe_float(planned_ofp.get("alternate_fuel_kg", planned_ofp.get("alternate_kg", 0.0))) or 0.0
    final_reserve = _safe_float(planned_ofp.get("final_reserve_kg"))
    explicit_expected_fob = _safe_float(planned_ofp.get("planned_fob_kg", planned_ofp.get("expected_fob_kg")))

    start_fuel: Optional[float] = None
    if takeoff_fuel is not None:
        start_fuel = takeoff_fuel
    elif block_fuel is not None:
        start_fuel = max(0.0, block_fuel - taxi_fuel)

    expected_fob: Optional[float] = None
    if explicit_expected_fob is not None:
        expected_fob = explicit_expected_fob
    elif start_fuel is not None and planned_burn is not None:
        expected_fob = max(0.0, start_fuel - planned_burn)
    elif start_fuel is not None:
        expected_fob = start_fuel

    fuel_delta_kg: Optional[float] = None
    fuel_deviation_pct: Optional[float] = None
    burn_deviation_pct: Optional[float] = None

    if expected_fob is not None:
        fuel_delta_kg = round(fob_kg - expected_fob, 1)
        if expected_fob > 0:
            fuel_deviation_pct = round(((fob_kg - expected_fob) / expected_fob) * 100.0, 2)

    if start_fuel is not None and planned_burn is not None and planned_burn > 0:
        actual_burn = start_fuel - fob_kg
        burn_deviation_pct = round(((actual_burn - planned_burn) / planned_burn) * 100.0, 2)

    reserve_margin_kg: Optional[float] = None
    projected_landing_efob: Optional[float] = None
    if final_reserve is not None:
        reserve_margin_kg = round(fob_kg - final_reserve, 1)
    if trip_fuel is not None and planned_burn is not None:
        rem_burn = max(0.0, trip_fuel - planned_burn)
        projected_landing_efob = round(fob_kg - rem_burn, 1)

    # Alert classification (CCAR-121.657 / ICAO Annex 6 §4.3.7)
    is_reserve_critical = False
    is_overburn_warning = False

    if final_reserve is not None:
        if fob_kg <= final_reserve * 1.15:
            is_reserve_critical = True
        elif projected_landing_efob is not None and projected_landing_efob < final_reserve:
            is_reserve_critical = True
        elif projected_landing_efob is not None and altn_fuel > 0 and projected_landing_efob < (final_reserve + altn_fuel):
            is_overburn_warning = True

    if not is_reserve_critical:
        if fuel_deviation_pct is not None and fuel_deviation_pct <= -5.0:
            is_overburn_warning = True
        elif burn_deviation_pct is not None and burn_deviation_pct >= 8.0:
            is_overburn_warning = True

    if is_reserve_critical:
        alert = "RESERVE_CRITICAL"
        action = "DECLARE_MINIMUM_OR_MAYDAY_FUEL_AND_INITIATE_DIVERSION"
        advisory = (
            f"CRITICAL: Live FOB {fob_kg:.0f} kg threatens CCAR-121.657 final reserve "
            f"({final_reserve:.0f} kg). Coordinate immediate enroute diversion & priority ATC handling."
        )
    elif is_overburn_warning:
        alert = "OVERBURN_WARNING"
        action = "EVALUATE_OPTIMAL_FL_REDUCTION_AND_ENROUTE_ALTERNATE"
        advisory = (
            f"WARNING: Fuel burn exceeds OFP baseline (FOB delta {fuel_delta_kg:+.0f} kg, "
            f"{fuel_deviation_pct:+.1f}%). Review cruise level, Cost Index / LRC, and alternate weather."
            if fuel_delta_kg is not None and fuel_deviation_pct is not None
            else "WARNING: Projected landing EFOB encroaching on alternate + final reserve fuel line."
        )
    else:
        alert = "NOMINAL"
        action = "CONTINUE_ON_PLAN_MONITOR_NEXT_WAYPOINT"
        advisory = (
            f"Fuel state nominal (FOB {fob_kg:.0f} kg vs planned {expected_fob:.0f} kg, "
            f"{fuel_deviation_pct:+.1f}%)."
            if expected_fob is not None and fuel_deviation_pct is not None
            else f"Fuel state nominal (FOB {fob_kg:.0f} kg)."
        )

    return {
        "fuel_evaluated": True,
        "expected_fob_kg": round(expected_fob, 1) if expected_fob is not None else None,
        "fuel_delta_kg": fuel_delta_kg,
        "fuel_deviation_pct": fuel_deviation_pct,
        "burn_deviation_pct": burn_deviation_pct,
        "reserve_margin_kg": reserve_margin_kg,
        "projected_landing_efob_kg": projected_landing_efob,
        "fuel_alert": alert,
        "recommended_action": action,
        "advisory": advisory,
    }


def _parse_metric_or_imperial_alt(token: str) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """Return `(alt_ft, alt_m, flight_level)` from FL351, S1070, 10700m, 35100ft."""
    s = str(token or "").strip().upper()
    m_fl = re.fullmatch(r"(?:FL|F)(\d{2,3})", s)
    if m_fl:
        fl = int(m_fl.group(1))
        alt_ft = fl * 100
        alt_m = int(round(alt_ft / _FT_PER_METER))
        return alt_ft, alt_m, fl
    m_s = re.fullmatch(r"S(\d{3,4})", s)
    if m_s:
        # CAAC metric flight level in tens of meters (e.g. S1070 = 10700m)
        alt_m = int(m_s.group(1)) * 10
        alt_ft = int(round(alt_m * _FT_PER_METER))
        fl = int(round(alt_ft / 100.0))
        return alt_ft, alt_m, fl
    m_m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:M|米)", s)
    if m_m:
        alt_m = int(round(float(m_m.group(1))))
        alt_ft = int(round(alt_m * _FT_PER_METER))
        fl = int(round(alt_ft / 100.0))
        return alt_ft, alt_m, fl
    m_ft = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:FT|英尺)", s)
    if m_ft:
        alt_ft = int(round(float(m_ft.group(1))))
        alt_m = int(round(alt_ft / _FT_PER_METER))
        fl = int(round(alt_ft / 100.0))
        return alt_ft, alt_m, fl
    return None, None, None


def parse_flight_watch_message(
    raw_text: Union[str, Dict[str, Any]],
    planned_ofp: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Unified Flight Following Ingestor supporting:
    1. ACARS OOOI (`OUT 1005Z`, `OFF 1018Z`, `ON 1202Z`, `IN 1210Z`)
    2. ACARS POS (`POS CCA101 N3512.4 E11725.8 FL351 FOB 5420 WIND 270/48 OAT -52`)
    3. ADS-B JSON (`{"callsign":"CCA101","lat":35.2,"lon":117.4,"alt_ft":35100,"gs_kt":465,"fob_kg":5420}`)
    4. BeiDou Short Message / 北斗短报文 (`$BDTXR,...` or structured Chinese KV `北斗位置报 ...`)

    Evaluates live `fob_kg` against `planned_ofp` to flag `fuel_deviation_pct`,
    `fuel_alert` (`NOMINAL` / `OVERBURN_WARNING` / `RESERVE_CRITICAL`), and recommended dispatcher action.
    """
    warnings: List[str] = []
    errors: List[str] = []

    result: Dict[str, Any] = {
        "ok": False,
        "protocol": None,
        "callsign": None,
        "flight_no": None,
        "dep_icao": None,
        "dest_icao": None,
        "lifecycle_state": None,
        "oooi_event": None,
        "oooi_stage": None,
        "oooi_times": {},
        "lat": None,
        "lon": None,
        "alt_ft": None,
        "alt_m": None,
        "flight_level": None,
        "gs_kt": None,
        "fob_kg": None,
        "wind_dir_deg": None,
        "wind_spd_kt": None,
        "oat_c": None,
        "oxygen_status": None,
        "fuel_evaluated": False,
        "expected_fob_kg": None,
        "fuel_delta_kg": None,
        "fuel_deviation_pct": None,
        "burn_deviation_pct": None,
        "reserve_margin_kg": None,
        "fuel_alert": "NOMINAL",
        "recommended_action": "MONITOR_NORMAL",
        "advisory": "",
        "warnings": warnings,
        "errors": errors,
    }

    # Pre-check dict input as ADS-B JSON directly
    json_obj: Optional[Dict[str, Any]] = None
    text = ""
    if isinstance(raw_text, dict):
        json_obj = raw_text
    else:
        text, s_warns = _sanitize_text(raw_text)
        warnings.extend(s_warns)
        if not text:
            errors.append("Empty flight watch message.")
            return result
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    json_obj = parsed
            except Exception as exc:
                errors.append(f"Malformed ADS-B JSON payload: {exc}")
                return result

    # --- Format 1: ADS-B JSON ---
    if json_obj is not None:
        result["protocol"] = "ADSB_JSON"
        cs = str(json_obj.get("callsign") or json_obj.get("flight_no") or json_obj.get("flight") or "").strip().upper()
        cs = _sanitize_token(cs, pattern=r"[^A-Z0-9]", max_len=12) or None
        lat = _safe_float(json_obj.get("lat", json_obj.get("latitude")))
        lon = _safe_float(json_obj.get("lon", json_obj.get("longitude")))
        if lat is not None and abs(lat) > 90.0:
            warnings.append(f"Out-of-range latitude ignored: {lat}")
            lat = None
        if lon is not None and abs(lon) > 180.0:
            warnings.append(f"Out-of-range longitude ignored: {lon}")
            lon = None

        alt_ft = _safe_float(json_obj.get("alt_ft", json_obj.get("altitude_ft")))
        alt_m = _safe_float(json_obj.get("alt_m", json_obj.get("baro_altitude_m")))
        fl = _safe_int(json_obj.get("flight_level", json_obj.get("fl")))
        if alt_ft is None and alt_m is not None:
            alt_ft = round(alt_m * _FT_PER_METER)
        elif alt_ft is None and fl is not None:
            alt_ft = fl * 100.0
        if alt_m is None and alt_ft is not None:
            alt_m = round(alt_ft / _FT_PER_METER)
        if fl is None and alt_ft is not None:
            fl = int(round(alt_ft / 100.0))

        gs_kt = _safe_float(json_obj.get("gs_kt", json_obj.get("ground_speed_kt", json_obj.get("velocity_kt"))))
        if gs_kt is not None and gs_kt < 0:
            gs_kt = None
        fob_kg = _safe_float(json_obj.get("fob_kg", json_obj.get("fob")))
        if fob_kg is not None and fob_kg < 0:
            fob_kg = None

        on_ground = json_obj.get("on_ground")
        if on_ground is True:
            lc = "RELEASED"
        elif on_ground is False or (alt_ft is not None and alt_ft >= 500) or (gs_kt is not None and gs_kt >= 60):
            lc = "AIRBORNE"
        else:
            lc = "RELEASED"

        if cs is None and lat is None and lon is None and alt_ft is None and fob_kg is None:
            errors.append("ADS-B JSON payload lacks callsign, position, altitude, and FOB fields.")
            return result

        result.update(
            {
                "ok": True,
                "callsign": cs,
                "flight_no": cs,
                "lifecycle_state": lc,
                "lat": round(lat, 5) if lat is not None else None,
                "lon": round(lon, 5) if lon is not None else None,
                "alt_ft": int(round(alt_ft)) if alt_ft is not None else None,
                "alt_m": int(round(alt_m)) if alt_m is not None else None,
                "flight_level": fl,
                "gs_kt": round(gs_kt, 1) if gs_kt is not None else None,
                "fob_kg": round(fob_kg, 1) if fob_kg is not None else None,
            }
        )
        result.update(_evaluate_fuel_vs_ofp(result["fob_kg"], planned_ofp))
        return result

    upper = text.upper()

    # --- Format 2: BeiDou Short Message (北斗短报文 RDSS) ---
    is_beidou_nmea = upper.startswith(("$BDTXR", "$BDPOS", "$BDGGA", "$BDFKI"))
    is_beidou_zh = ("北斗" in text) or any(k in text for k in ("纬度", "经度", "剩油"))
    if is_beidou_nmea or is_beidou_zh:
        result["protocol"] = "BEIDOU_RDSS"
        if is_beidou_nmea:
            # Strip optional NMEA *checksum
            core = text.split("*", 1)[0].strip()
            parts = [p.strip() for p in core.split(",") if p.strip()]
            for tok in parts[1:]:
                tu = tok.upper()
                # Route pair e.g. ZUUU-ZULS
                m_pair = re.fullmatch(r"([A-Z]{4})-([A-Z]{4})", tu)
                if m_pair:
                    result["dep_icao"] = m_pair.group(1)
                    result["dest_icao"] = m_pair.group(2)
                    continue
                # Callsign e.g. CCA4401
                if result["callsign"] is None and re.fullmatch(r"[A-Z]{2,3}\d{2,5}[A-Z]?", tu):
                    result["callsign"] = tu
                    result["flight_no"] = tu
                    continue
                # Lat / Lon
                if result["lat"] is None and (tu.startswith(("N", "S")) or tu.endswith(("N", "S"))):
                    lat_v = _parse_coord_token(tu, is_lon=False)
                    if lat_v is not None:
                        result["lat"] = lat_v
                        continue
                if result["lon"] is None and (tu.startswith(("E", "W")) or tu.endswith(("E", "W"))):
                    lon_v = _parse_coord_token(tu, is_lon=True)
                    if lon_v is not None:
                        result["lon"] = lon_v
                        continue
                # Altitude: S1070 / FL351 / 10700M / 35100FT
                a_ft, a_m, fl = _parse_metric_or_imperial_alt(tu)
                if a_ft is not None and result["alt_ft"] is None:
                    result["alt_ft"], result["alt_m"], result["flight_level"] = a_ft, a_m, fl
                    continue
                # FOB: FOB6800 / FOB:6800 / FOB6.8T
                m_fob = re.fullmatch(r"FOB[:/=]?(\d+(?:\.\d+)?)(T|KG|K)?", tu)
                if m_fob:
                    val = float(m_fob.group(1))
                    if m_fob.group(2) == "T":
                        val *= 1000.0
                    result["fob_kg"] = round(val, 1)
                    continue
                # Ground speed: GS455 / 455KT
                m_gs = re.fullmatch(r"(?:GS[:/=]?(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)KT)", tu)
                if m_gs:
                    result["gs_kt"] = round(float(m_gs.group(1) or m_gs.group(2)), 1)
                    continue
                # High-plateau oxygen status: O2OK / O2LOW / O2WARN
                if tu.startswith("O2"):
                    status_tag = tu[2:].lstrip(":/=_") or "OK"
                    result["oxygen_status"] = status_tag
                    continue
        else:
            # Structured Chinese / KV BeiDou report:
            # `北斗位置报 航班:CCA4401 纬度:29.85 经度:96.12 高度:10700m 剩油:6800kg`
            m_flt = re.search(r"(?:航班|呼号|CALLSIGN|FLIGHT)\s*[:：=]\s*([A-Za-z0-9]{3,12})", text, re.IGNORECASE)
            if m_flt:
                cs = m_flt.group(1).upper()
                result["callsign"] = cs
                result["flight_no"] = cs
            m_route = re.search(r"(?:航线|航段|ROUTE)\s*[:：=]\s*([A-Za-z]{4})[-/]([A-Za-z]{4})", text, re.IGNORECASE)
            if m_route:
                result["dep_icao"] = m_route.group(1).upper()
                result["dest_icao"] = m_route.group(2).upper()
            m_lat = re.search(r"(?:纬度|LAT)\s*[:：=]\s*([NSEW北南纬\d.+-]+)", text, re.IGNORECASE)
            if m_lat:
                result["lat"] = _parse_coord_token(m_lat.group(1), is_lon=False)
            m_lon = re.search(r"(?:经度|LON)\s*[:：=]\s*([NSEW东西经\d.+-]+)", text, re.IGNORECASE)
            if m_lon:
                result["lon"] = _parse_coord_token(m_lon.group(1), is_lon=True)
            m_alt = re.search(r"(?:高度|ALT|FL)\s*[:：=]\s*([A-Za-z0-9.]+(?:米|英尺)?)", text, re.IGNORECASE)
            if m_alt:
                raw_alt = m_alt.group(1).upper()
                a_ft, a_m, fl = _parse_metric_or_imperial_alt(raw_alt)
                if a_ft is None:
                    # Plain numeric Chinese altitude defaults to meters (CAAC metric airspace)
                    alt_num = _safe_float(raw_alt)
                    if alt_num is not None:
                        a_m = int(round(alt_num))
                        a_ft = int(round(a_m * _FT_PER_METER))
                        fl = int(round(a_ft / 100.0))
                result["alt_ft"], result["alt_m"], result["flight_level"] = a_ft, a_m, fl
            m_fob = re.search(r"(?:剩油|油量|FOB)\s*[:：=]\s*(\d+(?:\.\d+)?)\s*(kg|k|t|吨|公斤)?", text, re.IGNORECASE)
            if m_fob:
                val = float(m_fob.group(1))
                unit = (m_fob.group(2) or "kg").lower()
                if unit in ("t", "吨"):
                    val *= 1000.0
                result["fob_kg"] = round(val, 1)
            m_gs = re.search(r"(?:地速|速度|GS)\s*[:：=]\s*(\d+(?:\.\d+)?)\s*(kt|km/h|kmh)?", text, re.IGNORECASE)
            if m_gs:
                spd = float(m_gs.group(1))
                unit = (m_gs.group(2) or "kt").lower()
                if unit in ("km/h", "kmh"):
                    spd /= 1.852
                result["gs_kt"] = round(spd, 1)
            m_o2 = re.search(r"(?:氧气|O2)\s*[:：=]\s*([^\s,]+)", text, re.IGNORECASE)
            if m_o2:
                o2_raw = m_o2.group(1).upper()
                result["oxygen_status"] = "OK" if o2_raw in ("OK", "NORMAL", "正常") else o2_raw

        if result["callsign"] is None and result["lat"] is None and result["fob_kg"] is None:
            errors.append("BeiDou short message contained no recognizable callsign, position, or FOB.")
            return result

        result["ok"] = True
        result["lifecycle_state"] = "AIRBORNE" if (result["alt_ft"] is None or result["alt_ft"] >= 500) else "RELEASED"
        result.update(_evaluate_fuel_vs_ofp(result["fob_kg"], planned_ofp))
        if result["oxygen_status"] and result["oxygen_status"] not in ("OK", "NORMAL"):
            warnings.append(f"BeiDou plateau oxygen alert: {result['oxygen_status']}")
        return result

    # --- Format 3: ACARS POS ---
    # e.g. `POS CCA101 N3512.4 E11725.8 FL351 FOB 5420 WIND 270/48 OAT -52`
    is_acars_pos = bool(
        re.search(r"\bPOS\b", upper)
        or (
            re.search(r"\b[NS]\d{2,4}(?:\.\d+)?\b", upper)
            and re.search(r"\b[EW]\d{2,5}(?:\.\d+)?\b", upper)
        )
    )
    if is_acars_pos:
        result["protocol"] = "ACARS_POS"
        m_cs = re.search(r"\bPOS\s+([A-Z]{2,3}\d{2,5}[A-Z]?)\b", upper)
        if not m_cs:
            m_cs = re.search(r"\b([A-Z]{2,3}\d{2,5}[A-Z]?)\b", upper)
        if m_cs:
            result["callsign"] = m_cs.group(1)
            result["flight_no"] = m_cs.group(1)

        m_lat = re.search(r"\b([NS]\d{2,4}(?:\.\d+)?|\d{2}(?:\.\d+)?[NS])\b", upper)
        if m_lat:
            result["lat"] = _parse_coord_token(m_lat.group(1), is_lon=False)
        m_lon = re.search(r"\b([EW]\d{2,5}(?:\.\d+)?|\d{2,3}(?:\.\d+)?[EW])\b", upper)
        if m_lon:
            result["lon"] = _parse_coord_token(m_lon.group(1), is_lon=True)

        m_alt = re.search(r"\b(FL\d{2,3}|S\d{3,4}|\d{4,5}FT|\d{4,5}M)\b", upper)
        if m_alt:
            a_ft, a_m, fl = _parse_metric_or_imperial_alt(m_alt.group(1))
            result["alt_ft"], result["alt_m"], result["flight_level"] = a_ft, a_m, fl

        m_fob = re.search(r"\bFOB\s*[:/=]?\s*(\d+(?:\.\d+)?)\s*(T|KG|K)?\b", upper)
        if m_fob:
            val = float(m_fob.group(1))
            if m_fob.group(2) == "T":
                val *= 1000.0
            result["fob_kg"] = round(val, 1)

        m_wind = re.search(r"\b(?:WIND|WND)\s*[:/=]?\s*(\d{3})\s*/\s*(\d{1,3})(?:KT)?\b", upper)
        if m_wind:
            wdir = int(m_wind.group(1))
            wspd = int(m_wind.group(2))
            if 0 <= wdir <= 360:
                result["wind_dir_deg"] = wdir
                result["wind_spd_kt"] = wspd

        m_oat = re.search(r"\b(?:OAT|SAT)\s*[:/=]?\s*([+-]?|M)(\d{1,2})\b", upper)
        if m_oat:
            sign = -1 if m_oat.group(1) in ("-", "M") else 1
            result["oat_c"] = sign * int(m_oat.group(2))

        m_gs = re.search(r"\bGS\s*[:/=]?\s*(\d{2,3})(?:KT)?\b", upper)
        if m_gs:
            result["gs_kt"] = float(m_gs.group(1))

        if result["lat"] is None and result["lon"] is None and result["alt_ft"] is None and result["fob_kg"] is None:
            errors.append("ACARS POS message contained no recognizable position, altitude, or FOB.")
            return result

        result["ok"] = True
        result["lifecycle_state"] = "AIRBORNE"
        result.update(_evaluate_fuel_vs_ofp(result["fob_kg"], planned_ofp))
        return result

    # --- Format 4: ACARS OOOI (`OUT 1005Z`, `OFF 1018Z`, `ON 1202Z`, `IN 1210Z`) ---
    oooi_matches = re.findall(r"\b(OUT|OFF|ON|IN)\s*[:/=]?\s*(\d{4})Z?\b", upper)
    if oooi_matches:
        result["protocol"] = "ACARS_OOOI"
        oooi_times: Dict[str, str] = {}
        for ev, hhmm_raw in oooi_matches:
            hhmm = _normalize_hhmm(hhmm_raw)
            if hhmm:
                oooi_times[ev] = f"{hhmm}Z"
            else:
                warnings.append(f"Invalid OOOI time for {ev}: {hhmm_raw}")

        if not oooi_times:
            errors.append("ACARS OOOI message had no valid HHMMZ timestamps.")
            return result

        # Determine latest milestone by operational phase precedence: IN > ON > OFF > OUT
        latest_ev = max(oooi_times.keys(), key=lambda e: _OOOI_PRECEDENCE.index(e))
        result["oooi_event"] = latest_ev
        result["oooi_stage"] = _OOOI_TO_STAGE[latest_ev]
        result["lifecycle_state"] = _OOOI_TO_LIFECYCLE[latest_ev]
        result["oooi_times"] = oooi_times

        # Optional callsign, route, and FOB attached to OOOI message
        m_cs = re.search(r"\b([A-Z]{2,3}\d{2,5}[A-Z]?)\b", upper)
        if m_cs and m_cs.group(1) not in ("OUT", "OFF", "IN", "ON"):
            result["callsign"] = m_cs.group(1)
            result["flight_no"] = m_cs.group(1)
        m_pair = re.search(r"\b([A-Z]{4})-([A-Z]{4})\b", upper)
        if m_pair:
            result["dep_icao"] = m_pair.group(1)
            result["dest_icao"] = m_pair.group(2)
        m_fob = re.search(r"\bFOB\s*[:/=]?\s*(\d+(?:\.\d+)?)\s*(T|KG|K)?\b", upper)
        if m_fob:
            val = float(m_fob.group(1))
            if m_fob.group(2) == "T":
                val *= 1000.0
            result["fob_kg"] = round(val, 1)

        # Compute flight/block times when paired milestones exist
        def _hhmm_diff(t1: str, t2: str) -> int:
            m1 = int(t1[:2]) * 60 + int(t1[2:4])
            m2 = int(t2[:2]) * 60 + int(t2[2:4])
            diff = m2 - m1
            return diff + 1440 if diff < 0 else diff

        if "OFF" in oooi_times and "ON" in oooi_times:
            result["flight_time_min"] = _hhmm_diff(oooi_times["OFF"], oooi_times["ON"])
        if "OUT" in oooi_times and "IN" in oooi_times:
            result["block_time_min"] = _hhmm_diff(oooi_times["OUT"], oooi_times["IN"])

        result["ok"] = True
        fuel_eval = _evaluate_fuel_vs_ofp(result["fob_kg"], planned_ofp)
        result.update(fuel_eval)
        if not fuel_eval["fuel_evaluated"]:
            action_by_ev = {
                "OUT": "START_TAXI_TIMER_MONITOR_CTOT",
                "OFF": "ACTIVATE_ENROUTE_FLIGHT_WATCH",
                "ON": "LOG_TOUCHDOWN_AWAIT_IN_BLOCK",
                "IN": "COMPLETE_FLIGHT_ARCHIVE_OOOI",
            }
            result["recommended_action"] = action_by_ev[latest_ev]
            result["advisory"] = f"ACARS {latest_ev} recorded at {oooi_times[latest_ev]} -> lifecycle {result['lifecycle_state']}."
        return result

    errors.append(
        "Unrecognized flight watch format (expected ACARS OOOI, ACARS POS, ADS-B JSON, or BeiDou RDSS short message)."
    )
    return result


def parse_china_occ_message(
    raw_text: Union[str, Dict[str, Any]],
    planned_ofp: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Convenience auto-router dispatching any SITA/ATMB/ACARS/ADS-B/BeiDou message to its codec."""
    if isinstance(raw_text, dict):
        if any(k in raw_text for k in ("pax_delta", "cargo_delta_kg", "baggage_delta_kg")):
            return parse_dcs_lmc(raw_text)
        return parse_flight_watch_message(raw_text, planned_ofp=planned_ofp)

    text, _ = _sanitize_text(raw_text)
    upper = text.upper()
    if upper.startswith("LDM") or "\nLDM\n" in upper:
        return parse_sita_ldm(text)
    if upper.startswith("CPM") or "\nCPM\n" in upper:
        return parse_sita_cpm(text)
    if re.match(r"^(?:SI\s+)?LMC\b", upper) or "临近更改" in text:
        return parse_dcs_lmc(text)
    if re.search(r"\((?:FPL|CHG|DLA|CNL|DEP|ARR|ACK|REJ|MAN)-", upper) or re.search(
        r"\b(?:SAM|SRM|SLC)\b|\bCTOT\s*[=:/]", upper
    ):
        return parse_atmb_message(text)
    return parse_flight_watch_message(text, planned_ofp=planned_ofp)

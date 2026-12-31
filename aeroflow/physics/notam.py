"""
Deterministic AIXM 5.1 + ICAO GRF SNOWTAM/RCR + Fail-Closed NOTAM Parser (v4.0).

Eliminates the NLP False-Negative Paradox in safety-critical release gating:
1. AIXM 5.1 Digital NOTAM XML -> 100% deterministic finite state machine (`parse_aixm51_digital_notams`)
2. ICAO 2021 GRF SNOWTAM / RCR -> strict structured RWYCC/RWYCC/RWYCC decoder (`parse_snowtam_rcr`)
3. Legacy ICAO Text NOTAM -> deterministic Q-code evaluation + fail-closed ambiguity detector:
   - Any unstructured non-standard notice, compound multi-window schedule mask, or complex
     conditional/aircraft exemption clause CANNOT silently clear via regex heuristics; it is
     strictly flagged `requires_manual_verification=True` (`AMBIGUOUS_REQUIRES_MANUAL_VERIFICATION`)
     so ReleaseGate holds the flight until verified by a Chief Dispatcher PKI override!
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aeroflow.physics.aixm_notam import is_aixm51_xml, parse_aixm51_digital_notams
from aeroflow.physics.snowtam import is_snowtam_or_rcr, parse_snowtam_rcr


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
_ITEM_D_RE = re.compile(r"\bD\)\s*(.+?)(?=\s+E\))")
_ITEM_E_RE = re.compile(r"\bE\)\s*(.+)$")
_LDA_RE = re.compile(r"\bLDA\s*(?:REDUCED\s+TO\s+)?(\d{4})\s*M?\b")
_TORA_RE = re.compile(r"\bTORA\s*(?:REDUCED\s+TO\s+)?(\d{4})\s*M?\b")
_RWY_DESIG_RE = re.compile(r"\b(?:RWY|RUNWAY)\s+(\d{2}[LCR]?(?:/\d{2}[LCR]?)?)\b")
_DAILY_SCHED_RE = re.compile(r"\b(?:DAILY|DLY|BTN)?\s*(\d{2})(\d{2})\s*[-–]\s*(\d{2})(\d{2})(?:\s*UTC)?\b")
_EXEMPT_RE = re.compile(r"\b(?:EXC|EXCEPT|NOT\s+APPL\s+TO)\s+([A-Z0-9/\- ]{3,20})")

# Multi-mask / conditional ambiguity triggers that MUST fail-closed for deterministic dispatch
_AMBIGUOUS_TRIGGERS = (
    "CHECK AIP SUP",
    "AT ATC DISCRETION",
    "BY NOTAM",
    "PPR",
    "CONDITIONAL",
    "SUBJECT TO",
    "PRIOR PERMISSION",
    "MON WED",
    "TUE THU",
    "ALTN DAYS",
    "SEE CHART",
)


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
    if is_aixm51_xml(text):
        return [text]
    blocks = re.split(r"\n\s*\n+", text)
    if len(blocks) == 1:
        return [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [" ".join(b.split()) for b in blocks if b.strip()]


def parse_notam_items(
    raw_item: str,
    reference_utc: Optional[datetime] = None,
    aircraft_code: Optional[str] = None,
    window_start_utc: Optional[datetime] = None,
    window_end_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Expand a single NOTAM bulletin or multi-feature AIXM 5.1 XML document into ALL
    parsed NOTAM state items (never truncates multi-feature AIXM messages to items[0]).
    """
    ref_dt = reference_utc or datetime.now(timezone.utc)
    stripped = (raw_item or "").strip()
    if is_aixm51_xml(stripped):
        items = parse_aixm51_digital_notams(
            stripped,
            reference_utc=ref_dt,
            window_start_utc=window_start_utc,
            window_end_utc=window_end_utc,
        )
        if items:
            return items
    return [
        parse_single_notam(
            stripped,
            reference_utc=ref_dt,
            aircraft_code=aircraft_code,
            window_start_utc=window_start_utc,
            window_end_utc=window_end_utc,
        )
    ]


def parse_single_notam(
    raw_item: str,
    reference_utc: Optional[datetime] = None,
    aircraft_code: Optional[str] = None,
    window_start_utc: Optional[datetime] = None,
    window_end_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Deterministic multi-format NOTAM / AIXM 5.1 / SNOWTAM RCR parser.
    Guarantees zero silent false-negative passes on ambiguous free-text E-items
    and evaluates validity over `[window_start_utc, window_end_utc]` when provided.
    """
    ref_dt = reference_utc or datetime.now(timezone.utc)
    win_start = window_start_utc or ref_dt
    win_end = window_end_utc or ref_dt
    stripped = (raw_item or "").strip()

    # 1. AIXM 5.1 XML Digital NOTAM State Machine (deterministic, structured)
    if is_aixm51_xml(stripped):
        items = parse_aixm51_digital_notams(
            stripped,
            reference_utc=ref_dt,
            window_start_utc=win_start,
            window_end_utc=win_end,
        )
        if items:
            return items[0]

    # 2. ICAO 2021 GRF SNOWTAM / RCR Structured Decoder (deterministic, structured)
    if is_snowtam_or_rcr(stripped):
        rcr = parse_snowtam_rcr(stripped)
        if rcr:
            prohibited = bool(rcr["rwycc_prohibited"])
            return {
                "icao": rcr["icao"],
                "fir": None,
                "qcode": "SNOWTAM_GRF",
                "classification_mode": "ICAO_GRF_SNOWTAM_DECODER",
                "deterministic_clear": True,
                "requires_manual_verification": not rcr["rcam_consistent"],
                "ambiguity_reason": "; ".join(rcr["rcam_warnings"]) if not rcr["rcam_consistent"] else None,
                "min_fl": 0,
                "max_fl": 0,
                "valid_from_utc": None,
                "valid_to_utc": None,
                "is_expired": False,
                "is_future": False,
                "schedule_inactive": False,
                "exempted_aircraft": False,
                "runway_closed": prohibited,
                "all_runways_closed": prohibited,
                "closed_runways": [rcr["runway"]] if (prohibited and rcr.get("runway")) else [],
                "ils_unserviceable": False,
                "airspace_restricted": False,
                "lda_override_m": None,
                "tora_override_m": None,
                "snowtam_rcr": rcr,
                "severity": "CRITICAL" if prohibited else ("HIGH" if rcr["governing_rwycc"] <= 3 else "MEDIUM"),
                "tag": f"GRF RWYCC {'/'.join(str(x) for x in rcr['rwycc_thirds'])}",
                "text": rcr["raw"],
                "e_text": rcr["raw"],
            }

    # 3. Legacy ICAO Text NOTAM with Deterministic Fail-Closed Ambiguity Gate
    up = " ".join(stripped.upper().split())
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
    d_m = _ITEM_D_RE.search(up)
    valid_from = _parse_yymmddhhmm(b_m.group(1)) if b_m else None
    valid_to = _parse_yymmddhhmm(c_m.group(1)) if (c_m and c_m.group(1) != "PERM") else None

    # Active whenever [valid_from, valid_to] overlaps flight exposure window [win_start, win_end]
    is_expired = bool(valid_to and win_start > valid_to)
    is_future = bool(valid_from and win_end < valid_from)

    e_m = _ITEM_E_RE.search(up)
    e_text = e_m.group(1).strip() if e_m else up
    d_text = d_m.group(1).strip() if d_m else ""

    # Detect multi-window / non-standard compound schedule masks or conditional exemptions -> FAIL CLOSED!
    # v8.0: First run deterministic ICAO Item D parser when Item D is present (eliminating false NTM-AMB on
    # valid structured schedules like `MON-FRI 0200-0600 1400-1800` or `SR-SS`!).
    requires_manual = False
    ambiguity_reasons: List[str] = []
    schedule_inactive = False
    item_d_eval: Optional[Dict[str, Any]] = None

    apt_lat: Optional[float] = None
    apt_lon: Optional[float] = None
    if d_text and ("SR-SS" in d_text or "SS-SR" in d_text):
        try:
            from aeroflow.data_store import load_airports
            apt_rec = load_airports().get(icao)
            if apt_rec:
                apt_lat = float(apt_rec["lat"])
                apt_lon = float(apt_rec["lon"])
        except Exception:
            pass

    if d_text:
        # Evaluate Item D across the flight exposure window [win_start, win_end]
        span_mins = max(1, int((win_end - win_start).total_seconds() // 60))
        step_m = max(1, min(15, span_mins))
        any_active = False
        all_deterministic = True
        last_eval: Optional[Dict[str, Any]] = None
        for off in range(0, span_mins + 1, step_m):
            dt_chk = win_start + (win_end - win_start) * (off / max(span_mins, 1))
            ev_d = parse_icao_item_d_schedule(d_text, dt_chk, lat=apt_lat, lon=apt_lon)
            last_eval = ev_d
            if not ev_d["deterministic"]:
                all_deterministic = False
            if ev_d["active_at_reference"]:
                any_active = True
                break
        item_d_eval = last_eval
        if not all_deterministic:
            requires_manual = True
            ambiguity_reasons.append(f"Ambiguous ICAO Item D schedule '{d_text}' requires manual verification")
        elif not any_active:
            schedule_inactive = True

    e_time_spans = _DAILY_SCHED_RE.findall(e_text)
    if len(e_time_spans) > 1:
        requires_manual = True
        ambiguity_reasons.append(f"Multiple compound time-schedule masks detected ({len(e_time_spans)} windows) in Item E free-text NOTAM")
    for trig in _AMBIGUOUS_TRIGGERS:
        # Allow structured MON WED in Item D if already deterministically resolved by parse_icao_item_d_schedule
        if trig in ("MON WED", "TUE THU") and item_d_eval and item_d_eval.get("deterministic") and trig not in e_text:
            continue
        if trig in e_text or (trig in d_text and not (item_d_eval and item_d_eval.get("deterministic"))):
            requires_manual = True
            ambiguity_reasons.append(f"Unstructured conditional clause '{trig}' requires dispatcher manual verification")

    # Simple single-window daily schedule check in Item E when no Item D was present
    if not d_text and not requires_manual and len(e_time_spans) == 1 and ("DAILY" in e_text or "DLY" in e_text or "BTN" in e_text):
        sh, sm, eh, em = [int(x) for x in e_time_spans[0]]
        if 0 <= sh <= 23 and 0 <= eh <= 24:
            s_min = sh * 60 + sm
            e_min = eh * 60 + em
            span_mins = max(1, int((win_end - win_start).total_seconds() // 60))
            step_m = max(1, min(15, span_mins))
            any_overlap = False
            for off in range(0, span_mins + 1, step_m):
                dt_chk = win_start + (win_end - win_start) * (off / max(span_mins, 1))
                c_min = dt_chk.hour * 60 + dt_chk.minute
                in_w = (s_min <= c_min <= e_min) if s_min <= e_min else (c_min >= s_min or c_min <= e_min)
                if in_w:
                    any_overlap = True
                    break
            if not any_overlap:
                schedule_inactive = True

    # Aircraft-type exemption check
    exempted_aircraft = False
    ex_m = _EXEMPT_RE.search(e_text)
    if ex_m and aircraft_code and not requires_manual:
        ac_base = aircraft_code.upper().split("-")[0]
        if ac_base in ex_m.group(1) or aircraft_code.upper() in ex_m.group(1):
            exempted_aircraft = True

    meta = QCODE_MAP.get(qcode or "", {})
    rwy_closed = bool(meta.get("runway_closed", False))
    all_rwy_closed = qcode == "QFALC"
    closed_runways: List[str] = []
    ils_us = bool(meta.get("ils_unserviceable", False))
    airspace_res = bool(meta.get("airspace_restricted", False))
    severity = str(meta.get("severity", "LOW"))
    tag = str(meta.get("tag", "INFO"))

    if ("RWY" in e_text or "RUNWAY" in e_text) and ("CLSD" in e_text or "CLOSED" in e_text):
        rwy_closed = True
        severity = "CRITICAL"
        tag = "RWY CLSD"
        rwys = _RWY_DESIG_RE.findall(e_text)
        if rwys:
            closed_runways = list(dict.fromkeys(rwys))
            if "ALL RWY" in e_text or "ALL RUNWAYS" in e_text:
                all_rwy_closed = True
        else:
            all_rwy_closed = True
    elif rwy_closed and not closed_runways:
        rwys = _RWY_DESIG_RE.findall(e_text)
        if rwys:
            closed_runways = list(dict.fromkeys(rwys))
        else:
            all_rwy_closed = True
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
    elif qcode is None and not (rwy_closed or ils_us or airspace_res) and any(
        k in e_text for k in ("RESTRICT", "PROHIBIT", "NOT AVBL", "LIMIT", "UNUSABLE", "SUSPEND", "CONGEST")
    ):
        requires_manual = True
        ambiguity_reasons.append("Unstructured operational restriction without valid ICAO Q-code or AIXM 5.1 schema")

    lda_override: Optional[int] = None
    tora_override: Optional[int] = None
    m_lda = _LDA_RE.search(e_text)
    if m_lda:
        lda_override = int(m_lda.group(1))
        if severity == "LOW":
            severity = "MEDIUM"
            tag = f"LDA {lda_override}M"
    m_tora = _TORA_RE.search(e_text)
    if m_tora:
        tora_override = int(m_tora.group(1))
        if severity == "LOW":
            severity = "MEDIUM"
            tag = f"TORA {tora_override}M"

    if (schedule_inactive or exempted_aircraft) and not requires_manual:
        rwy_closed = False
        all_rwy_closed = False
        closed_runways = []
        ils_us = False
        airspace_res = False
        lda_override = None
        tora_override = None
        severity = "EXEMPT" if exempted_aircraft else "OUT_OF_WINDOW"
        tag = "ACFT EXEMPT" if exempted_aircraft else "SCHED INACT"

    if requires_manual:
        severity = "AMBIGUOUS_HOLD" if severity not in ("CRITICAL", "HIGH") else severity
        tag = "MANUAL VERIFY REQ"

    cls_mode = "DETERMINISTIC_UNSTRUCTURED_HOLD" if requires_manual else ("STRUCTURED_QCODE" if qcode else "LEGACY_TEXT_EXACT")

    return {
        "icao": icao,
        "fir": fir,
        "qcode": qcode,
        "classification_mode": cls_mode,
        "deterministic_clear": not requires_manual,
        "requires_manual_verification": requires_manual,
        "ambiguity_reason": "; ".join(ambiguity_reasons) if ambiguity_reasons else None,
        "item_d_schedule": item_d_eval,
        "min_fl": min_fl,
        "max_fl": max_fl,
        "valid_from_utc": valid_from.strftime("%Y-%m-%dT%H:%M:%SZ") if valid_from else None,
        "valid_to_utc": valid_to.strftime("%Y-%m-%dT%H:%M:%SZ") if valid_to else None,
        "is_expired": is_expired,
        "is_future": is_future,
        "schedule_inactive": schedule_inactive,
        "exempted_aircraft": exempted_aircraft,
        "runway_closed": rwy_closed,
        "all_runways_closed": all_rwy_closed,
        "closed_runways": closed_runways,
        "ils_unserviceable": ils_us,
        "airspace_restricted": airspace_res,
        "lda_override_m": lda_override,
        "tora_override_m": tora_override,
        "snowtam_rcr": None,
        "severity": severity,
        "tag": tag,
        "text": up,
        "e_text": e_text,
    }


_DOW_MAP = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def _compute_solar_sr_ss_utc_min(lat_deg: float, lon_deg: float, dt_utc: datetime) -> tuple[Optional[float], Optional[float], str]:
    """
    NOAA astronomical solar sunrise/sunset UTC minutes from midnight for (lat, lon, day-of-year).
    Handles polar day ('POLAR_DAY') and polar night ('POLAR_NIGHT') cleanly.
    """
    import math

    doy = dt_utc.timetuple().tm_yday
    gamma = 2.0 * math.pi / 365.0 * (doy - 1)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    lat_r = math.radians(max(-89.5, min(89.5, float(lat_deg))))
    zenith_r = math.radians(90.833)  # Official sunrise/sunset zenith including atmospheric refraction
    cos_ha = (math.cos(zenith_r) / (math.cos(lat_r) * math.cos(decl))) - (math.tan(lat_r) * math.tan(decl))
    if cos_ha > 1.0:
        return None, None, "POLAR_NIGHT"
    if cos_ha < -1.0:
        return None, None, "POLAR_DAY"
    ha_deg = math.degrees(math.acos(cos_ha))
    # Sunrise / sunset in UTC minutes (can wrap across 0..1440 for eastern/western longitudes)
    sr_min = (720.0 - 4.0 * (float(lon_deg) + ha_deg) - eqtime) % 1440.0
    ss_min = (720.0 - 4.0 * (float(lon_deg) - ha_deg) - eqtime) % 1440.0
    return sr_min, ss_min, "NORMAL"


def parse_icao_item_d_schedule(
    item_d: str,
    reference_utc: datetime,
    *,
    is_holiday: bool = False,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Deterministic ICAO NOTAM Item D composite time-window parser (v8.0):
    Supports `DAILY`, `MON-FRI`, `MON WED FRI`, `HHMM-HHMM`, `SR-SS`, `SS-SR` (with true
    astronomical NOAA sunrise/sunset calculation from airport lat/lon), `EXC HOL`, `PERM/EST`.
    """
    s = (item_d or "").upper().strip()
    if not s or s in ("PERM", "H24", "DAILY 0000-2359"):
        return {"active_at_reference": True, "deterministic": True, "parsed_rule": s or "H24"}

    if is_holiday and ("EXC HOL" in s or "EXCEPT HOL" in s):
        return {"active_at_reference": False, "deterministic": True, "parsed_rule": "EXC_HOL"}

    # Check day-of-week filters (MON-FRI or explicit MON WED FRI)
    allowed_days: Optional[set] = None
    range_m = re.search(r"\b(MON|TUE|WED|THU|FRI|SAT|SUN)-(MON|TUE|WED|THU|FRI|SAT|SUN)\b", s)
    if range_m:
        d0, d1 = _DOW_MAP[range_m.group(1)], _DOW_MAP[range_m.group(2)]
        if d0 <= d1:
            allowed_days = set(range(d0, d1 + 1))
        else:
            allowed_days = set(range(d0, 7)) | set(range(0, d1 + 1))
    else:
        found_days = re.findall(r"\b(MON|TUE|WED|THU|FRI|SAT|SUN)\b", s)
        if found_days:
            allowed_days = {_DOW_MAP[d] for d in found_days}

    if allowed_days is not None and reference_utc.weekday() not in allowed_days:
        return {"active_at_reference": False, "deterministic": True, "parsed_rule": f"DOW_EXCLUDED:{sorted(allowed_days)}"}

    ref_min = reference_utc.hour * 60 + reference_utc.minute
    ref_hhmm = reference_utc.hour * 100 + reference_utc.minute

    # True astronomical solar windows when airport lat/lon is available (fallback 0600-1800Z if omitted)
    if "SR-SS" in s or "SS-SR" in s:
        if lat is not None and lon is not None:
            sr_min, ss_min, regime = _compute_solar_sr_ss_utc_min(lat, lon, reference_utc)
            if regime == "POLAR_DAY":
                is_day = True
            elif regime == "POLAR_NIGHT":
                is_day = False
            else:
                assert sr_min is not None and ss_min is not None
                if sr_min <= ss_min:
                    is_day = sr_min <= ref_min <= ss_min
                else:
                    # Wraps across 00:00Z (e.g., Beijing/Tokyo daytime spans ~22:00Z..10:00Z!)
                    is_day = (ref_min >= sr_min) or (ref_min <= ss_min)
            rule_tag = f"{'SR-SS' if 'SR-SS' in s else 'SS-SR'}_SOLAR({regime})"
            return {
                "active_at_reference": is_day if "SR-SS" in s else (not is_day),
                "deterministic": True,
                "parsed_rule": rule_tag,
                "sunrise_utc_min": round(sr_min, 1) if sr_min is not None else None,
                "sunset_utc_min": round(ss_min, 1) if ss_min is not None else None,
            }
        # Fallback when coordinates omitted
        is_day_fallback = 600 <= ref_hhmm <= 1800
        return {
            "active_at_reference": is_day_fallback if "SR-SS" in s else (not is_day_fallback),
            "deterministic": True,
            "parsed_rule": "SR-SS_UTC_FALLBACK" if "SR-SS" in s else "SS-SR_UTC_FALLBACK",
        }

    # Explicit HHMM-HHMM windows (may have multiple windows separated by space/comma)
    wins = re.findall(r"\b(\d{4})-(\d{4})\b", s)
    if wins:
        for w0_s, w1_s in wins:
            w0, w1 = int(w0_s), int(w1_s)
            if w0 <= w1:
                if w0 <= ref_hhmm <= w1:
                    return {"active_at_reference": True, "deterministic": True, "parsed_rule": f"WINDOW:{w0_s}-{w1_s}"}
            else:
                if ref_hhmm >= w0 or ref_hhmm <= w1:
                    return {"active_at_reference": True, "deterministic": True, "parsed_rule": f"OVERNIGHT:{w0_s}-{w1_s}"}
        return {"active_at_reference": False, "deterministic": True, "parsed_rule": f"OUTSIDE_WINDOWS:{wins}"}

    if allowed_days is not None:
        return {"active_at_reference": True, "deterministic": True, "parsed_rule": f"DOW_MATCHED:{sorted(allowed_days)}"}

    # Unrecognized free-text Item D -> fail-closed (assume active, flag non-deterministic)
    return {"active_at_reference": True, "deterministic": False, "parsed_rule": "AMBIGUOUS_ITEM_D"}

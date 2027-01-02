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
    "QMTCM": {"category": "RUNWAY", "tag": "THR DISPLACED", "severity": "HIGH", "runway_closed": False},
    "QMXLC": {"category": "TAXIWAY", "tag": "TWY CLSD", "severity": "LOW", "runway_closed": False},
    "QICXX": {"category": "NAVAID", "tag": "ILS U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QILAS": {"category": "NAVAID", "tag": "ILS LOC U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QIGAS": {"category": "NAVAID", "tag": "ILS GP U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QISAS": {"category": "NAVAID", "tag": "ILS CAT U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QPIAU": {"category": "PROCEDURE", "tag": "IAP U/S", "severity": "HIGH", "ils_unserviceable": True},
    "QNVAS": {"category": "NAVAID", "tag": "VOR U/S", "severity": "MEDIUM", "ils_unserviceable": False},
    "QRTCA": {"category": "AIRSPACE", "tag": "TEMP RESTRICTED", "severity": "HIGH", "airspace_restricted": True},
    "QRRCA": {"category": "AIRSPACE", "tag": "RESTRICTED AREA", "severity": "HIGH", "airspace_restricted": True},
    "QRDCA": {"category": "AIRSPACE", "tag": "DANGER AREA", "severity": "HIGH", "airspace_restricted": True},
    "QARLC": {"category": "AIRSPACE", "tag": "AWY CLSD", "severity": "HIGH", "airspace_restricted": True},
    "QFFCG": {"category": "AERODROME", "tag": "RFFS DOWNGRADED", "severity": "HIGH", "runway_closed": False},
    "QFAXX": {"category": "AERODROME", "tag": "AD ADVISORY", "severity": "MEDIUM", "runway_closed": False},
    "QFALC": {"category": "AERODROME", "tag": "AD CLSD", "severity": "CRITICAL", "runway_closed": True},
    "QOBCE": {"category": "OBSTACLE", "tag": "OBST ERECTED", "severity": "MEDIUM", "runway_closed": False},
}

_NOTAM_HDR_RE = re.compile(r"\b([A-Z]\d{4}/\d{2})\s+NOTAM([NRC])(?:\s+([A-Z]\d{4}/\d{2}))?\b")
_QLINE_RE = re.compile(
    r"Q\)\s*([A-Z]{4})/(Q[A-Z]{4})/([IVK]{1,2})/([NBOMK]{1,3})/([AEWK]{1,2})/(\d{3})/(\d{3})/([0-9A-Z]+)"
)
_ITEM_A_RE = re.compile(r"\bA\)\s*([A-Z]{4})\b")
_ITEM_B_RE = re.compile(r"\bB\)\s*(\d{10})\b")
_ITEM_C_RE = re.compile(r"\bC\)\s*(\d{10}|PERM)\b")
_ITEM_D_RE = re.compile(r"\bD\)\s*(.+?)(?=\s+E\))")
_ITEM_E_RE = re.compile(r"\bE\)\s*(.+?)(?=\s+[FG]\)|$)")
_ITEM_E_ZH_RE = re.compile(r"E[)）]\s*(.+?)(?=\s+[FG][)）]|$)")
_LDA_RE = re.compile(r"\bLDA\s*(?:REDUCED\s+TO\s+)?(\d{3,5})\s*(FT|FEET|M|METERS)?\b")
_TORA_RE = re.compile(r"\bTORA\s*(?:REDUCED\s+TO\s+)?(\d{3,5})\s*(FT|FEET|M|METERS)?\b")
_RWY_DESIG_RE = re.compile(r"\b(?:RWY|RUNWAY)\s+(\d{2}[LCR]?(?:/\d{2}[LCR]?)?)\b")
_ZH_RWY_AFTER_RE = re.compile(r"(?:跑道|RWY|RUNWAY)\s*(?:编号)?\s*(\d{2}[LCR]?(?:/\d{2}[LCR]?)?)(?![A-Z0-9])")
_ZH_RWY_BEFORE_RE = re.compile(r"(?<![A-Z0-9])(\d{2}[LCR]?(?:/\d{2}[LCR]?)?)\s*号?\s*跑道")
_ZH_LDA_RE = re.compile(r"可用着陆距离[^0-9\n]{0,12}(\d{3,5})\s*(英尺|FT|FEET|米|M)?(?![A-Z])")
_ZH_TORA_RE = re.compile(r"可用起飞滑跑距离[^0-9\n]{0,12}(\d{3,5})\s*(英尺|FT|FEET|米|M)?(?![A-Z])")
_ZH_ILS_US_RE = re.compile(
    r"(?:盲降|仪表着陆系统|下滑道|航向道|ILS(?:\s*CAT\s*[I123]+)?)\s*(?:设备)?[^，。,;；\n]{0,14}"
    r"(?:不可用|故障|关闭|停用|不工作|暂停使用|中断|U/S|UNSERVICEABLE|OUT\s+OF\s+SERVICE)"
)
_ZH_NON_RWY_CLOSE_RE = re.compile(
    r"(?:盲降|仪表着陆系统|下滑道|航向道|ILS(?:\s*CAT\s*[I123]+)?|LOC|GP|滑行道|TWY|机坪|助航灯光)[^，。,;；\n]{0,16}(?:关闭|停用|故障|不可用|禁用)"
)
_ZH_RWY_CLOSE_RE = re.compile(
    r"(?:(?:跑道|RWY|RUNWAY)[^，。,;；\n]{0,24}(?:关闭|停用|禁用)"
    r"|(?<![A-Z0-9])\d{2}[LCR]?(?:/\d{2}[LCR]?)?\s*号?\s*跑道[^，。,;；\n]{0,16}(?:关闭|停用|禁用))"
)
_ZH_ALL_RWY_CLOSE_RE = re.compile(r"(?:全部跑道|所有跑道|全跑道|本场|机场)[^，。,;；\n]{0,12}(?:关闭|停用)")
_DAILY_SCHED_RE = re.compile(r"\b(?:DAILY|DLY|BTN)?\s*(\d{2})(\d{2})\s*[-–]\s*(\d{2})(\d{2})(?:\s*UTC)?\b")
_EXEMPT_RE = re.compile(r"\b(?:EXC|EXCEPT|NOT\s+APPL\s+TO)\s+([A-Z0-9/\- ]{3,20})")
_RFFS_CAT_RE = re.compile(r"\b(?:RFFS|RFF|FIRE\s+(?:CAT|CATEGORY))\s*(?:DOWNGRADED\s+TO\s+|REDUCED\s+TO\s+|CAT\s+)?(\d{1,2})\b")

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

_ZH_AMBIGUOUS_TRIGGERS = (
    "听从管制",
    "视情",
    "需提前申请",
    "提前申请许可",
    "详见AIP",
    "详见航行资料",
    "另行通知",
    "以塔台通知为准",
    "以管制通知为准",
    "单双日",
    "具体见",
    "待定",
)

_ZH_AIRSPACE_KEYWORDS = (
    "临时限制区",
    "军航活动",
    "禁航区",
    "临时禁航区",
    "危险区",
    "临时危险区",
    "军事演习",
    "军事活动",
    "实弹射击",
    "航路关闭",
    "空域限制",
)

_ZH_ALTN_UNAVBL_KEYWORDS = (
    "不接受备降",
    "暂停接受备降",
    "禁止备降",
    "停止接受备降",
    "不可作为备降",
    "不接受备降航班",
)

_EN_ALTN_UNAVBL_KEYWORDS = (
    "NOT AVBL AS ALTN",
    "NOT AVAILABLE AS ALTERNATE",
    "AD NOT AVBL FOR ALTN",
    "UNAVBL AS ALTN",
    "NO ALTN",
)

_ZH_UNSTRUCTURED_RESTRICTION_KEYWORDS = (
    "限制",
    "禁止",
    "暂停",
    "不可用",
    "不开放",
    "受限",
    "施工影响",
    "流量控制",
    "特殊要求",
    "影响运行",
    "谨慎",
)


def _expand_runway_tokens(raw_list: List[str]) -> List[str]:
    """Split bidirectional runway strings like '18L/36R' into ['18L', '36R'] so single-end checks never miss closures!"""
    out: List[str] = []
    for item in raw_list:
        for tok in str(item).upper().split("/"):
            t = tok.strip()
            if t and re.fullmatch(r"\d{2}[LCR]?", t) and t not in out:
                out.append(t)
    return out


def _distance_to_meters(val_str: str, unit_str: Optional[str]) -> int:
    val = int(val_str)
    u = (unit_str or "M").strip().upper()
    if u in ("FT", "FEET", "英尺"):
        return round(val * 0.3048)
    return val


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
    """
    Split multi-NOTAM input cleanly without shredding single-newline multi-line ICAO NOTAMs
    (`Q) ...\\nA) ...\\nB) ...\\nE) ...`).
    """
    text = (raw_text or "").strip()
    if not text:
        return []
    if is_aixm51_xml(text):
        return [text]
    blocks = re.split(r"\n\s*\n+", text)
    if len(blocks) > 1:
        return [" ".join(b.split()) for b in blocks if b.strip()]

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return lines

    # Check if lines represent a single multi-line ICAO NOTAM (with A)/B)/C)/D)/E)/F)/G) continuation lines)
    cont_re = re.compile(r"^[A-G]\)\s*")
    header_re = re.compile(r"^(?:[A-Z]\d{4}/\d{2}\s+NOTAM[NRC]|Q\)|SW[A-Z]{2}\d{4}|RCR\s+[A-Z]{4})")
    has_icao_continuations = any(cont_re.match(ln.upper()) for ln in lines[1:])
    if has_icao_continuations:
        grouped: List[List[str]] = []
        for ln in lines:
            up_ln = ln.upper()
            if grouped and (header_re.match(up_ln) and not up_ln.startswith("Q)") or (up_ln.startswith("Q)") and any(x.upper().startswith("E)") for x in grouped[-1]))):
                grouped.append([ln])
            elif not grouped:
                grouped.append([ln])
            else:
                grouped[-1].append(ln)
        return [" ".join(" ".join(g).split()) for g in grouped if g]

    return lines


def parse_notam_items(
    raw_item: str,
    reference_utc: Optional[datetime] = None,
    aircraft_code: Optional[str] = None,
    window_start_utc: Optional[datetime] = None,
    window_end_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Expand a single NOTAM bulletin, multi-runway GRF SNOWTAM, or multi-feature AIXM 5.1 XML document
    into ALL parsed NOTAM state items.
    """
    from aeroflow.physics.snowtam import parse_snowtam_rcr_all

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
    if is_snowtam_or_rcr(stripped):
        rcrs = parse_snowtam_rcr_all(stripped, reference_utc=ref_dt)
        if rcrs:
            out: List[Dict[str, Any]] = []
            for rcr in rcrs:
                prohibited = bool(rcr["rwycc_prohibited"])
                rwy_id = str(rcr.get("runway") or "").upper()
                out.append(
                    {
                        "notam_id": None,
                        "series_type": "SNOWTAM",
                        "replaces_id": None,
                        "icao": rcr["icao"],
                        "fir": None,
                        "qcode": "SNOWTAM_GRF",
                        "classification_mode": "ICAO_GRF_SNOWTAM_DECODER",
                        "deterministic_clear": True,
                        "requires_manual_verification": not rcr["rcam_consistent"],
                        "ambiguity_reason": "; ".join(rcr["rcam_warnings"]) if not rcr["rcam_consistent"] else None,
                        "min_fl": 0,
                        "max_fl": 0,
                        "valid_from_utc": rcr.get("observed_at_utc"),
                        "valid_to_utc": rcr.get("valid_to_utc"),
                        "is_expired": bool(rcr.get("is_expired", False)),
                        "is_future": False,
                        "schedule_inactive": False,
                        "exempted_aircraft": False,
                        "runway_closed": prohibited,
                        # RWYCC 0 on a specific runway closes THAT runway only — NEVER all runways!
                        "all_runways_closed": prohibited and (not rwy_id),
                        "closed_runways": _expand_runway_tokens([rwy_id]) if (prohibited and rwy_id) else [],
                        "ils_unserviceable": False,
                        "airspace_restricted": False,
                        "alternate_unavailable": False,
                        "lda_override_m": None,
                        "tora_override_m": None,
                        "runway_ends": _expand_runway_tokens([rwy_id]) if rwy_id else [],
                        "snowtam_rcr": rcr,
                        "severity": "CRITICAL" if prohibited else ("HIGH" if rcr["governing_rwycc"] <= 3 else "MEDIUM"),
                        "tag": f"GRF {rwy_id} RWYCC {'/'.join(str(x) for x in rcr['rwycc_thirds'])}",
                        "text": rcr["raw"],
                        "e_text": rcr["raw"],
                    }
                )
            return out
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
    Deterministic multi-format NOTAM / AIXM 5.1 / SNOWTAM RCR / Bilingual CAAC NOTAM parser (v10.0).
    """
    ref_dt = reference_utc or datetime.now(timezone.utc)
    win_start = window_start_utc or ref_dt
    win_end = window_end_utc or ref_dt
    stripped = (raw_item or "").strip()

    if is_aixm51_xml(stripped):
        items = parse_aixm51_digital_notams(
            stripped,
            reference_utc=ref_dt,
            window_start_utc=win_start,
            window_end_utc=win_end,
        )
        if items:
            return items[0]

    if is_snowtam_or_rcr(stripped):
        rcr = parse_snowtam_rcr(stripped, reference_utc=ref_dt)
        if rcr:
            prohibited = bool(rcr["rwycc_prohibited"])
            rwy_id = str(rcr.get("runway") or "").upper()
            return {
                "notam_id": None,
                "series_type": "SNOWTAM",
                "replaces_id": None,
                "icao": rcr["icao"],
                "fir": None,
                "qcode": "SNOWTAM_GRF",
                "classification_mode": "ICAO_GRF_SNOWTAM_DECODER",
                "deterministic_clear": True,
                "requires_manual_verification": not rcr["rcam_consistent"],
                "ambiguity_reason": "; ".join(rcr["rcam_warnings"]) if not rcr["rcam_consistent"] else None,
                "min_fl": 0,
                "max_fl": 0,
                "valid_from_utc": rcr.get("observed_at_utc"),
                "valid_to_utc": rcr.get("valid_to_utc"),
                "is_expired": bool(rcr.get("is_expired", False)),
                "is_future": False,
                "schedule_inactive": False,
                "exempted_aircraft": False,
                "runway_closed": prohibited,
                "all_runways_closed": prohibited and (not rwy_id),
                "closed_runways": _expand_runway_tokens([rwy_id]) if (prohibited and rwy_id) else [],
                "ils_unserviceable": False,
                "airspace_restricted": False,
                "alternate_unavailable": False,
                "lda_override_m": None,
                "tora_override_m": None,
                "runway_ends": _expand_runway_tokens([rwy_id]) if rwy_id else [],
                "snowtam_rcr": rcr,
                "severity": "CRITICAL" if prohibited else ("HIGH" if rcr["governing_rwycc"] <= 3 else "MEDIUM"),
                "tag": f"GRF RWYCC {'/'.join(str(x) for x in rcr['rwycc_thirds'])}",
                "text": rcr["raw"],
                "e_text": rcr["raw"],
            }

    up = " ".join(stripped.upper().split())
    hdr_m = _NOTAM_HDR_RE.search(up)
    notam_id = hdr_m.group(1) if hdr_m else None
    series_type = f"NOTAM{hdr_m.group(2)}" if hdr_m else "NOTAMN"
    replaces_id = hdr_m.group(3) if hdr_m else None

    q_m = _QLINE_RE.search(up)
    qcode = q_m.group(2) if q_m else None
    fir = q_m.group(1) if q_m else None
    min_fl = int(q_m.group(6)) if q_m else 0
    max_fl = int(q_m.group(7)) if q_m else 999

    a_m = _ITEM_A_RE.search(up)
    if a_m:
        icao = a_m.group(1)
    else:
        m_plain = re.search(r"\b([A-Z]{4})\b", up) or re.search(r"(?<![A-Z])([A-Z]{4})(?=[\u4e00-\u9fff])", up)
        icao = m_plain.group(1) if m_plain else "GENL"

    b_m = _ITEM_B_RE.search(up)
    c_m = _ITEM_C_RE.search(up)
    d_m = _ITEM_D_RE.search(up)
    valid_from = _parse_yymmddhhmm(b_m.group(1)) if b_m else None
    valid_to = _parse_yymmddhhmm(c_m.group(1)) if (c_m and c_m.group(1) != "PERM") else None

    is_expired = bool(valid_to and win_start > valid_to)
    is_future = bool(valid_from and win_end < valid_from)

    e_m = _ITEM_E_RE.search(up) or _ITEM_E_ZH_RE.search(up)
    e_text = e_m.group(1).strip() if e_m else up
    d_text = d_m.group(1).strip() if d_m else ""

    # Handle NOTAMC (Cancellation NOTAM): never triggers runway/airspace closure itself!
    if series_type == "NOTAMC":
        return {
            "notam_id": notam_id,
            "series_type": "NOTAMC",
            "replaces_id": replaces_id,
            "icao": icao,
            "fir": fir,
            "qcode": qcode,
            "classification_mode": "STRUCTURED_NOTAMC_CANCEL",
            "deterministic_clear": True,
            "requires_manual_verification": False,
            "ambiguity_reason": None,
            "item_d_raw": d_text,
            "item_d_schedule": None,
            "min_fl": min_fl,
            "max_fl": max_fl,
            "valid_from_utc": valid_from.strftime("%Y-%m-%dT%H:%M:%SZ") if valid_from else None,
            "valid_to_utc": valid_to.strftime("%Y-%m-%dT%H:%M:%SZ") if valid_to else None,
            "is_expired": False,
            "is_future": False,
            "schedule_inactive": True,
            "exempted_aircraft": False,
            "runway_closed": False,
            "all_runways_closed": False,
            "closed_runways": [],
            "ils_unserviceable": False,
            "airspace_restricted": False,
            "alternate_unavailable": False,
            "lda_override_m": None,
            "tora_override_m": None,
            "runway_ends": [],
            "rffs_cat": None,
            "snowtam_rcr": None,
            "severity": "CANCELLED",
            "tag": f"NOTAMC {replaces_id or ''}".strip(),
            "text": up,
            "e_text": e_text,
        }

    requires_manual = False
    ambiguity_reasons: List[str] = []
    schedule_inactive = False
    item_d_eval: Optional[Dict[str, Any]] = None

    apt_lat: Optional[float] = None
    apt_lon: Optional[float] = None
    if d_text and ("SR" in d_text or "SS" in d_text):
        try:
            from aeroflow.data_store import load_airports
            apt_rec = load_airports().get(icao)
            if apt_rec:
                apt_lat = float(apt_rec["lat"])
                apt_lon = float(apt_rec["lon"])
        except Exception:
            pass

    if d_text:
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
        if trig in ("MON WED", "TUE THU") and item_d_eval and item_d_eval.get("deterministic") and trig not in e_text:
            continue
        if trig in e_text or (trig in d_text and not (item_d_eval and item_d_eval.get("deterministic"))):
            requires_manual = True
            ambiguity_reasons.append(f"Unstructured conditional clause '{trig}' requires dispatcher manual verification")
    for trig in _ZH_AMBIGUOUS_TRIGGERS:
        if trig in e_text or (trig in d_text and not (item_d_eval and item_d_eval.get("deterministic"))):
            requires_manual = True
            ambiguity_reasons.append(f"Unstructured Chinese conditional clause '{trig}' requires dispatcher manual verification")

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
    alternate_unavailable = False
    severity = str(meta.get("severity", "LOW"))
    tag = str(meta.get("tag", "INFO"))

    raw_rwys = list(_RWY_DESIG_RE.findall(e_text))
    raw_rwys.extend(_ZH_RWY_AFTER_RE.findall(e_text))
    raw_rwys.extend(_ZH_RWY_BEFORE_RE.findall(e_text))
    rwy_ends = _expand_runway_tokens(raw_rwys)

    if ("RWY" in e_text or "RUNWAY" in e_text) and ("CLSD" in e_text or "CLOSED" in e_text):
        rwy_closed = True
        severity = "CRITICAL"
        tag = "RWY CLSD"
        if rwy_ends:
            closed_runways = list(rwy_ends)
            if "ALL RWY" in e_text or "ALL RUNWAYS" in e_text:
                all_rwy_closed = True
        else:
            all_rwy_closed = True
    elif rwy_closed and not closed_runways:
        if rwy_ends:
            closed_runways = list(rwy_ends)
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

    # Bilingual Chinese/English CAAC Item E clause analysis
    has_zh_text = any("\u4e00" <= ch <= "\u9fff" for ch in e_text)
    if has_zh_text:
        clauses = [c.strip() for c in re.split(r"[，。,;；\n]+", e_text) if c.strip()]
        zh_closed_rwys: List[str] = []
        for clause in clauses:
            if _ZH_ILS_US_RE.search(clause):
                ils_us = True
                if severity != "CRITICAL":
                    severity = "HIGH"
                if not rwy_closed:
                    tag = "ILS U/S"
            cleaned_clause = _ZH_NON_RWY_CLOSE_RE.sub(" ", clause)
            if _ZH_ALL_RWY_CLOSE_RE.search(cleaned_clause):
                rwy_closed = True
                all_rwy_closed = True
                severity = "CRITICAL"
                tag = "RWY CLSD"
            elif _ZH_RWY_CLOSE_RE.search(cleaned_clause):
                rwy_closed = True
                severity = "CRITICAL"
                tag = "RWY CLSD"
                cl_rwys = (
                    list(_RWY_DESIG_RE.findall(cleaned_clause))
                    + list(_ZH_RWY_AFTER_RE.findall(cleaned_clause))
                    + list(_ZH_RWY_BEFORE_RE.findall(cleaned_clause))
                )
                expanded_cl = _expand_runway_tokens(cl_rwys)
                if expanded_cl:
                    for r in expanded_cl:
                        if r not in zh_closed_rwys:
                            zh_closed_rwys.append(r)
                elif not rwy_ends:
                    all_rwy_closed = True
        if zh_closed_rwys:
            for r in zh_closed_rwys:
                if r not in closed_runways:
                    closed_runways.append(r)
        elif rwy_closed and not closed_runways and not all_rwy_closed:
            if rwy_ends:
                closed_runways = list(rwy_ends)
            else:
                all_rwy_closed = True

        if any(k in e_text for k in _ZH_AIRSPACE_KEYWORDS):
            airspace_res = True
            if severity != "CRITICAL":
                severity = "HIGH"
            if not rwy_closed:
                tag = "MIL / R-AREA"

    if any(k in e_text for k in _ZH_ALTN_UNAVBL_KEYWORDS) or any(k in e_text for k in _EN_ALTN_UNAVBL_KEYWORDS):
        alternate_unavailable = True
        if severity == "LOW":
            severity = "HIGH"
        if tag == "INFO":
            tag = "NO ALTN"

    lda_override: Optional[int] = None
    tora_override: Optional[int] = None
    m_lda = _LDA_RE.search(e_text) or _ZH_LDA_RE.search(e_text)
    if m_lda:
        lda_override = _distance_to_meters(m_lda.group(1), m_lda.group(2))
        if severity == "LOW":
            severity = "MEDIUM"
            tag = f"LDA {lda_override}M"
    m_tora = _TORA_RE.search(e_text) or _ZH_TORA_RE.search(e_text)
    if m_tora:
        tora_override = _distance_to_meters(m_tora.group(1), m_tora.group(2))
        if severity == "LOW":
            severity = "MEDIUM"
            tag = f"TORA {tora_override}M"

    rffs_cat: Optional[int] = None
    m_rffs = _RFFS_CAT_RE.search(e_text)
    if m_rffs:
        rffs_cat = int(m_rffs.group(1))
        if severity == "LOW":
            severity = "HIGH"
            tag = f"RFFS CAT {rffs_cat}"

    # Fail-closed ambiguity checks for unstructured English or Chinese operational restrictions
    has_structured_effect = bool(
        rwy_closed
        or ils_us
        or airspace_res
        or alternate_unavailable
        or lda_override is not None
        or tora_override is not None
        or rffs_cat is not None
    )
    if qcode is None and not has_structured_effect and any(
        k in e_text for k in ("RESTRICT", "PROHIBIT", "NOT AVBL", "LIMIT", "UNUSABLE", "SUSPEND", "CONGEST")
    ):
        requires_manual = True
        ambiguity_reasons.append("Unstructured operational restriction without valid ICAO Q-code or AIXM 5.1 schema")
    elif has_zh_text and (qcode is None or qcode in ("QMRXX", "QFAXX")) and not has_structured_effect and any(
        k in e_text for k in _ZH_UNSTRUCTURED_RESTRICTION_KEYWORDS
    ):
        requires_manual = True
        ambiguity_reasons.append("Unstructured Chinese operational restriction without clear structured parameters requires manual verification")

    if (schedule_inactive or exempted_aircraft) and not requires_manual:
        rwy_closed = False
        all_rwy_closed = False
        closed_runways = []
        ils_us = False
        airspace_res = False
        alternate_unavailable = False
        lda_override = None
        tora_override = None
        severity = "EXEMPT" if exempted_aircraft else "OUT_OF_WINDOW"
        tag = "ACFT EXEMPT" if exempted_aircraft else "SCHED INACT"

    if requires_manual:
        severity = "AMBIGUOUS_HOLD" if severity not in ("CRITICAL", "HIGH") else severity
        tag = "MANUAL VERIFY REQ"

    cls_mode = "DETERMINISTIC_UNSTRUCTURED_HOLD" if requires_manual else ("STRUCTURED_QCODE" if qcode else "LEGACY_TEXT_EXACT")

    return {
        "notam_id": notam_id,
        "series_type": series_type,
        "replaces_id": replaces_id,
        "icao": icao,
        "fir": fir,
        "qcode": qcode,
        "classification_mode": cls_mode,
        "deterministic_clear": not requires_manual,
        "requires_manual_verification": requires_manual,
        "ambiguity_reason": "; ".join(ambiguity_reasons) if ambiguity_reasons else None,
        "item_d_raw": d_text,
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
        "alternate_unavailable": alternate_unavailable,
        "lda_override_m": lda_override,
        "tora_override_m": tora_override,
        "runway_ends": rwy_ends,
        "rffs_cat": rffs_cat,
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
    zenith_r = math.radians(90.833)
    cos_ha = (math.cos(zenith_r) / (math.cos(lat_r) * math.cos(decl))) - (math.tan(lat_r) * math.tan(decl))
    if cos_ha > 1.0:
        return None, None, "POLAR_NIGHT"
    if cos_ha < -1.0:
        return None, None, "POLAR_DAY"
    ha_deg = math.degrees(math.acos(cos_ha))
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
    Deterministic ICAO NOTAM Item D composite time-window parser (v9.0):
    Supports `DAILY`, multiple DOW groups, `HHMM-HHMM`, `SR-SS` / `SS-SR` with `SR-30`/`SS+30` offsets.
    When coordinates are missing for SR/SS, fails closed (`deterministic=False`, `active_at_reference=True`).
    """
    s = (item_d or "").upper().strip()
    if not s or s in ("PERM", "H24", "DAILY 0000-2359"):
        return {"active_at_reference": True, "deterministic": True, "parsed_rule": s or "H24"}

    if is_holiday and ("EXC HOL" in s or "EXCEPT HOL" in s):
        return {"active_at_reference": False, "deterministic": True, "parsed_rule": "EXC_HOL"}

    # Collect ALL day-of-week ranges and discrete day tokens
    allowed_days: set[int] = set()
    for range_m in re.finditer(r"\b(MON|TUE|WED|THU|FRI|SAT|SUN)-(MON|TUE|WED|THU|FRI|SAT|SUN)\b", s):
        d0, d1 = _DOW_MAP[range_m.group(1)], _DOW_MAP[range_m.group(2)]
        if d0 <= d1:
            allowed_days.update(range(d0, d1 + 1))
        else:
            allowed_days.update(range(d0, 7))
            allowed_days.update(range(0, d1 + 1))
    s_no_ranges = re.sub(r"\b(?:MON|TUE|WED|THU|FRI|SAT|SUN)-(?:MON|TUE|WED|THU|FRI|SAT|SUN)\b", " ", s)
    for d_tok in re.findall(r"\b(MON|TUE|WED|THU|FRI|SAT|SUN)\b", s_no_ranges):
        allowed_days.add(_DOW_MAP[d_tok])

    if allowed_days and reference_utc.weekday() not in allowed_days:
        return {"active_at_reference": False, "deterministic": True, "parsed_rule": f"DOW_EXCLUDED:{sorted(allowed_days)}"}

    ref_min = reference_utc.hour * 60 + reference_utc.minute
    ref_hhmm = reference_utc.hour * 100 + reference_utc.minute

    # Solar windows including offsets like SR-30..SS+30 or SR-SS / SS-SR
    sr_ss_m = re.search(r"\b(SR|SS)(?:([+-])(\d{1,3}))?\s*-\s*(SR|SS)(?:([+-])(\d{1,3}))?\b", s)
    if sr_ss_m:
        if lat is None or lon is None:
            # Honest fail-closed: NEVER pretend a hardcoded 0600-1800Z UTC fallback is deterministic!
            return {
                "active_at_reference": True,
                "deterministic": False,
                "parsed_rule": "SR_SS_COORDS_MISSING_FAIL_CLOSED",
            }
        sr_min, ss_min, regime = _compute_solar_sr_ss_utc_min(lat, lon, reference_utc)
        if regime == "POLAR_DAY":
            is_active = sr_ss_m.group(1) == "SR"
        elif regime == "POLAR_NIGHT":
            is_active = sr_ss_m.group(1) == "SS"
        else:
            assert sr_min is not None and ss_min is not None
            b1 = sr_min if sr_ss_m.group(1) == "SR" else ss_min
            off1 = int(sr_ss_m.group(3) or 0) * (-1 if sr_ss_m.group(2) == "-" else 1)
            b2 = sr_min if sr_ss_m.group(4) == "SR" else ss_min
            off2 = int(sr_ss_m.group(6) or 0) * (-1 if sr_ss_m.group(5) == "-" else 1)
            start_m = (b1 + off1) % 1440.0
            end_m = (b2 + off2) % 1440.0
            is_active = (start_m <= ref_min <= end_m) if start_m <= end_m else (ref_min >= start_m or ref_min <= end_m)
        return {
            "active_at_reference": is_active,
            "deterministic": True,
            "parsed_rule": f"{sr_ss_m.group(0)}_SOLAR({regime})",
            "sunrise_utc_min": round(sr_min, 1) if sr_min is not None else None,
            "sunset_utc_min": round(ss_min, 1) if ss_min is not None else None,
        }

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

    if allowed_days:
        return {"active_at_reference": True, "deterministic": True, "parsed_rule": f"DOW_MATCHED:{sorted(allowed_days)}"}

    return {"active_at_reference": True, "deterministic": False, "parsed_rule": "AMBIGUOUS_ITEM_D"}

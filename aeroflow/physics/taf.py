"""
Strict ICAO Annex 3 TAF Temporal Window Parser & CCAR-121 ETA ± 1h Evaluator.

Parses TAF base forecast plus all change groups:
- FMDDHHMM (From rapid permanent change)
- BECMG DDHH/DDHH (Gradual permanent change: deterioration applies from window start,
  improvement applies only after window end per CCAR-121 / ICAO Annex 6 guidance)
- TEMPO DDHH/DDHH (Temporary fluctuations <= 1h)
- PROB30 / PROB40 [TEMPO] DDHH/DDHH (Probability convective/low-vis deterioration)

Evaluates worst-case operational ceiling, visibility, thunderstorm, and icing conditions
intersecting the flight's ETA ± 1 hour compliance window.
"""

from __future__ import annotations

import calendar
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.adapters.base import iso_utc, utc_now
from aeroflow.physics.metar import WX_CODES, _parse_visibility_m


def _resolve_ddhh(day: int, hour: int, ref_utc: datetime) -> Optional[datetime]:
    """Resolve ICAO DDHH timestamp (supporting hour=24 as next day 00:00Z)."""
    add_day = 0
    if hour == 24:
        hour = 0
        add_day = 1
    if not (1 <= day <= 31 and 0 <= hour <= 23):
        return None
    ref = ref_utc.astimezone(timezone.utc)
    cands: List[datetime] = []
    for m_off in (-1, 0, 1):
        y, m = ref.year, ref.month + m_off
        if m < 1:
            m, y = 12, y - 1
        elif m > 12:
            m, y = 1, y + 1
        if day <= calendar.monthrange(y, m)[1]:
            cands.append(datetime(y, m, day, hour, 0, tzinfo=timezone.utc) + timedelta(days=add_day))
    return min(cands, key=lambda dt: abs((dt - ref).total_seconds())) if cands else None


def _resolve_period(ddhh_pair: str, ref_utc: datetime) -> Tuple[Optional[datetime], Optional[datetime]]:
    m = re.fullmatch(r"(\d{2})(\d{2})/(\d{2})(\d{2})", ddhh_pair)
    if not m:
        return None, None
    start = _resolve_ddhh(int(m.group(1)), int(m.group(2)), ref_utc)
    if start is None:
        return None, None
    end = _resolve_ddhh(int(m.group(3)), int(m.group(4)), start)
    if end is not None and end <= start:
        end += timedelta(days=1)
    return start, end


def _parse_segment_conditions(seg_text: str) -> Dict[str, Any]:
    tokens = seg_text.split()
    vis = _parse_visibility_m(tokens, seg_text)
    cavok = "CAVOK" in tokens
    ceiling_ft: Optional[int] = None
    if not cavok:
        for m in re.finditer(r"\b(BKN|OVC|VV)(\d{3})(?:CB|TCU)?\b", seg_text):
            h = int(m.group(2)) * 100
            if ceiling_ft is None or h < ceiling_ft:
                ceiling_ft = h
    ceiling_m = 3000 if cavok else (round(ceiling_ft * 0.3048) if ceiling_ft is not None else None)

    is_wet = False
    has_ts = False
    has_icing = False
    phenomena: List[str] = []
    for tok in tokens:
        if tok in WX_CODES:
            info = WX_CODES[tok]
            phenomena.append(tok)
            is_wet = is_wet or info["wet"]
            has_ts = has_ts or info["ts"]
            has_icing = has_icing or info["icing"]
    if "NSW" in tokens:
        is_wet = False
        has_ts = False
        has_icing = False

    return {
        "vis_m": vis,
        "ceiling_m": ceiling_m,
        "is_wet": is_wet,
        "has_ts": has_ts,
        "has_icing": has_icing,
        "phenomena": phenomena,
    }


def evaluate_taf_window(
    raw_taf: str,
    eta_utc: datetime,
    window_half_hours: float = 1.0,
    expected_icao: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Parse an ICAO TAF and evaluate worst-case ceiling, visibility, and hazardous phenomena
    within [eta_utc - window_half_hours, eta_utc + window_half_hours].
    """
    text = " ".join((raw_taf or "").strip().upper().split())
    if not text:
        return {"available": False, "valid_for_eta": False, "reason": "NO_TAF"}

    eta = eta_utc.astimezone(timezone.utc)
    win_start = eta - timedelta(hours=window_half_hours)
    win_end = eta + timedelta(hours=window_half_hours)

    # Extract ICAO and overall TAF validity window
    icao = "UNKN"
    for tok in text.split():
        if tok in ("TAF", "AMD", "COR", "NIL"):
            continue
        if re.fullmatch(r"[A-Z]{4}", tok):
            icao = tok
            break
    if expected_icao and icao != expected_icao.upper():
        return {"available": True, "valid_for_eta": False, "icao": icao, "reason": f"TAF_ICAO_MISMATCH ({icao})"}

    val_m = re.search(r"\b(\d{4}/\d{4})\b", text)
    if not val_m:
        return {"available": True, "valid_for_eta": False, "icao": icao, "reason": "TAF_MISSING_VALID_PERIOD"}
    taf_start, taf_end = _resolve_period(val_m.group(1), eta)
    if taf_start is None or taf_end is None:
        return {"available": True, "valid_for_eta": False, "icao": icao, "reason": "TAF_INVALID_PERIOD"}

    covers_eta = taf_start <= eta <= taf_end

    # Split body into base + change groups (FM / BECMG / TEMPO / PROB30 / PROB40)
    body = text[val_m.end():].strip()
    split_pat = re.compile(r"(?=\b(?:FM\d{6}|BECMG\s+\d{4}/\d{4}|PROB(?:30|40)\s+TEMPO\s+\d{4}/\d{4}|PROB(?:30|40)\s+\d{4}/\d{4}|TEMPO\s+\d{4}/\d{4})\b)")
    chunks = [c.strip() for c in split_pat.split(body) if c.strip()]

    base_text = chunks[0] if chunks and not re.match(r"^(FM\d{6}|BECMG|TEMPO|PROB)", chunks[0]) else ""
    base_cond = _parse_segment_conditions(base_text)
    cur_vis = base_cond["vis_m"] if base_cond["vis_m"] is not None else 9999
    cur_ceil = base_cond["ceiling_m"] if base_cond["ceiling_m"] is not None else 3000
    cur_ts = base_cond["has_ts"]
    cur_wet = base_cond["is_wet"]
    cur_ice = base_cond["has_icing"]

    # Track worst-case across [win_start, win_end]
    worst_vis = cur_vis
    worst_ceil = cur_ceil
    any_ts = cur_ts
    any_wet = cur_wet
    any_ice = cur_ice
    active_groups: List[Dict[str, Any]] = [
        {
            "kind": "BASE",
            "from_utc": iso_utc(taf_start),
            "to_utc": iso_utc(taf_end),
            "vis_m": cur_vis,
            "ceiling_m": cur_ceil,
            "has_ts": cur_ts,
        }
    ]

    for ch in chunks:
        if ch == base_text:
            continue

        # 1. FMDDHHMM (permanent change from instant)
        fm_m = re.match(r"^FM(\d{2})(\d{2})(\d{2})\s+(.*)$", ch)
        if fm_m:
            fm_dt = _resolve_ddhh(int(fm_m.group(1)), int(fm_m.group(2)), taf_start)
            if fm_dt is not None:
                fm_dt += timedelta(minutes=int(fm_m.group(3)))
                cond = _parse_segment_conditions(fm_m.group(4))
                new_vis = cond["vis_m"] if cond["vis_m"] is not None else cur_vis
                new_ceil = cond["ceiling_m"] if cond["ceiling_m"] is not None else cur_ceil
                if fm_dt <= win_start:
                    # Completely superseded base before ETA window starts
                    cur_vis, cur_ceil = new_vis, new_ceil
                    cur_ts, cur_wet, cur_ice = cond["has_ts"], cond["is_wet"], cond["has_icing"]
                    worst_vis, worst_ceil = cur_vis, cur_ceil
                    any_ts, any_wet, any_ice = cur_ts, cur_wet, cur_ice
                elif fm_dt <= win_end:
                    # Transitions inside ETA ± 1h -> take conservative min of both states
                    worst_vis = min(worst_vis, new_vis)
                    worst_ceil = min(worst_ceil, new_ceil)
                    any_ts = any_ts or cond["has_ts"]
                    any_wet = any_wet or cond["is_wet"]
                    any_ice = any_ice or cond["has_icing"]
                    cur_vis, cur_ceil = new_vis, new_ceil
                active_groups.append(
                    {"kind": "FM", "from_utc": iso_utc(fm_dt), "to_utc": iso_utc(taf_end), "vis_m": new_vis, "ceiling_m": new_ceil, "has_ts": cond["has_ts"]}
                )
            continue

        # 2. BECMG DDHH/DDHH (gradual change: deterioration active at start, improvement only after end)
        bc_m = re.match(r"^BECMG\s+(\d{4}/\d{4})\s+(.*)$", ch)
        if bc_m:
            gs, ge = _resolve_period(bc_m.group(1), taf_start)
            if gs and ge:
                cond = _parse_segment_conditions(bc_m.group(2))
                new_vis = cond["vis_m"] if cond["vis_m"] is not None else cur_vis
                new_ceil = cond["ceiling_m"] if cond["ceiling_m"] is not None else cur_ceil
                if ge <= win_start:
                    cur_vis, cur_ceil = new_vis, new_ceil
                    cur_ts, cur_wet, cur_ice = cond["has_ts"], cond["is_wet"], cond["has_icing"]
                    worst_vis, worst_ceil = cur_vis, cur_ceil
                    any_ts, any_wet, any_ice = cur_ts, cur_wet, cur_ice
                elif gs <= win_end:
                    # Deteriorations apply immediately at gs; improvements not credited until ge <= win_start
                    worst_vis = min(worst_vis, new_vis)
                    worst_ceil = min(worst_ceil, new_ceil)
                    any_ts = any_ts or cond["has_ts"]
                    any_wet = any_wet or cond["is_wet"]
                    any_ice = any_ice or cond["has_icing"]
                active_groups.append(
                    {"kind": "BECMG", "from_utc": iso_utc(gs), "to_utc": iso_utc(ge), "vis_m": new_vis, "ceiling_m": new_ceil, "has_ts": cond["has_ts"]}
                )
            continue

        # 3. TEMPO / PROB40 / PROB30 TEMPO DDHH/DDHH
        tp_m = re.match(r"^(?:(PROB(?:30|40))\s+)?(?:(TEMPO)\s+)?(\d{4}/\d{4})\s+(.*)$", ch)
        if tp_m:
            prob, tempo, period_str, rest = tp_m.groups()
            gs, ge = _resolve_period(period_str, taf_start)
            if gs and ge:
                cond = _parse_segment_conditions(rest)
                overlaps = (gs <= win_end) and (ge >= win_start)
                kind = f"{prob or ''} {tempo or ''}".strip() or "TEMPO"
                g_vis = cond["vis_m"] if cond["vis_m"] is not None else cur_vis
                g_ceil = cond["ceiling_m"] if cond["ceiling_m"] is not None else cur_ceil
                if overlaps:
                    # CCAR-121 / ICAO Annex 6: TEMPO and PROB40 deteriorations govern alternate minima;
                    # PROB30 alone is flagged as advisory unless paired with TS/severe drop
                    if prob != "PROB30" or cond["has_ts"]:
                        worst_vis = min(worst_vis, g_vis)
                        worst_ceil = min(worst_ceil, g_ceil)
                        any_ts = any_ts or cond["has_ts"]
                        any_wet = any_wet or cond["is_wet"]
                        any_ice = any_ice or cond["has_icing"]
                active_groups.append(
                    {
                        "kind": kind,
                        "from_utc": iso_utc(gs),
                        "to_utc": iso_utc(ge),
                        "overlaps_eta": overlaps,
                        "vis_m": g_vis,
                        "ceiling_m": g_ceil,
                        "has_ts": cond["has_ts"],
                    }
                )

    return {
        "available": True,
        "icao": icao,
        "raw": text,
        "valid_from_utc": iso_utc(taf_start),
        "valid_to_utc": iso_utc(taf_end),
        "eta_window_utc": f"{iso_utc(win_start)} .. {iso_utc(win_end)}",
        "valid_for_eta": covers_eta,
        "worst_vis_m": worst_vis,
        "worst_ceiling_m": worst_ceil,
        "has_thunderstorm": any_ts,
        "is_wet_runway": any_wet,
        "has_icing_risk": any_ice,
        "groups": active_groups,
    }

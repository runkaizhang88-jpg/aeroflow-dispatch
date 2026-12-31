"""
CCAR-121 / ICAO Annex 3 & Annex 6 Asymmetric TAF Temporal Window Evaluator +
VAA (Volcanic Ash), TCA (Tropical Cyclone), and SWXA (Space Weather) Advisory Screener.

Implements exact regulatory BECMG/TEMPO/PROB rules:
- BECMG deterioration applies immediately at the START of the BECMG period.
- BECMG improvement applies ONLY after the END of the BECMG period.
- Role-differentiated TEMPO/PROB30/PROB40 application across DEST vs ALTN vs TO_ALTN.
- Computes exact next_transition_utc for precise boundary-aware DAG cache invalidation.
"""

from __future__ import annotations

import calendar
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

_VIS_4D_RE = re.compile(r"(?<![A-Z0-9/])(\d{4})(?:NDV|[NSEW]{1,2})?(?![A-Z0-9/])")
_CLOUD_RE = re.compile(r"\b(BKN|OVC|VV)(\d{3})(CB|TCU)?\b")
_TS_RE = re.compile(r"\b(\+|-|VC)?(TS|TSRA|TSGR|SQ|FC)\b")
_WET_RE = re.compile(r"\b(\+|-|VC)?(RA|DZ|SN|SHRA|TSRA|FZRA|GR|GS|SG|PL)\b")


def _resolve_day_hour(ref_dt: datetime, day: int, hour: int, minute: int = 0) -> datetime:
    add_day = 0
    if hour == 24:
        hour = 0
        add_day = 1
    y, m = ref_dt.year, ref_dt.month
    last_day = calendar.monthrange(y, m)[1]
    if day < ref_dt.day - 15:
        m += 1
        if m > 12:
            m = 1
            y += 1
        last_day = calendar.monthrange(y, m)[1]
    elif day > ref_dt.day + 15:
        m -= 1
        if m < 1:
            m = 12
            y -= 1
        last_day = calendar.monthrange(y, m)[1]
    d = min(max(1, day), last_day)
    return datetime(y, m, d, hour, minute, tzinfo=timezone.utc) + timedelta(days=add_day)


_WIND_RE = re.compile(r"\b(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)\b")


def _extract_wx_tokens(segment: str) -> Dict[str, Any]:
    s = segment.upper()
    # Strip QNH/altimeter/temperature/icing/turbulence forecast groups before scanning visibility!
    s_vis = re.sub(r"\b(?:QNH\d{4}(?:INS)?|Q\d{4}|A\d{4}|TXM?\d{2}/\d{4}Z|TNM?\d{2}/\d{4}Z|5\d{5}|6\d{5})\b", " ", s)
    vis_m: Optional[int] = None
    ceiling_m: Optional[int] = None
    wind_dir_deg: Optional[int] = None
    wind_kt: Optional[int] = None
    gust_kt: Optional[int] = None
    wind_variable = False

    wm = _WIND_RE.search(s)
    if wm:
        wdir, wspd, wgust, unit = wm.groups()
        scale = 1.94384 if unit == "MPS" else 1.0
        wind_kt = round(int(wspd) * scale)
        gust_kt = round(int(wgust) * scale) if wgust else None
        if wdir == "VRB":
            wind_variable = True
        else:
            wind_dir_deg = int(wdir)

    if re.search(r"\bCAVOK\b", s):
        vis_m = 10000
        ceiling_m = 3000
    else:
        sm_vals: List[int] = []
        for m in re.finditer(r"(?<![A-Z0-9/])(M|P)?(\d+)\s+(\d+)/(\d+)SM\b", s_vis):
            pref, whole, num, den = m.group(1) or "", int(m.group(2)), int(m.group(3)), max(int(m.group(4)), 1)
            meters = round((whole + num / den) * 1609.34)
            if pref == "M":
                meters = max(50, meters - 50)
            sm_vals.append(min(10000, meters))
        s_nomix = re.sub(r"(?<![A-Z0-9/])(?:M|P)?\d+\s+\d+/\d+SM\b", " ", s_vis)
        for m in re.finditer(r"(?<![A-Z0-9/])(M|P)?(\d+)/(\d+)SM\b", s_nomix):
            pref, num, den = m.group(1) or "", int(m.group(2)), max(int(m.group(3)), 1)
            meters = round((num / den) * 1609.34)
            if pref == "M":
                meters = max(50, meters - 50)
            sm_vals.append(min(10000, meters))
        s_nofrac = re.sub(r"(?<![A-Z0-9/])(?:M|P)?\d+/\d+SM\b", " ", s_nomix)
        for m in re.finditer(r"(?<![A-Z0-9/])(M|P)?(\d+)SM\b", s_nofrac):
            pref, whole = m.group(1) or "", int(m.group(2))
            if pref == "P" and whole >= 6:
                meters = 10000
            else:
                meters = round(whole * 1609.34)
                if pref == "M":
                    meters = max(50, meters - 50)
            sm_vals.append(min(10000, meters))

        if sm_vals:
            vis_m = min(sm_vals)
        else:
            m_vals: List[int] = []
            for m in _VIS_4D_RE.finditer(s_vis):
                val = int(m.group(1))
                if 50 <= val <= 9999:
                    m_vals.append(10000 if val == 9999 else val)
            if m_vals:
                vis_m = min(m_vals)

        ceilings = [int(m.group(2)) * 30.48 for m in _CLOUD_RE.finditer(s)]
        if re.search(r"\bVV///\b", s):
            ceilings.append(0.0)
        if ceilings:
            ceiling_m = round(min(ceilings))
        elif re.search(r"\b(NSC|SKC|CLR|FEW\d{3}|SCT\d{3})\b", s):
            ceiling_m = 3000

    has_ts = bool(_TS_RE.search(s) or "CB" in s)
    is_wet = bool(_WET_RE.search(s))
    clears_wx = bool(re.search(r"\b(NSW|CAVOK)\b", s))
    return {
        "vis_m": vis_m,
        "ceiling_m": ceiling_m,
        "has_ts": has_ts,
        "is_wet": is_wet,
        "clears_wx": clears_wx,
        "wind_dir_deg": wind_dir_deg,
        "wind_kt": wind_kt,
        "gust_kt": gust_kt,
        "wind_variable": wind_variable,
    }


def evaluate_taf_window(
    raw_taf: str,
    eta_utc: datetime,
    window_half_hours: float = 1.0,
    expected_icao: Optional[str] = None,
    role: str = "DEST",  # DEST | ALTN | TO_ALTN
) -> Dict[str, Any]:
    """
    Evaluate ICAO TAF against [ETA - window_half_hours, ETA + window_half_hours] honoring:
    - Fail-closed cancellation / NIL handling (`TAF AMD ... CNL` / `NIL` -> valid_for_eta=False, vis=0!)
    - Complete state reset on `FM` groups (previous BECMG deterioration/TS/wet cleared when FM supersedes)
    - Asymmetric BECMG (deterioration effective at start, improvement only after end; requires NSW/CAVOK to clear TS/wet)
    - Strict separation of Body (BASE/FM/BECMG) vs Intermittent (TEMPO/PROB40/PROB30)
    """
    text = " ".join((raw_taf or "").strip().upper().split())
    if not text:
        return {"available": False, "valid_for_eta": False, "reason": "No TAF provided"}

    m_hdr = re.search(r"\b(?:TAF\s+)?(?:AMD\s+|COR\s+)?([A-Z]{4})\s+(\d{6}Z)?\s*(\d{2})(\d{2})/(\d{2})(\d{2})\b", text)
    if not m_hdr:
        if re.search(r"\b(CNL|NIL)\b", text):
            return {
                "available": False,
                "cancelled": True,
                "valid_for_eta": False,
                "worst_vis_m": 0,
                "worst_ceiling_m": 0,
                "reason": "TAF cancelled (CNL/NIL)",
            }
        return {"available": False, "valid_for_eta": False, "reason": "Unparseable TAF header"}

    icao = m_hdr.group(1)
    if expected_icao and icao != expected_icao.upper():
        return {"available": False, "valid_for_eta": False, "reason": f"TAF ICAO {icao} != {expected_icao}"}

    body = text[m_hdr.end():].strip()
    if re.search(r"\b(CNL|NIL)\b", body):
        return {
            "available": False,
            "cancelled": True,
            "icao": icao,
            "valid_for_eta": False,
            "worst_vis_m": 0,
            "worst_ceiling_m": 0,
            "reason": f"TAF {icao} cancelled/NIL (CNL)",
        }

    val_start = _resolve_day_hour(eta_utc, int(m_hdr.group(3)), int(m_hdr.group(4)))
    val_end = _resolve_day_hour(eta_utc, int(m_hdr.group(5)), int(m_hdr.group(6)))
    if val_end <= val_start:
        val_end += timedelta(days=1)

    win_start = eta_utc - timedelta(hours=window_half_hours)
    win_end = eta_utc + timedelta(hours=window_half_hours)
    valid_for_eta = val_start <= eta_utc <= val_end

    marker_re = re.compile(
        r"\b(FM\d{6}|BECMG\s+\d{4}/\d{4}|TEMPO\s+\d{4}/\d{4}|PROB(?:30|40)(?:\s+TEMPO)?\s+\d{4}/\d{4})\b"
    )
    matches = list(marker_re.finditer(body))

    groups: List[Dict[str, Any]] = []
    first_end = matches[0].start() if matches else len(body)
    groups.append({"kind": "BASE", "start": val_start, "end": val_end, "body": body[:first_end].strip()})

    for idx, m in enumerate(matches):
        tok = m.group(1)
        seg_start_pos = m.end()
        seg_end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        seg_body = body[seg_start_pos:seg_end_pos].strip()

        if tok.startswith("FM"):
            d, h, mn = int(tok[2:4]), int(tok[4:6]), int(tok[6:8])
            gs = _resolve_day_hour(val_start, d, h, mn)
            groups.append({"kind": "FM", "start": gs, "end": val_end, "body": seg_body})
        else:
            m_rng = re.search(r"(\d{2})(\d{2})/(\d{2})(\d{2})", tok)
            if not m_rng:
                continue
            gs = _resolve_day_hour(val_start, int(m_rng.group(1)), int(m_rng.group(2)))
            ge = _resolve_day_hour(val_start, int(m_rng.group(3)), int(m_rng.group(4)))
            if ge <= gs:
                ge += timedelta(days=1)
            kind = tok.split()[0]
            if tok.startswith("PROB30"):
                kind = "PROB30"
            elif tok.startswith("PROB40"):
                kind = "PROB40"
            groups.append({"kind": kind, "start": gs, "end": ge, "body": seg_body})

    # Trim BASE / FM end times at next FM group (and trim BECMG influence at next FM!)
    for i, g in enumerate(groups):
        if g["kind"] in ("BASE", "FM"):
            for nxt in groups[i + 1 :]:
                if nxt["kind"] == "FM":
                    g["end"] = nxt["start"]
                    break
        elif g["kind"] == "BECMG":
            g["superseded_at"] = val_end
            for nxt in groups[i + 1 :]:
                if nxt["kind"] == "FM":
                    g["superseded_at"] = nxt["start"]
                    break

    future_boundaries = sorted(
        {t for g in groups for t in (g["start"], g["end"]) if t > eta_utc}
    )
    next_transition_utc = future_boundaries[0].strftime("%Y-%m-%dT%H:%M:%SZ") if future_boundaries else None

    role_u = (role or "DEST").upper()
    prevailing_vis = 10000
    prevailing_ceil = 3000
    prevailing_ts = False
    prevailing_wet = False

    body_vis = 10000
    body_ceil = 3000
    body_ts = False
    body_wet = False
    has_active_body = False

    temp_vis = 10000
    temp_ceil = 3000
    temp_ts = False
    temp_wet = False

    worst_wind_kt = 0
    worst_gust_kt: Optional[int] = None
    worst_wind_dir_deg: Optional[int] = None
    worst_wind_var = False

    active_groups: List[Dict[str, Any]] = []
    notes: List[str] = []

    def _record_wind(wx_d: Dict[str, Any]) -> None:
        nonlocal worst_wind_kt, worst_gust_kt, worst_wind_dir_deg, worst_wind_var
        if wx_d["wind_kt"] is None:
            return
        cand_peak = max(wx_d["wind_kt"], wx_d["gust_kt"] or 0)
        cur_peak = max(worst_wind_kt, worst_gust_kt or 0)
        if cand_peak >= cur_peak:
            worst_wind_kt = wx_d["wind_kt"]
            worst_gust_kt = wx_d["gust_kt"]
            worst_wind_dir_deg = wx_d["wind_dir_deg"]
            worst_wind_var = bool(wx_d["wind_variable"])

    for g in groups:
        wx = _extract_wx_tokens(g["body"])
        if g["kind"] in ("BASE", "FM"):
            # ICAO Annex 3: FM completely replaces ALL prior prevailing conditions (vis, ceiling, TS, wet)!
            g_vis = wx["vis_m"] if wx["vis_m"] is not None else 10000
            g_ceil = wx["ceiling_m"] if wx["ceiling_m"] is not None else 3000
            prevailing_vis = g_vis
            prevailing_ceil = g_ceil
            prevailing_ts = wx["has_ts"]
            prevailing_wet = wx["is_wet"]
            if g["start"] <= win_end and g["end"] > win_start:
                if not has_active_body:
                    body_vis = g_vis
                    body_ceil = g_ceil
                    body_ts = wx["has_ts"]
                    body_wet = wx["is_wet"]
                    has_active_body = True
                else:
                    body_vis = min(body_vis, g_vis)
                    body_ceil = min(body_ceil, g_ceil)
                    body_ts = body_ts or wx["has_ts"]
                    body_wet = body_wet or wx["is_wet"]
                _record_wind(wx)
                active_groups.append({"kind": g["kind"], "vis_m": g_vis, "ceiling_m": g_ceil, "wind_kt": wx["wind_kt"], "gust_kt": wx["gust_kt"], "raw": g["body"][:80]})

        elif g["kind"] == "BECMG":
            superseded_at = g.get("superseded_at", val_end)
            # If a subsequent FM group already superseded this BECMG BEFORE the ETA window starts, ignore it!
            if superseded_at <= win_start:
                continue
            g_vis = wx["vis_m"] if wx["vis_m"] is not None else prevailing_vis
            g_ceil = wx["ceiling_m"] if wx["ceiling_m"] is not None else prevailing_ceil
            is_deterioration = (
                (g_vis < prevailing_vis)
                or (g_ceil < prevailing_ceil)
                or wx["has_ts"]
                or (wx["is_wet"] and not prevailing_wet)
            )
            if is_deterioration:
                if g["start"] <= win_end:
                    body_vis = min(body_vis, g_vis) if has_active_body else g_vis
                    body_ceil = min(body_ceil, g_ceil) if has_active_body else g_ceil
                    body_ts = (body_ts or wx["has_ts"]) if has_active_body else (prevailing_ts or wx["has_ts"])
                    body_wet = (body_wet or wx["is_wet"]) if has_active_body else (prevailing_wet or wx["is_wet"])
                    has_active_body = True
                    prevailing_vis = min(prevailing_vis, g_vis)
                    prevailing_ceil = min(prevailing_ceil, g_ceil)
                    prevailing_ts = prevailing_ts or wx["has_ts"]
                    prevailing_wet = prevailing_wet or wx["is_wet"]
                    _record_wind(wx)
                    active_groups.append({"kind": "BECMG_DETERIORATION", "vis_m": g_vis, "ceiling_m": g_ceil, "wind_kt": wx["wind_kt"], "gust_kt": wx["gust_kt"], "raw": g["body"][:80]})
            else:
                if g["end"] <= win_start:
                    prevailing_vis = g_vis
                    prevailing_ceil = g_ceil
                    if wx["clears_wx"]:
                        prevailing_ts = wx["has_ts"]
                        prevailing_wet = wx["is_wet"]
                    else:
                        prevailing_ts = prevailing_ts or wx["has_ts"]
                        prevailing_wet = prevailing_wet or wx["is_wet"]
                    body_vis = prevailing_vis
                    body_ceil = prevailing_ceil
                    body_ts = prevailing_ts
                    body_wet = prevailing_wet
                    has_active_body = True
                    _record_wind(wx)
                    active_groups.append({"kind": "BECMG_IMPROVED", "vis_m": g_vis, "ceiling_m": g_ceil, "wind_kt": wx["wind_kt"], "gust_kt": wx["gust_kt"], "raw": g["body"][:80]})
                elif g["start"] <= win_end:
                    notes.append("BECMG improvement incomplete before ETA window — prevailing worse conditions retained per CCAR-121")

        elif g["kind"] in ("TEMPO", "PROB40", "PROB30"):
            overlaps = g["start"] <= win_end and g["end"] >= win_start
            if not overlaps:
                continue
            g_vis = wx["vis_m"] if wx["vis_m"] is not None else prevailing_vis
            g_ceil = wx["ceiling_m"] if wx["ceiling_m"] is not None else prevailing_ceil
            if g["kind"] == "PROB30" and not wx["has_ts"] and role_u == "DEST":
                notes.append(f"PROB30 non-convective ({g_vis}m) advisory only at DEST")
                continue
            temp_vis = min(temp_vis, g_vis)
            temp_ceil = min(temp_ceil, g_ceil)
            temp_ts = temp_ts or wx["has_ts"]
            temp_wet = temp_wet or wx["is_wet"]
            _record_wind(wx)
            active_groups.append({"kind": g["kind"], "vis_m": g_vis, "ceiling_m": g_ceil, "wind_kt": wx["wind_kt"], "gust_kt": wx["gust_kt"], "raw": g["body"][:80]})

    worst_vis = min(body_vis, temp_vis)
    worst_ceil = min(body_ceil, temp_ceil)
    any_ts = body_ts or temp_ts
    any_wet = body_wet or temp_wet

    return {
        "available": True,
        "cancelled": False,
        "icao": icao,
        "role": role_u,
        "valid_from_utc": val_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid_to_utc": val_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "next_transition_utc": next_transition_utc,
        "valid_for_eta": valid_for_eta,
        "body_vis_m": body_vis,
        "body_ceiling_m": body_ceil,
        "body_has_ts": body_ts,
        "temp_vis_m": temp_vis,
        "temp_ceiling_m": temp_ceil,
        "temp_has_ts": temp_ts,
        "worst_vis_m": worst_vis,
        "worst_ceiling_m": worst_ceil,
        "worst_wind_dir_deg": worst_wind_dir_deg,
        "worst_wind_kt": worst_wind_kt,
        "worst_gust_kt": worst_gust_kt,
        "worst_wind_variable": worst_wind_var,
        "has_thunderstorm": any_ts,
        "is_wet_runway": any_wet,
        "active_groups": active_groups,
        "regulatory_notes": notes,
    }


def screen_special_advisories(
    raw_advisories: str,
    *,
    relevant_icaos: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Screen Volcanic Ash (VAA), Tropical Cyclone (TCA), and Space Weather (SWXA) bulletins.
    Rejects false-positive negated clauses (`NO VOLCANIC ASH`, `VA NIL`, `CNL`, `CANCELLED`).
    """
    text = " ".join((raw_advisories or "").upper().split())
    if not text:
        return {
            "has_vaa": False,
            "has_tca": False,
            "has_swxa": False,
            "vaa_active": False,
            "tca_active": False,
            "swxa_active": False,
            "flags": [],
            "alerts": [],
            "clear": True,
        }

    # Strip explicit negated / cancelled clauses before positive hazard matching
    neg_vaa = bool(re.search(r"\b(NO\s+VOLCANIC\s+ASH|NO\s+VA\s+EXP|VA\s+NIL|VAA\s+CNL|VA\s+ADVISORY.*\bCNL\b)\b", text))
    neg_tca = bool(re.search(r"\b(NO\s+TROPICAL\s+CYCLONE|TC\s+NIL|TCA\s+CNL|TC\s+ADVISORY.*\bCNL\b)\b", text))
    neg_swx = bool(re.search(r"\b(NO\s+SPACE\s+WEATHER|SWX\s+NIL|SWXA\s+CNL)\b", text))

    # Optional geographic relevance check when advisory explicitly names FIRs/ICAOs outside route
    geo_relevant = True
    if relevant_icaos:
        rel_set = {c.strip().upper() for c in relevant_icaos if c and len(c.strip()) == 4}
        rel_prefixes = {c[:2] for c in rel_set}
        mentioned_firs = set(re.findall(r"\bFIR\s+([A-Z]{4})\b", text))
        if mentioned_firs and not (mentioned_firs & rel_set) and not any(f[:2] in rel_prefixes for f in mentioned_firs):
            geo_relevant = False

    vaa = geo_relevant and (not neg_vaa) and bool(re.search(r"\b(VA ADVISORY|VOLCANIC ASH|VAA|VA CLD)\b", text))
    tca = geo_relevant and (not neg_tca) and bool(re.search(r"\b(TC ADVISORY|TROPICAL CYCLONE|TYPHOON|HURRICANE|TCA)\b", text))
    swxa = (not neg_swx) and bool(re.search(r"\b(SWX ADVISORY|SPACE WEATHER|HF COM MOD|GNSS SEV|RADIATION SEV)\b", text))
    flags = []
    if vaa:
        flags.append("VAA_VOLCANIC_ASH")
    if tca:
        flags.append("TCA_TROPICAL_CYCLONE")
    if swxa:
        flags.append("SWXA_SPACE_WEATHER")
    return {
        "has_vaa": vaa,
        "has_tca": tca,
        "has_swxa": swxa,
        "vaa_active": vaa,
        "tca_active": tca,
        "swxa_active": swxa,
        "flags": flags,
        "alerts": flags,
        "clear": len(flags) == 0,
    }

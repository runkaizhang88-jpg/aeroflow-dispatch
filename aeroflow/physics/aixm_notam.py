"""
Deterministic AIXM 5.1 / Digital NOTAM State Machine Parser (v4.0).

Replaces error-prone free-text E-item NLP guessing with strict XML state-machine evaluation
of ICAO / EUROCONTROL / FAA AIXM 5.1 Digital NOTAM events:
- `<aixm:AirportHeliport>` (AD.CLS -> operationalStatus=CLOSED)
- `<aixm:RunwayDirection>` / `<aixm:Runway>` (RWY.CLS / RWY.LIM -> LDA override, closed)
- `<aixm:Navaid>` (NAV.UNS -> ILS / VOR unserviceable)
- `<aixm:Airspace>` (SAA.ACT -> Temporary Restricted / Danger Area activation + FL band)
- Strict `<gml:TimePeriod>` (`beginPosition` / `endPosition`) temporal state transition
  evaluated deterministically against `reference_utc`.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import parse_iso_utc

try:
    from defusedxml import ElementTree as _SafeET  # type: ignore
except ImportError:  # pragma: no cover - fallback with strict DTD/ENTITY guard
    _SafeET = None

_XXE_PATTERN = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _safe_parse_xml(raw_xml: str) -> ET.Element:
    cleaned = (raw_xml or "").strip()
    if _XXE_PATTERN.search(cleaned):
        raise ValueError("Rejected AIXM XML containing forbidden DOCTYPE/ENTITY declaration (XXE protection).")
    if _SafeET is not None:
        return _SafeET.fromstring(cleaned)
    return ET.fromstring(cleaned)


def _local_tag(tag: str) -> str:
    """Strip XML namespace URI prefix `{...}TagName` -> `TagName`."""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _find_text(elem: ET.Element, local_names: List[str]) -> Optional[str]:
    for child in elem.iter():
        if _local_tag(child.tag) in local_names and child.text and child.text.strip():
            return child.text.strip()
    return None


def _find_distance_meters(elem: ET.Element, local_names: List[str]) -> Optional[int]:
    """Extract numeric runway distance and convert uom='FT' to meters (* 0.3048) deterministically."""
    for child in elem.iter():
        if _local_tag(child.tag) in local_names and child.text and child.text.strip():
            raw = child.text.strip()
            try:
                val = float(raw)
            except ValueError:
                continue
            uom = str(child.attrib.get("uom") or child.attrib.get("unit") or "M").strip().upper()
            if uom in ("FT", "FEET"):
                return round(val * 0.3048)
            return round(val)
    return None


def _extract_polygon(elem: ET.Element) -> List[List[float]]:
    """Extract GML posList or pos coordinate pairs (lat, lon) if present in an Airspace TimeSlice."""
    pos_list = _find_text(elem, ["posList"])
    if pos_list:
        vals = [float(x) for x in pos_list.split() if re.match(r"^-?\d+(\.\d+)?$", x)]
        if len(vals) >= 6 and len(vals) % 2 == 0:
            return [[vals[i], vals[i + 1]] for i in range(0, len(vals), 2)]
    pts: List[List[float]] = []
    for child in elem.iter():
        if _local_tag(child.tag) == "pos" and child.text:
            parts = child.text.strip().split()
            if len(parts) >= 2:
                try:
                    pts.append([float(parts[0]), float(parts[1])])
                except ValueError:
                    pass
    return pts if len(pts) >= 3 else []


def _parse_time_period(elem: ET.Element) -> tuple[Optional[datetime], Optional[datetime]]:
    b_txt = _find_text(elem, ["beginPosition", "startTime"])
    e_txt = _find_text(elem, ["endPosition", "endTime"])
    return parse_iso_utc(b_txt), parse_iso_utc(e_txt)


def is_aixm51_xml(raw_text: str) -> bool:
    s = (raw_text or "").lstrip()
    return s.startswith("<") and ("AIXM" in s.upper() or "TEMPDELTA" in s.upper() or "TIMESLICE" in s.upper())


def _find_fl_value(elem: ET.Element, local_names: List[str], default_fl: int) -> int:
    """Parse AIXM lowerLimit/upperLimit respecting uom ('FL' vs 'FT' vs 'M') & SFC/GND/UNL."""
    for child in elem.iter():
        if _local_tag(child.tag) in local_names and child.text and child.text.strip():
            raw = child.text.strip().upper()
            if raw in ("SFC", "GND", "0"):
                return 0
            if raw in ("UNL", "UNLIMITED"):
                return 999
            try:
                val = float(raw)
            except ValueError:
                continue
            uom = str(child.attrib.get("uom") or child.attrib.get("unit") or "FL").strip().upper()
            if uom in ("FT", "FEET"):
                return round(val / 100.0)
            if uom in ("M", "METERS"):
                return round((val * 3.28084) / 100.0)
            return round(val)
    return default_fl


def _extract_declared_distances(elem: ET.Element) -> Dict[str, Optional[int]]:
    """Disambiguate AIXM RunwayDeclaredDistanceValue by `<type>` (TORA/TODA/ASDA/LDA)."""
    out: Dict[str, Optional[int]] = {"LDA": None, "TORA": None, "TODA": None, "ASDA": None}
    for child in elem.iter():
        ltag = _local_tag(child.tag)
        if ltag == "RunwayDeclaredDistance":
            dtype = (_find_text(child, ["type"]) or "LDA").upper()
            val = _find_distance_meters(child, ["declaredDistanceValue", "distance"])
            if val is not None and dtype in out:
                out[dtype] = val
    # Direct flat fallback tags
    if out["LDA"] is None:
        out["LDA"] = _find_distance_meters(elem, ["landingDistanceAvailable", "lda"])
    if out["TORA"] is None:
        out["TORA"] = _find_distance_meters(elem, ["takeoffRunAvailable", "tora"])
    if out["TODA"] is None:
        out["TODA"] = _find_distance_meters(elem, ["takeoffDistanceAvailable", "toda"])
    if out["ASDA"] is None:
        out["ASDA"] = _find_distance_meters(elem, ["accelerateStopDistanceAvailable", "asda"])
    if all(v is None for v in out.values()):
        generic = _find_distance_meters(elem, ["declaredDistanceValue"])
        if generic is not None:
            out["LDA"] = generic
    return out


def _split_runway_ends(desig: str) -> List[str]:
    if not desig:
        return []
    return [tok.strip().upper() for tok in desig.split("/") if re.fullmatch(r"\d{2}[LCR]?", tok.strip().upper())]


def parse_aixm51_digital_notams(
    raw_xml: str,
    reference_utc: Optional[datetime] = None,
    window_start_utc: Optional[datetime] = None,
    window_end_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Parse AIXM 5.1 XML Digital NOTAM message(s) into deterministic AeroFlow NOTAM state objects (v9.0):
    - Resolves `xlink:href` airport association so `<aixm:Runway>` never picks `"18L/"` as ICAO.
    - Disambiguates `TORA`/`TODA`/`ASDA`/`LDA` declared distances.
    - Converts `uom="FT"` / `uom="M"` on `lowerLimit`/`upperLimit` into accurate Flight Levels.
    - Splits bidirectional runway closures (`18L/36R` -> `["18L", "36R"]`).
    """
    ref_dt = reference_utc or datetime.now(timezone.utc)
    win_start = window_start_utc or ref_dt
    win_end = window_end_utc or ref_dt
    root = _safe_parse_xml(raw_xml)
    results: List[Dict[str, Any]] = []

    # Pre-index gml:id -> ICAO from AirportHeliport features for xlink:href lookup
    id_to_icao: Dict[str, str] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) == "AirportHeliport":
            gid = next((v for k, v in elem.attrib.items() if _local_tag(k) == "id"), None)
            ic = _find_text(elem, ["locationIndicatorICAO", "designatorICAO", "designator"])
            if gid and ic and re.fullmatch(r"[A-Z]{4}", ic.upper()):
                id_to_icao[gid] = ic.upper()
                id_to_icao[f"#{gid}"] = ic.upper()
                id_to_icao[f"urn:uuid:{gid}"] = ic.upper()

    feature_tags = {"AirportHeliport", "Runway", "RunwayDirection", "Navaid", "Airspace"}
    for elem in root.iter():
        ltag = _local_tag(elem.tag)
        if ltag not in feature_tags:
            continue

        slices = [c for c in elem.iter() if _local_tag(c.tag).endswith("TimeSlice")]
        if not slices:
            slices = [elem]

        for ts in slices:
            interp = (_find_text(ts, ["interpretation"]) or "TEMPDELTA").upper()
            if interp == "BASELINE":
                continue

            vf, vt = _parse_time_period(ts)
            is_expired = bool(vt and win_start > vt)
            is_future = bool(vf and win_end < vf)

            # Resolve ICAO strictly: prefer explicit ICAO tags or xlink:href AirportHeliport lookup; NEVER accept runway designator as ICAO!
            icao_cand = _find_text(ts, ["locationIndicatorICAO", "designatorICAO"])
            if not icao_cand:
                for child in ts.iter():
                    if _local_tag(child.tag) in ("associatedAirportHeliport", "airportHeliport"):
                        href = next((v for k, v in child.attrib.items() if _local_tag(k) == "href"), "")
                        if href and href in id_to_icao:
                            icao_cand = id_to_icao[href]
                            break
                        if href and href.lstrip("#") in id_to_icao:
                            icao_cand = id_to_icao[href.lstrip("#")]
                            break
            if not icao_cand and ltag in ("AirportHeliport", "Airspace"):
                d_txt = _find_text(ts, ["designator"])
                if d_txt and re.fullmatch(r"[A-Z]{4}", d_txt.upper()):
                    icao_cand = d_txt.upper()
            if not icao_cand and len(id_to_icao) > 0:
                icao_cand = next(iter(id_to_icao.values()))
            icao = (icao_cand or "GENL").upper()[:4]

            rwy_desig = (_find_text(ts, ["runwayDesignator", "associatedRunway"]) or "").upper()
            if not rwy_desig and ltag in ("Runway", "RunwayDirection"):
                cand_d = (_find_text(ts, ["designator"]) or "").upper()
                if re.match(r"^\d{2}[LCR]?(/\d{2}[LCR]?)?$", cand_d):
                    rwy_desig = cand_d
            rwy_ends = _split_runway_ends(rwy_desig)

            status = (_find_text(ts, ["operationalStatus", "status", "availability"]) or "LIMITED").upper()
            navaid_type = (_find_text(ts, ["type"]) or "").upper()
            note = _find_text(ts, ["note", "annotation", "text"]) or f"AIXM 5.1 {ltag} {status}"
            dists = _extract_declared_distances(ts)
            lda_m_val = dists["LDA"]
            tora_m_val = dists["TORA"]
            min_fl_val = _find_fl_value(ts, ["lowerLimit", "minFL"], 0)
            max_fl_val = _find_fl_value(ts, ["upperLimit", "maxFL"], 999)
            polygon = _extract_polygon(ts) if ltag == "Airspace" else []

            rwy_closed = False
            all_rwy_closed = False
            ils_us = False
            airspace_res = False
            lda_override: Optional[int] = None
            tora_override: Optional[int] = None
            severity = "MEDIUM"
            tag = f"AIXM:{ltag.upper()}"

            if ltag in ("AirportHeliport", "Runway", "RunwayDirection"):
                if status in ("CLOSED", "CLSD", "UNSERVICEABLE", "OUT_OF_SERVICE"):
                    rwy_closed = True
                    all_rwy_closed = (ltag == "AirportHeliport") or (not rwy_ends)
                    severity = "CRITICAL"
                    tag = "AIXM AD CLSD" if ltag == "AirportHeliport" else f"AIXM RWY {rwy_desig or 'ALL'} CLSD"
                else:
                    if lda_m_val is not None:
                        lda_override = lda_m_val
                        severity = "HIGH"
                        tag = f"AIXM LDA {lda_override}M"
                    if tora_m_val is not None:
                        tora_override = tora_m_val
                        severity = "HIGH"
                        tag = f"AIXM TORA {tora_override}M"
            elif ltag == "Navaid":
                if status in ("UNSERVICEABLE", "U/S", "OUT_OF_SERVICE", "CLOSED"):
                    if "ILS" in navaid_type or "LOC" in navaid_type or "GP" in navaid_type or not navaid_type:
                        ils_us = True
                        severity = "HIGH"
                        tag = f"AIXM {navaid_type or 'ILS'} U/S"
            elif ltag == "Airspace":
                if status in ("ACTIVE", "RESTRICTED", "PROHIBITED", "DANGER"):
                    airspace_res = True
                    severity = "HIGH"
                    tag = "AIXM AIRSPACE ACT"

            results.append(
                {
                    "icao": icao,
                    "fir": icao,
                    "qcode": f"AIXM51:{ltag[:4].upper()}",
                    "classification_mode": "AIXM_5_1_STATE_MACHINE",
                    "deterministic_clear": True,
                    "requires_manual_verification": False,
                    "ambiguity_reason": None,
                    "min_fl": min_fl_val,
                    "max_fl": max_fl_val,
                    "valid_from_utc": vf.strftime("%Y-%m-%dT%H:%M:%SZ") if vf else None,
                    "valid_to_utc": vt.strftime("%Y-%m-%dT%H:%M:%SZ") if vt else None,
                    "is_expired": is_expired,
                    "is_future": is_future,
                    "schedule_inactive": False,
                    "exempted_aircraft": False,
                    "runway_closed": rwy_closed,
                    "all_runways_closed": all_rwy_closed,
                    "closed_runways": rwy_ends if (rwy_closed and rwy_ends) else [],
                    "ils_unserviceable": ils_us,
                    "airspace_restricted": airspace_res,
                    "polygon": polygon,
                    "lda_override_m": lda_override,
                    "tora_override_m": tora_override,
                    "toda_override_m": dists["TODA"],
                    "asda_override_m": dists["ASDA"],
                    "runway_ends": rwy_ends,
                    "severity": severity,
                    "tag": tag,
                    "text": note,
                    "e_text": note,
                }
            )

    return results

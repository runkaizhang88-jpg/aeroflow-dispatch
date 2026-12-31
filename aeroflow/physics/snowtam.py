"""
ICAO Annex 15 (2021 GRF) Structured SNOWTAM / Runway Condition Report (RCR) Decoder (v4.0).

Decodes standardized ICAO GRF Runway Condition Reports (RCR) & SNOWTAM messages:
  Example:
    SWCN0123 ZBAA 01150600 (SNOWTAM 0123)
    ZBAA 01150600 36R 5/5/3 100/100/75 NR/NR/04 WET/WET/SLUSH RWY 36R CHEMICALLY TREATED

Extracts:
- Aerodrome ICAO, observation UTC timestamp, runway designator
- RWYCC per runway third (TDZ / MID / ROLLOUT) & governing (minimum) RWYCC (0..6)
- Contaminant coverage (%) per third (10, 25, 50, 75, 100, NR)
- Contaminant depth (mm) per third (01..99 or NR)
- Contaminant description per third (DRY, WET, FROST, COMPACTED SNOW, SLUSH, STANDING WATER, ICE, WET ICE)
- ICAO GRF Runway Condition Assessment Matrix (RCAM) consistency verification
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional


_RCR_MAIN_RE = re.compile(
    r"\b([A-Z]{4})\s+(\d{8})\s+(\d{2}[LCR]?)\s+([0-6])/([0-6])/([0-6])\s+"
    r"(NR|\d{1,3})/(NR|\d{1,3})/(NR|\d{1,3})\s+"
    r"(NR|\d{2})/(NR|\d{2})/(NR|\d{2})\s+"
    r"([A-Z ]+?)/([A-Z ]+?)/([A-Z ]+?)"
    r"(?=\s+(?:RWY|CHEM|SAND|DRIFT|SNOWBANK|CLEARED|BRAKING|DEIC|PLOUGH|PLOW|ADJACENT|TAXIWAY|APRON|NR\b|[A-Z]{4}\s+\d{8})|\s*$)"
)

# Simplified short RCR format (e.g. "RCR ZBAA 36R 5/3/3 100/75/75 NR/05/06 WET/SLUSH/COMPACTED SNOW")
_RCR_SHORT_RE = re.compile(
    r"\bRCR\s+([A-Z]{4})\s+(\d{2}[LCR]?)\s+([0-6])/([0-6])/([0-6])"
    r"(?:\s+(NR|\d{1,3})/(NR|\d{1,3})/(NR|\d{1,3}))?"
    r"(?:\s+(NR|\d{2})/(NR|\d{2})/(NR|\d{2}))?"
    r"(?:\s+([A-Z ]+?)/([A-Z ]+?)/([A-Z ]+?))?"
    r"(?=\s+(?:RWY|CHEM|SAND|DRIFT|SNOWBANK|CLEARED|BRAKING|RCR\b)|\s*$)"
)

# ICAO Doc 9981 RCAM Maximum Allowable RWYCC per Contaminant Type (for deterministic integrity check)
RCAM_MAX_RWYCC: Dict[str, int] = {
    "DRY": 6,
    "FROST": 5,
    "WET": 5,
    "SLUSH": 5,             # > 3mm drops to 2
    "DRY SNOW": 5,          # > 3mm drops to 3
    "WET SNOW": 5,          # > 3mm drops to 3
    "COMPACTED SNOW": 4,    # OAT > -15°C drops to 3
    "SLIPPERY WET": 3,
    "STANDING WATER": 2,
    "ICE": 1,
    "WET ICE": 0,
    "WATER ON TOP OF COMPACTED SNOW": 0,
    "DRY SNOW OR WET SNOW ON TOP OF ICE": 0,
}

_KNOWN_CONTAMS = sorted(RCAM_MAX_RWYCC.keys(), key=len, reverse=True)


def is_snowtam_or_rcr(raw_text: str) -> bool:
    up = (raw_text or "").upper()
    return ("SNOWTAM" in up or up.startswith("SW") or "RCR " in up) and bool(
        re.search(r"\b[0-6]/[0-6]/[0-6]\b", up)
    )


def _parse_depth(tok: Optional[str]) -> Optional[int]:
    if not tok or tok == "NR":
        return None
    try:
        return int(tok)
    except ValueError:
        return None


def _parse_cov(tok: Optional[str]) -> Optional[int]:
    if not tok or tok == "NR":
        return None
    try:
        return int(tok)
    except ValueError:
        return None


def _normalize_contaminant(raw: str) -> str:
    txt = " ".join((raw or "").strip().upper().split())
    if txt in RCAM_MAX_RWYCC or txt == "NR":
        return txt
    for k in _KNOWN_CONTAMS:
        if txt.startswith(k):
            return k
    return txt


def _rcam_max_code(contam: str, depth_mm: Optional[int], cov_pct: Optional[int], oat_c: Optional[float] = None) -> int:
    # ICAO Doc 9981 GRF rule: <= 25% coverage in a runway third permits RWYCC 6
    if cov_pct is not None and cov_pct <= 25:
        return 6
    base = RCAM_MAX_RWYCC.get(contam, 6)
    if contam in ("SLUSH", "STANDING WATER") and depth_mm is not None and depth_mm > 3:
        return 2
    if contam in ("DRY SNOW", "WET SNOW") and depth_mm is not None and depth_mm > 3:
        return 3
    if contam == "COMPACTED SNOW" and oat_c is not None and oat_c > -15.0:
        return 3
    return base


def _resolve_snowtam_obs_utc(obs_mmddhhmm: Optional[str], ref_dt: Optional[datetime]) -> Optional[datetime]:
    if not obs_mmddhhmm or len(obs_mmddhhmm) != 8 or not obs_mmddhhmm.isdigit():
        return None
    ref = (ref_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    mo, dy, hr, mn = int(obs_mmddhhmm[0:2]), int(obs_mmddhhmm[2:4]), int(obs_mmddhhmm[4:6]), int(obs_mmddhhmm[6:8])
    cands: List[datetime] = []
    for yr in (ref.year - 1, ref.year, ref.year + 1):
        try:
            cands.append(datetime(yr, mo, dy, hr, mn, tzinfo=timezone.utc))
        except ValueError:
            pass
    return min(cands, key=lambda dt: abs((dt - ref).total_seconds())) if cands else None


def _build_rcr_item(
    *,
    icao: str,
    obs_group: Optional[str],
    rwy: str,
    codes: List[int],
    covs: List[Optional[int]],
    depths: List[Optional[int]],
    contams: List[str],
    raw_up: str,
    reference_utc: Optional[datetime] = None,
    oat_c: Optional[float] = None,
) -> Dict[str, Any]:
    clean_contams = [_normalize_contaminant(c) for c in contams]
    rcam_warnings: List[str] = []
    for idx, (code, depth, cov, contam) in enumerate(zip(codes, depths, covs, clean_contams)):
        third = ("TDZ", "MID", "ROLLOUT")[idx]
        if contam in RCAM_MAX_RWYCC:
            max_allowed = _rcam_max_code(contam, depth, cov, oat_c=oat_c)
            if code > max_allowed:
                rcam_warnings.append(
                    f"{third}: RWYCC {code} exceeds ICAO RCAM max {max_allowed} for {contam}"
                    + (f" ({depth}mm)" if depth is not None else "")
                )

    governing_rwycc = min(codes)
    if rcam_warnings:
        for code, depth, cov, contam in zip(codes, depths, covs, clean_contams):
            if contam in RCAM_MAX_RWYCC:
                cap = _rcam_max_code(contam, depth, cov, oat_c=oat_c)
                governing_rwycc = min(governing_rwycc, cap)

    # ICAO Annex 15 SNOWTAM maximum validity is 8 hours
    obs_dt = _resolve_snowtam_obs_utc(obs_group, reference_utc)
    is_expired = False
    valid_to_utc: Optional[str] = None
    if obs_dt is not None:
        exp_dt = obs_dt + timedelta(hours=8)
        valid_to_utc = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        if reference_utc is not None and reference_utc.astimezone(timezone.utc) > exp_dt:
            is_expired = True

    max_depth_mm = max((d for d in depths if d is not None), default=0)
    return {
        "format": "ICAO_GRF_SNOWTAM_RCR",
        "icao": icao,
        "obs_mmddhhmm": obs_group,
        "observed_at_utc": obs_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if obs_dt else None,
        "valid_to_utc": valid_to_utc,
        "is_expired": is_expired,
        "runway": rwy,
        "rwycc_thirds": codes,
        "coverage_pct_thirds": covs,
        "depth_mm_thirds": depths,
        "max_depth_mm": max_depth_mm,
        "contaminant_thirds": clean_contams,
        "governing_rwycc": governing_rwycc,
        "rwycc_prohibited": governing_rwycc == 0,
        "rcam_consistent": len(rcam_warnings) == 0,
        "rcam_warnings": rcam_warnings,
        "chemically_treated": "CHEMICALLY TREATED" in raw_up,
        "raw": raw_up,
    }


def parse_snowtam_rcr_all(
    raw_text: str,
    *,
    reference_utc: Optional[datetime] = None,
    oat_c: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Decode ALL runway sections present in a multi-runway ICAO 2021 GRF SNOWTAM/RCR bulletin."""
    up = " ".join((raw_text or "").strip().upper().split())
    if not up:
        return []
    items: List[Dict[str, Any]] = []
    for m in _RCR_MAIN_RE.finditer(up):
        items.append(
            _build_rcr_item(
                icao=m.group(1),
                obs_group=m.group(2),
                rwy=m.group(3),
                codes=[int(m.group(4)), int(m.group(5)), int(m.group(6))],
                covs=[_parse_cov(m.group(7)), _parse_cov(m.group(8)), _parse_cov(m.group(9))],
                depths=[_parse_depth(m.group(10)), _parse_depth(m.group(11)), _parse_depth(m.group(12))],
                contams=[m.group(13), m.group(14), m.group(15)],
                raw_up=up,
                reference_utc=reference_utc,
                oat_c=oat_c,
            )
        )
    if items:
        return items

    for ms in _RCR_SHORT_RE.finditer(up):
        items.append(
            _build_rcr_item(
                icao=ms.group(1),
                obs_group=None,
                rwy=ms.group(2),
                codes=[int(ms.group(3)), int(ms.group(4)), int(ms.group(5))],
                covs=[_parse_cov(ms.group(6)), _parse_cov(ms.group(7)), _parse_cov(ms.group(8))],
                depths=[_parse_depth(ms.group(9)), _parse_depth(ms.group(10)), _parse_depth(ms.group(11))],
                contams=[ms.group(12) or "NR", ms.group(13) or "NR", ms.group(14) or "NR"],
                raw_up=up,
                reference_utc=reference_utc,
                oat_c=oat_c,
            )
        )
    return items


def parse_snowtam_rcr(
    raw_text: str,
    *,
    reference_utc: Optional[datetime] = None,
    oat_c: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Strictly decode an ICAO 2021 GRF SNOWTAM or RCR (returns primary with `all_runways` list)."""
    items = parse_snowtam_rcr_all(raw_text, reference_utc=reference_utc, oat_c=oat_c)
    if not items:
        return None
    primary = dict(items[0])
    primary["all_runways"] = items
    return primary

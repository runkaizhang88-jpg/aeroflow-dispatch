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
from typing import Any, Dict, List, Optional


_RCR_MAIN_RE = re.compile(
    r"\b([A-Z]{4})\s+(\d{8})\s+(\d{2}[LCR]?)\s+([0-6])/([0-6])/([0-6])\s+"
    r"(NR|\d{1,3})/(NR|\d{1,3})/(NR|\d{1,3})\s+"
    r"(NR|\d{2})/(NR|\d{2})/(NR|\d{2})\s+"
    r"([A-Z ]+?)/([A-Z ]+?)/([A-Z ]+?)(?=\s+RWY|\s+CHEM|\s+SAND|\s+DRIFT|\s*$)"
)

# Simplified short RCR format (e.g. "RCR ZBAA 36R 5/3/3 100/75/75 NR/05/06 WET/SLUSH/COMPACTED SNOW")
_RCR_SHORT_RE = re.compile(
    r"\bRCR\s+([A-Z]{4})\s+(\d{2}[LCR]?)\s+([0-6])/([0-6])/([0-6])"
    r"(?:\s+(NR|\d{1,3})/(NR|\d{1,3})/(NR|\d{1,3}))?"
    r"(?:\s+(NR|\d{2})/(NR|\d{2})/(NR|\d{2}))?"
    r"(?:\s+([A-Z ]+?)/([A-Z ]+?)/([A-Z ]+?))?(?=\s+RWY|\s*$)"
)

# ICAO Doc 9981 RCAM Maximum Allowable RWYCC per Contaminant Type (for deterministic integrity check)
RCAM_MAX_RWYCC: Dict[str, int] = {
    "DRY": 6,
    "FROST": 5,
    "WET": 5,
    "SLUSH": 5,  # > 3mm drops to 2
    "DRY SNOW": 5,
    "WET SNOW": 5,
    "COMPACTED SNOW": 4,
    "SLIPPERY WET": 3,
    "STANDING WATER": 2,
    "ICE": 1,
    "WET ICE": 0,
    "WATER ON TOP OF COMPACTED SNOW": 0,
    "DRY SNOW OR WET SNOW ON TOP OF ICE": 0,
}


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


def parse_snowtam_rcr(raw_text: str) -> Optional[Dict[str, Any]]:
    """
    Strictly decode an ICAO 2021 GRF SNOWTAM or Runway Condition Report (RCR).
    Performs RCAM consistency cross-checking so corrupted/inconsistent RCR codes fail closed.
    """
    up = " ".join((raw_text or "").strip().upper().split())
    if not up:
        return None

    m = _RCR_MAIN_RE.search(up)
    obs_group: Optional[str] = None
    if m:
        icao = m.group(1)
        obs_group = m.group(2)  # MMDDHHMM
        rwy = m.group(3)
        codes = [int(m.group(4)), int(m.group(5)), int(m.group(6))]
        covs = [_parse_cov(m.group(7)), _parse_cov(m.group(8)), _parse_cov(m.group(9))]
        depths = [_parse_depth(m.group(10)), _parse_depth(m.group(11)), _parse_depth(m.group(12))]
        contams = [m.group(13).strip(), m.group(14).strip(), m.group(15).strip()]
    else:
        ms = _RCR_SHORT_RE.search(up)
        if not ms:
            return None
        icao = ms.group(1)
        rwy = ms.group(2)
        codes = [int(ms.group(3)), int(ms.group(4)), int(ms.group(5))]
        covs = [_parse_cov(ms.group(6)), _parse_cov(ms.group(7)), _parse_cov(ms.group(8))]
        depths = [_parse_depth(ms.group(9)), _parse_depth(ms.group(10)), _parse_depth(ms.group(11))]
        contams = [
            (ms.group(12) or "NR").strip(),
            (ms.group(13) or "NR").strip(),
            (ms.group(14) or "NR").strip(),
        ]

    # RCAM deterministic cross-check (detect inconsistent/upgraded RWYCC violating ICAO Doc 9981)
    rcam_warnings: List[str] = []
    for idx, (code, depth, contam) in enumerate(zip(codes, depths, contams)):
        third = ("TDZ", "MID", "ROLLOUT")[idx]
        if contam in RCAM_MAX_RWYCC:
            max_allowed = RCAM_MAX_RWYCC[contam]
            if contam == "SLUSH" and depth is not None and depth > 3:
                max_allowed = 2
            if contam == "STANDING WATER" and depth is not None and depth > 3:
                max_allowed = 2
            if code > max_allowed:
                rcam_warnings.append(
                    f"{third}: RWYCC {code} exceeds ICAO RCAM max {max_allowed} for {contam}"
                    + (f" ({depth}mm)" if depth is not None else "")
                )

    governing_rwycc = min(codes)
    # Fail-closed: if RCAM reports higher code than physics allows (e.g. SLUSH 6mm reporting 5), downgrade conservatively
    if rcam_warnings:
        for code, depth, contam in zip(codes, depths, contams):
            if contam in RCAM_MAX_RWYCC:
                cap = 2 if (contam in ("SLUSH", "STANDING WATER") and depth is not None and depth > 3) else RCAM_MAX_RWYCC[contam]
                governing_rwycc = min(governing_rwycc, cap)

    return {
        "format": "ICAO_GRF_SNOWTAM_RCR",
        "icao": icao,
        "obs_mmddhhmm": obs_group,
        "runway": rwy,
        "rwycc_thirds": codes,
        "coverage_pct_thirds": covs,
        "depth_mm_thirds": depths,
        "contaminant_thirds": contams,
        "governing_rwycc": governing_rwycc,
        "rwycc_prohibited": governing_rwycc == 0,
        "rcam_consistent": len(rcam_warnings) == 0,
        "rcam_warnings": rcam_warnings,
        "chemically_treated": "CHEMICALLY TREATED" in up,
        "raw": up,
    }

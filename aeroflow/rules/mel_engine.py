"""
Unified MEL / CDL Penalty, Deadline & Conflict Engine (Single Source of Truth, v8.0).

Shared by BOTH `AircraftConfigNode` (live OCC M&E work orders) and `MELDeviationNode`
(interactive/scenario MEL stacking) so penalty keys (`burn_multiplier`, `rvsm_revoked`,
`mtow_penalty_kg`, `mlw_penalty_kg`, `min_runway_m`, `field_length_factor`,
`forbid_wet_runway`, `forbid_icing`, `forbid_thunderstorm`, `forbid_etops`,
`pbn_revoked`, deadline expiry, and mutual conflict matrix) NEVER diverge.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.adapters.base import parse_iso_utc, utc_now


def apply_mel_item(
    ac: Dict[str, Any],
    *,
    mel_id: str,
    catalog: Dict[str, Dict[str, Any]],
    ref_dt: Optional[datetime] = None,
    deferred_utc: str = "",
    explicit_due_utc: Optional[str] = None,
    om_verified: bool = True,
    source: str = "MEL_NODE",
    wo_id: Optional[str] = None,
    override_title: Optional[str] = None,
    override_kind: Optional[str] = None,
    override_category: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Apply a single MEL or CDL item to `ac["effective"]` and record deadlines,
    mutual conflicts, and (O)/(M) procedures consistently.
    """
    mcode = (mel_id or "NONE").strip().upper()
    # Normalize shorthand ATA codes from M&E (e.g., "32-42-01" -> "MEL-32-42-01") if catalog has prefixed entry
    if mcode != "NONE" and mcode not in catalog:
        prefixed = f"MEL-{mcode}"
        cdl_prefixed = f"CDL-{mcode}"
        if prefixed in catalog:
            mcode = prefixed
        elif cdl_prefixed in catalog:
            mcode = cdl_prefixed

    is_unknown_mel = mcode != "NONE" and mcode not in catalog
    item = catalog.get(mcode) or {
        "id": mcode,
        "kind": override_kind or "MEL",
        "title": override_title or f"UNCATALOGED {mcode}",
        "category": override_category or "C",
        "cat_days": {"A": 1, "B": 3, "C": 10, "D": 120}.get((override_category or "C").upper(), 10),
        "penalties": {},
        "conflicts_with": [],
        "procedures": ["(O)/(M) Uncataloged MEL/CDL — requires approved DDG lookup and engineering clearance"],
    }
    now_dt = ref_dt or utc_now()

    cat_days = int(item.get("cat_days", 0))
    is_expired = False
    due_utc_str: Optional[str] = None
    if explicit_due_utc:
        due_dt = parse_iso_utc(explicit_due_utc)
        if due_dt is not None:
            due_utc_str = due_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            if now_dt > due_dt:
                is_expired = True
    elif deferred_utc and cat_days > 0:
        def_dt = parse_iso_utc(deferred_utc)
        if def_dt is not None:
            # CCAR-121 / MMEL calendar day rule: excludes day of discovery; starts 00:00 UTC next calendar day
            next_midnight = (def_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            due_dt = next_midnight + timedelta(days=cat_days)
            due_utc_str = due_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            if now_dt > due_dt:
                is_expired = True

    existing_ids = {str(m.get("id", "")).upper() for m in ac.get("active_mels", [])}
    conflicts_here: List[str] = []
    for cid in item.get("conflicts_with", []):
        if str(cid).upper() in existing_ids:
            conflicts_here.append(f"{mcode} × {cid}")
    for m in ac.get("active_mels", []):
        if mcode in [str(x).upper() for x in m.get("conflicts_with", [])]:
            pair = f"{m['id']} × {mcode}"
            if pair not in conflicts_here:
                conflicts_here.append(pair)

    eff = ac["effective"]
    p = item.get("penalties") or {}
    tags: List[str] = []

    kind = str(override_kind or item.get("kind", "MEL")).upper()
    if kind == "CDL":
        tags.append("CDL")
    if is_unknown_mel:
        ac.setdefault("unknown_mels", []).append({"id": mcode, "source": source, "wo_id": wo_id})
        tags.append("UNKNOWN MEL!")
    if is_expired:
        ac.setdefault("expired_mels", []).append({"id": mcode, "due_utc": due_utc_str, "source": source})
        tags.append("EXPIRED!")
    if conflicts_here:
        ac.setdefault("mel_conflicts", []).extend(conflicts_here)
        tags.append("CONFLICT!")
    if not om_verified and (item.get("procedures") or is_unknown_mel):
        ac.setdefault("unverified_om_mels", []).append(mcode)
        tags.append("O/M UNVERIFIED")

    if p.get("max_cruise_fl") is not None:
        eff["max_cruise_fl"] = min(int(eff["max_cruise_fl"]), int(p["max_cruise_fl"]))
        tags.append(f"MAX FL{eff['max_cruise_fl']}")

    # Accept canonical `burn_multiplier` (and legacy alias `cruise_burn_multiplier` if ever supplied)
    burn_mult = p.get("burn_multiplier", p.get("cruise_burn_multiplier"))
    if burn_mult is not None:
        eff["cruise_burn_multiplier"] = round(float(eff["cruise_burn_multiplier"]) * float(burn_mult), 4)
        tags.append(f"BURN x{burn_mult}")

    oew_floor = int(eff.get("oew_kg", 0))
    if p.get("mtow_penalty_kg"):
        eff["mtow_kg"] = max(oew_floor, int(eff["mtow_kg"]) - int(p["mtow_penalty_kg"]))
        tags.append(f"MTOW -{p['mtow_penalty_kg']}kg")
    if p.get("mlw_penalty_kg"):
        eff["mlw_kg"] = max(oew_floor, int(eff["mlw_kg"]) - int(p["mlw_penalty_kg"]))
        tags.append(f"MLW -{p['mlw_penalty_kg']}kg")
    if p.get("min_runway_m"):
        eff["min_runway_m"] = max(int(eff["min_runway_m"]), int(p["min_runway_m"]))
        tags.append(f"RWY>={p['min_runway_m']}m")
    if p.get("field_length_factor"):
        eff["field_length_factor"] = round(float(eff.get("field_length_factor", 1.0)) * float(p["field_length_factor"]), 4)
        tags.append(f"FLD x{p['field_length_factor']}")
    if p.get("taxi_fuel_add_kg"):
        eff["taxi_fuel_add_kg"] = float(eff.get("taxi_fuel_add_kg", 0.0)) + float(p["taxi_fuel_add_kg"])
        tags.append(f"TAXI +{p['taxi_fuel_add_kg']}kg")
    if p.get("forbid_wet_runway"):
        eff["forbid_wet_runway"] = True
        tags.append("DRY RWY ONLY")
    if p.get("forbid_icing"):
        eff["forbid_icing"] = True
        tags.append("NO ICING")
    if p.get("forbid_thunderstorm"):
        eff["forbid_thunderstorm"] = True
        tags.append("NO TS")
    if p.get("forbid_etops"):
        eff["forbid_etops"] = True
        tags.append("NO ETOPS")
    if p.get("forbid_flex_takeoff"):
        eff["forbid_flex_takeoff"] = True
        tags.append("NO FLEX")
    if p.get("rvsm_revoked") or p.get("forbid_rvsm"):
        eff["rvsm_capable"] = False
        tags.append("NON-RVSM")
    if p.get("pbn_revoked"):
        revoked = {str(x).upper() for x in p["pbn_revoked"]}
        eff["pbn_specs"] = [s for s in eff.get("pbn_specs", []) if str(s).upper() not in revoked]
        tags.append(f"NO {'/'.join(p['pbn_revoked'])}")

    record = {
        "id": mcode,
        "code": mcode,
        "kind": kind,
        "item_type": kind,
        "title": override_title or item.get("title") or mcode,
        "category": override_category or item.get("category") or "C",
        "source": source,
        "wo_id": wo_id,
        "due_utc": due_utc_str,
        "due_at_utc": due_utc_str,
        "is_expired": is_expired,
        "is_unknown": is_unknown_mel,
        "om_verified": om_verified,
        "conflicts_with": list(item.get("conflicts_with") or []),
        "procedures": list(item.get("procedures") or []),
        "tags": tags,
    }
    ac.setdefault("active_mels", []).append(record)
    for proc in item.get("procedures", []):
        ac.setdefault("mel_procedures", []).append(f"[{mcode}] {proc}")
    if p.get("operational_note"):
        ac.setdefault("notes", []).append(f"[{mcode}] {p['operational_note']}")

    return {
        "item": item,
        "record": record,
        "tags": tags,
        "is_expired": is_expired,
        "is_unknown": is_unknown_mel,
        "conflicts": conflicts_here,
    }

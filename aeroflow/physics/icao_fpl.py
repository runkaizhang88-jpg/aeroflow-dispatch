"""
ICAO Doc 4444 Flight Plan (FPL Items 3-19) & AFTN / ACARS Dispatch Uplink Generator.

Automatically maps aircraft capabilities, active MEL degradations (RVSM / PBN),
China Metric RVSM vs Imperial speed/level groups, FIR boundary EETs, and
Item 18 PBN/NAV/DOF/REG/SEL/RMK indicators.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List


def _map_pbn_codes(pbn_specs: List[str]) -> str:
    """Map AeroFlow PBN capabilities to official ICAO Item 18 PBN/ 2-char codes."""
    code_map = {
        "RNAV5": "B1",  # RNAV 5 GNSS
        "RNAV1": "D1",  # RNAV 1 GNSS
        "RNP1": "O1",   # Basic RNP 1 GNSS
        "RNP4": "L1",   # RNP 4 Oceanic/Remote
        "RNP_APCH": "S1",
        "RNP_AR": "T1",  # RNP AR APCH with RF
    }
    codes = [code_map[s] for s in pbn_specs if s in code_map]
    return "".join(sorted(set(codes))) or "B2"


def _mode_s_prefix_for_reg(reg: str) -> str:
    """Map civil aircraft registration nationality prefix to ICAO Annex 10 24-bit Mode-S hex block."""
    r = (reg or "").upper().replace("-", "")
    if r.startswith("B") and not r.startswith("BGA"):
        return "78"  # China (CAAC)
    if r.startswith("N"):
        return "A0"  # United States (FAA)
    if r.startswith("G"):
        return "40"  # United Kingdom
    if r.startswith("F"):
        return "38"  # France
    if r.startswith("D"):
        return "3C"  # Germany
    if r.startswith("JA"):
        return "84"  # Japan
    if r.startswith("VH"):
        return "7C"  # Australia
    if r.startswith("9V"):
        return "76"  # Singapore
    if r.startswith("HL"):
        return "71"  # South Korea
    if r.startswith("C"):
        return "C0"  # Canada
    return "78"


def generate_icao_fpl(ofp: Dict[str, Any]) -> Dict[str, Any]:
    """Generate official ICAO FPL (Items 3-19) and formatted AFTN/ACARS uplink strings from an OFP release."""
    flight_no = str(ofp.get("flight_no", "AFL101")).upper()
    ac_code = str(ofp.get("aircraft_code", "B737-800")).upper()
    reg = str(ofp.get("registration", "B1000")).replace("-", "").upper()
    dep = str(ofp.get("dep_icao", "ZBAA")).upper()
    dest = str(ofp.get("dest_icao", "ZSSS")).upper()
    altn1 = str(ofp.get("altn_icao", "ZSHC")).upper()
    altn2 = str(ofp.get("altn2_icao") or "").upper()
    to_altn = str(ofp.get("takeoff_altn_icao") or "").upper()

    # ICAO type designator, Wake Turbulence Category, and Approach Performance Category (PER/)
    icao_type_map = {
        "B737-800": ("B738", "M", "C"),
        "A320-214": ("A320", "M", "C"),
        "C919-STD": ("C919", "M", "C"),
        "B787-9":   ("B789", "H", "D"),
    }
    icao_type, wtc, perf_cat = icao_type_map.get(ac_code, (ac_code[:4], "M", "C"))

    # Item 10a/10b Equipment & Surveillance dynamically reflects RVSM / PBN / widebody SATCOM status
    rvsm = bool(ofp.get("rvsm_capable", True))
    pbn_specs = list(ofp.get("pbn_specs") or ["RNAV5", "RNAV1", "RNP1"])
    req_pbn = str(ofp.get("pbn_spec") or "").upper()
    if req_pbn and req_pbn not in pbn_specs and req_pbn == "RNP_AR" and "RNP1" in pbn_specs:
        # Only advertise T1 when aircraft is actually authorized for RNP_AR
        pass
    has_pbn = len(pbn_specs) > 0
    is_longhaul_ac = wtc == "H"
    satcom_cpdlc = "J3J5M1" if is_longhaul_ac else "J1"
    item10a = f"SDE2E3FGHI{satcom_cpdlc}" + ("R" if has_pbn else "") + ("W" if rvsm else "") + "XY"
    item10b = "LB1D1" if is_longhaul_ac else "LB1"
    pbn_str = _map_pbn_codes(pbn_specs) if has_pbn else ""

    # Deterministic 24-bit ICAO Mode S hex address (CODE/) matched to registration nationality block
    import hashlib
    mode_s_hex = _mode_s_prefix_for_reg(reg) + hashlib.sha256(reg.encode("ascii")).hexdigest()[:4].upper()

    # Item 13 EOBT & Item 18 DOF anchored on flight STD/EOBT (fallback reference_utc)
    ref_utc = str(ofp.get("std_utc") or ofp.get("reference_utc") or ofp.get("generated_utc") or "")
    try:
        dt = datetime.fromisoformat(ref_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    eobt = dt.strftime("%H%M")
    dof = dt.strftime("%y%m%d")

    # Item 15 Speed & Initial Level:
    # China ATMB Metric RVSM uses km/h + 10m level (e.g. K0852S1070); Imperial uses kt + FL (e.g. N0460F350)
    tas_kt = int(ofp.get("cruise_tas_kt") or 450)
    tas_kmh = round(tas_kt * 1.852)
    airspace_sys = str(ofp.get("airspace_system") or "")
    is_metric = airspace_sys == "CAAC_METRIC_RVSM" and bool(ofp.get("assigned_meters"))
    if is_metric:
        lvl_str = f"S{int(ofp['assigned_meters']) // 10:04d}"
        spd_lvl_init = f"K{tas_kmh:04d}{lvl_str}"
    else:
        lvl_str = f"F{int(ofp.get('effective_fl', 350)):03d}"
        spd_lvl_init = f"N{tas_kt:04d}{lvl_str}"

    # Build ICAO Doc 4444 / ATMB Item 15: [SID] FIX AWY FIX[/NEW_SPD_LVL] DCT FIX [STAR]
    navlog = ofp.get("navlog") or []
    route_tokens: List[str] = []
    if len(navlog) >= 3:
        enr_legs = navlog[1:-1]
        prev_awy: str = ""
        prev_fl = int(enr_legs[0].get("fl", ofp.get("effective_fl", 350)))
        for idx, lg in enumerate(enr_legs):
            fix = str(lg.get("fix", "")).upper()
            awy = str(lg.get("airway") or "DCT").upper()
            cur_fl = int(lg.get("fl", prev_fl))
            cur_fir = str(lg.get("fir") or "")
            if idx == 0:
                route_tokens.append(fix)
                prev_awy = awy
                continue
            # Always insert DCT explicitly between consecutive direct fixes (Doc 4444 Item 15)
            if awy == "DCT":
                if route_tokens and route_tokens[-1] != "DCT":
                    route_tokens.append("DCT")
                prev_awy = "DCT"
            elif awy != prev_awy:
                route_tokens.append(awy)
                prev_awy = awy
            fix_tok = fix
            if cur_fl != prev_fl:
                leg_tas = int(lg.get("tas") or tas_kt)
                if cur_fir[:2] in ("ZB", "ZG", "ZH", "ZJ", "ZL", "ZP", "ZS", "ZU", "ZW", "ZY"):
                    m_lvl = round(cur_fl * 30.48 / 100.0) * 10
                    fix_tok = f"{fix}/K{round(leg_tas * 1.852):04d}S{m_lvl:04d}"
                else:
                    fix_tok = f"{fix}/N{leg_tas:04d}F{cur_fl:03d}"
                prev_fl = cur_fl
            next_awy = str(enr_legs[idx + 1].get("airway") or "DCT").upper() if idx + 1 < len(enr_legs) else ""
            if idx == len(enr_legs) - 1 or awy == "DCT" or next_awy != awy or fix_tok != fix:
                route_tokens.append(fix_tok)
        route_str = " ".join(route_tokens) or str(ofp.get("airway_spec") or "DCT")
    else:
        route_str = str(ofp.get("airway_spec") or "DCT")

    item15 = f"{spd_lvl_init} {route_str}"

    # Item 16 EET & Alternates
    eh, em = divmod(int(ofp.get("eet_min", 90)), 60)
    eet_hhmm = f"{eh:02d}{em:02d}"
    item16 = f"{dest}{eet_hhmm} {altn1}" + (f" {altn2}" if altn2 else "")

    # Item 18 FIR EETs (skip departure FIR at 0000; record FIR boundary crossings only),
    # RIF/ (CCAR-121.631 / B044 Redispatch), PER/, CODE/ & standard RMK/
    firs_eet: List[str] = []
    dep_fir = ""
    if navlog:
        for lg0 in navlog:
            f0 = str(lg0.get("fir") or "")
            if f0 and f0 != "DEFAULT":
                dep_fir = f0
                break
    seen_firs = {dep_fir} if dep_fir else set()
    prev_cum_min = 0
    for lg in navlog:
        fir = str(lg.get("fir") or "")
        cum_m = int(lg.get("cum_min", 0))
        if fir and fir != "DEFAULT" and fir not in seen_firs:
            seen_firs.add(fir)
            # Estimate FIR boundary entry midway between previous fix and first fix in new FIR
            entry_min = max(1, (prev_cum_min + cum_m) // 2) if prev_cum_min < cum_m else max(1, cum_m)
            ch, cm = divmod(entry_min, 60)
            firs_eet.append(f"{fir}{ch:02d}{cm:02d}")
        prev_cum_min = cum_m
    eet_field = f"EET/{' '.join(firs_eet)}" if firs_eet else ""
    to_altn_rmk = f" TALT/{to_altn}" if to_altn else ""

    # v9.0 P0-14: Wire RIF/ from BOTH structured `redispatch` dict AND FuelPolicy `redispatch_enabled`/`redispatch_dp`
    redisp = ofp.get("redispatch") or {}
    redisp_dp = ofp.get("redispatch_dp") or {}
    rif_field = ""
    dp_fix = ""
    if redisp.get("active") and redisp.get("decision_point"):
        dp_fix = str(redisp["decision_point"]).upper()
    elif ofp.get("redispatch_enabled") and redisp_dp.get("optimal_dp_fix"):
        dp_fix = str(redisp_dp["optimal_dp_fix"]).upper()
    if dp_fix:
        rif_field = f" RIF/{dp_fix} DCT {dest}"

    # Keep Item 18 strictly ICAO Doc 4444 compliant (put non-standard step climb info inside RMK/)
    step = ofp.get("step_climb") or {}
    rmk_tokens = ["TCAS EQUIPPED"]
    if step.get("step_climb_recommended") and step.get("step_fl"):
        rmk_tokens.append(f"STEP FL{step['step_fl']}")
    if ofp.get("dep_runway"):
        rmk_tokens.append(f"DEP RWY {ofp['dep_runway']}")

    pbn_field = f"PBN/{pbn_str} " if pbn_str else ""
    nav_field = "NAV/SBAS " if has_pbn else ""
    item18 = (
        f"{pbn_field}{nav_field}DOF/{dof} REG/{reg} {eet_field} "
        f"PER/{perf_cat} CODE/{mode_s_hex} OPR/AEROFLOW{rif_field}{to_altn_rmk} RMK/{' '.join(rmk_tokens)}"
    ).strip()
    item18 = " ".join(item18.split())

    # Item 19 Supplementary Info (held by dispatch/ATS for SAR RQS queries — NOT transmitted in routine AFTN FPL!)
    end_min = int(ofp.get("endurance_min") or (int(ofp.get("eet_min", 90)) + 90))
    end_h, end_m = divmod(end_min, 60)
    pob = int(ofp.get("total_pax") or 150) + (11 if wtc == "H" else 6)
    # Scale life-raft / dinghy count & total capacity dynamically so capacity >= POB
    dinghy_cap_each = 55
    dinghy_num = max(2, (pob + dinghy_cap_each - 1) // dinghy_cap_each)
    dinghy_total_cap = dinghy_num * dinghy_cap_each
    item19 = f"E/{end_h:02d}{end_m:02d} P/{pob:03d} R/UVE S/M J/L D/{dinghy_num:02d} {dinghy_total_cap:03d} C ORANGE A/WHITE BLUE"

    # Routine ICAO Doc 4444 FPL message (Items 3-18 ONLY)
    fpl_text = "\n".join(
        [
            f"(FPL-{flight_no}-IS",
            f"-{icao_type}/{wtc}-{item10a}/{item10b}",
            f"-{dep}{eobt}",
            f"-{item15}",
            f"-{item16}",
            f"-{item18})",
        ]
    )

    aftn_msg = "\n".join(
        [
            f"ZCZC AFL{eobt}",
            f"FF {dep}ZTZX {dest}ZTZX {altn1}ZTZX",
            f"{dt.strftime('%d%H%M')} {dep}AFLO",
            fpl_text,
            "NNNN",
        ]
    )

    trim_disp = str(ofp.get("stab_trim_label") or f"{ofp.get('stab_trim_units', 0)}U")
    acars_uplink = "\n".join(
        [
            f"ACARS DISPATCH UPLINK · {flight_no} · {dep}-{dest} · {dt.strftime('%d%b%y').upper()} STD {eobt}Z",
            f"REG {reg} ({icao_type}) · CI {ofp.get('cost_index', 35)} · {lvl_str} · BLOCK {ofp.get('block_fuel_kg', 0)}KG",
            f"ROUTE: {route_str}",
            f"ALTN: {altn1}" + (f"/{altn2}" if altn2 else "") + (f" · TO-ALTN: {to_altn}" if to_altn else ""),
            f"ZFW {ofp.get('zfw_kg', 0)}KG · TOW {ofp.get('tow_kg', 0)}KG · CG {ofp.get('tow_mac', 0)}% · TRIM {trim_disp}",
            f"AUDIT #{str(ofp.get('audit_hash', '00000000'))[:12]} · VERDICT {ofp.get('decision', 'GO')}",
        ]
    )

    return {
        "icao_fpl": fpl_text,
        "aftn_message": aftn_msg,
        "supplementary_item19": item19,
        "acars_uplink": acars_uplink,
        "items": {
            "item7": flight_no,
            "item8": "IS",
            "item9": f"{icao_type}/{wtc}",
            "item10": f"{item10a}/{item10b}",
            "item13": f"{dep}{eobt}",
            "item15": item15,
            "item16": item16,
            "item18": item18,
            "item19": item19,
        },
    }


def generate_aftn_dla(flight_no: str, dep_icao: str, new_eobt_hhmm: str, dest_icao: str, dof_yymmdd: str) -> str:
    """Generate ICAO Doc 4444 Delay (DLA) ATS message."""
    return f"(DLA-{flight_no.upper()}-{dep_icao.upper()}{new_eobt_hhmm}-{dest_icao.upper()}-DOF/{dof_yymmdd})"


def generate_aftn_cnl(flight_no: str, dep_icao: str, eobt_hhmm: str, dest_icao: str, dof_yymmdd: str) -> str:
    """Generate ICAO Doc 4444 Cancellation (CNL) ATS message."""
    return f"(CNL-{flight_no.upper()}-{dep_icao.upper()}{eobt_hhmm}-{dest_icao.upper()}-DOF/{dof_yymmdd})"


def generate_aftn_chg(flight_no: str, dep_icao: str, eobt_hhmm: str, dest_icao: str, dof_yymmdd: str, changes: Dict[str, str]) -> str:
    """Generate ICAO Doc 4444 Modification (CHG) ATS message (e.g., {'15': 'K0852S1130 ...'})."""
    chg_parts = "".join(f"-{k}/{v}" for k, v in changes.items())
    return f"(CHG-{flight_no.upper()}-{dep_icao.upper()}{eobt_hhmm}-{dest_icao.upper()}-DOF/{dof_yymmdd}{chg_parts})"

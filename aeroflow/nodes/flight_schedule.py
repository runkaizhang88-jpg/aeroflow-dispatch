"""FlightScheduleNode — Defines flight leg, Takeoff Alternate, ALTN1/ALTN2, Redispatch DEST1, ETOPS rule, PBN, and airport provenance."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, parse_iso_utc, utc_now
from aeroflow.data_store import load_airports_with_meta
from aeroflow.engine.types import DispatchNode


def _enrich_airport_record(apt: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a non-mutating copy of an airport record with plateau_class, fir, and caac_bureau metadata preserved."""
    if apt is None:
        return None
    rec = dict(apt)
    if not rec.get("plateau_class"):
        elev_ft = float(rec.get("elev_ft") or 0.0)
        if elev_ft >= 8000.0:
            rec["plateau_class"] = "HIGH_PLATEAU"
        elif elev_ft >= 4921.0:
            rec["plateau_class"] = "GENERAL_PLATEAU"
        else:
            rec["plateau_class"] = "STANDARD"
    if (not rec.get("fir") or not rec.get("caac_bureau")) and rec.get("lat") is not None and rec.get("lon") is not None:
        try:
            from aeroflow.physics.china_airspace import classify_point_fir

            fir_info = classify_point_fir(float(rec["lat"]), float(rec["lon"]))
            if not rec.get("fir"):
                rec["fir"] = fir_info["fir"]
            if not rec.get("caac_bureau"):
                rec["caac_bureau"] = fir_info["caac_bureau"]
        except Exception:
            pass
    return rec


class FlightScheduleNode(DispatchNode):
    NODE_TYPE = "FlightSchedule"
    TITLE = "航班计划"
    SUBTITLE = "Flight Schedule · STD/DOF"
    CATEGORY = "Inputs"
    STANDARD_REF = "ICAO Doc 9976 / CCAR-121.617 / 121.621 / 121.631"
    DESCRIPTION = "定义航班号、计划起飞时刻（STD/DOF）、起降机场、起飞备降场（T/O ALTN）、主/第二目的地备降场（ALTN1/ALTN2）、二次放行初始目的地（DEST1）、ETOPS 时限与 PBN 导航规范。"
    SPEC_NOTES = [
        "支持显式 STD/EOBT 时间锚点（预签派时所有 TAF ETA±1h 与 NOTAM 时窗均以 STD+EET 为基准，而非点击计算时刻）。",
        "支持 CCAR-121.617 起飞备降场、CCAR-121.631 二次放行（Redispatch）及真实 Part P 扩编机组休息设施校验（禁止无设施静默升级）。",
    ]
    INPUTS = []
    OUTPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"}]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        return {"airports_version": context.get("dataset_versions", {}).get("airports", "")}

    def get_params(self) -> List[Dict[str, Any]]:
        airports, _ = load_airports_with_meta()
        opts = [{"value": k, "label": f"{k} · {v.get('city') or v.get('name') or k}"} for k, v in airports.items()]
        opt_none = [{"value": "NONE", "label": "NONE · 未指定"}] + opts
        return [
            {"name": "flight_no", "label": "航班号 (Callsign)", "type": "string", "default": "AFL102"},
            {"name": "std_utc", "label": "计划起飞时刻 STD/EOBT (ISO UTC, 留空=参考时刻)", "type": "string", "default": ""},
            {"name": "dep_icao", "label": "起飞机场 (DEP)", "type": "select", "default": "ZBAA", "options": opts},
            {"name": "dest_icao", "label": "目的地机场 (DEST)", "type": "select", "default": "ZSSS", "options": opts},
            {"name": "altn_icao", "label": "主备降机场 (ALTN 1)", "type": "select", "default": "ZSHC", "options": opts},
            {"name": "altn2_icao", "label": "第二备降机场 (ALTN 2)", "type": "select", "default": "NONE", "options": opt_none},
            {"name": "takeoff_altn_icao", "label": "起飞备降机场 (T/O ALTN)", "type": "select", "default": "NONE", "options": opt_none},
            {"name": "redispatch_dest_icao", "label": "二次放行初始场 (DEST 1, 可选)", "type": "select", "default": "NONE", "options": opt_none},
            {"name": "cruise_fl", "label": "计划巡航高度层", "type": "number", "default": 350, "min": 150, "max": 430, "step": 10, "unit": "FL"},
            {"name": "cost_index", "label": "成本指数 (CI)", "type": "number", "default": 35, "min": 0, "max": 500, "step": 5, "unit": "CI"},
            {
                "name": "pbn_spec",
                "label": "航路 PBN 导航规范",
                "type": "select",
                "default": "RNAV1",
                "options": [
                    {"value": "RNAV5", "label": "RNAV 5 (基础区域导航)"},
                    {"value": "RNAV1", "label": "RNAV 1 (终端区/干线)"},
                    {"value": "RNP1", "label": "RNP 1 (高密度终端/高原)"},
                    {"value": "RNP4", "label": "RNP 4 (洋区/远程)"},
                    {"value": "RNP_AR", "label": "RNP AR (高高原特殊批准进近)"},
                ],
            },
            {
                "name": "etops_rule_min",
                "label": "ETOPS 延程运行规则",
                "type": "select",
                "default": "0",
                "options": [
                    {"value": "0", "label": "NON-ETOPS (≤60m)"},
                    {"value": "120", "label": "ETOPS-120"},
                    {"value": "180", "label": "ETOPS-180"},
                ],
            },
            {"name": "isa_dev_c", "label": "默认 ISA 温差（无高空网格时）", "type": "number", "default": 0, "min": -20, "max": 25, "step": 1, "unit": "°C"},
            {"name": "wind_comp_kt", "label": "默认航路风（无高空网格时）", "type": "number", "default": -15, "min": -120, "max": 120, "step": 5, "unit": "kt"},
            {"name": "route_factor", "label": "航路非直线系数", "type": "number", "default": 1.07, "min": 1.0, "max": 1.35, "step": 0.01, "unit": "x"},
            {"name": "crew_fdp_planned_hr", "label": "机组计划执勤期 FDP (CCAR-121 Part P)", "type": "number", "default": 6.0, "min": 1.0, "max": 24.0, "step": 0.5, "unit": "hr"},
            {"name": "crew_fdp_limit_hr", "label": "机组最大允许执勤期限值", "type": "number", "default": 14.0, "min": 8.0, "max": 20.0, "step": 0.5, "unit": "hr"},
            {"name": "crew_rest_hr", "label": "航前连续休息时长 (≥10h)", "type": "number", "default": 12.0, "min": 0.0, "max": 48.0, "step": 1.0, "unit": "hr"},
            {
                "name": "crew_size",
                "label": "驾驶舱飞行机组人数 (扩编机组)",
                "type": "select",
                "default": 2,
                "options": [
                    {"value": 2, "label": "2人制标准机组 (FTL ≤ 9h)"},
                    {"value": 3, "label": "3人制扩编机组 (须配机上休息设施)"},
                    {"value": 4, "label": "4人制双套机组 (须配机上休息设施)"},
                ],
            },
            {
                "name": "rest_facility_class",
                "label": "机上机组休息设施等级",
                "type": "select",
                "default": "NONE",
                "options": [
                    {"value": "NONE", "label": "无独立休息设施 (不可扩编延长)"},
                    {"value": "CLASS_1", "label": "1级独立卧铺 (Class 1 Bunk)"},
                    {"value": "CLASS_2", "label": "2级平躺座椅 (Class 2 Seat)"},
                    {"value": "CLASS_3", "label": "3级可调座椅 (Class 3 Seat)"},
                ],
            },
            {"name": "pic_high_alt_qualified", "label": "机长具备高高原机场运行资质 (≥8000ft)", "type": "boolean", "default": False},
            {"name": "pic_rnp_ar_qualified", "label": "机长具备 RNP AR 特殊批准资质", "type": "boolean", "default": False},
        ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        airports, apt_meta = load_airports_with_meta()
        dep_code = str(params["dep_icao"]).strip().upper()
        dest_code = str(params["dest_icao"]).strip().upper()
        altn_code = str(params["altn_icao"]).strip().upper()
        altn2_code = str(params.get("altn2_icao") or "NONE").strip().upper()
        to_altn_code = str(params.get("takeoff_altn_icao") or "NONE").strip().upper()
        redisp_code = str(params.get("redispatch_dest_icao") or "NONE").strip().upper()

        for role_lbl, code in (("DEP", dep_code), ("DEST", dest_code), ("ALTN", altn_code)):
            if code not in airports:
                raise ValueError(f"Unknown {role_lbl} airport ICAO code: {code!r}")

        if dep_code == dest_code:
            raise ValueError("Departure and destination aerodromes must differ.")
        if dest_code == altn_code:
            raise ValueError("Destination and primary alternate aerodromes must differ.")
        if altn2_code != "NONE" and altn2_code in (dest_code, altn_code):
            raise ValueError("Second alternate (ALTN 2) must differ from DEST and ALTN 1.")
        if to_altn_code != "NONE" and to_altn_code == dep_code:
            raise ValueError("Takeoff alternate (T/O ALTN) must differ from DEP.")

        fl = int(params["cruise_fl"])
        ci = int(params["cost_index"])
        isa_dev = float(params["isa_dev_c"])
        wind_kt = float(params["wind_comp_kt"])
        route_factor = float(params["route_factor"])
        pbn_spec = str(params.get("pbn_spec") or "RNAV1").upper()
        etops_rule = int(params.get("etops_rule_min") or 0)

        # v9.0 P0-13: Explicit STD/EOBT & DOF time anchor (falls back to reference_utc when omitted)
        raw_std = str(params.get("std_utc") or "").strip()
        ref_utc = str((context or {}).get("reference_utc") or iso_utc(utc_now()))
        std_dt = parse_iso_utc(raw_std) if raw_std else None
        if raw_std and std_dt is None:
            raise ValueError(f"Invalid std_utc ISO-8601 timestamp: {raw_std!r}")
        std_utc = iso_utc(std_dt) if std_dt is not None else ref_utc
        dof_utc = std_utc[:10]

        dep_apt = _enrich_airport_record(airports[dep_code])
        dest_apt = _enrich_airport_record(airports[dest_code])
        altn_apt = _enrich_airport_record(airports[altn_code])
        altn2 = _enrich_airport_record(airports[altn2_code]) if altn2_code != "NONE" and altn2_code in airports else None
        to_altn = _enrich_airport_record(airports[to_altn_code]) if to_altn_code != "NONE" and to_altn_code in airports else None
        redisp_dest = _enrich_airport_record(airports[redisp_code]) if redisp_code != "NONE" and redisp_code in airports else None

        raw_user = (context or {}).get("raw_user_params") or {}
        explicit_crew_keys = (
            "crew_fdp_planned_hr",
            "crew_fdp_limit_hr",
            "crew_rest_hr",
            "pic_high_alt_qualified",
            "pic_rnp_ar_qualified",
            "crew_augmented",
            "crew_size",
            "crew_members",
            "rest_facility_class",
        )
        has_explicit_crew = any(raw_user.get(k) is not None for k in explicit_crew_keys)
        crew_size = int(raw_user.get("crew_size") or params.get("crew_size") or (4 if raw_user.get("crew_augmented") else 2))
        # v9.0 Regulatory Fix: NEVER silently fabricate CLASS_1/CLASS_2 onboard rest facilities!
        # Augmented crew FDP/FTL extensions require an actual approved rest facility per CCAR-121-R7 Table P-3.
        rest_fac = str(raw_user.get("rest_facility_class") or params.get("rest_facility_class") or "NONE").upper()
        fdp_limit_override = float(raw_user["crew_fdp_limit_hr"]) if raw_user.get("crew_fdp_limit_hr") is not None else None
        fdp_planned_override = float(raw_user["crew_fdp_planned_hr"]) if raw_user.get("crew_fdp_planned_hr") is not None else None
        crew = {
            "explicit": has_explicit_crew,
            "fdp_planned_hr": fdp_planned_override,
            "fdp_limit_hr": fdp_limit_override,
            "rest_hr": float(raw_user.get("crew_rest_hr") if raw_user.get("crew_rest_hr") is not None else params.get("crew_rest_hr", 12.0)),
            "prior_rest_hr": float(raw_user.get("crew_rest_hr") if raw_user.get("crew_rest_hr") is not None else params.get("crew_rest_hr", 12.0)),
            "augmented_pilots": crew_size,
            "rest_facility_class": rest_fac,
            "pic_high_alt_qualified": bool(raw_user.get("pic_high_alt_qualified", params.get("pic_high_alt_qualified", False))),
            "pic_rnp_ar_qualified": bool(raw_user.get("pic_rnp_ar_qualified", params.get("pic_rnp_ar_qualified", False))),
        }

        task = {
            "flight_no": str(params["flight_no"]).strip().upper() or "AFL000",
            "std_utc": std_utc,
            "dof_utc": dof_utc,
            "dep": dep_apt,
            "dest": dest_apt,
            "altn": altn_apt,
            "altn2": altn2,
            "takeoff_altn": to_altn,
            "redispatch_dest1": redisp_dest,
            "cruise_fl": fl,
            "cruise_alt_ft": fl * 100,
            "cost_index": ci,
            "pbn_spec": pbn_spec,
            "etops_rule_min": etops_rule,
            "isa_dev_c": isa_dev,
            "wind_comp_kt": wind_kt,
            "route_factor": route_factor,
            "crew": crew,
            "crew_members": raw_user.get("crew_members"),
            "airport_dataset_version": apt_meta.get("dataset_version", "LOCAL"),
        }

        prov = build_provenance(
            provider=str(apt_meta.get("provider", "ourairports.com")),
            mode=str(apt_meta.get("mode", "SYNCED_PUBLIC_DATASET")),
            status="OK",
            fetched_at_utc=apt_meta.get("synced_at_utc"),
            dataset_version=str(apt_meta.get("dataset_version", "UNKNOWN")),
            content_sha256=str(apt_meta.get("content_sha256", "")),
            detail=f"Aerodrome geometry ({len(airports)} stations)",
        )

        altn_txt = f"{altn_code}/{altn2_code}" if altn2 else altn_code
        return {
            "flight_task": task,
            "_provenance": prov,
            "_kpi": [
                {"k": "LEG", "v": f"{dep_code}-{dest_code}"},
                {"k": "ALTN", "v": altn_txt},
                {"k": "FL / CI", "v": f"FL{fl} / {ci}"},
                {"k": "PBN", "v": f"{pbn_spec}" + (f" · E{etops_rule}" if etops_rule else "")},
            ],
            "_summary": f"{task['flight_no']} · {dep_code}->{dest_code} (ALTN {altn_txt}) · FL{fl} · {pbn_spec}",
        }

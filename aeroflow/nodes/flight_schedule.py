"""FlightScheduleNode — Defines flight leg, primary & secondary alternates, FL, Cost Index, and airport provenance."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance
from aeroflow.data_store import load_airports_with_meta
from aeroflow.engine.types import DispatchNode


class FlightScheduleNode(DispatchNode):
    NODE_TYPE = "FlightSchedule"
    TITLE = "航班计划"
    SUBTITLE = "Flight Schedule"
    CATEGORY = "Inputs"
    STANDARD_REF = "ICAO Doc 9976 / CCAR-121.621"
    DESCRIPTION = "定义起降机场、主/第二备降机场（支持双备降运行）、巡航高度层、成本指数（Cost Index）及航路基准参数，自动注入公开机场跑道库版本审计。"
    SPEC_NOTES = [
        "机场与跑道坐标、标高及磁航向直接来自同步后的 OurAirports 公开数据库，版本哈希自动纳入 DAG 缓存签名。",
        "支持指定第二备降机场（ALTN 2）；当目的地气象低于着陆标准或触发双备降规则时，下游门禁强制校验双备降完整性。",
    ]
    INPUTS = []
    OUTPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"}]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        return {"airports_version": context.get("dataset_versions", {}).get("airports", "")}

    def get_params(self) -> List[Dict[str, Any]]:
        airports, _ = load_airports_with_meta()
        opts = [{"value": k, "label": f"{k} · {v['city']}"} for k, v in airports.items()]
        altn2_opts = [{"value": "NONE", "label": "NONE · 不指定第二备降场"}] + opts
        return [
            {"name": "flight_no", "label": "航班号 (Callsign)", "type": "string", "default": "AFL102"},
            {"name": "dep_icao", "label": "起飞机场 (DEP)", "type": "select", "default": "ZBAA", "options": opts},
            {"name": "dest_icao", "label": "目的地机场 (DEST)", "type": "select", "default": "ZSSS", "options": opts},
            {"name": "altn_icao", "label": "主备降机场 (ALTN 1)", "type": "select", "default": "ZSHC", "options": opts},
            {"name": "altn2_icao", "label": "第二备降机场 (ALTN 2)", "type": "select", "default": "NONE", "options": altn2_opts},
            {"name": "cruise_fl", "label": "计划巡航高度层", "type": "number", "default": 350, "min": 150, "max": 410, "step": 10, "unit": "FL"},
            {"name": "cost_index", "label": "成本指数 (CI)", "type": "number", "default": 35, "min": 0, "max": 100, "step": 5, "unit": "CI"},
            {"name": "isa_dev_c", "label": "默认 ISA 温差（无高空网格时）", "type": "number", "default": 0, "min": -20, "max": 25, "step": 1, "unit": "°C"},
            {"name": "wind_comp_kt", "label": "默认航路风（无高空网格时）", "type": "number", "default": -15, "min": -120, "max": 120, "step": 5, "unit": "kt"},
            {"name": "route_factor", "label": "航路非直线系数", "type": "number", "default": 1.07, "min": 1.0, "max": 1.35, "step": 0.01, "unit": "x"},
        ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        airports, apt_meta = load_airports_with_meta()
        dep_code = str(params["dep_icao"]).upper()
        dest_code = str(params["dest_icao"]).upper()
        altn_code = str(params["altn_icao"]).upper()
        altn2_code = str(params.get("altn2_icao") or "NONE").upper()

        if dep_code == dest_code:
            raise ValueError("Departure and destination aerodromes must differ.")
        if dest_code == altn_code:
            raise ValueError("Destination and primary alternate aerodromes must differ.")
        if altn2_code != "NONE" and altn2_code in (dest_code, altn_code):
            raise ValueError("Second alternate (ALTN 2) must differ from DEST and ALTN 1.")

        fl = int(params["cruise_fl"])
        ci = int(params["cost_index"])
        isa_dev = float(params["isa_dev_c"])
        wind_kt = float(params["wind_comp_kt"])
        route_factor = float(params["route_factor"])

        altn2 = airports[altn2_code] if altn2_code != "NONE" and altn2_code in airports else None

        task = {
            "flight_no": str(params["flight_no"]).strip().upper() or "AFL000",
            "dep": airports[dep_code],
            "dest": airports[dest_code],
            "altn": airports[altn_code],
            "altn2": altn2,
            "cruise_fl": fl,
            "cruise_alt_ft": fl * 100,
            "cost_index": ci,
            "isa_dev_c": isa_dev,
            "wind_comp_kt": wind_kt,
            "route_factor": route_factor,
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
                {"k": "DB VER", "v": str(apt_meta.get("dataset_version", "LOCAL"))[-8:]},
            ],
            "_summary": f"{task['flight_no']} · {dep_code}->{dest_code} (ALTN {altn_txt}) · FL{fl} · CI {ci}",
        }

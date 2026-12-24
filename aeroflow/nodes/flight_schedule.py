"""FlightScheduleNode — Defines flight leg, cruise altitude, Cost Index, and atmospheric inputs."""

from __future__ import annotations

from typing import Any, Dict, List

from aeroflow.data_store import load_airports
from aeroflow.engine.types import DispatchNode


class FlightScheduleNode(DispatchNode):
    NODE_TYPE = "FlightSchedule"
    TITLE = "航班计划"
    SUBTITLE = "Flight Schedule"
    CATEGORY = "Inputs"
    STANDARD_REF = "ICAO Doc 9976 / Flight Planning"
    DESCRIPTION = "定义航段起降与备降机场、计划巡航高度层、成本指数（Cost Index）、ISA 温差及航路平均风分量。"
    SPEC_NOTES = [
        "Cost Index (CI 0–100) 决定巡航马赫数与燃油流量的经济性权衡。",
        "ISA Deviation (ΔISA) 用于解算巡航层静温 OAT 与当地音速，从而换算精确真空速 TAS。",
        "航路平均风：正值为顺风（Tailwind），负值为顶风（Headwind）。",
    ]
    INPUTS = []
    OUTPUTS = [{"name": "flight_task", "type": "FLIGHT_TASK", "label": "航班计划"}]

    def get_params(self) -> List[Dict[str, Any]]:
        airports = load_airports()
        opts = [{"value": k, "label": f"{k} · {v['city']}"} for k, v in airports.items()]
        return [
            {"name": "flight_no", "label": "航班号 (Callsign)", "type": "string", "default": "AFL102"},
            {"name": "dep_icao", "label": "起飞机场 (DEP)", "type": "select", "default": "ZBAA", "options": opts},
            {"name": "dest_icao", "label": "目的地机场 (DEST)", "type": "select", "default": "ZSSS", "options": opts},
            {"name": "altn_icao", "label": "计划备降场 (ALTN)", "type": "select", "default": "ZSHC", "options": opts},
            {"name": "cruise_fl", "label": "计划巡航高度层", "type": "number", "default": 350, "min": 150, "max": 410, "step": 10, "unit": "FL"},
            {"name": "cost_index", "label": "成本指数 (CI)", "type": "number", "default": 35, "min": 0, "max": 100, "step": 5, "unit": "CI"},
            {"name": "isa_dev_c", "label": "高空 ISA 温差", "type": "number", "default": 0, "min": -20, "max": 25, "step": 1, "unit": "°C"},
            {"name": "wind_comp_kt", "label": "航路平均风 (+顺/-顶)", "type": "number", "default": -15, "min": -120, "max": 120, "step": 5, "unit": "kt"},
            {"name": "route_factor", "label": "航路非直线系数", "type": "number", "default": 1.07, "min": 1.0, "max": 1.35, "step": 0.01, "unit": "x"},
        ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        airports = load_airports()
        dep_code = str(params["dep_icao"]).upper()
        dest_code = str(params["dest_icao"]).upper()
        altn_code = str(params["altn_icao"]).upper()
        if dep_code == dest_code:
            raise ValueError("Departure and destination aerodromes must differ.")
        if dest_code == altn_code:
            raise ValueError("Destination and alternate aerodromes must differ.")

        fl = int(params["cruise_fl"])
        ci = int(params["cost_index"])
        isa_dev = float(params["isa_dev_c"])
        wind_kt = float(params["wind_comp_kt"])
        route_factor = float(params["route_factor"])

        task = {
            "flight_no": str(params["flight_no"]).strip().upper() or "AFL000",
            "dep": airports[dep_code],
            "dest": airports[dest_code],
            "altn": airports[altn_code],
            "cruise_fl": fl,
            "cruise_alt_ft": fl * 100,
            "cost_index": ci,
            "isa_dev_c": isa_dev,
            "wind_comp_kt": wind_kt,
            "route_factor": route_factor,
        }
        return {
            "flight_task": task,
            "_kpi": [
                {"k": "LEG", "v": f"{dep_code}-{dest_code}"},
                {"k": "ALTN", "v": altn_code},
                {"k": "FL / CI", "v": f"FL{fl} / {ci}"},
                {"k": "WIND", "v": f"{wind_kt:+.0f} kt"},
            ],
            "_summary": f"{task['flight_no']} · {dep_code} -> {dest_code} (ALTN {altn_code}) · FL{fl} · CI {ci}",
        }

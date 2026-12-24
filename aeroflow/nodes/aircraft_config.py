"""AircraftConfigNode — Loads certified airframe performance, wind, and W&B envelopes."""

from __future__ import annotations

import copy
from typing import Any, Dict, List

from aeroflow.data_store import list_aircraft_codes, load_aircraft
from aeroflow.engine.types import DispatchNode


class AircraftConfigNode(DispatchNode):
    NODE_TYPE = "AircraftConfig"
    TITLE = "航空器构型"
    SUBTITLE = "Airframe Baseline"
    CATEGORY = "Inputs"
    STANDARD_REF = "FCOM / AFM Performance & W&B Envelope"
    DESCRIPTION = "加载认证机型基础数据（结构限重、马赫巡航性能、侧风限值与重心包线），输出不可变构型对象供下游偏离节点叠加修正。"
    SPEC_NOTES = [
        "基础限重：OEW / MZFW / MTOW / MLW 与最大燃油容积均从 data/aircraft/*.json 读取。",
        "有效运行包线（effective）在下游经过 MEL 修正链后逐级收敛取严。",
    ]
    INPUTS = []
    OUTPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"}]

    def get_params(self) -> List[Dict[str, Any]]:
        opts = [{"value": c, "label": c} for c in list_aircraft_codes()]
        return [
            {"name": "aircraft_code", "label": "机型 (Type)", "type": "select", "default": "B737-800", "options": opts},
            {"name": "registration", "label": "注册号 (Reg)", "type": "string", "default": "B-2091"},
            {"name": "oew_adjust_kg", "label": "空机重量修正 (ΔOEW)", "type": "number", "default": 0, "min": -2000, "max": 2000, "step": 50, "unit": "kg"},
        ]

    def execute(self, inputs: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
        code = str(params["aircraft_code"])
        ac = copy.deepcopy(load_aircraft(code))
        reg = str(params.get("registration") or "B-0000").strip().upper()
        oew_adj = float(params.get("oew_adjust_kg") or 0)

        ac["registration"] = reg
        ac["limits"]["oew_kg"] = round(ac["limits"]["oew_kg"] + oew_adj, 1)
        lim = ac["limits"]

        ac["effective"] = {
            "mtow_kg": float(lim["mtow_kg"]),
            "mlw_kg": float(lim["mlw_kg"]),
            "mzfw_kg": float(lim["mzfw_kg"]),
            "max_cruise_fl": int(lim["max_cruise_fl"]),
            "min_runway_m": int(lim["min_runway_m"]),
            "max_crosswind_dry_kt": float(lim["max_crosswind_dry_kt"]),
            "max_crosswind_wet_kt": float(lim["max_crosswind_wet_kt"]),
            "max_tailwind_kt": float(lim["max_tailwind_kt"]),
            "cruise_burn_multiplier": 1.0,
            "taxi_fuel_add_kg": 0.0,
            "forbid_wet_runway": False,
            "forbid_icing": False,
            "forbid_thunderstorm": False,
        }
        ac["active_mels"] = []

        return {
            "aircraft": ac,
            "_kpi": [
                {"k": "TYPE", "v": code},
                {"k": "REG", "v": reg},
                {"k": "MTOW", "v": f"{int(lim['mtow_kg'])} kg"},
                {"k": "OEW", "v": f"{int(lim['oew_kg'])} kg"},
            ],
            "_summary": f"{code} ({reg}) · MTOW {int(lim['mtow_kg'])} kg · FULL AIRWORTHY",
        }

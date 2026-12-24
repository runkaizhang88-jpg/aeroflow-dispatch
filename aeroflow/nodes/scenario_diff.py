"""ScenarioDiffNode — Quantitative What-If branch comparator for dispatch trade-off analysis."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.engine.types import DispatchNode


class ScenarioDiffNode(DispatchNode):
    NODE_TYPE = "ScenarioDiff"
    TITLE = "多方案量化对比"
    SUBTITLE = "What-If Branch Diff"
    CATEGORY = "Release & Analysis"
    STANDARD_REF = "Dispatch Economic & Safety Trade-off"
    DESCRIPTION = "接收两条并行推演支路输出的放行文件，定量对比航程燃油、机载总油、空中时间、业载余量与预估燃油成本差异。"
    SPEC_NOTES = [
        "合规优先：若仅一条支路满足 GO/CAUTION，直接推荐合规支路。",
        "经济性权衡：两支路均合规时，结合航油单价输出精确燃料成本差（ΔCost）。",
    ]
    WIDGET = "scenario_diff"

    INPUTS = [
        {"name": "plan_a", "type": "OFP_RELEASE", "label": "基准方案 A"},
        {"name": "plan_b", "type": "OFP_RELEASE", "label": "对比方案 B"},
    ]
    OUTPUTS = [{"name": "diff_report", "type": "DIFF_REPORT", "label": "对比报告"}]
    PARAMS = [
        {"name": "label_a", "label": "方案 A 标签", "type": "string", "default": "Plan A (Optimal)"},
        {"name": "label_b", "label": "方案 B 标签", "type": "string", "default": "Plan B (Degraded)"},
        {"name": "fuel_price_per_kg", "label": "航油单价", "type": "number", "default": 6.5, "min": 2.0, "max": 20.0, "step": 0.5, "unit": "CNY/kg"},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        a = inputs["plan_a"]
        b = inputs["plan_b"]
        label_a = str(params.get("label_a") or "Plan A")
        label_b = str(params.get("label_b") or "Plan B")
        price = float(params.get("fuel_price_per_kg") or 6.5)

        d_trip = b["trip_fuel_kg"] - a["trip_fuel_kg"]
        d_block = b["block_fuel_kg"] - a["block_fuel_kg"]
        d_eet = b["eet_min"] - a["eet_min"]
        d_underload = b["underload_kg"] - a["underload_kg"]
        d_cost = round(d_trip * price)

        a_ok = a["decision"] != "NO-GO"
        b_ok = b["decision"] != "NO-GO"
        if a_ok and not b_ok:
            rec = f"Recommend {label_a}: {label_b} rejected by release gate (NO-GO)."
        elif b_ok and not a_ok:
            rec = f"Recommend {label_b}: {label_a} rejected by release gate (NO-GO)."
        elif not a_ok and not b_ok:
            rec = "Both scenarios rejected (NO-GO). Revise altitude, payload, or alternates."
        elif d_trip > 0:
            rec = f"Recommend {label_a}: saves {abs(d_trip)} kg trip fuel (~{abs(d_cost)} CNY)."
        elif d_trip < 0:
            rec = f"Recommend {label_b}: saves {abs(d_trip)} kg trip fuel (~{abs(d_cost)} CNY)."
        else:
            rec = "Equivalent fuel burn and compliance."

        report = {
            "label_a": label_a,
            "label_b": label_b,
            "plan_a": a,
            "plan_b": b,
            "deltas": {
                "trip_fuel_kg": d_trip,
                "block_fuel_kg": d_block,
                "eet_min": d_eet,
                "underload_kg": d_underload,
                "trip_cost": d_cost,
            },
            "recommendation": rec,
        }

        return {
            "diff_report": report,
            "_kpi": [
                {"k": "ΔTRIP", "v": f"{d_trip:+d} kg"},
                {"k": "ΔBLOCK", "v": f"{d_block:+d} kg"},
                {"k": "ΔEET", "v": f"{d_eet:+d} min"},
                {"k": "ΔCOST", "v": f"{d_cost:+d} CNY"},
            ],
            "_ui": report,
            "_summary": f"ΔTRIP {d_trip:+d}kg · ΔBLOCK {d_block:+d}kg · ΔEET {d_eet:+d}m",
        }

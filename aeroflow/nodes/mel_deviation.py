"""MELDeviationNode — Stackable MEL/CDL modifier with calendar A/B/C/D deadline checks, mutual conflict detection, and (O)/(M) procedures."""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import parse_iso_utc, utc_now
from aeroflow.data_store import load_mel_catalog
from aeroflow.engine.types import DispatchNode


class MELDeviationNode(DispatchNode):
    NODE_TYPE = "MELDeviation"
    TITLE = "MEL / CDL 构型偏离"
    SUBTITLE = "MEL/CDL · Deadlines · Conflicts"
    CATEGORY = "Modifiers"
    STANDARD_REF = "CCAR-121.628 / MMEL / CDL"
    DESCRIPTION = "可串联叠挂的保留故障（MEL）与构型缺损（CDL）修正模块，自动校验 A/B/C/D 类日历修复期限、多条 MEL 互斥冲突，并生成机组 (O) / 机务 (M) 执行程序核验单。"
    SPEC_NOTES = [
        "支持 MEL 与 CDL 串联叠加：限重累加、限高取低、耗油系数相乘，并检测互斥项（如单组件失效 + APU 失效冲突）。",
        "依据保留起始 UTC 与类目期限（CAT C = 10天等）自动判定保留故障是否超期，超期将直接阻断放行。",
    ]
    WIDGET = "mel_status"
    IS_MODIFIER = True
    TIME_SENSITIVE = True

    INPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"}]
    OUTPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "修正后构型"}]

    def get_params(self) -> List[Dict[str, Any]]:
        catalog = load_mel_catalog()
        options = [{"value": k, "label": f"{k} · {v['title']}"} for k, v in catalog.items()]
        return [
            {"name": "mel_id", "label": "保留故障 / CDL 项", "type": "select", "default": "MEL-21-51-01", "options": options},
            {"name": "enabled", "label": "启用此偏离修正", "type": "boolean", "default": True},
            {"name": "deferred_utc", "label": "保留起始时间 (可选 ISO UTC)", "type": "string", "default": ""},
            {"name": "om_verified", "label": "(O)/(M) 放行程序已完成", "type": "boolean", "default": False},
        ]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "mel_version": context.get("dataset_versions", {}).get("mel", ""),
            "clock_bucket": context.get("clock_bucket", "") if params.get("deferred_utc") else "STATIC",
        }

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ac = copy.deepcopy(inputs["aircraft"])
        catalog = load_mel_catalog()
        mel_id = str(params.get("mel_id", "NONE")).strip().upper()
        enabled = bool(params.get("enabled", True))
        deferred_str = str(params.get("deferred_utc") or "").strip()
        om_verified = bool(params.get("om_verified", False))

        if not enabled or mel_id == "NONE":
            item_none = catalog.get(mel_id, catalog["NONE"])
            return {
                "aircraft": ac,
                "_kpi": [{"k": "STATUS", "v": "BYPASSED"}, {"k": "ITEM", "v": mel_id}],
                "_ui": {"active": False, "mel_id": mel_id, "title": item_none["title"], "tags": ["BYPASSED"]},
                "_summary": f"BYPASS · {mel_id}",
            }

        from aeroflow.rules.mel_engine import apply_mel_item

        ref_dt = (context or {}).get("reference_utc_dt") or utc_now()
        applied = apply_mel_item(
            ac,
            mel_id=mel_id,
            catalog=catalog,
            ref_dt=ref_dt,
            deferred_utc=deferred_str,
            om_verified=om_verified,
            source="MEL_NODE",
        )
        item = applied["item"]
        tags = applied["tags"]
        is_expired = applied["is_expired"]
        is_unknown = applied.get("is_unknown", False)
        conflicts_here = applied["conflicts"]

        status_lbl = (
            "UNKNOWN" if is_unknown else ("EXPIRED" if is_expired else ("CONFLICT" if conflicts_here else item["category"]))
        )
        return {
            "aircraft": ac,
            "_kpi": [
                {"k": "ACTIVE", "v": mel_id},
                {"k": "STATUS", "v": status_lbl},
            ],
            "_ui": {"active": True, "mel_id": mel_id, "title": item["title"], "tags": tags},
            "_summary": f"ACTIVE {mel_id} · {' | '.join(tags)}",
        }

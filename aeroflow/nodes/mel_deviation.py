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
            {"name": "om_verified", "label": "(O)/(M) 放行程序已完成", "type": "boolean", "default": True},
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
        mel_id = str(params.get("mel_id", "NONE"))
        enabled = bool(params.get("enabled", True))
        deferred_str = str(params.get("deferred_utc") or "").strip()
        om_verified = bool(params.get("om_verified", True))

        item = catalog.get(mel_id, catalog["NONE"])
        if not enabled or mel_id == "NONE":
            return {
                "aircraft": ac,
                "_kpi": [{"k": "STATUS", "v": "BYPASSED"}, {"k": "ITEM", "v": mel_id}],
                "_ui": {"active": False, "mel_id": mel_id, "title": item["title"], "tags": ["BYPASSED"]},
                "_summary": f"BYPASS · {mel_id}",
            }

        ref_dt = (context or {}).get("reference_utc_dt") or utc_now()
        cat_days = int(item.get("cat_days", 0))
        is_expired = False
        due_utc_str: Optional[str] = None
        if deferred_str and cat_days > 0:
            def_dt = parse_iso_utc(deferred_str)
            if def_dt is not None:
                due_dt = def_dt + timedelta(days=cat_days)
                due_utc_str = due_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                if ref_dt > due_dt:
                    is_expired = True

        # Check mutual exclusion conflicts against already stacked active MELs
        existing_ids = {m["id"] for m in ac.get("active_mels", [])}
        conflicts_here: List[str] = []
        for cid in item.get("conflicts_with", []):
            if cid in existing_ids:
                conflicts_here.append(f"{mel_id} × {cid}")
        for m in ac.get("active_mels", []):
            if mel_id in m.get("conflicts_with", []):
                pair = f"{m['id']} × {mel_id}"
                if pair not in conflicts_here:
                    conflicts_here.append(pair)

        eff = ac["effective"]
        p = item.get("penalties", {})
        tags: List[str] = []

        if item.get("kind") == "CDL":
            tags.append("CDL")
        if is_expired:
            ac.setdefault("expired_mels", []).append({"id": mel_id, "due_utc": due_utc_str})
            tags.append("EXPIRED!")
        if conflicts_here:
            ac.setdefault("mel_conflicts", []).extend(conflicts_here)
            tags.append("CONFLICT!")
        if not om_verified and item.get("procedures"):
            ac.setdefault("unverified_om_mels", []).append(mel_id)
            tags.append("O/M UNVERIFIED")

        if "max_cruise_fl" in p:
            eff["max_cruise_fl"] = min(eff["max_cruise_fl"], int(p["max_cruise_fl"]))
            tags.append(f"MAX FL{eff['max_cruise_fl']}")
        if "burn_multiplier" in p:
            eff["cruise_burn_multiplier"] = round(eff["cruise_burn_multiplier"] * float(p["burn_multiplier"]), 4)
            tags.append(f"BURN x{p['burn_multiplier']}")
        if "mtow_penalty_kg" in p:
            eff["mtow_kg"] = max(eff["mzfw_kg"], eff["mtow_kg"] - int(p["mtow_penalty_kg"]))
            tags.append(f"MTOW -{p['mtow_penalty_kg']}kg")
        if "mlw_penalty_kg" in p:
            eff["mlw_kg"] = max(eff["mzfw_kg"], eff["mlw_kg"] - int(p["mlw_penalty_kg"]))
            tags.append(f"MLW -{p['mlw_penalty_kg']}kg")
        if "min_runway_m" in p:
            eff["min_runway_m"] = max(eff["min_runway_m"], int(p["min_runway_m"]))
            tags.append(f"RWY>={p['min_runway_m']}m")
        if "field_length_factor" in p:
            eff["field_length_factor"] = round(eff.get("field_length_factor", 1.0) * float(p["field_length_factor"]), 3)
            tags.append(f"FLD x{p['field_length_factor']}")
        if "taxi_fuel_add_kg" in p:
            eff["taxi_fuel_add_kg"] += float(p["taxi_fuel_add_kg"])
            tags.append(f"TAXI +{p['taxi_fuel_add_kg']}kg")
        if p.get("forbid_wet_runway"):
            eff["forbid_wet_runway"] = True
            tags.append("DRY RWY ONLY")
        if p.get("forbid_thunderstorm"):
            eff["forbid_thunderstorm"] = True
            tags.append("NO TS")
        if p.get("forbid_etops"):
            eff["forbid_etops"] = True
            tags.append("NO ETOPS")
        if p.get("rvsm_revoked"):
            eff["rvsm_capable"] = False
            tags.append("NON-RVSM")
        if p.get("pbn_revoked"):
            revoked = set(p["pbn_revoked"])
            eff["pbn_specs"] = [s for s in eff.get("pbn_specs", []) if s not in revoked]
            tags.append(f"NO {'/'.join(p['pbn_revoked'])}")

        ac["active_mels"].append(
            {
                "id": item["id"],
                "kind": item.get("kind", "MEL"),
                "title": item["title"],
                "category": item["category"],
                "due_utc": due_utc_str,
                "is_expired": is_expired,
                "om_verified": om_verified,
                "conflicts_with": item.get("conflicts_with", []),
                "procedures": item.get("procedures", []),
                "tags": tags,
            }
        )
        for proc in item.get("procedures", []):
            ac.setdefault("mel_procedures", []).append(f"[{mel_id}] {proc}")
        if p.get("operational_note"):
            ac["notes"].append(f"[{mel_id}] {p['operational_note']}")

        return {
            "aircraft": ac,
            "_kpi": [
                {"k": "ACTIVE", "v": mel_id},
                {"k": "STATUS", "v": "EXPIRED" if is_expired else ("CONFLICT" if conflicts_here else item["category"])},
            ],
            "_ui": {"active": True, "mel_id": mel_id, "title": item["title"], "tags": tags},
            "_summary": f"ACTIVE {mel_id} · {' | '.join(tags)}",
        }

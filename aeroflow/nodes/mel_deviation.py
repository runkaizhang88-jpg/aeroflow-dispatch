"""MELDeviationNode — Stackable ATA MEL/CDL modifier handling ceiling, burn, weight, field-length, RVSM, PBN, and ETOPS penalties."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.data_store import load_mel_with_meta
from aeroflow.engine.types import DispatchNode


class MELDeviationNode(DispatchNode):
    NODE_TYPE = "MELDeviation"
    TITLE = "MEL 构型偏离"
    SUBTITLE = "Dispatch Deviation Modifier"
    CATEGORY = "Modifiers"
    STANDARD_REF = "CCAR-121.627 / MMEL & MEL"
    DESCRIPTION = "可串联挂载的航空器构型修正器，支持叠加限高、油耗倍率、起降场地系数、RVSM/PBN 降级、ETOPS 限制及气象禁飞约束。"
    SPEC_NOTES = [
        "支持多节点串联形成构型修正链；MEL 目录文件哈希自动纳入缓存签名。",
        "ATA 34-11-01 自动撤销 RVSM 能力并将巡航限高锁定至 FL280；ATA 34-36-01 降级 RNP1/RNP4。",
    ]
    WIDGET = "mel_status"
    IS_MODIFIER = True

    INPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "输入构型"}]
    OUTPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "修正后构型"}]

    def cache_key_extras(self, params: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        return {"mel_version": context.get("dataset_versions", {}).get("mel", "")}

    def get_params(self) -> List[Dict[str, Any]]:
        catalog, _ = load_mel_with_meta()
        opts = [{"value": mid, "label": info["title"]} for mid, info in catalog.items()]
        return [
            {"name": "enabled", "label": "启用偏离修正", "type": "boolean", "default": True},
            {"name": "mel_id", "label": "MEL 条目", "type": "select", "default": "MEL-21-51-01", "options": opts},
            {"name": "extra_burn_pct", "label": "附加油耗修正 (%)", "type": "number", "default": 0, "min": 0, "max": 30, "step": 1, "unit": "%"},
        ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ac = copy.deepcopy(inputs["aircraft"])
        enabled = bool(params.get("enabled", True))
        mel_id = str(params.get("mel_id", "NONE"))
        extra_pct = float(params.get("extra_burn_pct") or 0)

        catalog, meta = load_mel_with_meta()
        item = catalog.get(mel_id, catalog["NONE"])
        now_iso = (context or {}).get("reference_utc") or iso_utc(utc_now())

        if not enabled or mel_id == "NONE":
            prov = build_provenance(
                provider=meta["provider"],
                mode="BYPASS",
                status="OK",
                fetched_at_utc=now_iso,
                dataset_version=meta["dataset_version"],
                content_sha256=meta["content_sha256"],
                detail=f"MEL {mel_id} bypassed",
            )
            return {
                "aircraft": ac,
                "_provenance": prov,
                "_kpi": [{"k": "STATE", "v": "BYPASS"}, {"k": "ITEM", "v": mel_id}],
                "_ui": {"active": False, "mel_id": mel_id, "ata": item["ata"], "tags": ["BYPASS"]},
                "_summary": f"BYPASS · {mel_id}",
            }

        eff = ac["effective"]
        pen = item.get("penalties", {})
        tags: List[str] = []

        if "max_cruise_fl" in pen:
            eff["max_cruise_fl"] = min(eff["max_cruise_fl"], int(pen["max_cruise_fl"]))
            tags.append(f"MAX FL{eff['max_cruise_fl']}")

        mult = float(pen.get("cruise_burn_multiplier", 1.0)) * (1.0 + extra_pct / 100.0)
        if mult > 1.0:
            eff["cruise_burn_multiplier"] = round(eff["cruise_burn_multiplier"] * mult, 4)
            tags.append(f"BURN x{eff['cruise_burn_multiplier']:.2f}")

        if "taxi_fuel_add_kg" in pen:
            eff["taxi_fuel_add_kg"] += float(pen["taxi_fuel_add_kg"])
            tags.append(f"TAXI +{int(pen['taxi_fuel_add_kg'])}kg")

        if "mtow_penalty_kg" in pen:
            eff["mtow_kg"] = max(0.0, eff["mtow_kg"] - float(pen["mtow_penalty_kg"]))
            tags.append(f"MTOW -{int(pen['mtow_penalty_kg'])}kg")

        if "mlw_penalty_kg" in pen:
            eff["mlw_kg"] = max(0.0, eff["mlw_kg"] - float(pen["mlw_penalty_kg"]))
            tags.append(f"MLW -{int(pen['mlw_penalty_kg'])}kg")

        if "min_runway_m" in pen:
            eff["min_runway_m"] = max(eff["min_runway_m"], int(pen["min_runway_m"]))
            tags.append(f"RWY >= {eff['min_runway_m']}m")

        if "field_length_factor" in pen:
            eff["field_length_factor"] = round(eff.get("field_length_factor", 1.0) * float(pen["field_length_factor"]), 3)
            tags.append(f"FLD x{eff['field_length_factor']:.2f}")

        if pen.get("forbid_wet_runway"):
            eff["forbid_wet_runway"] = True
            tags.append("DRY RWY ONLY")

        if pen.get("forbid_icing"):
            eff["forbid_icing"] = True
            tags.append("NO ICING")

        if pen.get("forbid_thunderstorm"):
            eff["forbid_thunderstorm"] = True
            tags.append("NO TS/CB")

        if pen.get("forbid_etops"):
            eff["forbid_etops"] = True
            tags.append("NO ETOPS")

        if pen.get("rvsm_revoked"):
            eff["rvsm_capable"] = False
            tags.append("NON-RVSM")

        if pen.get("pbn_revoked"):
            revoked = set(pen["pbn_revoked"])
            eff["pbn_specs"] = [s for s in eff.get("pbn_specs", []) if s not in revoked]
            tags.append("PBN DEGRADED")

        ac["active_mels"].append(
            {
                "id": item["id"],
                "ata": item["ata"],
                "title": item["title"],
                "category": item["category"],
                "note": pen.get("operational_note", item["summary"]),
                "tags": tags,
            }
        )

        prov = build_provenance(
            provider=meta["provider"],
            mode="ACTIVE_DEVIATION",
            status="OK",
            fetched_at_utc=now_iso,
            dataset_version=meta["dataset_version"],
            content_sha256=meta["content_sha256"],
            detail=f"{item['id']} active ({', '.join(tags)})",
        )

        return {
            "aircraft": ac,
            "_provenance": prov,
            "_kpi": [{"k": "MEL", "v": item["id"]}, {"k": "CAT", "v": item["category"]}],
            "_ui": {
                "active": True,
                "mel_id": item["id"],
                "ata": item["ata"],
                "category": item["category"],
                "note": pen.get("operational_note", item["summary"]),
                "tags": tags,
            },
            "_summary": f"ACTIVE {item['id']} · " + (" | ".join(tags) if tags else "ADVISORY"),
        }

"""PayloadManifestNode — Single Source of Truth for Passenger/Cargo Load & ZFW shared by Fuel and W&B."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.weight_balance import solve_payload_manifest


class PayloadManifestNode(DispatchNode):
    NODE_TYPE = "PayloadManifest"
    TITLE = "业载舱单"
    SUBTITLE = "Payload & ZFW Manifest"
    CATEGORY = "Inputs"
    STANDARD_REF = "CCAR-121.693 / Single Weight Source"
    DESCRIPTION = "全局唯一业载与无油重量（ZFW）真相源。同时向燃油迭代求解器与载重平衡配平模块分发一致的 ZFW、指数与舱单哈希，彻底消除油/载重量口径漂移。"
    SPEC_NOTES = [
        "单一重量数据源：FuelPolicy 机重-油耗迭代与 WeightBalance 起降全重计算共用同一份 manifest_hash 与 zfw_kg。",
        "ReleaseGate 会强制交叉核验 FuelPolicy.zfw_kg == WeightBalance.zfw_kg（DATA-SYNC 硬门禁）。",
    ]

    INPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"}]
    OUTPUTS = [{"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"}]
    PARAMS = [
        {"name": "pax_fwd", "label": "前舱旅客 (Zone A)", "type": "number", "default": 48, "min": 0, "max": 60, "step": 2, "unit": "PAX"},
        {"name": "pax_mid", "label": "中舱旅客 (Zone B)", "type": "number", "default": 54, "min": 0, "max": 60, "step": 2, "unit": "PAX"},
        {"name": "pax_aft", "label": "后舱旅客 (Zone C)", "type": "number", "default": 46, "min": 0, "max": 60, "step": 2, "unit": "PAX"},
        {"name": "cargo_fwd_kg", "label": "前货舱业载 (CPT 1)", "type": "number", "default": 1200, "min": 0, "max": 6000, "step": 100, "unit": "kg"},
        {"name": "cargo_aft_kg", "label": "后货舱业载 (CPT 2)", "type": "number", "default": 1300, "min": 0, "max": 6000, "step": 100, "unit": "kg"},
        {"name": "baggage_adjust_kg", "label": "临近行李/货邮修正", "type": "number", "default": 0, "min": -2000, "max": 4000, "step": 50, "unit": "kg"},
    ]

    def execute(
        self,
        inputs: Dict[str, Any],
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ac = inputs["aircraft"]
        manifest = solve_payload_manifest(
            aircraft=ac,
            pax_fwd=int(params["pax_fwd"]),
            pax_mid=int(params["pax_mid"]),
            pax_aft=int(params["pax_aft"]),
            cargo_fwd_kg=float(params["cargo_fwd_kg"]),
            cargo_aft_kg=float(params["cargo_aft_kg"]),
            baggage_adjust_kg=float(params.get("baggage_adjust_kg") or 0),
        )

        prov = build_provenance(
            provider="payload_manifest",
            mode="CANONICAL",
            status="OK" if (manifest["zfw_ok"] and manifest["seats_ok"]) else "LIMIT_EXCEEDED",
            fetched_at_utc=(context or {}).get("reference_utc") or iso_utc(utc_now()),
            dataset_version=f"MANIFEST-{manifest['manifest_hash'][:8]}",
            content_sha256=manifest["manifest_hash"],
            detail=f"PAX {manifest['total_pax']}/{manifest['max_seats']}, ZFW {manifest['zfw_kg']} kg",
        )

        return {
            "payload_manifest": manifest,
            "_provenance": prov,
            "_kpi": [
                {"k": "PAX", "v": f"{manifest['total_pax']}/{manifest['max_seats']}"},
                {"k": "PAYLOAD", "v": f"{manifest['payload_kg']} kg"},
                {"k": "ZFW", "v": f"{manifest['zfw_kg']} kg"},
                {"k": "ZFW MAC", "v": f"{manifest['zfw_mac']}%"},
            ],
            "_summary": f"ZFW {manifest['zfw_kg']}/{manifest['mzfw_kg']} kg ({manifest['zfw_mac']}%MAC) · Hash #{manifest['manifest_hash'][:6]}",
        }

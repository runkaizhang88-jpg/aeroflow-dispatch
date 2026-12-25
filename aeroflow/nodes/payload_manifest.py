"""PayloadManifestNode — Single Source of Truth for Passenger/Cargo Load, Hold ULD Limits & ZFW shared by Fuel and W&B."""

from __future__ import annotations

from typing import Any, Dict, Optional

from aeroflow.adapters.base import build_provenance, iso_utc, utc_now
from aeroflow.engine.types import DispatchNode
from aeroflow.physics.weight_balance import solve_payload_manifest


class PayloadManifestNode(DispatchNode):
    NODE_TYPE = "PayloadManifest"
    TITLE = "业载舱单"
    SUBTITLE = "Payload · ULD Holds · ZFW"
    CATEGORY = "Inputs"
    STANDARD_REF = "CCAR-121.693 / IATA AHM 560 / Single Weight Source"
    DESCRIPTION = "全局唯一业载与无油重量（ZFW）真相源。支持客舱分区、前/后/散货舱 ULD 地板承重限额与单机称重差异（DOW/DOI），向燃油求解器与载重平衡分发一致的 manifest_hash。"
    SPEC_NOTES = [
        "单一重量数据源：FuelPolicy 机重-油耗迭代与 WeightBalance 起降全重计算共用同一份 manifest_hash 与 zfw_kg。",
        "自动校验前货舱、后货舱与散货舱结构承重上限，并在 ReleaseGate 中强制交叉核验 DATA-SYNC 与舱位限重。",
    ]

    INPUTS = [{"name": "aircraft", "type": "AIRCRAFT", "label": "航空器构型"}]
    OUTPUTS = [{"name": "payload_manifest", "type": "PAYLOAD_MANIFEST", "label": "业载舱单"}]
    PARAMS = [
        {"name": "pax_fwd", "label": "前舱旅客 (Zone A)", "type": "number", "default": 48, "min": 0, "max": 120, "step": 2, "unit": "PAX"},
        {"name": "pax_mid", "label": "中舱旅客 (Zone B)", "type": "number", "default": 54, "min": 0, "max": 120, "step": 2, "unit": "PAX"},
        {"name": "pax_aft", "label": "后舱旅客 (Zone C)", "type": "number", "default": 46, "min": 0, "max": 120, "step": 2, "unit": "PAX"},
        {"name": "cargo_fwd_kg", "label": "前货舱业载 (CPT 1 / ULD)", "type": "number", "default": 1200, "min": 0, "max": 22000, "step": 100, "unit": "kg"},
        {"name": "cargo_aft_kg", "label": "后货舱业载 (CPT 2 / ULD)", "type": "number", "default": 1300, "min": 0, "max": 20000, "step": 100, "unit": "kg"},
        {"name": "cargo_bulk_kg", "label": "散货舱业载 (Bulk CPT 5)", "type": "number", "default": 0, "min": 0, "max": 4000, "step": 50, "unit": "kg"},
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
            cargo_bulk_kg=float(params.get("cargo_bulk_kg") or 0),
        )

        all_ok = manifest["zfw_ok"] and manifest["seats_ok"] and manifest["hold_limits_ok"]
        prov = build_provenance(
            provider="payload_manifest",
            mode="CANONICAL",
            status="OK" if all_ok else "LIMIT_EXCEEDED",
            fetched_at_utc=(context or {}).get("reference_utc") or iso_utc(utc_now()),
            dataset_version=f"MANIFEST-{manifest['manifest_hash'][:8]}",
            content_sha256=manifest["manifest_hash"],
            detail=f"PAX {manifest['total_pax']}/{manifest['max_seats']}, ZFW {manifest['zfw_kg']} kg, Holds {'OK' if manifest['hold_limits_ok'] else 'OVER'}",
        )

        hold_tag = "" if manifest["hold_limits_ok"] else " · HOLD OVERLIMIT!"
        return {
            "payload_manifest": manifest,
            "_provenance": prov,
            "_kpi": [
                {"k": "PAX", "v": f"{manifest['total_pax']}/{manifest['max_seats']}"},
                {"k": "PAYLOAD", "v": f"{manifest['payload_kg']} kg"},
                {"k": "ZFW", "v": f"{manifest['zfw_kg']} kg"},
                {"k": "ZFW MAC", "v": f"{manifest['zfw_mac']}%"},
            ],
            "_summary": f"ZFW {manifest['zfw_kg']}/{manifest['mzfw_kg']} kg ({manifest['zfw_mac']}%MAC){hold_tag} · Hash #{manifest['manifest_hash'][:6]}",
        }

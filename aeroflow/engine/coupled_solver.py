"""
Bidirectional Closed-Loop Coupled Dispatch Convergence Solver.

Solves the real physical coupling across:
  Route / 4D Altitude & Step-Climb  <-->  RunwayPerf (Multi-Flap / Flex / MTOW)
                                    <-->  FuelPolicy (Weight-Sensitive Burn)
                                    <-->  WeightBalance (TOW / LW / Dynamic CG)

When Takeoff Weight exceeds Operational Runway MTOW:
  1. Automatically tests alternate takeoff flap settings (FLAP 1 / 5 / 15) inside RunwayPerf.
  2. If still runway-limited and auto_payload_reduction is enabled, computes exact
     Payload Reduction (kg) so converged TOW <= Operational MTOW.
  3. Feeds actual converged TOW back into RouteNavlog (step-climb weight & optimum FL)
     and RunwayPerf (Flex/V-speeds at exact TOW) until |delta_TOW| <= 25 kg.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


COUPLED_NODE_TYPES = {"RouteNavlog", "RunwayPerf", "FuelPolicy", "WeightBalance", "PayloadManifest"}


def find_coupled_chains(
    topo_order: List[str],
    node_types: Dict[str, str],
    incoming: Dict[str, Dict[str, Tuple[str, str]]],
) -> List[Dict[str, Optional[str]]]:
    """Identify coupled (manifest, route, rwy, fuel, wb) chains ending at each WeightBalance node."""
    chains: List[Dict[str, Optional[str]]] = []
    for nid in topo_order:
        if node_types.get(nid) != "WeightBalance":
            continue
        wb_in = incoming.get(nid, {})
        fuel_id = wb_in.get("fuel_plan", (None, ""))[0]
        rwy_id = wb_in.get("rwy_perf", (None, ""))[0]
        manifest_id = wb_in.get("payload_manifest", wb_in.get("manifest", (None, "")))[0]
        route_id: Optional[str] = None
        if fuel_id and fuel_id in incoming:
            route_id = incoming[fuel_id].get("route_nav", (None, ""))[0]
            if manifest_id is None:
                manifest_id = incoming[fuel_id].get("payload_manifest", incoming[fuel_id].get("manifest", (None, "")))[0]
        if fuel_id and route_id:
            chains.append(
                {
                    "manifest": manifest_id,
                    "route": route_id,
                    "rwy": rwy_id,
                    "fuel": fuel_id,
                    "wb": nid,
                }
            )
    return chains


def run_coupled_convergence(
    *,
    chain: Dict[str, Optional[str]],
    execute_node_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    outputs_store: Dict[str, Dict[str, Any]],
    max_iterations: int = 4,
    tow_tolerance_kg: float = 25.0,
) -> Dict[str, Any]:
    """
    Iterate closed-loop coupling for a single dispatch chain after initial forward DAG pass.

    Feeds actual converged TOW back to RouteNavlog (for weight-accurate step-climb) and
    RunwayPerf (for actual-TOW V-speeds, Flex temperature, and optimal flap selection).
    Computes recommended payload reduction if TOW still breaches Operational MTOW.
    """
    route_id = chain["route"]
    rwy_id = chain["rwy"]
    fuel_id = chain["fuel"]
    wb_id = chain["wb"]
    if not (route_id and fuel_id and wb_id):
        return {"wb_id": wb_id, "iterations": 1, "converged": True, "delta_tow_kg": 0.0, "payload_reduction_kg": 0}

    wb_out = outputs_store[wb_id].get("loadsheet") or {}
    prev_tow = float(wb_out.get("tow_kg", 0.0))
    if prev_tow <= 0.0:
        return {"wb_id": wb_id, "iterations": 1, "converged": True, "delta_tow_kg": 0.0, "payload_reduction_kg": 0}

    iterations = 1
    converged = False
    delta_tow = 0.0
    selected_flap = None
    recommended_payload_reduction_kg = 0

    for it in range(2, max_iterations + 1):
        iterations = it
        coupled_hints: Dict[str, Any] = {
            "actual_tow_kg": round(prev_tow),
            "coupled_iteration": it,
        }

        # 1. Re-evaluate RunwayPerf at actual converged TOW (computes Flex temp, V-speeds, optimal flap)
        if rwy_id:
            execute_node_fn(rwy_id, coupled_hints)
            rwy_out = outputs_store[rwy_id].get("rwy_perf") or {}
            selected_flap = rwy_out.get("selected_flap")
            op_mtow = float(rwy_out.get("operational_mtow_kg", prev_tow))
            if prev_tow > op_mtow:
                recommended_payload_reduction_kg = max(
                    recommended_payload_reduction_kg, round(prev_tow - op_mtow)
                )

        # 2. Re-evaluate RouteNavlog at actual converged TOW (updates weight-dependent Step-Climb FL)
        execute_node_fn(route_id, coupled_hints)

        # 3. Re-evaluate FuelPolicy & WeightBalance with updated route/runway outputs
        execute_node_fn(fuel_id, coupled_hints)
        execute_node_fn(wb_id, coupled_hints)

        new_wb = outputs_store[wb_id].get("loadsheet") or {}
        new_tow = float(new_wb.get("tow_kg", prev_tow))
        delta_tow = abs(new_tow - prev_tow)
        prev_tow = new_tow
        if delta_tow <= tow_tolerance_kg:
            converged = True
            break

    final_wb = outputs_store[wb_id].get("loadsheet") or {}
    final_op_mtow = float(final_wb.get("effective_mtow_kg", prev_tow))
    final_tow = float(final_wb.get("tow_kg", prev_tow))
    if final_tow > final_op_mtow:
        recommended_payload_reduction_kg = round(final_tow - final_op_mtow)
    else:
        recommended_payload_reduction_kg = 0

    summary = {
        "wb_id": wb_id,
        "iterations": iterations,
        "converged": converged or delta_tow <= tow_tolerance_kg,
        "delta_tow_kg": round(delta_tow, 1),
        "final_tow_kg": round(final_tow),
        "final_op_mtow_kg": round(final_op_mtow),
        "selected_flap": selected_flap,
        "recommended_payload_reduction_kg": recommended_payload_reduction_kg,
    }
    if isinstance(final_wb, dict):
        final_wb["coupled_convergence"] = copy.deepcopy(summary)
    return summary

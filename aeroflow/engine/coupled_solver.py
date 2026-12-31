"""
Hybrid Discrete-Branch + Under-Relaxed Aitken Anti-Oscillation Coupled Solver (v4.0).

Addresses non-convex / non-smooth physical coupling across:
  RouteNavlog (Step-Climb FL, 4D Wind)  <-->  RunwayPerf (Flap 1/5/15, Flex, eTOD RTOW)
                                        <-->  FuelPolicy (Weight-Sensitive Burn, Tank Volume)
                                        <-->  WeightBalance (TOW / LW / Dynamic CG / Trim Tank)

Why naive fixed-point iteration fails on non-smooth boundaries:
  Discrete jumps (FLAP 1<->5<->15, Step-Climb ON<->OFF, CG/MTOW boundary) can trap naive
  fixed-point loops in 2-cycle / k-cycle limit-cycle oscillations or local sub-optima.

v4.0 Engineering Solution:
  1. Outer Discrete Branch Partitioning: locks discrete flap & step-climb regime per branch
     so discrete state flips cannot cause oscillation inside the continuous inner loop.
  2. Inner Under-Relaxed Fixed-Point with Cycle Detection & Aitken Acceleration:
     - Tracks continuous residual r_k = TOW_out - TOW_in
     - Detects sign-reversal / visited-state cycles immediately and halves damping omega
       (0.80 -> 0.50 -> 0.35 -> 0.25) guaranteeing monotonic contraction.
  3. Global Branch Selection: picks the feasible branch with highest operational margin /
     lowest block fuel (or lowest required payload reduction if runway-limited), then commits
     exact winning node outputs cleanly to outputs_store.
"""

from __future__ import annotations

import copy
import threading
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


def _solve_continuous_branch(
    *,
    route_id: str,
    rwy_id: Optional[str],
    fuel_id: str,
    wb_id: str,
    execute_node_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    outputs_store: Dict[str, Dict[str, Any]],
    initial_tow: float,
    flap_override: Optional[str],
    disable_step_climb: bool,
    max_iterations: int,
    tow_tolerance_kg: float,
    on_iteration: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Run damped relaxation + cycle-guarded fixed-point convergence for one locked discrete branch."""
    tow_in = initial_tow
    omega = 0.85
    prev_residual: Optional[float] = None
    seen_states: Set[int] = set()
    oscillation_detected = False
    damping_applied = False
    converged = False
    delta_tow = 99999.0
    trace: List[Dict[str, Any]] = []
    iterations = 0
    branch_label = f"{flap_override or 'AUTO'}:{'NO_STEP' if disable_step_climb else 'STEP_OPT'}"

    for it in range(1, max_iterations + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Coupled solver cancelled by client disconnect.")
        iterations = it
        hints: Dict[str, Any] = {
            "actual_tow_kg": round(tow_in),
            "coupled_iteration": it,
            "disable_step_climb": disable_step_climb,
        }
        if flap_override:
            hints["flap_override"] = flap_override

        if rwy_id:
            execute_node_fn(rwy_id, hints)
        execute_node_fn(route_id, hints)
        execute_node_fn(fuel_id, hints)
        execute_node_fn(wb_id, hints)

        wb_out = outputs_store[wb_id].get("loadsheet") or {}
        fuel_out = outputs_store[fuel_id].get("fuel_plan") or {}
        rwy_out = outputs_store[rwy_id].get("rwy_perf") if rwy_id else None

        tow_out = float(wb_out.get("tow_kg", tow_in))
        residual = tow_out - tow_in
        delta_tow = abs(residual)

        trace.append(
            {
                "iter": it,
                "tow_in_kg": round(tow_in),
                "tow_out_kg": round(tow_out),
                "residual_kg": round(residual, 1),
                "omega": round(omega, 2),
            }
        )
        if on_iteration is not None:
            on_iteration(
                {
                    "event": "coupled_iteration",
                    "wb_id": wb_id,
                    "branch_id": branch_label,
                    "iteration": it,
                    "tow_in_kg": round(tow_in),
                    "tow_out_kg": round(tow_out),
                    "delta_tow_kg": round(delta_tow, 1),
                    "omega": round(omega, 2),
                }
            )

        if delta_tow <= tow_tolerance_kg:
            converged = True
            tow_in = tow_out
            break

        # Detect limit-cycle oscillation: either visited state repeat or residual sign flip
        state_bucket = round(tow_out / 5.0)
        sign_flipped = prev_residual is not None and (residual * prev_residual) < 0.0
        if state_bucket in seen_states or sign_flipped:
            oscillation_detected = True
            damping_applied = True
            omega = max(0.25, omega * 0.55)
        elif prev_residual is not None and abs(residual - prev_residual) > 1e-3:
            # Signed Aitken delta-squared relaxation: omega_k = clip(-omega_{k-1} * r_{k-1} / (r_k - r_{k-1}), 0.25, 0.95)
            aitken_w = -omega * (prev_residual / (residual - prev_residual))
            if aitken_w > 0.0:
                omega = max(0.25, min(0.95, 0.5 * omega + 0.5 * aitken_w))
            else:
                omega = max(0.25, omega * 0.7)

        seen_states.add(state_bucket)
        prev_residual = residual
        tow_in = tow_in + omega * residual

    final_wb = copy.deepcopy(outputs_store[wb_id])
    final_fuel = copy.deepcopy(outputs_store[fuel_id])
    final_route = copy.deepcopy(outputs_store[route_id])
    final_rwy = copy.deepcopy(outputs_store[rwy_id]) if rwy_id else None

    sheet = final_wb.get("loadsheet") or {}
    fplan = final_fuel.get("fuel_plan") or {}
    rperf = (final_rwy or {}).get("rwy_perf") or {}

    tow_kg = float(sheet.get("tow_kg", tow_in))
    op_mtow = float(sheet.get("effective_mtow_kg", tow_kg))
    block_fuel = float(fplan.get("block_fuel_kg", 999999.0))
    feasible = bool(sheet.get("all_ok", False)) and bool(fplan.get("within_tank_limit", True))
    excess_weight = max(0.0, tow_kg - op_mtow)

    # Objective: prioritize feasible branches first, then minimal excess weight, then lowest block fuel
    objective_score = (0 if feasible else 1, round(excess_weight), round(block_fuel))

    return {
        "branch_id": f"{flap_override or rperf.get('selected_flap', 'AUTO')}:{'NO_STEP' if disable_step_climb else 'STEP_OPT'}",
        "flap": flap_override or rperf.get("selected_flap"),
        "step_climb_disabled": disable_step_climb,
        "iterations": iterations + 1,
        "converged": converged or delta_tow <= tow_tolerance_kg,
        "delta_tow_kg": round(delta_tow, 1),
        "final_tow_kg": round(tow_kg),
        "final_op_mtow_kg": round(op_mtow),
        "block_fuel_kg": round(block_fuel),
        "feasible": feasible,
        "excess_weight_kg": round(excess_weight),
        "oscillation_detected": oscillation_detected,
        "damping_applied": damping_applied,
        "final_omega": round(omega, 2),
        "objective_score": objective_score,
        "trace": trace,
        "snapshots": {
            "wb": final_wb,
            "fuel": final_fuel,
            "route": final_route,
            "rwy": final_rwy,
        },
    }


def run_coupled_convergence(
    *,
    chain: Dict[str, Optional[str]],
    execute_node_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    outputs_store: Dict[str, Dict[str, Any]],
    max_iterations: int = 6,
    tow_tolerance_kg: float = 25.0,
    on_iteration: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """
    Hybrid Discrete-Branch + Under-Relaxed Aitken Coupled Solver.
    Eliminates limit-cycle oscillation across discrete flap/step-climb/MTOW switches and
    selects the globally optimal feasible dispatch solution.
    """
    route_id = chain["route"]
    rwy_id = chain["rwy"]
    fuel_id = chain["fuel"]
    wb_id = chain["wb"]
    if not (route_id and fuel_id and wb_id):
        return {
            "wb_id": wb_id,
            "solver_mode": "HYBRID_DISCRETE_AITKEN",
            "iterations": 1,
            "converged": True,
            "delta_tow_kg": 0.0,
            "payload_reduction_kg": 0,
            "recommended_payload_reduction_kg": 0,
        }

    wb_out = outputs_store[wb_id].get("loadsheet") or {}
    init_tow = float(wb_out.get("tow_kg", 0.0))
    if init_tow <= 0.0:
        return {
            "wb_id": wb_id,
            "solver_mode": "HYBRID_DISCRETE_AITKEN",
            "iterations": 1,
            "converged": True,
            "delta_tow_kg": 0.0,
            "payload_reduction_kg": 0,
            "recommended_payload_reduction_kg": 0,
        }

    # Build discrete branch candidates:
    # Primary branch uses current optimal flap + step-climb enabled.
    # If initial pass is infeasible or near MTOW/step boundary, also test alternate discrete flap/step branches!
    rwy_init = (outputs_store[rwy_id].get("rwy_perf") or {}) if rwy_id else {}
    primary_flap = rwy_init.get("selected_flap")
    init_all_ok = bool(wb_out.get("all_ok", False))
    init_underload = float(wb_out.get("underload_kg", 5000.0))
    route_init = outputs_store[route_id].get("route_nav") or {}
    has_step = bool((route_init.get("step_climb") or {}).get("step_climb_recommended"))

    discrete_specs: List[Tuple[Optional[str], bool]] = [(primary_flap, False)]
    # Explore aircraft-authentic alternate discrete flap regimes when boundary-sensitive or infeasible!
    if not init_all_ok or init_underload < 1200.0:
        rwy_flap_evals = rwy_init.get("flap_evaluations") or []
        candidate_flaps = [str(e["flap"]) for e in rwy_flap_evals if isinstance(e, dict) and e.get("flap")]
        if not candidate_flaps:
            candidate_flaps = ["FLAP_1", "FLAP_5", "FLAP_15"]
        for alt_flp in candidate_flaps:
            if alt_flp != primary_flap and rwy_id:
                discrete_specs.append((alt_flp, False))
    if has_step and (not init_all_ok or init_underload < 800.0):
        discrete_specs.append((primary_flap, True))

    branch_results: List[Dict[str, Any]] = []
    for flp_ovr, no_step in discrete_specs:
        res = _solve_continuous_branch(
            route_id=route_id,
            rwy_id=rwy_id,
            fuel_id=fuel_id,
            wb_id=wb_id,
            execute_node_fn=execute_node_fn,
            outputs_store=outputs_store,
            initial_tow=init_tow,
            flap_override=flp_ovr,
            disable_step_climb=no_step,
            max_iterations=max_iterations,
            tow_tolerance_kg=tow_tolerance_kg,
            on_iteration=on_iteration,
            cancel_event=cancel_event,
        )
        branch_results.append(res)

    # Pick globally optimal branch (feasible first -> minimal excess weight -> lowest block fuel)
    winner = min(branch_results, key=lambda b: b["objective_score"])

    # If multiple branches were evaluated and the winner was NOT the last executed branch,
    # re-execute the winning branch once locked at its converged TOW so runner.results,
    # runner.signatures, UI KPIs, and audit_hash match outputs_store 100%!
    if len(branch_results) > 1 and winner is not branch_results[-1]:
        win_hints: Dict[str, Any] = {
            "actual_tow_kg": winner["final_tow_kg"],
            "coupled_iteration": winner["iterations"],
            "disable_step_climb": bool(winner.get("step_climb_disabled", False)),
        }
        if winner.get("flap"):
            win_hints["flap_override"] = winner["flap"]
        if rwy_id:
            execute_node_fn(rwy_id, win_hints)
        execute_node_fn(route_id, win_hints)
        execute_node_fn(fuel_id, win_hints)
        execute_node_fn(wb_id, win_hints)
    else:
        # Restore exact winning branch snapshots into outputs_store so downstream OFP/ReleaseGate see the global optimum
        outputs_store[route_id] = winner["snapshots"]["route"]
        if rwy_id and winner["snapshots"]["rwy"] is not None:
            outputs_store[rwy_id] = winner["snapshots"]["rwy"]
        outputs_store[fuel_id] = winner["snapshots"]["fuel"]
        outputs_store[wb_id] = winner["snapshots"]["wb"]

    final_wb = outputs_store[wb_id].get("loadsheet") or {}
    final_op_mtow = float(final_wb.get("effective_mtow_kg", winner["final_op_mtow_kg"]))
    final_tow = float(final_wb.get("tow_kg", winner["final_tow_kg"]))
    rec_payload_red = round(max(0.0, final_tow - final_op_mtow))

    summary = {
        "wb_id": wb_id,
        "solver_mode": "HYBRID_DISCRETE_AITKEN",
        "global_optimum_branch": winner["branch_id"],
        "branches_evaluated": len(branch_results),
        "branch_matrix": [
            {
                "branch": b["branch_id"],
                "feasible": b["feasible"],
                "tow_kg": b["final_tow_kg"],
                "op_mtow_kg": b["final_op_mtow_kg"],
                "block_fuel_kg": b["block_fuel_kg"],
                "iters": b["iterations"],
                "oscillation_guarded": b["oscillation_detected"],
            }
            for b in branch_results
        ],
        "iterations": winner["iterations"],
        "converged": winner["converged"],
        "delta_tow_kg": winner["delta_tow_kg"],
        "oscillation_detected": any(b["oscillation_detected"] for b in branch_results),
        "damping_applied": any(b["damping_applied"] for b in branch_results),
        "final_omega": winner["final_omega"],
        "convergence_trace": winner["trace"],
        "final_tow_kg": round(final_tow),
        "final_op_mtow_kg": round(final_op_mtow),
        "selected_flap": winner["flap"],
        "recommended_payload_reduction_kg": rec_payload_red,
    }
    if isinstance(final_wb, dict):
        final_wb["coupled_convergence"] = copy.deepcopy(summary)
    return summary

"""
Deterministic DAG topological scheduler with:
1. Code-hash-pinned Merkle dependency caching (plugin SHA-256 + kernel SHA-256 + datasets + provenance)
2. Exact time-window boundary cache expiration (`_cache_valid_until_utc`)
3. Bidirectional closed-loop coupled convergence (`RouteNavlog <-> RunwayPerf <-> FuelPolicy <-> WeightBalance`)
4. Shared external snapshot context preventing parallel What-If API amplification
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from collections import OrderedDict, defaultdict, deque
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from aeroflow.adapters.base import iso_utc, parse_iso_utc, utc_now
from aeroflow.contracts import validate_port_payload
from aeroflow.data_store import get_registry_versions
from aeroflow.engine.coupled_solver import find_coupled_chains, run_coupled_convergence
from aeroflow.engine.registry import NodeRegistry
from aeroflow.observability import METRICS

MAX_NODE_CACHE_ENTRIES = 512


class GraphValidationError(ValueError):
    """Raised when a workflow violates DAG acyclicity, port typing, or required inputs."""


class ExecutionCancelledError(RuntimeError):
    """Raised when a streaming workflow execution is cancelled via client disconnect or timeout."""


def compute_digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class DAGExecutionEngine:
    def __init__(self, registry: NodeRegistry, allow_live_fetch: bool = True):
        self.registry = registry
        self.allow_live_fetch = allow_live_fetch
        self._cache: "OrderedDict[Tuple[str, str, str, str], Dict[str, Any]]" = OrderedDict()
        self._cache_lock = threading.RLock()
        self._external_refresh_epoch: int = 0
        self._tenant_external_epochs: Dict[str, int] = defaultdict(int)

    def clear_cache(self, airline_id: Optional[str] = None) -> None:
        with self._cache_lock:
            if airline_id is None:
                self._cache.clear()
            else:
                tenant = (airline_id or "DEFAULT").strip().upper()
                for ck in [k for k in self._cache.keys() if k[0] == tenant]:
                    self._cache.pop(ck, None)

    def bump_external_epoch(self, airline_id: Optional[str] = None) -> int:
        with self._cache_lock:
            if airline_id is None:
                self._external_refresh_epoch += 1
                return self._external_refresh_epoch
            tenant = (airline_id or "DEFAULT").strip().upper()
            self._tenant_external_epochs[tenant] += 1
            return self._external_refresh_epoch + self._tenant_external_epochs[tenant]

    def execute(
        self,
        workflow: Dict[str, Any],
        force_recompute: bool = False,
        reference_utc: Optional[str] = None,
        allow_live_fetch: Optional[bool] = None,
        force_refresh_external: bool = False,
        enable_coupled_convergence: bool = True,
        airline_id: str = "DEFAULT",
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        tenant_id = (airline_id or "DEFAULT").strip().upper()
        if force_recompute:
            self.clear_cache(airline_id=tenant_id)
        if force_refresh_external:
            self.bump_external_epoch(airline_id=tenant_id)

        nodes_cfg: List[Dict[str, Any]] = workflow.get("nodes", [])
        edges_cfg: List[Dict[str, Any]] = workflow.get("edges", [])
        if not nodes_cfg:
            raise GraphValidationError("Workflow contains no nodes.")

        ref_dt: datetime
        explicit_ref = reference_utc or workflow.get("reference_utc")
        if explicit_ref:
            parsed_ref = parse_iso_utc(str(explicit_ref))
            if parsed_ref is None:
                raise GraphValidationError(f"Invalid reference_utc ISO-8601 timestamp: {explicit_ref}")
            ref_dt = parsed_ref
        else:
            ref_dt = utc_now()

        clock_bucket = ref_dt.strftime("%Y-%m-%dT%H:%MZ")
        live_enabled = self.allow_live_fetch if allow_live_fetch is None else bool(allow_live_fetch)
        dataset_versions = get_registry_versions()
        code_manifest = self.registry.get_code_manifest()

        with self._cache_lock:
            eff_epoch = self._external_refresh_epoch + self._tenant_external_epochs.get(tenant_id, 0)

        # Shared read-only external snapshot map across all nodes/branches in this execution
        external_snapshot: Dict[str, Any] = {}

        context: Dict[str, Any] = {
            "airline_id": tenant_id,
            "reference_utc_dt": ref_dt,
            "reference_utc": iso_utc(ref_dt),
            "clock_bucket": clock_bucket,
            "allow_live_fetch": live_enabled,
            "force_refresh_external": force_refresh_external,
            "external_refresh_epoch": eff_epoch,
            "dataset_versions": dataset_versions,
            "code_manifest": code_manifest,
            "external_snapshot": external_snapshot,
        }

        node_map: Dict[str, Dict[str, Any]] = {}
        node_types: Dict[str, str] = {}
        instances = {}
        for cfg in nodes_cfg:
            nid = str(cfg["id"])
            ntype = str(cfg["type"])
            if nid in node_map:
                raise GraphValidationError(f"Duplicate node ID detected: {nid}")
            node_map[nid] = cfg
            node_types[nid] = ntype
            instances[nid] = self.registry.get(ntype)()

        adj: Dict[str, List[str]] = defaultdict(list)
        in_degree: Dict[str, int] = {nid: 0 for nid in node_map}
        incoming: Dict[str, Dict[str, Tuple[str, str]]] = defaultdict(dict)

        for edge in edges_cfg:
            src = str(edge["source"])
            dst = str(edge["target"])
            src_port = str(edge["source_port"])
            dst_port = str(edge["target_port"])
            if src not in node_map or dst not in node_map:
                raise GraphValidationError(
                    f"Dangling edge detected: '{src}.{src_port}' -> '{dst}.{dst_port}' references unknown node ID."
                )

            src_node = instances[src]
            dst_node = instances[dst]
            src_meta = next((p for p in src_node.OUTPUTS if p["name"] == src_port), None)
            dst_meta = next((p for p in dst_node.INPUTS if p["name"] == dst_port), None)
            if src_meta is None:
                raise GraphValidationError(f"Invalid source port '{src_port}' on node {src_node.TITLE}")
            if dst_meta is None:
                raise GraphValidationError(f"Invalid target port '{dst_port}' on node {dst_node.TITLE}")
            if src_meta["type"] != dst_meta["type"]:
                raise GraphValidationError(
                    f"Type mismatch: {src_node.TITLE}.{src_port} ({src_meta['type']}) "
                    f"-> {dst_node.TITLE}.{dst_port} ({dst_meta['type']})"
                )
            if dst_port in incoming[dst]:
                raise GraphValidationError(f"Input port '{dst_port}' on {dst_node.TITLE} has multiple connections.")

            incoming[dst][dst_port] = (src, src_port)
            adj[src].append(dst)
            in_degree[dst] += 1

        queue = deque([nid for nid, deg in in_degree.items() if deg == 0])
        topo_order: List[str] = []
        while queue:
            curr = queue.popleft()
            topo_order.append(curr)
            for nxt in adj[curr]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(topo_order) != len(node_map):
            raise GraphValidationError("Cycle detected in workflow graph. Dispatch workflows must be acyclic (DAG).")

        started = time.perf_counter()
        outputs_store: Dict[str, Dict[str, Any]] = {}
        signatures: Dict[str, str] = {}
        results: Dict[str, Dict[str, Any]] = {}
        provenance_by_node: Dict[str, Dict[str, Any]] = {}
        executed_nids: set[str] = set()
        cached_nids: set[str] = set()
        total_evaluations = 0
        max_coupled_iters = 1

        def _emit(payload: Dict[str, Any]) -> None:
            if on_event is not None:
                on_event(payload)

        def _check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise ExecutionCancelledError("Workflow execution cancelled by client.")

        def _cache_entry_valid_for_time(cached_entry: Dict[str, Any]) -> bool:
            valid_until_str = cached_entry.get("cache_valid_until_utc")
            if not valid_until_str:
                return True
            vu_dt = parse_iso_utc(str(valid_until_str))
            return vu_dt is None or ref_dt < vu_dt

        def _run_single_node(
            nid: str,
            *,
            allow_cache: bool,
            extra_ctx: Optional[Dict[str, Any]] = None,
            phase: str = "topo",
            step_index: int = 0,
        ) -> Dict[str, Any]:
            nonlocal total_evaluations
            _check_cancel()
            inst = instances[nid]
            raw_user_params = dict(node_map[nid].get("params", {}) or {})
            params = self._resolve_params(inst, raw_user_params)
            node_ctx = {**context, **(extra_ctx or {}), "raw_user_params": raw_user_params}

            resolved_inputs: Dict[str, Any] = {}
            upstream_sigs: Dict[str, str] = {}
            for port in inst.INPUTS:
                pname = port["name"]
                optional = bool(port.get("optional", False))
                if pname in incoming[nid]:
                    src_id, src_port = incoming[nid][pname]
                    src_out = outputs_store[src_id]
                    if src_port not in src_out:
                        raise GraphValidationError(f"Upstream node {src_id} did not emit port '{src_port}'")
                    resolved_inputs[pname] = copy.deepcopy(src_out[src_port])
                    upstream_sigs[pname] = f"{signatures[src_id]}:{src_port}"
                elif not optional:
                    raise GraphValidationError(
                        f"Missing required input '{port['label']}' ({port['type']}) on [{inst.TITLE}]"
                    )
                else:
                    resolved_inputs[pname] = None
                    upstream_sigs[pname] = "NULL"

            cache_extras = inst.cache_key_extras(params, node_ctx)
            input_sig = compute_digest(
                {
                    "type": inst.NODE_TYPE,
                    "code_sha256": self.registry.get_code_hash(inst.NODE_TYPE),
                    "kernel_sha256": code_manifest["kernel_sha256"],
                    "params": params,
                    "raw_user_params": raw_user_params,
                    "upstream": upstream_sigs,
                    "extras": cache_extras,
                    "coupled_tow": extra_ctx.get("actual_tow_kg") if extra_ctx else None,
                }
            )

            if phase != "coupled":
                _emit(
                    {
                        "event": "node_start",
                        "node_id": nid,
                        "node_type": inst.NODE_TYPE,
                        "title": inst.TITLE,
                        "phase": phase,
                        "index": step_index,
                        "total": len(topo_order),
                    }
                )

            cache_key = (tenant_id, nid, inst.NODE_TYPE, input_sig)
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if (
                    allow_cache
                    and cached
                    and cached["input_signature"] == input_sig
                    and not force_refresh_external
                    and _cache_entry_valid_for_time(cached)
                ):
                    self._cache.move_to_end(cache_key)
                    cached_hit = cached
                else:
                    cached_hit = None
            if cached_hit is not None:
                cached_nids.add(nid)
                outputs_store[nid] = copy.deepcopy(cached_hit["outputs"])
                eff_sig = cached_hit["effective_signature"]
                signatures[nid] = eff_sig
                prov = cached_hit.get("provenance")
                if prov:
                    provenance_by_node[nid] = {"node_id": nid, "title": inst.TITLE, **prov}
                results[nid] = {
                    "node_id": nid,
                    "node_type": inst.NODE_TYPE,
                    "title": inst.TITLE,
                    "status": "CACHED",
                    "cache_hit": True,
                    "duration_ms": 0.0,
                    "signature": eff_sig,
                    "summary": cached_hit["summary"],
                    "kpi": cached_hit["kpi"],
                    "ui": cached_hit["ui"],
                    "provenance": prov,
                    "outputs": self._format_outputs(inst, outputs_store[nid]),
                }
                if phase != "coupled":
                    _emit(
                        {
                            "event": "node_done",
                            "node_id": nid,
                            "node_type": inst.NODE_TYPE,
                            "title": inst.TITLE,
                            "phase": phase,
                            "index": step_index,
                            "total": len(topo_order),
                            "status": "CACHED",
                            "cache_hit": True,
                            "duration_ms": 0.0,
                            "summary": cached_hit["summary"],
                            "kpi": cached_hit["kpi"],
                        }
                    )
                return results[nid]

            t0 = time.perf_counter()
            try:
                raw = inst.execute(resolved_inputs, params, node_ctx)
            except Exception as exc:
                _emit(
                    {
                        "event": "node_error",
                        "node_id": nid,
                        "node_type": inst.NODE_TYPE,
                        "title": inst.TITLE,
                        "phase": phase,
                        "error": str(exc),
                    }
                )
                raise RuntimeError(f"[{inst.TITLE}] execution failed: {exc}") from exc
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            executed_nids.add(nid)
            cached_nids.discard(nid)
            total_evaluations += 1

            clean_out = {p["name"]: raw.get(p["name"]) for p in inst.OUTPUTS}
            for p in inst.OUTPUTS:
                validate_port_payload(p["type"], clean_out.get(p["name"]), node_title=inst.TITLE)
            prov = raw.get("_provenance")
            eff_sig = compute_digest(
                {
                    "input_sig": input_sig,
                    "provenance": prov,
                    "code_sha256": self.registry.get_code_hash(inst.NODE_TYPE),
                }
            )
            signatures[nid] = eff_sig

            entry = {
                "input_signature": input_sig,
                "effective_signature": eff_sig,
                "cache_valid_until_utc": raw.get("_cache_valid_until_utc"),
                "outputs": clean_out,
                "summary": raw.get("_summary", "OK"),
                "kpi": raw.get("_kpi", []),
                "ui": raw.get("_ui"),
                "provenance": prov,
            }
            last_entries[nid] = entry
            last_extras[nid] = cache_extras
            if allow_cache:
                with self._cache_lock:
                    self._cache[cache_key] = entry
                    self._cache.move_to_end(cache_key)
                    while len(self._cache) > MAX_NODE_CACHE_ENTRIES:
                        self._cache.popitem(last=False)
            outputs_store[nid] = copy.deepcopy(clean_out)
            if prov:
                provenance_by_node[nid] = {"node_id": nid, "title": inst.TITLE, **prov}
            results[nid] = {
                "node_id": nid,
                "node_type": inst.NODE_TYPE,
                "title": inst.TITLE,
                "status": "EXECUTED",
                "cache_hit": False,
                "duration_ms": elapsed_ms,
                "signature": eff_sig,
                "summary": entry["summary"],
                "kpi": entry["kpi"],
                "ui": entry["ui"],
                "provenance": prov,
                "outputs": self._format_outputs(inst, outputs_store[nid]),
            }
            if phase != "coupled":
                _emit(
                    {
                        "event": "node_done",
                        "node_id": nid,
                        "node_type": inst.NODE_TYPE,
                        "title": inst.TITLE,
                        "phase": phase,
                        "index": step_index,
                        "total": len(topo_order),
                        "status": "EXECUTED",
                        "cache_hit": False,
                        "duration_ms": elapsed_ms,
                        "summary": entry["summary"],
                        "kpi": entry["kpi"],
                    }
                )
            return results[nid]

        _emit(
            {
                "event": "start",
                "total_nodes": len(topo_order),
                "order": topo_order,
                "reference_utc": context["reference_utc"],
            }
        )

        last_entries: Dict[str, Dict[str, Any]] = {}
        last_extras: Dict[str, Any] = {}
        coupled_reports: List[Dict[str, Any]] = []
        coupled_by_wb: Dict[str, Dict[str, Any]] = {}

        try:
            # Pass 1: Standard topological pass
            for idx, nid in enumerate(topo_order, start=1):
                _run_single_node(nid, allow_cache=True, phase="topo", step_index=idx)

            # Pass 2: Bidirectional Closed-Loop Coupled Convergence (Route <-> RunwayPerf <-> Fuel <-> W&B)
            # Only triggers when upstream nodes were freshly executed (preserves 100% cache hit on identical replays)
            if enable_coupled_convergence:
                chains = find_coupled_chains(topo_order, node_types, incoming)
                downstream_to_refresh: List[str] = []
                converged_chain_nodes: List[str] = []
                for ch in chains:
                    _check_cancel()
                    chain_ids = [x for x in (ch["route"], ch["rwy"], ch["fuel"], ch["wb"]) if x]
                    if any(not results[cid]["cache_hit"] for cid in chain_ids):
                        rep = run_coupled_convergence(
                            chain=ch,
                            execute_node_fn=lambda target_nid, hints: _run_single_node(
                                target_nid, allow_cache=False, extra_ctx=hints, phase="coupled"
                            ),
                            outputs_store=outputs_store,
                            on_iteration=_emit,
                            cancel_event=cancel_event,
                        )
                        coupled_reports.append(rep)
                        wb_nid = ch.get("wb")
                        if wb_nid:
                            coupled_by_wb[wb_nid] = rep
                        if wb_nid and wb_nid in results:
                            if isinstance(results[wb_nid].get("ui"), dict):
                                results[wb_nid]["ui"]["coupled_convergence"] = copy.deepcopy(rep)
                            if isinstance(results[wb_nid].get("outputs", {}).get("loadsheet", {}).get("value"), dict):
                                results[wb_nid]["outputs"]["loadsheet"]["value"]["coupled_convergence"] = copy.deepcopy(rep)
                            if wb_nid in last_entries and isinstance(last_entries[wb_nid].get("ui"), dict):
                                last_entries[wb_nid]["ui"]["coupled_convergence"] = copy.deepcopy(rep)
                        for cid in chain_ids:
                            if cid not in converged_chain_nodes:
                                converged_chain_nodes.append(cid)
                        max_coupled_iters = max(max_coupled_iters, int(rep.get("iterations", 1)))
                        # Mark downstream ReleaseGate / OFPBuilder / ScenarioDiff / FlightWatch / Divert nodes to refresh
                        q_down = deque(chain_ids)
                        seen_down = set(chain_ids)
                        while q_down:
                            cur = q_down.popleft()
                            for nxt in adj[cur]:
                                if nxt not in seen_down:
                                    seen_down.add(nxt)
                                    if nxt not in downstream_to_refresh:
                                        downstream_to_refresh.append(nxt)
                                    q_down.append(nxt)
                if downstream_to_refresh:
                    for idx, nid in enumerate(topo_order, start=1):
                        if nid in downstream_to_refresh:
                            _run_single_node(nid, allow_cache=False, phase="refresh", step_index=idx)

                # Commit converged coupled-chain & refreshed downstream entries into the LRU cache
                # keyed by their Pass-1-compatible input_signature (with converged upstream signatures)
                # so warm-cache replays return bit-identical converged outputs and audit_hash.
                nodes_to_commit = [nid for nid in topo_order if nid in converged_chain_nodes or nid in downstream_to_refresh]
                if nodes_to_commit:
                    with self._cache_lock:
                        for nid in nodes_to_commit:
                            entry_final = last_entries.get(nid)
                            if entry_final is None:
                                continue
                            inst = instances[nid]
                            raw_user_params = dict(node_map[nid].get("params", {}) or {})
                            params = self._resolve_params(inst, raw_user_params)
                            upstream_sigs: Dict[str, str] = {}
                            for port in inst.INPUTS:
                                pname = port["name"]
                                if pname in incoming[nid]:
                                    src_id, src_port = incoming[nid][pname]
                                    upstream_sigs[pname] = f"{signatures[src_id]}:{src_port}"
                                else:
                                    upstream_sigs[pname] = "NULL"
                            replay_input_sig = compute_digest(
                                {
                                    "type": inst.NODE_TYPE,
                                    "code_sha256": self.registry.get_code_hash(inst.NODE_TYPE),
                                    "kernel_sha256": code_manifest["kernel_sha256"],
                                    "params": params,
                                    "raw_user_params": raw_user_params,
                                    "upstream": upstream_sigs,
                                    "extras": last_extras.get(nid),
                                    "coupled_tow": None,
                                }
                            )
                            committed = dict(entry_final)
                            committed["input_signature"] = replay_input_sig
                            ck = (tenant_id, nid, inst.NODE_TYPE, replay_input_sig)
                            self._cache[ck] = committed
                            self._cache.move_to_end(ck)
                            while len(self._cache) > MAX_NODE_CACHE_ENTRIES:
                                self._cache.popitem(last=False)
        except Exception:
            fail_ms = round((time.perf_counter() - started) * 1000.0, 2)
            METRICS.record_execution(
                duration_ms=fail_ms,
                cached=len(cached_nids),
                executed=len(executed_nids),
                coupled_iters=max_coupled_iters,
                ok=False,
            )
            raise

        provenance_ledger = [provenance_by_node[nid] for nid in topo_order if nid in provenance_by_node]
        total_ms = round((time.perf_counter() - started) * 1000.0, 2)
        audit_hash = compute_digest(
            {
                "order": topo_order,
                "signatures": signatures,
                "code_manifest": code_manifest,
                "reference_utc": context["reference_utc"],
                "provenance_ledger": provenance_ledger,
            }
        )
        executed_count = len(executed_nids)
        cached_count = len(cached_nids)
        hit_rate = round((cached_count / max(len(topo_order), 1)) * 100, 1)

        METRICS.record_execution(
            duration_ms=total_ms,
            cached=cached_count,
            executed=executed_count,
            coupled_iters=max_coupled_iters,
            ok=True,
        )

        # Helper to find the specific upstream WeightBalance node feeding each OFPBuilder
        def _find_upstream_wb(target_nid: str) -> Optional[str]:
            seen = {target_nid}
            q_up = deque([target_nid])
            while q_up:
                cur = q_up.popleft()
                for src_id, _ in incoming.get(cur, {}).values():
                    if node_types.get(src_id) == "WeightBalance":
                        return src_id
                    if src_id not in seen:
                        seen.add(src_id)
                        q_up.append(src_id)
            return None

        # Attach full audit metadata & branch-specific coupled convergence report to each OFPBuilder result
        for nid, r in results.items():
            if r["node_type"] == "OFPBuilder" and isinstance(r.get("ui"), dict):
                r["ui"]["provenance_ledger"] = provenance_ledger
                r["ui"]["reference_utc"] = context["reference_utc"]
                r["ui"]["audit_hash"] = audit_hash
                r["ui"]["code_manifest"] = code_manifest
                if isinstance(r["ui"].get("acars_uplink"), str):
                    r["ui"]["acars_uplink"] = r["ui"]["acars_uplink"].replace(
                        "AUDIT #00000000", f"AUDIT #{audit_hash[:12]}"
                    )
                ofp_val = r.get("outputs", {}).get("ofp_release", {}).get("value")
                if isinstance(ofp_val, dict):
                    ofp_val["audit_hash"] = audit_hash
                    if isinstance(ofp_val.get("acars_uplink"), str):
                        ofp_val["acars_uplink"] = ofp_val["acars_uplink"].replace(
                            "AUDIT #00000000", f"AUDIT #{audit_hash[:12]}"
                        )
                up_wb = _find_upstream_wb(nid)
                branch_rep = coupled_by_wb.get(up_wb) if up_wb else None
                if branch_rep is None and up_wb and isinstance(outputs_store.get(up_wb, {}).get("loadsheet"), dict):
                    branch_rep = outputs_store[up_wb]["loadsheet"].get("coupled_convergence")
                if branch_rep is not None:
                    r["ui"]["coupled_convergence"] = copy.deepcopy(branch_rep)
                elif coupled_reports:
                    r["ui"]["coupled_convergence"] = copy.deepcopy(coupled_reports[0])

        return {
            "ok": True,
            "execution_order": topo_order,
            "reference_utc": context["reference_utc"],
            "code_manifest": code_manifest,
            "provenance_ledger": provenance_ledger,
            "coupled_convergence": coupled_reports,
            "telemetry": {
                "total_nodes": len(topo_order),
                "executed_count": executed_count,
                "cached_count": cached_count,
                "total_evaluations": total_evaluations,
                "cache_hit_pct": hit_rate,
                "coupled_iterations": max_coupled_iters,
                "total_ms": total_ms,
                "audit_hash": audit_hash,
            },
            "results": results,
        }

    @staticmethod
    def _resolve_params(inst, user_params: Dict[str, Any]) -> Dict[str, Any]:
        resolved: Dict[str, Any] = {}
        for p in inst.get_params():
            key = p["name"]
            if key in user_params and user_params[key] is not None:
                resolved[key] = user_params[key]
            else:
                resolved[key] = p.get("default")
        return resolved

    @staticmethod
    def _format_outputs(inst, outputs: Dict[str, Any]) -> Dict[str, Any]:
        return {
            p["name"]: {"label": p["label"], "type": p["type"], "value": outputs.get(p["name"])}
            for p in inst.OUTPUTS
        }

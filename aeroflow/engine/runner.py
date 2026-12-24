"""
Deterministic DAG topological scheduler with Merkle-style dependency hash caching.

Features:
- Kahn topological sort with cycle interception.
- Strict port existence, cardinality, and aviation domain type validation.
- Incremental recomputation: unmodified upstream subgraphs resolve from cache in 0 ms.
- Deterministic SHA-256 audit fingerprint across graph topology, parameters, and plugin versions.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from collections import defaultdict, deque
from typing import Any, Dict, List, Tuple

from aeroflow.engine.registry import NodeRegistry


class GraphValidationError(ValueError):
    """Raised when a workflow violates DAG acyclicity, port typing, or required inputs."""


def compute_digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class DAGExecutionEngine:
    def __init__(self, registry: NodeRegistry):
        self.registry = registry
        self._cache: Dict[str, Dict[str, Any]] = {}

    def clear_cache(self) -> None:
        self._cache.clear()

    def execute(self, workflow: Dict[str, Any], force_recompute: bool = False) -> Dict[str, Any]:
        if force_recompute:
            self.clear_cache()

        nodes_cfg: List[Dict[str, Any]] = workflow.get("nodes", [])
        edges_cfg: List[Dict[str, Any]] = workflow.get("edges", [])
        if not nodes_cfg:
            raise GraphValidationError("Workflow contains no nodes.")

        node_map: Dict[str, Dict[str, Any]] = {}
        instances = {}
        for cfg in nodes_cfg:
            nid = str(cfg["id"])
            ntype = str(cfg["type"])
            if nid in node_map:
                raise GraphValidationError(f"Duplicate node ID detected: {nid}")
            node_map[nid] = cfg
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
                continue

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
        executed_count = 0
        cached_count = 0

        for nid in topo_order:
            inst = instances[nid]
            params = self._resolve_params(inst, node_map[nid].get("params", {}))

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

            sig = compute_digest(
                {
                    "type": inst.NODE_TYPE,
                    "mtime": self.registry.get_mtime(inst.NODE_TYPE),
                    "params": params,
                    "upstream": upstream_sigs,
                }
            )
            signatures[nid] = sig

            cached = self._cache.get(nid)
            if cached and cached["signature"] == sig:
                cached_count += 1
                outputs_store[nid] = cached["outputs"]
                results[nid] = {
                    "node_id": nid,
                    "node_type": inst.NODE_TYPE,
                    "title": inst.TITLE,
                    "status": "CACHED",
                    "cache_hit": True,
                    "duration_ms": 0.0,
                    "signature": sig,
                    "summary": cached["summary"],
                    "kpi": cached["kpi"],
                    "ui": cached["ui"],
                    "outputs": self._format_outputs(inst, cached["outputs"]),
                }
            else:
                t0 = time.perf_counter()
                try:
                    raw = inst.execute(resolved_inputs, params)
                except Exception as exc:
                    raise RuntimeError(f"[{inst.TITLE}] execution failed: {exc}") from exc
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                executed_count += 1

                clean_out = {p["name"]: raw.get(p["name"]) for p in inst.OUTPUTS}
                entry = {
                    "signature": sig,
                    "outputs": clean_out,
                    "summary": raw.get("_summary", "OK"),
                    "kpi": raw.get("_kpi", []),
                    "ui": raw.get("_ui"),
                }
                self._cache[nid] = entry
                outputs_store[nid] = clean_out
                results[nid] = {
                    "node_id": nid,
                    "node_type": inst.NODE_TYPE,
                    "title": inst.TITLE,
                    "status": "EXECUTED",
                    "cache_hit": False,
                    "duration_ms": elapsed_ms,
                    "signature": sig,
                    "summary": entry["summary"],
                    "kpi": entry["kpi"],
                    "ui": entry["ui"],
                    "outputs": self._format_outputs(inst, clean_out),
                }

        total_ms = round((time.perf_counter() - started) * 1000.0, 2)
        audit_hash = compute_digest({"order": topo_order, "signatures": signatures})
        hit_rate = round((cached_count / max(len(topo_order), 1)) * 100, 1)

        return {
            "ok": True,
            "execution_order": topo_order,
            "telemetry": {
                "total_nodes": len(topo_order),
                "executed_count": executed_count,
                "cached_count": cached_count,
                "cache_hit_pct": hit_rate,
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

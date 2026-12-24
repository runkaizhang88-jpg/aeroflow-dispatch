"""Topological layered auto-layout engine for clean left-to-right DAG positioning."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Dict, List


def compute_layered_layout(
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    col_spacing: int = 390,
    row_spacing: int = 380,
    origin_x: int = 48,
    origin_y: int = 48,
) -> Dict[str, Dict[str, int]]:
    """Assign deterministic (x, y) positions by longest-path topological rank."""
    node_ids = [str(n["id"]) for n in nodes]
    id_set = set(node_ids)
    adj: Dict[str, List[str]] = defaultdict(list)
    in_deg: Dict[str, int] = {nid: 0 for nid in node_ids}

    for e in edges:
        s, t = str(e["source"]), str(e["target"])
        if s in id_set and t in id_set:
            adj[s].append(t)
            in_deg[t] += 1

    rank: Dict[str, int] = {nid: 0 for nid in node_ids}
    queue = deque([nid for nid in node_ids if in_deg[nid] == 0])
    while queue:
        u = queue.popleft()
        for v in adj[u]:
            rank[v] = max(rank[v], rank[u] + 1)
            in_deg[v] -= 1
            if in_deg[v] == 0:
                queue.append(v)

    columns: Dict[int, List[str]] = defaultdict(list)
    for nid in node_ids:
        columns[rank[nid]].append(nid)

    positions: Dict[str, Dict[str, int]] = {}
    for col_idx in sorted(columns.keys()):
        col_nodes = columns[col_idx]
        for row_idx, nid in enumerate(col_nodes):
            positions[nid] = {
                "x": origin_x + col_idx * col_spacing,
                "y": origin_y + row_idx * row_spacing,
            }
    return positions

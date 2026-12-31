"""
Prometheus-compatible observability metrics registry and structured correlation helpers.
Exposes /metrics in standard Prometheus text exposition format (v0.0.4).
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Dict

from aeroflow.adapters.resilience import get_resilience_telemetry


class MetricsRegistry:
    """Thread-safe lightweight metrics store exporting Prometheus text exposition format."""

    _LATENCY_BUCKETS_MS = (50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.executions_total: int = 0
        self.execution_errors_total: int = 0
        self.execution_duration_ms_sum: float = 0.0
        self.execution_duration_buckets: Dict[float, int] = {b: 0 for b in self._LATENCY_BUCKETS_MS}
        self.coupled_iterations_total: int = 0
        self.node_cache_hits_total: int = 0
        self.node_cache_misses_total: int = 0
        self.releases_saved_total: int = 0
        self.overrides_total: int = 0
        self.signoffs_by_role: Dict[str, int] = defaultdict(int)
        self.http_requests_by_status: Dict[str, int] = defaultdict(int)

    def record_execution(self, *, duration_ms: float, cached: int, executed: int, coupled_iters: int = 1, ok: bool = True) -> None:
        dur = max(0.0, float(duration_ms))
        with self._lock:
            self.executions_total += 1
            if not ok:
                self.execution_errors_total += 1
            self.execution_duration_ms_sum += dur
            for b in self._LATENCY_BUCKETS_MS:
                if dur <= b:
                    self.execution_duration_buckets[b] += 1
            self.node_cache_hits_total += int(cached)
            self.node_cache_misses_total += int(executed)
            self.coupled_iterations_total += max(1, int(coupled_iters))

    def record_release_saved(self) -> None:
        with self._lock:
            self.releases_saved_total += 1

    def record_signoff(self, role: str) -> None:
        with self._lock:
            self.signoffs_by_role[role.upper()] += 1

    def record_override(self) -> None:
        with self._lock:
            self.overrides_total += 1

    def record_http(self, status_code: int) -> None:
        with self._lock:
            bucket = f"{status_code // 100}xx"
            self.http_requests_by_status[bucket] += 1

    def render_prometheus(self) -> str:
        lines = [
            "# HELP aeroflow_executions_total Total DAG workflow executions",
            "# TYPE aeroflow_executions_total counter",
        ]
        with self._lock:
            lines.append(f"aeroflow_executions_total {self.executions_total}")
            lines.append("# HELP aeroflow_execution_errors_total Total failed DAG executions")
            lines.append("# TYPE aeroflow_execution_errors_total counter")
            lines.append(f"aeroflow_execution_errors_total {self.execution_errors_total}")
            lines.append("# HELP aeroflow_execution_duration_ms Execution latency histogram in milliseconds")
            lines.append("# TYPE aeroflow_execution_duration_ms histogram")
            for b in self._LATENCY_BUCKETS_MS:
                lines.append(f'aeroflow_execution_duration_ms_bucket{{le="{int(b)}"}} {self.execution_duration_buckets[b]}')
            lines.append(f'aeroflow_execution_duration_ms_bucket{{le="+Inf"}} {self.executions_total}')
            lines.append(f"aeroflow_execution_duration_ms_sum {self.execution_duration_ms_sum:.2f}")
            lines.append(f"aeroflow_execution_duration_ms_count {self.executions_total}")
            lines.append("# HELP aeroflow_coupled_iterations_total Cumulative coupled solver convergence iterations")
            lines.append("# TYPE aeroflow_coupled_iterations_total counter")
            lines.append(f"aeroflow_coupled_iterations_total {self.coupled_iterations_total}")
            lines.append("# HELP aeroflow_node_cache_hits_total Total cached DAG node resolutions")
            lines.append("# TYPE aeroflow_node_cache_hits_total counter")
            lines.append(f"aeroflow_node_cache_hits_total {self.node_cache_hits_total}")
            lines.append("# HELP aeroflow_node_cache_misses_total Total recomputed DAG nodes")
            lines.append("# TYPE aeroflow_node_cache_misses_total counter")
            lines.append(f"aeroflow_node_cache_misses_total {self.node_cache_misses_total}")
            lines.append("# HELP aeroflow_releases_saved_total Total archived OFP releases")
            lines.append("# TYPE aeroflow_releases_saved_total counter")
            lines.append(f"aeroflow_releases_saved_total {self.releases_saved_total}")
            lines.append("# HELP aeroflow_overrides_total Total Chief Dispatcher audited overrides")
            lines.append("# TYPE aeroflow_overrides_total counter")
            lines.append(f"aeroflow_overrides_total {self.overrides_total}")
            lines.append("# HELP aeroflow_signoffs_total Total Ed25519 PKI release sign-offs by role")
            lines.append("# TYPE aeroflow_signoffs_total counter")
            for role, cnt in sorted(self.signoffs_by_role.items()):
                lines.append(f'aeroflow_signoffs_total{{role="{role}"}} {cnt}')
            lines.append("# HELP aeroflow_http_requests_total HTTP responses grouped by status class")
            lines.append("# TYPE aeroflow_http_requests_total counter")
            for bkt, cnt in sorted(self.http_requests_by_status.items()):
                lines.append(f'aeroflow_http_requests_total{{status="{bkt}"}} {cnt}')

        # External provider resilience metrics (skip internal _coordination metadata key)
        resilience = get_resilience_telemetry()
        lines.append("# HELP aeroflow_provider_circuit_open 1 if provider circuit breaker is OPEN else 0")
        lines.append("# TYPE aeroflow_provider_circuit_open gauge")
        lines.append("# HELP aeroflow_provider_coalesced_total Singleflight coalesced requests per provider")
        lines.append("# TYPE aeroflow_provider_coalesced_total counter")
        for pname, snap in sorted(resilience.items()):
            if pname.startswith("_") or not isinstance(snap, dict) or "breaker" not in snap:
                continue
            is_open = 1 if snap.get("breaker", {}).get("state") == "OPEN" else 0
            coal = int(snap.get("singleflight", {}).get("coalesced", 0))
            lines.append(f'aeroflow_provider_circuit_open{{provider="{pname}"}} {is_open}')
            lines.append(f'aeroflow_provider_coalesced_total{{provider="{pname}"}} {coal}')

        return "\n".join(lines) + "\n"


METRICS = MetricsRegistry()

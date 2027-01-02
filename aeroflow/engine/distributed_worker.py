"""
High-Concurrency Stateless Distributed Compute Pool (v10.0.0).

Decouples DAG topological & coupled-solver dispatch computation from HTTP workers with two
transparent execution backends:
1. `REDIS_STREAMS` (horizontal multi-pod scaling):
   Uses Redis Streams (`XADD aeroflow:dispatch:jobs`, consumer group `aeroflow-workers`,
   `XREADGROUP`, `XACK`) and TTL-bounded result keys (`aeroflow:dispatch:result:{job_id}`)
   so stateless `python -m aeroflow.worker` pods can execute dispatch jobs concurrently.
2. `LOCAL_CONCURRENT_POOL` (standalone / automatic fallback):
   Bounded priority `ThreadPoolExecutor` (`min(16, (cpu_count or 4) * 2)` workers by default)
   with priority scheduling (`EMERGENCY_DIVERT=0`, `BLAST_RADIUS_RECOMPUTE=1`,
   `RELEASE_COMPUTE=2`, `WHATIF_DIFF=3`), backpressure queue cap, and cooperative per-job
   cancellation timeouts via `DAGExecutionEngine.execute(..., cancel_event=...)`.
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import queue
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine, ExecutionCancelledError

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

STREAM_KEY = "aeroflow:dispatch:jobs"
CONSUMER_GROUP = "aeroflow-workers"
RESULT_KEY_PREFIX = "aeroflow:dispatch:result:"
JOB_META_KEY_PREFIX = "aeroflow:dispatch:job:"
JOB_INDEX_KEY = "aeroflow:dispatch:jobs:index"

PRIORITY_LEVELS: Dict[str, int] = {
    "EMERGENCY_DIVERT": 0,
    "BLAST_RADIUS_RECOMPUTE": 1,
    "RELEASE_COMPUTE": 2,
    "WHATIF_DIFF": 3,
}

_DECISION_SEVERITY: Dict[str, int] = {
    "GO": 0,
    "CAUTION": 1,
    "NO-GO": 2,
    "NOGO": 2,
    "ERROR": 3,
    "TIMED_OUT": 3,
}


class BackpressureError(RuntimeError):
    """Raised when the bounded compute pool queue is full and cannot accept more jobs."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_priority(priority: Optional[str]) -> Tuple[str, int]:
    name = str(priority or "RELEASE_COMPUTE").strip().upper()
    if name not in PRIORITY_LEVELS:
        name = "RELEASE_COMPUTE"
    return name, PRIORITY_LEVELS[name]


def _normalize_decision(decision: Optional[str]) -> Optional[str]:
    if not decision:
        return None
    d = str(decision).strip().upper()
    if d == "NOGO":
        return "NO-GO"
    return d


def extract_workflow_summary(
    workflow: Optional[Dict[str, Any]],
    exec_result: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Extract canonical flight_no, route, decision, block_fuel_kg, and audit_hash from DAG execution output."""
    summary: Dict[str, Any] = {
        "flight_no": None,
        "dep_icao": None,
        "dest_icao": None,
        "decision": None,
        "block_fuel_kg": None,
        "trip_fuel_kg": None,
        "underload_kg": None,
        "audit_hash": None,
    }

    if isinstance(exec_result, dict):
        telemetry = exec_result.get("telemetry") or {}
        if telemetry.get("audit_hash"):
            summary["audit_hash"] = str(telemetry["audit_hash"])

        results = exec_result.get("results") or {}
        ofp_val: Optional[Dict[str, Any]] = None
        gate_decision: Optional[str] = None
        sched_val: Optional[Dict[str, Any]] = None

        for nres in results.values():
            if not isinstance(nres, dict):
                continue
            ntype = nres.get("node_type")
            if ntype == "OFPBuilder":
                val = ((nres.get("outputs") or {}).get("ofp_release") or {}).get("value")
                if isinstance(val, dict):
                    ofp_val = val
            elif ntype == "ReleaseGate" and gate_decision is None:
                ui = nres.get("ui") or {}
                comp = ((nres.get("outputs") or {}).get("compliance") or {}).get("value") or {}
                gate_decision = ui.get("decision") or comp.get("decision")
            elif ntype == "FlightSchedule" and sched_val is None:
                val = ((nres.get("outputs") or {}).get("flight_task") or {}).get("value")
                if isinstance(val, dict):
                    sched_val = val

        if ofp_val is not None:
            summary["flight_no"] = ofp_val.get("flight_no")
            summary["dep_icao"] = ofp_val.get("dep_icao")
            summary["dest_icao"] = ofp_val.get("dest_icao")
            summary["decision"] = _normalize_decision(ofp_val.get("decision"))
            summary["block_fuel_kg"] = ofp_val.get("block_fuel_kg")
            summary["trip_fuel_kg"] = ofp_val.get("trip_fuel_kg")
            summary["underload_kg"] = ofp_val.get("underload_kg")
            if ofp_val.get("audit_hash"):
                summary["audit_hash"] = str(ofp_val["audit_hash"])

        if summary["decision"] is None and gate_decision:
            summary["decision"] = _normalize_decision(gate_decision)

        if sched_val is not None:
            if not summary["flight_no"]:
                summary["flight_no"] = sched_val.get("flight_no")
            if not summary["dep_icao"] and isinstance(sched_val.get("dep"), dict):
                summary["dep_icao"] = sched_val["dep"].get("icao")
            if not summary["dest_icao"] and isinstance(sched_val.get("dest"), dict):
                summary["dest_icao"] = sched_val["dest"].get("icao")

    # Fallback: infer flight_no / dep / dest from workflow node params when execution failed early
    if isinstance(workflow, dict) and (not summary["flight_no"] or not summary["dep_icao"] or not summary["dest_icao"]):
        for node in workflow.get("nodes", []):
            if isinstance(node, dict) and node.get("type") == "FlightSchedule":
                p = node.get("params") or {}
                summary["flight_no"] = summary["flight_no"] or p.get("flight_no")
                summary["dep_icao"] = summary["dep_icao"] or p.get("dep_icao")
                summary["dest_icao"] = summary["dest_icao"] or p.get("dest_icao")
                break

    if summary["decision"] is None:
        summary["decision"] = "UNKNOWN"
    return summary


def ensure_redis_stream_group(
    redis_client: Any,
    stream_key: str = STREAM_KEY,
    group_name: str = CONSUMER_GROUP,
) -> None:
    """Idempotently execute `XGROUP CREATE <stream> <group> 0 MKSTREAM`."""
    try:
        redis_client.xgroup_create(stream_key, group_name, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc).upper():
            raise


def execute_redis_stream_job(
    redis_client: Any,
    engine: DAGExecutionEngine,
    *,
    stream_key: str,
    group_name: str,
    consumer_name: str,
    msg_id: str,
    fields: Dict[str, Any],
    result_ttl_sec: int = 3600,
    job_timeout_sec: float = 60.0,
    default_allow_live_fetch: bool = False,
) -> Dict[str, Any]:
    """
    Execute a single Redis Stream dispatch job entry, persist result & metadata with TTL,
    and `XACK` the stream entry. Used by both `aeroflow.worker` pods and `DistributedComputePool`.
    """
    job_id = str(fields.get("job_id") or f"DJOB-{uuid.uuid4().hex[:12].upper()}")
    tenant_id = str(fields.get("tenant_id") or "DEFAULT").strip().upper()
    priority_name = str(fields.get("priority_name") or "RELEASE_COMPUTE").strip().upper()
    meta_key = f"{JOB_META_KEY_PREFIX}{job_id}"
    res_key = f"{RESULT_KEY_PREFIX}{job_id}"
    started_utc = _utc_now_iso()
    t0 = time.perf_counter()

    payload_raw = fields.get("payload_json") or "{}"
    try:
        payload = json.loads(payload_raw) if isinstance(payload_raw, str) else dict(payload_raw)
    except Exception as exc:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        err_rec = {
            "job_id": job_id,
            "tenant_id": tenant_id,
            "priority": priority_name,
            "status": "FAILED",
            "backend": "REDIS_STREAMS",
            "worker_consumer": consumer_name,
            "started_utc": started_utc,
            "finished_utc": _utc_now_iso(),
            "duration_ms": duration_ms,
            "error": f"Malformed payload_json: {exc}",
        }
        redis_client.set(meta_key, json.dumps(err_rec, ensure_ascii=False), ex=result_ttl_sec)
        redis_client.set(res_key, json.dumps(err_rec, ensure_ascii=False), ex=result_ttl_sec)
        redis_client.xack(stream_key, group_name, msg_id)
        return err_rec

    workflow = payload.get("workflow")
    reference_utc = payload.get("reference_utc")
    allow_live_fetch = bool(payload.get("allow_live_fetch", default_allow_live_fetch))
    metadata = payload.get("metadata") or {}
    submitted_utc = payload.get("submitted_utc") or started_utc
    effective_timeout = max(0.5, float(payload.get("timeout_sec") or job_timeout_sec))

    running_meta = {
        "job_id": job_id,
        "tenant_id": tenant_id,
        "priority": priority_name,
        "priority_rank": PRIORITY_LEVELS.get(priority_name, 2),
        "status": "RUNNING",
        "backend": "REDIS_STREAMS",
        "worker_consumer": consumer_name,
        "submitted_utc": submitted_utc,
        "started_utc": started_utc,
        "metadata": metadata,
    }
    try:
        redis_client.set(meta_key, json.dumps(running_meta, ensure_ascii=False), ex=result_ttl_sec)
    except Exception:
        pass

    cancel_ev = threading.Event()
    timed_out_flag = threading.Event()

    def _on_timeout() -> None:
        timed_out_flag.set()
        cancel_ev.set()

    timer = threading.Timer(effective_timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    try:
        if not isinstance(workflow, dict):
            raise ValueError("Job payload missing valid 'workflow' object.")
        exec_res = engine.execute(
            workflow,
            force_recompute=bool(payload.get("force_recompute", False)),
            reference_utc=reference_utc,
            allow_live_fetch=allow_live_fetch,
            airline_id=tenant_id,
            cancel_event=cancel_ev,
        )
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        wf_summary = extract_workflow_summary(workflow, exec_res)
        final_meta = {
            **running_meta,
            "status": "COMPLETED",
            "finished_utc": _utc_now_iso(),
            "duration_ms": duration_ms,
            "decision": wf_summary["decision"],
            "flight_no": wf_summary["flight_no"],
            "dep_icao": wf_summary["dep_icao"],
            "dest_icao": wf_summary["dest_icao"],
            "block_fuel_kg": wf_summary["block_fuel_kg"],
            "audit_hash": wf_summary["audit_hash"],
            "error": None,
        }
        full_result_doc = {
            **final_meta,
            "result": exec_res,
        }
    except ExecutionCancelledError as exc:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        status = "TIMED_OUT" if timed_out_flag.is_set() else "FAILED"
        err_msg = f"Job exceeded timeout of {effective_timeout:.1f}s" if timed_out_flag.is_set() else str(exc)
        wf_summary = extract_workflow_summary(workflow if isinstance(workflow, dict) else None, None)
        final_meta = {
            **running_meta,
            "status": status,
            "finished_utc": _utc_now_iso(),
            "duration_ms": duration_ms,
            "decision": status,
            "flight_no": wf_summary["flight_no"],
            "dep_icao": wf_summary["dep_icao"],
            "dest_icao": wf_summary["dest_icao"],
            "audit_hash": None,
            "error": err_msg,
        }
        full_result_doc = {**final_meta, "result": None}
    except Exception as exc:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        wf_summary = extract_workflow_summary(workflow if isinstance(workflow, dict) else None, None)
        final_meta = {
            **running_meta,
            "status": "FAILED",
            "finished_utc": _utc_now_iso(),
            "duration_ms": duration_ms,
            "decision": "ERROR",
            "flight_no": wf_summary["flight_no"],
            "dep_icao": wf_summary["dep_icao"],
            "dest_icao": wf_summary["dest_icao"],
            "audit_hash": None,
            "error": str(exc),
        }
        full_result_doc = {**final_meta, "result": None}
    finally:
        timer.cancel()

    redis_client.set(meta_key, json.dumps(final_meta, ensure_ascii=False, default=str), ex=result_ttl_sec)
    redis_client.set(res_key, json.dumps(full_result_doc, ensure_ascii=False, default=str), ex=result_ttl_sec)
    redis_client.xack(stream_key, group_name, msg_id)
    return final_meta


class DistributedComputePool:
    """
    Transparently scales DAG workflow execution across either:
    - `REDIS_STREAMS` (multi-pod stateless worker cluster via Redis Streams)
    - `LOCAL_CONCURRENT_POOL` (bounded priority `ThreadPoolExecutor` with timeout & backpressure)
    """

    STREAM_KEY = STREAM_KEY
    CONSUMER_GROUP = CONSUMER_GROUP
    RESULT_KEY_PREFIX = RESULT_KEY_PREFIX
    JOB_META_KEY_PREFIX = JOB_META_KEY_PREFIX
    JOB_INDEX_KEY = JOB_INDEX_KEY
    PRIORITY_LEVELS = PRIORITY_LEVELS

    def __init__(
        self,
        *,
        engine: Optional[DAGExecutionEngine] = None,
        registry: Optional[NodeRegistry] = None,
        redis_url: Optional[str] = None,
        max_workers: Optional[int] = None,
        max_queue_size: int = 256,
        default_timeout_sec: float = 60.0,
        result_ttl_sec: int = 3600,
        max_retained_jobs: int = 512,
        max_stream_len: int = 10000,
    ) -> None:
        if engine is not None:
            self.engine = engine
            self.registry = engine.registry
        else:
            if registry is None:
                registry = NodeRegistry(PROJECT_ROOT)
                registry.discover()
            self.registry = registry
            self.engine = DAGExecutionEngine(self.registry, allow_live_fetch=False)

        default_workers = min(16, (os.cpu_count() or 4) * 2)
        self.max_workers = max(1, int(max_workers if max_workers is not None else default_workers))
        self.max_queue_size = max(self.max_workers, int(max_queue_size))
        self.default_timeout_sec = max(1.0, float(default_timeout_sec))
        self.result_ttl_sec = max(30, int(result_ttl_sec))
        self.max_retained_jobs = max(32, int(max_retained_jobs))
        self.max_stream_len = max(100, int(max_stream_len))

        self.redis_url = (redis_url if redis_url is not None else os.environ.get("AEROFLOW_REDIS_URL", "")).strip()
        self._redis_client: Any = None
        self.backend: str = "LOCAL_CONCURRENT_POOL"
        self._init_redis_if_available()

        self._lock = threading.RLock()
        self._seq = itertools.count()
        self._pq: "queue.PriorityQueue[Tuple[int, int, str]]" = queue.PriorityQueue(maxsize=self.max_queue_size)
        self._jobs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._work_items: Dict[str, Dict[str, Any]] = {}
        self._done_events: Dict[str, threading.Event] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="aeroflow-compute",
        )
        self._shutdown = False

        # Live runtime telemetry counters
        self._submitted_total: int = 0
        self._completed_total: int = 0
        self._failed_total: int = 0
        self._timed_out_total: int = 0
        self._in_flight: int = 0
        self._latency_ms_sum: float = 0.0
        self._latency_samples: int = 0

    def _init_redis_if_available(self) -> None:
        if not self.redis_url:
            return
        try:
            import redis as _redis_mod  # type: ignore

            client = _redis_mod.Redis.from_url(
                self.redis_url,
                socket_connect_timeout=1.5,
                socket_timeout=2.0,
                decode_responses=True,
            )
            if client.ping():
                ensure_redis_stream_group(client, self.STREAM_KEY, self.CONSUMER_GROUP)
                self._redis_client = client
                self.backend = "REDIS_STREAMS"
        except Exception:
            self._redis_client = None
            self.backend = "LOCAL_CONCURRENT_POOL"

    def _prune_jobs_locked(self) -> None:
        while len(self._jobs) > self.max_retained_jobs:
            victim = next(
                (
                    jid
                    for jid, rec in self._jobs.items()
                    if rec.get("status") in ("COMPLETED", "FAILED", "TIMED_OUT")
                ),
                None,
            )
            if victim is None:
                break
            self._jobs.pop(victim, None)
            self._done_events.pop(victim, None)

    def submit_workflow(
        self,
        workflow: Dict[str, Any],
        *,
        reference_utc: Optional[str] = None,
        allow_live_fetch: bool = False,
        tenant_id: str = "DEFAULT",
        priority: str = "RELEASE_COMPUTE",
        metadata: Optional[Dict[str, Any]] = None,
        timeout_sec: Optional[float] = None,
        force_recompute: bool = False,
    ) -> str:
        """
        Enqueue a DAG dispatch workflow for asynchronous execution.
        Returns the unique `job_id`. Raises `BackpressureError` if the local queue is full.
        """
        if self._shutdown:
            raise RuntimeError("DistributedComputePool has been shut down.")
        if not isinstance(workflow, dict) or not workflow.get("nodes"):
            raise ValueError("Workflow must be a non-empty dict containing 'nodes'.")

        prio_name, prio_rank = _normalize_priority(priority)
        tid = (tenant_id or "DEFAULT").strip().upper()
        job_id = f"DJOB-{uuid.uuid4().hex[:12].upper()}"
        submitted_utc = _utc_now_iso()
        wf_copy = copy.deepcopy(workflow)
        meta_copy = copy.deepcopy(metadata) if isinstance(metadata, dict) else {}
        job_timeout = max(0.5, float(timeout_sec if timeout_sec is not None else self.default_timeout_sec))

        base_record: Dict[str, Any] = {
            "job_id": job_id,
            "tenant_id": tid,
            "priority": prio_name,
            "priority_rank": prio_rank,
            "status": "QUEUED",
            "backend": self.backend,
            "submitted_utc": submitted_utc,
            "started_utc": None,
            "finished_utc": None,
            "duration_ms": None,
            "metadata": meta_copy,
            "flight_no": meta_copy.get("flight_no"),
            "dep_icao": meta_copy.get("dep_icao"),
            "dest_icao": meta_copy.get("dest_icao"),
            "decision": None,
            "block_fuel_kg": None,
            "audit_hash": None,
            "result": None,
            "error": None,
        }

        if self.backend == "REDIS_STREAMS" and self._redis_client is not None:
            payload = {
                "job_id": job_id,
                "workflow": wf_copy,
                "reference_utc": reference_utc,
                "allow_live_fetch": bool(allow_live_fetch),
                "tenant_id": tid,
                "priority": prio_name,
                "priority_rank": prio_rank,
                "metadata": meta_copy,
                "submitted_utc": submitted_utc,
                "timeout_sec": job_timeout,
                "force_recompute": bool(force_recompute),
            }
            meta_without_result = {k: v for k, v in base_record.items() if k != "result"}
            self._redis_client.set(
                f"{self.JOB_META_KEY_PREFIX}{job_id}",
                json.dumps(meta_without_result, ensure_ascii=False, default=str),
                ex=self.result_ttl_sec,
            )
            self._redis_client.zadd(self.JOB_INDEX_KEY, {job_id: time.time()})
            self._redis_client.zremrangebyrank(self.JOB_INDEX_KEY, 0, -(self.max_retained_jobs + 1))
            self._redis_client.xadd(
                self.STREAM_KEY,
                {
                    "job_id": job_id,
                    "priority": str(prio_rank),
                    "priority_name": prio_name,
                    "tenant_id": tid,
                    "payload_json": json.dumps(payload, ensure_ascii=False, default=str),
                },
                maxlen=self.max_stream_len,
                approximate=True,
            )
            with self._lock:
                self._submitted_total += 1
                self._prune_jobs_locked()
                self._jobs[job_id] = base_record
            return job_id

        # LOCAL_CONCURRENT_POOL: bounded priority queue + ThreadPoolExecutor
        done_ev = threading.Event()
        work_item = {
            "job_id": job_id,
            "workflow": wf_copy,
            "reference_utc": reference_utc,
            "allow_live_fetch": bool(allow_live_fetch),
            "tenant_id": tid,
            "timeout_sec": job_timeout,
            "force_recompute": bool(force_recompute),
        }
        seq_no = next(self._seq)
        with self._lock:
            try:
                self._pq.put_nowait((prio_rank, seq_no, job_id))
            except queue.Full as exc:
                raise BackpressureError(
                    f"Compute pool backpressure queue full (max_queue_size={self.max_queue_size})."
                ) from exc
            self._prune_jobs_locked()
            self._jobs[job_id] = base_record
            self._work_items[job_id] = work_item
            self._done_events[job_id] = done_ev
            self._submitted_total += 1

        self._executor.submit(self._run_next_prioritized_job)
        return job_id

    def _run_next_prioritized_job(self) -> None:
        try:
            _, _, job_id = self._pq.get_nowait()
        except queue.Empty:
            return

        with self._lock:
            work = self._work_items.pop(job_id, None)
            done_ev = self._done_events.get(job_id)
            rec = self._jobs.get(job_id)
            if work is None or rec is None:
                if done_ev is not None:
                    done_ev.set()
                return
            rec["status"] = "RUNNING"
            rec["started_utc"] = _utc_now_iso()
            self._in_flight += 1

        t0 = time.perf_counter()
        cancel_ev = threading.Event()
        timed_out_flag = threading.Event()

        def _on_timeout() -> None:
            timed_out_flag.set()
            cancel_ev.set()

        timer = threading.Timer(work["timeout_sec"], _on_timeout)
        timer.daemon = True
        timer.start()

        status = "COMPLETED"
        exec_res: Optional[Dict[str, Any]] = None
        err_msg: Optional[str] = None
        wf_summary: Dict[str, Any] = {}

        try:
            exec_res = self.engine.execute(
                work["workflow"],
                force_recompute=work["force_recompute"],
                reference_utc=work["reference_utc"],
                allow_live_fetch=work["allow_live_fetch"],
                airline_id=work["tenant_id"],
                cancel_event=cancel_ev,
            )
            wf_summary = extract_workflow_summary(work["workflow"], exec_res)
        except ExecutionCancelledError as exc:
            status = "TIMED_OUT" if timed_out_flag.is_set() else "FAILED"
            err_msg = (
                f"Job exceeded timeout of {work['timeout_sec']:.1f}s"
                if timed_out_flag.is_set()
                else str(exc)
            )
            wf_summary = extract_workflow_summary(work["workflow"], None)
            wf_summary["decision"] = status
        except Exception as exc:
            status = "FAILED"
            err_msg = str(exc)
            wf_summary = extract_workflow_summary(work["workflow"], None)
            wf_summary["decision"] = "ERROR"
        finally:
            timer.cancel()
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
                self._latency_ms_sum += duration_ms
                self._latency_samples += 1
                if status == "COMPLETED":
                    self._completed_total += 1
                else:
                    self._failed_total += 1
                    if status == "TIMED_OUT":
                        self._timed_out_total += 1

                rec = self._jobs.get(job_id)
                if rec is not None:
                    rec["status"] = status
                    rec["finished_utc"] = _utc_now_iso()
                    rec["duration_ms"] = duration_ms
                    rec["flight_no"] = wf_summary.get("flight_no") or rec.get("flight_no")
                    rec["dep_icao"] = wf_summary.get("dep_icao") or rec.get("dep_icao")
                    rec["dest_icao"] = wf_summary.get("dest_icao") or rec.get("dest_icao")
                    rec["decision"] = wf_summary.get("decision")
                    rec["block_fuel_kg"] = wf_summary.get("block_fuel_kg")
                    rec["audit_hash"] = wf_summary.get("audit_hash")
                    rec["result"] = exec_res
                    rec["error"] = err_msg
                if done_ev is not None:
                    done_ev.set()

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Fetch full job status & execution result by `job_id`."""
        jid = str(job_id or "").strip()
        if not jid:
            return None

        if self.backend == "REDIS_STREAMS" and self._redis_client is not None:
            try:
                raw_res = self._redis_client.get(f"{self.RESULT_KEY_PREFIX}{jid}")
                if raw_res:
                    return json.loads(raw_res)
                raw_meta = self._redis_client.get(f"{self.JOB_META_KEY_PREFIX}{jid}")
                if raw_meta:
                    doc = json.loads(raw_meta)
                    doc.setdefault("result", None)
                    return doc
            except Exception:
                pass

        with self._lock:
            rec = self._jobs.get(jid)
            if rec is None:
                return None
            return copy.deepcopy(rec)

    def wait_for_job(self, job_id: str, timeout_sec: float = 30.0) -> Optional[Dict[str, Any]]:
        """Block until `job_id` completes, fails, or `timeout_sec` elapses."""
        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        if self.backend == "REDIS_STREAMS" and self._redis_client is not None:
            poll_interval = 0.025
            while True:
                job = self.get_job(job_id)
                if job is not None and job.get("status") in ("COMPLETED", "FAILED", "TIMED_OUT"):
                    return job
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return job
                time.sleep(min(poll_interval, remaining))
                poll_interval = min(0.15, poll_interval * 1.25)

        with self._lock:
            done_ev = self._done_events.get(job_id)
        if done_ev is not None:
            done_ev.wait(timeout=max(0.0, deadline - time.monotonic()))
        return self.get_job(job_id)

    def list_jobs(self, limit: int = 50, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return newest jobs (metadata summaries without full DAG node payloads), optionally filtered by tenant."""
        cap = max(1, min(500, int(limit)))
        tid_filter = tenant_id.strip().upper() if tenant_id else None

        if self.backend == "REDIS_STREAMS" and self._redis_client is not None:
            try:
                job_ids = self._redis_client.zrevrange(self.JOB_INDEX_KEY, 0, cap * 3 - 1)
                items: List[Dict[str, Any]] = []
                for jid in job_ids:
                    raw_meta = self._redis_client.get(f"{self.JOB_META_KEY_PREFIX}{jid}")
                    if not raw_meta:
                        continue
                    doc = json.loads(raw_meta)
                    if tid_filter and str(doc.get("tenant_id") or "").upper() != tid_filter:
                        continue
                    items.append(doc)
                    if len(items) >= cap:
                        break
                return items
            except Exception:
                pass

        with self._lock:
            out: List[Dict[str, Any]] = []
            for rec in reversed(list(self._jobs.values())):
                if tid_filter and str(rec.get("tenant_id") or "").upper() != tid_filter:
                    continue
                compact = {k: copy.deepcopy(v) for k, v in rec.items() if k != "result"}
                out.append(compact)
                if len(out) >= cap:
                    break
            return out

    def execute_batch_recompute(
        self,
        items: List[Dict[str, Any]],
        *,
        allow_live_fetch: bool = False,
        reference_utc: Optional[str] = None,
        timeout_sec: float = 30.0,
    ) -> Dict[str, Any]:
        """
        Execute N affected flights concurrently across the compute pool (e.g. storm/NOTAM/MEL
        blast-radius recomputation) and return per-flight old-vs-new decision diffs, elapsed_ms,
        throughput (`flights_per_sec`), and batch summary (`go_count`, `caution_count`,
        `nogo_count`, `changed_decisions`).
        """
        started = time.perf_counter()
        batch_timeout = max(0.5, float(timeout_sec))
        deadline = started + batch_timeout

        if not items:
            return {
                "ok": True,
                "backend": self.backend,
                "total_flights": 0,
                "elapsed_ms": 0.0,
                "flights_per_sec": 0.0,
                "results": [],
                "summary": {
                    "total_flights": 0,
                    "completed_count": 0,
                    "failed_count": 0,
                    "go_count": 0,
                    "caution_count": 0,
                    "nogo_count": 0,
                    "changed_decisions": 0,
                    "escalated_count": 0,
                    "changed_flight_nos": [],
                },
            }

        # Submit all items concurrently first
        submitted: List[Tuple[int, Dict[str, Any], Optional[str], Optional[str]]] = []
        for idx, item in enumerate(items):
            wf = item.get("workflow")
            tid = str(item.get("tenant_id") or item.get("airline_id") or "DEFAULT").strip().upper()
            prio = str(item.get("priority") or "BLAST_RADIUS_RECOMPUTE").strip().upper()
            item_ref = item.get("reference_utc") or reference_utc
            meta = dict(item.get("metadata") or {})
            if item.get("flight_no"):
                meta.setdefault("flight_no", item["flight_no"])
            if item.get("release_id"):
                meta.setdefault("release_id", item["release_id"])
            try:
                jid = self.submit_workflow(
                    wf,
                    reference_utc=item_ref,
                    allow_live_fetch=bool(item.get("allow_live_fetch", allow_live_fetch)),
                    tenant_id=tid,
                    priority=prio,
                    metadata=meta,
                    timeout_sec=batch_timeout,
                    force_recompute=bool(item.get("force_recompute", False)),
                )
                submitted.append((idx, item, jid, None))
            except Exception as exc:
                submitted.append((idx, item, None, str(exc)))

        # Collect results concurrently up to batch deadline
        per_flight_results: List[Dict[str, Any]] = []
        go_count = 0
        caution_count = 0
        nogo_count = 0
        completed_count = 0
        failed_count = 0
        changed_decisions = 0
        escalated_count = 0
        changed_flight_nos: List[str] = []

        for idx, item, jid, submit_err in submitted:
            old_decision = _normalize_decision(
                item.get("old_decision")
                or item.get("previous_decision")
                or item.get("baseline_decision")
            )
            old_fuel = item.get("old_block_fuel_kg", item.get("previous_block_fuel_kg"))
            release_id = item.get("release_id")
            tenant_id = str(item.get("tenant_id") or item.get("airline_id") or "DEFAULT").strip().upper()

            if submit_err is not None or jid is None:
                failed_count += 1
                wf_sum = extract_workflow_summary(item.get("workflow"), None)
                fno = item.get("flight_no") or wf_sum["flight_no"] or f"FLIGHT-{idx + 1}"
                per_flight_results.append(
                    {
                        "index": idx,
                        "job_id": None,
                        "release_id": release_id,
                        "flight_no": fno,
                        "dep_icao": item.get("dep_icao") or wf_sum["dep_icao"],
                        "dest_icao": item.get("dest_icao") or wf_sum["dest_icao"],
                        "tenant_id": tenant_id,
                        "ok": False,
                        "status": "FAILED",
                        "old_decision": old_decision,
                        "new_decision": "ERROR",
                        "decision_changed": bool(old_decision and old_decision != "ERROR"),
                        "severity_escalated": True if old_decision in ("GO", "CAUTION", "NO-GO") else False,
                        "old_block_fuel_kg": old_fuel,
                        "new_block_fuel_kg": None,
                        "fuel_delta_kg": None,
                        "audit_hash": None,
                        "duration_ms": 0.0,
                        "error": submit_err or "Failed to submit job.",
                    }
                )
                continue

            remaining = max(0.01, deadline - time.perf_counter())
            job_doc = self.wait_for_job(jid, timeout_sec=remaining)
            if job_doc is None or job_doc.get("status") not in ("COMPLETED", "FAILED", "TIMED_OUT"):
                failed_count += 1
                wf_sum = extract_workflow_summary(item.get("workflow"), None)
                fno = item.get("flight_no") or wf_sum["flight_no"] or f"FLIGHT-{idx + 1}"
                per_flight_results.append(
                    {
                        "index": idx,
                        "job_id": jid,
                        "release_id": release_id,
                        "flight_no": fno,
                        "dep_icao": item.get("dep_icao") or wf_sum["dep_icao"],
                        "dest_icao": item.get("dest_icao") or wf_sum["dest_icao"],
                        "tenant_id": tenant_id,
                        "ok": False,
                        "status": "TIMED_OUT",
                        "old_decision": old_decision,
                        "new_decision": "TIMED_OUT",
                        "decision_changed": bool(old_decision and old_decision != "TIMED_OUT"),
                        "severity_escalated": True if old_decision in ("GO", "CAUTION", "NO-GO") else False,
                        "old_block_fuel_kg": old_fuel,
                        "new_block_fuel_kg": None,
                        "fuel_delta_kg": None,
                        "audit_hash": None,
                        "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                        "error": f"Batch wait exceeded {batch_timeout:.1f}s timeout.",
                    }
                )
                continue

            job_ok = job_doc.get("status") == "COMPLETED"
            new_decision = _normalize_decision(job_doc.get("decision")) or ("UNKNOWN" if job_ok else "ERROR")
            fno = item.get("flight_no") or job_doc.get("flight_no") or f"FLIGHT-{idx + 1}"
            new_fuel = job_doc.get("block_fuel_kg")
            fuel_delta: Optional[float] = None
            if old_fuel is not None and new_fuel is not None:
                try:
                    fuel_delta = round(float(new_fuel) - float(old_fuel), 1)
                except (ValueError, TypeError):
                    fuel_delta = None

            if job_ok:
                completed_count += 1
                if new_decision == "GO":
                    go_count += 1
                elif new_decision == "CAUTION":
                    caution_count += 1
                elif new_decision == "NO-GO":
                    nogo_count += 1
            else:
                failed_count += 1

            dec_changed = bool(old_decision is not None and new_decision != old_decision)
            sev_escalated = bool(
                old_decision is not None
                and _DECISION_SEVERITY.get(new_decision, 0) > _DECISION_SEVERITY.get(old_decision, 0)
            )
            if dec_changed:
                changed_decisions += 1
                changed_flight_nos.append(str(fno))
            if sev_escalated:
                escalated_count += 1

            per_flight_results.append(
                {
                    "index": idx,
                    "job_id": jid,
                    "release_id": release_id,
                    "flight_no": fno,
                    "dep_icao": item.get("dep_icao") or job_doc.get("dep_icao"),
                    "dest_icao": item.get("dest_icao") or job_doc.get("dest_icao"),
                    "tenant_id": tenant_id,
                    "ok": job_ok,
                    "status": job_doc.get("status"),
                    "old_decision": old_decision,
                    "new_decision": new_decision,
                    "decision_changed": dec_changed,
                    "severity_escalated": sev_escalated,
                    "old_block_fuel_kg": old_fuel,
                    "new_block_fuel_kg": new_fuel,
                    "fuel_delta_kg": fuel_delta,
                    "audit_hash": job_doc.get("audit_hash"),
                    "duration_ms": job_doc.get("duration_ms"),
                    "error": job_doc.get("error"),
                }
            )

        elapsed_sec = max(1e-6, time.perf_counter() - started)
        elapsed_ms = round(elapsed_sec * 1000.0, 2)
        flights_per_sec = round(len(items) / elapsed_sec, 2)

        return {
            "ok": failed_count == 0,
            "backend": self.backend,
            "total_flights": len(items),
            "elapsed_ms": elapsed_ms,
            "flights_per_sec": flights_per_sec,
            "results": per_flight_results,
            "summary": {
                "total_flights": len(items),
                "completed_count": completed_count,
                "failed_count": failed_count,
                "go_count": go_count,
                "caution_count": caution_count,
                "nogo_count": nogo_count,
                "changed_decisions": changed_decisions,
                "escalated_count": escalated_count,
                "changed_flight_nos": changed_flight_nos,
            },
        }

    def stats(self) -> Dict[str, Any]:
        """Return live pool backend mode, worker capacity, throughput counters, latency, and in-flight depth."""
        with self._lock:
            avg_ms = (
                round(self._latency_ms_sum / self._latency_samples, 2)
                if self._latency_samples > 0
                else 0.0
            )
            return {
                "backend": self.backend,
                "mode": self.backend,
                "redis_configured": bool(self.redis_url),
                "redis_connected": bool(self.backend == "REDIS_STREAMS" and self._redis_client is not None),
                "stream_key": self.STREAM_KEY,
                "consumer_group": self.CONSUMER_GROUP,
                "max_workers": self.max_workers,
                "max_queue_size": self.max_queue_size,
                "submitted_total": self._submitted_total,
                "completed_total": self._completed_total,
                "failed_total": self._failed_total,
                "timed_out_total": self._timed_out_total,
                "avg_latency_ms": avg_ms,
                "in_flight": self._in_flight,
                "queued_depth": self._pq.qsize(),
                "retained_jobs": len(self._jobs),
            }

    def shutdown(self, wait: bool = True) -> None:
        self._shutdown = True
        self._executor.shutdown(wait=wait)


_DEFAULT_POOL_LOCK = threading.Lock()
_DEFAULT_COMPUTE_POOL: Optional[DistributedComputePool] = None


def get_default_compute_pool(
    *,
    engine: Optional[DAGExecutionEngine] = None,
    redis_url: Optional[str] = None,
) -> DistributedComputePool:
    """Lazy singleton accessor for the default `DistributedComputePool`."""
    global _DEFAULT_COMPUTE_POOL
    with _DEFAULT_POOL_LOCK:
        if _DEFAULT_COMPUTE_POOL is None:
            _DEFAULT_COMPUTE_POOL = DistributedComputePool(engine=engine, redis_url=redis_url)
        return _DEFAULT_COMPUTE_POOL

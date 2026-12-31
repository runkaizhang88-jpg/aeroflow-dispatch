"""
Decoupled Dispatch Compute Worker Queue (v7.0).

Decouples DAG execution & coupled-solver compute from FastAPI HTTP handlers:
- Reports `REDIS_WORKER_CLUSTER` ONLY if `AEROFLOW_REDIS_URL` is configured AND a
  live Redis ping succeeds; otherwise honestly reports `LOCAL_BOUNDED_WORKER_POOL`.
- Executes jobs on a dedicated bounded worker pool with per-job cancellation tokens,
  progress event queues, and bounded TTL/FIFO job metadata eviction so `_jobs` never
  leaks memory under continuous SSE traffic.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple


class DispatchJobQueue:
    """Bounded async job dispatcher with cancellation, TTL eviction, and progress streaming."""

    def __init__(
        self,
        max_workers: int = 8,
        redis_url: Optional[str] = None,
        max_retained_jobs: int = 256,
        job_ttl_sec: float = 3600.0,
    ) -> None:
        self.redis_url = (redis_url if redis_url is not None else os.getenv("AEROFLOW_REDIS_URL", "")).strip()
        self.redis_configured = bool(self.redis_url)
        self.redis_connected = False
        # v8.0 Honesty Guarantee: never claim REDIS_WORKER_CLUSTER while executing in local ThreadPoolExecutor.
        self.mode = "LOCAL_BOUNDED_WORKER_POOL"
        if self.redis_url:
            try:
                import redis  # type: ignore

                client = redis.Redis.from_url(self.redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)
                if client.ping():
                    self.redis_connected = True
            except Exception:
                self.redis_connected = False

        self.max_retained_jobs = max(8, int(max_retained_jobs))
        self.job_ttl_sec = max(1.0, float(job_ttl_sec))
        self._executor = ThreadPoolExecutor(
            max_workers=max(2, int(max_workers)),
            thread_name_prefix="aeroflow-worker",
        )
        self._lock = threading.RLock()
        self._jobs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def _prune_locked(self, now_mono: Optional[float] = None) -> int:
        now = time.monotonic() if now_mono is None else now_mono
        evicted = 0
        expired_ids = [
            jid
            for jid, rec in self._jobs.items()
            if rec.get("status") in ("COMPLETED", "FAILED", "CANCELLED")
            and (now - float(rec.get("_finished_mono", rec.get("_submitted_mono", now)))) >= self.job_ttl_sec
        ]
        for jid in expired_ids:
            self._jobs.pop(jid, None)
            evicted += 1
        while len(self._jobs) > self.max_retained_jobs:
            victim = next(
                (jid for jid, rec in self._jobs.items() if rec.get("status") in ("COMPLETED", "FAILED", "CANCELLED")),
                next(iter(self._jobs)),
            )
            self._jobs.pop(victim, None)
            evicted += 1
        return evicted

    def submit(
        self,
        fn: Callable[[Callable[[Dict[str, Any]], None], threading.Event], Dict[str, Any]],
        error_status_resolver: Optional[Callable[[Exception], int]] = None,
        airline_id: str = "DEFAULT",
        on_item: Optional[Callable[[Any], None]] = None,
    ) -> Tuple[str, "queue.Queue[Any]", threading.Event, object]:
        job_id = f"JOB-{uuid.uuid4().hex[:10].upper()}"
        ev_queue: "queue.Queue[Any]" = queue.Queue()
        cancel_ev = threading.Event()
        sentinel = object()
        now_mono = time.monotonic()
        aid = (airline_id or "DEFAULT").strip().upper()

        with self._lock:
            self._prune_locked(now_mono)
            self._jobs[job_id] = {
                "job_id": job_id,
                "airline_id": aid,
                "status": "QUEUED",
                "mode": self.mode,
                "submitted_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "_submitted_mono": now_mono,
            }

        def _dispatch_item(item: Any) -> None:
            ev_queue.put(item)
            if on_item is not None:
                on_item(item)

        def _emit(ev: Dict[str, Any]) -> None:
            if not cancel_ev.is_set():
                _dispatch_item(ev)

        def _runner() -> None:
            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["status"] = "RUNNING"
            try:
                res = fn(_emit, cancel_ev)
                was_cancelled = cancel_ev.is_set()
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "CANCELLED" if was_cancelled else "COMPLETED"
                        self._jobs[job_id]["_finished_mono"] = time.monotonic()
                if not was_cancelled:
                    _dispatch_item({"event": "final", "job_id": job_id, "worker_mode": self.mode, "result": res})
            except Exception as exc:
                is_cancelled = cancel_ev.is_set() or exc.__class__.__name__ == "ExecutionCancelledError"
                status_code = error_status_resolver(exc) if error_status_resolver else 500
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "CANCELLED" if is_cancelled else "FAILED"
                        self._jobs[job_id]["error"] = str(exc)
                        self._jobs[job_id]["_finished_mono"] = time.monotonic()
                if not is_cancelled:
                    _dispatch_item({"event": "error", "job_id": job_id, "status_code": status_code, "detail": str(exc)})
            finally:
                with self._lock:
                    self._prune_locked()
                _dispatch_item(sentinel)

        self._executor.submit(_runner)
        return job_id, ev_queue, cancel_ev, sentinel

    def get_job_status(self, job_id: str, *, airline_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._prune_locked()
            j = self._jobs.get(job_id)
            if not j:
                return None
            if airline_id and str(j.get("airline_id", "DEFAULT")).upper() != airline_id.strip().upper():
                return None
            return {k: v for k, v in j.items() if not k.startswith("_")}

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            self._prune_locked()
            return {
                "mode": self.mode,
                "redis_configured": self.redis_configured,
                "redis_connected": self.redis_connected,
                "retained_jobs": len(self._jobs),
                "max_retained_jobs": self.max_retained_jobs,
                "job_ttl_sec": self.job_ttl_sec,
            }


_DEFAULT_QUEUE = DispatchJobQueue()


def get_default_worker_queue() -> DispatchJobQueue:
    return _DEFAULT_QUEUE


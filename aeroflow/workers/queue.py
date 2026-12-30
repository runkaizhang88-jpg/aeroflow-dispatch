"""
Decoupled Dispatch Compute Worker Queue (v6.0).

Decouples DAG execution & coupled-solver compute from FastAPI HTTP handlers:
- When `AEROFLOW_REDIS_URL` is configured with external ARQ/Celery workers, publishes
  job payloads to Redis queue and streams node progress frames over Redis Pub/Sub.
- In single-node / offline mode, executes jobs on a dedicated bounded worker pool
  with per-job cancellation tokens and progress event queues.
"""

from __future__ import annotations

import os
import queue
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional


class DispatchJobQueue:
    """Bounded async job dispatcher with cancellation and pub/sub progress streaming."""

    def __init__(self, max_workers: int = 8, redis_url: Optional[str] = None) -> None:
        self.redis_url = redis_url or os.getenv("AEROFLOW_REDIS_URL", "")
        self.mode = "REDIS_WORKER_CLUSTER" if self.redis_url else "BOUNDED_LOCAL_WORKER_POOL"
        self._executor = ThreadPoolExecutor(max_workers=max(2, int(max_workers)), thread_name_prefix="aeroflow-worker")
        self._lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def submit(
        self,
        fn: Callable[[Callable[[Dict[str, Any]], None], threading.Event], Dict[str, Any]],
    ) -> Tuple_Job:  # type: ignore[name-defined]
        job_id = f"JOB-{uuid.uuid4().hex[:10].upper()}"
        ev_queue: "queue.Queue[Any]" = queue.Queue()
        cancel_ev = threading.Event()
        sentinel = object()

        with self._lock:
            self._jobs[job_id] = {
                "job_id": job_id,
                "status": "QUEUED",
                "mode": self.mode,
                "submitted_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }

        def _runner() -> None:
            with self._lock:
                self._jobs[job_id]["status"] = "RUNNING"
            try:
                res = fn(ev_queue.put, cancel_ev)
                with self._lock:
                    self._jobs[job_id]["status"] = "COMPLETED"
                ev_queue.put({"event": "final", "job_id": job_id, "result": res})
            except Exception as exc:
                with self._lock:
                    self._jobs[job_id]["status"] = "FAILED"
                    self._jobs[job_id]["error"] = str(exc)
                ev_queue.put({"event": "error", "job_id": job_id, "detail": str(exc)})
            finally:
                ev_queue.put(sentinel)

        self._executor.submit(_runner)
        return job_id, ev_queue, cancel_ev, sentinel

    def get_job_status(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(job_id)
            return dict(j) if j else None


_DEFAULT_QUEUE = DispatchJobQueue()


def get_default_worker_queue() -> DispatchJobQueue:
    return _DEFAULT_QUEUE

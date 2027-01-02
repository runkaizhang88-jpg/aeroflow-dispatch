"""
AeroFlow Dispatch Stateless Horizontally-Scalable Worker Daemon CLI (v10.0.0).

Usage:
    python -m aeroflow.worker
    python -m aeroflow.worker --redis-url redis://127.0.0.1:6379/0 --concurrency 8
    python -m aeroflow.worker --once
    python -m aeroflow.worker --healthcheck

Connects to `AEROFLOW_REDIS_URL` via Redis Streams (`XGROUP CREATE ... MKSTREAM` +
`XREADGROUP` + `XACK`), executes queued DAG dispatch workflows with deterministic
code-hash-pinned `NodeRegistry`, stores results to `aeroflow:dispatch:result:{job_id}`
with TTL, and handles `SIGTERM`/`SIGINT` for zero-drop graceful shutdown in Kubernetes.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.engine.distributed_worker import (
    CONSUMER_GROUP,
    PROJECT_ROOT,
    STREAM_KEY,
    ensure_redis_stream_group,
    execute_redis_stream_job,
)
from aeroflow.engine.registry import NodeRegistry
from aeroflow.engine.runner import DAGExecutionEngine


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(level: str, event: str, **fields: Any) -> None:
    record = {"ts_utc": _utc_now(), "level": level.upper(), "event": event, **fields}
    sys.stderr.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    sys.stderr.flush()


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _default_consumer_name() -> str:
    host = socket.gethostname() or "worker"
    return f"{host}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


class StatelessDispatchWorker:
    """Stateless Redis Streams DAG worker pod with bounded concurrency and graceful shutdown."""

    def __init__(
        self,
        *,
        redis_url: str,
        stream_key: str = STREAM_KEY,
        group_name: str = CONSUMER_GROUP,
        consumer_name: Optional[str] = None,
        concurrency: int = 4,
        block_ms: int = 2000,
        batch_size: int = 4,
        result_ttl_sec: int = 3600,
        job_timeout_sec: float = 60.0,
        allow_live_fetch: bool = False,
        project_root: Path = PROJECT_ROOT,
        redis_client: Any = None,
    ) -> None:
        self.redis_url = (redis_url or "").strip()
        self.stream_key = stream_key
        self.group_name = group_name
        self.consumer_name = consumer_name or _default_consumer_name()
        self.concurrency = max(1, int(concurrency))
        self.block_ms = max(50, int(block_ms))
        self.batch_size = max(1, int(batch_size))
        self.result_ttl_sec = max(30, int(result_ttl_sec))
        self.job_timeout_sec = max(1.0, float(job_timeout_sec))
        self.allow_live_fetch = bool(allow_live_fetch)
        self.project_root = project_root

        self.registry = NodeRegistry(self.project_root)
        self.registry.discover()
        self.engine = DAGExecutionEngine(self.registry, allow_live_fetch=self.allow_live_fetch)

        self._redis_client: Any = redis_client
        self._stop_event = threading.Event()
        self._started_mono = time.monotonic()
        self._processed = 0
        self._succeeded = 0
        self._failed = 0
        self._stats_lock = threading.Lock()

    def connect_redis(self) -> Any:
        if self._redis_client is not None:
            return self._redis_client
        if not self.redis_url:
            raise RuntimeError("AEROFLOW_REDIS_URL (or --redis-url) is required to run the worker daemon.")
        try:
            import redis as _redis_mod  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "Python package 'redis' is not installed. Install `redis>=5.0` to run Redis Streams worker pods."
            ) from exc

        socket_timeout = max(5.0, (self.block_ms / 1000.0) + 3.0)
        client = _redis_mod.Redis.from_url(
            self.redis_url,
            socket_connect_timeout=3.0,
            socket_timeout=socket_timeout,
            decode_responses=True,
        )
        if not client.ping():
            raise RuntimeError(f"Redis PING failed for {self.redis_url}")
        self._redis_client = client
        return client

    def healthcheck(self) -> Tuple[bool, Dict[str, Any]]:
        """Run stateless pod liveness/readiness check (node registry, engine, and optional Redis ping)."""
        schema = self.registry.schemas()
        plugin_errors = schema.get("errors") or []
        plugins_loaded = len(schema.get("nodes") or [])
        manifest = self.registry.get_code_manifest()

        redis_configured = bool(self.redis_url or self._redis_client is not None)
        redis_connected = False
        redis_error: Optional[str] = None
        if redis_configured:
            try:
                client = self.connect_redis()
                redis_connected = bool(client.ping())
            except Exception as exc:
                redis_connected = False
                redis_error = str(exc)

        registry_ok = plugins_loaded > 0 and len(plugin_errors) == 0
        ok = registry_ok and (not redis_configured or redis_connected)
        report: Dict[str, Any] = {
            "ok": ok,
            "status": "healthy" if ok else "unhealthy",
            "consumer": self.consumer_name,
            "stream_key": self.stream_key,
            "consumer_group": self.group_name,
            "concurrency": self.concurrency,
            "plugins_loaded": plugins_loaded,
            "plugin_errors": len(plugin_errors),
            "kernel_sha256": manifest.get("kernel_sha256", ""),
            "aeroflow_version": manifest.get("aeroflow_version", ""),
            "redis_configured": redis_configured,
            "redis_connected": redis_connected,
            "redis_error": redis_error,
            "ts_utc": _utc_now(),
        }
        return ok, report

    def request_shutdown(self, signum: Optional[int] = None) -> None:
        if not self._stop_event.is_set():
            _log(
                "info",
                "worker_shutdown_requested",
                consumer=self.consumer_name,
                signal=signum,
            )
            self._stop_event.set()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handler(signum: int, _frame: Any) -> None:
            self.request_shutdown(signum=signum)

        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)

    def _process_entry(self, client: Any, msg_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        meta = execute_redis_stream_job(
            client,
            self.engine,
            stream_key=self.stream_key,
            group_name=self.group_name,
            consumer_name=self.consumer_name,
            msg_id=msg_id,
            fields=fields,
            result_ttl_sec=self.result_ttl_sec,
            job_timeout_sec=self.job_timeout_sec,
            default_allow_live_fetch=self.allow_live_fetch,
        )
        with self._stats_lock:
            self._processed += 1
            if meta.get("status") == "COMPLETED":
                self._succeeded += 1
            else:
                self._failed += 1
        _log(
            "info" if meta.get("status") == "COMPLETED" else "warning",
            "job_finished",
            consumer=self.consumer_name,
            msg_id=msg_id,
            job_id=meta.get("job_id"),
            status=meta.get("status"),
            decision=meta.get("decision"),
            duration_ms=meta.get("duration_ms"),
            error=meta.get("error"),
        )
        return meta

    def _read_and_dispatch(
        self,
        client: Any,
        executor: ThreadPoolExecutor,
        *,
        stream_id: str,
        block_ms: Optional[int],
    ) -> int:
        """Read one batch from Redis Streams via `XREADGROUP`, sort by priority, and execute."""
        kwargs: Dict[str, Any] = {
            "groupname": self.group_name,
            "consumername": self.consumer_name,
            "streams": {self.stream_key: stream_id},
            "count": self.batch_size,
        }
        if block_ms is not None:
            kwargs["block"] = block_ms

        raw_batches = client.xreadgroup(**kwargs)
        if not raw_batches:
            return 0

        entries: List[Tuple[str, Dict[str, Any]]] = []
        for _stream, msg_list in raw_batches:
            for msg_id, fields in msg_list:
                entries.append((str(msg_id), dict(fields or {})))
        if not entries:
            return 0

        # Prioritize EMERGENCY_DIVERT (0) -> BLAST_RADIUS_RECOMPUTE (1) -> RELEASE_COMPUTE (2) -> WHATIF_DIFF (3)
        def _prio_key(item: Tuple[str, Dict[str, Any]]) -> int:
            try:
                return int(item[1].get("priority", 2))
            except (ValueError, TypeError):
                return 2

        entries.sort(key=_prio_key)

        if self.concurrency == 1 or len(entries) == 1:
            for msg_id, fields in entries:
                self._process_entry(client, msg_id, fields)
            return len(entries)

        futures: List[Future[Dict[str, Any]]] = [
            executor.submit(self._process_entry, client, msg_id, fields)
            for msg_id, fields in entries
        ]
        wait(futures)
        return len(entries)

    def run(self, *, once: bool = False) -> Dict[str, Any]:
        """Start the Redis Streams consumer loop until SIGTERM/SIGINT (or one poll cycle if `once=True`)."""
        self._install_signal_handlers()
        client = self.connect_redis()
        ensure_redis_stream_group(client, self.stream_key, self.group_name)

        _log(
            "info",
            "worker_started",
            consumer=self.consumer_name,
            stream_key=self.stream_key,
            consumer_group=self.group_name,
            concurrency=self.concurrency,
            once=once,
            kernel_sha256=self.registry.get_code_manifest().get("kernel_sha256", "")[:16],
        )

        executor = ThreadPoolExecutor(
            max_workers=self.concurrency,
            thread_name_prefix="aeroflow-pod-worker",
        )
        try:
            # Step 1: Drain any unacknowledged pending entries previously claimed by this consumer
            if not self._stop_event.is_set():
                try:
                    self._read_and_dispatch(client, executor, stream_id="0-0", block_ms=None)
                except Exception as exc:
                    _log("warning", "pending_drain_error", consumer=self.consumer_name, error=str(exc))

            # Step 2: Main XREADGROUP consumer loop
            while not self._stop_event.is_set():
                try:
                    self._read_and_dispatch(
                        client,
                        executor,
                        stream_id=">",
                        block_ms=min(self.block_ms, 500) if once else self.block_ms,
                    )
                except KeyboardInterrupt:
                    self.request_shutdown(signum=signal.SIGINT)
                    break
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    _log("error", "xreadgroup_error", consumer=self.consumer_name, error=str(exc))
                    if once:
                        raise
                    self._stop_event.wait(timeout=1.0)
                if once:
                    break
        finally:
            executor.shutdown(wait=True)
            try:
                if hasattr(client, "close"):
                    client.close()
            except Exception:
                pass

        uptime_sec = round(time.monotonic() - self._started_mono, 2)
        with self._stats_lock:
            summary = {
                "ok": True,
                "consumer": self.consumer_name,
                "stream_key": self.stream_key,
                "consumer_group": self.group_name,
                "processed": self._processed,
                "succeeded": self._succeeded,
                "failed": self._failed,
                "uptime_sec": uptime_sec,
            }
        _log("info", "worker_stopped", **summary)
        return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aeroflow.worker",
        description="AeroFlow Dispatch Stateless Redis Streams Compute Worker Pod (v10.0.0)",
    )
    parser.add_argument(
        "--redis-url",
        default=os.environ.get("AEROFLOW_REDIS_URL", ""),
        help="Redis connection URL (defaults to AEROFLOW_REDIS_URL env var).",
    )
    parser.add_argument(
        "--stream",
        default=os.environ.get("AEROFLOW_WORKER_STREAM", STREAM_KEY),
        help=f"Redis Stream key (default: {STREAM_KEY}).",
    )
    parser.add_argument(
        "--group",
        default=os.environ.get("AEROFLOW_WORKER_GROUP", CONSUMER_GROUP),
        help=f"Redis Streams consumer group (default: {CONSUMER_GROUP}).",
    )
    parser.add_argument(
        "--consumer",
        default=os.environ.get("AEROFLOW_WORKER_CONSUMER", ""),
        help="Unique consumer name (defaults to hostname-pid-random).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=int(os.environ.get("AEROFLOW_WORKER_CONCURRENCY", str(min(8, (os.cpu_count() or 2) * 2)))),
        help="Concurrent DAG execution threads inside this worker pod.",
    )
    parser.add_argument(
        "--block-ms",
        type=int,
        default=int(os.environ.get("AEROFLOW_WORKER_BLOCK_MS", "2000")),
        help="XREADGROUP block timeout in milliseconds (default: 2000).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=int(os.environ.get("AEROFLOW_WORKER_BATCH_SIZE", "4")),
        help="Max entries pulled per XREADGROUP batch (default: 4).",
    )
    parser.add_argument(
        "--result-ttl",
        type=int,
        default=int(os.environ.get("AEROFLOW_WORKER_RESULT_TTL", "3600")),
        help="Result key expiration TTL in seconds (default: 3600).",
    )
    parser.add_argument(
        "--job-timeout",
        type=float,
        default=float(os.environ.get("AEROFLOW_WORKER_JOB_TIMEOUT", "60.0")),
        help="Per-job execution timeout in seconds (default: 60.0).",
    )
    parser.add_argument(
        "--allow-live-fetch",
        action="store_true",
        default=_parse_bool_env("AEROFLOW_ALLOW_LIVE_FETCH", False),
        help="Allow live external weather/NOTAM network fetches inside worker jobs.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single XREADGROUP poll cycle, finish those jobs, and exit cleanly.",
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="Verify NodeRegistry, DAGExecutionEngine, and Redis readiness, print JSON, and exit.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    worker = StatelessDispatchWorker(
        redis_url=args.redis_url,
        stream_key=args.stream,
        group_name=args.group,
        consumer_name=args.consumer or None,
        concurrency=args.concurrency,
        block_ms=args.block_ms,
        batch_size=args.batch_size,
        result_ttl_sec=args.result_ttl,
        job_timeout_sec=args.job_timeout,
        allow_live_fetch=args.allow_live_fetch,
    )

    if args.healthcheck:
        ok, report = worker.healthcheck()
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()
        return 0 if ok else 1

    try:
        summary = worker.run(once=args.once)
        if args.once:
            sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        return 0
    except Exception as exc:
        _log("error", "worker_fatal", consumer=worker.consumer_name, error=str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

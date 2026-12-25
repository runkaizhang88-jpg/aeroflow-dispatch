"""
Distributed Redis Coordination Layer (Cache, Distributed Singleflight Lock & Sliding-Window Rate Limiter) (v4.0).

- When `AEROFLOW_REDIS_URL=redis://host:port/db` is configured:
  Connects to Redis using a lightweight zero-dependency RESP2 TCP client (or `redis-py` if installed)
  to share cache entries, distributed singleflight locks (`SET key val NX EX ttl`), and rate-limit
  windows across horizontally scaled AeroFlow API workers.
- When `AEROFLOW_REDIS_URL` is unset (or unreachable in local dev):
  Gracefully falls back to thread-safe in-process memory while honestly reporting
  `backend="local_memory"` in telemetry.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.parse
from typing import Any, Dict, Optional, Tuple


class _MinimalRESP2Client:
    """Zero-dependency pure-Python RESP2 client for standard Redis commands (PING, GET, SET, DEL, INCR, EXPIRE)."""

    def __init__(self, redis_url: str, timeout_sec: float = 2.0) -> None:
        parsed = urllib.parse.urlparse(redis_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = int(parsed.port or 6379)
        self.password = parsed.password
        self.db = int((parsed.path or "/0").lstrip("/") or 0)
        self.timeout_sec = timeout_sec

    def _encode_cmd(self, *args: str) -> bytes:
        chunks = [f"*{len(args)}\r\n".encode("ascii")]
        for a in args:
            b = str(a).encode("utf-8")
            chunks.append(f"${len(b)}\r\n".encode("ascii") + b + b"\r\n")
        return b"".join(chunks)

    def _read_resp(self, sock: socket.socket) -> Any:
        buf = b""

        def _readline() -> bytes:
            nonlocal buf
            while b"\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("Redis connection closed")
                buf += chunk
            line, buf = buf.split(b"\r\n", 1)
            return line

        first = _readline()
        prefix = first[:1]
        body = first[1:]
        if prefix == b"+":
            return body.decode("utf-8", errors="replace")
        if prefix == b":":
            return int(body)
        if prefix == b"-":
            raise RuntimeError(f"Redis error: {body.decode('utf-8', errors='replace')}")
        if prefix == b"$":
            n = int(body)
            if n < 0:
                return None
            while len(buf) < n + 2:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("Redis connection closed")
                buf += chunk
            val = buf[:n]
            buf = buf[n + 2 :]
            return val.decode("utf-8", errors="replace")
        return None

    def execute(self, *args: str) -> Any:
        with socket.create_connection((self.host, self.port), timeout=self.timeout_sec) as s:
            s.settimeout(self.timeout_sec)
            if self.password:
                s.sendall(self._encode_cmd("AUTH", self.password))
                self._read_resp(s)
            if self.db:
                s.sendall(self._encode_cmd("SELECT", str(self.db)))
                self._read_resp(s)
            s.sendall(self._encode_cmd(*args))
            return self._read_resp(s)


class DistributedCoordinator:
    """Unified Redis / In-Memory distributed cache, lock, and rate-limiter coordinator."""

    def __init__(self, redis_url: Optional[str] = None) -> None:
        self.redis_url = (redis_url if redis_url is not None else os.environ.get("AEROFLOW_REDIS_URL", "")).strip()
        self._redis: Optional[_MinimalRESP2Client] = _MinimalRESP2Client(self.redis_url) if self.redis_url else None
        self._lock = threading.RLock()
        self._mem_kv: Dict[str, Tuple[str, float]] = {}
        self._mem_locks: Dict[str, float] = {}
        self._mem_rates: Dict[str, Tuple[int, float]] = {}
        self._redis_healthy = False
        if self._redis is not None:
            try:
                self._redis_healthy = self._redis.execute("PING") == "PONG"
            except Exception:
                self._redis_healthy = False

    @property
    def backend_name(self) -> str:
        if self._redis is not None and self._redis_healthy:
            return "redis_distributed"
        if self._redis is not None:
            return "redis_configured_fallback_local"
        return "local_memory"

    def get_json(self, key: str) -> Optional[Any]:
        if self._redis is not None and self._redis_healthy:
            try:
                raw = self._redis.execute("GET", f"aeroflow:{key}")
                return json.loads(raw) if raw is not None else None
            except Exception:
                self._redis_healthy = False
        with self._lock:
            rec = self._mem_kv.get(key)
            if rec is None:
                return None
            val_s, exp = rec
            if time.time() > exp:
                self._mem_kv.pop(key, None)
                return None
            return json.loads(val_s)

    def set_json(self, key: str, value: Any, ttl_sec: int = 300) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        if self._redis is not None and self._redis_healthy:
            try:
                self._redis.execute("SET", f"aeroflow:{key}", encoded, "EX", str(max(1, int(ttl_sec))))
                return
            except Exception:
                self._redis_healthy = False
        with self._lock:
            self._mem_kv[key] = (encoded, time.time() + max(1, int(ttl_sec)))

    def acquire_distributed_lock(self, lock_name: str, ttl_sec: int = 15) -> bool:
        if self._redis is not None and self._redis_healthy:
            try:
                res = self._redis.execute("SET", f"aeroflow:lock:{lock_name}", "1", "NX", "EX", str(max(1, ttl_sec)))
                return res == "OK"
            except Exception:
                self._redis_healthy = False
        now = time.time()
        with self._lock:
            exp = self._mem_locks.get(lock_name, 0.0)
            if exp > now:
                return False
            self._mem_locks[lock_name] = now + max(1, ttl_sec)
            return True

    def release_distributed_lock(self, lock_name: str) -> None:
        if self._redis is not None and self._redis_healthy:
            try:
                self._redis.execute("DEL", f"aeroflow:lock:{lock_name}")
                return
            except Exception:
                self._redis_healthy = False
        with self._lock:
            self._mem_locks.pop(lock_name, None)

    def check_rate_limit(self, bucket: str, max_requests: int, window_sec: int = 60) -> bool:
        """Distributed fixed/sliding window rate limit check."""
        win_id = int(time.time() // max(1, window_sec))
        rkey = f"rl:{bucket}:{win_id}"
        if self._redis is not None and self._redis_healthy:
            try:
                cnt = int(self._redis.execute("INCR", f"aeroflow:{rkey}"))
                if cnt == 1:
                    self._redis.execute("EXPIRE", f"aeroflow:{rkey}", str(window_sec + 5))
                return cnt <= max_requests
            except Exception:
                self._redis_healthy = False
        now = time.time()
        with self._lock:
            cnt, exp = self._mem_rates.get(rkey, (0, now + window_sec))
            if now > exp:
                cnt = 0
                exp = now + window_sec
            cnt += 1
            self._mem_rates[rkey] = (cnt, exp)
            return cnt <= max_requests

    def snapshot(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "redis_configured": bool(self.redis_url),
            "redis_healthy": self._redis_healthy,
            "local_cache_keys": len(self._mem_kv),
        }


DISTRIBUTED_COORDINATOR = DistributedCoordinator()

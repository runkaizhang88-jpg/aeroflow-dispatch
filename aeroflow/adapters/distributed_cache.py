"""
Distributed Redis Coordination Layer (Cache, Owner-Token Singleflight Lock & Atomic Rate Limiter) (v9.0).

- Prefers official `redis` (`redis-py`) client with connection pooling, `rediss://` TLS, Redis 6+ ACL
  username/password auth, and atomic Lua compare-and-delete locks + atomic INCR/EXPIRE rate-limit scripts.
- Falls back cleanly to a TLS/ACL-capable pure-Python RESP2 client when `redis-py` is not installed,
  and to bounded in-process memory when `AEROFLOW_REDIS_URL` is unset or unreachable.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, Optional, Tuple

_LUA_RELEASE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)
_LUA_RATE_LIMIT = (
    "local c = redis.call('incr', KEYS[1]); "
    "if c == 1 then redis.call('expire', KEYS[1], tonumber(ARGV[1])) end; "
    "return c"
)


class _MinimalRESP2Client:
    """Zero-dependency pure-Python RESP2 client supporting TLS (rediss://) and Redis 6+ ACL AUTH."""

    def __init__(self, redis_url: str, timeout_sec: float = 2.0) -> None:
        parsed = urllib.parse.urlparse(redis_url)
        self.use_tls = parsed.scheme.lower() == "rediss"
        self.host = parsed.hostname or "127.0.0.1"
        self.port = int(parsed.port or 6379)
        self.username = urllib.parse.unquote(parsed.username) if parsed.username else None
        self.password = urllib.parse.unquote(parsed.password) if parsed.password else None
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
        raw_sock = socket.create_connection((self.host, self.port), timeout=self.timeout_sec)
        try:
            sock: socket.socket = raw_sock
            if self.use_tls:
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
            sock.settimeout(self.timeout_sec)
            if self.password:
                if self.username:
                    sock.sendall(self._encode_cmd("AUTH", self.username, self.password))
                else:
                    sock.sendall(self._encode_cmd("AUTH", self.password))
                self._read_resp(sock)
            if self.db:
                sock.sendall(self._encode_cmd("SELECT", str(self.db)))
                self._read_resp(sock)
            sock.sendall(self._encode_cmd(*args))
            return self._read_resp(sock)
        finally:
            try:
                raw_sock.close()
            except Exception:
                pass


class DistributedCoordinator:
    """Unified Redis (redis-py / RESP2 TLS) / In-Memory distributed cache, lock, and rate-limiter coordinator (v9.0)."""

    MAX_LOCAL_KEYS = 4096
    REDIS_RETRY_COOLDOWN_SEC = 30.0

    def __init__(self, redis_url: Optional[str] = None) -> None:
        self.redis_url = (redis_url if redis_url is not None else os.environ.get("AEROFLOW_REDIS_URL", "")).strip()
        self._redis_py: Any = None
        self._redis: Optional[_MinimalRESP2Client] = None
        if self.redis_url:
            try:
                import redis as _redis_mod  # type: ignore

                self._redis_py = _redis_mod.Redis.from_url(
                    self.redis_url,
                    socket_timeout=2.0,
                    socket_connect_timeout=2.0,
                    decode_responses=True,
                )
            except Exception:
                self._redis_py = None
                self._redis = _MinimalRESP2Client(self.redis_url)
        self._lock = threading.RLock()
        self._mem_kv: Dict[str, Tuple[str, float]] = {}
        self._mem_locks: Dict[str, Tuple[str, float]] = {}
        self._lock_tokens: Dict[str, str] = {}
        self._mem_rates: Dict[str, Tuple[int, float]] = {}
        self._redis_healthy = False
        self._redis_next_retry_at = 0.0
        if self._has_redis_client:
            self._probe_redis()

    @property
    def _has_redis_client(self) -> bool:
        return self._redis_py is not None or self._redis is not None

    def _probe_redis(self) -> bool:
        if not self._has_redis_client:
            return False
        try:
            if self._redis_py is not None:
                ok = bool(self._redis_py.ping())
            else:
                ok = self._redis is not None and self._redis.execute("PING") == "PONG"
            self._redis_healthy = ok
            if not ok:
                self._redis_next_retry_at = time.monotonic() + self.REDIS_RETRY_COOLDOWN_SEC
            return ok
        except Exception:
            self._redis_healthy = False
            self._redis_next_retry_at = time.monotonic() + self.REDIS_RETRY_COOLDOWN_SEC
            return False

    def _can_use_redis(self) -> bool:
        if not self._has_redis_client:
            return False
        if self._redis_healthy:
            return True
        if time.monotonic() >= self._redis_next_retry_at:
            return self._probe_redis()
        return False

    def _mark_redis_down(self) -> None:
        self._redis_healthy = False
        self._redis_next_retry_at = time.monotonic() + self.REDIS_RETRY_COOLDOWN_SEC

    def _prune_expired_maps_locked(self, now: float) -> None:
        if len(self._mem_rates) > self.MAX_LOCAL_KEYS:
            for k in [k for k, (_, exp) in self._mem_rates.items() if now > exp]:
                self._mem_rates.pop(k, None)
            while len(self._mem_rates) > self.MAX_LOCAL_KEYS:
                self._mem_rates.pop(next(iter(self._mem_rates)), None)
        if len(self._mem_kv) > self.MAX_LOCAL_KEYS:
            for k in [k for k, (_, exp) in self._mem_kv.items() if now > exp]:
                self._mem_kv.pop(k, None)
            while len(self._mem_kv) > self.MAX_LOCAL_KEYS:
                self._mem_kv.pop(next(iter(self._mem_kv)), None)
        if len(self._mem_locks) > self.MAX_LOCAL_KEYS:
            for k in [k for k, (_, exp) in self._mem_locks.items() if now > exp]:
                self._mem_locks.pop(k, None)

    @property
    def backend_name(self) -> str:
        if self._has_redis_client and self._redis_healthy:
            return "redis_py_pooled" if self._redis_py is not None else "redis_distributed"
        if self._has_redis_client:
            return "redis_configured_fallback_local"
        return "local_memory"

    def get_json(self, key: str) -> Optional[Any]:
        if self._can_use_redis():
            try:
                if self._redis_py is not None:
                    raw = self._redis_py.get(f"aeroflow:{key}")
                elif self._redis is not None:
                    raw = self._redis.execute("GET", f"aeroflow:{key}")
                else:
                    raw = None
                return json.loads(raw) if raw is not None else None
            except Exception:
                self._mark_redis_down()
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
        ttl = max(1, int(ttl_sec))
        if self._can_use_redis():
            try:
                if self._redis_py is not None:
                    self._redis_py.set(f"aeroflow:{key}", encoded, ex=ttl)
                elif self._redis is not None:
                    self._redis.execute("SET", f"aeroflow:{key}", encoded, "EX", str(ttl))
                return
            except Exception:
                self._mark_redis_down()
        now = time.time()
        with self._lock:
            self._prune_expired_maps_locked(now)
            self._mem_kv[key] = (encoded, now + ttl)

    def acquire_distributed_lock(self, lock_name: str, ttl_sec: int = 15) -> bool:
        token = f"{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex[:12]}"
        ttl = max(1, int(ttl_sec))
        if self._can_use_redis():
            try:
                if self._redis_py is not None:
                    acquired = bool(self._redis_py.set(f"aeroflow:lock:{lock_name}", token, nx=True, ex=ttl))
                elif self._redis is not None:
                    acquired = self._redis.execute("SET", f"aeroflow:lock:{lock_name}", token, "NX", "EX", str(ttl)) == "OK"
                else:
                    acquired = False
                if acquired:
                    with self._lock:
                        self._lock_tokens[lock_name] = token
                return acquired
            except Exception:
                self._mark_redis_down()
        now = time.time()
        with self._lock:
            self._prune_expired_maps_locked(now)
            existing = self._mem_locks.get(lock_name)
            if existing is not None and existing[1] > now:
                return False
            self._mem_locks[lock_name] = (token, now + ttl)
            self._lock_tokens[lock_name] = token
            return True

    def release_distributed_lock(self, lock_name: str) -> None:
        with self._lock:
            token = self._lock_tokens.pop(lock_name, "")
        if self._can_use_redis():
            try:
                if self._redis_py is not None and token:
                    self._redis_py.eval(_LUA_RELEASE_LOCK, 1, f"aeroflow:lock:{lock_name}", token)
                elif self._redis is not None and token:
                    self._redis.execute("EVAL", _LUA_RELEASE_LOCK, "1", f"aeroflow:lock:{lock_name}", token)
                return
            except Exception:
                self._mark_redis_down()
        with self._lock:
            existing = self._mem_locks.get(lock_name)
            if existing is not None and (not token or existing[0] == token):
                self._mem_locks.pop(lock_name, None)

    def check_rate_limit(self, bucket: str, max_requests: int, window_sec: int = 60) -> bool:
        """Atomic distributed sliding/fixed-window rate limit check with bounded local fallback."""
        win_sec = max(1, int(window_sec))
        win_id = int(time.time() // win_sec)
        rkey = f"rl:{bucket}:{win_id}"
        if self._can_use_redis():
            try:
                if self._redis_py is not None:
                    cnt = int(self._redis_py.eval(_LUA_RATE_LIMIT, 1, f"aeroflow:{rkey}", str(win_sec + 5)))
                elif self._redis is not None:
                    cnt = int(self._redis.execute("EVAL", _LUA_RATE_LIMIT, "1", f"aeroflow:{rkey}", str(win_sec + 5)))
                else:
                    cnt = 1
                return cnt <= max_requests
            except Exception:
                self._mark_redis_down()
        now = time.time()
        with self._lock:
            self._prune_expired_maps_locked(now)
            cnt, exp = self._mem_rates.get(rkey, (0, now + win_sec))
            if now > exp:
                cnt = 0
                exp = now + win_sec
            cnt += 1
            self._mem_rates[rkey] = (cnt, exp)
            return cnt <= max_requests

    def snapshot(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "redis_configured": bool(self.redis_url),
            "redis_healthy": self._redis_healthy,
            "local_cache_keys": len(self._mem_kv),
            "local_rate_buckets": len(self._mem_rates),
        }


DISTRIBUTED_COORDINATOR = DistributedCoordinator()

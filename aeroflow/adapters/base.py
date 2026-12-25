"""
Base provenance envelope and file-backed TTL cache for external aviation data adapters.

Cache writes default to AEROFLOW_DATA_DIR/external_cache (or ./var/external_cache)
so container root filesystems may be mounted strictly read-only.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
USER_AGENT = "AeroFlow-Dispatch/2.0 (+https://github.com/aeroflow-dispatch)"


def default_cache_dir() -> Path:
    data_dir = os.environ.get("AEROFLOW_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "external_cache"
    return PROJECT_ROOT / "var" / "external_cache"


CACHE_DIR = default_cache_dir()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def sha256_short(data: Any) -> str:
    raw = data if isinstance(data, bytes) else json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_provenance(
    *,
    provider: str,
    mode: str,
    status: str,
    fetched_at_utc: Optional[str],
    observed_at_utc: Optional[str] = None,
    expires_at_utc: Optional[str] = None,
    dataset_version: str = "unknown",
    content_sha256: str = "",
    detail: str = "",
) -> Dict[str, Any]:
    return {
        "provider": provider,
        "mode": mode,
        "status": status,
        "fetched_at_utc": fetched_at_utc,
        "observed_at_utc": observed_at_utc,
        "expires_at_utc": expires_at_utc,
        "dataset_version": dataset_version,
        "content_sha256": content_sha256,
        "detail": detail,
    }


def http_get_text(
    url: str,
    timeout_sec: float = 10.0,
    extra_headers: Optional[Dict[str, str]] = None,
) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json,text/csv,*/*"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status} from {url}")
        return resp.read().decode("utf-8", errors="replace")


class DiskTTLCache:
    """Atomic file-backed JSON TTL cache stored in writable runtime data directory."""

    def __init__(self, namespace: str, cache_dir: Optional[Path] = None):
        root = cache_dir if cache_dir is not None else default_cache_dir()
        self.dir = Path(root) / namespace
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.dir / f"{safe}.json"

    def get(self, key: str, ttl_sec: int) -> Optional[Dict[str, Any]]:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as f:
                record = json.load(f)
            age = time.time() - float(record.get("stored_epoch", 0))
            if age <= ttl_sec:
                return record
            return None
        except Exception:
            return None

    def get_stale(self, key: str) -> Optional[Dict[str, Any]]:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def put(self, key: str, payload: Any, fetched_at_utc: str, dataset_version: str) -> Dict[str, Any]:
        record = {
            "key": key,
            "stored_epoch": time.time(),
            "fetched_at_utc": fetched_at_utc,
            "dataset_version": dataset_version,
            "content_sha256": sha256_short(payload),
            "payload": payload,
        }
        target = self._path(key)
        tmp = target.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False)
        tmp.replace(target)
        return record

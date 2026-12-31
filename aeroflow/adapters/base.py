"""
Base provenance envelope and file-backed TTL cache for external aviation data adapters.

Cache writes default to AEROFLOW_DATA_DIR/external_cache (or ./var/external_cache)
so container root filesystems may be mounted strictly read-only.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import secrets
import socket
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
USER_AGENT = "AeroFlow-Dispatch/9.0 (+https://github.com/aeroflow-dispatch)"
DEFAULT_MAX_HTTP_BYTES = 10 * 1024 * 1024  # 10 MB OOM guard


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


def validate_outbound_url(url: str, *, allow_localhost: bool = False) -> str:
    """
    Strict SSRF guard for all outbound HTTP requests (P0-25):
    - Enforces https:// scheme (or exact http://localhost / 127.0.0.1 / ::1 ONLY when allow_localhost=True).
    - Rejects file://, ftp://, gopher://, and look-alike hosts like http://localhost.evil.com.
    - Blocks private, loopback, link-local (169.254.169.254 cloud metadata), multicast & reserved IPs.
    """
    raw = str(url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"SSRF blocked: missing host in URL {raw!r}")

    is_exact_local = host in ("localhost", "127.0.0.1", "::1")
    if scheme == "https":
        pass
    elif scheme == "http" and allow_localhost and is_exact_local:
        return raw
    else:
        raise ValueError(f"SSRF blocked: disallowed URL scheme/host '{scheme}://{host}'")

    # Check literal IP first
    try:
        lit_ip = ipaddress.ip_address(host)
        if not (allow_localhost and lit_ip.is_loopback):
            if lit_ip.is_private or lit_ip.is_loopback or lit_ip.is_link_local or lit_ip.is_multicast or lit_ip.is_reserved or lit_ip.is_unspecified:
                raise ValueError(f"SSRF blocked: restricted target IP '{lit_ip}'")
        return raw
    except ValueError as exc:
        if "SSRF blocked" in str(exc):
            raise

    # Resolve DNS and verify every resolved address is publicly routable (blocks DNS rebinding to metadata/RFC1918)
    if is_exact_local and not allow_localhost:
        raise ValueError(f"SSRF blocked: localhost target disallowed '{host}'")
    if not is_exact_local:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError:
            # DNS resolution failure will surface cleanly during request open; keep host-level checks enforced
            infos = []
        for fam, _, _, _, sockaddr in infos:
            ip_str = sockaddr[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                raise ValueError(f"SSRF blocked: host '{host}' resolved to restricted IP '{ip_obj}'")
    return raw


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_localhost: bool = False) -> None:
        super().__init__()
        self._allow_localhost = allow_localhost

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_outbound_url(target, allow_localhost=self._allow_localhost)
        return super().redirect_request(req, fp, code, msg, headers, target)


def safe_urlopen(
    req_or_url: Any,
    *,
    timeout: float = 10.0,
    max_bytes: int = DEFAULT_MAX_HTTP_BYTES,
    allow_localhost: bool = False,
) -> Tuple[int, bytes]:
    """Perform an SSRF-safe, redirect-validated, size-bounded outbound HTTP request."""
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    validate_outbound_url(url, allow_localhost=allow_localhost)
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_localhost=allow_localhost))
    with opener.open(req_or_url, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"HTTP response from {url} exceeded {max_bytes} byte safety limit.")
        return status, data


def http_get_text(
    url: str,
    timeout_sec: float = 10.0,
    extra_headers: Optional[Dict[str, str]] = None,
    *,
    max_bytes: int = DEFAULT_MAX_HTTP_BYTES,
    allow_localhost: bool = False,
) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json,text/csv,*/*"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    status, data = safe_urlopen(
        req,
        timeout=timeout_sec,
        max_bytes=max_bytes,
        allow_localhost=allow_localhost,
    )
    if status >= 400:
        raise RuntimeError(f"HTTP {status} from {url}")
    return data.decode("utf-8", errors="replace")


class DiskTTLCache:
    """Atomic concurrency-safe file-backed JSON TTL cache stored in writable runtime data directory."""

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
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False)
            tmp.replace(target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return record

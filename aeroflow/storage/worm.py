"""
CCAR-121.695 WORM (Write-Once Read-Many) Compliance Archive Vault (v7.0).

Seals jointly-signed (`JOINT_RELEASED`) OFP release packages into an immutable,
cross-release hash-chained WORM vault:
- Every sealed envelope embeds `prev_release_sha256` linking to the previous sealed
  release's `envelope_sha256` (`GENESIS` for the first record), enabling `verify_chain()`
  to detect silent deletion, substitution, or tampering of any historical release.
- Honest S3 Object Lock (`COMPLIANCE` mode, retention >= 90 days): when `AEROFLOW_WORM_S3_BUCKET`
  is configured, executes real `boto3.client("s3").put_object(..., ObjectLockMode="COMPLIANCE")`
  and fails closed if `boto3` or S3 credentials are unavailable — NEVER falsely claiming S3
  Object Lock while only writing a local file.
- Local mode honestly reports `LOCAL_DEV_READONLY_HASH_CHAIN` (`0o444` read-only files +
  append-only chain ledger).
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class WORMComplianceArchive:
    """Immutable CCAR-121.695 release archive with cross-release SHA-256 hash chain."""

    def __init__(self, vault_dir: Path, retention_days: int = 90) -> None:
        self.vault_dir = Path(vault_dir)
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.retention_days = max(90, int(retention_days))
        self.s3_bucket = os.getenv("AEROFLOW_WORM_S3_BUCKET", "").strip()
        self.s3_prefix = os.getenv("AEROFLOW_WORM_S3_PREFIX", "aeroflow-worm/").strip()
        self.storage_mode = "S3_OBJECT_LOCK_COMPLIANCE" if self.s3_bucket else "LOCAL_DEV_READONLY_HASH_CHAIN"
        self._lock = threading.RLock()
        self._chain_index_path = self.vault_dir / "worm_chain_index.jsonl"

    def _last_chain_hash(self) -> Tuple[str, int]:
        if not self._chain_index_path.exists():
            return "GENESIS", 0
        lines = [ln.strip() for ln in self._chain_index_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return "GENESIS", 0
        last = json.loads(lines[-1])
        return str(last.get("envelope_sha256") or "GENESIS"), int(last.get("seq", len(lines)))

    def _put_s3_object_lock(self, key: str, payload_bytes: bytes, retain_until_dt: datetime) -> Dict[str, Any]:
        """Real S3/MinIO Object Lock COMPLIANCE upload; fails closed if boto3/S3 unavailable."""
        try:
            import boto3  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "AEROFLOW_WORM_S3_BUCKET is set, but 'boto3' is not installed. "
                "Refusing to fall back silently to local disk under S3 Object Lock mode."
            ) from exc
        endpoint_url = os.getenv("AEROFLOW_WORM_S3_ENDPOINT_URL") or None
        client = boto3.client("s3", endpoint_url=endpoint_url)
        resp = client.put_object(
            Bucket=self.s3_bucket,
            Key=key,
            Body=payload_bytes,
            ContentType="application/json",
            ObjectLockMode="COMPLIANCE",
            ObjectLockRetainUntilDate=retain_until_dt,
        )
        return {
            "bucket": self.s3_bucket,
            "key": key,
            "etag": str(resp.get("ETag", "")).strip('"'),
            "version_id": resp.get("VersionId"),
        }

    def seal_release(self, release_record: Dict[str, Any]) -> Dict[str, Any]:
        """Seal a release record into the hash-chained WORM vault (idempotent-rejection on duplicate)."""
        release_id = str(release_record.get("release_id") or "").strip()
        if not release_id:
            raise ValueError("release_id is required for WORM sealing")
        safe_id = Path(release_id).name

        with self._lock:
            target = self.vault_dir / f"{safe_id}.worm.json"
            if target.exists():
                raise FileExistsError(f"WORM violation: release '{safe_id}' is already sealed and immutable.")

            now = datetime.now(timezone.utc)
            retain_dt = now + timedelta(days=self.retention_days)
            retain_until = retain_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            prev_hash, prev_seq = self._last_chain_hash()
            seq = prev_seq + 1

            body_bytes = json.dumps(
                release_record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            content_sha256 = hashlib.sha256(body_bytes).hexdigest()

            chain_material = f"{seq}|{safe_id}|{prev_hash}|{content_sha256}|{retain_until}".encode("utf-8")
            envelope_sha256 = hashlib.sha256(chain_material).hexdigest()

            envelope = {
                "schema": "CCAR-121.695-WORM-V2-CHAINED",
                "seq": seq,
                "storage_mode": self.storage_mode,
                "release_id": safe_id,
                "sealed_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "retain_until_utc": retain_until,
                "prev_release_sha256": prev_hash,
                "content_sha256": content_sha256,
                "envelope_sha256": envelope_sha256,
                "record": release_record,
            }
            payload_bytes = json.dumps(envelope, indent=2, ensure_ascii=False).encode("utf-8")

            s3_receipt: Optional[Dict[str, Any]] = None
            if self.s3_bucket:
                s3_key = f"{self.s3_prefix.rstrip('/')}/{safe_id}.worm.json"
                s3_receipt = self._put_s3_object_lock(s3_key, payload_bytes, retain_dt)

            target.write_bytes(payload_bytes)
            os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

            index_entry = {
                "seq": seq,
                "release_id": safe_id,
                "prev_release_sha256": prev_hash,
                "content_sha256": content_sha256,
                "envelope_sha256": envelope_sha256,
                "retain_until_utc": retain_until,
                "storage_mode": self.storage_mode,
            }
            with self._chain_index_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(index_entry, sort_keys=True) + "\n")

            return {
                "ok": True,
                "seq": seq,
                "storage_mode": self.storage_mode,
                "release_id": safe_id,
                "worm_path": str(target),
                "prev_release_sha256": prev_hash,
                "content_sha256": content_sha256,
                "envelope_sha256": envelope_sha256,
                "retain_until_utc": retain_until,
                "s3_receipt": s3_receipt,
            }

    def verify_release(self, release_id: str) -> Dict[str, Any]:
        """Verify cryptographic integrity of a single sealed WORM release package."""
        safe_id = Path(release_id).name
        target = self.vault_dir / f"{safe_id}.worm.json"
        if not target.exists():
            return {"verified": False, "reason": "WORM artifact not found"}
        env = json.loads(target.read_text(encoding="utf-8"))
        body_bytes = json.dumps(
            env.get("record") or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        recomputed_content = hashlib.sha256(body_bytes).hexdigest()
        expected_content = str(env.get("content_sha256") or "")
        seq = int(env.get("seq", 0))
        prev_hash = str(env.get("prev_release_sha256") or "GENESIS")
        retain_until = str(env.get("retain_until_utc") or "")
        recomputed_env = hashlib.sha256(
            f"{seq}|{safe_id}|{prev_hash}|{recomputed_content}|{retain_until}".encode("utf-8")
        ).hexdigest()
        ok = (recomputed_content == expected_content) and (recomputed_env == str(env.get("envelope_sha256") or ""))
        return {
            "verified": ok,
            "seq": seq,
            "release_id": safe_id,
            "storage_mode": env.get("storage_mode"),
            "retain_until_utc": retain_until,
            "prev_release_sha256": prev_hash,
            "content_sha256": recomputed_content,
            "envelope_sha256": recomputed_env,
            "reason": "OK" if ok else "WORM_TAMPER_DETECTED",
        }

    def verify_chain(self) -> Dict[str, Any]:
        """Walk the entire WORM hash chain from GENESIS and detect any deleted or tampered release."""
        with self._lock:
            if not self._chain_index_path.exists():
                return {"verified": True, "length": 0, "reason": "EMPTY_VAULT"}
            lines = [ln.strip() for ln in self._chain_index_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            expected_prev = "GENESIS"
            for idx, ln in enumerate(lines, start=1):
                entry = json.loads(ln)
                rid = str(entry["release_id"])
                if int(entry.get("seq", 0)) != idx:
                    return {"verified": False, "length": len(lines), "failed_at": rid, "reason": "CHAIN_SEQ_GAP"}
                if str(entry.get("prev_release_sha256")) != expected_prev:
                    return {"verified": False, "length": len(lines), "failed_at": rid, "reason": "CHAIN_LINK_BROKEN"}
                v = self.verify_release(rid)
                if not v["verified"] or v.get("envelope_sha256") != entry.get("envelope_sha256"):
                    return {"verified": False, "length": len(lines), "failed_at": rid, "reason": v.get("reason", "ARTIFACT_MISSING_OR_TAMPERED")}
                expected_prev = str(entry["envelope_sha256"])
            return {"verified": True, "length": len(lines), "head_sha256": expected_prev, "reason": "OK"}

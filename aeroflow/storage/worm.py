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

import base64
import hashlib
import json
import os
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class WORMComplianceArchive:
    """Immutable CCAR-121.695 release archive with cross-release SHA-256 hash chain and S3 Object Lock verification."""

    def __init__(self, vault_dir: Path, retention_days: int = 90) -> None:
        self.vault_dir = Path(vault_dir)
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.retention_days = max(90, int(retention_days))
        self.s3_bucket = os.getenv("AEROFLOW_WORM_S3_BUCKET", "").strip()
        self.s3_prefix = os.getenv("AEROFLOW_WORM_S3_PREFIX", "aeroflow-worm/").strip()
        self.storage_mode = "S3_OBJECT_LOCK_COMPLIANCE" if self.s3_bucket else "LOCAL_DEV_READONLY_HASH_CHAIN"
        self._lock = threading.RLock()
        self._chain_index_path = self.vault_dir / "worm_chain_index.jsonl"

    def _index_path_for(self, airline_id: Optional[str] = None) -> Path:
        if not airline_id:
            return self._chain_index_path
        safe_aid = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in airline_id.upper())[:32] or "DEFAULT"
        return self.vault_dir / f"worm_chain_{safe_aid}.jsonl"

    def _last_chain_hash(self, index_path: Optional[Path] = None) -> Tuple[str, int]:
        idx_p = index_path or self._chain_index_path
        if not idx_p.exists():
            return "GENESIS", 0
        lines = [ln.strip() for ln in idx_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return "GENESIS", 0
        last = json.loads(lines[-1])
        return str(last.get("envelope_sha256") or "GENESIS"), int(last.get("seq", len(lines)))

    def _s3_client(self):
        try:
            import boto3  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "AEROFLOW_WORM_S3_BUCKET is set, but 'boto3' is not installed. "
                "Refusing to fall back silently to local disk under S3 Object Lock mode."
            ) from exc
        endpoint_url = os.getenv("AEROFLOW_WORM_S3_ENDPOINT_URL") or None
        return boto3.client("s3", endpoint_url=endpoint_url)

    def _put_s3_object_lock(self, key: str, payload_bytes: bytes, retain_until_dt: datetime) -> Dict[str, Any]:
        """Real S3/MinIO Object Lock COMPLIANCE upload with required ContentMD5 & ChecksumSHA256."""
        client = self._s3_client()
        md5_b64 = base64.b64encode(hashlib.md5(payload_bytes).digest()).decode("ascii")
        sha256_b64 = base64.b64encode(hashlib.sha256(payload_bytes).digest()).decode("ascii")
        resp = client.put_object(
            Bucket=self.s3_bucket,
            Key=key,
            Body=payload_bytes,
            ContentType="application/json",
            ContentMD5=md5_b64,
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=sha256_b64,
            ObjectLockMode="COMPLIANCE",
            ObjectLockRetainUntilDate=retain_until_dt,
        )
        return {
            "bucket": self.s3_bucket,
            "key": key,
            "etag": str(resp.get("ETag", "")).strip('"'),
            "version_id": resp.get("VersionId"),
            "checksum_sha256_b64": sha256_b64,
        }

    def _get_s3_object(self, key: str) -> bytes:
        client = self._s3_client()
        resp = client.get_object(Bucket=self.s3_bucket, Key=key)
        body = resp["Body"].read()
        return body if isinstance(body, bytes) else bytes(body)

    def seal_release(self, release_record: Dict[str, Any]) -> Dict[str, Any]:
        """Seal a release record into the hash-chained WORM vault (idempotent-rejection on duplicate)."""
        release_id = str(release_record.get("release_id") or "").strip()
        if not release_id:
            raise ValueError("release_id is required for WORM sealing")
        safe_id = Path(release_id).name
        airline_id = str(release_record.get("airline_id") or "DEFAULT").upper()

        with self._lock:
            target = self.vault_dir / f"{safe_id}.worm.json"
            if target.exists():
                raise FileExistsError(f"WORM violation: release '{safe_id}' is already sealed and immutable.")

            now = datetime.now(timezone.utc)
            retain_dt = now + timedelta(days=self.retention_days)
            retain_until = retain_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            prev_hash, prev_seq = self._last_chain_hash(self._chain_index_path)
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
                "airline_id": airline_id,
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
                s3_key = f"{self.s3_prefix.rstrip('/')}/{airline_id}/{safe_id}.worm.json"
                s3_receipt = self._put_s3_object_lock(s3_key, payload_bytes, retain_dt)

            target.write_bytes(payload_bytes)
            os.chmod(target, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

            index_entry = {
                "seq": seq,
                "airline_id": airline_id,
                "release_id": safe_id,
                "prev_release_sha256": prev_hash,
                "content_sha256": content_sha256,
                "envelope_sha256": envelope_sha256,
                "retain_until_utc": retain_until,
                "storage_mode": self.storage_mode,
            }
            with self._chain_index_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(index_entry, sort_keys=True) + "\n")
            tenant_idx = self._index_path_for(airline_id)
            with tenant_idx.open("a", encoding="utf-8") as fh_t:
                fh_t.write(json.dumps(index_entry, sort_keys=True) + "\n")

            return {
                "ok": True,
                "seq": seq,
                "airline_id": airline_id,
                "storage_mode": self.storage_mode,
                "release_id": safe_id,
                "worm_path": str(target),
                "prev_release_sha256": prev_hash,
                "content_sha256": content_sha256,
                "envelope_sha256": envelope_sha256,
                "retain_until_utc": retain_until,
                "s3_receipt": s3_receipt,
            }

    def verify_release(self, release_id: str, *, airline_id: Optional[str] = None) -> Dict[str, Any]:
        """Verify cryptographic integrity of a sealed WORM release (reads back from S3 when S3 Object Lock is active)."""
        safe_id = Path(release_id).name
        target = self.vault_dir / f"{safe_id}.worm.json"
        raw_bytes: Optional[bytes] = None
        verified_source = "LOCAL_DISK"

        if self.s3_bucket:
            aid = (airline_id or "DEFAULT").upper()
            s3_key = f"{self.s3_prefix.rstrip('/')}/{aid}/{safe_id}.worm.json"
            try:
                raw_bytes = self._get_s3_object(s3_key)
                verified_source = "S3_OBJECT_LOCK_READBACK"
            except Exception as exc:
                return {"verified": False, "reason": f"S3_WORM_READBACK_FAILED: {exc}", "source": "S3_OBJECT_LOCK"}
        else:
            if not target.exists():
                return {"verified": False, "reason": "WORM artifact not found", "source": "LOCAL_DISK"}
            raw_bytes = target.read_bytes()

        env = json.loads(raw_bytes.decode("utf-8"))
        if airline_id and str(env.get("airline_id") or "DEFAULT").upper() != airline_id.upper():
            return {"verified": False, "reason": "TENANT_MISMATCH", "source": verified_source}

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
            "airline_id": env.get("airline_id"),
            "release_id": safe_id,
            "source": verified_source,
            "storage_mode": env.get("storage_mode"),
            "retain_until_utc": retain_until,
            "prev_release_sha256": prev_hash,
            "content_sha256": recomputed_content,
            "envelope_sha256": recomputed_env,
            "reason": "OK" if ok else "WORM_TAMPER_DETECTED",
        }

    def verify_chain(self, *, airline_id: Optional[str] = None) -> Dict[str, Any]:
        """Walk the WORM hash chain from GENESIS and detect any deleted or tampered release."""
        with self._lock:
            idx_path = self._index_path_for(airline_id) if airline_id else self._chain_index_path
            if not idx_path.exists():
                return {"verified": True, "length": 0, "reason": "EMPTY_VAULT"}
            lines = [ln.strip() for ln in idx_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            expected_prev = "GENESIS"
            for idx, ln in enumerate(lines, start=1):
                entry = json.loads(ln)
                rid = str(entry["release_id"])
                if not airline_id:
                    if int(entry.get("seq", 0)) != idx:
                        return {"verified": False, "length": len(lines), "failed_at": rid, "reason": "CHAIN_SEQ_GAP"}
                    if str(entry.get("prev_release_sha256")) != expected_prev:
                        return {"verified": False, "length": len(lines), "failed_at": rid, "reason": "CHAIN_LINK_BROKEN"}
                v = self.verify_release(rid, airline_id=entry.get("airline_id"))
                if not v["verified"] or v.get("envelope_sha256") != entry.get("envelope_sha256"):
                    return {"verified": False, "length": len(lines), "failed_at": rid, "reason": v.get("reason", "ARTIFACT_MISSING_OR_TAMPERED")}
                expected_prev = str(entry["envelope_sha256"])
            return {"verified": True, "length": len(lines), "head_sha256": expected_prev, "reason": "OK"}

"""
Concurrency-safe SQLite WAL persistence layer for AeroFlow Dispatch.

Provides:
1. Versioned, immutable Operational Flight Plan (OFP) release snapshots.
2. CCAR-121.663 Joint-Responsibility Dual Sign-off Ledger (Dispatcher -> Captain/PIC),
   cryptographically bound to the exact execution audit_hash.
3. Atomic, multi-worker-safe dataset snapshot persistence (eliminating local JSON
   overwrite races and read-only container root filesystem failures).
4. Immutable operational audit event log.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SignoffError(ValueError):
    """Raised when a release sign-off violates CCAR-121.663 dual-responsibility rules."""


class DispatchStore:
    """Thread-safe SQLite WAL database store."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS releases (
                        release_id TEXT PRIMARY KEY,
                        flight_no TEXT NOT NULL,
                        dep_icao TEXT NOT NULL,
                        dest_icao TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        audit_hash TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        status TEXT NOT NULL,
                        reference_utc TEXT,
                        created_at_utc TEXT NOT NULL,
                        created_by TEXT NOT NULL,
                        workflow_json TEXT NOT NULL,
                        ofp_json TEXT NOT NULL,
                        provenance_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_releases_flight ON releases(flight_no, version DESC);
                    CREATE INDEX IF NOT EXISTS idx_releases_created ON releases(created_at_utc DESC);

                    CREATE TABLE IF NOT EXISTS signoffs (
                        signoff_id TEXT PRIMARY KEY,
                        release_id TEXT NOT NULL REFERENCES releases(release_id) ON DELETE CASCADE,
                        audit_hash TEXT NOT NULL,
                        role TEXT NOT NULL CHECK(role IN ('DISPATCHER', 'CAPTAIN')),
                        signer_id TEXT NOT NULL,
                        signer_name TEXT NOT NULL,
                        license_no TEXT NOT NULL,
                        signature_sha256 TEXT NOT NULL,
                        remarks TEXT NOT NULL DEFAULT '',
                        signed_at_utc TEXT NOT NULL,
                        UNIQUE(release_id, role)
                    );

                    CREATE TABLE IF NOT EXISTS dataset_snapshots (
                        dataset_name TEXT PRIMARY KEY,
                        dataset_version TEXT NOT NULL,
                        content_sha256 TEXT NOT NULL,
                        synced_at_utc TEXT NOT NULL,
                        meta_json TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS audit_events (
                        event_id TEXT PRIMARY KEY,
                        event_type TEXT NOT NULL,
                        actor_id TEXT NOT NULL,
                        actor_role TEXT NOT NULL,
                        resource_id TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        metadata_json TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at_utc DESC);
                    """
                )

    # ---------------- Versioned OFP Releases ----------------

    def save_release(
        self,
        *,
        flight_no: str,
        dep_icao: str,
        dest_icao: str,
        audit_hash: str,
        decision: str,
        reference_utc: Optional[str],
        created_by: str,
        actor_role: str,
        workflow: Dict[str, Any],
        ofp_release: Dict[str, Any],
        provenance_ledger: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        now = _utc_iso()
        release_id = f"REL-{flight_no}-{uuid.uuid4().hex[:8].upper()}"
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_v FROM releases WHERE flight_no = ?",
                    (flight_no,),
                ).fetchone()
                next_ver = int(row["max_v"]) + 1
                conn.execute(
                    """
                    INSERT INTO releases (
                        release_id, flight_no, dep_icao, dest_icao, version, audit_hash,
                        decision, status, reference_utc, created_at_utc, created_by,
                        workflow_json, ofp_json, provenance_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        release_id,
                        flight_no,
                        dep_icao,
                        dest_icao,
                        next_ver,
                        audit_hash,
                        decision,
                        reference_utc or now,
                        now,
                        created_by,
                        json.dumps(workflow, ensure_ascii=False),
                        json.dumps(ofp_release, ensure_ascii=False),
                        json.dumps(provenance_ledger, ensure_ascii=False),
                    ),
                )
        self.log_audit_event(
            event_type="RELEASE_SAVED",
            actor_id=created_by,
            actor_role=actor_role,
            resource_id=release_id,
            summary=f"Saved {flight_no} v{next_ver} ({dep_icao}->{dest_icao}) [{decision}] #{audit_hash[:8]}",
            metadata={"flight_no": flight_no, "version": next_ver, "audit_hash": audit_hash, "decision": decision},
        )
        return self.get_release(release_id)  # type: ignore[return-value]

    def list_releases(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT release_id, flight_no, dep_icao, dest_icao, version, audit_hash,
                           decision, status, reference_utc, created_at_utc, created_by
                    FROM releases
                    ORDER BY created_at_utc DESC, version DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                items: List[Dict[str, Any]] = []
                for r in rows:
                    s_rows = conn.execute(
                        "SELECT role, signer_id, signer_name, license_no, signature_sha256, signed_at_utc, remarks "
                        "FROM signoffs WHERE release_id = ? ORDER BY signed_at_utc ASC",
                        (r["release_id"],),
                    ).fetchall()
                    item = dict(r)
                    item["signoffs"] = [dict(s) for s in s_rows]
                    items.append(item)
                return items

    def get_release(self, release_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                if row is None:
                    return None
                s_rows = conn.execute(
                    "SELECT signoff_id, role, signer_id, signer_name, license_no, signature_sha256, signed_at_utc, remarks "
                    "FROM signoffs WHERE release_id = ? ORDER BY signed_at_utc ASC",
                    (release_id,),
                ).fetchall()
                return {
                    "release_id": row["release_id"],
                    "flight_no": row["flight_no"],
                    "dep_icao": row["dep_icao"],
                    "dest_icao": row["dest_icao"],
                    "version": row["version"],
                    "audit_hash": row["audit_hash"],
                    "decision": row["decision"],
                    "status": row["status"],
                    "reference_utc": row["reference_utc"],
                    "created_at_utc": row["created_at_utc"],
                    "created_by": row["created_by"],
                    "workflow": json.loads(row["workflow_json"]),
                    "ofp_release": json.loads(row["ofp_json"]),
                    "provenance_ledger": json.loads(row["provenance_json"]),
                    "signoffs": [dict(s) for s in s_rows],
                }

    # ---------------- CCAR-121.663 Dual Sign-Off ----------------

    def sign_release(
        self,
        *,
        release_id: str,
        role: str,
        signer_id: str,
        signer_name: str,
        license_no: str,
        expected_audit_hash: str,
        remarks: str = "",
    ) -> Dict[str, Any]:
        """
        Record a cryptographically bound Dispatcher or Captain (PIC) sign-off.
        Rules:
        - NO-GO releases can NEVER be signed off.
        - expected_audit_hash must exactly match persisted release audit_hash.
        - CAPTAIN co-sign is permitted only after DISPATCHER has signed the same release.
        """
        role_u = role.strip().upper()
        if role_u not in ("DISPATCHER", "CAPTAIN"):
            raise SignoffError("Sign-off role must be DISPATCHER or CAPTAIN.")

        now = _utc_iso()
        with self._lock:
            with self._connect() as conn:
                rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                if rel is None:
                    raise SignoffError(f"Release not found: {release_id}")
                if rel["decision"] == "NO-GO":
                    raise SignoffError("CCAR-121 Fail-Closed Violation: Cannot sign a NO-GO dispatch release.")
                if rel["audit_hash"] != expected_audit_hash:
                    raise SignoffError(
                        f"Audit hash mismatch: expected {expected_audit_hash}, stored {rel['audit_hash']}. Re-verify release before signing."
                    )

                existing = {
                    r["role"]: dict(r)
                    for r in conn.execute("SELECT * FROM signoffs WHERE release_id = ?", (release_id,)).fetchall()
                }
                if role_u in existing:
                    raise SignoffError(f"Release {release_id} already carries a {role_u} signature.")
                if role_u == "CAPTAIN" and "DISPATCHER" not in existing:
                    raise SignoffError(
                        "CCAR-121.663 Joint Responsibility Violation: Dispatcher must release before Captain (PIC) co-signs."
                    )

                # Deterministic cryptographic signature binding release, audit hash, signer, license, and timestamp
                prev_sig = existing["DISPATCHER"]["signature_sha256"] if role_u == "CAPTAIN" else "GENESIS"
                sig_material = f"{release_id}|{rel['audit_hash']}|{role_u}|{signer_id}|{license_no}|{now}|{prev_sig}"
                sig_digest = hashlib.sha256(sig_material.encode("utf-8")).hexdigest()
                signoff_id = f"SIG-{uuid.uuid4().hex[:10].upper()}"

                conn.execute(
                    """
                    INSERT INTO signoffs (
                        signoff_id, release_id, audit_hash, role, signer_id, signer_name,
                        license_no, signature_sha256, remarks, signed_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (signoff_id, release_id, rel["audit_hash"], role_u, signer_id, signer_name, license_no, sig_digest, remarks, now),
                )
                new_status = "DISPATCHER_SIGNED" if role_u == "DISPATCHER" else "JOINT_RELEASED"
                conn.execute("UPDATE releases SET status = ? WHERE release_id = ?", (new_status, release_id))

        self.log_audit_event(
            event_type=f"SIGNOFF_{role_u}",
            actor_id=signer_id,
            actor_role=role_u,
            resource_id=release_id,
            summary=f"{role_u} ({signer_name} / {license_no}) signed {release_id} -> {new_status}",
            metadata={"audit_hash": expected_audit_hash, "signature_sha256": sig_digest, "status": new_status},
        )
        return self.get_release(release_id)  # type: ignore[return-value]

    # ---------------- Atomic Dataset Snapshots ----------------

    def save_dataset_snapshot(
        self,
        dataset_name: str,
        payload: Dict[str, Any],
        meta: Dict[str, Any],
    ) -> Dict[str, Any]:
        now = meta.get("synced_at_utc") or _utc_iso()
        ver = str(meta.get("dataset_version") or f"{dataset_name.upper()}-{now}")
        sha = str(meta.get("content_sha256") or hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16])
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO dataset_snapshots (dataset_name, dataset_version, content_sha256, synced_at_utc, meta_json, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dataset_name) DO UPDATE SET
                        dataset_version = excluded.dataset_version,
                        content_sha256 = excluded.content_sha256,
                        synced_at_utc = excluded.synced_at_utc,
                        meta_json = excluded.meta_json,
                        payload_json = excluded.payload_json
                    """,
                    (dataset_name, ver, sha, now, json.dumps(meta, ensure_ascii=False), json.dumps(payload, ensure_ascii=False)),
                )
        return meta

    def get_dataset_snapshot(self, dataset_name: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT meta_json, payload_json FROM dataset_snapshots WHERE dataset_name = ?",
                    (dataset_name,),
                ).fetchone()
                if row is None:
                    return None
                return json.loads(row["payload_json"]), json.loads(row["meta_json"])

    def get_dataset_version(self, dataset_name: str) -> Optional[str]:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT content_sha256 FROM dataset_snapshots WHERE dataset_name = ?",
                    (dataset_name,),
                ).fetchone()
                return str(row["content_sha256"]) if row else None

    # ---------------- Immutable Audit Event Log ----------------

    def log_audit_event(
        self,
        *,
        event_type: str,
        actor_id: str,
        actor_role: str,
        resource_id: str,
        summary: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO audit_events (event_id, event_type, actor_id, actor_role, resource_id, summary, metadata_json, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"EVT-{uuid.uuid4().hex[:10].upper()}",
                        event_type,
                        actor_id,
                        actor_role,
                        resource_id,
                        summary,
                        json.dumps(metadata or {}, ensure_ascii=False),
                        _utc_iso(),
                    ),
                )

    def list_audit_events(self, limit: int = 80) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM audit_events ORDER BY created_at_utc DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [
                    {
                        "event_id": r["event_id"],
                        "event_type": r["event_type"],
                        "actor_id": r["actor_id"],
                        "actor_role": r["actor_role"],
                        "resource_id": r["resource_id"],
                        "summary": r["summary"],
                        "metadata": json.loads(r["metadata_json"]),
                        "created_at_utc": r["created_at_utc"],
                    }
                    for r in rows
                ]


_DEFAULT_STORE: Optional[DispatchStore] = None


def set_default_store(store: DispatchStore) -> None:
    global _DEFAULT_STORE
    _DEFAULT_STORE = store


def get_default_store() -> Optional[DispatchStore]:
    return _DEFAULT_STORE

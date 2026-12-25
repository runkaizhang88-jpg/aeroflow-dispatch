"""
Concurrency-safe SQLite WAL persistence layer (with versioned schema migrations,
PostgreSQL-ready backend abstraction, Ed25519 non-repudiable PKI Dual Sign-Off,
Chief Dispatcher Audited Overrides, Release Delay Auto-Expiry, Flight Following,
and Multi-Tenant airline_id Isolation).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aeroflow.observability import METRICS
from aeroflow.security.pki import PKIManager, verify_ed25519_envelope
from aeroflow.storage.migrations import run_migrations

# Checks eligible for Chief Dispatcher audited manual override (feed/advisory exceptions only).
# Hard structural/physical safety checks are strictly NON-OVERRIDABLE.
OVERRIDABLE_CHECKS = {"DATA-VAL", "SIG-AIR", "NTM-ILS", "WX-DEST", "WX-ALTN", "WX-ADV"}
HARD_SAFETY_CHECKS = {
    "DATA-SYNC", "FL-RVSM", "NTM-RWY", "NTM-LDA", "MEL-WET", "MEL-ICE", "MEL-TS",
    "MEL-ETOPS", "MEL-EXP", "MEL-CONFLICT", "MEL-OM", "TO-ALTN", "ALTN-GATE",
    "FUEL-CAP", "ETP-DRFT", "WB-WT", "WB-MASS", "WB-CG", "RWY-PERF",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


class SignoffError(ValueError):
    """Raised when a release sign-off or override violates CCAR-121 / PKI / expiry rules."""


class DispatchStore:
    """Thread-safe persistent dispatch store backed by version-migrated SQLite WAL + Ed25519 PKI."""

    def __init__(self, db_path: Path, pki_dir: Optional[Path] = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.pki = PKIManager(pki_dir or (self.db_path.parent / "pki"))
        self._lock = threading.RLock()
        self.applied_migrations: List[str] = []
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=8000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    self.applied_migrations = run_migrations(conn)
            finally:
                conn.close()

    def schema_versions(self) -> List[str]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version ASC").fetchall()
                return [str(r["version"]) for r in rows]
            finally:
                conn.close()

    # ---------------- Versioned OFP Releases (Multi-Tenant + Expiry + Code Manifest) ----------------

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
        airline_id: str = "DEFAULT",
        code_manifest: Optional[Dict[str, Any]] = None,
        valid_minutes: int = 60,
    ) -> Dict[str, Any]:
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        valid_until = _utc_iso(now_dt + timedelta(minutes=max(10, int(valid_minutes))))
        tenant = airline_id.strip().upper() or "DEFAULT"
        release_id = f"REL-{flight_no}-{uuid.uuid4().hex[:8].upper()}"
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(version), 0) AS max_v FROM releases WHERE flight_no = ? AND airline_id = ?",
                        (flight_no, tenant),
                    ).fetchone()
                    next_ver = int(row["max_v"]) + 1
                    conn.execute(
                        """
                        INSERT INTO releases (
                            release_id, flight_no, dep_icao, dest_icao, version, audit_hash,
                            decision, status, reference_utc, created_at_utc, created_by,
                            workflow_json, ofp_json, provenance_json, airline_id, valid_until_utc, code_manifest_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            tenant,
                            valid_until,
                            json.dumps(code_manifest or {}, ensure_ascii=False),
                        ),
                    )
            finally:
                conn.close()
        METRICS.record_release_saved()
        self.log_audit_event(
            event_type="RELEASE_SAVED",
            actor_id=created_by,
            actor_role=actor_role,
            resource_id=release_id,
            airline_id=tenant,
            summary=f"Saved {flight_no} v{next_ver} ({dep_icao}->{dest_icao}) [{decision}] #{audit_hash[:8]} (valid until {valid_until})",
            metadata={"flight_no": flight_no, "version": next_ver, "audit_hash": audit_hash, "decision": decision},
        )
        return self.get_release(release_id, airline_id=tenant)  # type: ignore[return-value]

    def list_releases(self, limit: int = 50, airline_id: Optional[str] = None) -> List[Dict[str, Any]]:
        now_dt = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                if airline_id:
                    rows = conn.execute(
                        """
                        SELECT release_id, flight_no, dep_icao, dest_icao, version, audit_hash,
                               decision, status, reference_utc, created_at_utc, created_by, airline_id, valid_until_utc
                        FROM releases
                        WHERE airline_id = ?
                        ORDER BY created_at_utc DESC, version DESC
                        LIMIT ?
                        """,
                        (airline_id.upper(), limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT release_id, flight_no, dep_icao, dest_icao, version, audit_hash,
                               decision, status, reference_utc, created_at_utc, created_by, airline_id, valid_until_utc
                        FROM releases
                        ORDER BY created_at_utc DESC, version DESC
                        LIMIT ?
                        """,
                        (limit,),
                    ).fetchall()
                items: List[Dict[str, Any]] = []
                for r in rows:
                    s_rows = conn.execute(
                        "SELECT signoff_id, role, signer_id, signer_name, license_no, signature_sha256, "
                        "signature_ed25519_b64, key_fingerprint, tsa_token_sha256, signed_at_utc, remarks "
                        "FROM signoffs WHERE release_id = ? ORDER BY signed_at_utc ASC, rowid ASC",
                        (r["release_id"],),
                    ).fetchall()
                    o_rows = conn.execute(
                        "SELECT override_id, check_code, approver_name, approver_role, license_no, justification, key_fingerprint, created_at_utc "
                        "FROM release_overrides WHERE release_id = ? ORDER BY created_at_utc ASC, rowid ASC",
                        (r["release_id"],),
                    ).fetchall()
                    item = dict(r)
                    exp_dt = _parse_iso(item.get("valid_until_utc"))
                    item["is_expired"] = bool(exp_dt is not None and now_dt > exp_dt and item["status"] != "JOINT_RELEASED")
                    item["signoffs"] = [dict(s) for s in s_rows]
                    item["overrides"] = [dict(o) for o in o_rows]
                    items.append(item)
                return items
            finally:
                conn.close()

    def get_release(self, release_id: str, airline_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        now_dt = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                if airline_id:
                    row = conn.execute(
                        "SELECT * FROM releases WHERE release_id = ? AND airline_id = ?",
                        (release_id, airline_id.upper()),
                    ).fetchone()
                else:
                    row = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                if row is None:
                    return None
                s_rows = conn.execute(
                    "SELECT signoff_id, role, signer_id, signer_name, license_no, signature_sha256, "
                    "signature_ed25519_b64, public_key_pem, key_fingerprint, tsa_token_sha256, canonical_payload, "
                    "signed_at_utc, remarks FROM signoffs WHERE release_id = ? ORDER BY signed_at_utc ASC, rowid ASC",
                    (release_id,),
                ).fetchall()
                o_rows = conn.execute(
                    "SELECT * FROM release_overrides WHERE release_id = ? ORDER BY created_at_utc ASC, rowid ASC",
                    (release_id,),
                ).fetchall()
                ff_rows = conn.execute(
                    "SELECT * FROM flight_following_reports WHERE release_id = ? ORDER BY reported_at_utc DESC, rowid DESC LIMIT 30",
                    (release_id,),
                ).fetchall()

                signoffs: List[Dict[str, Any]] = []
                pki_all_valid = True
                for s in s_rows:
                    sd = dict(s)
                    verified = False
                    if sd.get("signature_ed25519_b64") and sd.get("public_key_pem") and sd.get("canonical_payload"):
                        try:
                            payload_obj = json.loads(sd["canonical_payload"])
                            verified = verify_ed25519_envelope(
                                payload_obj, sd["signature_ed25519_b64"], sd["public_key_pem"]
                            )
                        except Exception:
                            verified = False
                    sd["pki_verified"] = verified
                    if not verified:
                        pki_all_valid = False
                    signoffs.append(sd)

                exp_dt = _parse_iso(row["valid_until_utc"])
                is_expired = bool(exp_dt is not None and now_dt > exp_dt and row["status"] != "JOINT_RELEASED")
                return {
                    "release_id": row["release_id"],
                    "airline_id": row["airline_id"],
                    "flight_no": row["flight_no"],
                    "dep_icao": row["dep_icao"],
                    "dest_icao": row["dest_icao"],
                    "version": row["version"],
                    "audit_hash": row["audit_hash"],
                    "decision": row["decision"],
                    "status": row["status"],
                    "valid_until_utc": row["valid_until_utc"],
                    "is_expired": is_expired,
                    "pki_all_verified": pki_all_valid if signoffs else None,
                    "reference_utc": row["reference_utc"],
                    "created_at_utc": row["created_at_utc"],
                    "created_by": row["created_by"],
                    "code_manifest": json.loads(row["code_manifest_json"] or "{}"),
                    "workflow": json.loads(row["workflow_json"]),
                    "ofp_release": json.loads(row["ofp_json"]),
                    "provenance_ledger": json.loads(row["provenance_json"]),
                    "signoffs": signoffs,
                    "overrides": [dict(o) for o in o_rows],
                    "flight_following": [dict(f) for f in ff_rows],
                }
            finally:
                conn.close()

    # ---------------- Chief Dispatcher Audited Manual Override ----------------

    def add_override(
        self,
        *,
        release_id: str,
        check_code: str,
        approver_id: str,
        approver_name: str,
        approver_role: str,
        license_no: str,
        justification: str,
        airline_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Attach an Ed25519-signed Chief Dispatcher manual override for an eligible advisory/feed check."""
        code = check_code.strip().upper()
        if code in HARD_SAFETY_CHECKS or code not in OVERRIDABLE_CHECKS:
            raise SignoffError(
                f"Check '{code}' is a non-overridable hard safety gate. Only {sorted(OVERRIDABLE_CHECKS)} may receive audited override."
            )
        if len(justification.strip()) < 10:
            raise SignoffError("Manual override requires an operational justification of at least 10 characters.")

        now = _utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                    if rel is None:
                        raise SignoffError(f"Release not found: {release_id}")
                    if airline_id and rel["airline_id"] != airline_id.upper():
                        raise SignoffError("Tenant isolation violation: release belongs to another airline.")

                    ofp = json.loads(rel["ofp_json"])
                    checks = ofp.get("checks", [])
                    target = next((c for c in checks if c.get("code") == code), None)
                    if target is None:
                        raise SignoffError(f"Check '{code}' not found in release {release_id}.")

                    payload = {
                        "type": "CHIEF_DISPATCHER_OVERRIDE",
                        "release_id": release_id,
                        "audit_hash": rel["audit_hash"],
                        "check_code": code,
                        "approver_id": approver_id,
                        "license_no": license_no,
                        "justification": justification.strip(),
                        "signed_at_utc": now,
                    }
                    env = self.pki.sign_envelope(f"{approver_role}_{approver_id}", payload)
                    ov_id = f"OVR-{uuid.uuid4().hex[:10].upper()}"
                    conn.execute(
                        """
                        INSERT INTO release_overrides (
                            override_id, release_id, check_code, approver_id, approver_name,
                            approver_role, license_no, justification, signature_ed25519_b64,
                            public_key_pem, key_fingerprint, tsa_token_sha256, canonical_payload, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ov_id, release_id, code, approver_id, approver_name,
                            approver_role, license_no, justification.strip(),
                            env.signature_ed25519_b64, env.public_key_pem, env.key_fingerprint,
                            env.tsa_token_sha256, env.canonical_payload, now,
                        ),
                    )

                    # Re-evaluate release decision if ALL remaining FAILs are overridden
                    overridden_codes = {
                        r["check_code"]
                        for r in conn.execute(
                            "SELECT check_code FROM release_overrides WHERE release_id = ?", (release_id,)
                        ).fetchall()
                    }
                    remaining_fails = [
                        c for c in checks if c.get("status") == "FAIL" and c.get("code") not in overridden_codes
                    ]
                    if rel["decision"] == "NO-GO" and not remaining_fails:
                        conn.execute("UPDATE releases SET decision = 'CAUTION' WHERE release_id = ?", (release_id,))
                        ofp["decision"] = "CAUTION"
                        ofp["verdict"] = f"OVERRIDDEN · CAUTION ({len(overridden_codes)} AUDITED OVERRIDE)"
                        conn.execute("UPDATE releases SET ofp_json = ? WHERE release_id = ?", (json.dumps(ofp, ensure_ascii=False), release_id))
            finally:
                conn.close()

        METRICS.record_override()
        self.log_audit_event(
            event_type="CHIEF_OVERRIDE",
            actor_id=approver_id,
            actor_role=approver_role,
            resource_id=release_id,
            airline_id=airline_id or "DEFAULT",
            summary=f"Audited override on {code} by {approver_name} ({license_no}): {justification.strip()[:80]}",
            metadata={"check_code": code, "key_fingerprint": env.key_fingerprint},
        )
        return self.get_release(release_id, airline_id=airline_id)  # type: ignore[return-value]

    # ---------------- CCAR-121.663 Non-Repudiable Ed25519 Dual Sign-Off ----------------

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
        airline_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        role_u = role.strip().upper()
        if role_u not in ("DISPATCHER", "CAPTAIN"):
            raise SignoffError("Sign-off role must be DISPATCHER or CAPTAIN.")

        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                    if rel is None:
                        raise SignoffError(f"Release not found: {release_id}")
                    if airline_id and rel["airline_id"] != airline_id.upper():
                        raise SignoffError("Tenant isolation violation: release belongs to another airline.")
                    if rel["decision"] == "NO-GO":
                        raise SignoffError("CCAR-121 Fail-Closed Violation: Cannot sign a NO-GO dispatch release.")
                    exp_dt = _parse_iso(rel["valid_until_utc"])
                    if exp_dt is not None and now_dt > exp_dt:
                        raise SignoffError(
                            f"Release {release_id} expired at {rel['valid_until_utc']} (delay auto-expiry). Re-execute and archive a fresh OFP."
                        )
                    if rel["audit_hash"] != expected_audit_hash:
                        raise SignoffError(
                            f"Audit hash mismatch: expected {expected_audit_hash}, stored {rel['audit_hash']}."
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

                    prev_sig = existing["DISPATCHER"]["signature_ed25519_b64"] if role_u == "CAPTAIN" else "GENESIS"
                    code_manifest = json.loads(rel["code_manifest_json"] or "{}")
                    canonical_obj = {
                        "release_id": release_id,
                        "airline_id": rel["airline_id"],
                        "audit_hash": rel["audit_hash"],
                        "kernel_sha256": code_manifest.get("kernel_sha256", ""),
                        "role": role_u,
                        "signer_id": signer_id,
                        "license_no": license_no,
                        "signed_at_utc": now,
                        "prev_signature": prev_sig,
                    }
                    env = self.pki.sign_envelope(f"{role_u}_{signer_id}", canonical_obj)
                    signoff_id = f"SIG-{uuid.uuid4().hex[:10].upper()}"

                    conn.execute(
                        """
                        INSERT INTO signoffs (
                            signoff_id, release_id, audit_hash, role, signer_id, signer_name,
                            license_no, signature_sha256, signature_ed25519_b64, public_key_pem,
                            key_fingerprint, tsa_token_sha256, canonical_payload, remarks, signed_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            signoff_id, release_id, rel["audit_hash"], role_u, signer_id, signer_name,
                            license_no, env.signature_sha256, env.signature_ed25519_b64, env.public_key_pem,
                            env.key_fingerprint, env.tsa_token_sha256, env.canonical_payload, remarks, now,
                        ),
                    )
                    new_status = "DISPATCHER_SIGNED" if role_u == "DISPATCHER" else "JOINT_RELEASED"
                    conn.execute("UPDATE releases SET status = ? WHERE release_id = ?", (new_status, release_id))
            finally:
                conn.close()

        METRICS.record_signoff(role_u)
        self.log_audit_event(
            event_type=f"SIGNOFF_{role_u}",
            actor_id=signer_id,
            actor_role=role_u,
            resource_id=release_id,
            airline_id=airline_id or "DEFAULT",
            summary=f"{role_u} ({signer_name} / {license_no}) Ed25519-signed {release_id} -> {new_status} [fp:{env.key_fingerprint}]",
            metadata={
                "audit_hash": expected_audit_hash,
                "key_fingerprint": env.key_fingerprint,
                "tsa_token_sha256": env.tsa_token_sha256[:16],
                "status": new_status,
            },
        )
        return self.get_release(release_id, airline_id=airline_id)  # type: ignore[return-value]

    # ---------------- In-Flight Monitoring / Flight Following & Re-Release ----------------

    def add_flight_following_report(
        self,
        *,
        release_id: str,
        reporter_id: str,
        fix_ident: str,
        actual_fl: int,
        actual_efob_kg: int,
        eta_delta_min: int = 0,
        notes: str = "",
        airline_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = _utc_iso()
        fix_u = fix_ident.strip().upper()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                    if rel is None:
                        raise SignoffError(f"Release not found: {release_id}")
                    if airline_id and rel["airline_id"] != airline_id.upper():
                        raise SignoffError("Tenant isolation violation.")

                    ofp = json.loads(rel["ofp_json"])
                    navlog = ofp.get("navlog", [])
                    leg = next((lg for lg in navlog if str(lg.get("fix", "")).upper() == fix_u), None)
                    planned_efob = int(leg["efob_kg"]) if leg else int(ofp.get("block_fuel_kg", 0) * 0.5)
                    delta = int(actual_efob_kg) - planned_efob

                    # Evaluate in-flight fuel health & redispatch reclearance decision
                    min_reserve_margin = max(800, round(float(ofp.get("trip_fuel_kg", 3000)) * 0.04))
                    if delta < -min_reserve_margin:
                        status_flag = "MINIMUM_FUEL_ADVISORY"
                        redisp = "DIVERT_OR_RECLEAR_DEST1"
                    elif delta < -300:
                        status_flag = "BURN_EXCEEDING_PLAN"
                        redisp = "MONITOR_AND_OPTIMIZE_FL"
                    else:
                        status_flag = "NOMINAL"
                        redisp = "CONTINUE_TO_FINAL_DEST" if ofp.get("redispatch_enabled") else "ON_PLAN"

                    rep_id = f"FFR-{uuid.uuid4().hex[:10].upper()}"
                    conn.execute(
                        """
                        INSERT INTO flight_following_reports (
                            report_id, release_id, reported_at_utc, reporter_id, fix_ident,
                            actual_fl, actual_efob_kg, planned_efob_kg, fuel_delta_kg,
                            eta_delta_min, redispatch_decision, status_flag, notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rep_id, release_id, now, reporter_id, fix_u,
                            int(actual_fl), int(actual_efob_kg), planned_efob, delta,
                            int(eta_delta_min), redisp, status_flag, notes.strip(),
                        ),
                    )
            finally:
                conn.close()

        self.log_audit_event(
            event_type="FLIGHT_FOLLOWING",
            actor_id=reporter_id,
            actor_role="DISPATCHER",
            resource_id=release_id,
            airline_id=airline_id or "DEFAULT",
            summary=f"Pos {fix_u} FL{actual_fl} EFOB {actual_efob_kg}kg (Δ{delta:+d}kg) -> {redisp}",
            metadata={"fix": fix_u, "fuel_delta_kg": delta, "status_flag": status_flag},
        )
        return self.get_release(release_id, airline_id=airline_id)  # type: ignore[return-value]

    # ---------------- Session Token Revocation Ledger ----------------

    def revoke_token(self, jti: str, expires_at: int) -> None:
        now = _utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_tokens (jti, revoked_at_utc, expires_at) VALUES (?, ?, ?)",
                        (jti, now, int(expires_at)),
                    )
                    conn.execute("DELETE FROM revoked_tokens WHERE expires_at < ?", (int(time.time()) - 300,))
            finally:
                conn.close()

    def is_token_revoked(self, jti: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT 1 FROM revoked_tokens WHERE jti = ?", (jti,)).fetchone()
                return row is not None
            finally:
                conn.close()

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
            conn = self._connect()
            try:
                with conn:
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
            finally:
                conn.close()
        return meta

    def get_dataset_snapshot(self, dataset_name: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT meta_json, payload_json FROM dataset_snapshots WHERE dataset_name = ?",
                    (dataset_name,),
                ).fetchone()
                if row is None:
                    return None
                return json.loads(row["payload_json"]), json.loads(row["meta_json"])
            finally:
                conn.close()

    def get_dataset_version(self, dataset_name: str) -> Optional[str]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT content_sha256 FROM dataset_snapshots WHERE dataset_name = ?",
                    (dataset_name,),
                ).fetchone()
                return str(row["content_sha256"]) if row else None
            finally:
                conn.close()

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
        airline_id: str = "DEFAULT",
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO audit_events (event_id, event_type, actor_id, actor_role, resource_id, summary, metadata_json, created_at_utc, airline_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            airline_id.upper(),
                        ),
                    )
            finally:
                conn.close()

    def list_audit_events(self, limit: int = 80, airline_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if airline_id:
                    rows = conn.execute(
                        "SELECT * FROM audit_events WHERE airline_id = ? ORDER BY created_at_utc DESC LIMIT ?",
                        (airline_id.upper(), limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM audit_events ORDER BY created_at_utc DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return [
                    {
                        "event_id": r["event_id"],
                        "airline_id": r["airline_id"],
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
            finally:
                conn.close()


_DEFAULT_STORE: Optional[DispatchStore] = None


def set_default_store(store: DispatchStore) -> None:
    global _DEFAULT_STORE
    _DEFAULT_STORE = store


def get_default_store() -> Optional[DispatchStore]:
    return _DEFAULT_STORE

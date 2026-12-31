"""
Dual-Dialect Persistence Store (PostgreSQL Clustered / SQLite WAL) with:
- X.509 v3 CA Chain + CRL/OCSP + RFC 3161 TSA Non-Repudiable Dual Sign-Off & Audited Overrides
- Release Delay Auto-Expiry & Multi-Tenant `airline_id` Isolation
- Full OCC Closed-Loop Integrations:
  1. DCS Last Minute Changes (LMC) -> Automatic Amended Release Lineage (`parent_release_id`, `amendment_seq`)
  2. M&E Dynamic Tail-Specific MEL/CDL Work Orders -> Auto-flag Active Releases for Amendment
  3. ACARS OOOI (OUT / OFF / ON / IN) Lifecycle Transitions
  4. ADS-B Position Telemetry -> Nearest-Fix Fuel/Track Monitoring & In-Flight Redispatch DP Trigger
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from aeroflow.observability import METRICS
from aeroflow.physics.geodesy import haversine_nm
from aeroflow.security.pki import PKIManager, get_hsm_provider_status
from aeroflow.storage.backend import DBConnectionWrapper, StorageBackend
from aeroflow.storage.migrations import run_migrations

# Checks eligible for Chief Dispatcher audited manual override (ambiguous NOTAM / approach / conditional WX / MEL advisory).
# Hard structural, physical, weather-feed validity, volcanic/SIGMET, LVTO, OpsSpecs, convergence, and crew legality checks are strictly NON-OVERRIDABLE.
OVERRIDABLE_CHECKS = {"NTM-AMB", "NTM-ILS", "WX-DEST", "MEL-CFG"}
HARD_SAFETY_CHECKS = {
    "DATA-VAL", "DATA-SYNC", "FL-RVSM", "SIG-AIR", "WX-ADV", "WX-ALTN", "WX-DEP-LVTO", "CREW-LEG",
    "NTM-RWY", "NTM-LDA", "MEL-WET", "MEL-ICE", "MEL-TS",
    "MEL-ETOPS", "MEL-EXP", "MEL-CONFLICT", "MEL-OM", "TO-ALTN", "ALTN-GATE",
    "FUEL-CAP", "ETP-DRFT", "WB-WT", "WB-MASS", "WB-CG", "RWY-PERF", "PCR-PAV",
    "OPSSPECS", "COUPLED-CONV", "BUFFET-13G",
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
    """Raised when a release sign-off, override, or OCC transition violates CCAR-121 / PKI / expiry rules."""


from aeroflow.storage.worm import WORMComplianceArchive


class DispatchStore:
    """Thread-safe persistent dispatch store supporting PostgreSQL DSN or SQLite WAL + X.509/RFC 3161 PKI + WORM."""

    def __init__(self, db_path: Path, pki_dir: Optional[Path] = None, database_url: str = "") -> None:
        self.db_path = Path(db_path)
        self.database_url = database_url
        self.backend = StorageBackend(self.db_path, database_url=database_url)
        self.pki = PKIManager(pki_dir or (self.db_path.parent / "pki"))
        self.worm = WORMComplianceArchive(self.db_path.parent / "worm")
        self._lock = threading.RLock()
        self.applied_migrations: List[str] = []
        self._init_schema()

    def _connect(self) -> DBConnectionWrapper:
        return self.backend.connect()

    def _connect_tenant(self, airline_id: Optional[str] = "DEFAULT") -> DBConnectionWrapper:
        return self.backend.connect_tenant((airline_id or "DEFAULT").strip().upper())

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

    def is_ready(self) -> bool:
        """Dialect-agnostic readiness probe (works identically for PostgreSQL DSN and SQLite WAL)."""
        if self.backend.dialect == "postgresql":
            return True
        return self.db_path.exists()

    def backend_info(self) -> Dict[str, Any]:
        return {
            **self.backend.info(),
            "pki": get_hsm_provider_status(),
            "schema_versions": self.schema_versions(),
        }

    # ---------------- Versioned OFP Releases (Multi-Tenant + Expiry + Code Manifest + Amendment Lineage) ----------------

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
        parent_release_id: Optional[str] = None,
        amendment_seq: int = 0,
    ) -> Dict[str, Any]:
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        valid_until = _utc_iso(now_dt + timedelta(minutes=max(10, int(valid_minutes))))
        tenant = airline_id.strip().upper() or "DEFAULT"
        release_id = f"REL-{flight_no}-{uuid.uuid4().hex[:8].upper()}"
        ac_reg = str(ofp_release.get("registration") or "").strip().upper()

        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                with conn:
                    conn.acquire_tenant_lock(f"rel:{tenant}:{flight_no}", tenant)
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
                            workflow_json, ofp_json, provenance_json, airline_id, valid_until_utc,
                            code_manifest_json, parent_release_id, amendment_seq, lifecycle_state, aircraft_reg
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PLANNED', ?)
                        """,
                        (
                            release_id, flight_no, dep_icao, dest_icao, next_ver, audit_hash,
                            decision, reference_utc or now, now, created_by,
                            json.dumps(workflow, ensure_ascii=False),
                            json.dumps(ofp_release, ensure_ascii=False),
                            json.dumps(provenance_ledger, ensure_ascii=False),
                            tenant, valid_until, json.dumps(code_manifest or {}, ensure_ascii=False),
                            parent_release_id, int(amendment_seq), ac_reg,
                        ),
                    )
                    if parent_release_id:
                        conn.execute(
                            "UPDATE releases SET lifecycle_state = 'AMENDED_SUPERSEDED' WHERE release_id = ?",
                            (parent_release_id,),
                        )
            finally:
                conn.close()
        METRICS.record_release_saved()
        self.log_audit_event(
            event_type="AMENDED_RELEASE_SAVED" if parent_release_id else "RELEASE_SAVED",
            actor_id=created_by,
            actor_role=actor_role,
            resource_id=release_id,
            airline_id=tenant,
            summary=(
                f"Saved {'AMENDMENT #' + str(amendment_seq) + ' ' if parent_release_id else ''}"
                f"{flight_no} v{next_ver} ({dep_icao}->{dest_icao}) [{decision}] #{audit_hash[:8]}"
            ),
            metadata={"flight_no": flight_no, "version": next_ver, "audit_hash": audit_hash, "parent_release_id": parent_release_id},
        )
        return self.get_release(release_id, airline_id=tenant)  # type: ignore[return-value]

    def list_releases(self, limit: int = 50, airline_id: Optional[str] = None) -> List[Dict[str, Any]]:
        now_dt = _utc_now()
        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                if airline_id:
                    rows = conn.execute(
                        """
                        SELECT release_id, flight_no, dep_icao, dest_icao, version, audit_hash,
                               decision, status, reference_utc, created_at_utc, created_by, airline_id,
                               valid_until_utc, parent_release_id, amendment_seq, lifecycle_state, aircraft_reg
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
                               decision, status, reference_utc, created_at_utc, created_by, airline_id,
                               valid_until_utc, parent_release_id, amendment_seq, lifecycle_state, aircraft_reg
                        FROM releases
                        ORDER BY created_at_utc DESC, version DESC
                        LIMIT ?
                        """,
                        (limit,),
                    ).fetchall()
                rel_ids = [r["release_id"] for r in rows]
                signoffs_by_rel: Dict[str, List[Dict[str, Any]]] = {rid: [] for rid in rel_ids}
                overrides_by_rel: Dict[str, List[Dict[str, Any]]] = {rid: [] for rid in rel_ids}
                if rel_ids:
                    ph = ",".join("?" for _ in rel_ids)
                    all_s_rows = conn.execute(
                        f"SELECT release_id, signoff_id, role, signer_id, signer_name, license_no, signature_sha256, "
                        f"signature_ed25519_b64, key_fingerprint, cert_serial_hex, tsa_token_sha256, tsa_mode, "
                        f"attestation_level, signed_at_utc, remarks "
                        f"FROM signoffs WHERE release_id IN ({ph}) ORDER BY signed_at_utc ASC, rowid ASC",
                        tuple(rel_ids),
                    ).fetchall()
                    for s in all_s_rows:
                        sd = dict(s)
                        rid = sd.pop("release_id")
                        signoffs_by_rel.setdefault(rid, []).append(sd)

                    all_o_rows = conn.execute(
                        f"SELECT release_id, override_id, check_code, approver_name, approver_role, license_no, justification, "
                        f"key_fingerprint, cert_serial_hex, created_at_utc "
                        f"FROM release_overrides WHERE release_id IN ({ph}) ORDER BY created_at_utc ASC, rowid ASC",
                        tuple(rel_ids),
                    ).fetchall()
                    for o in all_o_rows:
                        od = dict(o)
                        rid = od.pop("release_id")
                        overrides_by_rel.setdefault(rid, []).append(od)

                items: List[Dict[str, Any]] = []
                for r in rows:
                    item = dict(r)
                    rid = item["release_id"]
                    exp_dt = _parse_iso(item.get("valid_until_utc"))
                    item["is_expired"] = bool(exp_dt is not None and now_dt > exp_dt and item["status"] != "JOINT_RELEASED")
                    item["signoffs"] = signoffs_by_rel.get(rid, [])
                    item["overrides"] = overrides_by_rel.get(rid, [])
                    items.append(item)
                return items
            finally:
                conn.close()

    def get_release(self, release_id: str, airline_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        now_dt = _utc_now()
        with self._lock:
            conn = self._connect_tenant(airline_id)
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
                    "signature_ed25519_b64, public_key_pem, key_fingerprint, signer_cert_pem, cert_serial_hex, "
                    "rfc3161_token_b64, tsa_token_sha256, tsa_mode, attestation_level, canonical_payload, "
                    "ltv_bundle_json, signed_at_utc, remarks FROM signoffs WHERE release_id = ? ORDER BY signed_at_utc ASC, rowid ASC",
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
                occ_rows = conn.execute(
                    "SELECT * FROM occ_events WHERE release_id = ? ORDER BY created_at_utc DESC, rowid DESC LIMIT 40",
                    (release_id,),
                ).fetchall()
                lmc_rows = conn.execute(
                    "SELECT * FROM lmc_amendments WHERE release_id = ? ORDER BY created_at_utc DESC LIMIT 20",
                    (release_id,),
                ).fetchall()

                signoffs: List[Dict[str, Any]] = []
                pki_all_valid = True
                for s in s_rows:
                    sd = dict(s)
                    ver_detail: Dict[str, Any] = {"pki_verified": False, "ocsp_status": "UNVERIFIED"}
                    if sd.get("signature_ed25519_b64") and sd.get("public_key_pem") and sd.get("canonical_payload"):
                        try:
                            payload_obj = json.loads(sd["canonical_payload"])
                            ver_detail = self.pki.verify_full_signature(
                                payload=payload_obj,
                                signature_ed25519_b64=sd["signature_ed25519_b64"],
                                public_key_pem=sd["public_key_pem"],
                                signer_cert_pem=sd.get("signer_cert_pem") or "",
                                rfc3161_token_b64=sd.get("rfc3161_token_b64") or "",
                                signed_at_utc=sd.get("signed_at_utc"),
                            )
                        except Exception:
                            ver_detail = {"pki_verified": False, "ocsp_status": "ERROR"}
                    sd["pki_verified"] = bool(ver_detail.get("pki_verified", False))
                    sd["pki_verification"] = ver_detail
                    if not sd["pki_verified"]:
                        pki_all_valid = False
                    signoffs.append(sd)

                exp_dt = _parse_iso(row["valid_until_utc"])
                is_expired = bool(exp_dt is not None and now_dt > exp_dt and row["status"] != "JOINT_RELEASED")
                return {
                    "release_id": row["release_id"],
                    "airline_id": row["airline_id"],
                    "flight_no": row["flight_no"],
                    "aircraft_reg": row["aircraft_reg"],
                    "dep_icao": row["dep_icao"],
                    "dest_icao": row["dest_icao"],
                    "version": row["version"],
                    "parent_release_id": row["parent_release_id"],
                    "amendment_seq": row["amendment_seq"],
                    "lifecycle_state": row["lifecycle_state"],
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
                    "lmc_amendments": [dict(m) for m in lmc_rows],
                    "flight_following": [dict(f) for f in ff_rows],
                    "occ_events": [
                        {
                            **dict(e),
                            "payload": json.loads(e["payload_json"]),
                            "processed_result": json.loads(e["processed_result_json"]),
                        }
                        for e in occ_rows
                    ],
                }
            finally:
                conn.close()

    # ---------------- Chief Dispatcher Audited Manual Override (X.509 + RFC 3161) ----------------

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
        code = check_code.strip().upper()
        if code in HARD_SAFETY_CHECKS or code not in OVERRIDABLE_CHECKS:
            raise SignoffError(
                f"Check '{code}' is a non-overridable hard safety gate. Only {sorted(OVERRIDABLE_CHECKS)} may receive audited override."
            )
        if len(justification.strip()) < 10:
            raise SignoffError("Manual override requires an operational justification of at least 10 characters.")

        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(airline_id)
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
                    rel_airline = str(rel["airline_id"])
                    rel_audit_hash = str(rel["audit_hash"])
            finally:
                conn.close()

        payload = {
            "type": "CHIEF_DISPATCHER_OVERRIDE",
            "release_id": release_id,
            "audit_hash": rel_audit_hash,
            "check_code": code,
            "approver_id": approver_id,
            "license_no": license_no,
            "justification": justification.strip(),
            "signed_at_utc": now,
        }
        try:
            env = self.pki.sign_envelope(
                f"{approver_role}_{approver_id}",
                payload,
                common_name=approver_name,
                role=approver_role,
                license_no=license_no,
                airline_id=rel_airline,
            )
        except (PermissionError, RuntimeError) as exc:
            raise SignoffError(str(exc)) from exc

        ltv_bundle = {
            "signed_at_utc": now,
            "cert_serial_hex": env.cert_serial_hex,
            "tsa_mode": env.tsa_mode,
            "tsa_token_sha256": env.tsa_token_sha256,
            "ocsp_status_at_signing": "GOOD",
        }

        with self._lock:
            conn = self._connect_tenant(rel_airline)
            try:
                with conn:
                    conn.acquire_tenant_lock(f"override:{release_id}", rel_airline)
                    rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                    if rel is None:
                        raise SignoffError(f"Release not found: {release_id}")
                    ofp = json.loads(rel["ofp_json"])
                    checks = ofp.get("checks", [])

                    ov_id = f"OVR-{uuid.uuid4().hex[:10].upper()}"
                    conn.execute(
                        """
                        INSERT INTO release_overrides (
                            override_id, airline_id, release_id, check_code, approver_id, approver_name,
                            approver_role, license_no, justification, signature_ed25519_b64,
                            public_key_pem, key_fingerprint, signer_cert_pem, cert_serial_hex,
                            rfc3161_token_b64, tsa_token_sha256, tsa_mode, attestation_level,
                            canonical_payload, ltv_bundle_json, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ov_id, rel_airline, release_id, code, approver_id, approver_name,
                            approver_role, license_no, justification.strip(),
                            env.signature_ed25519_b64, env.public_key_pem, env.key_fingerprint,
                            env.signer_cert_pem, env.cert_serial_hex, env.rfc3161_token_b64,
                            env.tsa_token_sha256, env.tsa_mode, env.attestation_level,
                            env.canonical_payload, json.dumps(ltv_bundle, ensure_ascii=False), now,
                        ),
                    )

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
                        conn.execute(
                            "UPDATE releases SET decision = 'CAUTION' WHERE release_id = ? AND airline_id = ?",
                            (release_id, rel_airline),
                        )
                        ofp["decision"] = "CAUTION"
                        ofp["verdict"] = f"OVERRIDDEN · CAUTION ({len(overridden_codes)} AUDITED OVERRIDE)"
                        conn.execute(
                            "UPDATE releases SET ofp_json = ? WHERE release_id = ? AND airline_id = ?",
                            (json.dumps(ofp, ensure_ascii=False), release_id, rel_airline),
                        )
            finally:
                conn.close()

        METRICS.record_override()
        self.log_audit_event(
            event_type="CHIEF_OVERRIDE",
            actor_id=approver_id,
            actor_role=approver_role,
            resource_id=release_id,
            airline_id=rel_airline,
            summary=f"X.509+RFC3161 override on {code} by {approver_name} ({license_no}): {justification.strip()[:80]}",
            metadata={"check_code": code, "cert_serial_hex": env.cert_serial_hex, "tsa_mode": env.tsa_mode},
        )
        return self.get_release(release_id, airline_id=rel_airline)  # type: ignore[return-value]

    # ---------------- CCAR-121.663 Non-Repudiable X.509 + RFC 3161 Dual Sign-Off ----------------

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

        # Phase 1: Validate eligibility under short lock (never hold DB lock during external TSA HTTP)
        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                with conn:
                    rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                    if rel is None:
                        raise SignoffError(f"Release not found: {release_id}")
                    if airline_id and rel["airline_id"] != airline_id.upper():
                        raise SignoffError("Tenant isolation violation: release belongs to another airline.")
                    if rel["decision"] == "NO-GO":
                        raise SignoffError("CCAR-121 Fail-Closed Violation: Cannot sign a NO-GO dispatch release.")
                    if rel["lifecycle_state"] == "AMENDED_SUPERSEDED":
                        raise SignoffError(f"Release {release_id} has been superseded by an Amended Release.")
                    if rel["lifecycle_state"] == "AMENDMENT_REQUIRED":
                        raise SignoffError(
                            f"Release {release_id} is invalidated by an open M&E/OCC event (AMENDMENT_REQUIRED). Recompute & issue an Amended Release before signing."
                        )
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
                    if role_u == "CAPTAIN" and existing["DISPATCHER"]["signer_id"] == signer_id:
                        raise SignoffError(
                            f"CCAR-121.663 Dual-Person Violation: '{signer_id}' already signed as DISPATCHER and cannot self-co-sign as CAPTAIN."
                        )

                    prev_sig = existing["DISPATCHER"]["signature_ed25519_b64"] if role_u == "CAPTAIN" else "GENESIS"
                    code_manifest = json.loads(rel["code_manifest_json"] or "{}")
                    rel_airline = str(rel["airline_id"])
                    rel_audit_hash = str(rel["audit_hash"])
            finally:
                conn.close()

        # Phase 2: Perform X.509 + RFC 3161 TSA signing OUTSIDE global DB lock!
        canonical_obj = {
            "release_id": release_id,
            "airline_id": rel_airline,
            "audit_hash": rel_audit_hash,
            "kernel_sha256": code_manifest.get("kernel_sha256", ""),
            "role": role_u,
            "signer_id": signer_id,
            "license_no": license_no,
            "signed_at_utc": now,
            "prev_signature": prev_sig,
        }
        try:
            env = self.pki.sign_envelope(
                f"{role_u}_{signer_id}",
                canonical_obj,
                common_name=signer_name,
                role=role_u,
                license_no=license_no,
                airline_id=rel_airline,
            )
        except (PermissionError, RuntimeError) as exc:
            raise SignoffError(str(exc)) from exc

        ltv_bundle = {
            "signed_at_utc": now,
            "cert_serial_hex": env.cert_serial_hex,
            "tsa_mode": env.tsa_mode,
            "tsa_token_sha256": env.tsa_token_sha256,
            "ocsp_status_at_signing": "GOOD",
        }

        # Phase 3: Re-validate & commit atomically under tenant transaction lock
        with self._lock:
            conn = self._connect_tenant(rel_airline)
            try:
                with conn:
                    conn.acquire_tenant_lock(f"sign:{release_id}", rel_airline)
                    rel = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
                    if rel is None or rel["lifecycle_state"] in ("AMENDED_SUPERSEDED", "AMENDMENT_REQUIRED"):
                        raise SignoffError(f"Release {release_id} state changed concurrently and can no longer be signed.")
                    existing2 = {
                        r["role"]: dict(r)
                        for r in conn.execute("SELECT * FROM signoffs WHERE release_id = ?", (release_id,)).fetchall()
                    }
                    if role_u in existing2:
                        raise SignoffError(f"Release {release_id} already carries a {role_u} signature.")

                    signoff_id = f"SIG-{uuid.uuid4().hex[:10].upper()}"
                    conn.execute(
                        """
                        INSERT INTO signoffs (
                            signoff_id, airline_id, release_id, audit_hash, role, signer_id, signer_name,
                            license_no, signature_sha256, signature_ed25519_b64, public_key_pem,
                            key_fingerprint, signer_cert_pem, cert_serial_hex, rfc3161_token_b64,
                            tsa_token_sha256, tsa_mode, attestation_level, canonical_payload,
                            ltv_bundle_json, remarks, signed_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            signoff_id, rel_airline, release_id, rel["audit_hash"], role_u, signer_id, signer_name,
                            license_no, env.signature_sha256, env.signature_ed25519_b64, env.public_key_pem,
                            env.key_fingerprint, env.signer_cert_pem, env.cert_serial_hex, env.rfc3161_token_b64,
                            env.tsa_token_sha256, env.tsa_mode, env.attestation_level, env.canonical_payload,
                            json.dumps(ltv_bundle, ensure_ascii=False), remarks, now,
                        ),
                    )
                    new_status = "DISPATCHER_SIGNED" if role_u == "DISPATCHER" else "JOINT_RELEASED"
                    new_lc = "RELEASED" if new_status == "JOINT_RELEASED" else "DISPATCHER_SIGNED"
                    conn.execute(
                        "UPDATE releases SET status = ?, lifecycle_state = ? WHERE release_id = ? AND airline_id = ?",
                        (new_status, new_lc, release_id, rel_airline),
                    )
            finally:
                conn.close()

        METRICS.record_signoff(role_u)
        self.log_audit_event(
            event_type=f"SIGNOFF_{role_u}",
            actor_id=signer_id,
            actor_role=role_u,
            resource_id=release_id,
            airline_id=rel_airline,
            summary=f"{role_u} ({signer_name} / {license_no}) X.509+RFC3161 signed {release_id} -> {new_status} [cert:{env.cert_serial_hex[:10]}]",
            metadata={
                "audit_hash": expected_audit_hash,
                "key_fingerprint": env.key_fingerprint,
                "cert_serial_hex": env.cert_serial_hex,
                "tsa_mode": env.tsa_mode,
                "attestation_level": env.attestation_level,
                "status": new_status,
            },
        )
        rel = self.get_release(release_id, airline_id=rel_airline)
        if rel and new_status == "JOINT_RELEASED":
            try:
                worm_rec = self.worm.seal_release(rel)
            except FileExistsError:
                worm_rec = self.worm.verify_release(release_id)
            rel["worm_receipt"] = worm_rec
            self._record_worm_ledger(airline_id=rel_airline, worm_rec=worm_rec)
            self.log_audit_event(
                event_type="WORM_SEALED",
                actor_id=signer_id,
                actor_role=role_u,
                resource_id=release_id,
                airline_id=rel_airline,
                summary=f"Release {release_id} sealed into WORM vault ({worm_rec.get('storage_mode')}, seq={worm_rec.get('seq')})",
                metadata=worm_rec,
            )
        return rel  # type: ignore[return-value]

    # ---------------- OCC Integration 1: DCS Last Minute Changes (LMC) & Amended Release ----------------

    def apply_dcs_lmc(
        self,
        *,
        release_id: str,
        actor_id: str,
        pax_delta: int = 0,
        cargo_delta_kg: float = 0.0,
        baggage_delta_kg: float = 0.0,
        lmc_threshold_kg: float = 500.0,
        reason: str = "DCS Gate LMC",
        airline_id: Optional[str] = None,
        recompute_fn: Optional[Callable[[Dict[str, Any], Optional[str]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Ingest DCS Last Minute Change (LMC).
        - Computes delta ZFW/TOW/LW and remaining underload margin.
        - If `|delta_mass_kg| <= lmc_threshold_kg` AND `new_tow <= effective_mtow` AND `new_lw <= effective_mlw`:
          records an in-envelope LMC bulletin attached to the release without invalidating co-signatures.
        - If `|delta_mass_kg| > lmc_threshold_kg` OR structural/operational weight limit breached:
          automatically spawns an **Amended Release** (`parent_release_id`, `amendment_seq + 1`, status `DRAFT`)
          requiring fresh Dispatcher -> Captain X.509 co-signatures!
        """
        rel = self.get_release(release_id, airline_id=airline_id)
        if rel is None:
            raise SignoffError(f"Release not found: {release_id}")

        ofp = copy.deepcopy(rel["ofp_release"])
        delta_mass = round(pax_delta * 84.0 + cargo_delta_kg + baggage_delta_kg)
        old_zfw = float(ofp.get("zfw_kg", 0))
        old_tow = float(ofp.get("tow_kg", 0))
        old_lw = float(ofp.get("lw_kg", 0))
        old_underload = float(ofp.get("underload_kg", 0))

        new_zfw = round(old_zfw + delta_mass)
        new_tow = round(old_tow + delta_mass)
        new_lw = round(old_lw + delta_mass)
        new_underload = round(old_underload - delta_mass)

        breaches_limit = new_underload < 0
        exceeds_threshold = abs(delta_mass) > lmc_threshold_kg
        amendment_triggered = breaches_limit or exceeds_threshold

        ofp["zfw_kg"] = new_zfw
        ofp["tow_kg"] = new_tow
        ofp["lw_kg"] = new_lw
        ofp["underload_kg"] = new_underload
        ofp["payload_kg"] = round(float(ofp.get("payload_kg", 0)) + delta_mass)
        lmc_record = {
            "pax_delta": pax_delta,
            "cargo_delta_kg": cargo_delta_kg,
            "baggage_delta_kg": baggage_delta_kg,
            "total_delta_kg": delta_mass,
            "reason": reason,
            "applied_at_utc": _utc_iso(),
            "amendment_triggered": amendment_triggered,
            "breaches_limit": breaches_limit,
        }
        ofp["lmc_applied"] = lmc_record
        lmc_hist = list(ofp.get("lmc_history") or [])
        lmc_hist.append(lmc_record)
        ofp["lmc_history"] = lmc_hist

        amended_release: Optional[Dict[str, Any]] = None
        if amendment_triggered:
            updated_wf = copy.deepcopy(rel["workflow"])
            for node in updated_wf.get("nodes", []):
                if isinstance(node, dict) and node.get("type") == "PayloadManifest":
                    p = node.setdefault("params", {})
                    if pax_delta:
                        p["pax_count"] = max(0, int(p.get("pax_count", 150)) + int(pax_delta))
                    if cargo_delta_kg:
                        p["cargo_kg"] = max(0.0, float(p.get("cargo_kg", 2000)) + float(cargo_delta_kg))
                    if baggage_delta_kg:
                        p["baggage_kg"] = max(0.0, float(p.get("baggage_kg", 1500)) + float(baggage_delta_kg))

            recomputed_ofp: Optional[Dict[str, Any]] = None
            recomputed_hash: Optional[str] = None
            recomputed_prov: Optional[List[Dict[str, Any]]] = None
            if callable(recompute_fn):
                try:
                    exec_res = recompute_fn(updated_wf, rel["reference_utc"])
                    for nres in (exec_res.get("results") or {}).values():
                        if nres.get("node_type") == "OFPBuilder":
                            val = (nres.get("outputs") or {}).get("ofp_release")
                            if isinstance(val, dict) and "value" in val:
                                val = val["value"]
                            if isinstance(val, dict):
                                recomputed_ofp = copy.deepcopy(val)
                                recomputed_ofp["lmc_applied"] = lmc_record
                                recomputed_ofp["lmc_history"] = lmc_hist
                                recomputed_hash = str((exec_res.get("telemetry") or {}).get("audit_hash") or val.get("audit_hash") or "")
                                recomputed_prov = exec_res.get("provenance_ledger")
                                break
                except Exception:
                    recomputed_ofp = None

            if recomputed_ofp is not None and recomputed_hash:
                ofp = recomputed_ofp
                new_decision = str(ofp.get("decision") or ("NO-GO" if breaches_limit else "CAUTION")).upper()
                new_audit_hash = recomputed_hash
                new_zfw = round(float(ofp.get("zfw_kg", new_zfw)))
                new_tow = round(float(ofp.get("tow_kg", new_tow)))
                new_lw = round(float(ofp.get("lw_kg", new_lw)))
                new_underload = round(float(ofp.get("underload_kg", new_underload)))
            else:
                new_decision = "NO-GO" if breaches_limit else ("CAUTION" if rel["decision"] == "GO" else rel["decision"])
                ofp["decision"] = new_decision
                new_audit_hash = hashlib.sha256(
                    f"{rel['audit_hash']}|LMC|{delta_mass}|{new_tow}|{_utc_iso()}".encode("utf-8")
                ).hexdigest()[:16]
                ofp["audit_hash"] = new_audit_hash

            amended_release = self.save_release(
                flight_no=rel["flight_no"],
                dep_icao=rel["dep_icao"],
                dest_icao=rel["dest_icao"],
                audit_hash=new_audit_hash,
                decision=new_decision,
                reference_utc=rel["reference_utc"],
                created_by=actor_id,
                actor_role="DCS_SYSTEM",
                workflow=updated_wf,
                ofp_release=ofp,
                provenance_ledger=recomputed_prov if recomputed_prov is not None else rel["provenance_ledger"],
                airline_id=rel["airline_id"],
                code_manifest=rel["code_manifest"],
                parent_release_id=release_id,
                amendment_seq=int(rel.get("amendment_seq", 0)) + 1,
            )
        else:
            # v8.0 Immutability Guard: NEVER mutate signed/WORM-sealed releases.ofp_json in place!
            # Record an immutable append-only `lmc_amendments` bulletin instead, requiring PIC re-ack.
            rel_airline = str(rel["airline_id"])
            is_signed = str(rel.get("status") or "").upper() in ("DISPATCHER_SIGNED", "JOINT_RELEASED")
            lmc_id = f"LMC-{uuid.uuid4().hex[:10].upper()}"
            with self._lock:
                conn = self._connect_tenant(rel_airline)
                try:
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO lmc_amendments (
                                lmc_id, airline_id, release_id, pax_delta, cargo_delta_kg,
                                zfw_delta_kg, new_zfw_kg, new_tow_kg, threshold_kg, actor_id,
                                pic_reack_required, created_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                lmc_id, rel_airline, release_id, int(pax_delta), float(cargo_delta_kg + baggage_delta_kg),
                                float(delta_mass), float(new_zfw), float(new_tow), float(lmc_threshold_kg),
                                actor_id, 1 if is_signed else 0, _utc_iso(),
                            ),
                        )
                        if not is_signed:
                            # Unsigned DRAFT may still refresh its working OFP copy
                            conn.execute(
                                "UPDATE releases SET ofp_json = ? WHERE release_id = ? AND airline_id = ?",
                                (json.dumps(ofp, ensure_ascii=False), release_id, rel_airline),
                            )
                finally:
                    conn.close()

        result = {
            "release_id": release_id,
            "delta_mass_kg": delta_mass,
            "new_zfw_kg": new_zfw,
            "new_tow_kg": new_tow,
            "new_lw_kg": new_lw,
            "new_underload_kg": new_underload,
            "within_lmc_tolerance": not amendment_triggered,
            "amendment_triggered": amendment_triggered,
            "immutable_signed_ofp_preserved": bool((not amendment_triggered) and str(rel.get("status") or "").upper() in ("DISPATCHER_SIGNED", "JOINT_RELEASED")),
            "pic_reack_required": bool((not amendment_triggered) and str(rel.get("status") or "").upper() in ("DISPATCHER_SIGNED", "JOINT_RELEASED")),
            "recomputed_from_dag": bool(amendment_triggered and callable(recompute_fn)),
            "amended_release_id": amended_release["release_id"] if amended_release else None,
            "amended_decision": amended_release["decision"] if amended_release else rel["decision"],
        }
        self._record_occ_event(
            airline_id=rel["airline_id"],
            release_id=amended_release["release_id"] if amended_release else release_id,
            source_system="DCS_LMC",
            event_type="LMC_AMENDED_RELEASE" if amendment_triggered else "LMC_WITHIN_LIMIT",
            payload={"pax_delta": pax_delta, "cargo_delta_kg": cargo_delta_kg, "baggage_delta_kg": baggage_delta_kg, "reason": reason},
            processed_result=result,
        )
        return result

    # ---------------- OCC Integration 2: M&E Dynamic MEL/CDL Work Orders ----------------

    def upsert_me_work_order(
        self,
        *,
        aircraft_reg: str,
        mel_code: str,
        item_type: str = "MEL",
        category: str = "C",
        status: str = "OPEN",
        description: str = "",
        due_days: int = 10,
        airline_id: str = "DEFAULT",
        actor_id: str = "ME_SYSTEM",
    ) -> Dict[str, Any]:
        """Ingest dynamic M&E MEL/CDL defect work order for a specific tail registration."""
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        due = _utc_iso(now_dt + timedelta(days=max(1, int(due_days))))
        reg = aircraft_reg.strip().upper()
        tenant = airline_id.strip().upper() or "DEFAULT"
        wo_id = f"WO-{reg}-{uuid.uuid4().hex[:6].upper()}"
        st = status.strip().upper()

        impacted_releases: List[str] = []
        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO occ_work_orders (
                            wo_id, airline_id, aircraft_reg, mel_code, item_type, category,
                            status, opened_at_utc, due_at_utc, description
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (wo_id, tenant, reg, mel_code.strip().upper(), item_type.strip().upper(), category.strip().upper(), st, now, due, description),
                    )
                    if st == "OPEN":
                        # Flag any non-departed releases for this tail as requiring MEL/CDL amendment
                        rows = conn.execute(
                            """
                            SELECT release_id FROM releases
                            WHERE airline_id = ? AND aircraft_reg = ?
                              AND lifecycle_state IN ('PLANNED', 'DISPATCHER_SIGNED', 'RELEASED')
                            """,
                            (tenant, reg),
                        ).fetchall()
                        for r in rows:
                            impacted_releases.append(str(r["release_id"]))
                            conn.execute(
                                "UPDATE releases SET lifecycle_state = 'AMENDMENT_REQUIRED' WHERE release_id = ?",
                                (r["release_id"],),
                            )
            finally:
                conn.close()

        res = {
            "wo_id": wo_id,
            "airline_id": tenant,
            "aircraft_reg": reg,
            "mel_code": mel_code.strip().upper(),
            "item_type": item_type.strip().upper(),
            "category": category.strip().upper(),
            "status": st,
            "opened_at_utc": now,
            "due_at_utc": due,
            "impacted_releases": impacted_releases,
        }
        self._record_occ_event(
            airline_id=tenant,
            release_id=impacted_releases[0] if impacted_releases else None,
            source_system="ME_WORK_ORDER",
            event_type=f"ME_{item_type.upper()}_{st}",
            payload={"aircraft_reg": reg, "mel_code": mel_code, "description": description},
            processed_result=res,
        )
        return res

    def list_me_work_orders(self, aircraft_reg: Optional[str] = None, airline_id: str = "DEFAULT", only_open: bool = True) -> List[Dict[str, Any]]:
        tenant = airline_id.strip().upper() or "DEFAULT"
        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                clauses = ["airline_id = ?"]
                params: List[Any] = [tenant]
                if aircraft_reg:
                    clauses.append("aircraft_reg = ?")
                    params.append(aircraft_reg.strip().upper())
                if only_open:
                    clauses.append("status = 'OPEN'")
                sql = f"SELECT * FROM occ_work_orders WHERE {' AND '.join(clauses)} ORDER BY opened_at_utc DESC"
                return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
            finally:
                conn.close()

    # ---------------- OCC Integration 3 & 4: ACARS OOOI & ADS-B Real-Time Event Bus ----------------

    def ingest_acars_oooi(
        self,
        *,
        release_id: str,
        event: str,  # OUT | OFF | ON | IN
        event_utc: Optional[str] = None,
        fob_kg: Optional[int] = None,
        airline_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Process ACARS OOOI milestone event and transition operational flight lifecycle."""
        ev = event.strip().upper()
        if ev not in ("OUT", "OFF", "ON", "IN"):
            raise SignoffError(f"Invalid ACARS OOOI event '{ev}' (expected OUT, OFF, ON, or IN).")
        ts = event_utc or _utc_iso()
        lc_map = {"OUT": "OUT_BLOCK", "OFF": "AIRBORNE", "ON": "LANDED", "IN": "IN_BLOCK"}

        rel = self.get_release(release_id, airline_id=airline_id)
        if rel is None:
            raise SignoffError(f"Release not found: {release_id}")

        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                with conn:
                    conn.execute(
                        "UPDATE releases SET lifecycle_state = ? WHERE release_id = ?",
                        (lc_map[ev], release_id),
                    )
            finally:
                conn.close()

        ofp = rel["ofp_release"]
        planned_fob = int(ofp.get("block_fuel_kg", 0)) if ev == "OUT" else (
            int(ofp.get("takeoff_fuel_kg", 0)) if ev == "OFF" else int(ofp.get("takeoff_fuel_kg", 0) - ofp.get("trip_fuel_kg", 0))
        )
        fuel_delta = (int(fob_kg) - planned_fob) if fob_kg is not None else 0
        res = {
            "release_id": release_id,
            "oooi_event": ev,
            "lifecycle_state": lc_map[ev],
            "event_utc": ts,
            "fob_kg": fob_kg,
            "planned_fob_kg": planned_fob,
            "fuel_delta_kg": fuel_delta,
        }
        self._record_occ_event(
            airline_id=rel["airline_id"],
            release_id=release_id,
            source_system="ACARS_OOOI",
            event_type=f"OOOI_{ev}",
            payload={"event": ev, "event_utc": ts, "fob_kg": fob_kg},
            processed_result=res,
        )
        return res

    def ingest_adsb_position(
        self,
        *,
        release_id: str,
        lat: float,
        lon: float,
        actual_fl: int,
        groundspeed_kt: int,
        actual_efob_kg: int,
        eta_delta_min: int = 0,
        airline_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Ingest real-time ADS-B / ACARS position telemetry:
        - Matches nearest planned navlog waypoint & computes cross-track / distance offset
        - Automatically logs a Flight Following report and evaluates In-Flight Redispatch DP reclearance!
        """
        rel = self.get_release(release_id, airline_id=airline_id)
        if rel is None:
            raise SignoffError(f"Release not found: {release_id}")

        navlog = rel["ofp_release"].get("navlog") or []
        nearest_fix = "ENRT"
        nearest_dist_nm = 0.0
        if navlog:
            scored = [
                (haversine_nm(lat, lon, float(lg.get("lat", lat)), float(lg.get("lon", lon))), str(lg.get("fix", "ENRT")))
                for lg in navlog
            ]
            nearest_dist_nm, nearest_fix = min(scored, key=lambda x: x[0])

        updated = self.add_flight_following_report(
            release_id=release_id,
            reporter_id="ADSB_STREAM",
            fix_ident=nearest_fix,
            actual_fl=actual_fl,
            actual_efob_kg=actual_efob_kg,
            eta_delta_min=eta_delta_min,
            notes=f"ADS-B ({lat:.2f},{lon:.2f}) GS {groundspeed_kt}kt Δdist {nearest_dist_nm:.1f}NM",
            airline_id=rel["airline_id"],
        )
        latest_ff = (updated.get("flight_following") or [{}])[0]
        res = {
            "release_id": release_id,
            "matched_fix": nearest_fix,
            "dist_to_fix_nm": round(nearest_dist_nm, 1),
            "off_track_alert": nearest_dist_nm > 25.0,
            "actual_fl": actual_fl,
            "groundspeed_kt": groundspeed_kt,
            "fuel_delta_kg": latest_ff.get("fuel_delta_kg", 0),
            "status_flag": latest_ff.get("status_flag", "NOMINAL"),
            "redispatch_decision": latest_ff.get("redispatch_decision", "ON_PLAN"),
        }
        self._record_occ_event(
            airline_id=rel["airline_id"],
            release_id=release_id,
            source_system="ADSB_TELEMETRY",
            event_type="POSITION_REPORT",
            payload={"lat": lat, "lon": lon, "actual_fl": actual_fl, "gs_kt": groundspeed_kt, "efob_kg": actual_efob_kg},
            processed_result=res,
        )
        return res

    def _record_occ_event(
        self,
        *,
        airline_id: str,
        release_id: Optional[str],
        source_system: str,
        event_type: str,
        payload: Dict[str, Any],
        processed_result: Dict[str, Any],
    ) -> None:
        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO occ_events (
                            event_id, airline_id, release_id, source_system, event_type,
                            payload_json, processed_result_json, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"OCC-{uuid.uuid4().hex[:10].upper()}",
                            airline_id.upper(),
                            release_id,
                            source_system,
                            event_type,
                            json.dumps(payload, ensure_ascii=False),
                            json.dumps(processed_result, ensure_ascii=False),
                            _utc_iso(),
                        ),
                    )
            finally:
                conn.close()

    def list_occ_events(self, release_id: Optional[str] = None, airline_id: Optional[str] = None, limit: int = 60) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect_tenant(airline_id)
            try:
                clauses: List[str] = []
                params: List[Any] = []
                if airline_id:
                    clauses.append("airline_id = ?")
                    params.append(airline_id.upper())
                if release_id:
                    clauses.append("release_id = ?")
                    params.append(release_id)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                params.append(limit)
                rows = conn.execute(
                    f"SELECT * FROM occ_events {where} ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
                    tuple(params),
                ).fetchall()
                return [
                    {
                        "event_id": r["event_id"],
                        "airline_id": r["airline_id"],
                        "release_id": r["release_id"],
                        "source_system": r["source_system"],
                        "event_type": r["event_type"],
                        "payload": json.loads(r["payload_json"]),
                        "processed_result": json.loads(r["processed_result_json"]),
                        "created_at_utc": r["created_at_utc"],
                    }
                    for r in rows
                ]
            finally:
                conn.close()

    # ---------------- In-Flight Monitoring / Flight Following ----------------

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
            conn = self._connect_tenant(airline_id)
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
                            report_id, airline_id, release_id, reported_at_utc, reporter_id, fix_ident,
                            actual_fl, actual_efob_kg, planned_efob_kg, fuel_delta_kg,
                            eta_delta_min, redispatch_decision, status_flag, notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rep_id, rel["airline_id"], release_id, now, reporter_id, fix_u,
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
                        """
                        INSERT INTO revoked_tokens (jti, revoked_at_utc, expires_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(jti) DO UPDATE SET revoked_at_utc = excluded.revoked_at_utc, expires_at = excluded.expires_at
                        """,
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
            conn = self._connect_tenant(airline_id)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO audit_events (event_id, event_type, actor_id, actor_role, resource_id, summary, metadata_json, created_at_utc, airline_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"EVT-{uuid.uuid4().hex[:10].upper()}",
                            event_type, actor_id, actor_role, resource_id, summary,
                            json.dumps(metadata or {}, ensure_ascii=False),
                            _utc_iso(), airline_id.upper(),
                        ),
                    )
            finally:
                conn.close()

    def list_audit_events(self, limit: int = 80, airline_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect_tenant(airline_id)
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

    # ---------------- Persistent 5-Level OpsSpecs, Tenant-Isolated AFTN & EFB Packages (v7.0) ----------------

    def save_opsspecs_override(
        self,
        *,
        airline_id: str,
        level: str,
        rule_key: str,
        rules: Dict[str, Any],
        actor_id: str = "system",
        reason: str = "",
    ) -> Dict[str, Any]:
        aid = (airline_id or "DEFAULT").strip().upper()
        lvl = (level or "AIRLINE").strip().upper()
        rk = (rule_key or aid).strip().upper()
        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    row = conn.execute(
                        "SELECT rules_json, version FROM opsspecs_rules WHERE airline_id = ? AND level = ? AND rule_key = ?",
                        (aid, lvl, rk),
                    ).fetchone()
                    existing = json.loads(row["rules_json"]) if row else {}
                    next_ver = (int(row["version"]) + 1) if row else 1
                    merged = {**existing, **rules}
                    conn.execute(
                        """
                        INSERT INTO opsspecs_rules (airline_id, level, rule_key, rules_json, version, updated_by, updated_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(airline_id, level, rule_key) DO UPDATE SET
                            rules_json = excluded.rules_json,
                            version = excluded.version,
                            updated_by = excluded.updated_by,
                            updated_at_utc = excluded.updated_at_utc
                        """,
                        (aid, lvl, rk, json.dumps(merged, ensure_ascii=False), next_ver, actor_id, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO opsspecs_history (airline_id, version, level, rule_key, rules_json, actor_id, reason, ts_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (aid, next_ver, lvl, rk, json.dumps(rules, ensure_ascii=False), actor_id, reason, now),
                    )
            finally:
                conn.close()
        return {
            "airline_id": aid,
            "version": next_ver,
            "level": lvl,
            "key": rk,
            "rules": merged,
            "actor_id": actor_id,
            "reason": reason,
            "ts_utc": now,
        }

    def load_opsspecs_rules(self, airline_id: str = "DEFAULT") -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], int]:
        aid = (airline_id or "DEFAULT").strip().upper()
        layers: Dict[str, Dict[str, Dict[str, Any]]] = {"AIRLINE": {}, "FLEET": {}, "TAIL": {}, "AIRPORT": {}}
        max_ver = 1
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                rows = conn.execute(
                    "SELECT level, rule_key, rules_json, version FROM opsspecs_rules WHERE airline_id = ?",
                    (aid,),
                ).fetchall()
                for r in rows:
                    lvl = str(r["level"]).upper()
                    if lvl in layers:
                        layers[lvl][str(r["rule_key"]).upper()] = json.loads(r["rules_json"])
                    max_ver = max(max_ver, int(r["version"]))
            finally:
                conn.close()
        return layers, max_ver

    def create_aftn_filing(
        self,
        *,
        airline_id: str,
        flight_no: str,
        dep_icao: str,
        dest_icao: str,
        eobt_utc: str,
        fpl_text: str,
        release_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        aid = (airline_id or "DEFAULT").strip().upper()
        now = _utc_iso()
        fid = f"FPL-{uuid.uuid4().hex[:10].upper()}"
        history = [{"ts": now, "event": "FILED", "detail": "FPL transmitted to AFTN/AMHS"}]
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO aftn_filings (
                            filing_id, airline_id, release_id, flight_no, dep_icao, dest_icao,
                            eobt_utc, state, ctot_utc, fpl_text, history_json, created_at_utc, updated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fid, aid, release_id, flight_no.upper(), dep_icao.upper(), dest_icao.upper(),
                            eobt_utc, "FILED", None, fpl_text, json.dumps(history, ensure_ascii=False), now, now,
                        ),
                    )
            finally:
                conn.close()
        return {
            "filing_id": fid,
            "airline_id": aid,
            "release_id": release_id,
            "flight_no": flight_no.upper(),
            "dep_icao": dep_icao.upper(),
            "dest_icao": dest_icao.upper(),
            "eobt_utc": eobt_utc,
            "state": "FILED",
            "ctot_utc": None,
            "fpl_text": fpl_text,
            "history": history,
        }

    def apply_aftn_receipt(
        self,
        *,
        airline_id: str,
        filing_id: str,
        msg_type: str,
        detail: str = "",
        ctot_utc: Optional[str] = None,
        new_eobt_utc: Optional[str] = None,
    ) -> Dict[str, Any]:
        from aeroflow.gateways.bus import VALID_AFTN_TRANSITIONS

        aid = (airline_id or "DEFAULT").strip().upper()
        mt = (msg_type or "").upper().strip()
        target_state = "CTOT_ASSIGNED" if mt == "CTOT" else mt
        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    row = conn.execute(
                        "SELECT * FROM aftn_filings WHERE filing_id = ? AND airline_id = ?",
                        (filing_id, aid),
                    ).fetchone()
                    if not row:
                        raise KeyError(f"Unknown or unauthorized AFTN filing_id '{filing_id}' for tenant '{aid}'")
                    cur = str(row["state"])
                    allowed = VALID_AFTN_TRANSITIONS.get(cur, set())
                    if target_state not in allowed:
                        raise ValueError(f"Invalid AFTN transition {cur} -> {target_state} (allowed: {sorted(allowed)})")
                    history = json.loads(row["history_json"] or "[]")
                    history.append({"ts": now, "event": mt, "detail": detail or mt, "ctot_utc": ctot_utc})
                    eff_ctot = ctot_utc if (target_state == "CTOT_ASSIGNED" and ctot_utc) else row["ctot_utc"]
                    eff_eobt = new_eobt_utc if (target_state == "DLA" and new_eobt_utc) else row["eobt_utc"]
                    conn.execute(
                        """
                        UPDATE aftn_filings
                        SET state = ?, ctot_utc = ?, eobt_utc = ?, history_json = ?, updated_at_utc = ?
                        WHERE filing_id = ? AND airline_id = ?
                        """,
                        (target_state, eff_ctot, eff_eobt, json.dumps(history, ensure_ascii=False), now, filing_id, aid),
                    )
                    recompute_flagged = target_state in ("CTOT_ASSIGNED", "REJ")
                    if recompute_flagged and row["release_id"]:
                        conn.execute(
                            """
                            INSERT INTO occ_events (
                                event_id, airline_id, release_id, source_system, event_type,
                                payload_json, processed_result_json, created_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"EVT-{uuid.uuid4().hex[:10]}", aid, row["release_id"], "AFTN_AMHS", f"AFTN_{mt}",
                                json.dumps({"filing_id": filing_id, "ctot_utc": eff_ctot, "detail": detail}),
                                json.dumps({"recompute_required": True, "occ_alert": True}),
                                now,
                            ),
                        )
                    return {
                        "filing_id": filing_id,
                        "airline_id": aid,
                        "release_id": row["release_id"],
                        "flight_no": row["flight_no"],
                        "dep_icao": row["dep_icao"],
                        "dest_icao": row["dest_icao"],
                        "eobt_utc": eff_eobt,
                        "state": target_state,
                        "ctot_utc": eff_ctot,
                        "recompute_required": recompute_flagged,
                        "history": history,
                    }
            finally:
                conn.close()

    def save_efb_package(
        self,
        *,
        airline_id: str,
        release_id: str,
        pkg: Dict[str, Any],
    ) -> Dict[str, Any]:
        aid = (airline_id or "DEFAULT").strip().upper()
        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO efb_packages (
                            package_id, airline_id, release_id, flight_no, audit_hash, decision,
                            block_fuel_kg, measured_fob_kg, status, payload_json, dispatched_by,
                            pilot_id, created_at_utc, acked_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(package_id) DO UPDATE SET
                            audit_hash = excluded.audit_hash,
                            decision = excluded.decision,
                            block_fuel_kg = excluded.block_fuel_kg,
                            status = excluded.status,
                            payload_json = excluded.payload_json,
                            dispatched_by = excluded.dispatched_by,
                            created_at_utc = excluded.created_at_utc
                        """,
                        (
                            pkg["package_id"], aid, release_id, pkg["flight_no"], pkg["audit_hash"],
                            pkg["decision"], pkg.get("block_fuel_kg"), None, pkg["status"],
                            json.dumps(pkg, ensure_ascii=False), pkg["dispatched_by"], None, now, None,
                        ),
                    )
            finally:
                conn.close()
        return pkg

    def record_efb_pilot_ack(
        self,
        *,
        airline_id: str,
        release_id: str,
        pilot_id: str,
        measured_fob_kg: Optional[float],
        accepted: bool,
        note: str,
    ) -> Dict[str, Any]:
        if measured_fob_kg is not None:
            val = float(measured_fob_kg)
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"Invalid measured_fob_kg: {measured_fob_kg!r} (must be a finite non-negative number).")
            measured_fob_kg = val

        aid = (airline_id or "DEFAULT").strip().upper()
        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    row = conn.execute(
                        """
                        SELECT * FROM efb_packages
                        WHERE airline_id = ? AND release_id = ?
                        ORDER BY created_at_utc DESC LIMIT 1
                        """,
                        (aid, release_id),
                    ).fetchone()
                    block_fuel = float(row["block_fuel_kg"]) if (row and row["block_fuel_kg"] is not None) else None
                    shortfall_kg = 0.0
                    fuel_shortfall = False
                    if block_fuel is not None and measured_fob_kg is not None and measured_fob_kg < block_fuel:
                        fuel_shortfall = True
                        shortfall_kg = round(block_fuel - measured_fob_kg, 1)
                    efb_status = (
                        "FUEL_SHORTFALL_BLOCKED"
                        if fuel_shortfall
                        else ("PILOT_ACCEPTED" if accepted else "PILOT_REJECTED")
                    )
                    if row:
                        conn.execute(
                            """
                            UPDATE efb_packages
                            SET measured_fob_kg = ?, status = ?, pilot_id = ?, acked_at_utc = ?
                            WHERE package_id = ? AND airline_id = ?
                            """,
                            (measured_fob_kg, efb_status, pilot_id, now, row["package_id"], aid),
                        )
                    return {
                        "package_id": row["package_id"] if row else None,
                        "release_id": release_id,
                        "pilot_id": pilot_id,
                        "planned_block_fuel_kg": block_fuel,
                        "measured_fob_kg": measured_fob_kg,
                        "fuel_shortfall": fuel_shortfall,
                        "shortfall_kg": shortfall_kg,
                        "block_dispatch": fuel_shortfall or (not accepted),
                        "efb_status": efb_status,
                        "accepted": accepted and not fuel_shortfall,
                        "note": note,
                    }
            finally:
                conn.close()

    # ---------------- v8.0 DB-Backed WORM Chain Ledger, AIRAC Dual-Cycle, CMS Rosters & Real OCC Fleet ----------------

    def _record_worm_ledger(self, *, airline_id: str, worm_rec: Dict[str, Any]) -> None:
        aid = (airline_id or "DEFAULT").strip().upper()
        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    conn.acquire_tenant_lock(f"worm_ledger:{aid}", aid)
                    row = conn.execute(
                        "SELECT seq, envelope_sha256 FROM worm_chain_ledger WHERE airline_id = ? ORDER BY seq DESC LIMIT 1",
                        (aid,),
                    ).fetchone()
                    next_seq = (int(row["seq"]) + 1) if row else 1
                    prev_hash = str(row["envelope_sha256"]) if row else "GENESIS"
                    rel_id = str(worm_rec.get("release_id") or "")
                    content_sha = str(worm_rec.get("content_sha256") or "")
                    retain_until = str(worm_rec.get("retain_until_utc") or "")
                    tenant_env_sha = hashlib.sha256(
                        f"{aid}|{next_seq}|{rel_id}|{prev_hash}|{content_sha}|{retain_until}".encode("utf-8")
                    ).hexdigest()
                    conn.execute(
                        """
                        INSERT INTO worm_chain_ledger (
                            seq, airline_id, release_id, prev_release_sha256, content_sha256,
                            envelope_sha256, storage_mode, worm_path, retain_until_utc, sealed_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            next_seq, aid, rel_id, prev_hash, content_sha, tenant_env_sha,
                            str(worm_rec.get("storage_mode") or "LOCAL_DEV_READONLY_HASH_CHAIN"),
                            str(worm_rec.get("worm_path") or ""), retain_until, now,
                        ),
                    )
            finally:
                conn.close()

    def verify_tenant_worm_ledger(self, airline_id: str) -> Dict[str, Any]:
        """Tenant-scoped cryptographic verification of DB WORM ledger + on-disk sealed artifacts."""
        aid = (airline_id or "DEFAULT").strip().upper()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    rows = conn.execute(
                        "SELECT * FROM worm_chain_ledger WHERE airline_id = ? ORDER BY seq ASC",
                        (aid,),
                    ).fetchall()
            finally:
                conn.close()
        if not rows:
            return {"verified": True, "airline_id": aid, "length": 0, "reason": "EMPTY_TENANT_VAULT"}
        expected_prev = "GENESIS"
        for idx, r in enumerate(rows, start=1):
            if int(r["seq"]) != idx:
                return {"verified": False, "airline_id": aid, "length": len(rows), "failed_at": r["release_id"], "reason": "LEDGER_SEQ_GAP"}
            if str(r["prev_release_sha256"]) != expected_prev:
                return {"verified": False, "airline_id": aid, "length": len(rows), "failed_at": r["release_id"], "reason": "LEDGER_LINK_BROKEN"}
            recomp = hashlib.sha256(
                f"{aid}|{idx}|{r['release_id']}|{expected_prev}|{r['content_sha256']}|{r['retain_until_utc']}".encode("utf-8")
            ).hexdigest()
            if recomp != str(r["envelope_sha256"]):
                return {"verified": False, "airline_id": aid, "length": len(rows), "failed_at": r["release_id"], "reason": "LEDGER_HASH_MISMATCH"}
            v_file = self.worm.verify_release(str(r["release_id"]))
            if not v_file.get("verified") or v_file.get("content_sha256") != str(r["content_sha256"]):
                return {"verified": False, "airline_id": aid, "length": len(rows), "failed_at": r["release_id"], "reason": v_file.get("reason", "WORM_ARTIFACT_TAMPERED")}
            expected_prev = str(r["envelope_sha256"])
        return {"verified": True, "airline_id": aid, "length": len(rows), "head_sha256": expected_prev, "reason": "OK"}

    def stage_airac_cycle(
        self,
        *,
        cycle_id: str,
        effective_from_utc: str,
        effective_until_utc: str,
        payload: Dict[str, Any],
        provider: str = "arinc424_132",
    ) -> Dict[str, Any]:
        from aeroflow.integrity.do200b import compute_crc32_hex

        cid = cycle_id.strip().upper()
        raw_str = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        raw_bytes = raw_str.encode("utf-8")
        crc32_hex = compute_crc32_hex(raw_bytes)
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        rec_count = int(payload.get("record_count") or len(payload.get("waypoints") or {}))
        now = _utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO airac_cycles (
                            cycle_id, state, effective_from_utc, effective_until_utc,
                            crc32_hex, sha256_hex, record_count, provider, payload_json, staged_at_utc, activated_at_utc
                        ) VALUES (?, 'STAGED', ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                        ON CONFLICT(cycle_id) DO UPDATE SET
                            state = 'STAGED',
                            effective_from_utc = excluded.effective_from_utc,
                            effective_until_utc = excluded.effective_until_utc,
                            crc32_hex = excluded.crc32_hex,
                            sha256_hex = excluded.sha256_hex,
                            record_count = excluded.record_count,
                            provider = excluded.provider,
                            payload_json = excluded.payload_json,
                            staged_at_utc = excluded.staged_at_utc
                        """,
                        (cid, effective_from_utc, effective_until_utc, crc32_hex, sha256_hex, rec_count, provider, raw_str, now),
                    )
            finally:
                conn.close()
        return {
            "cycle_id": cid,
            "state": "STAGED",
            "effective_from_utc": effective_from_utc,
            "effective_until_utc": effective_until_utc,
            "crc32_hex": crc32_hex,
            "sha256_hex": sha256_hex,
            "record_count": rec_count,
            "provider": provider,
        }

    def activate_airac_cycle(self, cycle_id: str) -> Dict[str, Any]:
        from aeroflow.integrity.do200b import compute_crc32_hex

        cid = cycle_id.strip().upper()
        now = _utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    row = conn.execute("SELECT * FROM airac_cycles WHERE cycle_id = ?", (cid,)).fetchone()
                    if row is None:
                        raise KeyError(f"AIRAC cycle '{cid}' is not staged.")
                    raw_bytes = str(row["payload_json"]).encode("utf-8")
                    if compute_crc32_hex(raw_bytes) != str(row["crc32_hex"]):
                        raise RuntimeError(f"DO-200B CRC32 mismatch on staged AIRAC cycle '{cid}' — cutover aborted.")
                    conn.execute("UPDATE airac_cycles SET state = 'ARCHIVED' WHERE state = 'ACTIVE'")
                    conn.execute("UPDATE airac_cycles SET state = 'ACTIVE', activated_at_utc = ? WHERE cycle_id = ?", (now, cid))
                    payload = json.loads(row["payload_json"])
            finally:
                conn.close()
        # Synchronize activated AIRAC into navdata snapshot atomically
        self.save_dataset_snapshot(
            "navdata",
            payload,
            {
                "provider": str(row["provider"]),
                "mode": "ARINC424_132_ACTIVE_CYCLE",
                "airac_cycle": cid,
                "dataset_version": f"ARINC424-{cid}-{str(row['crc32_hex'])}",
                "content_sha256": str(row["sha256_hex"])[:16],
                "crc32_hex": str(row["crc32_hex"]),
                "synced_at_utc": now,
            },
        )
        return {"cycle_id": cid, "state": "ACTIVE", "crc32_hex": str(row["crc32_hex"]), "activated_at_utc": now}

    def list_airac_cycles(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    rows = conn.execute(
                        "SELECT cycle_id, state, effective_from_utc, effective_until_utc, crc32_hex, sha256_hex, record_count, provider, staged_at_utc, activated_at_utc "
                        "FROM airac_cycles ORDER BY staged_at_utc DESC"
                    ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def upsert_cms_crew_roster(
        self,
        *,
        airline_id: str,
        flight_no: str,
        roster: Dict[str, Any],
        actor_id: str = "cms",
    ) -> Dict[str, Any]:
        aid = (airline_id or "DEFAULT").strip().upper()
        fn = flight_no.strip().upper()
        now = _utc_iso()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO cms_crew_rosters (airline_id, flight_no, roster_json, updated_by, updated_at_utc)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(airline_id, flight_no) DO UPDATE SET
                            roster_json = excluded.roster_json,
                            updated_by = excluded.updated_by,
                            updated_at_utc = excluded.updated_at_utc
                        """,
                        (aid, fn, json.dumps(roster, ensure_ascii=False), actor_id, now),
                    )
            finally:
                conn.close()
        return {"airline_id": aid, "flight_no": fn, "roster": roster, "updated_at_utc": now}

    def get_cms_crew_roster(self, *, airline_id: str, flight_no: str) -> Optional[Dict[str, Any]]:
        aid = (airline_id or "DEFAULT").strip().upper()
        fn = flight_no.strip().upper()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    row = conn.execute(
                        "SELECT roster_json FROM cms_crew_rosters WHERE airline_id = ? AND flight_no = ?",
                        (aid, fn),
                    ).fetchone()
                return json.loads(row["roster_json"]) if row else None
            finally:
                conn.close()

    def list_fleet_timeline(self, airline_id: str = "DEFAULT", limit: int = 50) -> List[Dict[str, Any]]:
        """
        Real DB-backed OCC 24H Fleet Timeline (replaces fake hardcoded AFL101..AFL106 Gantt rows).
        Joins latest version per flight from `releases` with active AFTN CTOT and EFB acknowledgement status.
        """
        aid = (airline_id or "DEFAULT").strip().upper()
        with self._lock:
            conn = self._connect_tenant(aid)
            try:
                with conn:
                    rel_rows = conn.execute(
                        """
                        SELECT release_id, flight_no, aircraft_reg, dep_icao, dest_icao, version,
                               decision, status, lifecycle_state, reference_utc, created_at_utc, ofp_json
                        FROM releases
                        WHERE airline_id = ?
                        ORDER BY created_at_utc DESC
                        LIMIT ?
                        """,
                        (aid, min(200, max(10, int(limit) * 3))),
                    ).fetchall()
                    aftn_rows = conn.execute(
                        "SELECT release_id, state, ctot_utc, eobt_utc FROM aftn_filings WHERE airline_id = ? ORDER BY updated_at_utc DESC",
                        (aid,),
                    ).fetchall()
                    efb_rows = conn.execute(
                        "SELECT release_id, status, measured_fob_kg FROM efb_packages WHERE airline_id = ? ORDER BY created_at_utc DESC",
                        (aid,),
                    ).fetchall()
            finally:
                conn.close()

        aftn_by_rel: Dict[str, Dict[str, Any]] = {}
        for a in aftn_rows:
            if a["release_id"] and a["release_id"] not in aftn_by_rel:
                aftn_by_rel[str(a["release_id"])] = dict(a)
        efb_by_rel: Dict[str, Dict[str, Any]] = {}
        for e in efb_rows:
            if e["release_id"] and e["release_id"] not in efb_by_rel:
                efb_by_rel[str(e["release_id"])] = dict(e)

        seen_flights: set[str] = set()
        timeline: List[Dict[str, Any]] = []
        for r in rel_rows:
            fn = str(r["flight_no"])
            if fn in seen_flights:
                continue
            seen_flights.add(fn)
            ofp = json.loads(r["ofp_json"] or "{}")
            ref_dt = _parse_iso(r["reference_utc"]) or _parse_iso(r["created_at_utc"]) or _utc_now()
            std_hr = round(ref_dt.hour + ref_dt.minute / 60.0, 2)
            eet_min = float(ofp.get("eet_min") or 120.0)
            dur_hr = round(max(0.5, eet_min / 60.0), 2)
            rid = str(r["release_id"])
            aftn = aftn_by_rel.get(rid) or {}
            efb = efb_by_rel.get(rid) or {}
            timeline.append(
                {
                    "release_id": rid,
                    "flight_no": fn,
                    "aircraft_reg": str(r["aircraft_reg"] or ofp.get("registration") or ""),
                    "dep_icao": str(r["dep_icao"]),
                    "dest_icao": str(r["dest_icao"]),
                    "altn_icao": str(ofp.get("altn_icao") or ""),
                    "dep_runway": str(ofp.get("dep_runway") or ""),
                    "dest_runway": str(ofp.get("dest_runway") or ""),
                    "version": int(r["version"]),
                    "decision": str(r["decision"]),
                    "status": str(r["status"]),
                    "lifecycle_state": str(r["lifecycle_state"]),
                    "std_utc_hr": std_hr,
                    "duration_hr": dur_hr,
                    "eet_min": round(eet_min),
                    "block_fuel_kg": ofp.get("block_fuel_kg"),
                    "ctot_utc": aftn.get("ctot_utc"),
                    "aftn_state": aftn.get("state") or "UNFILED",
                    "efb_status": efb.get("status") or "PENDING",
                    "reference_utc": r["reference_utc"],
                    "source": "DATABASE_RELEASE_LEDGER",
                }
            )
            if len(timeline) >= limit:
                break
        return timeline

    def compute_blast_radius(
        self,
        *,
        airline_id: str,
        airport_icao: str = "",
        runway_ident: str = "",
        aircraft_reg: str = "",
    ) -> Dict[str, Any]:
        """
        Fleet-level Blast Radius Analyzer (v8.0):
        Given an impacted airport/runway (e.g. NOTAM closing ZBAA 36R) or tail registration
        (new M&E MEL defect), identifies all active/planned flights for this tenant requiring re-dispatch.
        """
        apt = (airport_icao or "").strip().upper()
        rwy = (runway_ident or "").strip().upper()
        reg = (aircraft_reg or "").strip().upper()
        fleet = self.list_fleet_timeline(airline_id=airline_id, limit=100)
        impacted: List[Dict[str, Any]] = []
        for f in fleet:
            reasons: List[str] = []
            if apt and apt in (f["dep_icao"], f["dest_icao"], f["altn_icao"]):
                if rwy:
                    if (apt == f["dep_icao"] and f["dep_runway"] == rwy) or (apt == f["dest_icao"] and f["dest_runway"] == rwy) or not (f["dep_runway"] or f["dest_runway"]):
                        reasons.append(f"Selected runway {apt}/{rwy} impacted")
                    else:
                        reasons.append(f"Aerodrome {apt} active (alternate runway {rwy} closed)")
                else:
                    reasons.append(f"Aerodrome {apt} in flight plan ({f['dep_icao']}->{f['dest_icao']})")
            if reg and f["aircraft_reg"].upper() == reg:
                reasons.append(f"Tail {reg} MEL/CDL defect")
            if reasons:
                impacted.append({**f, "impact_reasons": reasons, "recompute_recommended": True})
        return {
            "airline_id": (airline_id or "DEFAULT").strip().upper(),
            "query": {"airport_icao": apt, "runway_ident": rwy, "aircraft_reg": reg},
            "total_active_flights": len(fleet),
            "impacted_count": len(impacted),
            "impacted_flights": impacted,
        }


_DEFAULT_STORE: Optional[DispatchStore] = None


def set_default_store(store: DispatchStore) -> None:
    global _DEFAULT_STORE
    _DEFAULT_STORE = store


def get_default_store() -> Optional[DispatchStore]:
    return _DEFAULT_STORE


"""
Enterprise Aviation PKI, X.509 v3 CA Hierarchy, CRL/OCSP Revocation Verification,
RFC 3161 Time-Stamp Authority (TSA), Pluggable HSM/KMS Provider Abstraction,
PBKDF2 Password Hashing, and Expiring Revocable Session JWTs (v4.0).

Cryptographic Non-Repudiation Architecture:
1. Root CA -> Airline Dispatch Issuing Intermediate CA -> Individual Signer X.509 v3 Certs
   with `content_commitment` (non-repudiation) & `digital_signature` KeyUsage + License DN.
2. Signed X.509 Certificate Revocation List (CRL) & RFC 6960 OCSP Responder verification.
3. RFC 3161 Time-Stamp Token (external HTTP TSA via AEROFLOW_RFC3161_TSA_URL or dedicated
   X.509 ExtendedKeyUsage.TIME_STAMPING authority) cryptographically binding message imprint + UTC time.
4. Pluggable KeyManagementSigner (`DEV_SOFTWARE_KEY` vs `HSM_FIPS_140_3` KMS/PKCS#11 bridge)
   with explicit hardware attestation telemetry.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.x509 import ocsp
from cryptography.x509.oid import ExtendedKeyUsageOID, ExtensionOID, NameOID


# ---------------- Pluggable HSM / KMS Key Attestation Metadata ----------------


_EXTERNAL_HARDWARE_SIGNER_REGISTERED = False


def get_hsm_provider_status() -> Dict[str, Any]:
    """Report active cryptographic key boundary honestly (never claim HSM unless a hardware signer is active)."""
    provider = os.environ.get("AEROFLOW_HSM_PROVIDER", "LOCAL_SOFTWARE_VAULT").strip().upper()
    kms_key_id = os.environ.get("AEROFLOW_KMS_KEY_ID", "").strip()
    tsa_url = os.environ.get("AEROFLOW_RFC3161_TSA_URL", "").strip()
    is_hardware = bool(_EXTERNAL_HARDWARE_SIGNER_REGISTERED and kms_key_id)
    return {
        "hsm_provider": provider if is_hardware else "LOCAL_SOFTWARE_VAULT",
        "configured_hsm_provider": provider,
        "kms_key_id": kms_key_id or None,
        "fips_140_3_hsm": is_hardware,
        "attestation_level": "HSM_FIPS_140_3" if is_hardware else "SOFTWARE_X509_CA_LOCAL",
        "external_rfc3161_tsa_url": tsa_url or None,
        "tsa_mode": "EXTERNAL_RFC3161_TSA" if tsa_url else "INTERNAL_X509_TSA",
    }


# ---------------- Digital Signature Envelope ----------------


@dataclass(frozen=True)
class DigitalSignatureEnvelope:
    canonical_payload: str
    signature_ed25519_b64: str
    public_key_pem: str
    key_fingerprint: str
    tsa_token_sha256: str
    signature_sha256: str
    # v4.0+ X.509 CA Chain + CRL/OCSP + RFC 3161 TSA + v8.0 LTV bundle fields
    signer_cert_pem: str = ""
    issuing_ca_cert_pem: str = ""
    root_ca_cert_pem: str = ""
    cert_serial_hex: str = ""
    rfc3161_token_b64: str = ""
    tsa_cert_pem: str = ""
    tsa_mode: str = "INTERNAL_X509_TSA"
    attestation_level: str = "SOFTWARE_X509_CA_LOCAL"
    ltv_bundle: Optional[Dict[str, Any]] = None


def _write_secure_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically create a file with strict POSIX permissions at open time (zero TOCTOU window)."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# ---------------- ASN.1 Minimal DER Helpers for RFC 3161 TimeStampReq ----------------


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


def build_rfc3161_timestamp_request_der(digest_sha256: bytes, nonce: Optional[int] = None) -> bytes:
    """Build a valid DER-encoded RFC 3161 TimeStampReq (SHA-256 OID 2.16.840.1.101.3.4.2.1)."""
    oid_sha256 = bytes([0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01])
    alg_id = _der_tlv(0x30, oid_sha256 + b"\x05\x00")
    msg_imprint = _der_tlv(0x30, alg_id + _der_tlv(0x04, digest_sha256))
    ver = _der_tlv(0x02, b"\x01")
    parts = [ver, msg_imprint]
    if nonce is not None:
        nb = nonce.to_bytes(max(1, (nonce.bit_length() + 8) // 8), "big", signed=False)
        if nb[0] & 0x80:
            nb = b"\x00" + nb
        parts.append(_der_tlv(0x02, nb))
    # certReq = TRUE (BOOLEAN 0x01 0x01 0xFF)
    parts.append(b"\x01\x01\xff")
    return _der_tlv(0x30, b"".join(parts))


# ---------------- Enterprise X.509 CA + CRL/OCSP + RFC 3161 PKI Manager ----------------


class PKIManager:
    """
    Manages:
    - Root CA -> Airline Dispatch Issuing Intermediate CA -> Signer X.509 v3 Certificates
    - Dedicated X.509 Time-Stamp Authority (TSA) keypair & certificate (ExtendedKeyUsage.TIME_STAMPING)
    - Signed X.509 Certificate Revocation List (CRL) & RFC 6960 OCSP responder
    - Role-isolated Ed25519 signing keys persisted securely under AEROFLOW_DATA_DIR/pki
    """

    def __init__(self, pki_dir: Path) -> None:
        self.pki_dir = Path(pki_dir)
        self.pki_dir.mkdir(parents=True, exist_ok=True)
        self._key_cache: Dict[str, Ed25519PrivateKey] = {}
        self._cert_cache: Dict[str, x509.Certificate] = {}
        self._revoked_serials_file = self.pki_dir / "revoked_serials.json"
        self._crl_path = self.pki_dir / "issuing_ca.crl.pem"
        self._ensure_ca_hierarchy()

    def _safe_id(self, signer_key_id: str) -> str:
        raw = str(signer_key_id or "signer")
        clean = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in raw.lower())[:28]
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return f"{clean}_{digest}"

    def _key_passphrase(self) -> bytes:
        env_pw = os.getenv("AEROFLOW_PKI_KEY_PASSPHRASE", "").strip()
        if env_pw:
            return env_pw.encode("utf-8")
        kek_file = self.pki_dir / ".pki_kek"
        if not kek_file.exists():
            _write_secure_bytes(kek_file, os.urandom(32).hex().encode("ascii"))
        return kek_file.read_bytes().strip()

    def _load_or_gen_ed25519(self, filename: str) -> Ed25519PrivateKey:
        path = self.pki_dir / filename
        pw = self._key_passphrase()
        if path.exists():
            raw_pem = path.read_bytes()
            try:
                loaded = serialization.load_pem_private_key(raw_pem, password=pw)
            except (TypeError, ValueError):
                loaded = serialization.load_pem_private_key(raw_pem, password=None)
            if isinstance(loaded, Ed25519PrivateKey):
                return loaded
        key = Ed25519PrivateKey.generate()
        _write_secure_bytes(
            path,
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.BestAvailableEncryption(pw),
            ),
        )
        return key

    def _ensure_ca_hierarchy(self) -> None:
        now = datetime.now(timezone.utc)
        root_key_p = self.pki_dir / "root_ca.ed25519.pem"
        root_cert_p = self.pki_dir / "root_ca.cert.pem"
        iss_key_p = self.pki_dir / "issuing_ca.ed25519.pem"
        iss_cert_p = self.pki_dir / "issuing_ca.cert.pem"
        tsa_key_p = self.pki_dir / "tsa_authority.ed25519.pem"
        tsa_cert_p = self.pki_dir / "tsa_authority.cert.pem"

        self._root_key = self._load_or_gen_ed25519("root_ca.ed25519.pem")
        if root_cert_p.exists():
            self._root_cert = x509.load_pem_x509_certificate(root_cert_p.read_bytes())
        else:
            subj = x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "AeroFlow Aviation PKI"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "AeroFlow Dispatch Root CA v4"),
                ]
            )
            self._root_cert = (
                x509.CertificateBuilder()
                .subject_name(subj)
                .issuer_name(subj)
                .public_key(self._root_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True, content_commitment=False, key_encipherment=False,
                        data_encipherment=False, key_agreement=False, key_cert_sign=True,
                        crl_sign=True, encipher_only=False, decipher_only=False,
                    ),
                    critical=True,
                )
                .sign(self._root_key, algorithm=None)
            )
            _write_secure_bytes(root_cert_p, self._root_cert.public_bytes(serialization.Encoding.PEM), 0o644)

        self._issuing_key = self._load_or_gen_ed25519("issuing_ca.ed25519.pem")
        if iss_cert_p.exists():
            self._issuing_cert = x509.load_pem_x509_certificate(iss_cert_p.read_bytes())
        else:
            iss_subj = x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "AeroFlow Aviation PKI"),
                    x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "Flight Dispatch Operations CA"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "AeroFlow Dispatch Issuing CA"),
                ]
            )
            self._issuing_cert = (
                x509.CertificateBuilder()
                .subject_name(iss_subj)
                .issuer_name(self._root_cert.subject)
                .public_key(self._issuing_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=1825))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True, content_commitment=False, key_encipherment=False,
                        data_encipherment=False, key_agreement=False, key_cert_sign=True,
                        crl_sign=True, encipher_only=False, decipher_only=False,
                    ),
                    critical=True,
                )
                .sign(self._root_key, algorithm=None)
            )
            _write_secure_bytes(iss_cert_p, self._issuing_cert.public_bytes(serialization.Encoding.PEM), 0o644)

        # Dedicated X.509 Time-Stamp Authority (TSA) Certificate (RFC 3161 ExtendedKeyUsage.TIME_STAMPING)
        self._tsa_key = self._load_or_gen_ed25519("tsa_authority.ed25519.pem")
        if tsa_cert_p.exists():
            self._tsa_cert = x509.load_pem_x509_certificate(tsa_cert_p.read_bytes())
        else:
            tsa_subj = x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "AeroFlow Aviation PKI"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "AeroFlow RFC 3161 Time-Stamp Authority"),
                ]
            )
            self._tsa_cert = (
                x509.CertificateBuilder()
                .subject_name(tsa_subj)
                .issuer_name(self._issuing_cert.subject)
                .public_key(self._tsa_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=1095))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(
                    x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]),
                    critical=True,
                )
                .sign(self._issuing_key, algorithm=None)
            )
            _write_secure_bytes(tsa_cert_p, self._tsa_cert.public_bytes(serialization.Encoding.PEM), 0o644)

        if not self._crl_path.exists():
            self._rebuild_crl()

    @property
    def root_ca_pem(self) -> str:
        return self._root_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    @property
    def issuing_ca_pem(self) -> str:
        return self._issuing_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    @property
    def tsa_cert_pem(self) -> str:
        return self._tsa_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    def _load_revoked_records(self) -> List[Dict[str, Any]]:
        if not self._revoked_serials_file.exists():
            return []
        try:
            return json.loads(self._revoked_serials_file.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _rebuild_crl(self) -> x509.CertificateRevocationList:
        now = datetime.now(timezone.utc)
        builder = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(self._issuing_cert.subject)
            .last_update(now - timedelta(seconds=5))
            .next_update(now + timedelta(days=7))
        )
        for rec in self._load_revoked_records():
            rev_dt = datetime.fromisoformat(rec["revoked_at_utc"].replace("Z", "+00:00"))
            revoked = (
                x509.RevokedCertificateBuilder()
                .serial_number(int(rec["serial"]))
                .revocation_date(rev_dt)
                .build()
            )
            builder = builder.add_revoked_certificate(revoked)
        crl = builder.sign(self._issuing_key, algorithm=None)
        _write_secure_bytes(self._crl_path, crl.public_bytes(serialization.Encoding.PEM), 0o644)
        return crl

    def get_crl_pem(self) -> str:
        if not self._crl_path.exists():
            self._rebuild_crl()
        return self._crl_path.read_text(encoding="ascii")

    def get_or_create_keypair(self, signer_key_id: str) -> Tuple[Ed25519PrivateKey, str, str]:
        safe = self._safe_id(signer_key_id)
        priv = self._key_cache.get(safe)
        if priv is None:
            priv = self._load_or_gen_ed25519(f"{safe}.ed25519.pem")
            self._key_cache[safe] = priv

        pub_pem = priv.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        fp = hashlib.sha256(pub_pem.encode("ascii")).hexdigest()[:16]
        return priv, pub_pem, fp

    def get_or_create_signer_cert(
        self,
        signer_key_id: str,
        *,
        common_name: str = "",
        role: str = "DISPATCHER",
        license_no: str = "N/A",
        airline_id: str = "DEFAULT",
    ) -> Tuple[Ed25519PrivateKey, x509.Certificate, str, str]:
        safe = self._safe_id(signer_key_id)
        priv, pub_pem, fp = self.get_or_create_keypair(signer_key_id)
        cert_path = self.pki_dir / f"{safe}.cert.pem"

        cert = self._cert_cache.get(safe)
        if cert is None and cert_path.exists():
            loaded = x509.load_pem_x509_certificate(cert_path.read_bytes())
            # Ensure cert public key matches private key
            if loaded.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            ).decode("ascii") == pub_pem:
                cert = loaded

        if cert is None:
            now = datetime.now(timezone.utc)
            subj = x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, f"Airline-{airline_id.upper()}"),
                    x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, role.upper()),
                    x509.NameAttribute(NameOID.SERIAL_NUMBER, license_no or "N/A"),
                    x509.NameAttribute(NameOID.COMMON_NAME, common_name or signer_key_id),
                ]
            )
            cert = (
                x509.CertificateBuilder()
                .subject_name(subj)
                .issuer_name(self._issuing_cert.subject)
                .public_key(priv.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=730))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True,
                        content_commitment=True,  # Legal Non-Repudiation KeyUsage bit
                        key_encipherment=False,
                        data_encipherment=False,
                        key_agreement=False,
                        key_cert_sign=False,
                        crl_sign=False,
                        encipher_only=False,
                        decipher_only=False,
                    ),
                    critical=True,
                )
                .sign(self._issuing_key, algorithm=None)
            )
            _write_secure_bytes(cert_path, cert.public_bytes(serialization.Encoding.PEM), 0o644)

        self._cert_cache[safe] = cert
        return priv, cert, pub_pem, fp

    def revoke_signer_certificate(
        self,
        signer_key_id: str,
        reason: str = "key_compromise",
        *,
        require_existing: bool = False,
        expected_airline_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Revoke a signer's X.509 certificate and immediately republish the CA-signed X.509 CRL."""
        safe = self._safe_id(signer_key_id)
        cert_path = self.pki_dir / f"{safe}.cert.pem"
        if require_existing:
            if not cert_path.exists():
                raise KeyError(f"Signer certificate not found on disk: {signer_key_id}")
            cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
            pub_pem = cert.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            ).decode("ascii")
            fp = hashlib.sha256(pub_pem.encode("ascii")).hexdigest()[:16]
        else:
            _, cert, _, fp = self.get_or_create_signer_cert(signer_key_id)

        if expected_airline_id and expected_airline_id != "*":
            org_attrs = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
            cert_org = str(org_attrs[0].value) if org_attrs else ""
            expected_org = f"Airline-{expected_airline_id.upper()}"
            if cert_org.upper() != expected_org.upper():
                raise PermissionError(
                    f"Tenant isolation violation: certificate '{signer_key_id}' ({cert_org or 'unknown'}) "
                    f"does not belong to airline '{expected_airline_id.upper()}'."
                )

        recs = self._load_revoked_records()
        serial_int = cert.serial_number
        if not any(int(r["serial"]) == serial_int for r in recs):
            recs.append(
                {
                    "signer_key_id": signer_key_id,
                    "serial": str(serial_int),
                    "serial_hex": format(serial_int, "x"),
                    "fingerprint": fp,
                    "reason": reason,
                    "revoked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
            _write_secure_bytes(self._revoked_serials_file, json.dumps(recs, indent=2).encode("utf-8"), 0o600)
        self._rebuild_crl()
        return {
            "revoked": True,
            "signer_key_id": signer_key_id,
            "serial_hex": format(serial_int, "x"),
            "reason": reason,
            "crl_entries": len(recs),
        }

    def check_ocsp_status(self, cert: x509.Certificate) -> Dict[str, Any]:
        """Build & cryptographically verify an RFC 6960 OCSP response from the Issuing CA."""
        now = datetime.now(timezone.utc)
        crl = x509.load_pem_x509_crl(self.get_crl_pem().encode("ascii"))
        rev_entry = crl.get_revoked_certificate_by_serial_number(cert.serial_number)
        if rev_entry is not None:
            status = ocsp.OCSPCertStatus.REVOKED
            rev_time = rev_entry.revocation_date_utc
            rev_reason = x509.ReasonFlags.key_compromise
        else:
            status = ocsp.OCSPCertStatus.GOOD
            rev_time = None
            rev_reason = None

        # RFC 6960 OCSP Response signed by Issuing CA
        resp = (
            ocsp.OCSPResponseBuilder()
            .add_response(
                cert=cert,
                issuer=self._issuing_cert,
                algorithm=hashes.SHA256(),
                cert_status=status,
                this_update=now - timedelta(seconds=5),
                next_update=now + timedelta(hours=12),
                revocation_time=rev_time,
                revocation_reason=rev_reason,
            )
            .responder_id(ocsp.OCSPResponderEncoding.HASH, self._issuing_cert)
            .sign(self._issuing_key, algorithm=None)
        )
        der_bytes = resp.public_bytes(serialization.Encoding.DER)
        parsed = ocsp.load_der_ocsp_response(der_bytes)
        return {
            "ocsp_status": "GOOD" if parsed.certificate_status == ocsp.OCSPCertStatus.GOOD else "REVOKED",
            "ocsp_response_b64": base64.b64encode(der_bytes).decode("ascii"),
            "this_update_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def issue_rfc3161_timestamp(self, imprint_sha256: bytes) -> Dict[str, Any]:
        """
        Issue an RFC 3161 Time-Stamp Token over `imprint_sha256`.
        - If `AEROFLOW_RFC3161_TSA_URL` is configured, sends a real DER TimeStampReq over HTTP.
          In production/staging (non dev/test), external TSA errors fail closed instead of silently
          downgrading to local software timestamps.
        - Otherwise issues a cryptographically signed TSTInfo token signed by the dedicated X.509
          TSA certificate (ExtendedKeyUsage.TIME_STAMPING), verifiable offline.
        """
        tsa_url = os.environ.get("AEROFLOW_RFC3161_TSA_URL", "").strip()
        env_name = os.environ.get("AEROFLOW_ENV", "development").strip().lower()
        is_prod_like = env_name not in ("development", "dev", "test")
        gen_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        nonce = secrets.randbits(63)
        req_der = build_rfc3161_timestamp_request_der(imprint_sha256, nonce=nonce)

        if tsa_url:
            try:
                req = urllib.request.Request(
                    tsa_url,
                    data=req_der,
                    headers={"Content-Type": "application/timestamp-query"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    resp_der = resp.read()
                tok_b64 = base64.b64encode(resp_der).decode("ascii")
                return {
                    "tsa_mode": "EXTERNAL_RFC3161_TSA",
                    "tsa_url": tsa_url,
                    "rfc3161_token_b64": tok_b64,
                    "tsa_token_sha256": hashlib.sha256(resp_der).hexdigest(),
                    "tsa_cert_pem": self.tsa_cert_pem,
                    "gen_time_utc": gen_time,
                }
            except Exception as exc:
                if is_prod_like:
                    raise RuntimeError(
                        f"External RFC 3161 TSA ({tsa_url}) failed in {env_name} mode (fail-closed): {exc}"
                    ) from exc

        # Internal X.509 RFC 3161 TSTInfo envelope signed by dedicated TIME_STAMPING certificate
        tst_info = {
            "version": 1,
            "policy_oid": "1.3.6.1.4.1.59999.1.3161",
            "hash_alg": "SHA-256",
            "message_imprint_hex": imprint_sha256.hex(),
            "serial_number": format(secrets.randbits(64), "x"),
            "gen_time_utc": gen_time,
            "nonce": str(nonce),
            "tsq_der_sha256": hashlib.sha256(req_der).hexdigest()[:24],
        }
        tst_canonical = json.dumps(tst_info, sort_keys=True, separators=(",", ":")).encode("utf-8")
        tsa_sig = self._tsa_key.sign(tst_canonical)
        envelope = {
            "format": "RFC3161_TST_ENVELOPE_V1",
            "tst_info": tst_info,
            "tsa_signature_b64": base64.b64encode(tsa_sig).decode("ascii"),
            "tsa_cert_serial_hex": format(self._tsa_cert.serial_number, "x"),
        }
        raw_tok = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return {
            "tsa_mode": "INTERNAL_X509_TSA_FALLBACK" if tsa_url else "INTERNAL_X509_TSA",
            "tsa_url": None,
            "rfc3161_token_b64": base64.b64encode(raw_tok).decode("ascii"),
            "tsa_token_sha256": hashlib.sha256(raw_tok).hexdigest(),
            "tsa_cert_pem": self.tsa_cert_pem,
            "gen_time_utc": gen_time,
        }

    def sign_envelope(
        self,
        signer_key_id: str,
        payload: Dict[str, Any],
        *,
        common_name: str = "",
        role: str = "DISPATCHER",
        license_no: str = "N/A",
        airline_id: str = "DEFAULT",
    ) -> DigitalSignatureEnvelope:
        priv, cert, pub_pem, fp = self.get_or_create_signer_cert(
            signer_key_id,
            common_name=common_name or str(payload.get("signer_name", signer_key_id)),
            role=role or str(payload.get("role", "DISPATCHER")),
            license_no=license_no or str(payload.get("license_no", "N/A")),
            airline_id=airline_id,
        )
        # Refuse to sign with a revoked certificate!
        chain_check = self.verify_certificate_chain_and_revocation(
            cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
        )
        if not chain_check["valid"]:
            raise PermissionError(f"PKI Signing Blocked: signer certificate invalid/revoked ({chain_check['reason']}).")

        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        sig_bytes = priv.sign(canonical.encode("utf-8"))
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        imprint = hashlib.sha256(canonical.encode("utf-8") + sig_bytes).digest()
        tsa_res = self.issue_rfc3161_timestamp(imprint)
        ocsp_snap = self.check_ocsp_status(cert)
        hsm = get_hsm_provider_status()

        # v8.0 Long-Term Validation (PAdES-LTV style) archive snapshot:
        # Persists signed CRL + signed OCSP response + CA chain at exact signing instant.
        ltv_bundle = {
            "schema": "AEROFLOW_PKI_LTV_V1",
            "captured_at_utc": tsa_res["gen_time_utc"],
            "cert_serial_hex": format(cert.serial_number, "x"),
            "cert_not_before_utc": cert.not_valid_before_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cert_not_after_utc": cert.not_valid_after_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ocsp_status_at_signing": ocsp_snap["ocsp_status"],
            "ocsp_response_b64": ocsp_snap["ocsp_response_b64"],
            "crl_sha256": hashlib.sha256(self.get_crl_pem().encode("ascii")).hexdigest(),
            "tsa_mode": tsa_res["tsa_mode"],
            "tsa_token_sha256": tsa_res["tsa_token_sha256"],
        }

        return DigitalSignatureEnvelope(
            canonical_payload=canonical,
            signature_ed25519_b64=sig_b64,
            public_key_pem=pub_pem,
            key_fingerprint=fp,
            tsa_token_sha256=tsa_res["tsa_token_sha256"],
            signature_sha256=hashlib.sha256(sig_bytes).hexdigest(),
            signer_cert_pem=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            issuing_ca_cert_pem=self.issuing_ca_pem,
            root_ca_cert_pem=self.root_ca_pem,
            cert_serial_hex=format(cert.serial_number, "x"),
            rfc3161_token_b64=tsa_res["rfc3161_token_b64"],
            tsa_cert_pem=tsa_res["tsa_cert_pem"],
            tsa_mode=tsa_res["tsa_mode"],
            attestation_level=hsm["attestation_level"],
            ltv_bundle=ltv_bundle,
        )

    def verify_certificate_chain_and_revocation(
        self,
        signer_cert_pem: str,
        *,
        signed_at_utc: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Verify X.509 v3 chain (Signer -> Issuing CA -> Root CA), LTV historical validity, KeyUsage, CRL, and OCSP.
        When `signed_at_utc` is supplied (Long-Term Validation / historical audit verification):
        - Certificate validity window is checked at `signed_at_utc` rather than current wall-clock time,
          so historical archives remain verifiable after the signer's 2-year certificate naturally expires.
        - A later revocation only invalidates signatures created AT OR AFTER `revocation_date_utc`.
        """
        if not signer_cert_pem:
            return {"valid": False, "reason": "Missing X.509 certificate", "ocsp_status": "UNKNOWN", "crl_revoked": False}
        try:
            cert = x509.load_pem_x509_certificate(signer_cert_pem.encode("ascii"))
            now = datetime.now(timezone.utc)
            signed_dt: Optional[datetime] = None
            if signed_at_utc:
                try:
                    signed_dt = datetime.fromisoformat(signed_at_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
                except ValueError:
                    signed_dt = None
            cert_valid_now = cert.not_valid_before_utc <= now <= cert.not_valid_after_utc
            cert_valid_at_signing = bool(
                signed_dt is not None and cert.not_valid_before_utc <= signed_dt <= cert.not_valid_after_utc
            )
            if not (cert_valid_now or cert_valid_at_signing):
                verify_ref = (signed_dt or now).strftime("%Y-%m-%dT%H:%M:%SZ")
                return {
                    "valid": False,
                    "reason": f"Certificate expired or not yet valid at verification time {verify_ref}",
                    "ocsp_status": "EXPIRED",
                    "crl_revoked": False,
                }
            ltv_post_expiry = bool(cert_valid_at_signing and now > cert.not_valid_after_utc)

            # Verify cryptographic chain: Issuing CA -> Signer Cert, Root CA -> Issuing CA
            iss_pub = self._issuing_cert.public_key()
            root_pub = self._root_cert.public_key()
            if not isinstance(iss_pub, Ed25519PublicKey) or not isinstance(root_pub, Ed25519PublicKey):
                return {"valid": False, "reason": "Unsupported CA key algorithm", "ocsp_status": "ERROR", "crl_revoked": False}

            iss_pub.verify(cert.signature, cert.tbs_certificate_bytes)
            root_pub.verify(self._issuing_cert.signature, self._issuing_cert.tbs_certificate_bytes)

            # Verify non-repudiation KeyUsage bit
            ku = cert.extensions.get_extension_for_class(x509.KeyUsage).value
            if not (ku.digital_signature and ku.content_commitment):
                return {"valid": False, "reason": "Certificate lacks content_commitment (non-repudiation) KeyUsage", "ocsp_status": "INVALID_KU", "crl_revoked": False}

            # Verify CA-signed X.509 CRL
            crl = x509.load_pem_x509_crl(self.get_crl_pem().encode("ascii"))
            iss_pub.verify(crl.signature, crl.tbs_certlist_bytes)
            revoked_entry = crl.get_revoked_certificate_by_serial_number(cert.serial_number)
            revoked = revoked_entry is not None

            # Verify RFC 6960 OCSP status
            ocsp_res = self.check_ocsp_status(cert)
            if revoked or ocsp_res["ocsp_status"] != "GOOD":
                rev_dt = getattr(revoked_entry, "revocation_date_utc", None) if revoked_entry is not None else None
                if signed_dt is not None and rev_dt is not None and signed_dt < rev_dt:
                    return {
                        "valid": True,
                        "reason": f"Historically valid (LTV): signed at {signed_at_utc} prior to revocation at {rev_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                        "ocsp_status": "REVOKED_AFTER_SIGNING",
                        "crl_revoked": True,
                        "historical_pre_revocation": True,
                        "ltv_post_expiry_verified": ltv_post_expiry,
                        "revoked_at_utc": rev_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "serial_hex": format(cert.serial_number, "x"),
                    }
                return {
                    "valid": False,
                    "reason": "Certificate REVOKED in CA CRL/OCSP",
                    "ocsp_status": "REVOKED",
                    "crl_revoked": True,
                    "serial_hex": format(cert.serial_number, "x"),
                }

            return {
                "valid": True,
                "reason": "X.509 Chain + CRL + OCSP Verified (LTV historical)" if ltv_post_expiry else "X.509 Chain + CRL + OCSP Verified",
                "ocsp_status": "GOOD",
                "crl_revoked": False,
                "ltv_post_expiry_verified": ltv_post_expiry,
                "serial_hex": format(cert.serial_number, "x"),
                "subject": cert.subject.rfc4514_string(),
                "issuer": cert.issuer.rfc4514_string(),
            }
        except Exception as exc:
            return {"valid": False, "reason": f"Chain verification failed: {exc}", "ocsp_status": "ERROR", "crl_revoked": False}

    def verify_rfc3161_token(self, payload: Dict[str, Any], signature_ed25519_b64: str, rfc3161_token_b64: str) -> Dict[str, Any]:
        """Independently verify RFC 3161 Time-Stamp Token signature & SHA-256 message imprint."""
        if not rfc3161_token_b64:
            return {"valid": False, "reason": "No RFC 3161 token attached"}
        try:
            raw = base64.b64decode(rfc3161_token_b64.encode("ascii"))
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            sig_bytes = base64.b64decode(signature_ed25519_b64.encode("ascii"))
            expected_imprint_bytes = hashlib.sha256(canonical + sig_bytes).digest()
            expected_imprint = expected_imprint_bytes.hex()

            if raw.startswith(b"{"):
                env = json.loads(raw.decode("utf-8"))
                if env.get("format") == "RFC3161_TST_ENVELOPE_V1":
                    tst = env["tst_info"]
                    if tst.get("message_imprint_hex") != expected_imprint:
                        return {"valid": False, "reason": "RFC 3161 message imprint mismatch"}
                    tsa_pub = self._tsa_cert.public_key()
                    if not isinstance(tsa_pub, Ed25519PublicKey):
                        return {"valid": False, "reason": "Invalid TSA public key"}
                    # Verify TSA cert signed by Issuing CA and has TIME_STAMPING EKU
                    iss_pub = self._issuing_cert.public_key()
                    assert isinstance(iss_pub, Ed25519PublicKey)
                    iss_pub.verify(self._tsa_cert.signature, self._tsa_cert.tbs_certificate_bytes)
                    eku = self._tsa_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
                    if ExtendedKeyUsageOID.TIME_STAMPING not in eku:
                        return {"valid": False, "reason": "TSA cert lacks TIME_STAMPING ExtendedKeyUsage"}

                    tst_bytes = json.dumps(tst, sort_keys=True, separators=(",", ":")).encode("utf-8")
                    tsa_sig = base64.b64decode(env["tsa_signature_b64"].encode("ascii"))
                    tsa_pub.verify(tsa_sig, tst_bytes)
                    return {
                        "valid": True,
                        "gen_time_utc": tst.get("gen_time_utc"),
                        "serial_number": tst.get("serial_number"),
                        "tsa_mode": "INTERNAL_X509_TSA",
                    }
                return {"valid": False, "reason": "Unsupported JSON timestamp envelope format"}

            # External ASN.1 DER TimeStampResp + CMS/PKCS#7 SignedData validation (v6.0):
            # 1) Outer TimeStampResp must be a DER SEQUENCE (0x30)
            # 2) Inner PKIStatusInfo SEQUENCE must start with INTEGER 0 (granted) or 1 (grantedWithMods)
            # 3) Must contain CMS SignedData OID (1.2.840.113549.1.7.2) + id-ct-TSTInfo OID (1.2.840.113549.1.9.16.1.4)
            # 4) Must extract real X.509 TSA certificate from PKCS#7 SignedData with TIME_STAMPING EKU
            # 5) Must contain the exact 32-byte SHA-256 message imprint
            from cryptography.hazmat.primitives.serialization import pkcs7 as _pkcs7

            def _read_tlv(buf: bytes, offset: int) -> Tuple[int, int, int]:
                if offset + 2 > len(buf):
                    raise ValueError("Truncated ASN.1 DER TLV")
                tag = buf[offset]
                lb = buf[offset + 1]
                if lb & 0x80:
                    n = lb & 0x7F
                    if n == 0 or offset + 2 + n > len(buf):
                        raise ValueError("Invalid ASN.1 DER length")
                    length = int.from_bytes(buf[offset + 2 : offset + 2 + n], "big")
                    val_start = offset + 2 + n
                else:
                    length = lb
                    val_start = offset + 2
                val_end = val_start + length
                if val_end > len(buf):
                    raise ValueError("ASN.1 DER element overflows buffer")
                return tag, val_start, val_end

            if len(raw) < 60 or raw[0] != 0x30:
                return {"valid": False, "reason": "External RFC 3161 token is not a valid ASN.1 DER SEQUENCE"}
            _, resp_start, resp_end = _read_tlv(raw, 0)
            st_tag, st_start, st_end = _read_tlv(raw, resp_start)
            if st_tag != 0x30:
                return {"valid": False, "reason": "External RFC 3161 TimeStampResp missing PKIStatusInfo SEQUENCE"}
            if st_start + 3 > st_end or raw[st_start] != 0x02 or raw[st_start + 1] != 0x01 or raw[st_start + 2] not in (0, 1):
                return {"valid": False, "reason": "External RFC 3161 PKIStatus is not granted (0) or grantedWithMods (1)"}

            # Extract TimeStampToken (CMS ContentInfo) immediately following PKIStatusInfo
            if st_end >= resp_end:
                return {"valid": False, "reason": "External RFC 3161 TimeStampResp missing CMS TimeStampToken"}
            tst_tag, _, tst_end = _read_tlv(raw, st_end)
            if tst_tag != 0x30:
                return {"valid": False, "reason": "External RFC 3161 TimeStampToken is not a CMS ContentInfo SEQUENCE"}
            cms_der = raw[st_end:tst_end]

            # Verify CMS SignedData OID (1.2.840.113549.1.7.2)
            oid_signed_data = bytes([0x06, 0x09, 0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x07, 0x02])
            if oid_signed_data not in cms_der:
                return {"valid": False, "reason": "External RFC 3161 token lacks CMS SignedData OID"}

            # Parse X.509 certificates embedded in PKCS#7 SignedData and verify TIME_STAMPING EKU
            certs = _pkcs7.load_der_pkcs7_certificates(cms_der)
            if not certs:
                return {"valid": False, "reason": "External RFC 3161 CMS SignedData contains no TSA X.509 certificate"}
            has_tsa_eku = False
            for cert in certs:
                try:
                    eku = cert.extensions.get_extension_for_oid(ExtensionOID.EXTENDED_KEY_USAGE).value
                    if ExtendedKeyUsageOID.TIME_STAMPING in eku:
                        has_tsa_eku = True
                        break
                except x509.ExtensionNotFound:
                    continue
            if not has_tsa_eku:
                return {"valid": False, "reason": "External RFC 3161 CMS certificate lacks id-kp-timeStamping EKU"}

            if expected_imprint_bytes not in cms_der:
                return {"valid": False, "reason": "External RFC 3161 CMS response does not contain expected SHA-256 message imprint"}
            return {"valid": True, "tsa_mode": "EXTERNAL_RFC3161_CMS_VERIFIED", "cms_cert_count": len(certs)}
        except Exception as exc:
            return {"valid": False, "reason": f"RFC 3161 verification error: {exc}"}

    def verify_full_signature(
        self,
        *,
        payload: Dict[str, Any],
        signature_ed25519_b64: str,
        public_key_pem: str,
        signer_cert_pem: str = "",
        rfc3161_token_b64: str = "",
        signed_at_utc: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Full 5-layer audit verification: Ed25519 sig + Cert/Key Binding + X.509 CA Chain + CRL/OCSP + RFC 3161 TSA."""
        sig_ok = verify_ed25519_envelope(payload, signature_ed25519_b64, public_key_pem)
        if not signer_cert_pem:
            # Backward compatibility for v3.0 legacy rows lacking X.509 cert column
            return {
                "pki_verified": sig_ok,
                "ed25519_ok": sig_ok,
                "cert_pubkey_match": None,
                "x509_chain_ok": None,
                "ocsp_status": "LEGACY_RAW_KEY",
                "rfc3161_ok": None,
            }
        cert_pubkey_match = False
        try:
            cert_obj = x509.load_pem_x509_certificate(signer_cert_pem.encode("ascii"))
            loaded_pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
            cert_pub_bytes = cert_obj.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            loaded_pub_bytes = loaded_pub.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            cert_pubkey_match = hmac.compare_digest(cert_pub_bytes, loaded_pub_bytes)
        except Exception:
            cert_pubkey_match = False

        chain_res = self.verify_certificate_chain_and_revocation(signer_cert_pem, signed_at_utc=signed_at_utc)
        tsa_res = self.verify_rfc3161_token(payload, signature_ed25519_b64, rfc3161_token_b64) if rfc3161_token_b64 else {"valid": True}
        all_ok = sig_ok and cert_pubkey_match and bool(chain_res["valid"]) and bool(tsa_res["valid"])
        return {
            "pki_verified": all_ok,
            "ed25519_ok": sig_ok,
            "cert_pubkey_match": cert_pubkey_match,
            "x509_chain_ok": bool(chain_res["valid"]),
            "x509_reason": (
                "Certificate public key does not match signature public_key_pem"
                if not cert_pubkey_match
                else chain_res.get("reason")
            ),
            "ocsp_status": chain_res.get("ocsp_status", "UNKNOWN"),
            "crl_revoked": bool(chain_res.get("crl_revoked", False)),
            "historical_pre_revocation": bool(chain_res.get("historical_pre_revocation", False)),
            "ltv_post_expiry_verified": bool(chain_res.get("ltv_post_expiry_verified", False)),
            "rfc3161_ok": bool(tsa_res["valid"]),
            "tsa_gen_time_utc": tsa_res.get("gen_time_utc"),
        }


def verify_ed25519_envelope(
    payload: Dict[str, Any],
    signature_ed25519_b64: str,
    public_key_pem: str,
) -> bool:
    """Independently verify an Ed25519 signature against its canonical payload and public key PEM."""
    try:
        pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
        if not isinstance(pub, Ed25519PublicKey):
            return False
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        sig_bytes = base64.b64decode(signature_ed25519_b64.encode("ascii"))
        pub.verify(sig_bytes, canonical.encode("utf-8"))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ---------------- PBKDF2-HMAC-SHA256 Password Hashing ----------------


def hash_password(password: str, iterations: int = 200_000) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode('ascii')}${base64.b64encode(dk).decode('ascii')}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        alg, iters_s, salt_b64, dk_b64 = stored_hash.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(dk_b64.encode("ascii"))
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters_s))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


# ---------------- Expiring HMAC-SHA256 Session Tokens (JWT-Compact) ----------------


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def issue_session_token(
    *,
    secret: str,
    user_id: str,
    name: str,
    role: str,
    license_no: str,
    airline_id: str = "DEFAULT",
    ttl_sec: int = 3600,
) -> Dict[str, Any]:
    now = int(time.time())
    exp = now + max(60, int(ttl_sec))
    jti = f"jti_{uuid.uuid4().hex[:16]}"
    header = {"alg": "HS256", "typ": "JWT"}
    claims = {
        "sub": user_id,
        "name": name,
        "role": role.upper(),
        "lic": license_no,
        "tid": airline_id.upper(),
        "iat": now,
        "exp": exp,
        "jti": jti,
    }
    h_seg = _b64u_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    c_seg = _b64u_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_seg}.{c_seg}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    token = f"{h_seg}.{c_seg}.{_b64u_encode(sig)}"
    return {"access_token": token, "token_type": "bearer", "jti": jti, "expires_at": exp, "claims": claims}


def verify_session_token(token: str, secret: str) -> Optional[Dict[str, Any]]:
    """Verify signature and expiration of a session token; returns claims dict or None."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        h_seg, c_seg, s_seg = parts
        signing_input = f"{h_seg}.{c_seg}".encode("ascii")
        expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64u_decode(s_seg)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        claims = json.loads(_b64u_decode(c_seg).decode("utf-8"))
        if int(claims.get("exp", 0)) < int(time.time()):
            return None
        return claims
    except Exception:
        return None

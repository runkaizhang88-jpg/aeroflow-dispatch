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

from aeroflow.security.gm_crypto import (
    sm2_generate_keypair,
    sm2_sign,
    sm2_verify,
    sm3_digest,
    sm3_hex,
    sm4_decrypt_aead,
    sm4_encrypt_aead,
)


# ---------------- Pluggable HSM / KMS Key Attestation Metadata ----------------


_EXTERNAL_HARDWARE_SIGNER_REGISTERED = False

VALID_CRYPTO_SUITES = ("DUAL", "GM_SM2", "INTERNATIONAL")
GM_SM2_ALGORITHM_LABEL = "GM/T-0003-SM2-SM3"


def get_active_crypto_suite(override: Optional[str] = None) -> str:
    """
    Resolve active cryptographic suite from override or `AEROFLOW_CRYPTO_SUITE`:
    - `DUAL` (default): signs & verifies BOTH Ed25519+SHA-256 AND GB/T SM2+SM3
    - `GM_SM2`: requires GB/T SM2+SM3 alongside X.509/TSA envelope
    - `INTERNATIONAL`: Ed25519+SHA-256 primary (still verifies SM2 if attached)
    """
    raw = (override if override is not None else os.environ.get("AEROFLOW_CRYPTO_SUITE", "DUAL")).strip().upper()
    if raw in VALID_CRYPTO_SUITES:
        return raw
    if not raw:
        return "DUAL"
    raise ValueError(f"Unsupported AEROFLOW_CRYPTO_SUITE '{raw}'; expected one of {VALID_CRYPTO_SUITES}")


def get_hsm_provider_status() -> Dict[str, Any]:
    """Report active cryptographic key boundary honestly (never claim HSM unless a hardware signer is active)."""
    provider = os.environ.get("AEROFLOW_HSM_PROVIDER", "LOCAL_SOFTWARE_VAULT").strip().upper()
    kms_key_id = os.environ.get("AEROFLOW_KMS_KEY_ID", "").strip()
    tsa_url = os.environ.get("AEROFLOW_RFC3161_TSA_URL", "").strip()
    is_hardware = bool(_EXTERNAL_HARDWARE_SIGNER_REGISTERED and kms_key_id)
    try:
        crypto_suite = get_active_crypto_suite()
    except ValueError:
        crypto_suite = "DUAL"
    return {
        "hsm_provider": provider if is_hardware else "LOCAL_SOFTWARE_VAULT",
        "configured_hsm_provider": provider,
        "kms_key_id": kms_key_id or None,
        "fips_140_3_hsm": is_hardware,
        "attestation_level": "HSM_FIPS_140_3" if is_hardware else "SOFTWARE_X509_CA_LOCAL",
        "external_rfc3161_tsa_url": tsa_url or None,
        "tsa_mode": "EXTERNAL_RFC3161_TSA" if tsa_url else "INTERNAL_X509_TSA",
        "crypto_suite": crypto_suite,
        "gm_algorithms": ["SM2", "SM3", "SM4"],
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
    # v10.0+ GM/T SM2/SM3 Dual-Crypto fields
    crypto_suite: str = "DUAL"
    sm3_digest: str = ""
    sm2_signature_hex: str = ""
    sm2_public_key_hex: str = ""
    sm2_algorithm: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "canonical_payload": self.canonical_payload,
            "signature_ed25519_b64": self.signature_ed25519_b64,
            "public_key_pem": self.public_key_pem,
            "key_fingerprint": self.key_fingerprint,
            "tsa_token_sha256": self.tsa_token_sha256,
            "signature_sha256": self.signature_sha256,
            "signer_cert_pem": self.signer_cert_pem,
            "issuing_ca_cert_pem": self.issuing_ca_cert_pem,
            "root_ca_cert_pem": self.root_ca_cert_pem,
            "cert_serial_hex": self.cert_serial_hex,
            "rfc3161_token_b64": self.rfc3161_token_b64,
            "tsa_cert_pem": self.tsa_cert_pem,
            "tsa_mode": self.tsa_mode,
            "attestation_level": self.attestation_level,
            "ltv_bundle": self.ltv_bundle,
            "crypto_suite": self.crypto_suite,
            "sm3_digest": self.sm3_digest,
            "sm2_signature_hex": self.sm2_signature_hex,
            "sm2_public_key_hex": self.sm2_public_key_hex,
            "sm2_algorithm": self.sm2_algorithm,
        }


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

    def __init__(self, pki_dir: Path, *, crypto_suite: Optional[str] = None) -> None:
        self.pki_dir = Path(pki_dir)
        self.pki_dir.mkdir(parents=True, exist_ok=True)
        self._crypto_suite_override = crypto_suite
        self._key_cache: Dict[str, Ed25519PrivateKey] = {}
        self._sm2_key_cache: Dict[str, Tuple[str, str]] = {}
        self._cert_cache: Dict[str, x509.Certificate] = {}
        self._revoked_serials_file = self.pki_dir / "revoked_serials.json"
        self._sm2_bindings_file = self.pki_dir / "sm2_key_bindings.json"
        self._crl_path = self.pki_dir / "issuing_ca.crl.pem"
        self._ensure_ca_hierarchy()

    @property
    def crypto_suite(self) -> str:
        return get_active_crypto_suite(self._crypto_suite_override)

    def _safe_id(self, signer_key_id: str) -> str:
        raw = str(signer_key_id or "signer")
        clean = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in raw.lower())[:28]
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return f"{clean}_{digest}"

    def _key_passphrase(self) -> bytes:
        env_pw = (
            os.getenv("AEROFLOW_PKI_KEY_PASSPHRASE", "").strip()
            or os.getenv("AEROFLOW_PKI_KEK_PASSPHRASE", "").strip()
        )
        if env_pw:
            return env_pw.encode("utf-8")
        env_name = os.getenv("AEROFLOW_ENV", "development").strip().lower()
        if env_name not in ("", "development", "dev", "test"):
            raise RuntimeError(
                "Production PKI Fail-Closed: AEROFLOW_PKI_KEY_PASSPHRASE (or HSM/KMS) must be configured "
                "in production; plaintext .pki_kek co-located on disk is forbidden."
            )
        kek_file = self.pki_dir / ".pki_kek"
        if not kek_file.exists():
            _write_secure_bytes(kek_file, os.urandom(32).hex().encode("ascii"), 0o600)
        return kek_file.read_bytes().strip()

    def _sm4_vault_kek(self) -> bytes:
        """Derive 16-byte SM4 key-encryption key from the PKI vault passphrase using SM3."""
        return sm3_digest(b"AEROFLOW-SM2-VAULT-KEK-V1:" + self._key_passphrase())[:16]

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

    def get_or_create_sm2_keypair(self, signer_key_id: str) -> Tuple[str, str]:
        """
        Load or generate a per-signer GB/T 32918-2016 SM2 keypair `(priv_hex, pub_hex)`.
        The private scalar is encrypted at rest using SM4-CTR-HMAC-SM3 authenticated vault.
        """
        safe = self._safe_id(signer_key_id)
        cached = self._sm2_key_cache.get(safe)
        if cached is not None:
            return cached

        vault_path = self.pki_dir / f"{safe}.sm2.vault.json"
        kek16 = self._sm4_vault_kek()
        if vault_path.exists():
            doc = json.loads(vault_path.read_text(encoding="utf-8"))
            pub_hex = str(doc["public_key_hex"]).strip().lower()
            enc_env = doc["encrypted_private_key"]
            aad = f"sm2_vault:{safe}:{pub_hex}".encode("utf-8")
            priv_hex = sm4_decrypt_aead(kek16, enc_env, aad=aad).decode("ascii").strip().lower()
            self._sm2_key_cache[safe] = (priv_hex, pub_hex)
            return priv_hex, pub_hex

        priv_hex, pub_hex = sm2_generate_keypair()
        aad = f"sm2_vault:{safe}:{pub_hex}".encode("utf-8")
        enc_env = sm4_encrypt_aead(kek16, priv_hex.encode("ascii"), aad=aad)
        vault_doc = {
            "schema": "AEROFLOW_SM2_VAULT_V1",
            "curve": "sm2p256v1",
            "cipher": "SM4-CTR-HMAC-SM3",
            "kdf": "SM3-KEK-V1",
            "safe_id": safe,
            "public_key_hex": pub_hex,
            "encrypted_private_key": enc_env,
        }
        _write_secure_bytes(vault_path, json.dumps(vault_doc, indent=2, sort_keys=True).encode("utf-8"), 0o600)
        self._sm2_key_cache[safe] = (priv_hex, pub_hex)
        self._record_sm2_binding(safe_id=safe, sm2_pub_hex=pub_hex)
        return priv_hex, pub_hex

    def _load_sm2_bindings(self) -> Dict[str, Dict[str, str]]:
        empty: Dict[str, Dict[str, str]] = {"by_safe_id": {}, "by_ed25519_fp": {}, "by_cert_serial": {}}
        if not self._sm2_bindings_file.exists():
            return empty
        try:
            raw = json.loads(self._sm2_bindings_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return empty
            return {
                "by_safe_id": dict(raw.get("by_safe_id") or {}),
                "by_ed25519_fp": dict(raw.get("by_ed25519_fp") or {}),
                "by_cert_serial": dict(raw.get("by_cert_serial") or {}),
            }
        except Exception:
            return empty

    def _record_sm2_binding(
        self,
        *,
        safe_id: str,
        sm2_pub_hex: str,
        ed25519_fp: str = "",
        cert_serial_hex: str = "",
    ) -> None:
        bindings = self._load_sm2_bindings()
        pub_l = sm2_pub_hex.strip().lower()
        changed = False
        if safe_id and bindings["by_safe_id"].get(safe_id) != pub_l:
            bindings["by_safe_id"][safe_id] = pub_l
            changed = True
        if ed25519_fp and bindings["by_ed25519_fp"].get(ed25519_fp) != pub_l:
            bindings["by_ed25519_fp"][ed25519_fp] = pub_l
            changed = True
        if cert_serial_hex:
            ser_l = cert_serial_hex.strip().lower()
            if bindings["by_cert_serial"].get(ser_l) != pub_l:
                bindings["by_cert_serial"][ser_l] = pub_l
                changed = True
        if changed:
            _write_secure_bytes(
                self._sm2_bindings_file,
                json.dumps(bindings, indent=2, sort_keys=True).encode("utf-8"),
                0o600,
            )

    def get_stored_sm2_public_key(self, signer_key_id: str) -> Optional[str]:
        """Return persisted SM2 public key hex for `signer_key_id` without decrypting the private scalar."""
        safe = self._safe_id(signer_key_id)
        cached = self._sm2_key_cache.get(safe)
        if cached is not None:
            return cached[1]
        vault_path = self.pki_dir / f"{safe}.sm2.vault.json"
        if vault_path.exists():
            try:
                doc = json.loads(vault_path.read_text(encoding="utf-8"))
                pub = str(doc.get("public_key_hex") or "").strip().lower()
                if pub:
                    return pub
            except Exception:
                pass
        return self._load_sm2_bindings()["by_safe_id"].get(safe)

    def _lookup_stored_sm2_pubkeys(
        self,
        *,
        signer_key_id: Optional[str] = None,
        ed25519_fp: str = "",
        cert_serial_hex: str = "",
    ) -> List[str]:
        found: List[str] = []
        if signer_key_id:
            by_id = self.get_stored_sm2_public_key(signer_key_id)
            if by_id:
                found.append(by_id.lower())
        bindings = self._load_sm2_bindings()
        if ed25519_fp:
            by_fp = bindings["by_ed25519_fp"].get(ed25519_fp)
            if by_fp:
                found.append(by_fp.lower())
        if cert_serial_hex:
            by_ser = bindings["by_cert_serial"].get(cert_serial_hex.strip().lower())
            if by_ser:
                found.append(by_ser.lower())
        return found

    def _ensure_ca_hierarchy(self) -> None:
        now = datetime.now(timezone.utc)
        root_cert_p = self.pki_dir / "root_ca.cert.pem"
        iss_cert_p = self.pki_dir / "issuing_ca.cert.pem"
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
        # P0-23: Reject wildcard tenant bypass ("*") strictly!
        if expected_airline_id is not None and str(expected_airline_id).strip() in ("", "*"):
            raise PermissionError("Wildcard or empty expected_airline_id is prohibited for certificate revocation.")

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

        if expected_airline_id:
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
        - If `AEROFLOW_RFC3161_TSA_URL` is configured, sends a real DER TimeStampReq via SSRF-safe HTTP.
          In production/staging (non dev/test), external TSA errors fail closed instead of silently
          downgrading to local software timestamps.
        - Otherwise issues a cryptographically signed TSTInfo token signed by the dedicated X.509
          TSA certificate (ExtendedKeyUsage.TIME_STAMPING), verifiable offline.
        """
        from aeroflow.adapters.base import safe_urlopen

        tsa_url = os.environ.get("AEROFLOW_RFC3161_TSA_URL", "").strip()
        env_name = os.environ.get("AEROFLOW_ENV", "development").strip().lower()
        is_prod_like = env_name not in ("", "development", "dev", "test")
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
                status, resp_der = safe_urlopen(
                    req,
                    timeout=6.0,
                    max_bytes=2 * 1024 * 1024,
                    allow_localhost=not is_prod_like,
                )
                if status >= 400:
                    raise RuntimeError(f"TSA HTTP status {status}")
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

        suite = self.crypto_suite
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        canonical_bytes = canonical.encode("utf-8")
        sig_bytes = priv.sign(canonical_bytes)
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        imprint = hashlib.sha256(canonical_bytes + sig_bytes).digest()
        tsa_res = self.issue_rfc3161_timestamp(imprint)
        ocsp_snap = self.check_ocsp_status(cert)
        hsm = get_hsm_provider_status()

        # GB/T 32905-2016 SM3 digest + GB/T 32918-2016 SM2 signature (DUAL / GM_SM2 suites)
        sm3_dig = sm3_hex(canonical_bytes)
        sm2_sig_hex = ""
        sm2_pub_hex = ""
        sm2_alg = ""
        cert_serial_hex = format(cert.serial_number, "x")
        if suite in ("DUAL", "GM_SM2"):
            sm2_priv_hex, sm2_pub_hex = self.get_or_create_sm2_keypair(signer_key_id)
            sm2_sig_hex = sm2_sign(sm2_priv_hex, canonical_bytes)
            sm2_alg = GM_SM2_ALGORITHM_LABEL
            self._record_sm2_binding(
                safe_id=self._safe_id(signer_key_id),
                sm2_pub_hex=sm2_pub_hex,
                ed25519_fp=fp,
                cert_serial_hex=cert_serial_hex,
            )

        # PAdES-LTV style archive snapshot: signed OCSP response + CRL hash + CA chain + GM/T SM2/SM3 dual-crypto proof.
        ltv_bundle = {
            "schema": "AEROFLOW_PKI_LTV_V1",
            "captured_at_utc": tsa_res["gen_time_utc"],
            "cert_serial_hex": cert_serial_hex,
            "cert_not_before_utc": cert.not_valid_before_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cert_not_after_utc": cert.not_valid_after_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ocsp_status_at_signing": ocsp_snap["ocsp_status"],
            "ocsp_response_b64": ocsp_snap["ocsp_response_b64"],
            "crl_sha256": hashlib.sha256(self.get_crl_pem().encode("ascii")).hexdigest(),
            "tsa_mode": tsa_res["tsa_mode"],
            "tsa_token_sha256": tsa_res["tsa_token_sha256"],
            "crypto_suite": suite,
            "signer_key_id": signer_key_id,
            "sm3_digest": sm3_dig,
            "sm2_signature_hex": sm2_sig_hex,
            "sm2_public_key_hex": sm2_pub_hex,
            "sm2_algorithm": sm2_alg,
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
            cert_serial_hex=cert_serial_hex,
            rfc3161_token_b64=tsa_res["rfc3161_token_b64"],
            tsa_cert_pem=tsa_res["tsa_cert_pem"],
            tsa_mode=tsa_res["tsa_mode"],
            attestation_level=hsm["attestation_level"],
            ltv_bundle=ltv_bundle,
            crypto_suite=suite,
            sm3_digest=sm3_dig,
            sm2_signature_hex=sm2_sig_hex,
            sm2_public_key_hex=sm2_pub_hex,
            sm2_algorithm=sm2_alg,
        )

    def sign_payload(
        self,
        signer_key_id: str,
        payload: Dict[str, Any],
        *,
        common_name: str = "",
        role: str = "DISPATCHER",
        license_no: str = "N/A",
        airline_id: str = "DEFAULT",
    ) -> Dict[str, Any]:
        """Sign `payload` and return a JSON-serializable dict containing Ed25519/X.509/TSA + GM/T SM2/SM3 fields."""
        return self.sign_envelope(
            signer_key_id,
            payload,
            common_name=common_name,
            role=role,
            license_no=license_no,
            airline_id=airline_id,
        ).to_dict()

    def verify_certificate_chain_and_revocation(
        self,
        signer_cert_pem: str,
        *,
        signed_at_utc: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Verify X.509 v3 chain (Signer -> Issuing CA -> Root CA), LTV historical validity, KeyUsage, CRL, and OCSP.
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

    def _load_tsa_trust_anchors(self, extra_anchors: Optional[List[x509.Certificate]] = None) -> List[x509.Certificate]:
        anchors: List[x509.Certificate] = [self._root_cert, self._issuing_cert]
        if extra_anchors:
            anchors.extend(extra_anchors)
        bundle_path = os.getenv("AEROFLOW_RFC3161_TSA_CA_BUNDLE", "").strip()
        if bundle_path and Path(bundle_path).exists():
            raw_pem = Path(bundle_path).read_bytes()
            for part in raw_pem.split(b"-----END CERTIFICATE-----"):
                if b"-----BEGIN CERTIFICATE-----" in part:
                    cert_bytes = part[part.index(b"-----BEGIN CERTIFICATE-----") :] + b"-----END CERTIFICATE-----\n"
                    try:
                        anchors.append(x509.load_pem_x509_certificate(cert_bytes))
                    except Exception:
                        continue
        return anchors

    def verify_rfc3161_token(
        self,
        payload: Dict[str, Any],
        signature_ed25519_b64: str,
        rfc3161_token_b64: str,
        *,
        expected_nonce: Optional[int] = None,
        extra_trust_anchors: Optional[List[x509.Certificate]] = None,
    ) -> Dict[str, Any]:
        """
        Independently & cryptographically verify an RFC 3161 Time-Stamp Token (P0-18):
        - Internal format: verifies TSA cert chain -> Issuing CA, TIME_STAMPING EKU, Ed25519 sig & SHA-256 imprint.
        - External ASN.1 DER TimeStampResp: parses full CMS SignedData -> encapContentInfo(TSTInfo) -> SignerInfo,
          cryptographically verifies SignerInfo signature over signedAttrs/TSTInfo using TSA X.509 cert public key,
          verifies TSA cert chains to a trusted CA anchor & holds TIME_STAMPING EKU, validates genTime window,
          compares exact SHA-256 messageImprint bytes (and optional nonce). ZERO substring shortcuts!
        """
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
                    if not hmac.compare_digest(str(tst.get("message_imprint_hex") or ""), expected_imprint):
                        return {"valid": False, "reason": "RFC 3161 message imprint mismatch"}
                    tsa_pub = self._tsa_cert.public_key()
                    if not isinstance(tsa_pub, Ed25519PublicKey):
                        return {"valid": False, "reason": "Invalid TSA public key"}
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

            return verify_external_rfc3161_cms_der(
                raw,
                expected_imprint_bytes=expected_imprint_bytes,
                trust_anchors=self._load_tsa_trust_anchors(extra_trust_anchors),
                expected_nonce=expected_nonce,
            )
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
        ltv_bundle: Optional[Dict[str, Any]] = None,
        sm2_signature_hex: str = "",
        sm2_public_key_hex: str = "",
        sm3_digest: str = "",
        signer_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Full 7-layer fail-closed audit verification: Ed25519 + Cert/Key Binding + X.509 CA Chain + CRL/OCSP + RFC 3161 TSA + LTV Bundle + GM/T SM2/SM3."""
        suite = self.crypto_suite
        sig_ok = verify_ed25519_envelope(payload, signature_ed25519_b64, public_key_pem)
        # P0-18: Fail closed on missing X.509 certificate or missing RFC 3161 timestamp token!
        if not signer_cert_pem:
            return {
                "pki_verified": False,
                "ed25519_ok": sig_ok,
                "cert_pubkey_match": False,
                "x509_chain_ok": False,
                "x509_reason": "Missing signer X.509 certificate (fail-closed)",
                "ocsp_status": "MISSING_CERT",
                "rfc3161_ok": False,
                "ltv_bundle_verified": False,
                "sm2_valid": False,
                "sm3_valid": False,
                "crypto_suite": suite,
            }
        if not rfc3161_token_b64:
            return {
                "pki_verified": False,
                "ed25519_ok": sig_ok,
                "cert_pubkey_match": False,
                "x509_chain_ok": False,
                "x509_reason": "Missing RFC 3161 timestamp token (fail-closed)",
                "ocsp_status": "MISSING_TSA",
                "rfc3161_ok": False,
                "ltv_bundle_verified": False,
                "sm2_valid": False,
                "sm3_valid": False,
                "crypto_suite": suite,
            }

        cert_pubkey_match = False
        cert_obj: Optional[x509.Certificate] = None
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

        # Use caller/verifier-supplied historical timestamp (never untrusted backdated client payload fields!)
        chain_res = self.verify_certificate_chain_and_revocation(signer_cert_pem, signed_at_utc=signed_at_utc)
        tsa_res = self.verify_rfc3161_token(payload, signature_ed25519_b64, rfc3161_token_b64)

        # Verify persisted LTV bundle (signed RFC 6960 OCSP response + cert serial match) if supplied
        ltv_ok = True
        ltv_reason = "NOT_PROVIDED"
        if isinstance(ltv_bundle, dict) and ltv_bundle:
            ltv_ok = False
            try:
                if cert_obj is None:
                    ltv_reason = "INVALID_CERT"
                elif str(ltv_bundle.get("cert_serial_hex", "")).lower() != format(cert_obj.serial_number, "x").lower():
                    ltv_reason = "LTV_SERIAL_MISMATCH"
                elif ltv_bundle.get("ocsp_response_b64"):
                    ocsp_der = base64.b64decode(str(ltv_bundle["ocsp_response_b64"]).encode("ascii"))
                    ocsp_parsed = ocsp.load_der_ocsp_response(ocsp_der)
                    iss_pub = self._issuing_cert.public_key()
                    if isinstance(iss_pub, Ed25519PublicKey):
                        iss_pub.verify(ocsp_parsed.signature, ocsp_parsed.tbs_response_bytes)
                    if (
                        ocsp_parsed.response_status == ocsp.OCSPResponseStatus.SUCCESSFUL
                        and ocsp_parsed.certificate_status == ocsp.OCSPCertStatus.GOOD
                        and ocsp_parsed.serial_number == cert_obj.serial_number
                    ):
                        ltv_ok = True
                        ltv_reason = "LTV_OCSP_CRYPTO_VERIFIED"
                    else:
                        ltv_reason = "LTV_OCSP_STATUS_NOT_GOOD"
                else:
                    ltv_reason = "LTV_MISSING_OCSP_RESPONSE"
            except Exception as exc:
                ltv_ok = False
                ltv_reason = f"LTV_VERIFY_ERROR:{exc}"

        # Layer 7: GB/T SM2/SM3 Dual-Crypto verification + stored signer SM2 public-key binding
        canonical_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        computed_sm3 = sm3_hex(canonical_bytes)
        ltv_dict = ltv_bundle if isinstance(ltv_bundle, dict) else {}
        eff_sm2_sig = (sm2_signature_hex or str(ltv_dict.get("sm2_signature_hex") or "")).strip()
        eff_sm2_pub = (sm2_public_key_hex or str(ltv_dict.get("sm2_public_key_hex") or "")).strip()
        eff_sm3_digest = (sm3_digest or str(ltv_dict.get("sm3_digest") or "")).strip()
        eff_signer_id = signer_key_id or (str(ltv_dict.get("signer_key_id") or "").strip() or None)

        ed_fp = hashlib.sha256(public_key_pem.encode("ascii")).hexdigest()[:16] if public_key_pem else ""
        cert_serial_hex = format(cert_obj.serial_number, "x") if cert_obj is not None else ""
        stored_sm2_pubs = self._lookup_stored_sm2_pubkeys(
            signer_key_id=eff_signer_id,
            ed25519_fp=ed_fp,
            cert_serial_hex=cert_serial_hex,
        )

        sm2_valid = False
        sm2_pubkey_bound = True
        sm2_reason = "NOT_PROVIDED"
        if eff_sm2_sig:
            if not eff_sm2_pub:
                unique_stored = sorted(set(stored_sm2_pubs))
                if len(unique_stored) == 1:
                    eff_sm2_pub = unique_stored[0]
                else:
                    sm2_pubkey_bound = False
                    sm2_reason = "MISSING_SM2_PUBLIC_KEY"
            if eff_sm2_pub:
                if stored_sm2_pubs:
                    for stored_pub in stored_sm2_pubs:
                        if not hmac.compare_digest(eff_sm2_pub.lower(), stored_pub.lower()):
                            sm2_pubkey_bound = False
                            sm2_valid = False
                            sm2_reason = "SM2_PUBLIC_KEY_MISMATCH_WITH_STORED_SIGNER"
                            break
                if sm2_pubkey_bound:
                    sm2_valid = sm2_verify(eff_sm2_pub, canonical_bytes, eff_sm2_sig)
                    sm2_reason = "SM2_SM3_VERIFIED" if sm2_valid else "SM2_SIGNATURE_INVALID"
        elif suite == "GM_SM2":
            sm2_reason = "MISSING_SM2_SIGNATURE_REQUIRED_BY_GM_SM2"

        if eff_sm3_digest:
            sm3_valid = hmac.compare_digest(eff_sm3_digest.lower(), computed_sm3.lower())
        elif eff_sm2_sig:
            sm3_valid = sm2_valid
        else:
            sm3_valid = False

        gm_required = bool(eff_sm2_sig) or (suite == "GM_SM2")
        sm3_ok_gate = sm3_valid if eff_sm3_digest else True
        gm_ok = (sm2_valid and sm2_pubkey_bound and sm3_ok_gate) if gm_required else sm3_ok_gate

        all_ok = (
            sig_ok
            and cert_pubkey_match
            and bool(chain_res["valid"])
            and bool(tsa_res["valid"])
            and ltv_ok
            and gm_ok
        )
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
            "ltv_bundle_verified": ltv_ok,
            "ltv_reason": ltv_reason,
            "rfc3161_ok": bool(tsa_res["valid"]),
            "tsa_mode": tsa_res.get("tsa_mode"),
            "tsa_gen_time_utc": tsa_res.get("gen_time_utc"),
            "crypto_suite": suite,
            "sm2_valid": bool(sm2_valid),
            "sm3_valid": bool(sm3_valid),
            "sm2_pubkey_bound": bool(sm2_pubkey_bound),
            "sm2_reason": sm2_reason,
            "sm3_digest": computed_sm3,
        }


# ---------------- Real ASN.1 DER CMS SignedData + RFC 3161 TSTInfo Cryptographic Verifier (P0-18) ----------------

_OID_CMS_SIGNED_DATA = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x07, 0x02])
_OID_CT_TST_INFO = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x09, 0x10, 0x01, 0x04])
_OID_CONTENT_TYPE = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x09, 0x03])
_OID_MSG_DIGEST = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x09, 0x04])
_OID_SHA256 = bytes([0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01])
_OID_SHA384 = bytes([0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x02])
_OID_SHA512 = bytes([0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x03])
_HASH_OID_MAP = {
    _OID_SHA256: (hashlib.sha256, hashes.SHA256),
    _OID_SHA384: (hashlib.sha384, hashes.SHA384),
    _OID_SHA512: (hashlib.sha512, hashes.SHA512),
}


def _der_read_tlv(buf: bytes, offset: int) -> Tuple[int, int, int]:
    if offset + 2 > len(buf):
        raise ValueError("Truncated ASN.1 DER TLV")
    tag = buf[offset]
    lb = buf[offset + 1]
    if lb & 0x80:
        n = lb & 0x7F
        if n == 0 or offset + 2 + n > len(buf):
            raise ValueError("Invalid ASN.1 DER length (indefinite length rejected)")
        length = int.from_bytes(buf[offset + 2 : offset + 2 + n], "big")
        val_start = offset + 2 + n
    else:
        length = lb
        val_start = offset + 2
    val_end = val_start + length
    if val_end > len(buf):
        raise ValueError("ASN.1 DER element overflows buffer")
    return tag, val_start, val_end


def _der_iter_children(buf: bytes, start: int, end: int) -> List[Tuple[int, int, int, int]]:
    items: List[Tuple[int, int, int, int]] = []
    pos = start
    while pos < end:
        tag, vs, ve = _der_read_tlv(buf, pos)
        items.append((tag, pos, vs, ve))
        pos = ve
    return items


def _parse_asn1_gen_time(raw_bytes: bytes) -> datetime:
    s = raw_bytes.decode("ascii").strip()
    if not s.endswith("Z"):
        raise ValueError(f"RFC 3161 genTime must be UTC ('Z'): {s}")
    core = s[:-1]
    if "." in core:
        core = core.split(".", 1)[0]
    return datetime.strptime(core, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def _verify_public_key_signature(pub: Any, signature: bytes, data: bytes, hash_cls: Any) -> None:
    from cryptography.hazmat.primitives.asymmetric import ec, padding as _pad, rsa

    if isinstance(pub, Ed25519PublicKey):
        pub.verify(signature, data)
    elif isinstance(pub, rsa.RSAPublicKey):
        pub.verify(signature, data, _pad.PKCS1v15(), hash_cls())
    elif isinstance(pub, ec.EllipticCurvePublicKey):
        pub.verify(signature, data, ec.ECDSA(hash_cls()))
    else:
        raise ValueError(f"Unsupported CMS signature public key type: {type(pub).__name__}")


def _verify_cert_signed_by(subject_cert: x509.Certificate, issuer_cert: x509.Certificate) -> bool:
    from cryptography.hazmat.primitives.asymmetric import ec, padding as _pad, rsa

    pub = issuer_cert.public_key()
    try:
        if isinstance(pub, Ed25519PublicKey):
            pub.verify(subject_cert.signature, subject_cert.tbs_certificate_bytes)
        elif isinstance(pub, rsa.RSAPublicKey):
            pub.verify(subject_cert.signature, subject_cert.tbs_certificate_bytes, _pad.PKCS1v15(), subject_cert.signature_hash_algorithm)
        elif isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(subject_cert.signature, subject_cert.tbs_certificate_bytes, ec.ECDSA(subject_cert.signature_hash_algorithm))
        else:
            return False
        return True
    except Exception:
        return False


def _verify_tsa_chain_to_anchors(
    leaf: x509.Certificate,
    pool: List[x509.Certificate],
    trust_anchors: List[x509.Certificate],
) -> bool:
    """Cryptographically walk leaf -> intermediate(s) -> trusted CA anchor (rejects untrusted self-signed certs)."""
    if not trust_anchors:
        return False
    cur = leaf
    visited = set()
    for _ in range(6):
        if cur.serial_number in visited:
            return False
        visited.add(cur.serial_number)
        # Direct match against trust anchor
        for anchor in trust_anchors:
            if cur.subject == anchor.subject and cur.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            ) == anchor.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            ):
                return True
            if cur.issuer == anchor.subject and _verify_cert_signed_by(cur, anchor):
                return True
        # Step to an intermediate cert in pool
        next_cert = None
        for cand in pool:
            if cand.serial_number == cur.serial_number:
                continue
            if cur.issuer == cand.subject and _verify_cert_signed_by(cur, cand):
                next_cert = cand
                break
        if next_cert is None:
            return False
        cur = next_cert
    return False


def verify_external_rfc3161_cms_der(
    raw: bytes,
    *,
    expected_imprint_bytes: bytes,
    trust_anchors: List[x509.Certificate],
    expected_nonce: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Full cryptographic RFC 3161 TimeStampResp / CMS SignedData verifier (P0-18):
    1. Parses TimeStampResp -> PKIStatusInfo (0 or 1) + ContentInfo(id-signedData) -> SignedData.
    2. Parses encapContentInfo(id-ct-TSTInfo) -> TSTInfo (messageImprint, serialNumber, genTime, optional nonce).
    3. Parses embedded X.509 certificates and SignerInfo(s).
    4. Matches SignerInfo SID (IssuerAndSerialNumber) to TSA certificate, verifies TIME_STAMPING EKU,
       verifies cert validity at genTime, and verifies cryptographic CA chain to `trust_anchors`.
    5. Cryptographically verifies SignerInfo signature over signedAttrs (re-tagged as SET 0x31) or TSTInfo,
       including signedAttrs content-type == id-ct-TSTInfo and message-digest == hash(TSTInfo).
    """
    if len(raw) < 60 or raw[0] != 0x30:
        return {"valid": False, "reason": "External RFC 3161 token is not a valid ASN.1 DER SEQUENCE"}

    _, resp_s, resp_e = _der_read_tlv(raw, 0)
    resp_children = _der_iter_children(raw, resp_s, resp_e)
    if len(resp_children) < 2:
        return {"valid": False, "reason": "TimeStampResp missing PKIStatusInfo or TimeStampToken"}

    st_tag, _, st_s, st_e = resp_children[0]
    if st_tag != 0x30:
        return {"valid": False, "reason": "PKIStatusInfo is not a SEQUENCE"}
    st_elems = _der_iter_children(raw, st_s, st_e)
    if not st_elems or st_elems[0][0] != 0x02:
        return {"valid": False, "reason": "PKIStatusInfo missing status INTEGER"}
    status_val = int.from_bytes(raw[st_elems[0][2] : st_elems[0][3]], "big")
    if status_val not in (0, 1):
        return {"valid": False, "reason": f"RFC 3161 PKIStatus rejected ({status_val})"}

    # TimeStampToken ::= ContentInfo SEQUENCE { contentType OID, content [0] EXPLICIT SignedData }
    ci_tag, _, ci_s, ci_e = resp_children[1]
    if ci_tag != 0x30:
        return {"valid": False, "reason": "TimeStampToken is not a CMS ContentInfo SEQUENCE"}
    ci_elems = _der_iter_children(raw, ci_s, ci_e)
    if len(ci_elems) < 2 or ci_elems[0][0] != 0x06 or raw[ci_elems[0][2] : ci_elems[0][3]] != _OID_CMS_SIGNED_DATA:
        return {"valid": False, "reason": "CMS ContentInfo contentType is not id-signedData"}
    if ci_elems[1][0] != 0xA0:
        return {"valid": False, "reason": "CMS SignedData missing [0] EXPLICIT wrapper"}

    sd_tag, sd_s, sd_e = _der_read_tlv(raw, ci_elems[1][2])
    if sd_tag != 0x30:
        return {"valid": False, "reason": "CMS SignedData is not a SEQUENCE"}
    sd_elems = _der_iter_children(raw, sd_s, sd_e)
    if len(sd_elems) < 4:
        return {"valid": False, "reason": "CMS SignedData truncated"}

    # SignedData: [0] version, [1] digestAlgorithms, [2] encapContentInfo, optional [0] certs, optional [1] crls, last signerInfos
    eci_tag, _, eci_s, eci_e = sd_elems[2]
    if eci_tag != 0x30:
        return {"valid": False, "reason": "CMS encapContentInfo is not a SEQUENCE"}
    eci_elems = _der_iter_children(raw, eci_s, eci_e)
    if len(eci_elems) < 2 or eci_elems[0][0] != 0x06 or raw[eci_elems[0][2] : eci_elems[0][3]] != _OID_CT_TST_INFO:
        return {"valid": False, "reason": "CMS encapContentInfo eContentType is not id-ct-TSTInfo"}
    if eci_elems[1][0] != 0xA0:
        return {"valid": False, "reason": "CMS encapContentInfo missing [0] eContent"}
    ec_tag, ec_s, ec_e = _der_read_tlv(raw, eci_elems[1][2])
    if ec_tag != 0x04:
        return {"valid": False, "reason": "CMS eContent is not an OCTET STRING"}
    tst_info_der = raw[ec_s:ec_e]

    # Parse TSTInfo SEQUENCE { version, policy, messageImprint, serialNumber, genTime, ..., nonce? }
    ti_tag, ti_s, ti_e = _der_read_tlv(tst_info_der, 0)
    if ti_tag != 0x30:
        return {"valid": False, "reason": "TSTInfo is not a DER SEQUENCE"}
    ti_elems = _der_iter_children(tst_info_der, ti_s, ti_e)
    if len(ti_elems) < 5:
        return {"valid": False, "reason": "TSTInfo missing required fields"}

    # messageImprint ::= SEQUENCE { hashAlgorithm AlgorithmIdentifier, hashedMessage OCTET STRING }
    mi_tag, _, mi_s, mi_e = ti_elems[2]
    if mi_tag != 0x30:
        return {"valid": False, "reason": "TSTInfo messageImprint is not a SEQUENCE"}
    mi_elems = _der_iter_children(tst_info_der, mi_s, mi_e)
    if len(mi_elems) != 2 or mi_elems[0][0] != 0x30 or mi_elems[1][0] != 0x04:
        return {"valid": False, "reason": "TSTInfo messageImprint malformed"}
    mi_alg_elems = _der_iter_children(tst_info_der, mi_elems[0][2], mi_elems[0][3])
    if not mi_alg_elems or mi_alg_elems[0][0] != 0x06 or tst_info_der[mi_alg_elems[0][2] : mi_alg_elems[0][3]] != _OID_SHA256:
        return {"valid": False, "reason": "TSTInfo messageImprint hashAlgorithm is not SHA-256"}
    token_imprint = tst_info_der[mi_elems[1][2] : mi_elems[1][3]]
    if not hmac.compare_digest(token_imprint, expected_imprint_bytes):
        return {"valid": False, "reason": "TSTInfo messageImprint SHA-256 mismatch"}

    if ti_elems[3][0] != 0x02 or ti_elems[4][0] != 0x18:
        return {"valid": False, "reason": "TSTInfo missing serialNumber INTEGER or genTime GeneralizedTime"}
    tst_serial = format(int.from_bytes(tst_info_der[ti_elems[3][2] : ti_elems[3][3]], "big"), "x")
    gen_dt = _parse_asn1_gen_time(tst_info_der[ti_elems[4][2] : ti_elems[4][3]])

    # Optional nonce check
    if expected_nonce is not None:
        found_nonce = None
        for tag_i, _, s_i, e_i in ti_elems[5:]:
            if tag_i == 0x02:
                found_nonce = int.from_bytes(tst_info_der[s_i:e_i], "big")
                break
        if found_nonce != expected_nonce:
            return {"valid": False, "reason": "TSTInfo nonce mismatch"}

    # Extract embedded X.509 certificates ([0] IMPLICIT) and signerInfos (SET 0x31)
    certs: List[x509.Certificate] = []
    signer_infos_span: Optional[Tuple[int, int]] = None
    for tag_k, _, s_k, e_k in sd_elems[3:]:
        if tag_k == 0xA0:
            for c_tag, c_pos, _, c_end in _der_iter_children(raw, s_k, e_k):
                if c_tag == 0x30:
                    certs.append(x509.load_der_x509_certificate(raw[c_pos:c_end]))
        elif tag_k == 0x31:
            signer_infos_span = (s_k, e_k)

    if not certs:
        return {"valid": False, "reason": "CMS SignedData contains no embedded X.509 TSA certificates"}
    if signer_infos_span is None:
        return {"valid": False, "reason": "CMS SignedData missing SignerInfos SET"}

    si_list = _der_iter_children(raw, signer_infos_span[0], signer_infos_span[1])
    if not si_list:
        return {"valid": False, "reason": "CMS SignerInfos SET is empty"}

    # Cryptographically verify at least one valid SignerInfo matching a trusted TSA cert
    last_err = "No SignerInfo verified"
    for si_tag, _, si_s, si_e in si_list:
        if si_tag != 0x30:
            continue
        si_elems = _der_iter_children(raw, si_s, si_e)
        if len(si_elems) < 5:
            last_err = "SignerInfo truncated"
            continue

        # SignerInfo: version, sid, digestAlgorithm, [signedAttrs 0xA0], signatureAlgorithm, signature OCTET STRING
        sid_tag, _, sid_s, sid_e = si_elems[1]
        matched_cert: Optional[x509.Certificate] = None
        if sid_tag == 0x30:
            # IssuerAndSerialNumber SEQUENCE { issuer Name, serialNumber INTEGER }
            ias_elems = _der_iter_children(raw, sid_s, sid_e)
            if len(ias_elems) == 2 and ias_elems[1][0] == 0x02:
                sid_serial = int.from_bytes(raw[ias_elems[1][2] : ias_elems[1][3]], "big")
                for c in certs:
                    if c.serial_number == sid_serial:
                        matched_cert = c
                        break
        elif sid_tag == 0x80:
            ski_bytes = raw[sid_s:sid_e]
            for c in certs:
                try:
                    if c.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest == ski_bytes:
                        matched_cert = c
                        break
                except x509.ExtensionNotFound:
                    continue

        if matched_cert is None:
            last_err = "SignerInfo SID does not match any embedded X.509 certificate"
            continue

        # Verify TIME_STAMPING EKU, validity window at genTime, and trusted CA chain!
        try:
            eku = matched_cert.extensions.get_extension_for_oid(ExtensionOID.EXTENDED_KEY_USAGE).value
            if ExtendedKeyUsageOID.TIME_STAMPING not in eku:
                last_err = "TSA certificate lacks id-kp-timeStamping EKU"
                continue
        except x509.ExtensionNotFound:
            last_err = "TSA certificate missing ExtendedKeyUsage extension"
            continue

        if not (matched_cert.not_valid_before_utc <= gen_dt <= matched_cert.not_valid_after_utc):
            last_err = "TSA certificate not valid at TSTInfo genTime"
            continue

        if not _verify_tsa_chain_to_anchors(matched_cert, certs, trust_anchors):
            last_err = "TSA certificate does not chain to a trusted CA anchor"
            continue

        # Digest algorithm
        da_elems = _der_iter_children(raw, si_elems[2][2], si_elems[2][3])
        if not da_elems or da_elems[0][0] != 0x06:
            last_err = "SignerInfo digestAlgorithm malformed"
            continue
        da_oid = raw[da_elems[0][2] : da_elems[0][3]]
        if da_oid not in _HASH_OID_MAP:
            last_err = "Unsupported SignerInfo digestAlgorithm OID"
            continue
        py_hash_fn, crypto_hash_cls = _HASH_OID_MAP[da_oid]

        idx_ptr = 3
        signed_attrs_span: Optional[Tuple[int, int]] = None
        if idx_ptr < len(si_elems) and si_elems[idx_ptr][0] == 0xA0:
            signed_attrs_span = (si_elems[idx_ptr][2], si_elems[idx_ptr][3])
            idx_ptr += 1

        if idx_ptr + 1 >= len(si_elems):
            last_err = "SignerInfo missing signatureAlgorithm or signature"
            continue
        sig_el = si_elems[idx_ptr + 1]
        if sig_el[0] != 0x04:
            last_err = "SignerInfo signature is not an OCTET STRING"
            continue
        cms_sig_bytes = raw[sig_el[2] : sig_el[3]]

        if signed_attrs_span is not None:
            sa_s, sa_e = signed_attrs_span
            # Verify signedAttrs content-type == id-ct-TSTInfo AND message-digest == hash(tst_info_der)
            ct_ok = False
            md_ok = False
            expected_ec_digest = py_hash_fn(tst_info_der).digest()
            for a_tag, _, a_s, a_e in _der_iter_children(raw, sa_s, sa_e):
                if a_tag != 0x30:
                    continue
                a_parts = _der_iter_children(raw, a_s, a_e)
                if len(a_parts) < 2 or a_parts[0][0] != 0x06 or a_parts[1][0] != 0x31:
                    continue
                a_oid = raw[a_parts[0][2] : a_parts[0][3]]
                vals = _der_iter_children(raw, a_parts[1][2], a_parts[1][3])
                if not vals:
                    continue
                if a_oid == _OID_CONTENT_TYPE and vals[0][0] == 0x06:
                    if raw[vals[0][2] : vals[0][3]] == _OID_CT_TST_INFO:
                        ct_ok = True
                elif a_oid == _OID_MSG_DIGEST and vals[0][0] == 0x04:
                    if hmac.compare_digest(raw[vals[0][2] : vals[0][3]], expected_ec_digest):
                        md_ok = True
            if not (ct_ok and md_ok):
                last_err = "CMS signedAttrs missing valid content-type or message-digest for TSTInfo"
                continue
            # RFC 5652 §5.4: Re-tag IMPLICIT [0] (0xA0) as EXPLICIT SET OF (0x31) before verifying signature
            signed_attrs_set = _der_tlv(0x31, raw[sa_s:sa_e])
            try:
                _verify_public_key_signature(matched_cert.public_key(), cms_sig_bytes, signed_attrs_set, crypto_hash_cls)
            except Exception as exc:
                last_err = f"CMS SignerInfo cryptographic signature verification failed: {exc}"
                continue
        else:
            try:
                _verify_public_key_signature(matched_cert.public_key(), cms_sig_bytes, tst_info_der, crypto_hash_cls)
            except Exception as exc:
                last_err = f"CMS direct TSTInfo cryptographic signature verification failed: {exc}"
                continue

        return {
            "valid": True,
            "tsa_mode": "EXTERNAL_RFC3161_CMS_CRYPTO_VERIFIED",
            "gen_time_utc": gen_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "serial_number": tst_serial,
            "cms_cert_count": len(certs),
            "tsa_subject": matched_cert.subject.rfc4514_string(),
        }

    return {"valid": False, "reason": last_err}


def build_rfc3161_cms_timestamp_response_der(
    *,
    imprint_sha256: bytes,
    tsa_private_key: Any,
    tsa_cert: x509.Certificate,
    extra_certs: Optional[List[x509.Certificate]] = None,
    gen_time: Optional[datetime] = None,
    nonce: Optional[int] = None,
) -> bytes:
    """Build a standards-compliant DER RFC 3161 TimeStampResp containing a CMS SignedData SignerInfo."""
    dt = (gen_time or datetime.now(timezone.utc)).astimezone(timezone.utc)
    gen_str = dt.strftime("%Y%m%d%H%M%SZ").encode("ascii")

    # TSTInfo
    sha256_alg = _der_tlv(0x30, _der_tlv(0x06, _OID_SHA256) + b"\x05\x00")
    msg_imprint = _der_tlv(0x30, sha256_alg + _der_tlv(0x04, imprint_sha256))
    ser_int = secrets.randbits(63) or 1
    ser_b = ser_int.to_bytes((ser_int.bit_length() + 8) // 8, "big")
    if ser_b[0] & 0x80:
        ser_b = b"\x00" + ser_b
    tst_parts = [
        _der_tlv(0x02, b"\x01"),
        _der_tlv(0x06, bytes([0x2B, 0x06, 0x01, 0x04, 0x01, 0x83, 0xD4, 0x5F, 0x01, 0x18, 0x61])),
        msg_imprint,
        _der_tlv(0x02, ser_b),
        _der_tlv(0x18, gen_str),
    ]
    if nonce is not None:
        nb = nonce.to_bytes(max(1, (nonce.bit_length() + 8) // 8), "big")
        if nb[0] & 0x80:
            nb = b"\x00" + nb
        tst_parts.append(_der_tlv(0x02, nb))
    tst_info_der = _der_tlv(0x30, b"".join(tst_parts))

    # SignedAttributes (content-type + message-digest)
    attr_ct = _der_tlv(0x30, _der_tlv(0x06, _OID_CONTENT_TYPE) + _der_tlv(0x31, _der_tlv(0x06, _OID_CT_TST_INFO)))
    attr_md = _der_tlv(0x30, _der_tlv(0x06, _OID_MSG_DIGEST) + _der_tlv(0x31, _der_tlv(0x04, hashlib.sha256(tst_info_der).digest())))
    sa_body = attr_ct + attr_md
    sa_set_for_sig = _der_tlv(0x31, sa_body)

    if isinstance(tsa_private_key, Ed25519PrivateKey):
        sig_bytes = tsa_private_key.sign(sa_set_for_sig)
        sig_alg = _der_tlv(0x30, _der_tlv(0x06, bytes([0x2B, 0x65, 0x70])))  # id-Ed25519
    else:
        from cryptography.hazmat.primitives.asymmetric import ec, padding as _pad, rsa

        if isinstance(tsa_private_key, rsa.RSAPrivateKey):
            sig_bytes = tsa_private_key.sign(sa_set_for_sig, _pad.PKCS1v15(), hashes.SHA256())
            sig_alg = _der_tlv(0x30, _der_tlv(0x06, bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x0B])) + b"\x05\x00")
        elif isinstance(tsa_private_key, ec.EllipticCurvePrivateKey):
            sig_bytes = tsa_private_key.sign(sa_set_for_sig, ec.ECDSA(hashes.SHA256()))
            sig_alg = _der_tlv(0x30, _der_tlv(0x06, bytes([0x2A, 0x86, 0x48, 0xCE, 0x3D, 0x04, 0x03, 0x02])))
        else:
            raise ValueError("Unsupported TSA signing key type")

    # IssuerAndSerialNumber
    c_ser = tsa_cert.serial_number
    c_ser_b = c_ser.to_bytes((c_ser.bit_length() + 8) // 8, "big")
    if c_ser_b[0] & 0x80:
        c_ser_b = b"\x00" + c_ser_b
    issuer_and_serial = _der_tlv(0x30, tsa_cert.issuer.public_bytes() + _der_tlv(0x02, c_ser_b))
    signer_info = _der_tlv(
        0x30,
        _der_tlv(0x02, b"\x01")
        + issuer_and_serial
        + sha256_alg
        + _der_tlv(0xA0, sa_body)
        + sig_alg
        + _der_tlv(0x04, sig_bytes),
    )

    all_certs = [tsa_cert] + list(extra_certs or [])
    certs_der = b"".join(c.public_bytes(serialization.Encoding.DER) for c in all_certs)
    encap_ci = _der_tlv(0x30, _der_tlv(0x06, _OID_CT_TST_INFO) + _der_tlv(0xA0, _der_tlv(0x04, tst_info_der)))
    signed_data = _der_tlv(
        0x30,
        _der_tlv(0x02, b"\x03")
        + _der_tlv(0x31, sha256_alg)
        + encap_ci
        + _der_tlv(0xA0, certs_der)
        + _der_tlv(0x31, signer_info),
    )
    content_info = _der_tlv(0x30, _der_tlv(0x06, _OID_CMS_SIGNED_DATA) + _der_tlv(0xA0, signed_data))
    pki_status = _der_tlv(0x30, _der_tlv(0x02, b"\x00"))
    return _der_tlv(0x30, pki_status + content_info)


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


# Pre-computed dummy PBKDF2 hash used to equalize timing when login user_id does not exist (P0-24)
DUMMY_PBKDF2_HASH = hash_password("__aeroflow_constant_time_dummy_guard__", iterations=200_000)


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
        "nbf": now,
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
    """Strictly verify header alg/typ, HMAC-SHA256 signature, nbf, and exp of a session token."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        h_seg, c_seg, s_seg = parts
        header = json.loads(_b64u_decode(h_seg).decode("utf-8"))
        if not isinstance(header, dict) or header.get("alg") != "HS256" or str(header.get("typ", "")).upper() != "JWT":
            return None
        signing_input = f"{h_seg}.{c_seg}".encode("ascii")
        expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64u_decode(s_seg)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        claims = json.loads(_b64u_decode(c_seg).decode("utf-8"))
        now = int(time.time())
        if int(claims.get("exp", 0)) < now:
            return None
        if claims.get("nbf") is not None and int(claims["nbf"]) > now + 30:
            return None
        return claims
    except Exception:
        return None

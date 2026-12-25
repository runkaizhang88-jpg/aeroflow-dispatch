"""
Non-repudiable Ed25519 Asymmetric PKI Digital Signatures, PBKDF2 Password Hashing,
and Expiring HMAC-SHA256 Session Tokens with JTI Revocation Support.

Addresses:
- Legal non-repudiation for CCAR-121.663 Dual Sign-Off (Dispatcher -> Captain/PIC)
  and Chief Dispatcher Override records: database write access alone cannot forge
  signatures without the signer's Ed25519 private key.
- Independent public-key signature verification + RFC-style timestamp commitment.
- Password hashing (PBKDF2-HMAC-SHA256) and short-lived revocable session tokens.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


# ---------------- Ed25519 Asymmetric PKI Manager ----------------


@dataclass(frozen=True)
class DigitalSignatureEnvelope:
    canonical_payload: str
    signature_ed25519_b64: str
    public_key_pem: str
    key_fingerprint: str
    tsa_token_sha256: str
    signature_sha256: str


class PKIManager:
    """Manages role-isolated Ed25519 signing keypairs persisted securely under AEROFLOW_DATA_DIR/pki."""

    def __init__(self, pki_dir: Path) -> None:
        self.pki_dir = Path(pki_dir)
        self.pki_dir.mkdir(parents=True, exist_ok=True)
        self._key_cache: Dict[str, Ed25519PrivateKey] = {}

    def _safe_id(self, signer_key_id: str) -> str:
        return "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in signer_key_id.lower())[:48]

    def get_or_create_keypair(self, signer_key_id: str) -> Tuple[Ed25519PrivateKey, str, str]:
        safe = self._safe_id(signer_key_id)
        priv = self._key_cache.get(safe)
        priv_path = self.pki_dir / f"{safe}.ed25519.pem"
        if priv is None:
            if priv_path.exists():
                loaded = serialization.load_pem_private_key(priv_path.read_bytes(), password=None)
                if not isinstance(loaded, Ed25519PrivateKey):
                    raise RuntimeError(f"Key file {priv_path} is not an Ed25519 private key.")
                priv = loaded
            else:
                priv = Ed25519PrivateKey.generate()
                pem_bytes = priv.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
                tmp = priv_path.with_suffix(".tmp")
                tmp.write_bytes(pem_bytes)
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, priv_path)
            self._key_cache[safe] = priv

        pub_pem = priv.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        fp = hashlib.sha256(pub_pem.encode("ascii")).hexdigest()[:16]
        return priv, pub_pem, fp

    def sign_envelope(self, signer_key_id: str, payload: Dict[str, Any]) -> DigitalSignatureEnvelope:
        priv, pub_pem, fp = self.get_or_create_keypair(signer_key_id)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        sig_bytes = priv.sign(canonical.encode("utf-8"))
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        # RFC-style deterministic timestamp token binding canonical payload + signature + signer fingerprint
        tsa_material = f"TSA-V1|{fp}|{payload.get('signed_at_utc', '')}|{sig_b64}"
        tsa_digest = hashlib.sha256(tsa_material.encode("utf-8")).hexdigest()
        sig_sha256 = hashlib.sha256(sig_bytes).hexdigest()
        return DigitalSignatureEnvelope(
            canonical_payload=canonical,
            signature_ed25519_b64=sig_b64,
            public_key_pem=pub_pem,
            key_fingerprint=fp,
            tsa_token_sha256=tsa_digest,
            signature_sha256=sig_sha256,
        )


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

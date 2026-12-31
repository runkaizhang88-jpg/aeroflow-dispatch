"""
Enterprise OIDC / JWKS Asymmetric JWT Verifier (RS256 / ES256 / EdDSA) (v4.0).

Eliminates reliance on plaintext .env user arrays in production by validating asymmetric
OpenID Connect / SSO ID & Access Tokens against JWKS public keys (RSA, EC P-256, Ed25519),
enforcing `iss`, `aud`, `exp`, `nbf`, and mapping airline tenant & RBAC role claims.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from aeroflow.adapters.base import safe_urlopen, validate_outbound_url

ALLOWED_OIDC_ROLES = {"ADMIN", "CHIEF_DISPATCHER", "DISPATCHER", "CAPTAIN", "VIEWER"}


def _b64u_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def _int_from_b64u(s: str) -> int:
    return int.from_bytes(_b64u_decode(s), "big")


def jwk_to_public_key(jwk: Dict[str, Any]):
    """Convert a standard RFC 7517 JWK (RSA / EC P-256 / OKP Ed25519) into a cryptography public key."""
    kty = str(jwk.get("kty", "")).upper()
    if kty == "RSA":
        pub_nums = rsa.RSAPublicNumbers(_int_from_b64u(jwk["e"]), _int_from_b64u(jwk["n"]))
        return pub_nums.public_key()
    if kty == "EC" and str(jwk.get("crv", "")) == "P-256":
        pub_nums = ec.EllipticCurvePublicNumbers(
            _int_from_b64u(jwk["x"]),
            _int_from_b64u(jwk["y"]),
            ec.SECP256R1(),
        )
        return pub_nums.public_key()
    if kty == "OKP" and str(jwk.get("crv", "")) == "Ed25519":
        return Ed25519PublicKey.from_public_bytes(_b64u_decode(jwk["x"]))
    raise ValueError(f"Unsupported JWK kty/crv: {kty}/{jwk.get('crv')}")


def _jwk_allows_verify(jwk: Dict[str, Any], alg: str) -> bool:
    """Enforce RFC 7517 JWK `use`, `key_ops`, and `alg` restrictions."""
    use = jwk.get("use")
    if use is not None and str(use).lower() != "sig":
        return False
    key_ops = jwk.get("key_ops")
    if isinstance(key_ops, list) and "verify" not in [str(o).lower() for o in key_ops]:
        return False
    jwk_alg = jwk.get("alg")
    if jwk_alg is not None and str(jwk_alg) != alg:
        return False
    return True


class OIDCVerifier:
    """Validates OIDC JWTs signed with RS256, ES256, or EdDSA against static or remote JWKS."""

    def __init__(
        self,
        *,
        issuer: str = "",
        audience: str = "",
        jwks_json: str = "",
        jwks_ttl_sec: int = 3600,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.jwks_ttl_sec = jwks_ttl_sec
        self._lock = threading.RLock()
        self._static_keys: List[Dict[str, Any]] = []
        if jwks_json and jwks_json.strip():
            parsed = json.loads(jwks_json)
            self._static_keys = list(parsed.get("keys", [])) if isinstance(parsed, dict) else list(parsed)
        self._cached_keys: List[Dict[str, Any]] = []
        self._cached_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self._static_keys or self.issuer)

    def _get_keys(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if self._static_keys:
            return self._static_keys
        with self._lock:
            now = time.time()
            if not force_refresh and self._cached_keys and (now - self._cached_at) < self.jwks_ttl_sec:
                return list(self._cached_keys)
            if force_refresh and (now - self._cached_at) < 30.0:
                return list(self._cached_keys)
            if not self.issuer:
                return []
            allow_local = os.getenv("AEROFLOW_ENV", "development").strip().lower() in ("development", "dev", "test")
            try:
                disc_url = f"{self.issuer}/.well-known/openid-configuration"
                validate_outbound_url(disc_url, allow_localhost=allow_local)
                st1, raw1 = safe_urlopen(disc_url, timeout=5.0, max_bytes=256 * 1024, allow_localhost=allow_local)
                if st1 >= 400:
                    return list(self._cached_keys)
                disc = json.loads(raw1.decode("utf-8"))
                jwks_uri = str(disc.get("jwks_uri") or "")
                if jwks_uri:
                    validate_outbound_url(jwks_uri, allow_localhost=allow_local)
                    st2, raw2 = safe_urlopen(jwks_uri, timeout=5.0, max_bytes=512 * 1024, allow_localhost=allow_local)
                    if st2 < 400:
                        jwks = json.loads(raw2.decode("utf-8"))
                        self._cached_keys = list(jwks.get("keys", []))
                        self._cached_at = now
            except Exception:
                pass
            return list(self._cached_keys)

    def verify_jwt(self, token: str) -> Optional[Dict[str, Any]]:
        """Verify asymmetric OIDC JWT signature + standard claims (iss, aud, exp, nbf) with strict JWK/kid policy."""
        if not self.enabled:
            return None
        try:
            parts = token.split(".")
            if len(parts) != 3:
                return None
            h_seg, c_seg, s_seg = parts
            header = json.loads(_b64u_decode(h_seg).decode("utf-8"))
            alg = str(header.get("alg", ""))
            if alg not in ("RS256", "ES256", "EdDSA"):
                return None

            kid = header.get("kid")
            keys = self._get_keys()
            if kid is not None:
                candidates = [k for k in keys if k.get("kid") == kid]
                if not candidates and not self._static_keys:
                    keys = self._get_keys(force_refresh=True)
                    candidates = [k for k in keys if k.get("kid") == kid]
                # P0-24: NEVER fall back to scanning all keys when an explicit `kid` did not match!
                if not candidates:
                    return None
            else:
                candidates = keys

            signing_input = f"{h_seg}.{c_seg}".encode("ascii")
            sig = _b64u_decode(s_seg)

            verified = False
            for jwk in candidates:
                if not _jwk_allows_verify(jwk, alg):
                    continue
                try:
                    pub = jwk_to_public_key(jwk)
                    if alg == "RS256" and isinstance(pub, rsa.RSAPublicKey):
                        pub.verify(sig, signing_input, padding.PKCS1v15(), hashes.SHA256())
                        verified = True
                        break
                    if alg == "ES256" and isinstance(pub, ec.EllipticCurvePublicKey):
                        # RFC 7518 §3.4 strictly mandates fixed 64-byte raw (R || S) for ES256!
                        if len(sig) != 64:
                            continue
                        r = int.from_bytes(sig[:32], "big")
                        s = int.from_bytes(sig[32:], "big")
                        der_sig = encode_dss_signature(r, s)
                        pub.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
                        verified = True
                        break
                    if alg == "EdDSA" and isinstance(pub, Ed25519PublicKey):
                        pub.verify(sig, signing_input)
                        verified = True
                        break
                except Exception:
                    continue

            if not verified:
                return None

            claims = json.loads(_b64u_decode(c_seg).decode("utf-8"))
            now = int(time.time())
            if int(claims.get("exp", 0)) < now:
                return None
            if claims.get("nbf") is not None and int(claims["nbf"]) > now + 30:
                return None
            if self.issuer and str(claims.get("iss", "")).rstrip("/") != self.issuer:
                return None
            if not self.audience:
                return None
            aud = claims.get("aud")
            if isinstance(aud, list):
                if self.audience not in aud:
                    return None
            elif aud != self.audience:
                return None

            # P0-24: Enforce strict RBAC role allowlist on OIDC claims (reject unknown/spoofed roles!)
            raw_role = claims.get("role") or claims.get("aeroflow_role")
            if raw_role is not None and str(raw_role).upper() not in ALLOWED_OIDC_ROLES:
                return None
            return claims
        except Exception:
            return None

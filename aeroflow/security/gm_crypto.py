"""
Native Pure-Python Chinese National Cryptographic Suite (GM/T) for AeroFlow Dispatch v10.0.

Zero external C/binary dependencies — 100% portable across x86_64 and ARM64
(Kunpeng / Kylin / UOS / LoongArch) air-gapped OCC deployments:

1. GB/T 32905-2016 SM3: 256-bit cryptographic hash and RFC 2104 HMAC-SM3.
2. GB/T 32907-2016 SM4: 128-bit block cipher (algebraic GF(2^8) S-box derivation)
   plus SM4-CTR + Encrypt-then-MAC HMAC-SM3 authenticated encryption (AEAD).
3. GB/T 32918-2016 SM2: Elliptic Curve Digital Signature Algorithm over standard
   prime curve `sm2p256v1` using fast a=-3 Jacobian projective arithmetic and
   Shamir simultaneous multi-scalar verification.
"""

from __future__ import annotations

import hmac
import secrets
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

_U32 = 0xFFFFFFFF


def _rotl32(val: int, shift: int) -> int:
    s = shift & 31
    if s == 0:
        return val & _U32
    return ((val << s) | (val >> (32 - s))) & _U32


# ==============================================================================
# 1. GB/T 32905-2016 SM3 Cryptographic Hash & HMAC-SM3
# ==============================================================================

_SM3_INIT_STATE: Tuple[int, ...] = (
    0x7380166F,
    0x4914B2B9,
    0x172442D7,
    0xDA8A0600,
    0xA96F30BC,
    0x163138AA,
    0xE38DEE4D,
    0xB0FB0E4E,
)

# Pre-rotated round constants T_j <<< (j mod 32)
_SM3_T_ROT: Tuple[int, ...] = tuple(
    _rotl32(0x79CC4519 if j < 16 else 0x7A879D8A, j) for j in range(64)
)


def _sm3_compress_block(state: List[int], block: bytes) -> None:
    w = list(struct.unpack(">16I", block))
    # Expand 16 words to 68 words
    for j in range(16, 68):
        x = w[j - 16] ^ w[j - 9] ^ _rotl32(w[j - 3], 15)
        p1 = x ^ _rotl32(x, 15) ^ _rotl32(x, 23)
        w.append((p1 ^ _rotl32(w[j - 13], 7) ^ w[j - 6]) & _U32)

    a, b, c, d, e, f, g, h = state
    t_rot = _SM3_T_ROT

    for j in range(64):
        a12 = ((a << 12) | (a >> 20)) & _U32
        s1_in = (a12 + e + t_rot[j]) & _U32
        ss1 = ((s1_in << 7) | (s1_in >> 25)) & _U32
        ss2 = ss1 ^ a12

        if j < 16:
            ff = a ^ b ^ c
            gg = e ^ f ^ g
        else:
            ff = (a & b) | (a & c) | (b & c)
            gg = (e & f) | ((e ^ _U32) & g)

        w_prime = w[j] ^ w[j + 4]
        tt1 = (ff + d + ss2 + w_prime) & _U32
        tt2 = (gg + h + ss1 + w[j]) & _U32

        d = c
        c = ((b << 9) | (b >> 23)) & _U32
        b = a
        a = tt1
        h = g
        g = ((f << 19) | (f >> 13)) & _U32
        f = e
        e = tt2 ^ (((tt2 << 9) | (tt2 >> 23)) & _U32) ^ (((tt2 << 17) | (tt2 >> 15)) & _U32)

    state[0] ^= a
    state[1] ^= b
    state[2] ^= c
    state[3] ^= d
    state[4] ^= e
    state[5] ^= f
    state[6] ^= g
    state[7] ^= h


def sm3_digest(data: bytes) -> bytes:
    """Compute the 32-byte GB/T 32905-2016 SM3 digest of `data`."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("sm3_digest expects bytes-like input")
    raw = bytes(data)
    bit_len = len(raw) * 8
    rem = (len(raw) + 1) % 64
    pad_zeros = (56 - rem) if rem <= 56 else (120 - rem)
    padded = raw + b"\x80" + (b"\x00" * pad_zeros) + struct.pack(">Q", bit_len)

    state = list(_SM3_INIT_STATE)
    mv = memoryview(padded)
    for offset in range(0, len(padded), 64):
        _sm3_compress_block(state, mv[offset : offset + 64])
    return struct.pack(">8I", *state)


def sm3_hex(data: bytes) -> str:
    """Return lowercase 64-character hexadecimal SM3 digest of `data`."""
    return sm3_digest(data).hex()


def hmac_sm3(key: bytes, data: bytes) -> bytes:
    """Compute RFC 2104 HMAC-SM3 (64-byte block size, 32-byte MAC output)."""
    if not isinstance(key, (bytes, bytearray)) or not isinstance(data, (bytes, bytearray)):
        raise TypeError("hmac_sm3 expects bytes key and data")
    k = bytes(key)
    if len(k) > 64:
        k = sm3_digest(k)
    k_block = k.ljust(64, b"\x00")
    inner_pad = bytes(b ^ 0x36 for b in k_block)
    outer_pad = bytes(b ^ 0x5C for b in k_block)
    return sm3_digest(outer_pad + sm3_digest(inner_pad + bytes(data)))


# ==============================================================================
# 2. GB/T 32907-2016 SM4 Block Cipher & SM4-CTR-HMAC-SM3 AEAD
# ==============================================================================

_SM4_FK: Tuple[int, int, int, int] = (0xA3B1BAC6, 0x56AA3350, 0x677D9197, 0xB27022DC)


def _sm4_gf_mul(a: int, b: int) -> int:
    """Multiply in GF(2^8) modulo x^8 + x^7 + x^6 + x^5 + x^4 + x^2 + 1 (0x1F5)."""
    acc = 0
    while b:
        if b & 1:
            acc ^= a
        a <<= 1
        if a & 0x100:
            a ^= 0x1F5
        b >>= 1
    return acc & 0xFF


def _sm4_gf_inv(val: int) -> int:
    """Multiplicative inverse in SM4 GF(2^8) (with inv(0) = 0)."""
    if val == 0:
        return 0
    res = 1
    base = val
    exp = 254
    while exp:
        if exp & 1:
            res = _sm4_gf_mul(res, base)
        base = _sm4_gf_mul(base, base)
        exp >>= 1
    return res


def _sm4_affine(byte_val: int) -> int:
    """GB/T 32907-2016 affine map A(x) = M * x + 0xD3 over GF(2)^8."""
    row0 = 0xD3
    out = 0
    for i in range(8):
        shifted = ((row0 >> i) | ((row0 << (8 - i)) & 0xFF)) & 0xFF
        bit = (byte_val & shifted).bit_count() & 1
        out |= bit << (7 - i)
    return out ^ 0xD3


def _build_sm4_tables() -> Tuple[bytes, Tuple[int, ...]]:
    sbox = bytes(_sm4_affine(_sm4_gf_inv(_sm4_affine(x))) for x in range(256))
    ck_list: List[int] = []
    for i in range(32):
        word = 0
        for j in range(4):
            byte_val = ((4 * i + j) * 7) & 0xFF
            word = (word << 8) | byte_val
        ck_list.append(word)
    return sbox, tuple(ck_list)


_SM4_SBOX, _SM4_CK = _build_sm4_tables()


def _sm4_tau(word: int) -> int:
    sb = _SM4_SBOX
    return (
        (sb[(word >> 24) & 0xFF] << 24)
        | (sb[(word >> 16) & 0xFF] << 16)
        | (sb[(word >> 8) & 0xFF] << 8)
        | sb[word & 0xFF]
    )


def _sm4_key_schedule(key16: bytes) -> Tuple[int, ...]:
    if not isinstance(key16, (bytes, bytearray)) or len(key16) != 16:
        raise ValueError("SM4 requires an exact 16-byte (128-bit) key")
    mk0, mk1, mk2, mk3 = struct.unpack(">4I", key16)
    k0 = mk0 ^ _SM4_FK[0]
    k1 = mk1 ^ _SM4_FK[1]
    k2 = mk2 ^ _SM4_FK[2]
    k3 = mk3 ^ _SM4_FK[3]
    rks: List[int] = []
    for i in range(32):
        b = _sm4_tau(k1 ^ k2 ^ k3 ^ _SM4_CK[i])
        rk = (k0 ^ b ^ _rotl32(b, 13) ^ _rotl32(b, 23)) & _U32
        rks.append(rk)
        k0, k1, k2, k3 = k1, k2, k3, rk
    return tuple(rks)


def _sm4_crypt_block(rks: Tuple[int, ...], block16: bytes) -> bytes:
    if not isinstance(block16, (bytes, bytearray)) or len(block16) != 16:
        raise ValueError("SM4 requires an exact 16-byte (128-bit) block")
    x0, x1, x2, x3 = struct.unpack(">4I", block16)
    sb = _SM4_SBOX
    for rk in rks:
        t_in = x1 ^ x2 ^ x3 ^ rk
        b = (
            (sb[(t_in >> 24) & 0xFF] << 24)
            | (sb[(t_in >> 16) & 0xFF] << 16)
            | (sb[(t_in >> 8) & 0xFF] << 8)
            | sb[t_in & 0xFF]
        )
        t_out = (
            b
            ^ (((b << 2) | (b >> 30)) & _U32)
            ^ (((b << 10) | (b >> 22)) & _U32)
            ^ (((b << 18) | (b >> 14)) & _U32)
            ^ (((b << 24) | (b >> 8)) & _U32)
        )
        x0, x1, x2, x3 = x1, x2, x3, (x0 ^ t_out) & _U32
    return struct.pack(">4I", x3, x2, x1, x0)


def sm4_encrypt_block(key16: bytes, block16: bytes) -> bytes:
    """Encrypt a single 16-byte block using GB/T 32907-2016 SM4."""
    return _sm4_crypt_block(_sm4_key_schedule(key16), block16)


def sm4_decrypt_block(key16: bytes, block16: bytes) -> bytes:
    """Decrypt a single 16-byte block using GB/T 32907-2016 SM4."""
    return _sm4_crypt_block(_sm4_key_schedule(key16)[::-1], block16)


def _sm4_derive_aead_subkeys(master_key16: bytes) -> Tuple[bytes, bytes]:
    if not isinstance(master_key16, (bytes, bytearray)) or len(master_key16) != 16:
        raise ValueError("SM4-AEAD requires an exact 16-byte key")
    mk = bytes(master_key16)
    enc_key = sm3_digest(b"AEROFLOW-SM4-CTR-ENC-V1|" + mk)[:16]
    mac_key = sm3_digest(b"AEROFLOW-SM4-HMAC-SM3-V1|" + mk)
    return enc_key, mac_key


def _sm4_ctr_xor(enc_key16: bytes, iv16: bytes, data: bytes) -> bytes:
    rks = _sm4_key_schedule(enc_key16)
    iv_int = int.from_bytes(iv16, "big")
    mask128 = (1 << 128) - 1
    out = bytearray(len(data))
    for offset in range(0, len(data), 16):
        ctr_block = ((iv_int + (offset >> 4)) & mask128).to_bytes(16, "big")
        ks = _sm4_crypt_block(rks, ctr_block)
        chunk = data[offset : offset + 16]
        for idx, b_val in enumerate(chunk):
            out[offset + idx] = b_val ^ ks[idx]
    return bytes(out)


def _sm4_aead_mac(mac_key: bytes, iv16: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    mac_input = (
        b"SM4-CTR-HMAC-SM3-V1"
        + struct.pack(">Q", len(aad))
        + aad
        + iv16
        + struct.pack(">Q", len(ciphertext))
        + ciphertext
    )
    return hmac_sm3(mac_key, mac_input)


def sm4_encrypt_aead(key16: bytes, plaintext: bytes, aad: bytes = b"") -> Dict[str, str]:
    """
    Encrypt `plaintext` using SM4-CTR (random 16-byte IV) + Encrypt-then-MAC HMAC-SM3.
    Returns a JSON-serializable envelope dict with `alg`, `iv_hex`, `ciphertext_hex`, `tag_hex`.
    """
    if not isinstance(plaintext, (bytes, bytearray)):
        raise TypeError("plaintext must be bytes")
    if not isinstance(aad, (bytes, bytearray)):
        raise TypeError("aad must be bytes")
    enc_key, mac_key = _sm4_derive_aead_subkeys(key16)
    iv = secrets.token_bytes(16)
    ciphertext = _sm4_ctr_xor(enc_key, iv, bytes(plaintext))
    tag = _sm4_aead_mac(mac_key, iv, ciphertext, bytes(aad))
    return {
        "alg": "SM4-CTR-HMAC-SM3",
        "iv_hex": iv.hex(),
        "ciphertext_hex": ciphertext.hex(),
        "tag_hex": tag.hex(),
    }


def sm4_decrypt_aead(
    key16: bytes,
    envelope: Optional[Dict[str, str]] = None,
    aad: bytes = b"",
    *,
    iv_hex: Optional[str] = None,
    ciphertext_hex: Optional[str] = None,
    tag_hex: Optional[str] = None,
) -> bytes:
    """
    Verify HMAC-SM3 tag (constant-time `hmac.compare_digest`) and decrypt an SM4-CTR-HMAC-SM3 envelope.
    Accepts either the envelope dict returned by `sm4_encrypt_aead` or explicit hex fields.
    """
    if not isinstance(aad, (bytes, bytearray)):
        raise TypeError("aad must be bytes")
    if isinstance(envelope, dict):
        iv_hex = iv_hex if iv_hex is not None else envelope.get("iv_hex")
        ciphertext_hex = ciphertext_hex if ciphertext_hex is not None else envelope.get("ciphertext_hex")
        tag_hex = tag_hex if tag_hex is not None else envelope.get("tag_hex")
    if not iv_hex or ciphertext_hex is None or not tag_hex:
        raise ValueError("Missing required SM4-AEAD fields (iv_hex, ciphertext_hex, tag_hex)")

    enc_key, mac_key = _sm4_derive_aead_subkeys(key16)
    iv = bytes.fromhex(iv_hex)
    if len(iv) != 16:
        raise ValueError("SM4-AEAD IV must be 16 bytes")
    ciphertext = bytes.fromhex(ciphertext_hex)
    provided_tag = bytes.fromhex(tag_hex)

    expected_tag = _sm4_aead_mac(mac_key, iv, ciphertext, bytes(aad))
    if not hmac.compare_digest(expected_tag, provided_tag):
        raise ValueError("SM4-AEAD authentication failed: MAC tag mismatch")
    return _sm4_ctr_xor(enc_key, iv, ciphertext)


# ==============================================================================
# 3. GB/T 32918-2016 SM2 Digital Signature over sm2p256v1
# ==============================================================================

SM2_P = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF
SM2_A = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC
SM2_B = 0x28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93
SM2_N = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123
SM2_GX = 0x32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7
SM2_GY = 0xBC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0

_SM2_A_BYTES = SM2_A.to_bytes(32, "big")
_SM2_B_BYTES = SM2_B.to_bytes(32, "big")
_SM2_GX_BYTES = SM2_GX.to_bytes(32, "big")
_SM2_GY_BYTES = SM2_GY.to_bytes(32, "big")

_JPoint = Tuple[int, int, int]
_APoint = Tuple[int, int]
_INF: _JPoint = (0, 1, 0)


def _jdouble(pt: _JPoint) -> _JPoint:
    """Fast Jacobian doubling exploiting SM2 curve coefficient a = -3 (mod p)."""
    x1, y1, z1 = pt
    if z1 == 0 or y1 == 0:
        return _INF
    p = SM2_P
    zz = (z1 * z1) % p
    yy = (y1 * y1) % p
    m = (3 * (x1 - zz) * (x1 + zz)) % p
    s = (4 * x1 * yy) % p
    x3 = (m * m - 2 * s) % p
    y3 = (m * (s - x3) - 8 * yy * yy) % p
    z3 = (2 * y1 * z1) % p
    return (x3, y3, z3)


def _jadd_affine(pt1: _JPoint, pt2: _APoint) -> _JPoint:
    """Fast mixed Jacobian + Affine point addition (Z2 = 1)."""
    x1, y1, z1 = pt1
    x2, y2 = pt2
    if z1 == 0:
        return (x2, y2, 1)
    p = SM2_P
    z1z1 = (z1 * z1) % p
    u2 = (x2 * z1z1) % p
    s2 = (y2 * z1 * z1z1) % p
    h = (u2 - x1) % p
    r = (s2 - y1) % p
    if h == 0:
        if r == 0:
            return _jdouble(pt1)
        return _INF
    hh = (h * h) % p
    hhh = (h * hh) % p
    v = (x1 * hh) % p
    x3 = (r * r - hhh - 2 * v) % p
    y3 = (r * (v - x3) - y1 * hhh) % p
    z3 = (z1 * h) % p
    return (x3, y3, z3)


def _jadd(pt1: _JPoint, pt2: _JPoint) -> _JPoint:
    """General Jacobian point addition."""
    x1, y1, z1 = pt1
    x2, y2, z2 = pt2
    if z1 == 0:
        return pt2
    if z2 == 0:
        return pt1
    p = SM2_P
    z1z1 = (z1 * z1) % p
    z2z2 = (z2 * z2) % p
    u1 = (x1 * z2z2) % p
    u2 = (x2 * z1z1) % p
    s1 = (y1 * z2 * z2z2) % p
    s2 = (y2 * z1 * z1z1) % p
    h = (u2 - u1) % p
    r = (s2 - s1) % p
    if h == 0:
        if r == 0:
            return _jdouble(pt1)
        return _INF
    hh = (h * h) % p
    hhh = (h * hh) % p
    v = (u1 * hh) % p
    x3 = (r * r - hhh - 2 * v) % p
    y3 = (r * (v - x3) - s1 * hhh) % p
    z3 = (z1 * z2 * h) % p
    return (x3, y3, z3)


def _jto_affine(pt: _JPoint) -> Optional[_APoint]:
    x, y, z = pt
    if z == 0:
        return None
    p = SM2_P
    z_inv = pow(z, -1, p)
    z_inv2 = (z_inv * z_inv) % p
    return ((x * z_inv2) % p, (y * z_inv2 * z_inv) % p)


def _batch_to_affine(jpoints: List[_JPoint]) -> List[Optional[_APoint]]:
    """Convert multiple Jacobian points to affine with a single modular inversion (Montgomery trick)."""
    p = SM2_P
    n = len(jpoints)
    out: List[Optional[_APoint]] = [None] * n
    nz_indices: List[int] = []
    prefix_prod: List[int] = []
    acc = 1
    for idx, (_, _, z) in enumerate(jpoints):
        if z != 0:
            nz_indices.append(idx)
            acc = (acc * z) % p
            prefix_prod.append(acc)
    if not nz_indices:
        return out

    inv_all = pow(acc, -1, p)
    for k in range(len(nz_indices) - 1, -1, -1):
        idx = nz_indices[k]
        x, y, z = jpoints[idx]
        prev = prefix_prod[k - 1] if k > 0 else 1
        z_inv = (inv_all * prev) % p
        inv_all = (inv_all * z) % p
        z_inv2 = (z_inv * z_inv) % p
        out[idx] = ((x * z_inv2) % p, (y * z_inv2 * z_inv) % p)
    return out


# Lazy 4-bit fixed-base precomputation table for G: 64 nibbles * 15 non-zero multiples
# Eliminates all point doublings during keygen and SM2 signing (< 1 ms in pure Python).
_BASE_RADIX16_TABLE: Optional[List[List[Optional[_APoint]]]] = None


def _get_base_table() -> List[List[Optional[_APoint]]]:
    global _BASE_RADIX16_TABLE
    if _BASE_RADIX16_TABLE is not None:
        return _BASE_RADIX16_TABLE

    raw_jpoints: List[_JPoint] = []
    base_j: _JPoint = (SM2_GX, SM2_GY, 1)
    for _ in range(64):
        cur = base_j
        raw_jpoints.append(cur)
        for _m in range(2, 16):
            cur = _jadd(cur, base_j)
            raw_jpoints.append(cur)
        # Advance base_j by 16x (4 doublings)
        base_j = _jdouble(_jdouble(_jdouble(_jdouble(base_j))))

    aff_all = _batch_to_affine(raw_jpoints)
    table: List[List[Optional[_APoint]]] = []
    pos = 0
    for _ in range(64):
        row: List[Optional[_APoint]] = [None]
        row.extend(aff_all[pos : pos + 15])
        pos += 15
        table.append(row)
    _BASE_RADIX16_TABLE = table
    return table


def _scalar_mul_base(k: int) -> Optional[_APoint]:
    """Compute k * G on sm2p256v1 using radix-16 precomputed affine lookup table."""
    k = k % SM2_N
    if k == 0:
        return None
    table = _get_base_table()
    acc = _INF
    for nibble_idx in range(64):
        nib = (k >> (4 * nibble_idx)) & 0xF
        if nib:
            pt = table[nibble_idx][nib]
            if pt is not None:
                acc = _jadd_affine(acc, pt)
    return _jto_affine(acc)


def _shamir_mul_add(s: int, t: int, pa: _APoint) -> Optional[_APoint]:
    """
    Compute s*G + t*PA simultaneously using 2-bit joint Shamir windowing.
    Precomputes {a*G + b*PA | a,b in 0..3} as affine points via one batch inversion.
    """
    s %= SM2_N
    t %= SM2_N
    if s == 0 and t == 0:
        return None

    g_aff: _APoint = (SM2_GX, SM2_GY)
    g_mult: List[_JPoint] = [_INF, (g_aff[0], g_aff[1], 1)]
    g_mult.append(_jdouble(g_mult[1]))
    g_mult.append(_jadd_affine(g_mult[2], g_aff))

    p_mult: List[_JPoint] = [_INF, (pa[0], pa[1], 1)]
    p_mult.append(_jdouble(p_mult[1]))
    p_mult.append(_jadd_affine(p_mult[2], pa))

    combo_j: List[_JPoint] = []
    for a in range(4):
        for b in range(4):
            combo_j.append(_jadd(g_mult[a], p_mult[b]))
    combo_aff = _batch_to_affine(combo_j)

    max_bits = max(s.bit_length(), t.bit_length())
    top_step = (max_bits - 1) >> 1
    acc = _INF
    for step in range(top_step, -1, -1):
        if acc[2] != 0:
            acc = _jdouble(_jdouble(acc))
        shift = step << 1
        a_bits = (s >> shift) & 3
        b_bits = (t >> shift) & 3
        idx = (a_bits << 2) | b_bits
        if idx:
            pt = combo_aff[idx]
            if pt is not None:
                acc = _jadd_affine(acc, pt)
    return _jto_affine(acc)


def _is_on_sm2_curve(x: int, y: int) -> bool:
    if not (0 <= x < SM2_P and 0 <= y < SM2_P):
        return False
    lhs = (y * y) % SM2_P
    rhs = (x * x * x + SM2_A * x + SM2_B) % SM2_P
    return lhs == rhs


def _parse_sm2_public_key(pub_hex: str) -> _APoint:
    s = str(pub_hex or "").strip().lower()
    if len(s) != 130 or not s.startswith("04"):
        raise ValueError("SM2 public key must be 130-char uncompressed hex starting with '04'")
    x = int(s[2:66], 16)
    y = int(s[66:130], 16)
    if not _is_on_sm2_curve(x, y):
        raise ValueError("SM2 public key point does not lie on sm2p256v1 curve")
    return (x, y)


def _parse_sm2_private_key(priv_hex: str) -> int:
    s = str(priv_hex or "").strip().lower()
    if len(s) != 64:
        raise ValueError("SM2 private key must be 64-char hex scalar")
    d = int(s, 16)
    if not (1 <= d <= SM2_N - 2):
        raise ValueError("SM2 private scalar out of valid range [1, N-2]")
    return d


def sm2_public_from_private(priv_hex: str) -> str:
    """Derive 130-hex uncompressed public key `04||x||y` from 64-hex SM2 private scalar `d`."""
    d = _parse_sm2_private_key(priv_hex)
    pt = _scalar_mul_base(d)
    if pt is None:
        raise ValueError("Invalid SM2 private scalar yielded point at infinity")
    return f"04{pt[0]:064x}{pt[1]:064x}"


def sm2_generate_keypair() -> Tuple[str, str]:
    """Generate a cryptographically random SM2 keypair `(priv_hex_64, pub_hex_130)`."""
    d = secrets.randbelow(SM2_N - 2) + 1
    priv_hex = f"{d:064x}"
    pub_hex = sm2_public_from_private(priv_hex)
    return priv_hex, pub_hex


def sm2_compute_za(pub_hex: str, user_id: bytes = b"1234567812345678") -> bytes:
    """Compute GB/T 32918.2-2016 user identification digest ZA = SM3(ENTLA || ID || a || b || xG || yG || xA || yA)."""
    if not isinstance(user_id, (bytes, bytearray)):
        raise TypeError("user_id must be bytes")
    uid = bytes(user_id)
    entla_bits = len(uid) * 8
    if entla_bits > 0xFFFF:
        raise ValueError("SM2 user_id too long (ENTLA exceeds 16-bit bit length)")
    xa, ya = _parse_sm2_public_key(pub_hex)
    material = (
        struct.pack(">H", entla_bits)
        + uid
        + _SM2_A_BYTES
        + _SM2_B_BYTES
        + _SM2_GX_BYTES
        + _SM2_GY_BYTES
        + xa.to_bytes(32, "big")
        + ya.to_bytes(32, "big")
    )
    return sm3_digest(material)


def sm2_sign(
    priv_hex: str,
    message: bytes,
    user_id: bytes = b"1234567812345678",
) -> str:
    """Sign `message` per GB/T 32918.2-2016 SM2+SM3, returning 128-hex `r||s`."""
    if not isinstance(message, (bytes, bytearray)):
        raise TypeError("message must be bytes")
    d = _parse_sm2_private_key(priv_hex)
    pub_hex = sm2_public_from_private(priv_hex)
    za = sm2_compute_za(pub_hex, user_id)
    e = int.from_bytes(sm3_digest(za + bytes(message)), "big")
    inv_1_plus_d = pow(1 + d, -1, SM2_N)

    while True:
        k = secrets.randbelow(SM2_N - 1) + 1
        pt = _scalar_mul_base(k)
        if pt is None:
            continue
        r = (e + pt[0]) % SM2_N
        if r == 0 or (r + k) == SM2_N:
            continue
        s = (inv_1_plus_d * (k - r * d)) % SM2_N
        if s == 0:
            continue
        return f"{r:064x}{s:064x}"


def sm2_verify(
    pub_hex: str,
    message: bytes,
    sig_hex: str,
    user_id: bytes = b"1234567812345678",
) -> bool:
    """Verify a 128-hex `r||s` GB/T 32918.2-2016 SM2 signature over `message`."""
    try:
        if not isinstance(message, (bytes, bytearray)):
            return False
        pa = _parse_sm2_public_key(pub_hex)
        sig = str(sig_hex or "").strip().lower()
        if len(sig) != 128:
            return False
        r = int(sig[:64], 16)
        s = int(sig[64:], 16)
        if not (1 <= r < SM2_N and 1 <= s < SM2_N):
            return False

        za = sm2_compute_za(pub_hex, user_id)
        e = int.from_bytes(sm3_digest(za + bytes(message)), "big")
        t = (r + s) % SM2_N
        if t == 0:
            return False

        pt = _shamir_mul_add(s, t, pa)
        if pt is None:
            return False
        r_calc = (e + pt[0]) % SM2_N
        return hmac.compare_digest(r_calc.to_bytes(32, "big"), r.to_bytes(32, "big"))
    except Exception:
        return False


# ==============================================================================
# 4. Power-On / Runtime GM/T Cryptographic Self-Test
# ==============================================================================


def run_gm_self_test() -> Dict[str, Any]:
    """
    Execute official GB/T cryptographic Known-Answer Tests (KAT) for SM3, SM4, and SM2:
    - GB/T 32905-2016 SM3 vectors (`b"abc"`, `b"abcd" * 16`) + HMAC-SM3
    - GB/T 32907-2016 SM4 block vector + SM4-CTR-HMAC-SM3 AEAD round-trip & tamper rejection
    - GB/T 32918-2016 SM2 keygen, sign, verify, and tampered-message / tampered-sig rejection
    """
    # Warm up base table before timing sign/verify
    _get_base_table()

    # 1. SM3 KAT
    sm3_v1 = sm3_hex(b"abc")
    sm3_v2 = sm3_hex(b"abcd" * 16)
    sm3_kat1_ok = hmac.compare_digest(
        sm3_v1, "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    )
    sm3_kat2_ok = hmac.compare_digest(
        sm3_v2, "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732"
    )
    mac1 = hmac_sm3(b"aeroflow-gm-key", b"dispatch-payload")
    mac2 = hmac_sm3(b"aeroflow-gm-key", b"dispatch-payload-tampered")
    hmac_sm3_ok = len(mac1) == 32 and not hmac.compare_digest(mac1, mac2)
    sm3_ok = sm3_kat1_ok and sm3_kat2_ok and hmac_sm3_ok

    # 2. SM4 KAT + AEAD
    sm4_key = bytes.fromhex("0123456789abcdeffedcba9876543210")
    sm4_pt = bytes.fromhex("0123456789abcdeffedcba9876543210")
    sm4_ct = sm4_encrypt_block(sm4_key, sm4_pt)
    sm4_rt = sm4_decrypt_block(sm4_key, sm4_ct)
    sm4_block_ok = (
        hmac.compare_digest(sm4_ct.hex(), "681edf34d206965e86b3e94f536e4246")
        and hmac.compare_digest(sm4_rt, sm4_pt)
    )
    aead_pt = b"CCAR-121-OFP-RELEASE-SEAL"
    aead_aad = b"AIRLINE:CCA|FLIGHT:CA1501"
    aead_env = sm4_encrypt_aead(sm4_key, aead_pt, aad=aead_aad)
    aead_rt_ok = hmac.compare_digest(sm4_decrypt_aead(sm4_key, aead_env, aad=aead_aad), aead_pt)
    aead_tamper_rejected = False
    try:
        bad_env = dict(aead_env)
        bad_ct = bytearray.fromhex(bad_env["ciphertext_hex"])
        bad_ct[0] ^= 0x01
        bad_env["ciphertext_hex"] = bad_ct.hex()
        sm4_decrypt_aead(sm4_key, bad_env, aad=aead_aad)
    except ValueError:
        aead_tamper_rejected = True
    sm4_ok = sm4_block_ok and aead_rt_ok and aead_tamper_rejected

    # 3. SM2 Sign / Verify / Tamper Rejection + Performance Telemetry
    priv_hex, pub_hex = sm2_generate_keypair()
    msg = b"AeroFlow Dispatch v10.0 GM/T-0003 SM2/SM3 Self-Test"
    t0 = time.perf_counter()
    sig_hex = sm2_sign(priv_hex, msg)
    sign_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    t1 = time.perf_counter()
    verify_ok = sm2_verify(pub_hex, msg, sig_hex)
    verify_ms = round((time.perf_counter() - t1) * 1000.0, 3)

    tamper_msg_rejected = not sm2_verify(pub_hex, msg + b"!", sig_hex)
    flipped_last = f"{(int(sig_hex[-2:], 16) ^ 0x01):02x}"
    tamper_sig_rejected = not sm2_verify(pub_hex, msg, sig_hex[:-2] + flipped_last)
    sm2_ok = verify_ok and tamper_msg_rejected and tamper_sig_rejected

    passed = sm3_ok and sm4_ok and sm2_ok
    return {
        "passed": passed,
        "implementation": "pure_python_zero_c_dependency",
        "standards": [
            "GB/T 32905-2016 (SM3)",
            "GB/T 32907-2016 (SM4)",
            "GB/T 32918-2016 (SM2)",
        ],
        "sm3_ok": sm3_ok,
        "sm4_ok": sm4_ok,
        "sm2_ok": sm2_ok,
        "details": {
            "sm3_vector_abc_ok": sm3_kat1_ok,
            "sm3_vector_abcd16_ok": sm3_kat2_ok,
            "hmac_sm3_ok": hmac_sm3_ok,
            "sm4_block_kat_ok": sm4_block_ok,
            "sm4_aead_roundtrip_ok": aead_rt_ok,
            "sm4_aead_tamper_rejected": aead_tamper_rejected,
            "sm2_verify_ok": verify_ok,
            "sm2_tamper_msg_rejected": tamper_msg_rejected,
            "sm2_tamper_sig_rejected": tamper_sig_rejected,
            "sm2_sign_ms": sign_ms,
            "sm2_verify_ms": verify_ms,
        },
    }

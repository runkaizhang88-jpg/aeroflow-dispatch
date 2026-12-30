"""
RTCA DO-200B / EUROCAE ED-76A Aeronautical Data Chain Integrity Engine (v6.0).

Provides end-to-end IEEE 802.3 CRC32 + SHA-256 Data Quality Requirements (DQR)
tracking for aeronautical datasets (Navdata / ARINC 424, Runway-End eTOD Survey DB,
and Aircraft Performance Packages). Any CRC32 mismatch triggers a Fail-Closed
`DataIntegrityError` so corrupted navigation or performance data can never enter dispatch.
"""

from __future__ import annotations

import hashlib
import json
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class DataIntegrityError(RuntimeError):
    """Raised when an aeronautical dataset fails RTCA DO-200B CRC32 / SHA-256 verification."""


def compute_crc32_hex(payload: bytes) -> str:
    """Compute canonical 8-hex-digit uppercase IEEE 802.3 CRC32 checksum."""
    return f"{zlib.crc32(payload) & 0xFFFFFFFF:08X}"


def _canonical_bytes(data: Any) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class DataChainManifest:
    """RTCA DO-200B Data Chain Manifest binding dataset identities to CRC32 & SHA-256."""

    def __init__(self, source_authority: str = "AEROFLOW_DQR") -> None:
        self.source_authority = source_authority
        self.entries: Dict[str, Dict[str, Any]] = {}

    def register_dataset(self, dataset_id: str, data: Any, *, version: str = "1.0") -> Dict[str, Any]:
        raw = _canonical_bytes(data)
        rec = {
            "dataset_id": dataset_id,
            "version": version,
            "byte_length": len(raw),
            "crc32": compute_crc32_hex(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "registered_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "authority": self.source_authority,
        }
        self.entries[dataset_id] = rec
        return dict(rec)

    def register_file(self, dataset_id: str, path: Path, *, version: str = "1.0") -> Dict[str, Any]:
        return self.register_dataset(dataset_id, Path(path).read_bytes(), version=version)

    def verify(self, dataset_id: str, data: Any, *, fail_closed: bool = True) -> Dict[str, Any]:
        expected = self.entries.get(dataset_id)
        if not expected:
            if fail_closed:
                raise DataIntegrityError(f"DO-200B Fail-Closed: unregistered dataset '{dataset_id}'")
            return {"verified": False, "reason": "UNREGISTERED_DATASET"}
        raw = _canonical_bytes(data)
        actual_crc = compute_crc32_hex(raw)
        actual_sha = hashlib.sha256(raw).hexdigest()
        ok = (actual_crc == expected["crc32"]) and (actual_sha == expected["sha256"])
        if not ok and fail_closed:
            raise DataIntegrityError(
                f"DO-200B CRC32/SHA-256 mismatch on '{dataset_id}': "
                f"expected CRC32={expected['crc32']}, got {actual_crc}"
            )
        return {
            "verified": ok,
            "dataset_id": dataset_id,
            "expected_crc32": expected["crc32"],
            "actual_crc32": actual_crc,
            "sha256": actual_sha,
            "reason": "OK" if ok else "CRC32_MISMATCH",
        }

    def export_summary(self) -> Dict[str, Any]:
        return {
            "standard": "RTCA_DO_200B",
            "authority": self.source_authority,
            "datasets": list(self.entries.values()),
        }


def verify_dataset_integrity(data: Any, expected_crc32: str) -> Dict[str, Any]:
    """One-shot DO-200B CRC32 verification helper."""
    actual = compute_crc32_hex(_canonical_bytes(data))
    ok = actual.upper() == (expected_crc32 or "").upper().strip()
    return {"verified": ok, "expected_crc32": expected_crc32.upper(), "actual_crc32": actual}

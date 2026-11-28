"""KR3 record ciphertext: encoding, structural validation, sealing and opening.

Normative source: RESOLVED_ARCHITECTURE.md §5 (KR3 supersedes correction §3's KR2), with the parsing order
and failure rules of correction ENCRYPTION_ARCHITECTURE.md §3 and §7:

======  =====  =============  =============================================================
offset  bytes  field          rule
======  =====  =============  =============================================================
0       1      format         ``0x03`` (KR3); anything else is refused (``UnsupportedFormat``)
1       1      suite          ``0x02`` (AES-256-GCM-SIV); anything else is refused
2       4      dek_version    u32 big-endian, >= 1
6       16     epoch          the process key epoch the record key was derived with
22      12     nonce          random, fresh for every encryption
34      n      ciphertext     n = plaintext length
34+n    16     tag            full
======  =====  =============  =============================================================

Overhead 50 bytes; an empty plaintext gives exactly 50 bytes; a 32-byte receipt digest gives exactly 82.
AAD = ``header[0:6] || u16 purpose || context`` (unchanged from KR2; the epoch is bound through the key).

Parsing order, each step cheap and before any work proportional to the input:
1. length >= 50 + the purpose's minimum plaintext; 2. length <= 50 + the purpose's maximum;
3. format and suite; 4. dek_version >= 1 (whether that version is *readable for the account* is decided by
the key authority, which is not implemented here: the caller supplies the key); 5. authenticate and decrypt;
6. strict plaintext decoding. Nothing is returned on failure.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from .encoding import u32
from .errors import IntegrityFailure, UnsupportedFormat
from .keys import EPOCH_BYTES, RecordKey, check_dek_version, check_record_key, derive_record_key
from .primitives import NONCE_BYTES, SUITE_AES_256_GCM_SIV, TAG_BYTES, aead_open, aead_seal_with_nonce, \
    fresh_random
from .purposes import decode_plaintext, encode_plaintext, purpose, record_aad

FORMAT_KR3 = 0x03
HEADER_BYTES = 1 + 1 + 4 + EPOCH_BYTES + NONCE_BYTES   # 34
OVERHEAD_BYTES = HEADER_BYTES + TAG_BYTES               # 50


@dataclass(frozen=True)
class Kr3Header:
    dek_version: int
    epoch: bytes
    nonce: bytes


def _header6(dek_version: int) -> bytes:
    # The strict check, not the generic u32: a KR3 header never carries version 0 (CF-ENCODE-01).
    return bytes((FORMAT_KR3, SUITE_AES_256_GCM_SIV)) + u32(check_dek_version(dek_version))


def parse_kr3(blob: bytes, purpose_code: int) -> Kr3Header:
    """Structural validation only (steps 1-4); no key is needed and nothing is decrypted."""
    p = purpose(purpose_code)
    if not isinstance(blob, (bytes, bytearray)):
        raise IntegrityFailure("type")
    if len(blob) < OVERHEAD_BYTES + p.min_plaintext_bytes:
        raise IntegrityFailure("length_short")
    if len(blob) > OVERHEAD_BYTES + p.max_plaintext_bytes:
        raise IntegrityFailure("length_long")
    if blob[0] != FORMAT_KR3:
        raise UnsupportedFormat("format")
    if blob[1] != SUITE_AES_256_GCM_SIV:
        raise UnsupportedFormat("suite")
    dek_version = int.from_bytes(blob[2:6], "big")
    if dek_version < 1:
        raise IntegrityFailure("dek_version")
    return Kr3Header(dek_version, bytes(blob[6:22]), bytes(blob[22:34]))


def _seal(key: RecordKey, purpose_code: int, context: dict[str, Any], value: Any, nonce: bytes) -> bytes:
    check_record_key(key)
    p = purpose(purpose_code)
    header6 = _header6(key.dek_version)
    aad = record_aad(header6, p, context)            # validates the context first
    raw = encode_plaintext(p, context, value)
    sealed = aead_seal_with_nonce(key.material, nonce, raw, aad)
    return header6 + key.epoch + nonce + sealed


def seal_record(key: RecordKey, purpose_code: int, context: dict[str, Any], value: Any) -> bytes:
    """Encrypt one record value under a fresh random nonce. The nonce is never caller-supplied.

    The key's DEK version and epoch become the header. Counting this encryption against the epoch key's cap
    is the job of the (unimplemented) usage-budget authority that hands out ``RecordKey`` objects.
    """
    check_record_key(key)
    return _seal(key, purpose_code, context, value, fresh_random(NONCE_BYTES))


def _seal_record_for_vectors(key: RecordKey, purpose_code: int, context: dict[str, Any], value: Any, *,
                             synthetic_nonce: bytes) -> bytes:
    """Test-vector reproduction only: the same construction with a fixed synthetic nonce."""
    return _seal(key, purpose_code, context, value, synthetic_nonce)


def open_record(blob: bytes, key: RecordKey, purpose_code: int, context: dict[str, Any]) -> Any:
    """Validate, authenticate, decrypt and strictly decode. Raises on any failure; returns only on success."""
    header = parse_kr3(blob, purpose_code)
    check_record_key(key)
    if key.dek_version != header.dek_version or key.epoch != header.epoch:
        raise IntegrityFailure("key_mismatch")
    p = purpose(purpose_code)
    aad = record_aad(bytes(blob[0:6]), p, context)
    raw = aead_open(key.material, header.nonce, bytes(blob[HEADER_BYTES:]), aad)
    return decode_plaintext(p, context, raw)


def open_record_with_dek(blob: bytes, dek: bytes, deployment_id: uuid.UUID | bytes,
                         account_id: uuid.UUID | bytes, purpose_code: int, context: dict[str, Any]) -> Any:
    """Open historical ciphertext: derive the record key from the header's DEK version and epoch.

    ``dek`` must be the caller's unwrapped DEK for exactly ``parse_kr3(blob).dek_version``; resolving it is
    the key authority's job. A wrong DEK, account or deployment fails authentication.
    """
    header = parse_kr3(blob, purpose_code)
    key = derive_record_key(dek, deployment_id, account_id, header.dek_version, header.epoch)
    return open_record(blob, key, purpose_code, context)

"""KF2 file envelope: header encoding, pre-allocation structural checks, sealing and whole-buffer opening.

Normative source: correction FILE_STORE_ENCRYPTION.md §1, §1.1 and §1.2 (authoritative per the resolution's
SUPERSEDED_SECTIONS.md, "also verify the header from the authenticated buffer"), unchanged by KR3:

======  =====  ================  ==========================================================
offset  bytes  field             rule
======  =====  ================  ==========================================================
0       4      magic             ``KLF2``
4       1      suite             ``0x02``
5       4      dek_version       u32 big-endian, >= 1
9       16     generation        random; also the HKDF salt of the one-time file key
25      12     nonce             random
37      8      plaintext_length  u64 big-endian, 1 <= L <= 10,485,760
======  =====  ================  ==========================================================

Body: ``AES-256-GCM-SIV(file_key, nonce, plaintext, AAD = header(45) || u16 0x0801 || file_id(16))`` with the
16-byte tag appended. AAD 63 bytes. Total size exactly ``61 + L`` (62 .. 10,485,821).

One key, one encryption: every seal draws a fresh random generation (and so a fresh derived key) and a fresh
nonce; neither is caller-supplied. Opening authenticates the whole buffer before returning any byte.

Not implemented here (file-store integration, not authorized): opening paths, ``O_NOFOLLOW``/``fstat``,
descriptor reads, temporary files, generations on disk or in PostgreSQL, records and publication. For the
"refuse before allocating" rule, ``check_kf2_size`` and ``parse_kf2_header`` validate a size and a 45-byte
prefix without the body.
"""

from __future__ import annotations

from dataclasses import dataclass

from .encoding import file_id_bytes, u16, u32, u64
from .errors import IntegrityFailure, InvalidInput, UnsupportedFormat
from .keys import GENERATION_BYTES, FileMasterKey, check_file_master_key, derive_file_key
from .primitives import NONCE_BYTES, SUITE_AES_256_GCM_SIV, TAG_BYTES, aead_open, aead_seal_with_nonce, \
    fresh_random
from .purposes import AAD_MAX_BYTES, PURPOSE_KF2_BODY

MAGIC = b"KLF2"
HEADER_BYTES = 4 + 1 + 4 + GENERATION_BYTES + NONCE_BYTES + 8   # 45
OVERHEAD_BYTES = HEADER_BYTES + TAG_BYTES                         # 61
MAX_PLAINTEXT_BYTES = 10 * 1024 * 1024                            # MAX_FILE_BYTES, 10 MiB
MIN_PLAINTEXT_BYTES = 1                                           # empty files are rejected
MIN_TOTAL_BYTES = OVERHEAD_BYTES + MIN_PLAINTEXT_BYTES            # 62
MAX_TOTAL_BYTES = OVERHEAD_BYTES + MAX_PLAINTEXT_BYTES            # 10,485,821
AAD_BYTES = HEADER_BYTES + 2 + 16                                 # 63


@dataclass(frozen=True)
class Kf2Header:
    dek_version: int
    generation: bytes
    nonce: bytes
    plaintext_length: int
    raw: bytes


def check_kf2_size(total_size: int) -> None:
    if type(total_size) is not int or not MIN_TOTAL_BYTES <= total_size <= MAX_TOTAL_BYTES:
        raise IntegrityFailure("size")


def parse_kf2_header(prefix: bytes, total_size: int) -> Kf2Header:
    """Validate the 45-byte header against the object's total size, before anything is read or allocated."""
    check_kf2_size(total_size)
    if not isinstance(prefix, (bytes, bytearray)) or len(prefix) < HEADER_BYTES:
        raise IntegrityFailure("header_short")
    head = bytes(prefix[:HEADER_BYTES])
    if head[0:4] != MAGIC:
        raise UnsupportedFormat("magic")
    if head[4] != SUITE_AES_256_GCM_SIV:
        raise UnsupportedFormat("suite")
    dek_version = int.from_bytes(head[5:9], "big")
    if dek_version < 1:
        raise IntegrityFailure("dek_version")
    length = int.from_bytes(head[37:45], "big")
    if not MIN_PLAINTEXT_BYTES <= length <= MAX_PLAINTEXT_BYTES:
        raise IntegrityFailure("plaintext_length")
    if total_size != OVERHEAD_BYTES + length:
        raise IntegrityFailure("size_mismatch")
    return Kf2Header(dek_version, head[9:25], head[25:37], length, head)


def _aad(header: bytes, file_id: str) -> bytes:
    aad = header + u16(PURPOSE_KF2_BODY) + file_id_bytes(file_id)
    if len(aad) != AAD_BYTES or len(aad) >= AAD_MAX_BYTES:  # pragma: no cover - fixed widths
        raise InvalidInput("aad_length")
    return aad


def _seal(master: FileMasterKey, file_id: str, plaintext: bytes, generation: bytes, nonce: bytes) -> bytes:
    check_file_master_key(master)
    if not isinstance(plaintext, (bytes, bytearray)):
        raise InvalidInput("type")
    if not MIN_PLAINTEXT_BYTES <= len(plaintext) <= MAX_PLAINTEXT_BYTES:
        raise InvalidInput("plaintext_length")
    key = derive_file_key(master, file_id, generation)
    header = MAGIC + bytes((SUITE_AES_256_GCM_SIV,)) + u32(master.dek_version) + key.generation + nonce \
        + u64(len(plaintext))
    return header + aead_seal_with_nonce(key.material, nonce, bytes(plaintext), _aad(header, file_id))


def seal_file(master: FileMasterKey, file_id: str, plaintext: bytes) -> bytes:
    """Encrypt one file body under a fresh random generation (a fresh one-time key) and a fresh nonce.

    The caller learns the generation from the returned header (``parse_kf2_header(blob, len(blob))``).
    """
    check_file_master_key(master)
    if not isinstance(plaintext, (bytes, bytearray)) or \
            not MIN_PLAINTEXT_BYTES <= len(plaintext) <= MAX_PLAINTEXT_BYTES:
        raise InvalidInput("plaintext_length")
    return _seal(master, file_id, plaintext, fresh_random(GENERATION_BYTES), fresh_random(NONCE_BYTES))


def _seal_file_for_vectors(master: FileMasterKey, file_id: str, plaintext: bytes, *, synthetic_generation: bytes,
                           synthetic_nonce: bytes) -> bytes:
    """Test-vector reproduction only: the same construction with a fixed synthetic generation and nonce."""
    return _seal(master, file_id, plaintext, synthetic_generation, synthetic_nonce)


def open_file(blob: bytes, master: FileMasterKey, file_id: str, *, expected_generation: bytes) -> bytes:
    """Authenticate the whole object, then return its plaintext; raise on any failure, returning nothing.

    ``expected_generation`` is the generation the file's authoritative record names (FILE_STORE_ENCRYPTION.md
    §1.1 step 2); it is required so that a stale or substituted generation is refused before decryption.
    """
    if not isinstance(blob, (bytes, bytearray)):
        raise IntegrityFailure("type")
    header = parse_kf2_header(blob, len(blob))
    check_file_master_key(master)
    if not isinstance(expected_generation, (bytes, bytearray)) or len(expected_generation) != GENERATION_BYTES:
        raise InvalidInput("generation")
    if header.generation != bytes(expected_generation):
        raise IntegrityFailure("generation_mismatch")
    if header.dek_version != master.dek_version:
        raise IntegrityFailure("key_mismatch")
    key = derive_file_key(master, file_id, header.generation)
    plaintext = aead_open(key.material, header.nonce, bytes(blob[HEADER_BYTES:]), _aad(header.raw, file_id))
    if len(plaintext) != header.plaintext_length:  # pragma: no cover - implied by the size check
        raise IntegrityFailure("plaintext_length")
    return plaintext

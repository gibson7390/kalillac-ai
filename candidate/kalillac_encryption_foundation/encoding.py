"""Fixed-width field encodings used by the key derivations and the associated data.

Normative source: correction ENCRYPTION_ARCHITECTURE.md §2 (HKDF parameters) and §4 (AAD context fields):

* ``u16``/``u32``/``u64`` are big-endian unsigned integers.
* ``LP(x)`` is a uint8 length followed by the bytes of ``x``.
* ``deployment_id``, ``account_id`` and every other UUID are 16 raw bytes.
* A ``file_id`` is the 16 bytes decoded from its 22-character base64url form, checked by canonical
  re-encoding; a non-canonical or non-22-character ID is refused.
* A KEK version matches ``^kek-v[1-9][0-9]{0,8}$`` (the ``content_key_versions`` CHECK of correction
  KEY_MANAGEMENT.md §2).
"""

from __future__ import annotations

import base64
import binascii
import re
import uuid

from .errors import InvalidInput

_KEK_VERSION = re.compile(r"kek-v[1-9][0-9]{0,8}")
_FILE_ID = re.compile(r"[A-Za-z0-9_-]{22}")


def u8(value: int) -> bytes:
    return _uint(value, 1)


def u16(value: int) -> bytes:
    return _uint(value, 2)


def u32(value: int) -> bytes:
    return _uint(value, 4)


def u64(value: int) -> bytes:
    return _uint(value, 8)


def _uint(value: int, width: int) -> bytes:
    if type(value) is not int or not 0 <= value < (1 << (8 * width)):
        raise InvalidInput("integer_range")
    return value.to_bytes(width, "big")


def lp8(value: bytes) -> bytes:
    if not isinstance(value, (bytes, bytearray)) or len(value) > 0xFF:
        raise InvalidInput("lp8_length")
    return bytes((len(value),)) + bytes(value)


def uuid16(value: uuid.UUID | bytes) -> bytes:
    """A UUID as 16 raw bytes. Accepts a ``uuid.UUID`` or exactly 16 bytes; nothing else (no strings)."""
    if isinstance(value, uuid.UUID):
        return value.bytes
    if isinstance(value, (bytes, bytearray)) and len(value) == 16:
        return bytes(value)
    raise InvalidInput("uuid")


def bytes16(value: bytes, code: str) -> bytes:
    if isinstance(value, (bytes, bytearray)) and len(value) == 16:
        return bytes(value)
    raise InvalidInput(code)


def file_id_bytes(file_id: str) -> bytes:
    """Decode a 22-character base64url file ID to 16 bytes, refusing any non-canonical form."""
    if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
        raise InvalidInput("file_id")
    try:
        raw = base64.urlsafe_b64decode(file_id + "==")
    except (binascii.Error, ValueError):
        raise InvalidInput("file_id") from None
    if len(raw) != 16 or file_id_text(raw) != file_id:
        raise InvalidInput("file_id")
    return raw


def file_id_text(raw: bytes) -> str:
    """The canonical 22-character base64url form of 16 file-ID bytes (no padding)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 16:
        raise InvalidInput("file_id")
    return base64.urlsafe_b64encode(bytes(raw)).decode("ascii").rstrip("=")


def kek_version_bytes(kek_version: str) -> bytes:
    if not isinstance(kek_version, str) or not _KEK_VERSION.fullmatch(kek_version):
        raise InvalidInput("kek_version")
    return kek_version.encode("ascii")

"""Record purposes: associated-data construction and strict plaintext codecs.

Normative sources:

* correction ENCRYPTION_ARCHITECTURE.md §4 (AAD layout and the purpose table; authoritative) and §5
  (plaintext encodings and bounds; amended by the resolution: every ciphertext byte range +16 for KR3);
* RESOLVED_ARCHITECTURE.md §5: the AAD is unchanged under KR3, ``header[0:6] || u16 purpose || context``,
  where ``header[0:6]`` is ``format || suite || u32 dek_version``; the epoch is bound through the key.

Context fields are fixed width (UUIDs 16 raw bytes, ``seq`` u32, ``position`` u8, ``role`` and ``kind`` one
byte, ``file_id`` 16 bytes from its canonical 22-character form, ``generation`` 16 bytes), so the encoding is
injective without length prefixes. Every AAD is at most 64 bytes (RFC 8452 §9 "short AAD"); the maximum is 63.

Purposes **not** implemented here:

* the KR3 upload request-digest purpose. The storage-recovery resolution requires "one new, additive purpose
  code" for it, but no accepted document assigns the code or its context fields, so inventing one would
  change the accepted specification. It is listed as a remaining requirement.

Validation that needs application state stays with the (unintegrated) callers: trimming of names and titles
(``schemas._trimmed``), refusal of empty user messages, and ``valid_file_refs`` for the operation file list.
This module enforces the character and byte bounds of §5 on both sides of the encryption; a decrypted value
outside them is an ``IntegrityFailure``, never truncated.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .encoding import bytes16, file_id_bytes, u8, u16, u32, uuid16
from .errors import IntegrityFailure, InvalidInput, UnsupportedFormat

ROLE_USER = 0x55       # "U"
ROLE_ASSISTANT = 0x41  # "A"
KIND_ATTACHED = 0x61   # "a"
KIND_CREATED = 0x63    # "c"
AAD_MAX_BYTES = 64

# Context field kinds: name -> (encoder, width).
_FIELD_KINDS: dict[str, tuple[Callable[[Any], bytes], int]] = {
    "uuid": (uuid16, 16),
    "u32": (u32, 4),
    "u8": (u8, 1),
    "role": (lambda v: _choice(v, (ROLE_USER, ROLE_ASSISTANT), "role"), 1),
    "kind": (lambda v: _choice(v, (KIND_ATTACHED, KIND_CREATED), "kind"), 1),
    "file_id": (file_id_bytes, 16),
    "generation": (lambda v: bytes16(v, "generation"), 16),
}


def _choice(value: int, allowed: tuple[int, ...], code: str) -> bytes:
    if type(value) is not int or value not in allowed:
        raise InvalidInput(code)
    return bytes((value,))


@dataclass(frozen=True)
class TextBounds:
    min_chars: int
    max_chars: int


@dataclass(frozen=True)
class FileReferenceMeta:
    """Plaintext of purpose 0x0401: ``LP16(filename UTF-8, 1-255 chars) || LP8(media_type ASCII, 1-127)``."""
    filename: str
    media_type: str


@dataclass(frozen=True)
class Purpose:
    code: int
    name: str
    context: tuple[tuple[str, str], ...]   # (field name, field kind), in AAD order
    encoding: str                          # "text", "raw32", "file_ref_meta", "opaque"
    min_plaintext_bytes: int
    max_plaintext_bytes: int
    text: TextBounds | None = None
    role_text: dict[int, TextBounds] | None = None  # message content: bounds depend on the bound role

    @property
    def aad_bytes(self) -> int:
        return 6 + 2 + sum(_FIELD_KINDS[kind][1] for _, kind in self.context)


def _p(code, name, context, encoding, min_b, max_b, text=None, role_text=None) -> Purpose:
    return Purpose(code, name, tuple(context), encoding, min_b, max_b, text, role_text)


_CONV, _MSG, _OP, _CRID = ("conversation_id", "uuid"), ("message_id", "uuid"), ("operation_id", "uuid"), \
    ("client_request_id", "uuid")

# Purpose table, correction ENCRYPTION_ARCHITECTURE.md §4 and §5. Plaintext byte bounds are §5's; the KR3
# ciphertext bounds are these plus 50 (RA §5: +16 over KR2's 34-byte overhead).
PURPOSES: dict[int, Purpose] = {p.code: p for p in (
    _p(0x0101, "spaces.name_enc", [("space_id", "uuid")], "text", 1, 320, TextBounds(1, 80)),
    _p(0x0102, "spaces.instructions_enc", [("space_id", "uuid")], "text", 0, 32_000, TextBounds(0, 8_000)),
    _p(0x0201, "conversations.title_enc", [_CONV], "text", 1, 480, TextBounds(1, 120)),
    _p(0x0301, "messages.content_enc", [_CONV, _MSG, ("seq", "u32"), ("role", "role")], "text", 0, 96_000,
       role_text={ROLE_USER: TextBounds(0, 4_000), ROLE_ASSISTANT: TextBounds(0, 24_000)}),
    _p(0x0302, "messages.request_digest_enc", [_CONV, _MSG, _CRID], "raw32", 32, 32),
    _p(0x0401, "space_message_files.meta_enc",
       [("message_id", "uuid"), ("position", "u8"), ("kind", "kind"), ("file_id", "file_id")],
       "file_ref_meta", 5, 1_150),
    _p(0x0501, "space_file_operations.reply_enc", [_CONV, _OP, _CRID], "text", 1, 96_000, TextBounds(1, 24_000)),
    # §5 states 2-32,000 bytes and at most 8,000 characters; it states no character minimum.
    _p(0x0502, "space_file_operations.files_enc", [_CONV, _OP, _CRID], "text", 2, 32_000, TextBounds(0, 8_000)),
    _p(0x0503, "space_file_operations.request_digest_enc", [_CONV, _OP, _CRID], "raw32", 32, 32),
    # The profile display-name column of migration 0028 (§4 row 0x0601; no context fields).
    _p(0x0601, "profile.display_name_enc", [], "text", 1, 128, TextBounds(1, 32)),
    # File-store meta: §4 fixes the AAD context. §5 says "canonical JSON of the authenticated record fields
    # (FILE_STORE_ENCRYPTION.md §2), <= 4,096 bytes", but that record design was amended (RA §11) and the file
    # store later moved into PostgreSQL (transactional-storage feasibility); the field set is not settled.
    # So the plaintext is opaque bytes here, bounded by the stated maximum only (no minimum is stated).
    _p(0x0701, "file_store.meta", [("file_id", "file_id"), ("generation", "generation")], "opaque", 0, 4_096),
)}
# 0x0801 (KF2 body) and 0x0A01 (DEK wrap) have their own layouts: see kf2.py and wrap.py.
PURPOSE_KF2_BODY = 0x0801
PURPOSE_DEK_WRAP = 0x0A01


def purpose(code: int) -> Purpose:
    found = PURPOSES.get(code) if type(code) is int else None
    if found is None:
        raise UnsupportedFormat("purpose")
    return found


def encode_context(p: Purpose, context: dict[str, Any]) -> bytes:
    """The purpose's context bytes, in table order. Exactly the purpose's field names are accepted."""
    if not isinstance(context, dict) or set(context) != {name for name, _ in p.context}:
        raise InvalidInput("context_fields")
    return b"".join(_FIELD_KINDS[kind][0](context[name]) for name, kind in p.context)


def record_aad(header6: bytes, p: Purpose, context: dict[str, Any]) -> bytes:
    if len(header6) != 6:
        raise InvalidInput("header")
    aad = header6 + u16(p.code) + encode_context(p, context)
    if len(aad) != p.aad_bytes or len(aad) >= AAD_MAX_BYTES:
        raise InvalidInput("aad_length")
    return aad


# ---------------------------------------------------------------- plaintext codecs

def _strict_decode(raw: bytes, codec: str) -> str | None:
    """Strict decoding that returns None on failure. The caller raises outside any handler, so a refusal
    never carries a ``UnicodeDecodeError`` (whose ``.object`` would hold the authenticated plaintext)."""
    try:
        return raw.decode(codec, errors="strict")
    except UnicodeDecodeError:
        return None


def _strict_encode(value: str, codec: str) -> bytes | None:
    try:
        return value.encode(codec, errors="strict")
    except UnicodeEncodeError:
        return None


def _text_bounds(p: Purpose, context: dict[str, Any]) -> TextBounds:
    if p.role_text is not None:
        return p.role_text[context["role"]]
    assert p.text is not None
    return p.text


def encode_plaintext(p: Purpose, context: dict[str, Any], value: Any) -> bytes:
    """Encode a value for sealing; refuse anything outside the purpose's bounds (``InvalidInput``)."""
    if p.encoding == "text":
        if not isinstance(value, str):
            raise InvalidInput("type")
        raw = _strict_encode(value, "utf-8")
        if raw is None:
            raise InvalidInput("utf8")
        bounds = _text_bounds(p, context)
        if not bounds.min_chars <= len(value) <= bounds.max_chars:
            raise InvalidInput("char_bounds")
    elif p.encoding == "raw32":
        if not isinstance(value, (bytes, bytearray)):
            raise InvalidInput("type")
        raw = bytes(value)
    elif p.encoding == "file_ref_meta":
        raw = _encode_file_ref_meta(value)
    elif p.encoding == "opaque":
        if not isinstance(value, (bytes, bytearray)):
            raise InvalidInput("type")
        raw = bytes(value)
    else:  # pragma: no cover - table is fixed
        raise InvalidInput("encoding")
    if not p.min_plaintext_bytes <= len(raw) <= p.max_plaintext_bytes:
        raise InvalidInput("byte_bounds")
    return raw


def decode_plaintext(p: Purpose, context: dict[str, Any], raw: bytes) -> Any:
    """Decode authenticated plaintext strictly; any violation is an ``IntegrityFailure``."""
    if not p.min_plaintext_bytes <= len(raw) <= p.max_plaintext_bytes:
        raise IntegrityFailure("byte_bounds")
    if p.encoding == "text":
        value = _strict_decode(raw, "utf-8")
        if value is None:
            raise IntegrityFailure("utf8")
        bounds = _text_bounds(p, context)
        if not bounds.min_chars <= len(value) <= bounds.max_chars:
            raise IntegrityFailure("char_bounds")
        return value
    if p.encoding == "file_ref_meta":
        return _decode_file_ref_meta(raw)
    return raw  # raw32 and opaque


def _encode_file_ref_meta(value: Any) -> bytes:
    if not isinstance(value, FileReferenceMeta) or not isinstance(value.filename, str) \
            or not isinstance(value.media_type, str):
        raise InvalidInput("type")
    if not 1 <= len(value.filename) <= 255 or not 1 <= len(value.media_type) <= 127:
        raise InvalidInput("char_bounds")
    name = _strict_encode(value.filename, "utf-8")
    media = _strict_encode(value.media_type, "ascii")
    if name is None or media is None:
        raise InvalidInput("encoding")
    return u16(len(name)) + name + u8(len(media)) + media


def _decode_file_ref_meta(raw: bytes) -> FileReferenceMeta:
    if len(raw) < 2:
        raise IntegrityFailure("file_ref_meta")
    name_len = int.from_bytes(raw[0:2], "big")
    media_at = 2 + name_len
    if media_at + 1 > len(raw):
        raise IntegrityFailure("file_ref_meta")
    media_len = raw[media_at]
    if media_at + 1 + media_len != len(raw):  # no truncation, no trailing bytes
        raise IntegrityFailure("file_ref_meta")
    filename = _strict_decode(raw[2:media_at], "utf-8")
    media_type = _strict_decode(raw[media_at + 1:], "ascii")
    if filename is None or media_type is None:
        raise IntegrityFailure("file_ref_meta")
    if not 1 <= len(filename) <= 255 or not 1 <= len(media_type) <= 127:
        raise IntegrityFailure("char_bounds")
    return FileReferenceMeta(filename, media_type)

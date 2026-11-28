"""DEK wrap (purpose 0x0A01): sealing and opening a 32-byte DEK under a KEK-derived wrap epoch key.

Normative sources:

* correction ENCRYPTION_ARCHITECTURE.md §4, row ``0x0A01``: context ``account_id, u32 dek_version``; "its
  6-byte header is ``0x02 0x02`` followed by a u32 zero"; AAD 28 bytes;
* correction KEY_MANAGEMENT.md §2: ``wrapped_dek`` is the 32-byte ciphertext plus the 16-byte tag (48 bytes);
  ``wrap_nonce`` (12 bytes) is stored separately; amended by the resolution: a ``wrap_epoch bytea(16)``
  column records the wrap epoch;
* RESOLVED_ARCHITECTURE.md §5: ``wrap key = HKDF(KEK, "kalillac/v3/kek-wrap" || deployment ||
  LP(kek_version) || epoch)``.

So ``AAD = 02 02 00000000 || 0A01 || account_id(16) || u32(dek_version)``. KR3 did not change this
documented header (the independent resolution acceptance retained "the documented special zero-version AAD
header" and asked implementations to pin exact bytes in golden vectors; tests/vectors pins them).

Not implemented here: generating DEKs, provisioning, storing rows, choosing the active KEK or the wrap epoch,
or counting wraps against the 2³² per-wrap-epoch-key cap.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from .encoding import u16, u32, uuid16
from .errors import IntegrityFailure, InvalidInput
from .keys import EPOCH_BYTES, WrapKey, check_dek_version, check_wrap_key, derive_wrap_key
from .primitives import KEY_BYTES, NONCE_BYTES, TAG_BYTES, aead_open, aead_seal_with_nonce, fresh_random
from .purposes import PURPOSE_DEK_WRAP

WRAP_AAD_HEADER = bytes((0x02, 0x02)) + bytes(4)
WRAPPED_DEK_BYTES = KEY_BYTES + TAG_BYTES   # 48
WRAP_AAD_BYTES = 6 + 2 + 16 + 4             # 28


@dataclass(frozen=True)
class WrappedDek:
    """The stored columns of one wrapped DEK: ``kek_version``, ``wrap_epoch``, ``wrap_nonce``, ``wrapped_dek``."""
    kek_version: str
    wrap_epoch: bytes
    wrap_nonce: bytes
    wrapped_dek: bytes = field(repr=False)


def wrap_aad(account_id: uuid.UUID | bytes, dek_version: int) -> bytes:
    return WRAP_AAD_HEADER + u16(PURPOSE_DEK_WRAP) + uuid16(account_id) + u32(check_dek_version(dek_version))


def _wrap(key: WrapKey, account_id: uuid.UUID | bytes, dek_version: int, dek: bytes, nonce: bytes) -> WrappedDek:
    check_wrap_key(key)
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != KEY_BYTES:
        raise InvalidInput("dek_length")
    sealed = aead_seal_with_nonce(key.material, nonce, bytes(dek), wrap_aad(account_id, dek_version))
    return WrappedDek(key.kek_version, key.epoch, nonce, sealed)


def wrap_dek(key: WrapKey, account_id: uuid.UUID | bytes, dek_version: int, dek: bytes) -> WrappedDek:
    """Wrap a 32-byte DEK under a fresh random nonce (never caller-supplied)."""
    check_wrap_key(key)
    return _wrap(key, account_id, dek_version, dek, fresh_random(NONCE_BYTES))


def _wrap_dek_for_vectors(key: WrapKey, account_id: uuid.UUID | bytes, dek_version: int, dek: bytes, *,
                          synthetic_nonce: bytes) -> WrappedDek:
    """Test-vector reproduction only: the same construction with a fixed synthetic nonce."""
    return _wrap(key, account_id, dek_version, dek, synthetic_nonce)


def unwrap_dek(wrapped: WrappedDek, kek: bytes, deployment_id: uuid.UUID | bytes,
               account_id: uuid.UUID | bytes, dek_version: int) -> bytes:
    """Return the 32-byte DEK only if the wrap authenticates for this KEK, deployment, account and version."""
    if not isinstance(wrapped, WrappedDek):
        raise InvalidInput("type")
    for value, size in ((wrapped.wrap_epoch, EPOCH_BYTES), (wrapped.wrap_nonce, NONCE_BYTES),
                        (wrapped.wrapped_dek, WRAPPED_DEK_BYTES)):
        if not isinstance(value, (bytes, bytearray)) or len(value) != size:
            raise IntegrityFailure("wrap_length")
    key = derive_wrap_key(kek, deployment_id, wrapped.kek_version, wrapped.wrap_epoch)
    dek = aead_open(key.material, wrapped.wrap_nonce, bytes(wrapped.wrapped_dek), wrap_aad(account_id, dek_version))
    if len(dek) != KEY_BYTES:  # pragma: no cover - implied by the length check
        raise IntegrityFailure("dek_length")
    return dek

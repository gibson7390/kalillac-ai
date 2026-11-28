"""Key derivations of the accepted hierarchy, as pure functions of explicit synthetic inputs.

Normative sources:

* correction ENCRYPTION_ARCHITECTURE.md §2 and §2.1 (hierarchy, HKDF parameters, KCV), with
* the resolution's RESOLVED_ARCHITECTURE.md §5 amendment: the record key and the wrap key add the 16-byte
  process key epoch to the HKDF info, with the label prefix ``kalillac/v3/``.

HKDF: ``salt`` is 32 zero bytes except for the one-time file key, whose salt is the file's 16-byte
generation; ``info = label (ASCII) || 0x00 || fields``.

====================  ===========  ===================================================================
key                   parent       info fields after ``label || 0x00``
====================  ===========  ===================================================================
wrap key (v3)         KEK          deployment_id(16) || LP(kek_version) || epoch(16)
check key (v2)        KEK          deployment_id(16) || LP(kek_version)
record key (v3)       DEK          deployment_id(16) || account_id(16) || u32(dek_version) || epoch(16)
file master (v2)      DEK          deployment_id(16) || account_id(16) || u32(dek_version)
one-time file key     file master  file_id(16) || u32(dek_version)       (salt = generation(16))
====================  ===========  ===================================================================

``KCV = HMAC-SHA256(check key, "kalillac/v2/kcv")[:16]``.

What this module deliberately does **not** do (production authorities, not authorized here):

* generate, store, cache, wrap-on-provision, rotate or retire a KEK or DEK;
* draw or manage process key epochs (start, ``os.register_at_fork``, cap roll-over);
* count encryptions per epoch key (the 2³² per-epoch-key caps of RA §5) or reserve budgets;
* decide which DEK version is readable or writable for an account.

Every key here is derived from parent material and identities the caller passes explicitly. Each derived key
is a typed object that records the identity it was derived for, so the format functions can build headers
from the key itself and refuse a key of the wrong purpose. Their ``repr`` never shows key material.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from .encoding import bytes16, file_id_bytes, kek_version_bytes, lp8, u32, uuid16
from .errors import InvalidInput
from .primitives import HKDF_ZERO_SALT, KEY_BYTES, hkdf_sha256_32, hmac_sha256

LABEL_KEK_WRAP = b"kalillac/v3/kek-wrap"
LABEL_KEK_CHECK = b"kalillac/v2/kek-check"
LABEL_KCV = b"kalillac/v2/kcv"
LABEL_RECORD = b"kalillac/v3/record"
LABEL_FILE_MASTER = b"kalillac/v2/file"
LABEL_FILE_KEY = b"kalillac/v2/file-key"

EPOCH_BYTES = 16
GENERATION_BYTES = 16
KCV_BYTES = 16
DEK_VERSION_MAX = 0xFFFFFFFF


def _info(label: bytes, *fields: bytes) -> bytes:
    return label + b"\x00" + b"".join(fields)


def _parent(material: bytes) -> bytes:
    if not isinstance(material, (bytes, bytearray)) or len(material) != KEY_BYTES:
        raise InvalidInput("key_length")
    return bytes(material)


def check_dek_version(value: int) -> int:
    if type(value) is not int or not 1 <= value <= DEK_VERSION_MAX:
        raise InvalidInput("dek_version")
    return value


def _exact_bytes(value: object, length: int, code: str) -> None:
    # Exactly ``bytes`` (immutable), of exactly the normative length. Mutable bytearray/memoryview are refused
    # so that a frozen key cannot hold material or metadata that changes after validation.
    if type(value) is not bytes or len(value) != length:
        raise InvalidInput(code)


# ---------------------------------------------------------------- key containers
# Public-interface conformance contract (CF-ENCODE-01):
# * every field is required: no metadata has a default;
# * ``__post_init__`` validates every field, so direct construction and ``dataclasses.replace`` both refuse
#   invalid metadata with a short ``InvalidInput`` code;
# * every public sealing/opening function re-validates its key (``check_*_key``) before any encryption.
# This is conformance of the public interface, not protection against hostile code in the same process
# (``object.__setattr__`` can still bypass a frozen dataclass; the boundary re-check refuses such a key).


@dataclass(frozen=True)
class _Key:
    material: bytes = field(repr=False)

    def __repr__(self) -> str:  # never show material
        return f"{type(self).__name__}(<redacted>)"

    def __post_init__(self) -> None:
        self._validate()

    def _validate(self) -> None:
        _exact_bytes(self.material, KEY_BYTES, "key_length")


@dataclass(frozen=True, repr=False)
class WrapKey(_Key):
    """Wrap key for one KEK version and one wrap epoch: GCM-SIV over DEK wraps only."""
    deployment_id: bytes
    kek_version: str
    epoch: bytes

    def _validate(self) -> None:
        super()._validate()
        _exact_bytes(self.deployment_id, 16, "deployment_id")
        kek_version_bytes(self.kek_version)
        _exact_bytes(self.epoch, EPOCH_BYTES, "epoch")


@dataclass(frozen=True, repr=False)
class RecordKey(_Key):
    """Record key for one account, one DEK version and one process key epoch: every KR3 purpose."""
    deployment_id: bytes
    account_id: bytes
    dek_version: int
    epoch: bytes

    def _validate(self) -> None:
        super()._validate()
        _exact_bytes(self.deployment_id, 16, "deployment_id")
        _exact_bytes(self.account_id, 16, "account_id")
        check_dek_version(self.dek_version)
        _exact_bytes(self.epoch, EPOCH_BYTES, "epoch")


@dataclass(frozen=True, repr=False)
class FileMasterKey(_Key):
    """File master for one account and DEK version. It never encrypts; it only derives one-time file keys."""
    deployment_id: bytes
    account_id: bytes
    dek_version: int

    def _validate(self) -> None:
        super()._validate()
        _exact_bytes(self.deployment_id, 16, "deployment_id")
        _exact_bytes(self.account_id, 16, "account_id")
        check_dek_version(self.dek_version)


@dataclass(frozen=True, repr=False)
class FileKey(_Key):
    """One-time file key for one (file_id, generation): used for exactly one KF2 encryption."""
    file_id: bytes
    generation: bytes
    dek_version: int

    def _validate(self) -> None:
        super()._validate()
        _exact_bytes(self.file_id, 16, "file_id")
        _exact_bytes(self.generation, GENERATION_BYTES, "generation")
        check_dek_version(self.dek_version)


def _check_key(key: object, cls: type) -> object:
    # The exact class, re-validated: a key whose fields were altered after construction is refused here.
    if type(key) is not cls:
        raise InvalidInput("key_purpose")
    key._validate()  # type: ignore[attr-defined]
    return key


def check_record_key(key: object) -> RecordKey:
    return _check_key(key, RecordKey)  # type: ignore[return-value]


def check_file_master_key(key: object) -> FileMasterKey:
    return _check_key(key, FileMasterKey)  # type: ignore[return-value]


def check_file_key(key: object) -> FileKey:
    return _check_key(key, FileKey)  # type: ignore[return-value]


def check_wrap_key(key: object) -> WrapKey:
    return _check_key(key, WrapKey)  # type: ignore[return-value]


def derive_wrap_key(kek: bytes, deployment_id: uuid.UUID | bytes, kek_version: str, epoch: bytes) -> WrapKey:
    dep = uuid16(deployment_id)
    ep = bytes16(epoch, "epoch")
    material = hkdf_sha256_32(_parent(kek), HKDF_ZERO_SALT,
                              _info(LABEL_KEK_WRAP, dep, lp8(kek_version_bytes(kek_version)), ep))
    return WrapKey(material, dep, kek_version, ep)


def derive_check_key(kek: bytes, deployment_id: uuid.UUID | bytes, kek_version: str) -> bytes:
    return hkdf_sha256_32(_parent(kek), HKDF_ZERO_SALT,
                          _info(LABEL_KEK_CHECK, uuid16(deployment_id), lp8(kek_version_bytes(kek_version))))


def key_check_value(kek: bytes, deployment_id: uuid.UUID | bytes, kek_version: str) -> bytes:
    """KCV_v = HMAC-SHA256(check key_v, "kalillac/v2/kcv")[:16]; identifies (key material, deployment)."""
    return hmac_sha256(derive_check_key(kek, deployment_id, kek_version), LABEL_KCV)[:KCV_BYTES]


def derive_record_key(dek: bytes, deployment_id: uuid.UUID | bytes, account_id: uuid.UUID | bytes,
                      dek_version: int, epoch: bytes) -> RecordKey:
    dep, acct = uuid16(deployment_id), uuid16(account_id)
    version = check_dek_version(dek_version)
    ep = bytes16(epoch, "epoch")
    material = hkdf_sha256_32(_parent(dek), HKDF_ZERO_SALT, _info(LABEL_RECORD, dep, acct, u32(version), ep))
    return RecordKey(material, dep, acct, version, ep)


def derive_file_master(dek: bytes, deployment_id: uuid.UUID | bytes, account_id: uuid.UUID | bytes,
                       dek_version: int) -> FileMasterKey:
    dep, acct = uuid16(deployment_id), uuid16(account_id)
    version = check_dek_version(dek_version)
    material = hkdf_sha256_32(_parent(dek), HKDF_ZERO_SALT, _info(LABEL_FILE_MASTER, dep, acct, u32(version)))
    return FileMasterKey(material, dep, acct, version)


def derive_file_key(master: FileMasterKey, file_id: str, generation: bytes) -> FileKey:
    check_file_master_key(master)
    fid = file_id_bytes(file_id)
    gen = bytes16(generation, "generation")
    material = hkdf_sha256_32(master.material, gen, _info(LABEL_FILE_KEY, fid, u32(master.dek_version)))
    return FileKey(material, fid, gen, master.dek_version)

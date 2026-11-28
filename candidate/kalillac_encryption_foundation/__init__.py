"""Isolated, offline cryptographic format foundation for Phase 4C.3B content encryption.

STATUS: an isolated foundation on ``feat/encryption-foundation``. It is **not integrated**: no application
module imports it, and it touches no account, session, database, file store, route, key store or service.
It is not independently accepted. It implements only the format and helper layer that the independent
recovery-authority acceptance judged technically separable (encryption-recovery-authority-acceptance
REPORT.md, "Technically separable work").

What it implements, as pure functions of explicit inputs:

* ``primitives``: AES-256-GCM-SIV (pyca/cryptography ``AESGCMSIV``), HKDF-SHA256, HMAC-SHA256, ``os.urandom``
  and the RFC known-answer self-test. No fallback algorithm.
* ``keys``: the accepted HKDF hierarchy (v3 record and wrap epoch keys; v2 check key, file master and one-time
  file key) and the KCV, returning typed keys that record the identity they were derived for.
* ``purposes``: the normative AAD layout and purpose table, and strict per-purpose plaintext codecs.
* ``kr3``: the KR3 record format. ``kf2``: the KF2 file envelope. ``wrap``: the DEK wrap (purpose 0x0A01).

What it deliberately does not implement (production authorities and integration, not authorized):
key generation, custody, keyrings, unlock, KEK/DEK lifecycle and rotation, readable-version decisions,
process key epochs and fork hooks, per-epoch usage counters and caps, database fences and schemas, file I/O
and publication, receipts, recovery, activation, migration, API routes and services. See the implementation
report (C:\\Kalillac\\kalillac-encryption-foundation-review\\implementation\\REPORT.md).

There are no default keys, no caller-supplied nonces on any public sealing function, and no plaintext
fallback: every open function returns only authenticated, strictly decoded plaintext, or raises.
"""

from __future__ import annotations

import hashlib

from .errors import (AlgorithmUnavailable, FoundationError, IntegrityFailure, InvalidInput, RandomnessUnavailable,
                     UnsupportedFormat)
from .keys import (FileKey, FileMasterKey, RecordKey, WrapKey, derive_file_key, derive_file_master,
                   derive_record_key, derive_wrap_key, key_check_value)
from .kf2 import check_kf2_size, open_file, parse_kf2_header, seal_file
from .kr3 import open_record, open_record_with_dek, parse_kr3, seal_record
from .primitives import primitive_self_test
from .purposes import (KIND_ATTACHED, KIND_CREATED, PURPOSES, ROLE_ASSISTANT, ROLE_USER, FileReferenceMeta,
                       purpose)
from .wrap import WrappedDek, unwrap_dek, wrap_dek

__all__ = [
    "AlgorithmUnavailable", "FoundationError", "IntegrityFailure", "InvalidInput", "RandomnessUnavailable",
    "UnsupportedFormat", "FileKey", "FileMasterKey", "RecordKey", "WrapKey", "derive_file_key",
    "derive_file_master", "derive_record_key", "derive_wrap_key", "key_check_value", "check_kf2_size",
    "open_file", "parse_kf2_header", "seal_file", "open_record", "open_record_with_dek", "parse_kr3",
    "seal_record", "KIND_ATTACHED", "KIND_CREATED", "PURPOSES", "ROLE_ASSISTANT", "ROLE_USER",
    "FileReferenceMeta", "purpose", "WrappedDek", "unwrap_dek", "wrap_dek", "self_test",
]


def _synthetic(label: str) -> bytes:
    # Self-test inputs are derived from a phrase that states they are not keys; they are never returned.
    return hashlib.sha256(f"KALILLAC SYNTHETIC TEST KEY - NOT A REAL KEY - {label}".encode()).digest()


# Expected outputs of four golden vectors (tests/vectors/encryption_foundation/kalillac_golden_vectors.json:
# kr3-message-user, kf2-1-byte, wrap-kek-v1, kcv-kek-v1-deployment-1), produced by the independent reference.
_GOLDEN_KR3 = ("030200000003544553542d45504f43482d3030303031544553542d4e4f4e43453036077ac937e8262ac29d6443547b"
               "1085c3080caa8a937b728a864e8f9e8f336198fa795b09da409b")
_GOLDEN_KF2 = ("4b4c46320200000003544553542d47454e45524154494f4e31544553542d464e4f4e434531000000000000000117e440"
               "cf6411fda91850b7ccf54f124495")
_GOLDEN_WRAP = "b29d6f3c64ced628585ef23d380fa09419705d93b4aa1dc8fe255c9734b949577a4316fc76b679205c699d6ec27bebb9"
_GOLDEN_KCV = "b9b688a82a1301a65945c556c20e17fd"


def self_test() -> None:
    """RFC known-answer vectors plus Kalillac golden vectors, through this package's own code paths.

    Raises ``AlgorithmUnavailable`` on any mismatch. The architecture runs this at process start and refuses
    to start on failure; calling it from a real process start is integration and is not done here.
    """
    from . import kf2 as _kf2, kr3 as _kr3, wrap as _wrap

    primitive_self_test()
    try:
        deployment, account, dek, kek = b"TEST-DEPLOYMENT1", b"TEST-ACCOUNT-001", _synthetic("dek"), \
            _synthetic("kek-v1")
        context = {"conversation_id": b"TEST-CONVERSATN1", "message_id": b"TEST-MESSAGE-001", "seq": 1,
                   "role": ROLE_USER}
        rkey = derive_record_key(dek, deployment, account, 3, b"TEST-EPOCH-00001")
        kr3 = _kr3._seal_record_for_vectors(rkey, 0x0301, context, "Hello, synthetic world.",
                                            synthetic_nonce=b"TEST-NONCE06")
        ok = kr3.hex() == _GOLDEN_KR3 and open_record(kr3, rkey, 0x0301, context) == "Hello, synthetic world."
        master = derive_file_master(dek, deployment, account, 3)
        file_id = "VEVTVC1GSUxFLUlELTAwMQ"
        kf2 = _kf2._seal_file_for_vectors(master, file_id, b"\x00", synthetic_generation=b"TEST-GENERATION1",
                                          synthetic_nonce=b"TEST-FNONCE1")
        ok = ok and kf2.hex() == _GOLDEN_KF2 and \
            open_file(kf2, master, file_id, expected_generation=b"TEST-GENERATION1") == b"\x00"
        wkey = derive_wrap_key(kek, deployment, "kek-v1", b"TEST-WRAP-EPOCH1")
        wrapped = _wrap._wrap_dek_for_vectors(wkey, account, 3, dek, synthetic_nonce=b"TEST-WRAPNC1")
        ok = ok and wrapped.wrapped_dek.hex() == _GOLDEN_WRAP and \
            unwrap_dek(wrapped, kek, deployment, account, 3) == dek
        ok = ok and key_check_value(kek, deployment, "kek-v1").hex() == _GOLDEN_KCV
    except FoundationError:
        ok = False
    if not ok:
        raise AlgorithmUnavailable("kat_kalillac_formats")

"""Pure cryptographic primitives: AES-256-GCM-SIV, HKDF-SHA256, HMAC-SHA256 and fresh randomness.

Normative source: correction ENCRYPTION_ARCHITECTURE.md §1 (authoritative per the resolution's
SUPERSEDED_SECTIONS.md):

* AEAD: AES-256-GCM-SIV (RFC 8452), suite code 0x02, through pyca/cryptography ``AESGCMSIV`` (pinned 50.0.2).
* 32-byte keys, 12-byte nonces from ``os.urandom(12)`` fresh for every encryption, full 16-byte tags.
  ``AESGCMSIV.encrypt`` returns ``ciphertext || tag``; the formats use that single output (RA §11).
* HKDF-SHA256 (RFC 5869) with 32-byte outputs; HMAC-SHA256 only for the key check value.
* Randomness: ``os.urandom`` only.
* A missing GCM-SIV implementation or a failed known-answer vector refuses use: there is no fallback.

Nothing in this module holds, stores, counts or chooses a production key. Nonce-misuse resistance is a
safety margin, not permission to reuse nonces: the public sealing functions of this package always draw a
fresh nonce themselves and accept none from the caller.
"""

from __future__ import annotations

import hmac as _hmac
import hashlib
import os

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .errors import AlgorithmUnavailable, IntegrityFailure, InvalidInput, RandomnessUnavailable

SUITE_AES_256_GCM_SIV = 0x02
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
HKDF_ZERO_SALT = bytes(32)


def _cipher(key: bytes) -> AESGCMSIV:
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise InvalidInput("key_length")
    cipher = None
    try:
        cipher = AESGCMSIV(bytes(key))
    except UnsupportedAlgorithm:
        cipher = None
    if cipher is None:
        raise AlgorithmUnavailable("aes_256_gcm_siv_unsupported")
    return cipher


def _check_nonce(nonce: bytes) -> bytes:
    if not isinstance(nonce, (bytes, bytearray)) or len(nonce) != NONCE_BYTES:
        raise InvalidInput("nonce_length")
    return bytes(nonce)


def aead_seal_with_nonce(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """Raw AES-256-GCM-SIV encryption under an explicit nonce: returns ``ciphertext || tag``.

    This is the primitive, not a format API. Format sealing functions call it only with a nonce they have
    just drawn from ``fresh_random``; the deterministic ``_seal_*_for_vectors`` helpers call it with fixed
    synthetic nonces to reproduce golden vectors. It never chooses or remembers a nonce.
    """
    if not isinstance(plaintext, (bytes, bytearray)) or not isinstance(aad, (bytes, bytearray)):
        raise InvalidInput("type")
    cipher = _cipher(key)
    checked_nonce = _check_nonce(nonce)
    sealed = None
    try:
        sealed = cipher.encrypt(checked_nonce, bytes(plaintext), bytes(aad))
    except OverflowError:
        sealed = None
    if sealed is None:
        raise InvalidInput("length")
    return sealed


def aead_open(key: bytes, nonce: bytes, ciphertext_and_tag: bytes, aad: bytes) -> bytes:
    """Authenticate, then decrypt. On any failure raises ``IntegrityFailure`` and returns nothing.

    pyca/cryptography verifies the GCM-SIV tag before returning; no partial plaintext is ever produced here.
    """
    if not isinstance(ciphertext_and_tag, (bytes, bytearray)) or len(ciphertext_and_tag) < TAG_BYTES:
        raise IntegrityFailure("ciphertext_length")
    if not isinstance(aad, (bytes, bytearray)):
        raise InvalidInput("type")
    cipher = _cipher(key)
    checked_nonce = _check_nonce(nonce)
    failure = None
    try:
        plaintext = cipher.decrypt(checked_nonce, bytes(ciphertext_and_tag), bytes(aad))
    except InvalidTag:
        failure = "authentication"
    except OverflowError:
        failure = "ciphertext_length"
    # Raised outside the handler, so the refusal carries no exception context at all.
    if failure is not None:
        raise IntegrityFailure(failure)
    return plaintext


def _hkdf(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def hkdf_sha256_32(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    """HKDF-SHA256 (RFC 5869) with a 32-byte output, as every derivation of the architecture uses."""
    for value in (ikm, salt, info):
        if not isinstance(value, (bytes, bytearray)):
            raise InvalidInput("type")
    if len(ikm) != KEY_BYTES:
        raise InvalidInput("key_length")
    return _hkdf(bytes(ikm), bytes(salt), bytes(info), KEY_BYTES)


def hmac_sha256(key: bytes, message: bytes) -> bytes:
    return _hmac.new(bytes(key), bytes(message), hashlib.sha256).digest()


def fresh_random(length: int) -> bytes:
    """``os.urandom(length)``. Any failure of the RNG refuses the operation (acceptance plan K-8)."""
    value = None
    try:
        value = os.urandom(length)
    except Exception:
        value = None
    if not isinstance(value, bytes) or len(value) != length:
        raise RandomnessUnavailable("rng")
    return value


# ---------------------------------------------------------------- known-answer self-test
# Public vectors transcribed by script from the RFC texts (tests/vectors/encryption_foundation/ holds the
# complete parsed sets and the source hashes). Kalillac's own golden vectors are checked by
# ``kalillac_encryption_foundation.self_test``.
_RFC8452_KAT = (
    # (key, nonce, aad, plaintext, ciphertext||tag): RFC 8452 Appendix C.2 vectors 1, 10 and 15; C.3 vector 1.
    ("01" + "00" * 31, "03" + "00" * 11, "", "", "07f5f4169bbf55a8400cd47ea6fd400f"),
    ("01" + "00" * 31, "03" + "00" * 11, "01", "02" + "00" * 15,
     "c91545823cc24f17dbb0e9e807d5ec17b292d28ff61189e8e49f3875ef91aff7"),
    ("01" + "00" * 31, "03" + "00" * 11, "010000000000000000000000000000000200",
     "0300000000000000000000000000000004000000",
     "43dd0163cdb48f9fe3212bf61b201976067f342bb879ad976d8242acc188ab59cabfe307"),
    ("00" * 32, "00" * 12, "", "00" * 16 + "4db923dc793ee6497c76dcc03a98e108",
     "f3f80f2cf0cb2dd9c5984fcda908456cc537703b5ba70324a6793a7bf218d3eaffffffff000000000000000000000000"),
)
_RFC5869_KAT = (
    # (ikm, salt, info, length, okm): RFC 5869 Appendix A.1 and A.3.
    ("0b" * 22, "000102030405060708090a0b0c", "f0f1f2f3f4f5f6f7f8f9", 42,
     "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865"),
    ("0b" * 22, "", "", 42,
     "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8"),
)
_RFC4231_KAT = (
    # (key, data, hmac_sha256): RFC 4231 test case 2.
    ("4a656665", "7768617420646f2079612077616e7420666f72206e6f7468696e673f",
     "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"),
)


def primitive_self_test() -> None:
    """Run the public known-answer vectors through this module's own wrappers.

    Raises ``AlgorithmUnavailable`` on any mismatch or when GCM-SIV is unsupported. The architecture
    requires this at process start; wiring it into a process start is integration and is not done here.
    """
    try:
        for key, nonce, aad, plaintext, expected in _RFC8452_KAT:
            k, n, a, p = (bytes.fromhex(x) for x in (key, nonce, aad, plaintext))
            sealed = aead_seal_with_nonce(k, n, p, a)
            if sealed.hex() != expected or aead_open(k, n, sealed, a) != p:
                raise AlgorithmUnavailable("kat_aes_256_gcm_siv")
            damaged = bytearray(sealed)
            damaged[-1] ^= 0x01
            try:
                aead_open(k, n, bytes(damaged), a)
            except IntegrityFailure:
                pass
            else:
                raise AlgorithmUnavailable("kat_aes_256_gcm_siv_tamper")
        for ikm, salt, info, length, okm in _RFC5869_KAT:
            if _hkdf(bytes.fromhex(ikm), bytes.fromhex(salt), bytes.fromhex(info), length).hex() != okm:
                raise AlgorithmUnavailable("kat_hkdf_sha256")
        for key, data, mac in _RFC4231_KAT:
            if hmac_sha256(bytes.fromhex(key), bytes.fromhex(data)).hex() != mac:
                raise AlgorithmUnavailable("kat_hmac_sha256")
    except AlgorithmUnavailable:
        raise
    except Exception:
        raise AlgorithmUnavailable("kat_error") from None

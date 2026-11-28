"""Independent reference implementation for the encryption-foundation golden vectors. TEST CODE ONLY.

It shares no code with ``kalillac_encryption_foundation`` and does not use pyca/cryptography or OpenSSL:

* AES-256 encryption from FIPS-197, with the S-box *computed* (multiplicative inverse in GF(2^8) followed by
  the affine transform) rather than transcribed;
* POLYVAL and AEAD_AES_256_GCM_SIV from RFC 8452 §3-§5 (key derivation, POLYVAL, tag, CTR with a 32-bit
  little-endian counter that wraps);
* HKDF-SHA256 (RFC 5869) and HMAC from the Python standard library;
* the KR3, KF2, wrap, AAD and HKDF-info layouts written directly from the specification tables.

It is slow and not constant-time: never use it outside tests. Both this module and the package were written
by the same author, so agreement between them is not the "second maintained implementation" cross-check of
the acceptance plan (K-3); it is validated here against RFC 8452 Appendix C and Wycheproof instead.
"""

from __future__ import annotations

import hashlib
import hmac

# ---------------------------------------------------------------- AES-256 (FIPS-197), encryption only


def _gmul(a: int, b: int) -> int:
    product = 0
    for _ in range(8):
        if b & 1:
            product ^= a
        a = ((a << 1) ^ 0x11B) if a & 0x80 else (a << 1)
        b >>= 1
    return product & 0xFF


def _build_sbox() -> list[int]:
    inverse = [0] * 256
    for x in range(1, 256):
        for y in range(1, 256):
            if _gmul(x, y) == 1:
                inverse[x] = y
                break
    box = []
    for x in range(256):
        b = inverse[x]
        s = b
        for shift in range(1, 5):
            s ^= ((b << shift) | (b >> (8 - shift))) & 0xFF
        box.append(s ^ 0x63)
    return box


SBOX = _build_sbox()


def _expand_key_256(key: bytes) -> list[list[int]]:
    assert len(key) == 32
    words = [list(key[4 * i:4 * i + 4]) for i in range(8)]
    rcon = 1
    for i in range(8, 60):
        temp = list(words[i - 1])
        if i % 8 == 0:
            temp = temp[1:] + temp[:1]
            temp = [SBOX[t] for t in temp]
            temp[0] ^= rcon
            rcon = _gmul(rcon, 2)
        elif i % 8 == 4:
            temp = [SBOX[t] for t in temp]
        words.append([words[i - 8][j] ^ temp[j] for j in range(4)])
    return [sum(words[4 * r:4 * r + 4], []) for r in range(15)]


def aes256_encrypt_block(key: bytes, block: bytes, round_keys: list[list[int]] | None = None) -> bytes:
    round_keys = round_keys or _expand_key_256(key)
    state = [block[i] ^ round_keys[0][i] for i in range(16)]  # column-major: state[r + 4c]
    for rnd in range(1, 15):
        state = [SBOX[b] for b in state]
        state = [state[(r + 4 * ((c + r) % 4))] for c in range(4) for r in range(4)]  # ShiftRows
        if rnd != 14:
            mixed = []
            for c in range(4):
                a = state[4 * c:4 * c + 4]
                mixed += [_gmul(a[0], 2) ^ _gmul(a[1], 3) ^ a[2] ^ a[3],
                          a[0] ^ _gmul(a[1], 2) ^ _gmul(a[2], 3) ^ a[3],
                          a[0] ^ a[1] ^ _gmul(a[2], 2) ^ _gmul(a[3], 3),
                          _gmul(a[0], 3) ^ a[1] ^ a[2] ^ _gmul(a[3], 2)]
            state = mixed
        state = [state[i] ^ round_keys[rnd][i] for i in range(16)]
    return bytes(state)


class _Aes256:
    """Caches the key schedule for repeated blocks under one key."""

    def __init__(self, key: bytes) -> None:
        self.key = key
        self.round_keys = _expand_key_256(key)

    def block(self, data: bytes) -> bytes:
        return aes256_encrypt_block(self.key, data, self.round_keys)


# ---------------------------------------------------------------- POLYVAL and AES-256-GCM-SIV (RFC 8452)

_POLY = (1 << 128) | (1 << 127) | (1 << 126) | (1 << 121) | 1
_X_INV_128 = (1 << 127) | (1 << 124) | (1 << 121) | (1 << 114) | 1  # x^-128, RFC 8452 §3


def _field_mul(a: int, b: int) -> int:
    product = 0
    while b:
        if b & 1:
            product ^= a
        b >>= 1
        a <<= 1
    for bit in range(product.bit_length() - 1, 127, -1):
        if product >> bit & 1:
            product ^= _POLY << (bit - 128)
    return product


def _dot(a: int, b: int) -> int:
    return _field_mul(_field_mul(a, b), _X_INV_128)


def polyval(h: bytes, data: bytes) -> bytes:
    assert len(data) % 16 == 0
    hv, s = int.from_bytes(h, "little"), 0
    for i in range(0, len(data), 16):
        s = _dot(s ^ int.from_bytes(data[i:i + 16], "little"), hv)
    return s.to_bytes(16, "little")


def _pad16(data: bytes) -> bytes:
    return data + bytes(-len(data) % 16)


def gcm_siv_derive_keys(key: bytes, nonce: bytes) -> tuple[bytes, bytes]:
    aes = _Aes256(key)
    halves = [aes.block(i.to_bytes(4, "little") + nonce)[:8] for i in range(6)]
    return b"".join(halves[0:2]), b"".join(halves[2:6])


def _ctr(enc_key: bytes, tag: bytes, data: bytes) -> bytes:
    aes = _Aes256(enc_key)
    counter = bytearray(tag)
    counter[15] |= 0x80
    out = bytearray()
    for i in range(0, len(data), 16):
        stream = aes.block(bytes(counter))
        out += bytes(x ^ y for x, y in zip(data[i:i + 16], stream))
        value = (int.from_bytes(counter[0:4], "little") + 1) & 0xFFFFFFFF
        counter[0:4] = value.to_bytes(4, "little")
    return bytes(out)


def _tag(auth_key: bytes, enc_key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    lengths = (len(aad) * 8).to_bytes(8, "little") + (len(plaintext) * 8).to_bytes(8, "little")
    s = bytearray(polyval(auth_key, _pad16(aad) + _pad16(plaintext) + lengths))
    for i in range(12):
        s[i] ^= nonce[i]
    s[15] &= 0x7F
    return _Aes256(enc_key).block(bytes(s))


def gcm_siv_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    assert len(key) == 32 and len(nonce) == 12
    auth_key, enc_key = gcm_siv_derive_keys(key, nonce)
    tag = _tag(auth_key, enc_key, nonce, plaintext, aad)
    return _ctr(enc_key, tag, plaintext) + tag


def gcm_siv_decrypt(key: bytes, nonce: bytes, sealed: bytes, aad: bytes) -> bytes | None:
    """Returns None (and no plaintext) when the tag does not verify."""
    if len(sealed) < 16:
        return None
    auth_key, enc_key = gcm_siv_derive_keys(key, nonce)
    body, tag = sealed[:-16], sealed[-16:]
    candidate = _ctr(enc_key, tag, body)
    if not hmac.compare_digest(_tag(auth_key, enc_key, nonce, candidate, aad), tag):
        return None
    return candidate


# ---------------------------------------------------------------- HKDF-SHA256 (RFC 5869), stdlib only


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt if salt else bytes(32), ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes((counter,)), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


# ---------------------------------------------------------------- Kalillac layouts, from the spec tables

ZERO32 = bytes(32)


def be(value: int, width: int) -> bytes:
    return value.to_bytes(width, "big")


def record_key(dek, deployment, account, dek_version, epoch):
    return hkdf_sha256(dek, ZERO32, b"kalillac/v3/record\x00" + deployment + account + be(dek_version, 4) + epoch)


def file_master(dek, deployment, account, dek_version):
    return hkdf_sha256(dek, ZERO32, b"kalillac/v2/file\x00" + deployment + account + be(dek_version, 4))


def file_key(master, file_id16, dek_version, generation):
    return hkdf_sha256(master, generation, b"kalillac/v2/file-key\x00" + file_id16 + be(dek_version, 4))


def wrap_key(kek, deployment, kek_version: str, epoch):
    kv = kek_version.encode("ascii")
    return hkdf_sha256(kek, ZERO32, b"kalillac/v3/kek-wrap\x00" + deployment + bytes((len(kv),)) + kv + epoch)


def check_key(kek, deployment, kek_version: str):
    kv = kek_version.encode("ascii")
    return hkdf_sha256(kek, ZERO32, b"kalillac/v2/kek-check\x00" + deployment + bytes((len(kv),)) + kv)


def kcv(kek, deployment, kek_version):
    return hmac.new(check_key(kek, deployment, kek_version), b"kalillac/v2/kcv", hashlib.sha256).digest()[:16]


# Context layouts, correction ENCRYPTION_ARCHITECTURE.md §4 (written independently of the package table).
def context_bytes(purpose_code: int, c: dict) -> bytes:
    if purpose_code in (0x0101, 0x0102):
        return c["space_id"]
    if purpose_code == 0x0201:
        return c["conversation_id"]
    if purpose_code == 0x0301:
        return c["conversation_id"] + c["message_id"] + be(c["seq"], 4) + bytes((c["role"],))
    if purpose_code == 0x0302:
        return c["conversation_id"] + c["message_id"] + c["client_request_id"]
    if purpose_code == 0x0401:
        return c["message_id"] + bytes((c["position"], c["kind"])) + c["file_id"]
    if purpose_code in (0x0501, 0x0502, 0x0503):
        return c["conversation_id"] + c["operation_id"] + c["client_request_id"]
    if purpose_code == 0x0601:
        return b""
    if purpose_code == 0x0701:
        return c["file_id"] + c["generation"]
    raise KeyError(purpose_code)


def kr3_aad(dek_version: int, purpose_code: int, context: dict) -> bytes:
    return bytes((0x03, 0x02)) + be(dek_version, 4) + be(purpose_code, 2) + context_bytes(purpose_code, context)


def kr3_seal(key: bytes, dek_version: int, epoch: bytes, nonce: bytes, purpose_code: int, context: dict,
             plaintext: bytes) -> bytes:
    aad = kr3_aad(dek_version, purpose_code, context)
    return bytes((0x03, 0x02)) + be(dek_version, 4) + epoch + nonce + gcm_siv_encrypt(key, nonce, plaintext, aad)


def kf2_header(dek_version: int, generation: bytes, nonce: bytes, length: int) -> bytes:
    return b"KLF2" + bytes((0x02,)) + be(dek_version, 4) + generation + nonce + be(length, 8)


def kf2_seal(master: bytes, file_id16: bytes, dek_version: int, generation: bytes, nonce: bytes,
             plaintext: bytes) -> bytes:
    header = kf2_header(dek_version, generation, nonce, len(plaintext))
    aad = header + be(0x0801, 2) + file_id16
    return header + gcm_siv_encrypt(file_key(master, file_id16, dek_version, generation), nonce, plaintext, aad)


def wrap_aad(account: bytes, dek_version: int) -> bytes:
    return bytes((0x02, 0x02)) + bytes(4) + be(0x0A01, 2) + account + be(dek_version, 4)


def file_ref_meta(filename: str, media_type: str) -> bytes:
    name, media = filename.encode("utf-8"), media_type.encode("ascii")
    return be(len(name), 2) + name + bytes((len(media),)) + media

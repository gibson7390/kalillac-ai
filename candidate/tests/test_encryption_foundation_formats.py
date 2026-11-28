"""Encryption foundation: format conformance, strict rejection, binding and fail-closed behaviour.

Covers acceptance-plan K-4..K-9 for the isolated layer: AAD lengths and injectivity, bounds round trips,
tampering, truncation, appended bytes, invalid versions, malformed lengths, wrong keys and identities,
purpose separation, RNG failure, nonce freshness, nonce-repetition behaviour and the absence of any partial
plaintext on failure. Synthetic keys and identifiers only.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import os

import pytest

import kalillac_encryption_foundation as ef
from kalillac_encryption_foundation import kf2, kr3, primitives, purposes, wrap
from kalillac_encryption_foundation.keys import derive_check_key
from kalillac_encryption_foundation.purposes import FileReferenceMeta

import encryption_foundation_reference as ref


def _k(label: str) -> bytes:
    return hashlib.sha256(f"KALILLAC SYNTHETIC TEST KEY - NOT A REAL KEY - formats {label}".encode()).digest()


DEP, DEP2 = b"TEST-DEPLOYMENT1", b"TEST-DEPLOYMENT2"
ACCT, ACCT2 = b"TEST-ACCOUNT-001", b"TEST-ACCOUNT-002"
DEK, DEK2, KEK, KEK2 = _k("dek"), _k("dek2"), _k("kek"), _k("kek2")
EPOCH, EPOCH2 = b"TEST-EPOCH-00001", b"TEST-EPOCH-00002"
CONV, CONV2, MSG, OP, CRID, SPACE = (b"TEST-CONVERSATN1", b"TEST-CONVERSATN2", b"TEST-MESSAGE-001",
                                     b"TEST-OPERATION01", b"TEST-CLIENT-REQ1", b"TEST-SPACE-ID-01")
FILE_ID16, FILE_ID16_2 = b"TEST-FILE-ID-001", b"TEST-FILE-ID-002"
FILE_ID = base64.urlsafe_b64encode(FILE_ID16).decode().rstrip("=")
FILE_ID_2 = base64.urlsafe_b64encode(FILE_ID16_2).decode().rstrip("=")
GEN = b"TEST-GENERATION1"
SECRET = "SYNTHETIC-PLAINTEXT-MARKER"
U, A = ef.ROLE_USER, ef.ROLE_ASSISTANT

CONTEXTS = {
    0x0101: {"space_id": SPACE}, 0x0102: {"space_id": SPACE}, 0x0201: {"conversation_id": CONV},
    0x0301: {"conversation_id": CONV, "message_id": MSG, "seq": 7, "role": U},
    0x0302: {"conversation_id": CONV, "message_id": MSG, "client_request_id": CRID},
    0x0401: {"message_id": MSG, "position": 3, "kind": ef.KIND_ATTACHED, "file_id": FILE_ID},
    0x0501: {"conversation_id": CONV, "operation_id": OP, "client_request_id": CRID},
    0x0502: {"conversation_id": CONV, "operation_id": OP, "client_request_id": CRID},
    0x0503: {"conversation_id": CONV, "operation_id": OP, "client_request_id": CRID},
    0x0601: {}, 0x0701: {"file_id": FILE_ID, "generation": GEN},
}
SAMPLE = {0x0101: "Space", 0x0102: "Instructions", 0x0201: "Title", 0x0301: SECRET, 0x0302: bytes(range(32)),
          0x0401: FileReferenceMeta("a.pdf", "application/pdf"), 0x0501: SECRET, 0x0502: "[]",
          0x0503: bytes(range(32, 64)), 0x0601: "Name", 0x0701: b"{}"}


def rkey(dek=DEK, dep=DEP, acct=ACCT, version=1, epoch=EPOCH):
    return ef.derive_record_key(dek, dep, acct, version, epoch)


def sealed(purpose=0x0301, value=SECRET, context=None, key=None):
    return ef.seal_record(key or rkey(), purpose, CONTEXTS[purpose] if context is None else context, value)


def assert_clean_refusal(excinfo, *markers):
    """A refusal carries only a short code: no chained or contextual exception, no plaintext."""
    exc = excinfo.value
    assert exc.__cause__ is None and exc.__context__ is None
    assert isinstance(exc.code, str) and len(exc.code) < 40 and exc.args == (exc.code,)
    for marker in (SECRET, *markers):
        assert marker not in repr(exc.args)


def ref_kr3(purpose, context, plaintext: bytes, key=None, version=1, epoch=EPOCH):
    """Craft an *authentic* KR3 with arbitrary plaintext bytes through the independent reference."""
    ctx = dict(context)
    if "file_id" in ctx:
        ctx["file_id"] = base64.urlsafe_b64decode(ctx["file_id"] + "==")
    return ref.kr3_seal((key or rkey(version=version, epoch=epoch)).material, version, epoch,
                        b"TEST-NONCE99", purpose, ctx, plaintext)


# ---------------------------------------------------------------- normative AAD (K-4)

EXPECTED_AAD = {0x0101: 24, 0x0102: 24, 0x0201: 24, 0x0301: 45, 0x0302: 56, 0x0401: 42, 0x0501: 56, 0x0502: 56,
                0x0503: 56, 0x0601: 8, 0x0701: 40}


def test_purpose_table_and_aad_lengths_match_the_specification():
    assert set(ef.PURPOSES) == set(EXPECTED_AAD)
    for code, length in EXPECTED_AAD.items():
        p = ef.purpose(code)
        aad = purposes.record_aad(bytes((3, 2, 0, 0, 0, 1)), p, CONTEXTS[code])
        assert len(aad) == p.aad_bytes == length < 64
        assert aad[:6] == bytes((3, 2, 0, 0, 0, 1)) and aad[6:8] == code.to_bytes(2, "big")
    assert kf2.AAD_BYTES == 63 and wrap.WRAP_AAD_BYTES == 28 and len(wrap.wrap_aad(ACCT, 1)) == 28
    assert max([*EXPECTED_AAD.values(), 63, 28]) == 63


def test_aad_layout_is_byte_exact_and_injective():
    header = bytes((3, 2, 0, 0, 0, 9))
    aad = purposes.record_aad(header, ef.purpose(0x0301), CONTEXTS[0x0301])
    assert aad == header + b"\x03\x01" + CONV + MSG + (7).to_bytes(4, "big") + b"\x55"
    aad = purposes.record_aad(header, ef.purpose(0x0401), CONTEXTS[0x0401])
    assert aad == header + b"\x04\x01" + MSG + b"\x03" + b"\x61" + FILE_ID16
    seen = {}
    variants = []
    for code in EXPECTED_AAD:
        variants.append((code, CONTEXTS[code]))
    swapped = dict(CONTEXTS[0x0302], conversation_id=MSG, message_id=CONV)  # field permutation
    variants += [(0x0302, swapped), (0x0301, dict(CONTEXTS[0x0301], seq=8)),
                 (0x0301, dict(CONTEXTS[0x0301], role=A)), (0x0401, dict(CONTEXTS[0x0401], position=4)),
                 (0x0401, dict(CONTEXTS[0x0401], kind=ef.KIND_CREATED)), (0x0201, {"conversation_id": CONV2})]
    for code, ctx in variants:
        aad = purposes.record_aad(header, ef.purpose(code), ctx)
        assert aad not in seen, (code, seen.get(aad))
        seen[aad] = code
    for _ in range(500):
        ctx = {"conversation_id": os.urandom(16), "message_id": os.urandom(16), "seq": int.from_bytes(os.urandom(4), "big"),
               "role": U}
        aad = purposes.record_aad(header, ef.purpose(0x0301), ctx)
        assert aad not in seen
        seen[aad] = 0x0301


@pytest.mark.parametrize("context", [
    {"conversation_id": CONV, "message_id": MSG, "seq": 7},                                   # missing
    dict(CONTEXTS[0x0301], extra=b"x"),                                                       # extra
    dict(CONTEXTS[0x0301], conversation_id="5445535-uuid-string"),                            # not bytes/UUID
    dict(CONTEXTS[0x0301], conversation_id=CONV[:15]),                                        # short UUID
    dict(CONTEXTS[0x0301], seq=-1), dict(CONTEXTS[0x0301], seq=1 << 32), dict(CONTEXTS[0x0301], seq=True),
    dict(CONTEXTS[0x0301], role=0x42), dict(CONTEXTS[0x0301], role="U"),
])
def test_malformed_message_contexts_are_refused_before_encryption(context):
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(rkey(), 0x0301, context, SECRET)


@pytest.mark.parametrize("file_id", ["", FILE_ID[:21], FILE_ID + "A", FILE_ID + "==", FILE_ID[:21] + "+",
                                     FILE_ID[:21] + "/", FILE_ID[:21] + "B", FILE_ID[:20] + "\n" + FILE_ID[21],
                                     FILE_ID16])
def test_non_canonical_file_ids_are_refused(file_id):
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(rkey(), 0x0401, dict(CONTEXTS[0x0401], file_id=file_id), SAMPLE[0x0401])
    master = ef.derive_file_master(DEK, DEP, ACCT, 1)
    with pytest.raises(ef.InvalidInput):
        ef.seal_file(master, file_id, b"x")


def test_canonical_file_id_round_trip():
    from kalillac_encryption_foundation.encoding import file_id_bytes, file_id_text
    for _ in range(200):
        raw = os.urandom(16)
        assert file_id_bytes(file_id_text(raw)) == raw and len(file_id_text(raw)) == 22


@pytest.mark.parametrize("field,value", [("position", 256), ("position", -1), ("kind", 0x62), ("generation", GEN[:15])])
def test_malformed_file_contexts_are_refused(field, value):
    code = 0x0701 if field == "generation" else 0x0401
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(rkey(), code, dict(CONTEXTS[code], **{field: value}), SAMPLE[code])


# ---------------------------------------------------------------- bounds round trips (K-5)

FOUR = "\U0001F9EA"  # a 4-byte UTF-8 character
TEXT_BOUNDS = [  # (purpose, context override, min chars, max chars, max bytes)
    (0x0101, None, 1, 80, 320), (0x0102, None, 0, 8_000, 32_000), (0x0201, None, 1, 120, 480),
    (0x0301, {"role": U}, 0, 4_000, 16_000), (0x0301, {"role": A}, 0, 24_000, 96_000),
    (0x0501, None, 1, 24_000, 96_000), (0x0601, None, 1, 32, 128),
]


@pytest.mark.parametrize("code,override,lo,hi,max_bytes", TEXT_BOUNDS)
def test_text_purposes_round_trip_at_their_bounds(code, override, lo, hi, max_bytes):
    context = dict(CONTEXTS[code], **(override or {}))
    key = rkey()
    for value in {"x" * lo, "x" * hi, FOUR * hi}:
        blob = ef.seal_record(key, code, context, value)
        assert len(blob) == 50 + len(value.encode())
        assert ef.open_record(blob, key, code, context) == value
    assert len((FOUR * hi).encode()) == max_bytes
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(key, code, context, "x" * (hi + 1))
    if lo:
        with pytest.raises(ef.InvalidInput):
            ef.seal_record(key, code, context, "x" * (lo - 1))
    # An authentic ciphertext whose decrypted value breaks the character limit is an IntegrityFailure.
    blob = ref_kr3(code, context, b"x" * (hi + 1)) if hi + 1 <= ef.purpose(code).max_plaintext_bytes else None
    if blob is not None:
        with pytest.raises(ef.IntegrityFailure) as excinfo:
            ef.open_record(blob, key, code, context)
        assert_clean_refusal(excinfo)


def test_operation_file_list_bounds():
    context, key = CONTEXTS[0x0502], rkey()
    for value in ("[]", "[" + "x" * 7_998 + "]", "[" + FOUR * 7_998 + "]"):
        assert ef.open_record(ef.seal_record(key, 0x0502, context, value), key, 0x0502, context) == value
    for value in ("[", "", "[" + "x" * 7_999 + "]"):
        with pytest.raises(ef.InvalidInput):
            ef.seal_record(key, 0x0502, context, value)


def test_role_bound_limits_follow_the_authenticated_role():
    key = rkey()
    user, assistant = dict(CONTEXTS[0x0301], role=U), dict(CONTEXTS[0x0301], role=A)
    long = "y" * 4_001
    blob = ef.seal_record(key, 0x0301, assistant, long)
    assert ef.open_record(blob, key, 0x0301, assistant) == long
    with pytest.raises(ef.IntegrityFailure):  # relabelled as a user row: the AAD no longer matches
        ef.open_record(blob, key, 0x0301, user)
    with pytest.raises(ef.IntegrityFailure) as excinfo:  # authentic user row breaking the user limit
        ef.open_record(ref_kr3(0x0301, user, long.encode()), key, 0x0301, user)
    assert_clean_refusal(excinfo)
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(key, 0x0301, user, long)


def test_receipt_digests_are_exactly_32_bytes_and_82_byte_ciphertexts():
    key = rkey()
    for code in (0x0302, 0x0503):
        digest = hashlib.sha256(b"synthetic").digest()
        blob = ef.seal_record(key, code, CONTEXTS[code], digest)
        assert len(blob) == 82 and ef.open_record(blob, key, code, CONTEXTS[code]) == digest
        for bad in (digest[:31], digest + b"\x00", digest.hex()):
            with pytest.raises(ef.InvalidInput):
                ef.seal_record(key, code, CONTEXTS[code], bad)
        for raw in (digest[:31], digest + b"\x00"):
            with pytest.raises(ef.IntegrityFailure):  # refused by length before decryption
                ef.open_record(ref_kr3(code, CONTEXTS[code], raw), key, code, CONTEXTS[code])


def test_file_reference_meta_codec_bounds_and_strictness():
    key, context = rkey(), CONTEXTS[0x0401]
    widest = FileReferenceMeta(FOUR * 255, "m" * 127)
    blob = ef.seal_record(key, 0x0401, context, widest)
    assert len(blob) == 50 + 1_150 and ef.open_record(blob, key, 0x0401, context) == widest
    smallest = FileReferenceMeta("a", "b")
    assert len(ef.seal_record(key, 0x0401, context, smallest)) == 50 + 5
    for bad in (FileReferenceMeta("", "b"), FileReferenceMeta("a" * 256, "b"), FileReferenceMeta("a", ""),
                FileReferenceMeta("a", "b" * 128), FileReferenceMeta("a", "téxt/plain"), ("a", "b")):
        with pytest.raises(ef.InvalidInput):
            ef.seal_record(key, 0x0401, context, bad)
    good = ref.file_ref_meta("a.pdf", "application/pdf")
    for raw in (good + b"\x00", good[:-1], b"\x00\x05a.pdf", (6).to_bytes(2, "big") + b"a.pdf\x0fapplication/pdf",
                b"\x00\x02\xc3\x28" + b"\x01b", b"\x00\x01a\x01\xc3", b"\x00\x00\x01b"):
        if not 5 <= len(raw) <= 1_150:
            continue
        with pytest.raises(ef.IntegrityFailure) as excinfo:
            ef.open_record(ref_kr3(0x0401, context, raw), key, 0x0401, context)
        assert_clean_refusal(excinfo)


def test_invalid_utf8_inside_authentic_plaintext_is_refused_without_context():
    key, context = rkey(), CONTEXTS[0x0501]
    for raw in (b"\xff", b"ok\xc3", b"\xed\xa0\x80", b"\xc0\xaf", SECRET.encode() + b"\x80"):
        with pytest.raises(ef.IntegrityFailure) as excinfo:
            ef.open_record(ref_kr3(0x0501, context, raw), key, 0x0501, context)
        assert excinfo.value.code == "utf8"
        assert_clean_refusal(excinfo)


def test_unencodable_text_is_refused_on_sealing():
    with pytest.raises(ef.InvalidInput) as excinfo:
        ef.seal_record(rkey(), 0x0501, CONTEXTS[0x0501], SECRET + "\ud800")
    assert excinfo.value.__context__ is None


def test_file_store_meta_is_opaque_bytes_with_the_stated_maximum():
    key, context = rkey(), CONTEXTS[0x0701]
    for value in (b"", b"{}", b"x" * 4_096):
        assert ef.open_record(ef.seal_record(key, 0x0701, context, value), key, 0x0701, context) == value
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(key, 0x0701, context, b"x" * 4_097)
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(key, 0x0701, context, "text")


# ---------------------------------------------------------------- KR3 structure, tampering, wrong keys (K-6, K-7)

def test_kr3_layout():
    key = rkey(version=258, epoch=EPOCH2)
    blob = ef.seal_record(key, 0x0601, {}, "Name")
    assert blob[0] == 0x03 and blob[1] == 0x02 and blob[2:6] == (258).to_bytes(4, "big") and blob[6:22] == EPOCH2
    assert len(blob) == 50 + 4 and len(ef.seal_record(key, 0x0102, CONTEXTS[0x0102], "")) == 50


def test_every_single_byte_modification_of_a_kr3_is_refused():
    key, blob = rkey(), sealed()
    for offset in range(len(blob)):
        for flip in (0x01, 0x80):
            damaged = bytearray(blob)
            damaged[offset] ^= flip
            with pytest.raises((ef.IntegrityFailure, ef.UnsupportedFormat)) as excinfo:
                ef.open_record(bytes(damaged), key, 0x0301, CONTEXTS[0x0301])
            assert_clean_refusal(excinfo)
            if offset < 2:
                assert isinstance(excinfo.value, ef.UnsupportedFormat)


def test_every_truncation_and_appended_byte_of_a_kr3_is_refused():
    key = rkey()
    for code in (0x0301, 0x0302, 0x0601):
        blob = sealed(code, SAMPLE[code])
        for length in range(len(blob)):
            with pytest.raises((ef.IntegrityFailure, ef.UnsupportedFormat)) as excinfo:
                ef.open_record(blob[:length], key, code, CONTEXTS[code])
            assert_clean_refusal(excinfo)
        for extra in (b"\x00", b"\x00" * 16):
            with pytest.raises(ef.IntegrityFailure) as excinfo:
                ef.open_record(blob + extra, key, code, CONTEXTS[code])
            assert_clean_refusal(excinfo)


def test_kr3_length_limits_are_checked_before_decryption():
    p = ef.purpose(0x0101)
    with pytest.raises(ef.IntegrityFailure, match="length_short"):
        ef.parse_kr3(bytes((3, 2)) + bytes(48), 0x0101)   # 50 bytes: below the name minimum of 51
    with pytest.raises(ef.IntegrityFailure, match="length_long"):
        ef.parse_kr3(bytes((3, 2)) + bytes(48 + p.max_plaintext_bytes + 1), 0x0101)
    with pytest.raises(ef.IntegrityFailure, match="length_long"):
        ef.parse_kr3(b"\x03\x02" + b"\x00" * (10 * 1024 * 1024), 0x0301)
    with pytest.raises(ef.IntegrityFailure):
        ef.parse_kr3("030200000001", 0x0301)


@pytest.mark.parametrize("fmt", [b for b in range(256) if b != 0x03])
def test_kr3_unknown_formats_are_unsupported(fmt):
    blob = bytearray(sealed())
    blob[0] = fmt  # includes 0x02 (the superseded KR2) and 0x00
    with pytest.raises(ef.UnsupportedFormat, match="format"):
        ef.open_record(bytes(blob), rkey(), 0x0301, CONTEXTS[0x0301])


@pytest.mark.parametrize("suite", [0x00, 0x01, 0x03, 0xFF])
def test_kr3_unknown_suites_are_unsupported(suite):
    blob = bytearray(sealed())
    blob[1] = suite
    with pytest.raises(ef.UnsupportedFormat, match="suite"):
        ef.open_record(bytes(blob), rkey(), 0x0301, CONTEXTS[0x0301])


def test_kr3_zero_dek_version_is_refused():
    blob = bytearray(sealed())
    blob[2:6] = bytes(4)
    with pytest.raises(ef.IntegrityFailure, match="dek_version"):
        ef.parse_kr3(bytes(blob), 0x0301)
    with pytest.raises(ef.InvalidInput):
        ef.derive_record_key(DEK, DEP, ACCT, 0, EPOCH)


@pytest.mark.parametrize("wrong", ["dek", "deployment", "account", "version", "epoch"])
def test_kr3_wrong_key_or_identity_is_refused(wrong):
    blob = sealed()
    args = dict(dek=DEK, dep=DEP, acct=ACCT, version=1, epoch=EPOCH)
    args.update({"dek": {"dek": DEK2}, "deployment": {"dep": DEP2}, "account": {"acct": ACCT2},
                 "version": {"version": 2}, "epoch": {"epoch": EPOCH2}}[wrong])
    with pytest.raises(ef.IntegrityFailure) as excinfo:
        ef.open_record(blob, rkey(**args), 0x0301, CONTEXTS[0x0301])
    assert_clean_refusal(excinfo)
    if wrong in ("dek", "deployment", "account"):
        with pytest.raises(ef.IntegrityFailure):
            ef.open_record_with_dek(blob, args["dek"], args["dep"], args["acct"], 0x0301, CONTEXTS[0x0301])


def test_kr3_header_version_or_epoch_rewritten_with_a_matching_key_still_fails():
    """Rewriting the header and deriving the key it now names cannot authenticate the old ciphertext."""
    blob = bytearray(sealed())
    blob[2:6] = (2).to_bytes(4, "big")
    with pytest.raises(ef.IntegrityFailure):
        ef.open_record_with_dek(bytes(blob), DEK, DEP, ACCT, 0x0301, CONTEXTS[0x0301])
    blob = bytearray(sealed())
    blob[6:22] = EPOCH2
    with pytest.raises(ef.IntegrityFailure):
        ef.open_record_with_dek(bytes(blob), DEK, DEP, ACCT, 0x0301, CONTEXTS[0x0301])


@pytest.mark.parametrize("field,value", [("conversation_id", CONV2), ("message_id", CONV2), ("seq", 8),
                                         ("role", A)])
def test_kr3_context_binding(field, value):
    with pytest.raises(ef.IntegrityFailure):
        ef.open_record(sealed(), rkey(), 0x0301, dict(CONTEXTS[0x0301], **{field: value}))


@pytest.mark.parametrize("sealed_as,opened_as", [(0x0101, 0x0102), (0x0102, 0x0101), (0x0501, 0x0502),
                                                 (0x0502, 0x0501), (0x0302, 0x0503), (0x0503, 0x0302)])
def test_kr3_purpose_separation_with_identical_context_bytes(sealed_as, opened_as):
    value = {0x0101: "Name", 0x0102: "Name", 0x0501: "[]", 0x0502: "[]",
             0x0302: bytes(32), 0x0503: bytes(32)}[sealed_as]
    blob = ef.seal_record(rkey(), sealed_as, CONTEXTS[sealed_as], value)
    # Same field values in the same positions, so only the purpose code differs in the AAD.
    sealed_fields = [CONTEXTS[sealed_as][name] for name, _ in ef.purpose(sealed_as).context]
    opened_context = {name: v for (name, _), v in zip(ef.purpose(opened_as).context, sealed_fields)}
    assert purposes.encode_context(ef.purpose(sealed_as), CONTEXTS[sealed_as]) == \
        purposes.encode_context(ef.purpose(opened_as), opened_context)
    with pytest.raises(ef.IntegrityFailure):
        ef.open_record(blob, rkey(), opened_as, opened_context)


def test_unknown_purposes_are_unsupported():
    for code in (0x0000, 0x0103, 0x0801, 0x0A01, 0xFFFF, "0x0101"):
        with pytest.raises(ef.UnsupportedFormat):
            ef.seal_record(rkey(), code, {}, "x")
        with pytest.raises(ef.UnsupportedFormat):
            ef.parse_kr3(sealed(), code)


# ---------------------------------------------------------------- KF2

def master(dek=DEK, dep=DEP, acct=ACCT, version=1):
    return ef.derive_file_master(dek, dep, acct, version)


def kf2_blob(body=b"synthetic file body", **kw):
    return ef.seal_file(master(**kw), FILE_ID, body)


def generation_of(blob):
    return ef.parse_kf2_header(blob, len(blob)).generation


def test_kf2_layout_and_round_trip_at_the_bounds():
    m = master(version=5)
    for body in (b"\x00", os.urandom(1_000), os.urandom(kf2.MAX_PLAINTEXT_BYTES)):
        blob = ef.seal_file(m, FILE_ID, body)
        assert len(blob) == 61 + len(body) and blob[:4] == b"KLF2" and blob[4] == 0x02
        assert blob[5:9] == (5).to_bytes(4, "big") and int.from_bytes(blob[37:45], "big") == len(body)
        assert ef.open_file(blob, m, FILE_ID, expected_generation=blob[9:25]) == body
    for body in (b"", b"x" * (kf2.MAX_PLAINTEXT_BYTES + 1), "text"):
        with pytest.raises(ef.InvalidInput):
            ef.seal_file(m, FILE_ID, body)
    assert kf2.MAX_TOTAL_BYTES == 10_485_821 and kf2.MIN_TOTAL_BYTES == 62


def test_kf2_size_is_validated_before_any_body_is_needed():
    for size in (-1, 0, 61, kf2.MAX_TOTAL_BYTES + 1, 1 << 64):
        with pytest.raises(ef.IntegrityFailure):
            ef.check_kf2_size(size)
    blob = kf2_blob()
    header = blob[:45]
    assert ef.parse_kf2_header(header, len(blob)).plaintext_length == len(blob) - 61
    for claimed in (len(blob) - 1, len(blob) + 1, kf2.MAX_TOTAL_BYTES):
        with pytest.raises(ef.IntegrityFailure):
            ef.parse_kf2_header(header, claimed)
    with pytest.raises(ef.IntegrityFailure):
        ef.parse_kf2_header(header[:44], len(blob))


@pytest.mark.parametrize("offset,value,error", [
    (0, b"KLF1", ef.UnsupportedFormat), (0, b"klf2", ef.UnsupportedFormat), (0, b"KR3\x00", ef.UnsupportedFormat),
    (4, b"\x01", ef.UnsupportedFormat), (4, b"\x03", ef.UnsupportedFormat),
    (5, bytes(4), ef.IntegrityFailure),
    (37, bytes(8), ef.IntegrityFailure), (37, (kf2.MAX_PLAINTEXT_BYTES + 1).to_bytes(8, "big"), ef.IntegrityFailure),
    (37, (1 << 63).to_bytes(8, "big"), ef.IntegrityFailure),
])
def test_kf2_malformed_headers_are_refused(offset, value, error):
    blob = bytearray(kf2_blob())
    gen = bytes(blob[9:25])
    blob[offset:offset + len(value)] = value
    with pytest.raises(error) as excinfo:
        ef.open_file(bytes(blob), master(), FILE_ID, expected_generation=gen)
    assert_clean_refusal(excinfo)


def test_kf2_length_field_off_by_one_is_refused():
    blob = bytearray(kf2_blob())
    gen, length = bytes(blob[9:25]), int.from_bytes(blob[37:45], "big")
    for claimed in (length - 1, length + 1):
        blob[37:45] = claimed.to_bytes(8, "big")
        with pytest.raises(ef.IntegrityFailure, match="size_mismatch"):
            ef.open_file(bytes(blob), master(), FILE_ID, expected_generation=gen)


def test_every_single_byte_modification_of_a_kf2_is_refused():
    blob = kf2_blob(SECRET.encode() * 3)
    gen = generation_of(blob)
    for offset in range(len(blob)):
        damaged = bytearray(blob)
        damaged[offset] ^= 0x01
        with pytest.raises((ef.IntegrityFailure, ef.UnsupportedFormat)) as excinfo:
            ef.open_file(bytes(damaged), master(), FILE_ID, expected_generation=gen)
        assert_clean_refusal(excinfo)


def test_every_truncation_and_appended_bytes_of_a_kf2_are_refused():
    blob = kf2_blob(b"0123456789")
    gen = generation_of(blob)
    for length in range(len(blob)):
        with pytest.raises(ef.IntegrityFailure):
            ef.open_file(blob[:length], master(), FILE_ID, expected_generation=gen)
    for extra in (b"\x00", b"\x00" * 16):
        with pytest.raises(ef.IntegrityFailure):
            ef.open_file(blob + extra, master(), FILE_ID, expected_generation=gen)


def test_kf2_generation_file_and_identity_binding():
    blob = kf2_blob()
    gen = generation_of(blob)
    with pytest.raises(ef.IntegrityFailure, match="generation_mismatch"):
        ef.open_file(blob, master(), FILE_ID, expected_generation=GEN)
    with pytest.raises(ef.IntegrityFailure, match="authentication"):  # body moved to another file ID
        ef.open_file(blob, master(), FILE_ID_2, expected_generation=gen)
    for other in (master(dek=DEK2), master(dep=DEP2), master(acct=ACCT2)):
        with pytest.raises(ef.IntegrityFailure, match="authentication"):
            ef.open_file(blob, other, FILE_ID, expected_generation=gen)
    with pytest.raises(ef.IntegrityFailure, match="key_mismatch"):
        ef.open_file(blob, master(version=2), FILE_ID, expected_generation=gen)
    rewritten = bytearray(blob)  # header claims version 2 and the opener holds version 2's master
    rewritten[5:9] = (2).to_bytes(4, "big")
    with pytest.raises(ef.IntegrityFailure, match="authentication"):
        ef.open_file(bytes(rewritten), master(version=2), FILE_ID, expected_generation=gen)
    swapped = bytearray(blob)  # header generation and expected generation both changed
    swapped[9:25] = GEN
    with pytest.raises(ef.IntegrityFailure, match="authentication"):
        ef.open_file(bytes(swapped), master(), FILE_ID, expected_generation=GEN)
    with pytest.raises(ef.InvalidInput):
        ef.open_file(blob, master(), FILE_ID, expected_generation=gen[:15])


def test_kf2_one_key_one_encryption_fresh_generation_and_nonce():
    m = master()
    blobs = [ef.seal_file(m, FILE_ID, b"same body") for _ in range(2_000)]
    assert len({b[9:25] for b in blobs}) == len(blobs) and len({b[25:37] for b in blobs}) == len(blobs)
    keys = {ef.derive_file_key(m, FILE_ID, b[9:25]).material for b in blobs[:50]}
    assert len(keys) == 50


# ---------------------------------------------------------------- DEK wrap

def wkey(kek=KEK, dep=DEP, version="kek-v1", epoch=EPOCH):
    return ef.derive_wrap_key(kek, dep, version, epoch)


def test_dek_wrap_round_trip_and_stored_column_lengths():
    wrapped = ef.wrap_dek(wkey(), ACCT, 4, DEK)
    assert (len(wrapped.wrapped_dek), len(wrapped.wrap_nonce), len(wrapped.wrap_epoch)) == (48, 12, 16)
    assert wrapped.kek_version == "kek-v1" and wrapped.wrap_epoch == EPOCH
    assert ef.unwrap_dek(wrapped, KEK, DEP, ACCT, 4) == DEK
    assert "wrapped_dek" not in repr(wrapped)


@pytest.mark.parametrize("change", ["kek", "deployment", "account", "dek_version", "epoch", "kek_version", "nonce",
                                    "body"])
def test_dek_wrap_binding(change):
    wrapped = ef.wrap_dek(wkey(), ACCT, 4, DEK)
    kek, dep, acct, version = KEK, DEP, ACCT, 4
    if change == "kek":
        kek = KEK2
    elif change == "deployment":
        dep = DEP2
    elif change == "account":
        acct = ACCT2
    elif change == "dek_version":
        version = 5
    elif change == "epoch":
        wrapped = wrap.WrappedDek(wrapped.kek_version, EPOCH2, wrapped.wrap_nonce, wrapped.wrapped_dek)
    elif change == "kek_version":
        wrapped = wrap.WrappedDek("kek-v2", wrapped.wrap_epoch, wrapped.wrap_nonce, wrapped.wrapped_dek)
    elif change == "nonce":
        wrapped = wrap.WrappedDek(wrapped.kek_version, wrapped.wrap_epoch, b"TEST-WRAPNC9", wrapped.wrapped_dek)
    else:
        body = bytearray(wrapped.wrapped_dek)
        body[0] ^= 1
        wrapped = wrap.WrappedDek(wrapped.kek_version, wrapped.wrap_epoch, wrapped.wrap_nonce, bytes(body))
    with pytest.raises(ef.IntegrityFailure) as excinfo:
        ef.unwrap_dek(wrapped, kek, dep, acct, version)
    assert_clean_refusal(excinfo)


def test_dek_wrap_malformed_lengths_and_inputs():
    wrapped = ef.wrap_dek(wkey(), ACCT, 4, DEK)
    for bad in (wrap.WrappedDek("kek-v1", EPOCH[:15], wrapped.wrap_nonce, wrapped.wrapped_dek),
                wrap.WrappedDek("kek-v1", EPOCH, wrapped.wrap_nonce[:11], wrapped.wrapped_dek),
                wrap.WrappedDek("kek-v1", EPOCH, wrapped.wrap_nonce, wrapped.wrapped_dek[:47]),
                wrap.WrappedDek("kek-v1", EPOCH, wrapped.wrap_nonce, wrapped.wrapped_dek + b"\x00")):
        with pytest.raises(ef.IntegrityFailure):
            ef.unwrap_dek(bad, KEK, DEP, ACCT, 4)
    for dek in (DEK[:31], DEK + b"\x00", None):
        with pytest.raises(ef.InvalidInput):
            ef.wrap_dek(wkey(), ACCT, 4, dek)
    for version in ("kek-v0", "kek-v01", "KEK-v1", "kek-v1234567890", "kek-v1\n", "", 1):
        with pytest.raises(ef.InvalidInput):
            ef.derive_wrap_key(KEK, DEP, version, EPOCH)


# ---------------------------------------------------------------- identity and purpose separation

def test_derived_keys_are_separated_by_purpose_and_identity():
    keys = {
        "record": rkey().material, "file_master": master().material,
        "wrap": wkey(kek=DEK).material, "check": derive_check_key(DEK, DEP, "kek-v1"),
        "record_dep2": rkey(dep=DEP2).material, "record_acct2": rkey(acct=ACCT2).material,
        "record_v2": rkey(version=2).material, "record_epoch2": rkey(epoch=EPOCH2).material,
        "master_dep2": master(dep=DEP2).material, "master_acct2": master(acct=ACCT2).material,
        "master_v2": master(version=2).material,
        "file_key": ef.derive_file_key(master(), FILE_ID, GEN).material,
        "file_key_gen2": ef.derive_file_key(master(), FILE_ID, b"TEST-GENERATION2").material,
        "file_key_id2": ef.derive_file_key(master(), FILE_ID_2, GEN).material,
        "file_key_v2": ef.derive_file_key(master(version=2), FILE_ID, GEN).material,
        "wrap_epoch2": wkey(kek=DEK, epoch=EPOCH2).material, "wrap_v2": wkey(kek=DEK, version="kek-v2").material,
        "wrap_dep2": wkey(kek=DEK, dep=DEP2).material,
        "raw_dek": DEK,
    }
    assert len(set(keys.values())) == len(keys)
    kcvs = {ef.key_check_value(KEK, DEP, "kek-v1"), ef.key_check_value(KEK, DEP2, "kek-v1"),
            ef.key_check_value(KEK, DEP, "kek-v2"), ef.key_check_value(KEK2, DEP, "kek-v1")}
    assert len(kcvs) == 4 and all(len(k) == 16 for k in kcvs)


def test_keys_of_the_wrong_purpose_are_refused():
    record, file_master, wrap_key = rkey(), master(), wkey()
    file_key = ef.derive_file_key(file_master, FILE_ID, GEN)
    for wrong in (file_master, wrap_key, file_key, DEK):
        with pytest.raises(ef.InvalidInput):
            ef.seal_record(wrong, 0x0601, {}, "Name")
        with pytest.raises(ef.InvalidInput):
            ef.open_record(sealed(0x0601, "Name"), wrong, 0x0601, {})
    for wrong in (record, wrap_key, file_key, DEK):
        with pytest.raises(ef.InvalidInput):
            ef.seal_file(wrong, FILE_ID, b"x")
        with pytest.raises(ef.InvalidInput):
            ef.derive_file_key(wrong, FILE_ID, GEN)
    for wrong in (record, file_master, file_key, KEK):
        with pytest.raises(ef.InvalidInput):
            ef.wrap_dek(wrong, ACCT, 1, DEK)


@pytest.mark.parametrize("bad", [b"", b"\x00" * 31, b"\x00" * 33, "k" * 32, None])
def test_parent_keys_must_be_exactly_32_bytes(bad):
    with pytest.raises(ef.InvalidInput):
        ef.derive_record_key(bad, DEP, ACCT, 1, EPOCH)
    with pytest.raises(ef.InvalidInput):
        ef.derive_file_master(bad, DEP, ACCT, 1)
    with pytest.raises(ef.InvalidInput):
        ef.derive_wrap_key(bad, DEP, "kek-v1", EPOCH)


def test_identities_must_be_16_bytes_and_epochs_16_bytes():
    import uuid as _uuid
    assert rkey(dep=_uuid.UUID(bytes=DEP), acct=_uuid.UUID(bytes=ACCT)).material == rkey().material
    for bad in (DEP[:15], DEP + b"\x00", DEP.hex(), str(_uuid.UUID(bytes=DEP))):
        with pytest.raises(ef.InvalidInput):
            ef.derive_record_key(DEK, bad, ACCT, 1, EPOCH)
    for bad in (EPOCH[:15], EPOCH + b"\x00", None):
        with pytest.raises(ef.InvalidInput):
            ef.derive_record_key(DEK, DEP, ACCT, 1, bad)
    for version in (0, -1, 1 << 32, True, "1"):
        with pytest.raises(ef.InvalidInput):
            ef.derive_record_key(DEK, DEP, ACCT, version, EPOCH)


def test_key_objects_never_show_material():
    for key in (rkey(), master(), wkey(), ef.derive_file_key(master(), FILE_ID, GEN)):
        assert repr(key).endswith("(<redacted>)") and key.material.hex() not in repr(key) + str(key)


# ---------------------------------------------------------------- nonces and randomness (K-8, K-9)

def test_public_sealing_functions_accept_no_nonce_or_generation():
    for fn in (ef.seal_record, ef.seal_file, ef.wrap_dek):
        names = set(inspect.signature(fn).parameters)
        assert not names & {"nonce", "generation", "synthetic_nonce", "synthetic_generation", "epoch"}


def test_fresh_nonce_per_record_encryption():
    key = rkey()
    blobs = [ef.seal_record(key, 0x0601, {}, "Same") for _ in range(2_000)]
    assert len({b[22:34] for b in blobs}) == len(blobs) and len(set(blobs)) == len(blobs)


def test_rng_failure_refuses_every_seal_and_returns_nothing(monkeypatch):
    calls = []

    def broken(n):
        calls.append(n)
        raise OSError("simulated getrandom failure")

    monkeypatch.setattr(primitives.os, "urandom", broken)
    for action in (lambda: ef.seal_record(rkey(), 0x0601, {}, "Name"), lambda: ef.seal_file(master(), FILE_ID, b"x"),
                   lambda: ef.wrap_dek(wkey(), ACCT, 1, DEK)):
        with pytest.raises(ef.RandomnessUnavailable) as excinfo:
            action()
        assert excinfo.value.__context__ is None
    assert calls
    monkeypatch.setattr(primitives.os, "urandom", lambda n: b"\x00" * (n - 1))  # short read
    with pytest.raises(ef.RandomnessUnavailable):
        ef.seal_record(rkey(), 0x0601, {}, "Name")


def test_injected_nonce_repetition_shows_only_equality():
    """Acceptance plan K-9, test-only hook: GCM-SIV under a repeated nonce reveals equal plaintexts only."""
    key, nonce = rkey(), b"TEST-NONCE77"
    first = kr3._seal_record_for_vectors(key, 0x0601, {}, "Alice", synthetic_nonce=nonce)
    again = kr3._seal_record_for_vectors(key, 0x0601, {}, "Alice", synthetic_nonce=nonce)
    other = kr3._seal_record_for_vectors(key, 0x0601, {}, "Alicf", synthetic_nonce=nonce)
    assert first == again and first != other
    assert first[34:-16] != other[34:-16] and first[-16:] != other[-16:]
    # Unlike CTR-based GCM, the differing ciphertext bodies do not XOR to the plaintext difference.
    xor_ct = bytes(a ^ b for a, b in zip(first[34:-16], other[34:-16]))
    assert xor_ct != bytes(a ^ b for a, b in zip(b"Alice", b"Alicf"))


# ---------------------------------------------------------------- no partial plaintext

def test_open_functions_return_nothing_on_failure_and_hold_no_plaintext():
    body = (SECRET * 40).encode()
    blob = kf2_blob(body)
    gen = generation_of(blob)
    damaged = bytearray(blob)
    damaged[-1] ^= 1
    result = "unset"
    with pytest.raises(ef.IntegrityFailure) as excinfo:
        result = ef.open_file(bytes(damaged), master(), FILE_ID, expected_generation=gen)
    assert result == "unset"
    assert_clean_refusal(excinfo)
    assert SECRET.encode() not in repr(vars(excinfo.value)).encode()
    record = bytearray(sealed())
    record[40] ^= 1
    with pytest.raises(ef.IntegrityFailure) as excinfo:
        result = ef.open_record(bytes(record), rkey(), 0x0301, CONTEXTS[0x0301])
    assert result == "unset"
    assert_clean_refusal(excinfo)

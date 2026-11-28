"""Encryption foundation: validated key containers and public seal boundaries (CF-ENCODE-01).

The publicly exported key containers must refuse invalid metadata at construction and under
``dataclasses.replace``, and every public sealing/opening function must re-validate its key before any
randomness is drawn or any encryption runs. Valid keys, whether factory-derived or constructed directly with
valid fields, must keep producing the accepted bytes. Synthetic keys only.

This is public-interface conformance, not protection against hostile code in the same process: the
``object.__setattr__`` cases below only simulate a key altered after construction, to show that the
boundary re-check, not the constructor alone, guards the encoders.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import uuid
from pathlib import Path

import pytest

import kalillac_encryption_foundation as ef
from kalillac_encryption_foundation import keys, kf2, kr3, wrap
from kalillac_encryption_foundation.keys import FileKey, FileMasterKey, RecordKey, WrapKey

K = hashlib.sha256(b"KALILLAC SYNTHETIC TEST KEY - NOT A REAL KEY - key boundaries").digest()
DEP, ACCT, EPOCH = b"TEST-DEPLOYMENT1", b"TEST-ACCOUNT-001", b"TEST-EPOCH-00001"
FILE_ID = "VEVTVC1GSUxFLUlELTAwMQ"
FILE_ID16 = b"TEST-FILE-ID-001"
GEN = b"TEST-GENERATION1"
GOLDEN = json.loads((Path(__file__).resolve().parent / "vectors" / "encryption_foundation"
                     / "kalillac_golden_vectors.json").read_text(encoding="utf-8"))
MAX_VERSION = 0xFFFFFFFF


def record_key():
    return ef.derive_record_key(K, DEP, ACCT, 1, EPOCH)


def file_master():
    return ef.derive_file_master(K, DEP, ACCT, 1)


def wrap_key():
    return ef.derive_wrap_key(K, DEP, "kek-v1", EPOCH)


def file_key():
    return ef.derive_file_key(file_master(), FILE_ID, GEN)


def corrupt(key, **fields):
    """Simulate a key altered after construction (bypasses the frozen dataclass and __post_init__)."""
    for name, value in fields.items():
        object.__setattr__(key, name, value)
    return key


def assert_short_code(excinfo, code):
    exc = excinfo.value
    assert isinstance(exc, ef.InvalidInput) and exc.code == code and exc.args == (code,)
    assert exc.__cause__ is None and exc.__context__ is None
    assert K.hex() not in repr(exc) and K not in repr(exc.args).encode()


@pytest.fixture
def no_encryption(monkeypatch):
    """Counts every nonce/generation draw and every AEAD seal reached from the public sealing functions."""
    calls = {"random": 0, "aead": 0}
    for module in (kr3, kf2, wrap):
        real_random, real_seal = module.fresh_random, module.aead_seal_with_nonce

        def counted_random(n, _real=real_random):
            calls["random"] += 1
            return _real(n)

        def counted_seal(*args, _real=real_seal):
            calls["aead"] += 1
            return _real(*args)

        monkeypatch.setattr(module, "fresh_random", counted_random)
        monkeypatch.setattr(module, "aead_seal_with_nonce", counted_seal)
    return calls


# ---------------------------------------------------------------- the five independent counterexamples

def test_cf_encode_01_record_key_with_only_material_is_refused(no_encryption):
    with pytest.raises(TypeError):  # metadata is required: no defaults exist to fall back on
        RecordKey(K)
    assert no_encryption == {"random": 0, "aead": 0}


@pytest.mark.parametrize("factory,field_name,value,code", [
    (record_key, "dek_version", 0, "dek_version"),
    (record_key, "epoch", b"E" * 15, "epoch"),
    (file_master, "dek_version", 0, "dek_version"),
    (wrap_key, "epoch", b"E" * 15, "epoch"),
], ids=["record_zero_version", "record_short_epoch", "file_zero_version", "wrap_short_epoch"])
def test_cf_encode_01_replace_with_invalid_metadata_is_refused(factory, field_name, value, code, no_encryption):
    with pytest.raises(ef.InvalidInput) as excinfo:
        dataclasses.replace(factory(), **{field_name: value})
    assert_short_code(excinfo, code)
    assert no_encryption == {"random": 0, "aead": 0}


# ---------------------------------------------------------------- construction contract

@pytest.mark.parametrize("cls", [RecordKey, FileMasterKey, WrapKey, FileKey])
def test_key_containers_have_no_metadata_defaults(cls):
    for f in dataclasses.fields(cls):
        assert f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING, (cls, f.name)
    with pytest.raises(TypeError):
        cls()
    with pytest.raises(TypeError):
        cls(K)


VALID = {
    RecordKey: dict(material=K, deployment_id=DEP, account_id=ACCT, dek_version=1, epoch=EPOCH),
    FileMasterKey: dict(material=K, deployment_id=DEP, account_id=ACCT, dek_version=1),
    WrapKey: dict(material=K, deployment_id=DEP, kek_version="kek-v1", epoch=EPOCH),
    FileKey: dict(material=K, file_id=FILE_ID16, generation=GEN, dek_version=1),
}
BAD_BYTES16 = [b"", b"x" * 15, b"x" * 17, bytearray(b"x" * 16), memoryview(b"x" * 16), "x" * 16, None,
               uuid.UUID(bytes=b"x" * 16)]
BAD = {
    "material": (["key_length"], [b"", b"k" * 31, b"k" * 33, bytearray(K), memoryview(K), K.hex(), None, 32]),
    "deployment_id": (["deployment_id"], BAD_BYTES16),
    "account_id": (["account_id"], BAD_BYTES16),
    "dek_version": (["dek_version"], [0, -1, MAX_VERSION + 1, 1 << 64, True, False, "1", 1.0, None]),
    "epoch": (["epoch"], [b"", b"e" * 15, b"e" * 17, bytearray(EPOCH), "e" * 16, None]),
    "kek_version": (["kek_version"], ["", "kek-v0", "kek-v01", "KEK-v1", "kek-v1234567890", "kek-v1\n",
                                      b"kek-v1", None, 1]),
    "file_id": (["file_id"], [b"x" * 15, b"x" * 17, FILE_ID, bytearray(FILE_ID16), None]),
    "generation": (["generation"], [b"g" * 15, b"g" * 17, bytearray(GEN), None]),
}
CASES = [(cls, name, value, BAD[name][0][0]) for cls, valid in VALID.items() for name in valid
         for value in BAD[name][1]]


@pytest.mark.parametrize("cls,field_name,value,code", CASES,
                         ids=[f"{c.__name__}-{n}-{i}" for i, (c, n, _v, _c) in enumerate(CASES)])
def test_direct_construction_and_replace_refuse_every_invalid_field(cls, field_name, value, code):
    with pytest.raises(ef.InvalidInput) as excinfo:
        cls(**dict(VALID[cls], **{field_name: value}))
    assert_short_code(excinfo, code)
    with pytest.raises(ef.InvalidInput) as excinfo:
        dataclasses.replace(cls(**VALID[cls]), **{field_name: value})
    assert_short_code(excinfo, code)


@pytest.mark.parametrize("cls", list(VALID))
def test_missing_any_single_field_is_refused(cls):
    for name in VALID[cls]:
        kwargs = {k: v for k, v in VALID[cls].items() if k != name}
        with pytest.raises(TypeError):
            cls(**kwargs)


@pytest.mark.parametrize("version", [1, 2, 255, 256, 65_536, MAX_VERSION])
def test_valid_versions_including_the_normative_bounds_are_accepted(version):
    for cls in (RecordKey, FileMasterKey, FileKey):
        assert cls(**dict(VALID[cls], dek_version=version)).dek_version == version
    assert ef.derive_record_key(K, DEP, ACCT, version, EPOCH).dek_version == version


def test_valid_kek_versions_are_accepted():
    for version in ("kek-v1", "kek-v9", "kek-v10", "kek-v123456789"):
        assert WrapKey(**dict(VALID[WrapKey], kek_version=version)).kek_version == version


def test_factory_derived_keys_are_valid_and_survive_valid_replace():
    for key in (record_key(), file_master(), wrap_key(), file_key()):
        assert dataclasses.replace(key) == key
    assert dataclasses.replace(record_key(), dek_version=2).dek_version == 2
    assert dataclasses.replace(wrap_key(), kek_version="kek-v2").kek_version == "kek-v2"
    assert dataclasses.replace(record_key(), epoch=b"TEST-EPOCH-00002").epoch == b"TEST-EPOCH-00002"


def test_factories_accept_uuid_objects_and_store_raw_bytes():
    key = ef.derive_record_key(K, uuid.UUID(bytes=DEP), uuid.UUID(bytes=ACCT), 1, EPOCH)
    assert key.deployment_id == DEP and key.account_id == ACCT and type(key.deployment_id) is bytes


# ---------------------------------------------------------------- public seal and open boundaries

RECORD_CORRUPTIONS = [dict(dek_version=0), dict(dek_version=MAX_VERSION + 1), dict(dek_version=True),
                      dict(epoch=b"E" * 15), dict(epoch=b"E" * 17), dict(epoch=b""),
                      dict(material=b"k" * 31), dict(material=bytearray(K)),
                      dict(deployment_id=b"d" * 15), dict(account_id=b"a" * 17)]


@pytest.mark.parametrize("fields", RECORD_CORRUPTIONS, ids=lambda f: "-".join(f"{k}{len(v) if hasattr(v, '__len__') else v}" for k, v in f.items()))
def test_seal_record_revalidates_the_key_before_any_randomness_or_encryption(fields, no_encryption):
    key = corrupt(record_key(), **fields)
    with pytest.raises(ef.InvalidInput):
        ef.seal_record(key, 0x0601, {}, "Test User")
    with pytest.raises(ef.InvalidInput):
        kr3._seal_record_for_vectors(key, 0x0601, {}, "Test User", synthetic_nonce=b"TEST-NONCE01")
    assert no_encryption == {"random": 0, "aead": 0}


@pytest.mark.parametrize("fields", RECORD_CORRUPTIONS[:6])
def test_open_record_revalidates_the_key(fields):
    blob = ef.seal_record(record_key(), 0x0601, {}, "Test User")
    with pytest.raises((ef.InvalidInput, ef.IntegrityFailure)):
        ef.open_record(blob, corrupt(record_key(), **fields), 0x0601, {})


@pytest.mark.parametrize("fields", [dict(dek_version=0), dict(dek_version=MAX_VERSION + 1), dict(material=b"k" * 33),
                                    dict(deployment_id=None), dict(account_id=bytearray(ACCT))])
def test_seal_file_and_derive_file_key_revalidate_the_master(fields, no_encryption):
    master = corrupt(file_master(), **fields)
    with pytest.raises(ef.InvalidInput):
        ef.seal_file(master, FILE_ID, b"synthetic")
    with pytest.raises(ef.InvalidInput):
        kf2._seal_file_for_vectors(master, FILE_ID, b"synthetic", synthetic_generation=GEN,
                                   synthetic_nonce=b"TEST-FNONCE1")
    with pytest.raises(ef.InvalidInput):
        ef.derive_file_key(master, FILE_ID, GEN)
    assert no_encryption == {"random": 0, "aead": 0}
    good = ef.seal_file(file_master(), FILE_ID, b"synthetic")
    with pytest.raises(ef.InvalidInput):
        ef.open_file(good, master, FILE_ID, expected_generation=good[9:25])


@pytest.mark.parametrize("fields", [dict(epoch=b"E" * 15), dict(epoch=b"E" * 17), dict(kek_version=""),
                                    dict(kek_version="kek-v0"), dict(material=None), dict(deployment_id=b"d" * 15)])
def test_wrap_dek_revalidates_the_wrap_key(fields, no_encryption):
    key = corrupt(wrap_key(), **fields)
    with pytest.raises(ef.InvalidInput):
        ef.wrap_dek(key, ACCT, 1, K)
    with pytest.raises(ef.InvalidInput):
        wrap._wrap_dek_for_vectors(key, ACCT, 1, K, synthetic_nonce=b"TEST-WRAPNC1")
    assert no_encryption == {"random": 0, "aead": 0}


def test_kr3_header_encoder_refuses_version_zero_and_out_of_range():
    assert kr3._header6(1) == b"\x03\x02\x00\x00\x00\x01"
    assert kr3._header6(MAX_VERSION) == b"\x03\x02\xff\xff\xff\xff"
    for version in (0, -1, MAX_VERSION + 1, True):
        with pytest.raises(ef.InvalidInput) as excinfo:
            kr3._header6(version)
        assert_short_code(excinfo, "dek_version")


def test_keys_must_be_exactly_their_class():
    class LooseRecordKey(RecordKey):
        pass

    loose = LooseRecordKey(**VALID[RecordKey])
    for action in (lambda: ef.seal_record(loose, 0x0601, {}, "Name"), lambda: keys.check_record_key(loose)):
        with pytest.raises(ef.InvalidInput) as excinfo:
            action()
        assert_short_code(excinfo, "key_purpose")
    for check, wrong in ((keys.check_record_key, file_master()), (keys.check_file_master_key, record_key()),
                         (keys.check_wrap_key, file_key()), (keys.check_file_key, wrap_key())):
        with pytest.raises(ef.InvalidInput):
            check(wrong)


def test_check_functions_return_valid_keys_unchanged():
    for check, key in ((keys.check_record_key, record_key()), (keys.check_file_master_key, file_master()),
                       (keys.check_wrap_key, wrap_key()), (keys.check_file_key, file_key())):
        assert check(key) is key


# ---------------------------------------------------------------- preservation of accepted bytes

H = bytes.fromhex
G_DEP, G_ACCT, G_DEK = H(GOLDEN["deployment_id"]), H(GOLDEN["account_id"]), H(GOLDEN["dek"])


def test_directly_constructed_valid_keys_reproduce_the_golden_record_and_file_vectors():
    for record in GOLDEN["records"]:
        factory = ef.derive_record_key(G_DEK, G_DEP, G_ACCT, record["dek_version"], H(record["epoch"]))
        direct = RecordKey(material=H(record["record_key"]), deployment_id=G_DEP, account_id=G_ACCT,
                           dek_version=record["dek_version"], epoch=H(record["epoch"]))
        assert direct == factory
        context = {k: (v if isinstance(v, int) or k == "file_id" else H(v)) for k, v in record["context"].items()}
        value = (record["value_text"] if "value_text" in record else
                 ef.FileReferenceMeta(record["value_filename"], record["value_media_type"])
                 if "value_filename" in record else H(record["value_hex"]))
        blob = kr3._seal_record_for_vectors(direct, record["purpose"], context, value,
                                            synthetic_nonce=H(record["nonce"]))
        assert blob.hex() == record["kr3"]
    for vector in GOLDEN["files"]:
        master = FileMasterKey(material=H(vector["file_master"]), deployment_id=G_DEP, account_id=G_ACCT,
                               dek_version=vector["dek_version"])
        blob = kf2._seal_file_for_vectors(master, vector["file_id"], H(vector["plaintext_hex"]),
                                          synthetic_generation=H(vector["generation"]),
                                          synthetic_nonce=H(vector["nonce"]))
        assert blob.hex() == vector["kf2"]
    for vector in GOLDEN["wraps"]:
        key = WrapKey(material=H(vector["wrap_key"]), deployment_id=G_DEP, kek_version=vector["kek_version"],
                      epoch=H(vector["wrap_epoch"]))
        wrapped = wrap._wrap_dek_for_vectors(key, G_ACCT, vector["dek_version"], H(vector["dek"]),
                                             synthetic_nonce=H(vector["wrap_nonce"]))
        assert wrapped.wrapped_dek.hex() == vector["wrapped_dek"]


def test_successful_round_trips_are_preserved():
    key, master, wkey = record_key(), file_master(), wrap_key()
    for code, context, value in ((0x0601, {}, "Test User"),
                                 (0x0201, {"conversation_id": b"TEST-CONVERSATN1"}, "Title"),
                                 (0x0302, {"conversation_id": b"TEST-CONVERSATN1", "message_id": b"TEST-MESSAGE-001",
                                           "client_request_id": b"TEST-CLIENT-REQ1"}, bytes(32))):
        blob = ef.seal_record(key, code, context, value)
        assert ef.open_record(blob, key, code, context) == value
        assert ef.open_record_with_dek(blob, K, DEP, ACCT, code, context) == value
    blob = ef.seal_file(master, FILE_ID, b"synthetic body")
    assert ef.open_file(blob, master, FILE_ID, expected_generation=blob[9:25]) == b"synthetic body"
    assert ef.unwrap_dek(ef.wrap_dek(wkey, ACCT, 7, K), K, DEP, ACCT, 7) == K
    ef.self_test()

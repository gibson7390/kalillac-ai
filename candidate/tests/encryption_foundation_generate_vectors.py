"""Generate the Kalillac KR3/KF2/wrap/KCV golden vectors from the independent reference. TEST CODE ONLY.

Usage (from candidate/): python -B tests/encryption_foundation_generate_vectors.py [output.json]

Every input is a fixed, visibly synthetic value (ASCII "TEST-..." identifiers; keys are SHA-256 of a phrase
that says it is not a real key). Nothing here is, or may become, a production key, nonce or epoch.
The output is deterministic; test_encryption_foundation_vectors.py regenerates it and requires equality.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import encryption_foundation_reference as ref  # noqa: E402

OUTPUT = Path(__file__).resolve().parent / "vectors" / "encryption_foundation" / "kalillac_golden_vectors.json"


def synthetic_key(label: str) -> bytes:
    return hashlib.sha256(f"KALILLAC SYNTHETIC TEST KEY - NOT A REAL KEY - {label}".encode()).digest()


DEPLOYMENT = b"TEST-DEPLOYMENT1"
DEPLOYMENT_2 = b"TEST-DEPLOYMENT2"
ACCOUNT = b"TEST-ACCOUNT-001"
KEK = synthetic_key("kek-v1")
DEK = synthetic_key("dek")
EPOCH = b"TEST-EPOCH-00001"
EPOCH_2 = b"TEST-EPOCH-00002"
IDS = {
    "space_id": b"TEST-SPACE-ID-01", "conversation_id": b"TEST-CONVERSATN1", "message_id": b"TEST-MESSAGE-001",
    "client_request_id": b"TEST-CLIENT-REQ1", "operation_id": b"TEST-OPERATION01",
}
FILE_ID16 = b"TEST-FILE-ID-001"
FILE_ID = base64.urlsafe_b64encode(FILE_ID16).decode().rstrip("=")
GENERATION = b"TEST-GENERATION1"
ROLE_USER, ROLE_ASSISTANT, KIND_CREATED = 0x55, 0x41, 0x63

CONV, MSG, OP, CRID = "conversation_id", "message_id", "operation_id", "client_request_id"
# (id, purpose, dek_version, epoch, nonce, context, value). Text values are str; others are bytes.
RECORDS = [
    ("kr3-space-name", 0x0101, 3, EPOCH, b"TEST-NONCE01", {"space_id": IDS["space_id"]}, "Synthetic Space ✓"),
    ("kr3-space-instructions-empty", 0x0102, 3, EPOCH, b"TEST-NONCE02", {"space_id": IDS["space_id"]}, ""),
    ("kr3-space-instructions-4byte", 0x0102, 3, EPOCH, b"TEST-NONCE03", {"space_id": IDS["space_id"]},
     "Test \U0001F9EA instructions"),
    ("kr3-conversation-title", 0x0201, 3, EPOCH, b"TEST-NONCE04", {CONV: IDS[CONV]}, "Synthetic conversation"),
    ("kr3-conversation-title-max-version", 0x0201, 0xFFFFFFFF, EPOCH_2, b"TEST-NONCE05", {CONV: IDS[CONV]},
     "Synthetic conversation"),
    ("kr3-message-user", 0x0301, 3, EPOCH, b"TEST-NONCE06",
     {CONV: IDS[CONV], MSG: IDS[MSG], "seq": 1, "role": ROLE_USER}, "Hello, synthetic world."),
    ("kr3-message-assistant-empty", 0x0301, 3, EPOCH, b"TEST-NONCE07",
     {CONV: IDS[CONV], MSG: IDS[MSG], "seq": 2, "role": ROLE_ASSISTANT}, ""),
    ("kr3-message-request-digest", 0x0302, 3, EPOCH, b"TEST-NONCE08",
     {CONV: IDS[CONV], MSG: IDS[MSG], CRID: IDS[CRID]}, hashlib.sha256(b"synthetic request").digest()),
    ("kr3-file-reference-meta", 0x0401, 3, EPOCH, b"TEST-NONCE09",
     {MSG: IDS[MSG], "position": 0, "kind": KIND_CREATED, "file_id": FILE_ID},
     ("report-ü.pdf", "application/pdf")),
    ("kr3-operation-reply", 0x0501, 3, EPOCH, b"TEST-NONCE10", {CONV: IDS[CONV], OP: IDS[OP], CRID: IDS[CRID]},
     "Synthetic reply."),
    ("kr3-operation-files-empty-list", 0x0502, 3, EPOCH, b"TEST-NONCE11",
     {CONV: IDS[CONV], OP: IDS[OP], CRID: IDS[CRID]}, "[]"),
    ("kr3-operation-request-digest", 0x0503, 3, EPOCH, b"TEST-NONCE12",
     {CONV: IDS[CONV], OP: IDS[OP], CRID: IDS[CRID]}, hashlib.sha256(b"synthetic operation").digest()),
    ("kr3-display-name", 0x0601, 3, EPOCH, b"TEST-NONCE13", {}, "Test User"),
    ("kr3-file-store-meta-opaque", 0x0701, 3, EPOCH, b"TEST-NONCE14", {"file_id": FILE_ID, "generation": GENERATION},
     b'{"synthetic":true}'),
]
FILES = [
    ("kf2-1-byte", 3, b"TEST-GENERATION1", b"TEST-FNONCE1", b"\x00"),
    ("kf2-64-bytes", 3, b"TEST-GENERATION2", b"TEST-FNONCE2", bytes(range(64))),
    ("kf2-1000-bytes", 1, b"TEST-GENERATION3", b"TEST-FNONCE3", bytes(i % 251 for i in range(1000))),
]
WRAPS = [
    ("wrap-kek-v1", "kek-v1", synthetic_key("kek-v1"), b"TEST-WRAP-EPOCH1", b"TEST-WRAPNC1", 3, DEK),
    ("wrap-kek-v123456789", "kek-v123456789", synthetic_key("kek-v123456789"), b"TEST-WRAP-EPOCH2",
     b"TEST-WRAPNC2", 1, synthetic_key("dek-2")),
]
KCVS = [
    ("kcv-kek-v1-deployment-1", "kek-v1", KEK, DEPLOYMENT),
    ("kcv-kek-v1-deployment-2", "kek-v1", KEK, DEPLOYMENT_2),
]


def _ctx_json(context: dict) -> dict:
    return {k: (v.hex() if isinstance(v, bytes) else v) for k, v in context.items()}


def _ctx_ref(context: dict) -> dict:
    out = dict(context)
    if "file_id" in out:
        out["file_id"] = base64.urlsafe_b64decode(out["file_id"] + "==")
    return out


def _plaintext(purpose: int, value) -> tuple[bytes, dict]:
    if isinstance(value, str):
        return value.encode("utf-8"), {"value_text": value}
    if isinstance(value, tuple):
        return ref.file_ref_meta(*value), {"value_filename": value[0], "value_media_type": value[1]}
    return value, {"value_hex": value.hex()}


def generate() -> dict:
    records = []
    for vid, purpose, version, epoch, nonce, context, value in RECORDS:
        key = ref.record_key(DEK, DEPLOYMENT, ACCOUNT, version, epoch)
        plaintext, shown = _plaintext(purpose, value)
        aad = ref.kr3_aad(version, purpose, _ctx_ref(context))
        blob = ref.kr3_seal(key, version, epoch, nonce, purpose, _ctx_ref(context), plaintext)
        assert ref.gcm_siv_decrypt(key, nonce, blob[34:], aad) == plaintext
        records.append({"id": vid, "purpose": purpose, "dek_version": version, "epoch": epoch.hex(),
                        "nonce": nonce.hex(), "context": _ctx_json(context), **shown,
                        "plaintext_hex": plaintext.hex(), "record_key": key.hex(), "aad": aad.hex(),
                        "aad_bytes": len(aad), "kr3": blob.hex(), "kr3_bytes": len(blob)})
    files = []
    for vid, version, generation, nonce, plaintext in FILES:
        master = ref.file_master(DEK, DEPLOYMENT, ACCOUNT, version)
        fkey = ref.file_key(master, FILE_ID16, version, generation)
        header = ref.kf2_header(version, generation, nonce, len(plaintext))
        blob = ref.kf2_seal(master, FILE_ID16, version, generation, nonce, plaintext)
        files.append({"id": vid, "dek_version": version, "file_id": FILE_ID, "generation": generation.hex(),
                      "nonce": nonce.hex(), "plaintext_hex": plaintext.hex(), "file_master": master.hex(),
                      "file_key": fkey.hex(), "aad": (header + ref.be(0x0801, 2) + FILE_ID16).hex(),
                      "kf2": blob.hex(), "kf2_bytes": len(blob)})
    wraps = []
    for vid, kek_version, kek, epoch, nonce, dek_version, dek in WRAPS:
        wkey = ref.wrap_key(kek, DEPLOYMENT, kek_version, epoch)
        aad = ref.wrap_aad(ACCOUNT, dek_version)
        wraps.append({"id": vid, "kek_version": kek_version, "kek": kek.hex(), "wrap_epoch": epoch.hex(),
                      "wrap_nonce": nonce.hex(), "dek_version": dek_version, "dek": dek.hex(),
                      "wrap_key": wkey.hex(), "aad": aad.hex(), "aad_bytes": len(aad),
                      "wrapped_dek": ref.gcm_siv_encrypt(wkey, nonce, dek, aad).hex()})
    kcvs = [{"id": vid, "kek_version": kv, "kek": kek.hex(), "deployment_id": dep.hex(),
             "check_key": ref.check_key(kek, dep, kv).hex(), "kcv": ref.kcv(kek, dep, kv).hex()}
            for vid, kv, kek, dep in KCVS]
    return {
        "description": "Kalillac encryption-foundation golden vectors: KR3 (every implemented purpose), KF2, "
                       "DEK wrap (0x0A01) and KCV. Fixed synthetic inputs only; not production keys.",
        "generator": "candidate/tests/encryption_foundation_generate_vectors.py using "
                     "candidate/tests/encryption_foundation_reference.py (pure Python; no pyca/OpenSSL)",
        "specification": ["correction ENCRYPTION_ARCHITECTURE.md §2, §2.1, §4, §5",
                          "correction FILE_STORE_ENCRYPTION.md §1", "correction KEY_MANAGEMENT.md §2",
                          "resolution RESOLVED_ARCHITECTURE.md §5 (KR3, v3 labels, epochs)"],
        "deployment_id": DEPLOYMENT.hex(), "account_id": ACCOUNT.hex(), "dek": DEK.hex(), "kek": KEK.hex(),
        "records": records, "files": files, "wraps": wraps, "kcvs": kcvs,
    }


def render() -> str:
    return json.dumps(generate(), indent=1, ensure_ascii=True) + "\n"


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else OUTPUT
    target.write_text(render(), encoding="utf-8", newline="\n")
    print(f"wrote {target}")

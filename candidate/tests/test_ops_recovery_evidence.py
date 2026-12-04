"""Recovery outcomes count only with evidence (finding F-2; kalillac_ops.recovery_attest, tools/ops_record_recovery.py).

No OpenSSH here: the signature check is injected. A fake verifier accepts exactly the (data, principal, namespace)
triples a test signs, so every refusal path is exercised. The real check, recovery_attest.ssh_verify, is the same
`ssh-keygen -Y verify` call the DR tool makes for its manifests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sys

import pytest

from kalillac_ops import collect, recovery_attest, recovery_status

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))
import ops_record_recovery  # noqa: E402

NOW = datetime(2026, 12, 20, 3, 30, tzinfo=timezone.utc)
POINT = "0123456789abcdef0123456789abcdef"
OLD_POINT = "fedcba9876543210fedcba9876543210"


class Signatures:
    """Stands in for ssh-keygen -Y verify: valid only for what a test signed, under the right principal and
    namespace, with the signature file the test wrote."""

    def __init__(self):
        self.signed = set()

    def sign(self, data: bytes, principal: str, namespace: str, path: Path) -> Path:
        token = hashlib.sha256(data + principal.encode() + namespace.encode()).hexdigest()
        path.write_text(token)
        self.signed.add(token)
        return path

    def __call__(self, data, signature, allowed_signers, principal, namespace):
        token = hashlib.sha256(data + principal.encode() + namespace.encode()).hexdigest()
        return Path(signature).read_text() == token and token in self.signed


@pytest.fixture()
def world(tmp_path):
    state, collection = tmp_path / "state", tmp_path / "collection"
    state.mkdir()
    collection.mkdir()
    signers = tmp_path / "allowed_signers"
    signers.write_text("kalillac-backup ssh-ed25519 AAAA\n")
    operators = tmp_path / "operator_signers"
    operators.write_text("kalillac-recovery-operator ssh-ed25519 AAAA\n")
    return {"state": state, "collection": collection, "signers": signers, "operators": operators,
            "sig": Signatures(), "tmp": tmp_path}


def make_point(w, point, created_at, *, sign=True, complete=True):
    directory = w["collection"] / point
    directory.mkdir()
    raw = json.dumps({"format": 1, "point": point, "created_at": created_at, "artifacts": {}}).encode()
    (directory / recovery_attest.MANIFEST).write_bytes(raw)
    if complete:
        (directory / recovery_attest.COMPLETE).write_bytes((hashlib.sha256(raw).hexdigest() + "\n").encode())
    if sign:
        w["sig"].sign(raw, recovery_attest.BACKUP_SIGNER, recovery_attest.BACKUP_NAMESPACE,
                      directory / recovery_attest.SIGNATURE)
    else:
        (directory / recovery_attest.SIGNATURE).write_text("forged")


def attest(w, operation, line, at):
    return w["sig"].sign(recovery_attest.attestation_message(operation, at, line), recovery_attest.OUTCOME_SIGNER,
                         recovery_attest.OUTCOME_NAMESPACE,
                         w["tmp"] / f"attestation-{operation}-{at.replace(':', '')}")


def record(w, operation, line, *, evidence=True, attestation=None, attested_at=None, now=NOW):
    argv = [operation]
    if evidence:
        argv += ["--collection", str(w["collection"]), "--allowed-signers", str(w["signers"])]
    if attestation is not None:
        argv += ["--attestation", str(attestation), "--attested-at", attested_at,
                 "--operator-signers", str(w["operators"])]
    return ops_record_recovery.main(argv, {"KALILLAC_OPS_STATE_DIR": str(w["state"])}, io.StringIO(line + "\n"),
                                    io.StringIO(), clock=lambda: now, verify=w["sig"])


def status(w):
    return recovery_status.read_status(w["state"] / collect.LEDGER_NAME)


def created(point):
    return json.dumps({"status": "backup_created", "point": point, "revision": "0034_commercial_checkout_fence",
                       "source_sha": "a" * 40})


def verified(point, created_at):
    return json.dumps({"status": "contents_verified", "point": point, "created_at": created_at})


def test_a_backup_counts_with_its_signed_point_and_records_the_signed_time(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", created(POINT)) == 0
    assert status(world).last_created_at == "2026-12-20T03:00:00Z"


def test_a_success_without_evidence_is_refused_and_recorded_nowhere(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", created(POINT), evidence=False) == 2
    assert status(world).last_created_at is None
    assert not (world["state"] / collect.LEDGER_NAME).exists()


@pytest.mark.parametrize("damage", ["unsigned", "incomplete", "absent", "no_point"])
def test_a_forged_or_unfinished_point_does_not_count(world, damage):
    if damage == "unsigned":
        make_point(world, POINT, "2026-12-20T03:00:00Z", sign=False)
    elif damage == "incomplete":
        make_point(world, POINT, "2026-12-20T03:00:00Z", complete=False)
    line = created(POINT) if damage != "no_point" else json.dumps({"status": "backup_created"})
    assert record(world, "create", line) == 2
    assert status(world).last_created_at is None


def test_replaying_an_old_success_never_makes_the_backup_look_newer(world):
    make_point(world, OLD_POINT, "2026-12-01T03:00:00Z")
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", created(POINT)) == 0
    assert record(world, "create", created(OLD_POINT), now=NOW + timedelta(days=3)) == 0
    assert status(world).last_created_at == "2026-12-20T03:00:00Z"
    # And replaying the old point alone, later, still reports the old point's time.
    other = dict(world, state=world["tmp"] / "state2")
    other["state"].mkdir()
    assert record(other, "create", created(OLD_POINT), now=NOW + timedelta(days=3)) == 0
    assert status(other).last_created_at == "2026-12-01T03:00:00Z"


def test_contents_verified_needs_the_operators_recent_attestation(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    line = verified(POINT, "2026-12-20T03:00:00Z")
    assert record(world, "inspect", line) == 2                                   # No attestation.
    at = "2026-12-20T03:25:00Z"
    assert record(world, "inspect", line, attestation=attest(world, "inspect", line, at), attested_at=at) == 0
    assert status(world).last_verified_at == "2026-12-20T03:00:00Z"
    assert POINT not in (world["state"] / collect.LEDGER_NAME).read_text()       # Codes and times only.


@pytest.mark.parametrize("case", ["stale", "future", "other_line", "other_operation", "malformed_time"])
def test_an_attestation_that_does_not_cover_this_outcome_now_is_refused(world, case):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    line = verified(POINT, "2026-12-20T03:00:00Z")
    at = {"stale": "2026-12-20T03:00:00Z", "future": "2026-12-20T04:00:00Z"}.get(case, "2026-12-20T03:25:00Z")
    signed_line = verified(POINT, "2026-12-19T03:00:00Z") if case == "other_line" else line
    signed_operation = "restore" if case == "other_operation" else "inspect"
    signature = attest(world, signed_operation, signed_line, at)
    stated = "20261220T032500Z" if case == "malformed_time" else at
    assert record(world, "inspect", line, attestation=signature, attested_at=stated) == 2
    assert status(world).last_verified_at is None


def test_a_restore_rehearsal_counts_at_its_attestation_time(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    line = json.dumps({"status": "restored_isolated_review_required", "point": POINT, "target": "b" * 32})
    at = "2026-12-20T03:20:00Z"
    assert record(world, "restore", line, attestation=attest(world, "restore", line, at), attested_at=at) == 0
    assert status(world).last_rehearsal_at == at


def test_failures_need_no_evidence_and_always_count(world):
    assert record(world, "create", json.dumps({"status": "incomplete_backup", "point": POINT}), evidence=False) == 0
    assert status(world).failed_since_success is True


def test_ledger_entries_without_evidence_are_ignored_for_freshness(world):
    ledger = world["state"] / collect.LEDGER_NAME
    ledger.write_text(json.dumps({"operation": "create", "status": "backup_created",
                                  "recorded_at": "2026-12-20T03:00:00Z", "point_created_at": None}) + "\n"
                      + json.dumps({"operation": "inspect", "status": "contents_verified",
                                    "recorded_at": "2026-12-20T03:00:00Z",
                                    "point_created_at": "2026-12-20T03:00:00Z"}) + "\n")
    found = status(world)
    assert found.last_created_at is None and found.last_verified_at is None

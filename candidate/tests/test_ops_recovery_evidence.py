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
SYSTEM_ID, DATABASE, MAINTENANCE, DEPLOYMENT = "7412345678901234567", "kalillac", "9" * 32, "prod-1"
EXPECT = ["--expect-system-id", SYSTEM_ID, "--expect-database", DATABASE, "--expect-maintenance-id", MAINTENANCE,
          "--expect-deployment", DEPLOYMENT]
TARGET = "b" * 32
TARGET_DATABASE = "kalillac_dr_" + "b" * 16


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


def record(w, operation, line, *, evidence=True, attestation=None, attested_at=None, now=NOW, expect=None):
    argv = [operation]
    if evidence:
        argv += ["--collection", str(w["collection"]), "--allowed-signers", str(w["signers"])]
    if operation == "inspect":
        argv += EXPECT if expect is None else expect
    if attestation is not None:
        argv += ["--attestation", str(attestation), "--attested-at", attested_at,
                 "--operator-signers", str(w["operators"])]
    return ops_record_recovery.main(argv, {"KALILLAC_OPS_STATE_DIR": str(w["state"])}, io.StringIO(line + "\n"),
                                    io.StringIO(), clock=lambda: now, verify=w["sig"])


def at(hour, minute):
    """A recording time on the test day (the recorder's clock when a line is recorded)."""
    return NOW.replace(hour=hour, minute=minute)


def status(w):
    return recovery_status.read_status(w["state"] / collect.LEDGER_NAME)


def created(point):
    return json.dumps({"status": "backup_created", "point": point, "revision": "0034_commercial_checkout_fence",
                       "source_sha": "a" * 40})


def verified(point, created_at, **changes):
    value = {"status": "contents_verified", "point": point, "created_at": created_at,
             "source_system_id": SYSTEM_ID, "source_database": DATABASE, "deployment": DEPLOYMENT,
             "maintenance_id": MAINTENANCE}
    value.update(changes)
    return json.dumps({k: v for k, v in value.items() if v is not None})


def bound_inspect(w, point, created_at, at="2026-12-20T03:25:00Z", now=NOW):
    line = verified(point, created_at)
    return record(w, "inspect", line, attestation=attest(w, "inspect", line, at), attested_at=at, now=now)


def test_a_backup_counts_with_its_signed_point_and_records_the_signed_time(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", created(POINT)) == 0
    assert status(world).last_created_at is None                 # Not credited before its binding is verified.
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z") == 0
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
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z") == 0
    assert record(world, "create", created(OLD_POINT), now=NOW + timedelta(days=3)) == 0
    assert status(world).last_created_at == "2026-12-20T03:00:00Z"
    # And replaying the old point alone, later, still reports the old point's time (once bound), never newer.
    other = dict(world, state=world["tmp"] / "state2")
    other["state"].mkdir()
    later = NOW + timedelta(days=3)
    assert record(other, "create", created(OLD_POINT), now=later) == 0
    assert bound_inspect(other, OLD_POINT, "2026-12-01T03:00:00Z", at="2026-12-23T03:25:00Z", now=later) == 0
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


def restored(point, target=TARGET):
    value = {"status": "restored_isolated_review_required", "point": point, "target": target,
             "revision": "0034_commercial_checkout_fence", "source_sha": "a" * 40}
    return json.dumps({k: v for k, v in value.items() if v is not None})


def qualified(point, status="restore_qualified", target=TARGET_DATABASE):
    value = {"point": point, "target": target, "revision": "0034_commercial_checkout_fence", "status": status}
    return json.dumps({k: v for k, v in value.items() if v is not None})


def attested_record(w, operation, line, at, now=NOW):
    return record(w, operation, line, attestation=attest(w, operation, line, at), attested_at=at, now=now)


def test_an_isolated_restore_is_recorded_but_never_counts_as_a_rehearsal(world):
    """Correction 10: restored_isolated_review_required is data recovery only."""
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    at = "2026-12-20T03:20:00Z"
    assert attested_record(world, "restore", restored(POINT), at) == 0
    found = status(world)
    assert found.last_rehearsal_at is None and found.last_restore_at == at
    assert found.restore_awaiting_qualification is True and found.rehearsal_failed_since_success is False


def test_a_qualified_rehearsal_counts_only_after_an_attested_restore_of_the_same_point(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:25:00Z") == 0
    found = status(world)
    assert found.last_rehearsal_at == "2026-12-20T03:25:00Z" and found.restore_awaiting_qualification is False


def test_a_qualification_of_a_point_never_restored_counts_for_nothing(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    make_point(world, OLD_POINT, "2026-12-01T03:00:00Z")
    assert attested_record(world, "restore", restored(OLD_POINT), "2026-12-20T03:20:00Z") == 0
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:25:00Z") == 0
    assert status(world).last_rehearsal_at is None


@pytest.mark.parametrize("case", ["no_attestation", "no_point", "attested_as_restore", "isolated_status"])
def test_a_qualification_without_independent_evidence_is_refused(world, case):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    at = "2026-12-20T03:25:00Z"
    line = qualified(None) if case == "no_point" else qualified(POINT)
    if case == "isolated_status":           # a restore line presented as a qualification
        line = restored(POINT)
    if case == "no_attestation":
        assert record(world, "qualify", line) == 2
    elif case == "attested_as_restore":
        signature = attest(world, "restore", line, at)
        assert record(world, "qualify", line, attestation=signature, attested_at=at) == 2
    else:
        assert attested_record(world, "qualify", line, at) == 2
    assert status(world).last_rehearsal_at is None


def test_a_failed_rehearsal_is_cleared_only_by_a_later_qualified_one(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    assert record(world, "qualify", qualified(POINT, "restore_refused"), evidence=False, now=at(3, 22)) == 0
    assert status(world).rehearsal_failed_since_success is True
    # Another isolated restore does not clear it ...
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:24:00Z") == 0
    assert status(world).rehearsal_failed_since_success is True
    # ... an interrupted qualification (no outcome line at all) keeps it failed ...
    assert ops_record_recovery.main(["qualify"], {"KALILLAC_OPS_STATE_DIR": str(world["state"])}, io.StringIO(""),
                                    io.StringIO(), clock=lambda: at(3, 25), verify=world["sig"]) == 0
    assert status(world).rehearsal_failed_since_success is True
    # ... and only a qualified, attested rehearsal of the restored point does.
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:26:00Z") == 0
    found = status(world)
    assert found.rehearsal_failed_since_success is False and found.last_rehearsal_at == "2026-12-20T03:26:00Z"


def test_a_failed_restore_is_a_failed_rehearsal_that_a_successful_restore_alone_does_not_clear(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "restore", json.dumps({"status": "failed"}), evidence=False) == 0
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    assert status(world).rehearsal_failed_since_success is True


def test_the_recorder_takes_restorechecks_outcome_line_from_its_whole_output(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    line = qualified(POINT)
    output = ('{"check": "revision", "ok": true, "value": "0034_commercial_checkout_fence"}\n' + line
              + "\nRESTORE_QUALIFIED\nTo lift the fence (not run here): ALTER ROLE kalillac_app LOGIN;\n")
    at = "2026-12-20T03:25:00Z"
    argv = ["qualify", "--collection", str(world["collection"]), "--allowed-signers", str(world["signers"]),
            "--attestation", str(attest(world, "qualify", line, at)), "--attested-at", at,
            "--operator-signers", str(world["operators"])]
    out = io.StringIO()
    assert ops_record_recovery.main(argv, {"KALILLAC_OPS_STATE_DIR": str(world["state"])}, io.StringIO(output), out,
                                    clock=lambda: NOW, verify=world["sig"]) == 0
    assert out.getvalue() == output and status(world).last_rehearsal_at == at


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


# --- identity binding: deployment and fence for backups, exact point and target for rehearsals ---------------

def test_a_backup_created_alone_is_credited_with_nothing_not_even_clearing_a_failure(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", json.dumps({"status": "failed"}), evidence=False, now=at(2, 50)) == 0
    assert record(world, "create", created(POINT)) == 0
    found = status(world)
    assert found.last_created_at is None and found.failed_since_success is True
    # The verification of ANOTHER point does not bind this one.
    make_point(world, OLD_POINT, "2026-12-20T02:00:00Z")
    assert bound_inspect(world, OLD_POINT, "2026-12-20T02:00:00Z") == 0
    found = status(world)
    assert found.last_created_at is None and found.failed_since_success is True
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z", at="2026-12-20T03:26:00Z") == 0
    found = status(world)
    assert found.last_created_at == "2026-12-20T03:00:00Z" and found.failed_since_success is False


@pytest.mark.parametrize("case", ["no_expectation", "partial_expectation", "line_without_maintenance",
                                  "line_without_deployment", "other_cluster", "other_database",
                                  "other_window", "other_deployment", "malformed_system_id"])
def test_contents_verified_without_the_verified_deployment_binding_is_refused(world, case):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    changes = {"line_without_maintenance": {"maintenance_id": None}, "line_without_deployment": {"deployment": None},
               "other_cluster": {"source_system_id": "7412345678901234568"},
               "other_database": {"source_database": "kalillac_other"},
               "other_window": {"maintenance_id": "8" * 32}, "other_deployment": {"deployment": "staging"},
               "malformed_system_id": {"source_system_id": 7412345678901234567}}.get(case, {})
    expect = {"no_expectation": [], "partial_expectation": EXPECT[:4]}.get(case)
    line = verified(POINT, "2026-12-20T03:00:00Z", **changes)
    at = "2026-12-20T03:25:00Z"
    assert record(world, "inspect", line, attestation=attest(world, "inspect", line, at), attested_at=at,
                  expect=expect) == 2
    assert record(world, "create", created(POINT)) == 0
    found = status(world)
    assert found.last_verified_at is None and found.last_created_at is None


def test_a_deployment_expectation_is_optional_but_the_line_must_still_name_one(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    line = verified(POINT, "2026-12-20T03:00:00Z")
    at = "2026-12-20T03:25:00Z"
    assert record(world, "inspect", line, attestation=attest(world, "inspect", line, at), attested_at=at,
                  expect=EXPECT[:6]) == 0
    assert status(world).last_verified_at == "2026-12-20T03:00:00Z"


def test_two_points_created_in_the_same_second_are_never_confused(world):
    """Negative control: the same signed creation time, two points. Only the exact point AND target count."""
    same = "2026-12-20T03:00:00Z"
    point_a, point_b = "a1" * 16, "b2" * 16
    make_point(world, point_a, same)
    make_point(world, point_b, same)
    assert attested_record(world, "restore", restored(point_a), "2026-12-20T03:20:00Z") == 0
    # Point B was never restored: its qualification is credited with nothing, though its time equals A's.
    assert attested_record(world, "qualify", qualified(point_b), "2026-12-20T03:21:00Z") == 0
    assert status(world).last_rehearsal_at is None
    # Point A qualified in ANOTHER target than the one it was restored into: nothing.
    assert attested_record(world, "qualify", qualified(point_a, target="kalillac_dr_" + "c" * 16),
                           "2026-12-20T03:22:00Z") == 0
    assert status(world).last_rehearsal_at is None
    # Exactly A in its own target: credited.
    assert attested_record(world, "qualify", qualified(point_a), "2026-12-20T03:23:00Z") == 0
    assert status(world).last_rehearsal_at == "2026-12-20T03:23:00Z"
    # And the other way round: B restored into another target, A's restore does not credit B there.
    other_target = "d" * 32
    assert attested_record(world, "restore", restored(point_b, other_target), "2026-12-20T03:24:00Z") == 0
    assert attested_record(world, "qualify", qualified(point_b), "2026-12-20T03:25:00Z") == 0
    assert status(world).last_rehearsal_at == "2026-12-20T03:23:00Z"
    assert attested_record(world, "qualify", qualified(point_b, target="kalillac_dr_" + "d" * 16),
                           "2026-12-20T03:26:00Z") == 0
    assert status(world).last_rehearsal_at == "2026-12-20T03:26:00Z"


def test_a_same_second_backup_is_bound_by_its_own_verification_only(world):
    same = "2026-12-20T03:00:00Z"
    point_a, point_b = "a1" * 16, "b2" * 16
    make_point(world, point_a, same)
    make_point(world, point_b, same)
    assert record(world, "create", created(point_b)) == 0
    assert bound_inspect(world, point_a, same) == 0           # A is verified; B is not.
    assert record(world, "create", json.dumps({"status": "failed"}), evidence=False) == 0
    assert record(world, "create", created(point_b), now=NOW) == 0
    # B's create carries A's time, but B was never bound: the failure stands.
    assert status(world).failed_since_success is True


@pytest.mark.parametrize("operation, line", [
    ("restore", restored(POINT, target=None)), ("restore", restored(POINT, target=TARGET_DATABASE)),
    ("restore", restored(POINT, target="B" * 32)),
    ("qualify", qualified(POINT, target=None)), ("qualify", qualified(POINT, target="kalillac")),
    ("qualify", qualified(POINT, target="kalillac_dr_" + "B" * 16)),
])
def test_a_restore_or_qualification_without_its_target_is_refused(world, operation, line):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    if operation == "qualify":
        assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    assert attested_record(world, operation, line, "2026-12-20T03:25:00Z") == 2
    assert status(world).last_rehearsal_at is None


def test_the_ledger_holds_digests_never_the_point_or_target_id(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", created(POINT)) == 0
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z") == 0
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:26:00Z") == 0
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:27:00Z") == 0
    text = (world["state"] / collect.LEDGER_NAME).read_text()
    for identifier in (POINT, TARGET, TARGET_DATABASE, MAINTENANCE, SYSTEM_ID, DEPLOYMENT):
        assert identifier not in text
    assert status(world).last_rehearsal_at == "2026-12-20T03:27:00Z"


def test_entries_matched_only_by_time_are_ignored(world):
    """Entries from before identity binding (no point_ref / binding) count for nothing."""
    ledger = world["state"] / collect.LEDGER_NAME
    base = {"recorded_at": "2026-12-20T03:00:00Z", "point_created_at": "2026-12-20T03:00:00Z",
            "attested_at": "2026-12-20T03:00:00Z", "evidence": True}
    ledger.write_text("".join(json.dumps({**base, **item}) + "\n" for item in (
        {"operation": "create", "status": "backup_created"},
        {"operation": "inspect", "status": "contents_verified"},
        {"operation": "restore", "status": "restored_isolated_review_required"},
        {"operation": "qualify", "status": "restore_qualified"})))
    found = status(world)
    assert (found.last_created_at, found.last_verified_at, found.last_restore_at, found.last_rehearsal_at) == (
        None, None, None, None)


# --- replayed success evidence never clears a later failure (SG-5 review, recovery_status) -------------------

FAILED = json.dumps({"status": "failed"})


def test_a_replayed_backup_success_never_clears_a_newer_backup_failure(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "create", created(POINT)) == 0
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z") == 0
    assert status(world).failed_since_success is False
    assert record(world, "create", FAILED, evidence=False, now=at(3, 5)) == 0  # a newer backup fails
    assert record(world, "create", created(POINT)) == 0                       # the old success, replayed
    found = status(world)
    assert found.failed_since_success is True and found.last_created_at == "2026-12-20T03:00:00Z"
    # An older point, verified and created only now, is not fresh evidence either.
    make_point(world, OLD_POINT, "2026-12-20T02:00:00Z")
    assert bound_inspect(world, OLD_POINT, "2026-12-20T02:00:00Z", at="2026-12-20T03:26:00Z") == 0
    assert record(world, "create", created(OLD_POINT)) == 0
    found = status(world)
    assert found.failed_since_success is True and found.last_created_at == "2026-12-20T03:00:00Z"
    # A new point, created and bound, is: the failure clears and the signed time advances.
    new_point = "c3" * 16
    make_point(world, new_point, "2026-12-20T03:10:00Z")
    assert record(world, "create", created(new_point)) == 0
    assert bound_inspect(world, new_point, "2026-12-20T03:10:00Z", at="2026-12-20T03:27:00Z") == 0
    found = status(world)
    assert found.failed_since_success is False and found.last_created_at == "2026-12-20T03:10:00Z"


def test_a_replayed_verification_never_clears_a_newer_verification_failure(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    line = verified(POINT, "2026-12-20T03:00:00Z")
    attestation = attest(world, "inspect", line, "2026-12-20T03:25:00Z")
    assert record(world, "inspect", line, attestation=attestation, attested_at="2026-12-20T03:25:00Z") == 0
    assert record(world, "inspect", FAILED, evidence=False, now=at(3, 20)) == 0
    assert status(world).verification_failed_since_success is True
    # The same verification, replayed with its own attestation: nothing clears.
    assert record(world, "inspect", line, attestation=attestation, attested_at="2026-12-20T03:25:00Z") == 0
    assert status(world).verification_failed_since_success is True
    # A fresh verification of an OLDER point does not prove the newest one either.
    make_point(world, OLD_POINT, "2026-12-20T02:00:00Z")
    assert bound_inspect(world, OLD_POINT, "2026-12-20T02:00:00Z", at="2026-12-20T03:26:00Z") == 0
    found = status(world)
    assert found.verification_failed_since_success is True and found.last_verified_at == "2026-12-20T03:00:00Z"
    # A new attested verification of the newest point does.
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z", at="2026-12-20T03:27:00Z") == 0
    assert status(world).verification_failed_since_success is False


def test_a_replayed_qualification_never_clears_a_newer_failed_rehearsal(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    line = qualified(POINT)
    attestation = attest(world, "qualify", line, "2026-12-20T03:21:00Z")

    def qualify():
        return record(world, "qualify", line, attestation=attestation, attested_at="2026-12-20T03:21:00Z")
    assert qualify() == 0
    assert status(world).rehearsal_failed_since_success is False
    assert record(world, "qualify", qualified(POINT, "restore_refused"), evidence=False, now=at(3, 22)) == 0
    assert qualify() == 0                                                     # the old qualification, replayed
    found = status(world)
    assert found.rehearsal_failed_since_success is True and found.last_rehearsal_at == "2026-12-20T03:21:00Z"
    assert attested_record(world, "qualify", line, "2026-12-20T03:24:00Z") == 0     # a new qualified rehearsal
    found = status(world)
    assert found.rehearsal_failed_since_success is False and found.last_rehearsal_at == "2026-12-20T03:24:00Z"


# --- delayed success evidence: older than the failure, it clears nothing (SG-5 execution review) ---------------

def test_delayed_backup_evidence_older_than_the_failure_never_clears_it(world):
    assert record(world, "create", FAILED, evidence=False, now=at(3, 30)) == 0       # the failure, at 03:30
    late = "d4" * 16                    # a point created at 03:10, before the failure, delivered only afterwards
    make_point(world, late, "2026-12-20T03:10:00Z")
    assert record(world, "create", created(late), now=at(3, 40)) == 0
    assert bound_inspect(world, late, "2026-12-20T03:10:00Z", at="2026-12-20T03:39:00Z", now=at(3, 40)) == 0
    found = status(world)
    assert found.failed_since_success is True and found.last_created_at == "2026-12-20T03:10:00Z"
    same = "e5" * 16                    # created in the very second the failure was recorded: ambiguous
    make_point(world, same, "2026-12-20T03:30:00Z")
    assert record(world, "create", created(same), now=at(3, 41)) == 0
    assert bound_inspect(world, same, "2026-12-20T03:30:00Z", at="2026-12-20T03:41:00Z", now=at(3, 42)) == 0
    assert status(world).failed_since_success is True
    new = "f6" * 16                     # created after the failure: it clears
    make_point(world, new, "2026-12-20T03:35:00Z")
    assert record(world, "create", created(new), now=at(3, 45)) == 0
    assert bound_inspect(world, new, "2026-12-20T03:35:00Z", at="2026-12-20T03:44:00Z", now=at(3, 45)) == 0
    found = status(world)
    assert found.failed_since_success is False and found.last_created_at == "2026-12-20T03:35:00Z"


def test_a_delayed_verification_attested_before_the_failure_never_clears_it(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert record(world, "inspect", FAILED, evidence=False, now=at(3, 30)) == 0      # the failure, at 03:30
    # A verification of the newest point, attested at 03:27, delivered after the failure: it predates it.
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z", at="2026-12-20T03:27:00Z", now=at(3, 31)) == 0
    found = status(world)
    assert found.verification_failed_since_success is True and found.last_verified_at == "2026-12-20T03:00:00Z"
    # Attested in the failure's own second: ambiguous, so nothing clears.
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z", at="2026-12-20T03:30:00Z", now=at(3, 32)) == 0
    assert status(world).verification_failed_since_success is True
    assert bound_inspect(world, POINT, "2026-12-20T03:00:00Z", at="2026-12-20T03:33:00Z", now=at(3, 34)) == 0
    assert status(world).verification_failed_since_success is False


def test_a_delayed_qualification_attested_before_the_failed_rehearsal_never_clears_it(world):
    make_point(world, POINT, "2026-12-20T03:00:00Z")
    assert attested_record(world, "restore", restored(POINT), "2026-12-20T03:20:00Z") == 0
    assert record(world, "qualify", qualified(POINT, "restore_refused"), evidence=False, now=at(3, 30)) == 0
    # A qualification attested at 03:25, delivered after the 03:30 refusal: it predates it.
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:25:00Z", now=at(3, 31)) == 0
    found = status(world)
    assert found.rehearsal_failed_since_success is True and found.last_rehearsal_at == "2026-12-20T03:25:00Z"
    # A failed restore is a failed rehearsal too: a qualification attested before it clears nothing either.
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:35:00Z", now=at(3, 36)) == 0
    assert status(world).rehearsal_failed_since_success is False
    assert record(world, "restore", FAILED, evidence=False, now=at(3, 40)) == 0
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:38:00Z", now=at(3, 41)) == 0
    assert status(world).rehearsal_failed_since_success is True
    assert attested_record(world, "qualify", qualified(POINT), "2026-12-20T03:42:00Z", now=at(3, 43)) == 0
    assert status(world).rehearsal_failed_since_success is False

"""rehearsalcheck.py: the migration window's requirement of a signed, successful restoration-and-migration
rehearsal of exactly this transition, on a real recovery point, before anything is fenced.

    python -m pytest deploy/release/tests/test_rehearsalcheck.py -v

Real OpenSSH signatures (ssh-keygen -Y) with throwaway keys made in tmp_path; no recovery point is created or
restored and no service is touched.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("kdt_rehearsalcheck", HERE / "rehearsalcheck.py")
rehearsalcheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rehearsalcheck)

SSH_KEYGEN = shutil.which("ssh-keygen")
pytestmark = pytest.mark.skipif(SSH_KEYGEN is None, reason="ssh-keygen")

POINT = "0123456789abcdef0123456789abcdef"
TARGET = "fedcba9876543210fedcba9876543210"
SOURCE = "54e38ecf36a4a25db20946019dd298311a632c1d"
RELEASE = "a" * 40
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
CREATED = "2026-12-18T03:05:00Z"
COMPLETED = "2026-12-19T09:30:00Z"
SYSTEM_ID = "7312345678901234567"
SOURCE_SCHEMA = "1" * 64
RELEASE_SCHEMA = "2" * 64


def keygen(path, comment):
    subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)], check=True)
    return path


def sign(key, namespace, path):
    subprocess.run([SSH_KEYGEN, "-q", "-Y", "sign", "-n", namespace, "-f", str(key), str(path)], check=True,
                   capture_output=True)
    return Path(str(path) + ".sig")


def signers(path, principal, key):
    public = Path(str(key) + ".pub").read_text().split()
    path.write_text(f"{principal} namespaces=\"{'kalillac-disaster-recovery' if principal == 'kalillac-backup' else 'kalillac-restore-rehearsal'}\" {public[0]} {public[1]}\n")
    return path


def receipt_text(**changes):
    values = {"point": POINT, "target": TARGET, "source_sha": SOURCE, "source_revision": "0015_finance_ledger",
              "source_system_id": SYSTEM_ID, "source_schema": SOURCE_SCHEMA,
              "restore": "restored_isolated_review_required", "source_qualified": "RESTORE_QUALIFIED",
              "release_commit": RELEASE, "release_revision": "0034_commercial_checkout_fence",
              "release_schema": RELEASE_SCHEMA, "release_qualified": "RESTORE_QUALIFIED", "completed_at": COMPLETED}
    values.update(changes)
    return rehearsalcheck.HEADER + "\n" + "".join(f"{k}={v}\n" for k, v in values.items())


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(rehearsalcheck, "TOOL_PATH", os.environ.get("PATH", os.defpath))
    keys = tmp_path / "keys"
    keys.mkdir()
    operator = keygen(keys / "operator", "operator")
    producer = keygen(keys / "producer", "producer")
    intruder = keygen(keys / "intruder", "intruder")
    collection = tmp_path / "collection"
    point = collection / POINT
    point.mkdir(parents=True)
    manifest = json.dumps({"format": 1, "point": POINT, "created_at": CREATED, "artifacts": {}}).encode()
    (point / "manifest.json").write_bytes(manifest)
    sign(producer, "kalillac-disaster-recovery", point / "manifest.json")
    (point / "COMPLETE").write_bytes((hashlib.sha256(manifest).hexdigest() + "\n").encode())
    lab = type("Lab", (), {})()
    lab.tmp, lab.operator, lab.intruder, lab.producer, lab.collection, lab.point = (
        tmp_path, operator, intruder, producer, collection, point)
    lab.operator_signers = signers(tmp_path / "operator_signers", "kalillac-recovery-operator", operator)
    lab.allowed_signers = signers(tmp_path / "allowed_signers", "kalillac-backup", producer)
    return lab


def write_receipt(lab, text=None, key=None, name="receipt.txt"):
    path = lab.tmp / name
    path.write_bytes((text or receipt_text()).encode("ascii"))
    return path, sign(key or lab.operator, "kalillac-restore-rehearsal", path)


def run(lab, receipt, signature, **changes):
    arguments = dict(operator_signers=lab.operator_signers, collection=lab.collection,
                     allowed_signers=lab.allowed_signers, source_sha=SOURCE, source_revision="0015_finance_ledger",
                     release_commit=RELEASE, release_revision="0034_commercial_checkout_fence",
                     source_system_id=SYSTEM_ID, source_schema=SOURCE_SCHEMA, now=NOW)
    arguments.update(changes)
    return rehearsalcheck.check(receipt, signature, **arguments)


def refused(lab, receipt, signature, reason, **changes):
    with pytest.raises(rehearsalcheck.Refused, match=reason):
        run(lab, receipt, signature, **changes)


def test_a_signed_rehearsal_of_exactly_this_transition_is_verified(lab):
    values = run(lab, *write_receipt(lab))
    assert (values["point"], values["release_schema"]) == (POINT, RELEASE_SCHEMA)


def test_the_command_line_prints_one_verdict(lab, monkeypatch):
    receipt, signature = write_receipt(lab)
    monkeypatch.setattr(rehearsalcheck, "datetime", type("D", (datetime,), {"now": staticmethod(lambda tz=None: NOW)}))
    out = io.StringIO()
    code = rehearsalcheck.main(["--receipt", str(receipt), "--signature", str(signature), "--operator-signers",
                                str(lab.operator_signers), "--collection", str(lab.collection), "--allowed-signers",
                                str(lab.allowed_signers), "--source-sha", SOURCE, "--source-revision",
                                "0015_finance_ledger", "--release-commit", RELEASE, "--release-revision",
                                "0034_commercial_checkout_fence", "--source-system-id", SYSTEM_ID,
                                "--source-schema", SOURCE_SCHEMA], stdout=out)
    assert (code, out.getvalue()) == (0, f"REHEARSAL_VERIFIED {POINT} {RELEASE_SCHEMA}\n")
    out = io.StringIO()
    assert rehearsalcheck.main(["--receipt", str(receipt), "--signature", str(signature), "--operator-signers",
                                str(lab.operator_signers), "--collection", str(lab.collection), "--allowed-signers",
                                str(lab.allowed_signers), "--source-sha", SOURCE, "--source-revision",
                                "0015_finance_ledger", "--release-commit", "b" * 40, "--release-revision",
                                "0034_commercial_checkout_fence", "--source-system-id", SYSTEM_ID,
                                "--source-schema", SOURCE_SCHEMA], stdout=out) == 2
    assert out.getvalue().startswith("REFUSED: ")


def test_a_receipt_signed_by_anyone_else_is_refused(lab):
    refused(lab, *write_receipt(lab, key=lab.intruder), "not signed by the recovery operator")


def test_a_receipt_edited_after_signing_is_refused(lab):
    receipt, signature = write_receipt(lab)
    receipt.write_bytes(receipt.read_bytes().replace(b"0034_commercial_checkout_fence", b"0034_commercial_checkout_fencf"))
    refused(lab, receipt, signature, "not signed")


@pytest.mark.parametrize("changes,reason", [
    ({"source_sha": "b" * 40}, "another transition .source_sha"),
    ({"source_revision": "0014_other"}, "another transition .source_revision"),
    ({"release_commit": "b" * 40}, "another transition .release_commit"),
    ({"release_revision": "0033_other"}, "another transition .release_revision"),
    # Matching revisions are not proof: another cluster, or a schema that is not production's, is refused.
    ({"source_system_id": "7312345678901234568"}, "another transition .source_system_id"),
    ({"source_schema": "3" * 64}, "another transition .source_schema"),
])
def test_a_rehearsal_of_another_transition_is_refused(lab, changes, reason):
    refused(lab, *write_receipt(lab, receipt_text(**changes)), reason)


@pytest.mark.parametrize("changes,reason", [
    ({"restore": "incomplete"}, "restore did not complete"),
    ({"source_qualified": "RESTORE_REFUSED"}, "not qualified .source_qualified"),
    ({"release_qualified": "RESTORE_REFUSED"}, "not qualified .release_qualified"),
    ({"point": "XYZ"}, "point is not"),
    ({"completed_at": "yesterday"}, "not a UTC time"),
    ({"source_system_id": "0123"}, "not a PostgreSQL system identifier"),
    ({"release_schema": "XYZ"}, "release_schema is not a schema digest"),
    ({"release_schema": SOURCE_SCHEMA}, "nothing was migrated"),
])
def test_a_failed_or_malformed_rehearsal_is_refused(lab, changes, reason):
    refused(lab, *write_receipt(lab, receipt_text(**changes)), reason)


@pytest.mark.parametrize("mutate,reason", [
    (lambda t: t.replace("kalillac-restore-rehearsal v2", "kalillac-restore-rehearsal v1"), "header"),
    (lambda t: t + "extra=1\n", "exactly the documented lines"),
    (lambda t: t.replace("target=", "tarGet="), "missing or out of order"),
    (lambda t: t.rstrip("\n"), "LF-terminated"),
])
def test_the_receipt_format_is_exact(lab, mutate, reason):
    refused(lab, *write_receipt(lab, mutate(receipt_text())), reason)


def test_an_old_rehearsal_or_one_from_the_future_is_refused(lab):
    receipt, signature = write_receipt(lab)
    refused(lab, receipt, signature, "older than 14 days", now=NOW + timedelta(days=14))
    assert run(lab, receipt, signature, now=NOW + timedelta(days=20), max_age_days=30)["point"] == POINT
    refused(lab, receipt, signature, "in the future", now=datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc))


def test_the_rehearsed_point_must_be_a_real_complete_producer_signed_point(lab):
    receipt, signature = write_receipt(lab)
    (lab.point / "COMPLETE").write_bytes(b"0" * 64 + b"\n")
    refused(lab, receipt, signature, "not complete")


def test_a_point_not_signed_by_the_producer_is_refused(lab):
    receipt, signature = write_receipt(lab)
    (lab.point / "manifest.json.sig").unlink()
    sign(lab.intruder, "kalillac-disaster-recovery", lab.point / "manifest.json")
    assert (lab.point / "manifest.json.sig").is_file()
    refused(lab, receipt, signature, "not signed by the backup producer")


def test_a_missing_point_or_one_created_after_the_rehearsal_is_refused(lab):
    receipt, signature = write_receipt(lab, receipt_text(point="f" * 32))
    refused(lab, receipt, signature, "not in the collection")
    receipt, signature = write_receipt(lab, receipt_text(completed_at="2026-12-18T03:00:00Z"), name="early.txt")
    refused(lab, receipt, signature, "created after the rehearsal")

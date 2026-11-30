"""JUnit gate for the dedicated stage-S3 CI job (.github/workflows/encryption-s3-verification.yml).

    python -I -B .github/scripts/encryption_s3_ci.py junit FILE [--report OUT]

Run from the repository root. Standard library only. The pytest JUnit report must hold exactly the test identities
listed in .github/encryption-s3/expected-tests.txt (SHA-256 and Git blob ID pinned below), each executed once and
passed: no failure, error or skip, nothing missing, nothing unexpected, and the per-file counts below. The report must
also be consistent: every count it declares (per suite, nested suites, a root total) must equal the counts of its
own testcases (encryption_s3_junit.py, shared with the control runner). An unreadable report fails with a readable
result. Prints a JSON report (and writes it with --report); exits 1 on any failed check.

The bootstrap, installer, environment and vector checks of the job are the accepted S1 checker's, unchanged.
Changing an expected value here is a reviewed change to the stage's verification, never a fix for a failing run.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import importlib.util
import pathlib
import sys

_SPEC = importlib.util.spec_from_file_location("encryption_s3_junit",
                                               pathlib.Path(__file__).resolve().with_name("encryption_s3_junit.py"))
_junit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_junit)

EXPECTED_TESTS = pathlib.Path(".github/encryption-s3/expected-tests.txt")
EXPECTED_TESTS_SHA256 = "a4ca91b25eb918abe4b97c3c1157bb14c75c8f9ec327997760e55a9e1b853110"
EXPECTED_TESTS_BLOB = "61a112fe1b19a4aa03ced089fbd33b1130c91fbc"
EXPECTED_PER_FILE = {
    "tests.test_epoch_authority_tickets": 91,
    "tests.test_epoch_authority_concurrency": 99,
    "tests.test_epoch_authority_probes": 8,
    "tests.test_epoch_authority_isolation": 8,
}
EXPECTED_TOTAL = 206


def check_junit(args) -> dict:
    checks, details = {}, {}
    data = EXPECTED_TESTS.read_bytes()
    checks["expected_list_pinned"] = hashlib.sha256(data).hexdigest() == EXPECTED_TESTS_SHA256
    checks["expected_list_blob"] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == EXPECTED_TESTS_BLOB
    expected = data.decode("utf-8").splitlines()
    checks["expected_list_size"] = len(expected) == len(set(expected)) == EXPECTED_TOTAL

    # The shared reader (also used by the control runner): every testcase with duplicates kept, the counts the
    # report declares and the counts its testcases show, and whether every declared count agrees with them.
    report = _junit.read(args.file)
    totals = report["declared"]
    executed = [identity for identity, _ in report["cases"]]
    outcomes = collections.Counter(outcome for _, outcome in report["cases"])
    duplicates = sorted(i for i, n in collections.Counter(executed).items() if n > 1)
    missing, unexpected = sorted(set(expected) - set(executed)), sorted(set(executed) - set(expected))
    per_file = collections.Counter(i.split("::", 1)[0] for i in executed)
    details.update(report_problem=report["problem"], consistency=report["consistency"], suite_totals=totals,
                   observed_totals=report["observed"], case_outcomes=dict(outcomes), executed=len(executed),
                   duplicates=duplicates, missing=missing, unexpected=unexpected, per_file=dict(per_file))
    checks["report_consistent"] = report["readable"] and report["consistent"]
    checks["suite_tests_total"] = totals["tests"] == EXPECTED_TOTAL
    checks["no_failures"] = totals["failures"] == 0 and "failure" not in "".join(outcomes)
    checks["no_errors"] = totals["errors"] == 0 and "error" not in "".join(outcomes)
    checks["no_skips"] = totals["skipped"] == 0 and "skipped" not in "".join(outcomes)
    checks["every_case_passed"] = outcomes.get("passed", 0) == EXPECTED_TOTAL == len(executed)
    checks["no_duplicates"] = not duplicates
    checks["no_missing_tests"] = not missing
    checks["no_unexpected_tests"] = not unexpected
    checks["per_file_counts"] = dict(per_file) == EXPECTED_PER_FILE
    return {"checks": checks, "details": details}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    junit = sub.add_parser("junit")
    junit.add_argument("file")
    junit.add_argument("--report")
    args = parser.parse_args(argv)
    result = check_junit(args)
    result["command"] = args.command
    result["passed"] = all(result["checks"].values())
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.report:
        pathlib.Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

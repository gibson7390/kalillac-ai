"""Checks for the dedicated encryption-foundation CI job (.github/workflows/encryption-foundation-verification.yml).

    python -B -I .github/scripts/encryption_foundation_ci.py environment --requirements FILE [--exact] [--report OUT]
    python -B -I .github/scripts/encryption_foundation_ci.py vectors [--report OUT]
    python -B -I .github/scripts/encryption_foundation_ci.py junit FILE [--report OUT]

Run from the repository root. Standard library only, except `environment`, which also asks the installed
cryptography library which OpenSSL it uses and whether AES-GCM-SIV is available. Each command prints a JSON report
(and writes it with --report) and exits 1 on any failed check.

* environment: exact Python version; every pinned distribution installed at exactly its pinned version; with
  --exact, nothing else installed apart from pip itself; the OpenSSL that cryptography uses; AES-GCM-SIV present.
* vectors: the SHA-256 of the five vector files equals the values the independent foundation acceptance recorded
  (correction-acceptance/evidence/source-and-vector-provenance.json), and the golden file holds 14 records,
  3 files, 2 wraps and 2 key check values.
* junit: the pytest JUnit report holds exactly the 618 test identities listed in
  .github/encryption-foundation/expected-tests.txt (whose own SHA-256 is pinned below), each executed once and
  passed: no failure, error or skip, nothing missing, nothing unexpected, the per-file counts 69 / 360 / 6 / 183.

Changing any expected value here is a reviewed change to the accepted foundation's verification, never a fix for a
failing run.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ET

PYTHON_VERSION = (3, 12, 15)
OPENSSL_VERSION_TEXT = "OpenSSL 4.0.3 29 Sep 2026"   # bundled in the pinned cryptography 50.0.2 wheels

VECTOR_DIR = pathlib.Path("candidate/tests/vectors/encryption_foundation")
VECTOR_SHA256 = {
    "kalillac_golden_vectors.json": "fc4d764015ca32fcf53eb101b57ad9593bd517e84847d39db4df7ae521433d79",
    "rfc4231_hmac_sha256.json": "30af50d5b5bcb2ab116fb43807fa771b59fb06dd931224df661bdcd28ebb4e6d",
    "rfc5869_hkdf_sha256.json": "86afbdf8a86c52c96b0b8d40dd4f6085dda090af21b535c26ef082cf1aef8b3b",
    "rfc8452_aes256_gcm_siv.json": "cd7c9a6b7ccef29138cdd98c5d32c380d2c16f48cdad6f531d9dc499a9ffd725",
    "wycheproof_aes256_gcm_siv.json": "031f854c0f1c6d0f6f25c2e056361e5b0581a147449019eb01e7811985ee0067",
}
GOLDEN_COUNTS = {"records": 14, "files": 3, "wraps": 2, "kcvs": 2}

EXPECTED_TESTS = pathlib.Path(".github/encryption-foundation/expected-tests.txt")
EXPECTED_TESTS_SHA256 = "de5169896528e3060ac8d4ea854c0e5cfd2c330fb35a303ed9b7f9eed0f4a17a"
EXPECTED_PER_FILE = {
    "tests.test_encryption_foundation_vectors": 69,
    "tests.test_encryption_foundation_formats": 360,
    "tests.test_encryption_foundation_isolation": 6,
    "tests.test_encryption_foundation_key_boundaries": 183,
}
EXPECTED_TOTAL = 618
ALWAYS_PRESENT = {"pip"}   # the interpreter's own installer


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins(requirements: pathlib.Path) -> dict[str, str]:
    pins = {}
    for line in requirements.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)", line)
        if match:
            pins[_canonical(match.group(1))] = match.group(2)
    return pins


def check_environment(args) -> dict:
    import importlib.metadata as metadata

    checks, details = {}, {}
    checks["python_version"] = tuple(sys.version_info[:3]) == PYTHON_VERSION
    details["python_version"] = ".".join(map(str, sys.version_info[:3]))
    checks["cpython"] = sys.implementation.name == "cpython"
    pins = _pins(pathlib.Path(args.requirements))
    installed = {_canonical(d.metadata["Name"]): d.version for d in metadata.distributions()}
    mismatched = {n: {"pinned": v, "installed": installed.get(n)} for n, v in pins.items() if installed.get(n) != v}
    extra = sorted(n for n in installed if n not in pins and n not in ALWAYS_PRESENT)
    checks["pinned_distributions_exact"] = bool(pins) and not mismatched
    details["pinned"] = len(pins)
    details["mismatched"] = mismatched
    details["extra_distributions"] = extra
    if args.exact:
        checks["no_unpinned_distributions"] = not extra
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.backends.openssl import backend
    from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV
    details["openssl"] = backend.openssl_version_text()
    checks["openssl_version"] = details["openssl"] == OPENSSL_VERSION_TEXT
    try:
        AESGCMSIV(bytes(32))
        checks["aes_gcm_siv_available"] = True
    except UnsupportedAlgorithm:
        checks["aes_gcm_siv_available"] = False
    return {"checks": checks, "details": details}


def check_vectors(args) -> dict:
    checks, details = {}, {}
    for name, expected in VECTOR_SHA256.items():
        path = VECTOR_DIR / name
        actual = _sha256(path) if path.is_file() else None
        details[name] = actual
        checks[f"sha256:{name}"] = actual == expected
    present = sorted(p.name for p in VECTOR_DIR.iterdir() if p.is_file()) if VECTOR_DIR.is_dir() else []
    checks["no_unexpected_vector_files"] = present == sorted(VECTOR_SHA256)
    details["vector_files_present"] = present
    golden = json.loads((VECTOR_DIR / "kalillac_golden_vectors.json").read_text(encoding="utf-8"))
    counts = {k: len(golden.get(k, ())) for k in GOLDEN_COUNTS}
    details["golden_counts"] = counts
    checks["golden_counts"] = counts == GOLDEN_COUNTS
    return {"checks": checks, "details": details}


def check_junit(args) -> dict:
    checks, details = {}, {}
    expected_bytes = EXPECTED_TESTS.read_bytes()
    checks["expected_list_pinned"] = hashlib.sha256(expected_bytes).hexdigest() == EXPECTED_TESTS_SHA256
    expected = expected_bytes.decode("utf-8").splitlines()
    checks["expected_list_size"] = len(expected) == len(set(expected)) == EXPECTED_TOTAL

    root = ET.parse(args.file).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    totals = collections.Counter()
    for suite in suites:
        for key in ("tests", "failures", "errors", "skipped"):
            totals[key] += int(suite.get(key, "0"))
    details["suite_totals"] = dict(totals)
    executed, outcomes = [], collections.Counter()
    for case in root.iter("testcase"):
        identity = f"{case.get('classname')}::{case.get('name')}"
        executed.append(identity)
        kinds = {child.tag for child in case} & {"failure", "error", "skipped"}
        outcomes["passed" if not kinds else "+".join(sorted(kinds))] += 1
    details["case_outcomes"] = dict(outcomes)
    duplicates = sorted(i for i, n in collections.Counter(executed).items() if n > 1)
    missing = sorted(set(expected) - set(executed))
    unexpected = sorted(set(executed) - set(expected))
    per_file = collections.Counter(i.split("::", 1)[0] for i in executed)
    details.update(executed=len(executed), duplicates=duplicates, missing=missing, unexpected=unexpected,
                   per_file=dict(per_file))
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
    env = sub.add_parser("environment")
    env.add_argument("--requirements", required=True)
    env.add_argument("--exact", action="store_true")
    sub.add_parser("vectors")
    junit = sub.add_parser("junit")
    junit.add_argument("file")
    for p in (env, sub.choices["vectors"], junit):
        p.add_argument("--report")
    args = parser.parse_args(argv)
    result = {"environment": check_environment, "vectors": check_vectors, "junit": check_junit}[args.command](args)
    result["command"] = args.command
    result["passed"] = all(result["checks"].values())
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.report:
        pathlib.Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

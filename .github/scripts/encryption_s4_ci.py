"""Stage-S4 evidence oracle: the hosted S4 gate and the attribution rule of every S4 negative control.

    python -I -B .github/scripts/encryption_s4_ci.py gate --inventory FILE \
        --report PATH --owns tests.test_a,tests.test_b [--report PATH --owns ...] [--out SUMMARY.json]

Standard library only. One implementation of three rules, used by the workflow and by the control runner alike:

read(path, owns)
    A pytest JUnit report, read strictly. It is valid only if: the file exists and is well-formed XML; the root is
    <testsuites> holding only <testsuite> elements, each holding only <testcase> elements (plus <properties>,
    <system-out>, <system-err>); no testcase sits anywhere else (outside a suite, nested in a testcase or in a nested
    suite); every testcase has a classname that is one of the modules the report owns and a test-function name;
    every testcase's children are only <failure>, <error>, <skipped>, <system-out>, <system-err>, <properties>; every
    suite declares tests/failures/errors/skipped as non-negative integers equal to its own testcases, and the root's
    declared counts (when present) equal the sum. Each case gets one outcome: "passed", "failed" (a call-phase
    <failure>), "setup_error" / "teardown_error" (an <error> pytest attributes to that phase), "error" (any other
    <error>), "skipped", or a "+"-joined combination (never acceptable anywhere).

gate(reports, inventory)
    The hosted rule: every report valid, and the identities across all reports exactly the inventory (none missing,
    none unexpected, none duplicated), each passed.

attribute(report, exit_code, baseline, intended)
    The control rule. A mutant run is DETECTED only if: its report is valid; the exit code is 1; its identities are
    exactly the baseline identities, each once; every identity not intended passed; and every intended identity has
    exactly its declared outcome - "failed" (a call-phase failure) or, only where declared, "setup_error" - with the
    declared marker in that failure's or error's own message or text. A missing identity, an unrelated setup error,
    an unqualified error at an intended identity, a failure without its marker, a skip, a teardown error or a
    duplicate is never detection. baseline_ok is the matching rule for the unmutated run (exit 0, exact baseline,
    all passed).

Nothing printed or written by the gate contains a failure message, a captured output or an identity outside the
inventory: identities from the inventory (repository text) are printed as they are; any other identity only as a
16-hex SHA-256 digest. Exit codes: 0 every check holds, 1 otherwise (2 for a usage error).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ET

COUNTS = ("tests", "failures", "errors", "skipped")
CASE_CHILDREN = {"failure", "error", "skipped", "system-out", "system-err", "properties"}
SUITE_CHILDREN = {"testcase", "properties", "system-out", "system-err"}
_NAME = re.compile(r"test_[A-Za-z0-9_]+(\[[^\]\n]*\])?\Z")
_MODULE = re.compile(r"tests\.test_[a-z0-9_]+\Z")
DECLARABLE = {"failed", "setup_error"}


def digest(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def _outcome(case) -> tuple[str, str]:
    """The case's outcome and the text of its non-passing children (message attributes and bodies)."""
    parts, texts = [], []
    for child in case:
        if child.tag == "failure":
            parts.append("failed")
        elif child.tag == "error":
            message = child.get("message") or ""
            parts.append("setup_error" if message.startswith("failed on setup with") else
                         "teardown_error" if message.startswith("failed on teardown with") else "error")
        elif child.tag == "skipped":
            parts.append("skipped")
        else:
            continue
        texts.append((child.get("message") or "") + "\n" + (child.text or ""))
    return ("+".join(sorted(parts)) or "passed"), "\n".join(texts)


def _declared(element):
    values = {}
    for key in COUNTS:
        value = element.get(key)
        if value is None:
            values[key] = None
        elif value.isascii() and value.isdecimal():
            values[key] = int(value)
        else:
            values[key] = "invalid"
    return values


def _count(outcomes):
    counts = dict.fromkeys(COUNTS, 0)
    for outcome in outcomes:
        counts["tests"] += 1
        parts = outcome.split("+")
        counts["failures"] += "failed" in parts
        counts["errors"] += any(p in ("setup_error", "teardown_error", "error") for p in parts)
        counts["skipped"] += "skipped" in parts
    return counts


def read(path, owns) -> dict:
    """See the module text. `owns`: the module classnames (e.g. tests.test_account_keys_unit) this report may hold."""
    owns = set(owns)
    result = {"valid": False, "problems": [], "cases": []}
    path = pathlib.Path(path)
    if not path.is_file():
        result["problems"].append("report_missing")
        return result
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        result["problems"].append("report_unreadable")
        return result
    problems = result["problems"]
    if root.tag != "testsuites":
        problems.append("root_not_testsuites")
        return result
    if any(child.tag != "testsuite" for child in root):
        problems.append("root_holds_other_than_suites")
    placed = set()
    outcomes_all = []
    for suite in (child for child in root if child.tag == "testsuite"):
        if any(child.tag not in SUITE_CHILDREN for child in suite):
            problems.append("suite_holds_unexpected_element")
        outcomes = []
        for case in (child for child in suite if child.tag == "testcase"):
            placed.add(id(case))
            classname, name = case.get("classname") or "", case.get("name") or ""
            if not _MODULE.match(classname) or not _NAME.match(name):
                problems.append("case_identity_malformed")
            elif classname not in owns:
                problems.append("case_outside_owned_modules")
            if any(child.tag not in CASE_CHILDREN for child in case):
                problems.append("case_holds_unexpected_element")
            outcome, text = _outcome(case)
            outcomes.append(outcome)
            result["cases"].append({"identity": f"{classname}::{name}", "outcome": outcome, "text": text})
        declared = _declared(suite)
        if any(value is None or value == "invalid" for value in declared.values()):
            problems.append("suite_counts_missing_or_invalid")
        elif declared != _count(outcomes):
            problems.append("suite_counts_disagree_with_cases")
        outcomes_all += outcomes
    if any(id(case) not in placed for case in root.iter("testcase")):
        problems.append("case_outside_a_suite")
    declared = _declared(root)
    if any(value == "invalid" for value in declared.values()):
        problems.append("root_counts_invalid")
    elif any(value is not None for value in declared.values()):
        observed = _count(outcomes_all)
        if any(value != observed[key] for key, value in declared.items() if value is not None):
            problems.append("root_counts_disagree_with_cases")
    if not result["cases"]:
        problems.append("report_without_cases")
    result["problems"] = sorted(set(problems))
    result["valid"] = not result["problems"]
    return result


def _identities(cases):
    seen, duplicates = set(), set()
    for case in cases:
        (duplicates if case["identity"] in seen else seen).add(case["identity"])
    return seen, duplicates


def gate(reports: list, inventory: set) -> dict:
    """reports: [read(...) results]. The hosted rule; returns named checks and sanitized details."""
    cases = [case for report in reports for case in report["cases"]]
    seen, duplicates = _identities(cases)
    not_passed = {case["identity"] for case in cases if case["outcome"] != "passed"}
    checks = {
        "every_report_valid": all(report["valid"] for report in reports) and bool(reports),
        "no_identity_missing": not (inventory - seen),
        "no_identity_unexpected": not (seen - inventory),
        "no_identity_duplicated": not duplicates,
        "every_identity_passed": not not_passed,
        "count_equals_inventory": len(cases) == len(inventory),
    }

    def shown(identities):
        return sorted(i if i in inventory else "digest:" + digest(i) for i in identities)
    return {"passed": all(checks.values()), "checks": checks, "expected": len(inventory), "ran": len(cases),
            "report_problems": sorted({p for report in reports for p in report["problems"]}),
            "missing": shown(inventory - seen), "unexpected": shown(seen - inventory),
            "duplicated": shown(duplicates), "not_passed": shown(not_passed)}


def baseline_ok(report: dict, exit_code: int, baseline: set) -> dict:
    seen, duplicates = _identities(report["cases"])
    checks = {"report_valid": report["valid"], "exit_code_zero": exit_code == 0,
              "identities_exactly_baseline": seen == baseline and not duplicates
              and len(report["cases"]) == len(baseline),
              "every_identity_passed": all(case["outcome"] == "passed" for case in report["cases"])}
    return {"ok": all(checks.values()), "checks": checks}


def attribute(report: dict, exit_code: int, baseline: set, intended: dict) -> dict:
    """intended: {identity: (outcome, marker)} with outcome "failed" or "setup_error" and a non-empty marker."""
    if not intended or any(o not in DECLARABLE or not m or i not in baseline for i, (o, m) in intended.items()):
        raise ValueError("a control must declare intended baseline identities with an outcome and a marker")
    seen, duplicates = _identities(report["cases"])
    by_identity = {case["identity"]: case for case in report["cases"]}
    as_declared = {}
    for identity, (outcome, marker) in intended.items():
        case = by_identity.get(identity)
        as_declared[identity] = bool(case) and case["outcome"] == outcome and marker in case["text"]
    checks = {
        "report_valid": report["valid"],
        "exit_code_one": exit_code == 1,
        "identities_exactly_baseline": seen == baseline and not duplicates and len(report["cases"]) == len(baseline),
        "every_other_identity_passed": all(case["outcome"] == "passed" for case in report["cases"]
                                           if case["identity"] not in intended),
        "every_intended_identity_as_declared": all(as_declared.values()),
    }
    return {"detected": all(checks.values()), "checks": checks,
            "intended": {identity: {"declared": intended[identity][0],
                                    "observed": by_identity[identity]["outcome"] if identity in by_identity
                                    else "not_run", "marker_found": as_declared[identity]}
                         for identity in sorted(intended)},
            "outcomes": {"passed": sum(c["outcome"] == "passed" for c in report["cases"]),
                         "not_passed": sorted((c["identity"], c["outcome"]) for c in report["cases"]
                                              if c["outcome"] != "passed")}}


def _inventory(path) -> set:
    raw = pathlib.Path(path).read_bytes()
    if b"\r" in raw or not raw.endswith(b"\n"):
        raise SystemExit("inventory must be LF-terminated lines")
    lines = raw.decode("utf-8").split("\n")[:-1]
    if len(set(lines)) != len(lines) or "" in lines or lines != sorted(lines):
        raise SystemExit("inventory must be sorted, unique, non-empty lines")
    return set(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Stage-S4 JUnit gate")
    commands = parser.add_subparsers(dest="command", required=True)
    gating = commands.add_parser("gate")
    gating.add_argument("--inventory", required=True)
    gating.add_argument("--report", action="append", required=True)
    gating.add_argument("--owns", action="append", required=True)
    gating.add_argument("--out")
    arguments = parser.parse_args(argv)
    if len(arguments.report) != len(arguments.owns):
        parser.error("every --report needs its --owns")
    inventory = _inventory(arguments.inventory)
    reports = [read(path, [m for m in owns.split(",") if m]) for path, owns in zip(arguments.report, arguments.owns)]
    summary = gate(reports, inventory)
    text = json.dumps(summary, indent=1, sort_keys=True)
    print(text)
    if arguments.out:
        pathlib.Path(arguments.out).write_text(text + "\n", encoding="utf-8")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

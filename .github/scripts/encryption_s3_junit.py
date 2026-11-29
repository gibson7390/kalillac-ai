"""Shared JUnit reading and consistency rules for the stage-S3 CI scripts: the S3 JUnit gate
(encryption_s3_ci.py) and the negative-control runner (encryption_s3_controls.py) both use exactly this code, so the
requirement is implemented once.

    report = read(path)

returns a dict:

* ``readable`` / ``problem``: False with "report_missing", "report_unreadable" (not well-formed XML),
  "report_not_junit" (root neither <testsuites> nor <testsuite>) or "report_without_cases";
* ``cases``: every <testcase> in document order, duplicates kept, as [identity, outcome], where identity is
  "classname::name" and outcome is "passed" or the sorted "+"-joined set of its failure / error / skipped children;
* ``observed``: counts computed from the testcases themselves (tests, failures, errors, skipped);
* ``declared``: the counts the report claims, summed over the top-level <testsuite> elements;
* ``consistency``: named checks, all of which must hold for the report to be ``consistent``:
  - ``counts_are_non_negative_integers``: every count attribute present anywhere is a decimal integer >= 0;
  - ``every_suite_declares_its_counts``: every <testsuite> carries tests, failures, errors and skipped;
  - ``every_suite_matches_its_cases``: every <testsuite> (at any nesting depth) declares exactly the counts of the
    testcases it contains;
  - ``root_totals_match_cases``: a <testsuites> root that declares counts declares exactly the counts of all
    testcases;
  - ``declared_totals_match_cases``: the summed top-level suite counts equal the observed counts.

Standard library only. Nothing here decides what a report must contain; callers compare ``cases`` and the totals
with their own expectations.
"""
from __future__ import annotations

import pathlib
import xml.etree.ElementTree as ET

COUNTS = ("tests", "failures", "errors", "skipped")
_TAG_COUNT = {"failure": "failures", "error": "errors", "skipped": "skipped"}


def _observed(element) -> dict:
    counts = dict.fromkeys(COUNTS, 0)
    for case in element.iter("testcase"):
        counts["tests"] += 1
        for tag in {child.tag for child in case} & set(_TAG_COUNT):
            counts[_TAG_COUNT[tag]] += 1
    return counts


def _declared(element) -> tuple[dict, bool]:
    """The count attributes an element carries, as integers (None where not a non-negative decimal integer)."""
    declared, valid = {}, True
    for key in COUNTS:
        value = element.get(key)
        if value is None:
            continue
        if value.isdecimal() and value.isascii():
            declared[key] = int(value)
        else:
            declared[key], valid = None, False
    return declared, valid


def _unreadable(problem: str) -> dict:
    return {"readable": False, "problem": problem, "cases": [], "observed": dict.fromkeys(COUNTS, 0),
            "declared": dict.fromkeys(COUNTS, None), "consistency": {}, "consistent": False}


def read(path) -> dict:
    path = pathlib.Path(path)
    if not path.is_file():
        return _unreadable("report_missing")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return _unreadable("report_unreadable")
    if root.tag not in ("testsuites", "testsuite"):
        return _unreadable("report_not_junit")
    cases = []
    for case in root.iter("testcase"):
        tags = sorted({child.tag for child in case} & set(_TAG_COUNT))
        cases.append([f"{case.get('classname')}::{case.get('name')}", "+".join(tags) or "passed"])
    if not cases:
        return _unreadable("report_without_cases")

    suites = list(root.iter("testsuite"))
    top = [root] if root.tag == "testsuite" else [s for s in root if s.tag == "testsuite"]
    integers, declares_all, suites_match = True, True, True
    for suite in suites:
        declared, valid = _declared(suite)
        integers &= valid
        declares_all &= set(declared) == set(COUNTS)
        observed = _observed(suite)
        suites_match &= all(declared[k] == observed[k] for k in declared)
    root_match = True
    if root.tag == "testsuites":
        declared, valid = _declared(root)
        integers &= valid
        observed = _observed(root)
        root_match = all(declared[k] == observed[k] for k in declared)
    observed = _observed(root)
    summed = dict.fromkeys(COUNTS, 0)
    for suite in top:
        declared, _ = _declared(suite)
        for key in COUNTS:
            value = declared.get(key)
            summed[key] = None if value is None or summed[key] is None else summed[key] + value
    consistency = {
        "counts_are_non_negative_integers": integers,
        "every_suite_declares_its_counts": declares_all and bool(suites),
        "every_suite_matches_its_cases": suites_match,
        "root_totals_match_cases": root_match,
        "declared_totals_match_cases": summed == observed,
    }
    return {"readable": True, "problem": None, "cases": cases, "observed": observed, "declared": summed,
            "consistency": consistency, "consistent": all(consistency.values())}

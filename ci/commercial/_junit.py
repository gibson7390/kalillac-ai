"""JUnit reading for the commercial backend workflow (Python 3.12 stdlib only).

pytest (run from candidate/ with --rootdir=.) writes one <testcase classname="tests.test_x[.TestClass]"
name="test_y[param]" time="..."> per test. `parse` turns them into pytest node ids
("tests/test_x.py::TestClass::test_y[param]") with one outcome per id: "error" > "failed" > "skipped" > "passed" (a
test that failed and also errored in teardown counts once, as an error). A collection error is a testcase with an
empty classname and the dotted module as its name; it becomes the id "tests/test_x.py" with outcome "error".

The report is also checked for consistency (after the stage-S3 precedent, .github/scripts/encryption_s3_junit.py):
every count a <testsuite> declares must equal the counts of the testcases it contains. An unknown structure (root
neither <testsuites> nor <testsuite>, unparsable XML, a missing file) is reported as unreadable, never as "no tests".

Raw failure messages are returned only to evidence.py, which passes them through sanitize.safe_text; nothing here
prints anything.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
COUNTS = ("tests", "failures", "errors", "skipped")
_TAG_COUNT = {"failure": "failures", "error": "errors", "skipped": "skipped"}


def node_id(classname: str, name: str, root: Path | None = None) -> str:
    """Rebuild a pytest node id. With `root` (the pytest rootdir, `candidate/`), the longest dotted prefix of the
    classname that exists as a .py file is the module; otherwise components that start with "Test" are classes."""
    parts = [p for p in classname.split(".") if p]
    if not parts:                                   # collection error: name is the dotted module path
        return name if name.endswith(".py") else name.replace(".", "/") + ".py"
    split = None
    if root is not None:
        for i in range(len(parts), 0, -1):
            if (root / Path(*parts[:i])).with_suffix(".py").is_file():
                split = i
                break
    if split is None:
        split = next((i for i, p in enumerate(parts) if p.startswith("Test") and i > 0), len(parts))
    module = "/".join(parts[:split]) + ".py"
    return "::".join([module, *parts[split:], name])


def base_id(nid: str) -> str:
    """The node id without its parametrization. Paths and identifiers never contain '[', so everything from the
    first '[' on is the parameter part (which may itself contain '::' or '[')."""
    return nid.split("[", 1)[0]


def param_part(nid: str) -> str:
    """The parametrization suffix ('[...]') of a node id, or ''."""
    return nid[len(base_id(nid)):]


def outcome(case: ET.Element) -> str:
    tags = {child.tag for child in case}
    if "error" in tags:
        return "error"
    if "failure" in tags:
        return "failed"
    if "skipped" in tags:
        return "skipped"
    return "passed"


def _declared(element) -> tuple[dict, bool]:
    declared, valid = {}, True
    for key in COUNTS:
        value = element.get(key)
        if value is None:
            continue
        if value.isascii() and value.isdecimal():
            declared[key] = int(value)
        else:
            declared[key], valid = None, False
    return declared, valid


def _observed(element) -> dict:
    counts = dict.fromkeys(COUNTS, 0)
    for case in element.iter("testcase"):
        counts["tests"] += 1
        for tag in {child.tag for child in case} & set(_TAG_COUNT):
            counts[_TAG_COUNT[tag]] += 1
    return counts


def _duration(case: ET.Element) -> float | None:
    try:
        value = float(case.get("time", ""))
    except ValueError:
        return None
    return round(value, 3) if value >= 0 else None


def _detail(case: ET.Element) -> tuple[str | None, str | None]:
    """(type, message) of the most severe failure/error/skipped child, raw (the caller sanitizes)."""
    for tag in ("error", "failure", "skipped"):
        child = case.find(tag)
        if child is not None:
            message = child.get("message")
            if not message:
                message = (child.text or "").strip()
            return child.get("type"), message
    return None, None


def parse(path: Path, root: Path | None = None) -> dict:
    """{readable, problem, consistent, cases: {id: {outcome, time, type, message}}, raw_cases, duplicates}."""
    report = {"readable": False, "problem": None, "consistent": False, "cases": {}, "raw_cases": 0,
              "duplicates": 0}
    if not Path(path).is_file():
        report["problem"] = "report-missing"
        return report
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        report["problem"] = "report-unreadable"
        return report
    top = tree.getroot()
    if top.tag not in ("testsuites", "testsuite"):
        report["problem"] = "report-not-junit"
        return report
    cases: dict[str, dict] = {}
    raw = 0
    for case in top.iter("testcase"):
        raw += 1
        nid = node_id(case.get("classname", "") or "", case.get("name", "") or "", root)
        new = outcome(case)
        if nid in cases:
            report["duplicates"] += 1
            if RANK[new] < RANK[cases[nid]["outcome"]]:
                continue
        kind, message = _detail(case)
        cases[nid] = {"outcome": new, "time": _duration(case), "type": kind, "message": message}
    suites = list(top.iter("testsuite"))
    consistent = bool(suites)
    for suite in suites:
        declared, valid = _declared(suite)
        observed = _observed(suite)
        consistent &= valid and set(declared) == set(COUNTS) and all(declared[k] == observed[k] for k in declared)
    if top.tag == "testsuites":
        declared, valid = _declared(top)
        observed = _observed(top)
        consistent &= valid and all(declared[k] == observed[k] for k in declared)
    report.update(readable=True, consistent=consistent, cases=cases, raw_cases=raw,
                  problem=None if raw else "report-without-cases")
    return report


def read(path: Path, root: Path | None = None) -> dict[str, str]:
    """{node id: outcome} for every testcase. Raises ValueError on a missing, unreadable or non-JUnit file."""
    report = parse(path, root)
    if not report["readable"]:
        raise ValueError(report["problem"])
    return {nid: case["outcome"] for nid, case in report["cases"].items()}


def counts(results: dict[str, str]) -> dict[str, int]:
    """Totals in the summary's vocabulary: tests, passed, failures, errors, skipped."""
    values = list(results.values())
    return {"tests": len(values), "passed": values.count("passed"), "failures": values.count("failed"),
            "errors": values.count("error"), "skipped": values.count("skipped")}


def non_passing(results: dict[str, str], kinds=("failed", "error")) -> list[str]:
    return sorted(nid for nid, o in results.items() if o in kinds)

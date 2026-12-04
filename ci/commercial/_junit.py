"""Shared JUnit reading for the commercial backend workflow (Python 3.12 stdlib only).

pytest writes one <testcase classname="tests.test_x[.TestClass]" name="test_y[param]"> per test. This module turns
those into pytest node ids ("tests/test_x.py::TestClass::test_y[param]") and one outcome per id:
"error" > "failed" > "skipped" > "passed" (a test that failed and also errored in teardown counts once, as an
error). A collection error is reported by pytest as a testcase with an empty classname and the module as its name;
it becomes the id "tests/test_x.py" with outcome "error".
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


def node_id(classname: str, name: str, root: Path | None = None) -> str:
    """Rebuild a pytest node id. With `root` (the pytest rootdir, `candidate/`), the longest dotted prefix of the
    classname that exists as a .py file is the module; otherwise components that start with "Test" are classes."""
    parts = [p for p in classname.split(".") if p]
    if not parts:                                   # collection error: name is the dotted module path
        return name.replace(".", "/") + ".py" if not name.endswith(".py") else name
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


def outcome(case: ET.Element) -> str:
    tags = {child.tag for child in case}
    if "error" in tags:
        return "error"
    if "failure" in tags:
        return "failed"
    if "skipped" in tags:
        return "skipped"
    return "passed"


def read(path: Path, root: Path | None = None) -> dict[str, str]:
    """{node id: outcome} for every testcase in a JUnit file. Raises on a missing or malformed file."""
    tree = ET.parse(path)
    results: dict[str, str] = {}
    for case in tree.getroot().iter("testcase"):
        nid = node_id(case.get("classname", ""), case.get("name", ""), root)
        new = outcome(case)
        if RANK[new] >= RANK.get(results.get(nid, "passed"), 0):
            results[nid] = new
    return results


def counts(results: dict[str, str]) -> dict[str, int]:
    """Totals in the summary's vocabulary: tests, passed, failures, errors, skipped."""
    values = list(results.values())
    return {"tests": len(values), "passed": values.count("passed"), "failures": values.count("failed"),
            "errors": values.count("error"), "skipped": values.count("skipped")}


def non_passing(results: dict[str, str], kinds=("failed", "error")) -> list[str]:
    return sorted(nid for nid, o in results.items() if o in kinds)

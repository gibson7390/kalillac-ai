"""Gate for ops-monitoring-verification: a JUnit file must exist and show tests >= minimum, with no failure, no
error and no skip. Prints only counts and the ids of tests that did not pass (never their output)."""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ElementTree


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1].isdigit():
        print("usage: ops_junit_gate.py <junit.xml> <minimum>")
        return 2
    try:
        root = ElementTree.parse(argv[0]).getroot()
    except (OSError, ElementTree.ParseError):
        print("::error::no JUnit result (the suite did not run or crashed before reporting)")
        return 1
    cases = list(root.iter("testcase"))
    bad = []
    for case in cases:
        for kind in ("failure", "error", "skipped"):
            if case.find(kind) is not None:
                bad.append(f"{kind}: {case.get('classname')}::{case.get('name')}")
    errors = sum(int(s.get("errors", 0)) for s in root.iter("testsuite"))
    print(f"tests={len(cases)} not_passed={len(bad)} suite_errors={errors} minimum={argv[1]}")
    for line in bad:
        print("::error::" + line)
    if errors and not bad:
        print("::error::collection or suite-level errors")
    if len(cases) < int(argv[1]):
        print(f"::error::only {len(cases)} tests ran; at least {argv[1]} are required")
    return 0 if not bad and not errors and len(cases) >= int(argv[1]) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

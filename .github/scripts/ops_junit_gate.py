"""Gate for ops-monitoring-verification. Passes only when ALL hold:

* the suite's own exit status (the file the run step wrote) is 0: a crash, an internal error or an interrupted
  run fails here even if a partial JUnit file looks clean;
* the JUnit file exists and shows no failure, no error and no skip;
* the tests it reports are EXACTLY the pinned identities (--expected): none missing, none extra, none twice, so
  a deleted, renamed or newly skipped-at-collection test cannot pass unnoticed; and at least <minimum> ran.

Prints only counts and test ids (never test output).

    ops_junit_gate.py <junit.xml> <minimum> --status <file> --expected <ids file>
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ElementTree


def identity(case) -> str:
    """module[::Class...]::name, whatever rootdir pytest chose (the dotted classname is cut at the module)."""
    parts = (case.get("classname") or "").split(".")
    while parts and not parts[0].startswith("test_"):
        parts.pop(0)
    return "::".join(parts + [case.get("name") or ""])


def main(argv: list[str]) -> int:
    if len(argv) != 6 or not argv[1].isdigit() or argv[2] != "--status" or argv[4] != "--expected":
        print("usage: ops_junit_gate.py <junit.xml> <minimum> --status <file> --expected <ids file>")
        return 2
    failed = False
    try:
        status = open(argv[3], encoding="utf-8").read().strip()
    except OSError:
        status = "missing"
    if status != "0":
        print(f"::error::the suite exited with status {status} (it must be 0)")
        failed = True
    try:
        expected = [line.strip() for line in open(argv[5], encoding="utf-8")
                    if line.strip() and not line.startswith("#")]
    except OSError:
        print("::error::the pinned test identities are missing")
        return 1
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
    seen = [identity(case) for case in cases]
    missing = sorted(set(expected) - set(seen))
    extra = sorted(set(seen) - set(expected))
    twice = sorted({i for i in seen if seen.count(i) > 1})
    print(f"tests={len(cases)} expected={len(expected)} not_passed={len(bad)} suite_errors={errors} "
          f"missing={len(missing)} extra={len(extra)} duplicated={len(twice)} minimum={argv[1]} status={status}")
    for line in bad:
        print("::error::" + line)
    for name in missing:
        print("::error::missing: " + name)
    for name in extra:
        print("::error::not pinned: " + name)
    for name in twice:
        print("::error::reported twice: " + name)
    if errors and not bad:
        print("::error::collection or suite-level errors")
    if len(cases) < int(argv[1]):
        print(f"::error::only {len(cases)} tests ran; at least {argv[1]} are required")
    failed = failed or bool(bad or errors or missing or extra or twice) or len(cases) < int(argv[1])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

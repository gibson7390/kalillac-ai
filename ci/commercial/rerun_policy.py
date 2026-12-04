"""Diagnostic rerun policy for commercial-backend-verification (stdlib only).

After a failed initial run, a diagnostic rerun is allowed only when EVERY failing or erroring test id of the initial
JUnit matches an entry of infra-rerun-allowlist.txt. Then exactly those ids are rerun once, into a separate
`<suite>-rerun.xml`. The rerun is evidence for a human, never a pass: the job keeps the initial exit status and the
summary fails the workflow for any initial failure, whatever the rerun shows.

No rerun when: the initial run passed; it produced no readable JUnit (crash, timeout); it exited non-zero without a
failing test (internal or usage error); any failing id is not allowlisted; more than MAX_IDS ids would be rerun.

Allowlist format, one entry per line (blank lines and lines starting with '#' are ignored):
    <test id pattern> | <infrastructure reason, at least 20 characters>
A pattern is a pytest node id relative to candidate/, matched literally over the whole id; '*' is the only
wildcard (any characters). Brackets in parametrized ids are literal. A malformed file is an error, never "no
entries".

Usage:
  python ci/commercial/rerun_policy.py check [--allowlist FILE]
  python ci/commercial/rerun_policy.py decide --junit FILE --exit-code N [--root candidate] [--allowlist FILE]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _junit  # noqa: E402

DEFAULT_ALLOWLIST = Path(__file__).resolve().parent / "infra-rerun-allowlist.txt"
MAX_IDS = 10
MIN_REASON = 20


@dataclass(frozen=True)
class Entry:
    pattern: str
    reason: str
    line: int

    def matches(self, nid: str) -> bool:
        regex = ".*".join(re.escape(part) for part in self.pattern.split("*"))
        return re.fullmatch(regex, nid) is not None


def load_allowlist(path: Path = DEFAULT_ALLOWLIST) -> list[Entry]:
    """Parse and validate the allowlist; raises ValueError naming the first bad line."""
    entries = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern, sep, reason = (part.strip() for part in line.partition(" | "))
        if not sep or not pattern or len(reason) < MIN_REASON:
            raise ValueError(f"{path.name}:{number}: expected '<pattern> | <reason of {MIN_REASON}+ characters>'")
        if not pattern.startswith("tests/") or ".py" not in pattern or pattern.strip("*") == "":
            raise ValueError(f"{path.name}:{number}: pattern must be a node id under tests/")
        entries.append(Entry(pattern, reason, number))
    return entries


def decide(junit: Path, exit_code: int, root: Path | None, entries: list[Entry]) -> dict:
    """The rerun decision as a JSON-ready dict: {"rerun": bool, "ids": [...], "reason": str, "matches": {...}}."""
    decision = {"rerun": False, "ids": [], "reason": "", "matches": {}, "initial_exit": exit_code}
    if exit_code == 0:
        decision["reason"] = "initial run passed"
        return decision
    try:
        results = _junit.read(junit, root)
    except Exception as exc:  # noqa: BLE001 - any unreadable or malformed report means no rerun
        decision["reason"] = f"no readable initial JUnit ({type(exc).__name__})"
        return decision
    failing = _junit.non_passing(results)
    if not failing:
        decision["reason"] = f"exit {exit_code} without a failing test (crash, usage or internal error)"
        return decision
    unlisted = []
    for nid in failing:
        entry = next((e for e in entries if e.matches(nid)), None)
        if entry is None:
            unlisted.append(nid)
        else:
            decision["matches"][nid] = {"line": entry.line, "reason": entry.reason}
    if unlisted:
        decision["matches"] = {}
        decision["reason"] = f"{len(unlisted)} failing id(s) not on the infrastructure allowlist"
        decision["unlisted"] = unlisted
        return decision
    if len(failing) > MAX_IDS:
        decision["matches"] = {}
        decision["reason"] = f"{len(failing)} failing ids exceed the rerun limit of {MAX_IDS}"
        return decision
    decision.update(rerun=True, ids=failing,
                    reason="every failing id is allowlisted; one diagnostic rerun (never a pass)")
    return decision


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "decide"))
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST)
    parser.add_argument("--junit", type=Path)
    parser.add_argument("--exit-code", type=int)
    parser.add_argument("--root", type=Path, default=Path("candidate"))
    args = parser.parse_args(argv)
    try:
        entries = load_allowlist(args.allowlist)
    except (OSError, ValueError) as exc:
        print(f"::error::rerun allowlist invalid: {exc}")
        return 2
    if args.command == "check":
        for e in entries:
            print(f"allowlisted: {e.pattern}")
        return 0
    if args.junit is None or args.exit_code is None:
        parser.error("decide needs --junit and --exit-code")
    print(json.dumps(decide(args.junit, args.exit_code, args.root.resolve(), entries), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

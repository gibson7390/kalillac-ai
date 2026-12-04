"""Run one non-pytest verification tool and record whether it met its committed expectation (stdlib only).

    python ci/commercial/run_tool.py --tool NAME --raw DIR [--cwd DIR] [--deadline-minutes N] -- COMMAND [ARGS...]

The expectation (catalogue.TOOLS[NAME]) is committed code, never workflow text. The tool's output goes only to
RAW/tool-<NAME>.log (never printed, never uploaded); RAW/tool-<NAME>.json records the structured result: exit status,
timing, the expectation and whether it was met. JSON results are reduced to the expected keys. Exit 1 unless met.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalogue  # noqa: E402
from run_suite import exit_category, run  # noqa: E402


def evaluate(spec: dict, rc: int, output: str) -> tuple[bool, dict]:
    """(met, observed) for one tool's expectation. `observed` holds only bounded, structured values."""
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    observed: dict = {"exit": rc}
    if rc != 0:
        return False, observed
    kind = spec["kind"]
    if kind == "exit0":
        return True, observed
    if kind == "line":
        hit = (spec["line"] in lines) if spec.get("where") == "any" else (bool(lines) and lines[-1] == spec["line"])
        observed["line_found"] = hit
        return hit, observed
    if kind == "json-last-line":
        try:
            result = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            result = None
        if not isinstance(result, dict):
            observed["json"] = "unreadable"
            return False, observed
        values = {}
        for key in spec.get("equals", {}):
            value = result.get(key)
            values[key] = value if isinstance(value, (int, bool)) or value is None else "<non-integer>"
        for key in spec.get("truthy", []):
            values[key] = bool(result.get(key))
        observed["json"] = values
        met = all(values[k] == v and type(values[k]) is type(v) for k, v in spec.get("equals", {}).items()) \
            and all(values[k] for k in spec.get("truthy", []))
        return met, observed
    raise ValueError(f"unknown expectation kind {kind!r}")


def main(argv: list[str]) -> int:
    if "--" not in argv:
        print(__doc__)
        return 2
    split = argv.index("--")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tool", required=True, choices=sorted(catalogue.TOOLS))
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--cwd", type=Path, default=Path("."))
    parser.add_argument("--deadline-minutes", type=float, default=15)
    args = parser.parse_args(argv[:split])
    command = argv[split + 1:]
    if not command:
        parser.error("no command")
    spec = catalogue.TOOLS[args.tool]
    raw = args.raw.resolve()
    raw.mkdir(parents=True, exist_ok=True)
    log = raw / f"tool-{args.tool}.log"
    rc, timed_out, seconds = run(command, args.cwd.resolve(), log, args.deadline_minutes * 60)
    met, observed = evaluate(spec, rc, log.read_bytes().decode("utf-8", errors="replace"))
    record = {"tool": args.tool, "job": spec["job"], "expectation": spec, "met": met and not timed_out,
              "exit_category": exit_category(rc), "timed_out": timed_out, "seconds": seconds, "observed": observed}
    (raw / f"tool-{args.tool}.json").write_bytes((json.dumps(record, indent=2) + "\n").encode("utf-8"))
    print(f"{args.tool}: exit {rc} ({exit_category(rc)}) in {seconds}s; expectation "
          f"{'met' if record['met'] else 'NOT met'}")
    return 0 if record["met"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

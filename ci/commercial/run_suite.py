"""Run one commercial-backend suite: initial pytest run, then at most one diagnostic rerun (stdlib only).

The selection comes from shard.py. pytest runs in `--root` (candidate/) as
    python -B -m pytest -p no:cacheprovider -q -ra --junitxml=RAW/<suite>.xml <selection>
and, with --pg disposable, inside `python -B tools/run_with_disposable_postgres.py --`, which creates a fresh
PostgreSQL 16 cluster for that one invocation (the rerun gets another one) and removes it afterwards. Neither
--keep-log nor --record is passed: no server log or cluster record is ever written to the raw directory.

Raw output stays in RAW (never printed whole): <suite>.xml/.log, <suite>-rerun.xml/.log and job.json. The console
gets only counts, the rerun decision and a redacted tail of the pytest log.

The initial run decides the exit status. A diagnostic rerun (rerun_policy.py) never turns it into a success.
Also non-zero: a missing listed path, a shard partition violation, an empty run, a timeout, and any skip when
--require-no-skips is given.

Usage: python ci/commercial/run_suite.py --suite NAME --raw DIR [--root candidate] [--pg disposable|none]
           [--deadline-minutes N] [--rerun-deadline-minutes N] [--require-no-skips] [--secret-env NAME ...]
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _junit  # noqa: E402
import rerun_policy  # noqa: E402
import sanitize  # noqa: E402
import shard  # noqa: E402

TIMEOUT_EXIT = 124
TAIL_LINES = 60


def pytest_command(selection: list[str], junit: Path, suite: str, pg: str) -> list[str]:
    cmd = [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "-ra",
           "-o", "junit_logging=no", "-o", f"junit_suite_name={suite}", f"--junitxml={junit}", *selection]
    if pg == "disposable":
        cmd = [sys.executable, "-B", "tools/run_with_disposable_postgres.py", "--", *cmd]
    return cmd


def run(cmd: list[str], cwd: Path, log: Path, deadline_s: float) -> tuple[int, bool, float]:
    """(exit status, timed out, seconds). Output goes to `log` only; the whole process group dies on timeout."""
    started = time.monotonic()
    with open(log, "wb") as out:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            rc = proc.wait(timeout=deadline_s)
            timed_out = False
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            rc, timed_out = TIMEOUT_EXIT, True
            out.write(f"\n[run_suite] killed after the {deadline_s:.0f}s deadline\n".encode())
    return rc, timed_out, round(time.monotonic() - started, 1)


def junit_counts(path: Path, root: Path) -> dict | None:
    try:
        return _junit.counts(_junit.read(path, root))
    except Exception:  # noqa: BLE001 - absent or malformed: reported as "no JUnit"
        return None


def print_tail(log: Path, ctx: dict) -> None:
    if not log.is_file():
        return
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-TAIL_LINES:]
    print(f"--- redacted tail of {log.name} ({len(lines)} lines) ---")
    print(sanitize.redact_text("\n".join(lines), ctx))
    print("--- end ---")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", required=True)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path("candidate"))
    parser.add_argument("--pg", choices=("disposable", "none"), default="none")
    parser.add_argument("--deadline-minutes", type=float, default=40)
    parser.add_argument("--rerun-deadline-minutes", type=float, default=10)
    parser.add_argument("--require-no-skips", action="store_true")
    parser.add_argument("--allowlist", type=Path, default=rerun_policy.DEFAULT_ALLOWLIST)
    parser.add_argument("--secret-env", action="append", default=[])
    args = parser.parse_args(argv)
    root, raw, suite = args.root.resolve(), args.raw.resolve(), args.suite
    raw.mkdir(parents=True, exist_ok=True)
    ctx = {"commit": os.environ.get("TARGET_SHA", ""),
           "secrets": [os.environ[n] for n in args.secret_env if len(os.environ.get(n, "")) >= 8]}

    selection, missing = shard.suite_args(suite, root)
    coverage = shard.verify(root) if suite.startswith("postgres-shard-") else []
    record = {"suite": suite, "commit": ctx["commit"], "pg": args.pg, "selection": selection,
              "missing_paths": missing, "coverage_problems": coverage, "require_no_skips": args.require_no_skips}
    for p in missing:
        print(f"::error::{suite}: listed test path is missing at this commit: {p}")
    for p in coverage:
        print(f"::error::{suite}: shard coverage: {p}")

    junit, log = raw / f"{suite}.xml", raw / f"{suite}.log"
    if selection:
        rc, timed_out, seconds = run(pytest_command(selection, junit, suite, args.pg), root, log,
                                     args.deadline_minutes * 60)
    else:
        rc, timed_out, seconds = 5, False, 0.0
        print(f"::error::{suite}: nothing to run")
    counts = junit_counts(junit, root)
    record["initial"] = {"exit": rc, "timed_out": timed_out, "seconds": seconds, "counts": counts}
    print(f"{suite}: initial exit {rc}{' (timeout)' if timed_out else ''} in {seconds}s; counts {counts}")
    print_tail(log, ctx)

    try:
        entries = rerun_policy.load_allowlist(args.allowlist)
        decision = rerun_policy.decide(junit, rc, root, entries) if not timed_out else {
            "rerun": False, "ids": [], "reason": "initial run timed out", "matches": {}, "initial_exit": rc}
    except (OSError, ValueError) as exc:
        decision = {"rerun": False, "ids": [], "reason": f"allowlist invalid: {exc}", "matches": {},
                    "initial_exit": rc}
        print(f"::error::{suite}: rerun allowlist invalid: {exc}")
    if rc != 0:
        print(f"{suite}: diagnostic rerun decision: {decision['reason']}")
    if decision["rerun"]:
        r_junit, r_log = raw / f"{suite}-rerun.xml", raw / f"{suite}-rerun.log"
        r_rc, r_timed_out, r_seconds = run(pytest_command(decision["ids"], r_junit, f"{suite}-rerun", args.pg),
                                           root, r_log, args.rerun_deadline_minutes * 60)
        decision["rerun_result"] = {"exit": r_rc, "timed_out": r_timed_out, "seconds": r_seconds,
                                    "counts": junit_counts(r_junit, root)}
        print(f"::warning::{suite}: diagnostic rerun of {len(decision['ids'])} allowlisted id(s) exited {r_rc}; "
              "this never makes the job pass - a human must classify the initial failure")
        print_tail(r_log, ctx)
    record["rerun"] = decision

    failed = rc != 0 or bool(missing) or bool(coverage) or counts is None or counts["tests"] == 0
    if args.require_no_skips and counts and counts["skipped"]:
        print(f"::error::{suite}: {counts['skipped']} test(s) skipped; this suite must run every test")
        failed = True
    record["job_failed"] = failed
    (raw / "job.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

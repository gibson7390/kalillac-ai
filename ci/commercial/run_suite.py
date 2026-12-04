"""Run one commercial-backend suite: the initial pytest run, then at most one diagnostic rerun (stdlib only).

The selection comes from catalogue.py (the same files the committed manifest lists). pytest runs in `--root`
(candidate/) as
    python [-I] -B -m pytest -p no:cacheprovider -q -rfE --rootdir=. -o junit_logging=no
        -o junit_log_passing_tests=false -o junit_suite_name=<suite> --junitxml=RAW/<suite>.xml <selection>
inside `tools/run_with_disposable_postgres.py --` for pg=disposable (a fresh PostgreSQL 16 cluster per invocation,
without --keep-log/--record, so no server log or cluster record is written), and behind `sudo -n` for sudo suites.

Raw output (<suite>.xml, <suite>.log and the rerun's) stays in RAW, which is never uploaded or printed. The run
record <suite>.run.json holds only structured values: selection, exit status and its category, timing, the required
environment (exact values of non-secret names, presence only for secret names) and the rerun decision. evidence.py
turns it and the JUnit into the uploaded evidence.

Exit status: non-zero for any non-zero pytest exit, a timeout, a missing listed path or a missing/wrong required
environment value. The diagnostic rerun never changes it.

Usage: python ci/commercial/run_suite.py --suite NAME --raw DIR [--root candidate]
           [--deadline-minutes N] [--rerun-deadline-minutes N]
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _junit  # noqa: E402
import catalogue  # noqa: E402
import rerun_policy  # noqa: E402

TIMEOUT_EXIT = 124
EXIT_CATEGORIES = {0: "all-passed", 1: "tests-failed", 2: "interrupted-or-collection-error", 3: "internal-error",
                   4: "usage-error", 5: "no-tests-collected", TIMEOUT_EXIT: "deadline-exceeded"}


def exit_category(rc: int) -> str:
    return EXIT_CATEGORIES.get(rc, "killed-by-signal" if rc < 0 else "other-nonzero")


def pytest_command(suite: catalogue.Suite, selection: list[str], junit: Path, label: str) -> list[str]:
    python = [sys.executable, "-I", "-B"] if suite.isolated else [sys.executable, "-B"]
    cmd = [*python, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-rfE", "--rootdir=.",
           "-o", "junit_logging=no", "-o", "junit_log_passing_tests=false", "-o", f"junit_suite_name={label}",
           f"--junitxml={junit}", *selection]
    if suite.pg == "disposable":
        cmd = [*python, "tools/run_with_disposable_postgres.py", "--", *cmd]
    if suite.sudo:
        cmd = ["sudo", "-n", *cmd]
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
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except PermissionError:                     # a sudo child: kill it as root
                subprocess.run(["sudo", "-n", "kill", "-KILL", f"-{proc.pid}"], check=False)
            proc.wait()
            rc, timed_out = TIMEOUT_EXIT, True
    return rc, timed_out, round(time.monotonic() - started, 1)


def environment(suite: catalogue.Suite) -> tuple[dict, list[str]]:
    """(recorded environment, problems): exact values for the suite's required names, presence for secrets."""
    recorded, problems = {}, []
    for name, want in sorted(suite.env.items()):
        have = os.environ.get(name)
        recorded[name] = have if have == want else ("<unset>" if have is None else "<different>")
        if have != want:
            problems.append(f"environment {name} is {'unset' if have is None else 'not the required value'}")
    for name in suite.secret_env:
        present = bool(os.environ.get(name))
        recorded[name] = "<set>" if present else "<unset>"
        if not present:
            problems.append(f"environment {name} is unset")
    return recorded, problems


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", required=True, choices=sorted(catalogue.SUITES))
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path("candidate"))
    parser.add_argument("--deadline-minutes", type=float, default=40)
    parser.add_argument("--rerun-deadline-minutes", type=float, default=10)
    parser.add_argument("--allowlist", type=Path, default=rerun_policy.DEFAULT_ALLOWLIST)
    args = parser.parse_args(argv)
    root, raw, suite = args.root.resolve(), args.raw.resolve(), catalogue.SUITES[args.suite]
    raw.mkdir(parents=True, exist_ok=True)

    selection, missing = catalogue.suite_args(suite.name, root)
    env, env_problems = environment(suite)
    record = {"suite": suite.name, "job": suite.job, "pg": suite.pg, "sudo": suite.sudo, "isolated": suite.isolated,
              "files": catalogue.suite_files(suite.name, root), "deselect": list(suite.deselect),
              "missing_paths": missing, "environment": env, "environment_problems": env_problems}
    for p in missing:
        print(f"::error::{suite.name}: listed test path is missing at this commit: {p}")
    for p in env_problems:
        print(f"::error::{suite.name}: {p}")

    junit, log = raw / f"{suite.name}.xml", raw / f"{suite.name}.log"
    record["started"] = _now()
    if selection and not missing and not env_problems:
        rc, timed_out, seconds = run(pytest_command(suite, selection, junit, suite.name), root, log,
                                     args.deadline_minutes * 60)
    else:
        rc, timed_out, seconds = 4, False, 0.0
        print(f"::error::{suite.name}: not started (missing paths or environment)")
    record["initial"] = {"exit": rc, "exit_category": exit_category(rc), "timed_out": timed_out, "seconds": seconds,
                         "ended": _now()}
    try:
        counts = _junit.counts(_junit.read(junit, root))
    except Exception:  # noqa: BLE001 - absent or malformed: reported by evidence.py
        counts = None
    print(f"{suite.name}: pytest exit {rc} ({exit_category(rc)}) in {seconds}s; JUnit counts {counts}")

    try:
        entries = rerun_policy.load_allowlist(args.allowlist)
        decision = rerun_policy.decide(junit, rc, root, entries) if not timed_out else {
            "rerun": False, "ids": [], "reason": "initial run timed out", "matches": {}, "initial_exit": rc}
    except (OSError, ValueError) as exc:
        decision = {"rerun": False, "ids": [], "reason": "rerun allowlist invalid", "matches": {},
                    "initial_exit": rc}
        print(f"::error::{suite.name}: rerun allowlist invalid: {type(exc).__name__}")
    if rc != 0:
        print(f"{suite.name}: diagnostic rerun decision: {decision['reason']}")
    if decision["rerun"]:
        r_junit, r_log = raw / f"{suite.name}-rerun.xml", raw / f"{suite.name}-rerun.log"
        r_rc, r_timed_out, r_seconds = run(pytest_command(suite, list(decision["ids"]), r_junit,
                                                          f"{suite.name}-rerun"),
                                           root, r_log, args.rerun_deadline_minutes * 60)
        decision["rerun_result"] = {"exit": r_rc, "exit_category": exit_category(r_rc), "timed_out": r_timed_out,
                                    "seconds": r_seconds}
        print(f"::warning::{suite.name}: diagnostic rerun of {len(decision['ids'])} allowlisted id(s) exited {r_rc}; "
              "this never makes the suite pass - a human must classify the initial failure")
    record["rerun"] = decision
    if suite.sudo:                                   # root wrote the JUnit: make the raw directory ours again
        subprocess.run(["sudo", "-n", "chown", "-R", f"{os.getuid()}:{os.getgid()}", str(raw)], check=False)
    (raw / f"{suite.name}.run.json").write_bytes((json.dumps(record, indent=2) + "\n").encode("utf-8"))
    return 1 if rc != 0 or timed_out or missing or env_problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

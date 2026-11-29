"""Phase 4C.3B S2 CI checks (encryption-s2-governed-verification).

  provenance --report PATH       Record the runtime before any test runs, and fail unless the accepted stack is the
                                 one in use: Python, pip, the pinned distributions, psycopg's active binary backend,
                                 libpq, SQLAlchemy, PINS_OK, the PostgreSQL 16 server binary and its version, and
                                 the commit and run identity. Ambient PG* variables are recorded by name only.
  check --expected FILE --evidence DIR
                                 Require every expected test identity in each JUnit report, each passed, nothing
                                 skipped, failed, errored, missing or unexpected; the exact set of distinct governed
                                 PostgreSQL worlds, each with governed attempts where a Space transaction is expected
                                 and none where it is not; and distinct, sanitized disposable cluster endpoints.

Writes only the reports it is given. Never prints secrets: cluster records carry no password and the check refuses
one that does.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CANDIDATE = REPO / "candidate"


def _run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"<unavailable: {type(e).__name__}>"


def provenance(report: Path) -> int:
    from importlib import metadata
    info = {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "executable": sys.executable, "platform": platform.platform(),
            "os_release": _run("sh", "-c", "grep -E '^(ID|VERSION_ID|PRETTY_NAME)=' /etc/os-release"),
            "runner": {k: os.environ.get(k) for k in ("ImageOS", "ImageVersion", "RUNNER_OS", "RUNNER_ARCH")},
            "github": {k: os.environ.get(k) for k in ("GITHUB_SHA", "GITHUB_REF", "GITHUB_RUN_ID",
                                                      "GITHUB_RUN_ATTEMPT", "GITHUB_WORKFLOW_REF",
                                                      "GITHUB_REPOSITORY")},
            "git_head": _run("git", "-C", str(REPO), "rev-parse", "HEAD"),
            "git_parents": _run("git", "-C", str(REPO), "log", "-1", "--format=%P"),
            "pip": _run(sys.executable, "-m", "pip", "--version"),
            "ambient_pg_variable_names": sorted(k for k in os.environ if k.startswith("PG"))}
    dists = {}
    for name in ("psycopg", "psycopg-binary", "SQLAlchemy", "pytest", "PyYAML"):
        try:
            dists[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            dists[name] = None
    info["distributions"] = dists
    sys.path.insert(0, str(CANDIDATE))
    import psycopg
    from kalillac_db import governed
    info.update(psycopg_impl=psycopg.pq.__impl__, pq_module=psycopg.pq.PGconn.__module__,
                libpq=psycopg.pq.version(), pins_ok=governed.PINS_OK, pin_problems=list(governed.PIN_PROBLEMS))
    pgbin = os.environ.get("KALILLAC_GOVERNED_PGBIN", "")
    info["server_binary"] = os.path.join(pgbin, "postgres")
    info["server_version"] = _run(info["server_binary"], "--version")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(info, indent=2))
    print(json.dumps(info, indent=2))
    problems = []
    if not info["pins_ok"]:
        problems.append("pins do not hold: " + "; ".join(info["pin_problems"]))
    if info["psycopg_impl"] != "binary" or info["pq_module"] != "psycopg_binary.pq":
        problems.append("psycopg is not running its binary backend")
    if dists != {**dists, "psycopg": "3.3.6", "psycopg-binary": "3.3.6", "SQLAlchemy": "2.0.54"}:
        problems.append("a pinned distribution version differs")
    if not info["server_version"].startswith("postgres (PostgreSQL) 16."):
        problems.append("the PostgreSQL server binary is not version 16")
    for p in problems:
        print("PROVENANCE FAILURE:", p)
    return 1 if problems else 0


def _junit_ids(path: Path):
    root = ET.parse(path).getroot()
    ids, bad = [], []
    for case in root.iter("testcase"):
        module = case.get("classname", "").replace(".", "/")
        ident = f"{module}.py::{case.get('name')}"
        ids.append(ident)
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                bad.append(f"{child.tag}: {ident}")
    return ids, bad


def _expected(path: Path):
    tests, worlds = {}, {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        kind, rest = line.split(" ", 1)
        if kind == "world":
            expectation, ident = rest.split(" ", 1)
            worlds[ident] = expectation
        else:
            tests.setdefault(kind, []).append(rest)
    return tests, worlds


def check(expected_file: Path, evidence: Path) -> int:
    tests, worlds = _expected(expected_file)
    problems = []
    for report, wanted in tests.items():
        path = evidence / report
        if not path.exists():
            problems.append(f"{report}: missing")
            continue
        ids, bad = _junit_ids(path)
        if len(ids) != len(set(ids)):
            problems.append(f"{report}: duplicate test identities")
        missing, unexpected = sorted(set(wanted) - set(ids)), sorted(set(ids) - set(wanted))
        problems += [f"{report}: {b}" for b in bad]
        problems += [f"{report}: missing {m}" for m in missing]
        problems += [f"{report}: unexpected {u}" for u in unexpected]
        print(f"{report}: {len(ids)} tests ({len(wanted)} expected), {len(bad)} not passed")
    attempts_file = evidence / "spaces-governed" / "governed-world-attempts.jsonl"
    if worlds:
        if not attempts_file.exists():
            problems.append("governed-world-attempts.jsonl: missing")
        else:
            records = [json.loads(line) for line in attempts_file.read_text().splitlines() if line.strip()]
            seen = [r["test"] for r in records]
            if len(seen) != len(set(seen)):
                problems.append("governed worlds: a world is recorded more than once")
            if set(seen) != set(worlds):
                problems.append(f"governed worlds: {sorted(set(seen) ^ set(worlds))} differ from the expected set")
            for r in records:
                want = worlds.get(r["test"])
                if want == "positive" and not r["attempts"] > 0:
                    problems.append(f"governed world without governed attempts: {r['test']}")
                if want == "zero" and r["attempts"] != 0:
                    problems.append(f"authentication-only world made governed attempts: {r['test']}")
            print(f"governed worlds: {len(records)} records, {sum(r['attempts'] for r in records)} attempts")
    clusters = sorted(evidence.rglob("cluster-config.json"))
    endpoints = []
    for c in clusters:
        record = json.loads(c.read_text())
        text = json.dumps(record)
        if "password" in text.lower():
            problems.append(f"{c.relative_to(evidence)}: a cluster record mentions a password")
        if record.get("listen_addresses") != "127.0.0.1":
            problems.append(f"{c.relative_to(evidence)}: not loopback-only")
        endpoints.append((record["port"], record["dir"]))
    if len({p for p, _ in endpoints}) != len(endpoints) or len({d for _, d in endpoints}) != len(endpoints):
        problems.append("disposable clusters are not distinct endpoints")
    print(f"disposable clusters: {len(endpoints)} distinct endpoints recorded")
    for p in problems:
        print("CHECK FAILURE:", p)
    return 1 if problems else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("provenance")
    p.add_argument("--report", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("--expected", type=Path, required=True)
    c.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "provenance":
        return provenance(args.report)
    return check(args.expected, args.evidence)


if __name__ == "__main__":
    sys.exit(main())

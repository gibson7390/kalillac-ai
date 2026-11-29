"""Phase 4C.3B S2 CI: provenance, the evidence check, and the publishable-evidence boundary.

Raw material (JUnit, pytest output, PostgreSQL server logs, per-test observations, pip logs and reports, cluster
records) is written only to a raw scratch directory outside the workspace ($RUNNER_TEMP), which is never uploaded
and never printed. The uploaded artifact and the persistent step logs carry only what this script derives from it:
an explicit allowlist of structured, sanitized files (PUBLISHABLE) built field by field from validated values. No raw
text is ever copied: no PostgreSQL statement, parameter, password literal, connection URL, exception message,
traceback or local. Every published file is then scanned for forbidden content (FORBIDDEN, plus the synthetic
canaries of the privacy tests); a hit is removed and fails the gate.

  provenance --report RAW/provenance.json
        Record the runtime before any test and fail unless the accepted stack is in use (Python 3.12.15, the pinned
        distributions, psycopg's active binary backend, PINS_OK, a PostgreSQL 16 server binary). Prints only the
        sanitized fields.
  summary --junit RAW/x.xml
        One sanitized line per report for the step log: totals, then failing identities with exception type names.
  publish --expected FILE --raw RAW --out OUT
        Build OUT from RAW (allowlist only), run the full evidence check, write OUT/check.json, scan OUT, and exit
        non-zero unless everything passed. Runs on success and on failure; missing inputs are reported, not invented.
  check --expected FILE --raw RAW
        The evidence check alone (no files written), for local use.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CANDIDATE = REPO / "candidate"
REPORTS = ("static.xml", "governed.xml", "spaces-ungoverned.xml", "spaces-governed.xml")
CLUSTERS = ("governed", "spaces-ungoverned", "spaces-governed")          # RAW/<name>/cluster-config.json, each required
SERVER_LOGS = {"governed": "governed/server.log", "spaces-ungoverned": "spaces-ungoverned/server.log",
               "spaces-governed": "spaces-governed/server.log"}
PINNED_DISTRIBUTIONS = {"psycopg": "3.3.6", "psycopg-binary": "3.3.6", "SQLAlchemy": "2.0.54"}
PINNED_PYTHON = "3.12.15"
# The libpq environment variables that select a server, a service, credentials or connection security.
LIBPQ_CONNECTION_VARIABLES = frozenset({
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGPASSFILE", "PGSERVICE",
    "PGSERVICEFILE", "PGSYSCONFDIR", "PGOPTIONS", "PGAPPNAME", "PGSSLMODE", "PGREQUIRESSL", "PGSSLCERT",
    "PGSSLKEY", "PGSSLROOTCERT", "PGSSLCRL", "PGSSLNEGOTIATION", "PGGSSENCMODE", "PGTARGETSESSIONATTRS",
    "PGLOADBALANCEHOSTS", "PGCONNECT_TIMEOUT", "PGCHANNELBINDING", "PGREQUIREAUTH", "PGKRBSRVNAME"})
PUBLISHABLE = ("provenance.json", "pip-summary.json", "junit-summary.json", "clusters.json",
               "server-log-summary.json", "governed-worlds.json", "boundary.json", "check.json", "privacy-scan.json")

# Forbidden in anything published or printed (a second layer: nothing raw is copied in the first place).
FORBIDDEN = {
    "url": re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://"),
    "password-literal": re.compile(r"(?i)\bpassword\s*(?:=|:|'|\")"),
    "sql-password-clause": re.compile(r"(?i)\bPASSWORD\s+'"),
    "conninfo": re.compile(r"(?i)\b(?:host|hostaddr|dbname|user|sslpassword|passfile)\s*=\s*\S"),
    "sql-statement": re.compile(r"(?i)\b(?:select|insert|update|delete)\b[^\n\"]{0,120}\b(?:from|into|set|values)\b"),
    "traceback": re.compile(r"Traceback \(most recent call last\)|^\s*File \"", re.M),
    "assertion-detail": re.compile(r"(?i)\bassert\s+\S"),
}
# The synthetic canaries planted by the privacy tests (tests/test_governed_trace_privacy.py and the CI checker
# tests); raw outputs may contain them, published evidence must not.
CANARIES = ("zzsqlcanary4c3b", "zz-param-canary-4c3b", "zz-customer-content-canary-4c3b", "zz-password-canary-4c3b",
            "zz-host-canary-4c3b", "zzcicanary")
_ID = re.compile(r"^[A-Za-z0-9_./\[\]\-,:=+ ]{1,400}$")                # a pytest node id (test names and params)
_TYPE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]{0,100}?(?:Error|Exception|Exit|Failed|Interrupt|Timeout|Warning))\b")
_KEYWORDS = {"BEGIN", "COMMIT", "ROLLBACK", "SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "SET", "SHOW",
             "CREATE", "ALTER", "DROP", "GRANT", "REVOKE", "COPY", "LOCK", "TRUNCATE", "VALUES", "EXECUTE"}


def _clean(value, key=""):
    """A value fit to publish: str/int/bool/None/lists/dicts of those, with no forbidden content or canary."""
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, str):
        if any(c in value for c in CANARIES) or any(p.search(value) for p in FORBIDDEN.values()):
            return "<redacted>"
        return value[:400]
    if isinstance(value, (list, tuple)):
        return [_clean(v, key) for v in value]
    if isinstance(value, dict):
        return {str(k)[:100]: _clean(v, str(k)) for k, v in value.items()}
    return "<unpublishable:" + type(value).__name__ + ">"


def _run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"<unavailable: {type(e).__name__}>"


# --- provenance -------------------------------------------------------------------------------------------------------
def provenance(report: Path) -> int:
    from importlib import metadata
    info = {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "executable": sys.executable, "platform": platform.platform(),
            "os_release": _run("sh", "-c", "grep -E '^(ID|VERSION_ID)=' /etc/os-release"),
            "runner": {k: os.environ.get(k) for k in ("ImageOS", "ImageVersion", "RUNNER_OS", "RUNNER_ARCH")},
            "github": {k: os.environ.get(k) for k in ("GITHUB_SHA", "GITHUB_REF", "GITHUB_RUN_ID",
                                                      "GITHUB_RUN_ATTEMPT", "GITHUB_WORKFLOW_REF")},
            "git_head": _run("git", "-C", str(REPO), "rev-parse", "HEAD"),
            "git_parents": _run("git", "-C", str(REPO), "log", "-1", "--format=%P"),
            "pip": _run(sys.executable, "-m", "pip", "--version").split(" from ")[0],
            "ambient_pg_variable_names": sorted(k for k in os.environ if k.startswith("PG")),
            "setup_python": {"python_version": os.environ.get("S2_SETUP_PYTHON_VERSION"),
                             "python_path": os.environ.get("S2_SETUP_PYTHON_PATH")}}
    workflow = REPO / ".github" / "workflows" / "encryption-s2-governed-verification.yml"
    uses = re.findall(r"uses:\s*(\S+)", workflow.read_text(encoding="utf-8")) if workflow.exists() else []
    info["actions"] = uses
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
    problems = []
    if info["python"] != PINNED_PYTHON:
        problems.append(f"python {info['python']} (pinned {PINNED_PYTHON})")
    if not info["pins_ok"]:
        problems.append("the governed runtime pins do not hold")
    if info["psycopg_impl"] != "binary" or info["pq_module"] != "psycopg_binary.pq":
        problems.append("psycopg is not running its binary backend")
    for name, want in PINNED_DISTRIBUTIONS.items():
        if dists.get(name) != want:
            problems.append(f"distribution {name} {dists.get(name)} (pinned {want})")
    if not info["server_version"].startswith("postgres (PostgreSQL) 16."):
        problems.append("the PostgreSQL server binary is not version 16")
    connection_affecting = sorted(set(info["ambient_pg_variable_names"]) & LIBPQ_CONNECTION_VARIABLES)
    if connection_affecting:
        problems.append("ambient libpq connection variables are set: " + ", ".join(connection_affecting))
    if any(not re.fullmatch(r"[\w.\-/]+@[0-9a-f]{40}", u) for u in uses) or not uses:
        problems.append("an action is not referenced by an immutable commit SHA")
    info["problems"], info["passed"] = problems, not problems
    report.parent.mkdir(parents=True, exist_ok=True)
    clean = _clean(info)
    report.write_text(json.dumps(clean, indent=2))
    print(json.dumps(clean, indent=2))
    return 0 if info["passed"] else 1


# --- JUnit ------------------------------------------------------------------------------------------------------------
def _junit(path: Path):
    """Suite-level attributes and per-case (identity, status, exception type) only: never message or body text."""
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else [s for s in root if s.tag == "testsuite"]
    suite_totals = {k: sum(int(s.get(k, 0) or 0) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
    cases = []
    for case in root.iter("testcase"):
        ident = f"{case.get('classname', '').replace('.', '/')}.py::{case.get('name')}"
        status, kind = "passed", None
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                status = {"failure": "failed", "error": "error", "skipped": "skipped"}[child.tag]
                match = _TYPE.match((child.get("type") or child.get("message") or "").strip())
                kind = match.group(1) if match else child.tag
        cases.append({"id": ident if _ID.match(ident) else "<unpublishable-id>", "status": status, "type": kind})
    counted = {"tests": len(cases), "failures": sum(c["status"] == "failed" for c in cases),
               "errors": sum(c["status"] == "error" for c in cases),
               "skipped": sum(c["status"] == "skipped" for c in cases)}
    return {"suite": suite_totals, "cases_counted": counted, "cases": cases}


def summary(junit: Path) -> int:
    if not junit.exists():
        print(f"{junit.name}: missing")
        return 1
    j = _junit(junit)
    bad = [c for c in j["cases"] if c["status"] != "passed"]
    print(f"{junit.name}: suite {j['suite']}, cases {j['cases_counted']}")
    for c in bad[:50]:
        print(f"  {c['status']}: {_clean(c['id'])} ({c['type']})")
    ok = not bad and all(j["suite"][k] == 0 for k in ("failures", "errors", "skipped")) \
        and j["suite"]["tests"] == j["cases_counted"]["tests"]
    return 0 if ok else 1


# --- server logs: counts only -----------------------------------------------------------------------------------------
_LOG = re.compile(r"\[\d+\] app=(\S*) xid=\S* LOG:  (?:statement|execute [^:]*): \s*([A-Za-z]+)")
_CONN = re.compile(r"LOG:  connection authorized")


def _server_log_summary(path: Path):
    if not path.exists():
        return {"present": False}
    statements, connections = {}, 0
    with open(path, errors="replace") as f:
        for line in f:
            m = _LOG.search(line)
            if m:
                app = m.group(1) if re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", m.group(1)) else "<other>"
                kw = m.group(2).upper()
                kw = kw if kw in _KEYWORDS else "OTHER"
                statements.setdefault(app, {}).setdefault(kw, 0)
                statements[app][kw] += 1
            elif _CONN.search(line):
                connections += 1
    return {"present": True, "connections_authorized": connections, "statement_keywords_by_application": statements}


# --- the evidence check ------------------------------------------------------------------------------------------------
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


_CLUSTER_KEYS = ("dir", "port", "listen_addresses", "socket_dir", "pg_hba", "server_version", "removed")


def evaluate(expected_file: Path, raw: Path):
    """Every check, returning (problems, structured results). Reads raw inputs; publishes nothing."""
    tests, worlds = _expected(expected_file)
    problems, results = [], {"junit": {}, "clusters": {}, "worlds": None, "provenance": None}
    prov = raw / "provenance.json"
    if not prov.exists():
        problems.append("provenance: missing (no test result is accepted without it)")
    else:
        p = json.loads(prov.read_text())
        results["provenance"] = {"passed": p.get("passed")}
        if p.get("passed") is not True:
            problems.append("provenance: did not pass")
    for report in REPORTS:
        wanted = tests.get(report)
        path = raw / report
        if wanted is None:
            problems.append(f"{report}: not in the expected inventory")
            continue
        if not path.exists():
            problems.append(f"{report}: missing")
            continue
        j = _junit(path)
        results["junit"][report] = j
        ids = [c["id"] for c in j["cases"]]
        if len(ids) != len(set(ids)):
            problems.append(f"{report}: duplicate test identities")
        for c in j["cases"]:
            if c["status"] != "passed":
                problems.append(f"{report}: {c['status']}: {c['id']} ({c['type']})")
        problems += [f"{report}: missing {m}" for m in sorted(set(wanted) - set(ids))]
        problems += [f"{report}: unexpected {u}" for u in sorted(set(ids) - set(wanted))]
        suite = j["suite"]
        if suite["tests"] != len(wanted) or suite["tests"] != len(ids):
            problems.append(f"{report}: suite total {suite['tests']} (cases {len(ids)}, expected {len(wanted)})")
        for k in ("failures", "errors", "skipped"):
            if suite[k] != 0:
                problems.append(f"{report}: suite-level {k} {suite[k]}")
    attempts_file = raw / "spaces-governed" / "governed-world-attempts.jsonl"
    if worlds:
        if not attempts_file.exists():
            problems.append("governed worlds: governed-world-attempts.jsonl missing")
        else:
            records = [json.loads(line) for line in attempts_file.read_text().splitlines() if line.strip()]
            seen = [r["test"] for r in records]
            results["worlds"] = [{"test": r["test"], "attempts": int(r["attempts"])} for r in records]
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
    endpoints = []
    for name in CLUSTERS:
        path = raw / name / "cluster-config.json"
        if not path.exists():
            problems.append(f"cluster {name}: cluster-config.json missing")
            continue
        record = json.loads(path.read_text())
        if any(re.search(r"(?i)pass(word)?", str(k)) for k in record) or FORBIDDEN["sql-password-clause"].search(
                json.dumps(record)):
            problems.append(f"cluster {name}: the record carries a password field")
        results["clusters"][name] = {k: record.get(k) for k in _CLUSTER_KEYS}
        if record.get("listen_addresses") != "127.0.0.1":
            problems.append(f"cluster {name}: not loopback-only")
        if record.get("removed") is not True:
            problems.append(f"cluster {name}: teardown not verified (removed is {record.get('removed')!r})")
        endpoints.append((name, record.get("port"), record.get("dir")))
    ports, dirs = [e[1] for e in endpoints], [e[2] for e in endpoints]
    if len(set(ports)) != len(ports) or len(set(dirs)) != len(dirs) or None in ports or None in dirs:
        problems.append("disposable clusters are not distinct endpoints and data directories")
    return problems, results


def check(expected_file: Path, raw: Path) -> int:
    problems, results = evaluate(expected_file, raw)
    for report, j in results["junit"].items():
        print(f"{report}: {j['cases_counted']['tests']} tests, suite {j['suite']}")
    if results["worlds"] is not None:
        print(f"governed worlds: {len(results['worlds'])} records, "
              f"{sum(w['attempts'] for w in results['worlds'])} attempts")
    print(f"disposable clusters: {len(results['clusters'])} of {len(CLUSTERS)} named records")
    for p in problems:
        print("CHECK FAILURE:", _clean(p))
    return 1 if problems else 0


# --- publish ----------------------------------------------------------------------------------------------------------
def _pip_summary(raw: Path):
    out = {}
    freeze = raw / "pip-freeze.txt"
    if freeze.exists():
        out["freeze"] = sorted(line.strip() for line in freeze.read_text(errors="replace").splitlines()
                               if re.fullmatch(r"[A-Za-z0-9_.\-]+==[A-Za-z0-9_.+\-]+", line.strip()))
    check_file = raw / "pip-check.txt"
    if check_file.exists():
        text = check_file.read_text(errors="replace")
        out["check_passed"] = "No broken requirements found." in text
    report = raw / "pip-install-report.json"
    if report.exists():
        try:
            data = json.loads(report.read_text())
            out["install"] = sorted(
                {"name": i.get("metadata", {}).get("name"), "version": i.get("metadata", {}).get("version"),
                 "requested": bool(i.get("requested"))} for i in data.get("install", [])
                if isinstance(i, dict))
        except (ValueError, AttributeError, TypeError):
            out["install"] = "<unreadable>"
    for key in ("install-exit", "check-exit"):
        f = raw / f"pip-{key}.txt"
        if f.exists() and f.read_text().strip().lstrip("-").isdigit():
            out[key] = int(f.read_text().strip())
    return out


def _boundary(raw: Path):
    path = raw / "boundary.txt"
    if not path.exists():
        return {"present": False}
    lines = [line.strip() for line in path.read_text(errors="replace").splitlines() if line.strip()]
    tail = lines[-1] if lines else ""
    m = re.search(r"(\d+) runtime files, (\d+) findings, (\d+) violations", tail)
    viol = [re.sub(r"[^A-Za-z0-9_./:,()<> \-]", "", line)[:200] for line in lines[:-1]]
    return {"present": True, "files": int(m.group(1)) if m else None, "findings": int(m.group(2)) if m else None,
            "violations": int(m.group(3)) if m else None, "violation_lines": viol}


def _scan(out: Path):
    hits = []
    for f in sorted(out.iterdir()):
        text = f.read_text(errors="replace")
        for name, pattern in FORBIDDEN.items():
            if pattern.search(text):
                hits.append({"file": f.name, "pattern": name})
        for c in CANARIES:
            if c in text:
                hits.append({"file": f.name, "pattern": "canary"})
    return hits


def publish(expected_file: Path, raw: Path, out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.iterdir():                                    # the directory holds only what is published now
        stale.unlink()
    problems, results = evaluate(expected_file, raw)
    files = {
        "provenance.json": json.loads((raw / "provenance.json").read_text()) if (raw / "provenance.json").exists()
        else {"present": False},
        "pip-summary.json": _pip_summary(raw),
        "junit-summary.json": results["junit"],
        "clusters.json": results["clusters"],
        "server-log-summary.json": {name: _server_log_summary(raw / rel) for name, rel in SERVER_LOGS.items()},
        "governed-worlds.json": results["worlds"],
        "boundary.json": _boundary(raw),
        "check.json": {"passed": not problems, "problems": problems},
    }
    for name, value in files.items():
        assert name in PUBLISHABLE
        (out / name).write_text(json.dumps(_clean(value), indent=2, sort_keys=True))
    hits = _scan(out)
    for hit in hits:                                               # never upload a file that failed the scan
        (out / hit["file"]).write_text(json.dumps({"withheld": True, "reason": "privacy scan"}))
    (out / "privacy-scan.json").write_text(json.dumps({"files": sorted(p.name for p in out.iterdir()),
                                                       "hits": hits, "passed": not hits}, indent=2))
    assert {p.name for p in out.iterdir()} <= set(PUBLISHABLE)
    rc = check(expected_file, raw)
    if hits:
        print("PRIVACY SCAN FAILURE:", ", ".join(sorted({h['file'] for h in hits})))
        rc = 1
    return rc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("provenance")
    p.add_argument("--report", type=Path, required=True)
    s = sub.add_parser("summary")
    s.add_argument("--junit", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("--expected", type=Path, required=True)
    c.add_argument("--raw", type=Path, required=True)
    u = sub.add_parser("publish")
    u.add_argument("--expected", type=Path, required=True)
    u.add_argument("--raw", type=Path, required=True)
    u.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "provenance":
        return provenance(args.report)
    if args.command == "summary":
        return summary(args.junit)
    if args.command == "check":
        return check(args.expected, args.raw)
    return publish(args.expected, args.raw, args.out)


if __name__ == "__main__":
    sys.exit(main())

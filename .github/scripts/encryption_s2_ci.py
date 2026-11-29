"""Phase 4C.3B S2 CI: provenance, the boundary step, the evidence gate and the structured publication boundary.

Raw material (JUnit, pytest output, PostgreSQL server logs, per-test observations, pip logs and reports, cluster
records, checker output) lives only in a raw scratch directory outside the workspace ($RUNNER_TEMP). It is never
uploaded and never printed. Everything this script prints or publishes is *constructed* from validated fields only:

* test identities that are in the reviewed inventory (an unknown identity is counted and hashed, never shown);
* fixed categories (report names, cluster names, problem categories, statuses, rule names, keyword names);
* package identities that the repository's own requirement files declare, with validated version strings;
* bounded integers, booleans, validated version and runtime fields, and SHA-256 hashes.

No exception message, exception type, application label, statement, parameter, registration identifier, path from
raw input or other free text is ever copied. Malformed input produces a fixed category, never its contents; every
command catches every exception and prints only a fixed line. The publication is built in a private temporary
directory, validated against its schema, and moved into place only when complete and valid; only then is the
upload signalled (`published=true` in $GITHUB_OUTPUT). An interrupted or invalid publication leaves nothing to
upload.

  provenance --report RAW/provenance.json        runtime provenance (before any test); prints validated fields
  boundary --candidate DIR --raw RAW             the static boundary, in-process; raw details to RAW only
  summary --junit RAW/x.xml --expected FILE      one structured line per report for the step log
  publish --expected FILE --raw RAW --out OUT --candidate DIR [--github-output FILE]
  check --expected FILE --raw RAW --candidate DIR   the gate alone (prints structured problems; writes nothing)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CANDIDATE = REPO / "candidate"
REPORTS = ("static.xml", "governed.xml", "spaces-ungoverned.xml", "spaces-governed.xml")
CLUSTERS = ("governed", "spaces-ungoverned", "spaces-governed")
SERVER_LOGS = {name: f"{name}/server.log" for name in CLUSTERS}
PINNED_DISTRIBUTIONS = {"psycopg": "3.3.6", "psycopg-binary": "3.3.6", "sqlalchemy": "2.0.54"}
PINNED_PYTHON = "3.12.15"
APPROVED_SOURCE_HOSTS = frozenset({"files.pythonhosted.org"})
REQUIREMENT_FILES = ("requirements-production-lock.txt", "requirements-dev.txt", "requirements-database.txt")
PUBLISHABLE = ("provenance.json", "dependencies.json", "junit-summary.json", "clusters.json",
               "server-log-summary.json", "governed-worlds.json", "boundary.json", "check.json")
LIBPQ_CONNECTION_VARIABLES = frozenset({
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGPASSFILE", "PGSERVICE",
    "PGSERVICEFILE", "PGSYSCONFDIR", "PGOPTIONS", "PGAPPNAME", "PGSSLMODE", "PGREQUIRESSL", "PGSSLCERT",
    "PGSSLKEY", "PGSSLROOTCERT", "PGSSLCRL", "PGSSLNEGOTIATION", "PGGSSENCMODE", "PGTARGETSESSIONATTRS",
    "PGLOADBALANCEHOSTS", "PGCONNECT_TIMEOUT", "PGCHANNELBINDING", "PGREQUIREAUTH", "PGKRBSRVNAME"})
KEYWORDS = ("BEGIN", "COMMIT", "ROLLBACK", "SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "SET", "SHOW", "CREATE",
            "ALTER", "DROP", "GRANT", "REVOKE", "COPY", "LOCK", "TRUNCATE", "VALUES", "EXECUTE")
RULES = ("psycopg-import", "driver-attribute", "connection-chain", "driver-entry", "listener", "interception",
         "governed-internal", "event-api", "event-api-escape", "analysis-incomplete", "unparsable", "allow-list")
MAX_COUNT = 10_000_000

_VERSION = re.compile(r"^[0-9]{1,4}(\.[0-9]{1,6}){0,4}([a-z]{1,5}[0-9]{0,6})?(\.post[0-9]{1,4})?(\.dev[0-9]{1,4})?$")
_NAME = re.compile(r"^[a-z0-9]([a-z0-9._-]{0,98}[a-z0-9])?$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_DIGITS = re.compile(r"^[0-9]{1,20}$")
_ACTION = re.compile(r"^[A-Za-z0-9_.\-]{1,64}/[A-Za-z0-9_.\-]{1,64}@[0-9a-f]{40}$")
_IMAGE_OS = re.compile(r"^ubuntu[0-9]{2}$")
_IMAGE_VERSION = re.compile(r"^[0-9]{8}\.[0-9]{1,4}(\.[0-9]{1,3})?$")
APPROVED_ACTIONS = frozenset({"actions/checkout", "actions/setup-python", "actions/upload-artifact"})
_SERVER = re.compile(r"^postgres \(PostgreSQL\) (16\.[0-9]{1,3})$")


class Malformed(Exception):
    """Raised for unusable input; carries a fixed category only, never input contents."""


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _count(text):
    """A bounded non-negative integer from a raw field, or Malformed."""
    s = str(text).strip()
    if not _DIGITS.match(s) or int(s) > MAX_COUNT:
        raise Malformed("count")
    return int(s)


def _version_or_none(value):
    return value if isinstance(value, str) and _VERSION.match(value) else None


# --- inventory and approved identities ----------------------------------------------------------------------------------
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


def _approved_packages():
    """The approved package identities: every name the repository's requirement files declare, and the dependency
    closure of those names (Requires-Dist of the installed distributions, extras included). An installed package
    that no declared requirement reaches is not approved."""
    roots = set()
    for f in REQUIREMENT_FILES:
        p = REPO / f
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)(\[[^\]]*\])?\s*==", line)
                if m:
                    roots.add(_norm(m.group(1)))
    from importlib import metadata
    approved, pending = set(), list(roots)
    while pending:                                             # bounded: each name is expanded at most once
        name = pending.pop()
        if name in approved:
            continue
        approved.add(name)
        try:
            requires = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            requires = []
        for req in requires:
            m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)", req)
            if m and _norm(m.group(1)) not in approved:
                pending.append(_norm(m.group(1)))
    return approved | set(PINNED_DISTRIBUTIONS)


# --- provenance -------------------------------------------------------------------------------------------------------
def _run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _approved_action(a) -> bool:
    return isinstance(a, str) and bool(_ACTION.match(a)) and a.split("@")[0] in APPROVED_ACTIONS


def _validated_provenance(raw: dict) -> dict:
    """The published projection of provenance: validated fields only."""
    def pick(value, pattern):
        return value if isinstance(value, str) and pattern.match(value) else None
    dists = raw.get("distributions") if isinstance(raw.get("distributions"), dict) else {}
    pip = raw.get("pip") if isinstance(raw.get("pip"), str) else ""
    m = re.match(r"^pip ([0-9][0-9.]{0,20})(?: |$)", pip)
    server = raw.get("server_version") if isinstance(raw.get("server_version"), str) else ""
    sm = _SERVER.match(server)
    github = raw.get("github") if isinstance(raw.get("github"), dict) else {}
    runner = raw.get("runner") if isinstance(raw.get("runner"), dict) else {}
    actions = raw.get("actions") if isinstance(raw.get("actions"), list) else []
    ambient = raw.get("ambient_pg_variable_names") if isinstance(raw.get("ambient_pg_variable_names"), list) else []
    return {
        "python": pick(raw.get("python"), re.compile(r"^3\.[0-9]{1,2}\.[0-9]{1,2}$")),
        "pip": m.group(1) if m and _VERSION.match(m.group(1)) else None,
        "distributions": {k: _version_or_none(dists.get(k)) for k in PINNED_DISTRIBUTIONS},
        "psycopg_impl": raw.get("psycopg_impl") if raw.get("psycopg_impl") in ("binary", "c", "python") else None,
        "pq_module_is_binary": raw.get("pq_module") == "psycopg_binary.pq",
        "libpq": raw.get("libpq") if isinstance(raw.get("libpq"), int) and 0 < raw.get("libpq") < 10 ** 7 else None,
        "pins_ok": raw.get("pins_ok") is True,
        "server_version": sm.group(1) if sm else None,
        "actions": [a for a in actions if _approved_action(a)],
        "actions_all_immutable": bool(actions) and all(_approved_action(a) for a in actions),
        "libpq_connection_variables_set": sorted(v for v in ambient if v in LIBPQ_CONNECTION_VARIABLES),
        "other_pg_variables_count": len([v for v in ambient if v not in LIBPQ_CONNECTION_VARIABLES]),
        "github_sha": pick(github.get("GITHUB_SHA"), _HEX40),
        "run_id": pick(github.get("GITHUB_RUN_ID"), _DIGITS),
        "run_attempt": pick(github.get("GITHUB_RUN_ATTEMPT"), _DIGITS),
        "git_head": pick(raw.get("git_head"), _HEX40),
        "image_os": pick(runner.get("ImageOS"), _IMAGE_OS),
        "image_version": pick(runner.get("ImageVersion"), _IMAGE_VERSION),
        "setup_python_version": pick((raw.get("setup_python") or {}).get("python_version")
                                     if isinstance(raw.get("setup_python"), dict) else None,
                                     re.compile(r"^3\.[0-9]{1,2}\.[0-9]{1,2}$")),
        "passed": raw.get("passed") is True,
    }


def provenance(report: Path) -> int:
    from importlib import metadata
    info = {"python": platform.python_version(),
            "runner": {k: os.environ.get(k) for k in ("ImageOS", "ImageVersion")},
            "github": {k: os.environ.get(k) for k in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")},
            "git_head": _run("git", "-C", str(REPO), "rev-parse", "HEAD"),
            "pip": _run(sys.executable, "-m", "pip", "--version"),
            "ambient_pg_variable_names": sorted(k for k in os.environ if k.startswith("PG")),
            "setup_python": {"python_version": os.environ.get("S2_SETUP_PYTHON_VERSION")}}
    workflow = REPO / ".github" / "workflows" / "encryption-s2-governed-verification.yml"
    info["actions"] = re.findall(r"uses:\s*(\S+)", workflow.read_text(encoding="utf-8")) if workflow.exists() else []
    dists = {}
    for name in ("psycopg", "psycopg-binary", "SQLAlchemy"):
        try:
            dists[_norm(name)] = metadata.version(name)
        except metadata.PackageNotFoundError:
            dists[_norm(name)] = None
    info["distributions"] = dists
    sys.path.insert(0, str(CANDIDATE))
    import psycopg
    from kalillac_db import governed
    info.update(psycopg_impl=psycopg.pq.__impl__, pq_module=psycopg.pq.PGconn.__module__,
                libpq=psycopg.pq.version(), pins_ok=governed.PINS_OK)
    info["server_version"] = _run(os.path.join(os.environ.get("KALILLAC_GOVERNED_PGBIN", ""), "postgres"),
                                  "--version")
    v = _validated_provenance({**info, "passed": True})
    problems = []
    if v["image_os"] is None and os.environ.get("GITHUB_ACTIONS") == "true":
        problems.append("runner-image")
    if v["python"] != PINNED_PYTHON:
        problems.append("python-version")
    if not v["pins_ok"]:
        problems.append("governed-pins")
    if v["psycopg_impl"] != "binary" or not v["pq_module_is_binary"]:
        problems.append("psycopg-backend")
    if v["distributions"] != PINNED_DISTRIBUTIONS:
        problems.append("pinned-distribution")
    if v["server_version"] is None:
        problems.append("postgresql-16-binary")
    if v["libpq_connection_variables_set"]:
        problems.append("ambient-libpq-variables")
    if not v["actions_all_immutable"]:
        problems.append("mutable-action-reference")
    if v["pip"] is None:
        problems.append("pip-version")
    info["passed"] = not problems
    info["problems"] = problems
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(info, indent=2))                 # raw scratch
    print(json.dumps({**_validated_provenance(info), "problems": problems}, indent=2, sort_keys=True))
    return 0 if not problems else 1


# --- the static boundary, structured -------------------------------------------------------------------------------------
def _boundary_result(candidate: Path) -> dict:
    sys.path.insert(0, str(candidate / "tools"))
    import importlib.util
    spec = importlib.util.spec_from_file_location("_s2_boundary", candidate / "tools" / "check_governed_boundary.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    violations, counts = tool.scan(candidate)
    by_rule = {r: 0 for r in RULES}
    for line in violations:
        rule = next((r for r in sorted(RULES, key=len, reverse=True)
                     if f": {r} " in line or f": {r}:" in line or line.endswith(f": {r}")), None)
        if rule is None and "allow-list entry" in line:
            rule = "allow-list"
        if rule is None and "unparsable" in line:
            rule = "unparsable"
        if rule is None and "event-api reference" in line:
            rule = "event-api"
        by_rule[rule or "allow-list"] += 1
    return {"runtime_files": sum(1 for _ in tool.runtime_files(candidate)), "findings": sum(counts.values()),
            "violations": len(violations), "violations_by_rule": by_rule,
            "allowlist_exact": dict(counts) == dict(tool.ALLOWED), "_raw": violations}


def boundary(candidate: Path, raw: Path) -> int:
    result = _boundary_result(candidate)
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "boundary.txt").write_text("\n".join(result.pop("_raw")) + "\n")          # raw scratch only
    (raw / "boundary.json").write_text(json.dumps(result))
    print(json.dumps(result, sort_keys=True))
    return 0 if result["violations"] == 0 and result["allowlist_exact"] else 1


# --- JUnit ------------------------------------------------------------------------------------------------------------
def _junit(path: Path, known: set):
    """Structured report: suite totals (validated integers), and per known identity its status. Unknown identities
    are counted and hashed. Never any message, type, body or captured output."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError, ValueError):
        raise Malformed("report-unparsable") from None
    suites = [root] if root.tag == "testsuite" else [s for s in root if s.tag == "testsuite"]
    if not suites:
        raise Malformed("report-without-suite")
    totals = {}
    try:
        for k in ("tests", "failures", "errors", "skipped"):
            totals[k] = sum(_count(s.get(k, "0") or "0") for s in suites)
    except Malformed:
        raise Malformed("report-suite-attribute-malformed") from None
    cases, unknown = {}, []
    for case in root.iter("testcase"):
        ident = f"{str(case.get('classname', '')).replace('.', '/')}.py::{case.get('name')}"
        status = "passed"
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                status = {"failure": "failed", "error": "error", "skipped": "skipped"}[child.tag]
        if ident in known:
            if ident in cases:
                cases[ident] = "duplicate"
            else:
                cases[ident] = status
        else:
            unknown.append(_sha(ident))
    counted = {"tests": len(cases) + len(unknown), "failures": sum(v == "failed" for v in cases.values()),
               "errors": sum(v == "error" for v in cases.values()),
               "skipped": sum(v == "skipped" for v in cases.values())}
    return {"suite": totals, "cases_counted": counted, "cases": cases, "unknown_identity_sha256": sorted(unknown)}


def summary(junit: Path, expected: Path) -> int:
    tests, _ = _expected(expected)
    name = junit.name if junit.name in REPORTS else "report"
    known = set(tests.get(name, []))
    try:
        j = _junit(junit, known)
    except Malformed as m:
        print(f"{name}: {m.args[0]}")
        return 1
    except FileNotFoundError:
        print(f"{name}: missing")
        return 1
    bad = {i: s for i, s in j["cases"].items() if s != "passed"}
    print(f"{name}: suite {json.dumps(j['suite'], sort_keys=True)} cases {json.dumps(j['cases_counted'], sort_keys=True)}")
    for ident, status in sorted(bad.items())[:50]:
        print(f"  {status}: {ident}")
    for h in j["unknown_identity_sha256"][:50]:
        print(f"  unexpected identity: sha256 {h}")
    ok = not bad and not j["unknown_identity_sha256"] and all(j["suite"][k] == 0 for k in ("failures", "errors",
                                                                                            "skipped"))
    return 0 if ok else 1


# --- server logs: fixed keyword counts only ---------------------------------------------------------------------------
_LOG = re.compile(r"LOG:  (?:statement|execute [^:]{0,40}): \s*([A-Za-z]+)")


def _server_log_summary(path: Path):
    if not path.exists():
        return {"present": False}
    counts = {k: 0 for k in KEYWORDS}
    other, connections = 0, 0
    with open(path, errors="replace") as f:
        for line in f:
            m = _LOG.search(line)
            if m:
                kw = m.group(1).upper()
                if kw in counts:
                    counts[kw] += 1
                else:
                    other += 1
            elif "LOG:  connection authorized" in line:
                connections += 1
    return {"present": True, "connections_authorized": connections, "statement_keywords": counts,
            "other_statements": other}


# --- dependency evidence ------------------------------------------------------------------------------------------------
def _dependencies(raw: Path, problems: list):
    approved = _approved_packages()
    out = {"install_report_present": False, "install_report_sha256": None, "installed": [],
           "unapproved_package_count": 0, "approved_source_count": 0, "unapproved_source_count": 0,
           "hash_count": 0, "freeze_present": False, "freeze_sha256": None, "freeze_entries": 0,
           "freeze_malformed_lines": 0, "pip_check_passed": False, "install_exit": None, "check_exit": None,
           "pinned_versions_agree": False, "report_freeze_agree": False}
    report = raw / "pip-install-report.json"
    installed = {}
    if not report.exists():
        problems.append({"category": "dependency-install-report-missing"})
    else:
        data_text = report.read_text(encoding="utf-8", errors="replace")
        out["install_report_present"] = True
        out["install_report_sha256"] = _sha(data_text)
        try:
            data = json.loads(data_text)
            items = data["install"]
            if not isinstance(items, list) or not items:
                raise Malformed("install")
        except (ValueError, KeyError, TypeError, Malformed):
            problems.append({"category": "dependency-install-report-malformed"})
            items = []
        for item in items:
            meta = item.get("metadata") if isinstance(item, dict) else None
            name = _norm(meta.get("name")) if isinstance(meta, dict) and isinstance(meta.get("name"), str) else None
            version = _version_or_none(meta.get("version")) if isinstance(meta, dict) else None
            if not name or not _NAME.match(name) or version is None:
                problems.append({"category": "dependency-install-entry-malformed"})
                continue
            if name not in approved:
                out["unapproved_package_count"] += 1
                problems.append({"category": "dependency-unapproved-package"})
                continue
            info = item.get("download_info") if isinstance(item.get("download_info"), dict) else {}
            url = info.get("url") if isinstance(info.get("url"), str) else ""
            m = re.match(r"^https://([A-Za-z0-9.\-]{1,100})/", url)
            source_ok = bool(m and m.group(1) in APPROVED_SOURCE_HOSTS and "@" not in url.split("/")[2])
            out["approved_source_count" if source_ok else "unapproved_source_count"] += 1
            if not source_ok:
                problems.append({"category": "dependency-unapproved-source"})
            hashes = (info.get("archive_info") or {}).get("hashes") if isinstance(info.get("archive_info"),
                                                                                  dict) else None
            sha = hashes.get("sha256") if isinstance(hashes, dict) else None
            if isinstance(sha, str) and _HEX64.match(sha):
                out["hash_count"] += 1
            else:
                problems.append({"category": "dependency-hash-missing"})
            installed[name] = version
        out["installed"] = [{"name": n, "version": installed[n]} for n in sorted(installed)]
    freeze = raw / "pip-freeze.txt"
    frozen = {}
    if not freeze.exists():
        problems.append({"category": "dependency-freeze-missing"})
    else:
        text = freeze.read_text(encoding="utf-8", errors="replace")
        out["freeze_present"], out["freeze_sha256"] = True, _sha(text)
        for line in (l.strip() for l in text.splitlines()):
            if not line:
                continue
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._\-]{0,99})==([^\s]{1,40})$", line)
            if m and _VERSION.match(m.group(2)):
                frozen[_norm(m.group(1))] = m.group(2)
            else:
                out["freeze_malformed_lines"] += 1
        out["freeze_entries"] = len(frozen)
        if out["freeze_malformed_lines"]:
            problems.append({"category": "dependency-freeze-malformed", "count": out["freeze_malformed_lines"]})
        if not frozen:
            problems.append({"category": "dependency-freeze-empty"})
    check = raw / "pip-check.txt"
    if not check.exists():
        problems.append({"category": "dependency-check-missing"})
    else:
        out["pip_check_passed"] = check.read_text(encoding="utf-8", errors="replace").strip() == \
            "No broken requirements found."
        if not out["pip_check_passed"]:
            problems.append({"category": "dependency-check-failed"})
    for key, file in (("install_exit", "pip-install-exit.txt"), ("check_exit", "pip-check-exit.txt")):
        f = raw / file
        try:
            out[key] = _count(f.read_text()) if f.exists() else None
        except Malformed:
            out[key] = None
        if out[key] != 0:
            problems.append({"category": f"dependency-{key.replace('_', '-')}-nonzero-or-missing"})
    out["pinned_versions_agree"] = all(frozen.get(n) == v for n, v in PINNED_DISTRIBUTIONS.items())
    if not out["pinned_versions_agree"]:
        problems.append({"category": "dependency-pinned-version-mismatch"})
    out["report_freeze_agree"] = bool(installed) and all(frozen.get(n) == v for n, v in installed.items())
    if installed and not out["report_freeze_agree"]:
        problems.append({"category": "dependency-report-freeze-mismatch"})
    return out


# --- the gate ---------------------------------------------------------------------------------------------------------
def evaluate(expected_file: Path, raw: Path, candidate: Path):
    tests, worlds = _expected(expected_file)
    problems, results = [], {}
    prov = raw / "provenance.json"
    if not prov.exists():
        problems.append({"category": "provenance-missing"})
        results["provenance"] = {"present": False}
    else:
        try:
            p = json.loads(prov.read_text())
            if not isinstance(p, dict):
                raise ValueError
            results["provenance"] = _validated_provenance(p)
            if not results["provenance"]["passed"]:
                problems.append({"category": "provenance-failed"})
        except ValueError:
            problems.append({"category": "provenance-malformed"})
            results["provenance"] = {"present": True, "valid": False}
    results["dependencies"] = _dependencies(raw, problems)
    results["junit"] = {}
    for report in REPORTS:
        wanted = tests.get(report)
        if not wanted:
            problems.append({"category": "inventory-missing-report", "report": report})
            continue
        path = raw / report
        if not path.exists():
            problems.append({"category": "report-missing", "report": report})
            continue
        try:
            j = _junit(path, set(wanted))
        except Malformed as m:
            problems.append({"category": m.args[0], "report": report})
            continue
        results["junit"][report] = j
        for ident, status in sorted(j["cases"].items()):
            if status != "passed":
                problems.append({"category": f"case-{status}", "report": report, "test_id": ident})
        for ident in sorted(set(wanted) - set(j["cases"])):
            problems.append({"category": "case-missing", "report": report, "test_id": ident})
        if j["unknown_identity_sha256"]:
            problems.append({"category": "case-unexpected", "report": report,
                             "count": len(j["unknown_identity_sha256"])})
        suite = j["suite"]
        if suite["tests"] != len(wanted) or suite["tests"] != j["cases_counted"]["tests"]:
            problems.append({"category": "suite-total-mismatch", "report": report})
        for k in ("failures", "errors", "skipped"):
            if suite[k] != 0:
                problems.append({"category": f"suite-{k}-nonzero", "report": report, "count": suite[k]})
    results["worlds"] = None
    attempts_file = raw / "spaces-governed" / "governed-world-attempts.jsonl"
    if worlds:
        if not attempts_file.exists():
            problems.append({"category": "worlds-missing"})
        else:
            records, malformed = [], 0
            for line in attempts_file.read_text(errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                    records.append((str(r["test"]), _count(r["attempts"])))
                except (ValueError, KeyError, TypeError, Malformed):
                    malformed += 1
            if malformed:
                problems.append({"category": "worlds-malformed", "count": malformed})
            seen = [t for t, _ in records]
            unknown = [t for t in seen if t not in worlds]
            results["worlds"] = [{"test": t, "attempts": a} for t, a in records if t in worlds]
            if unknown:
                problems.append({"category": "worlds-unexpected", "count": len(unknown)})
            if len(seen) != len(set(seen)):
                problems.append({"category": "worlds-repeated"})
            for ident in sorted(set(worlds) - set(seen)):
                problems.append({"category": "worlds-missing-world", "test_id": ident})
            for t, a in records:
                if worlds.get(t) == "positive" and not a > 0:
                    problems.append({"category": "worlds-without-governed-attempts", "test_id": t})
                if worlds.get(t) == "zero" and a != 0:
                    problems.append({"category": "worlds-auth-only-with-attempts", "test_id": t})
    results["clusters"], endpoints = {}, []
    for name in CLUSTERS:
        path = raw / name / "cluster-config.json"
        if not path.exists():
            problems.append({"category": "cluster-report-missing", "cluster": name})
            continue
        try:
            record = json.loads(path.read_text())
            port = record["port"]
            if not isinstance(port, int) or not 0 < port < 65536:
                raise Malformed("port")
            directory = record["dir"]
            if not isinstance(directory, str):
                raise Malformed("dir")
        except (ValueError, KeyError, TypeError, Malformed):
            problems.append({"category": "cluster-report-malformed", "cluster": name})
            continue
        sm = _SERVER.match(record.get("server_version") or "") if isinstance(record.get("server_version"),
                                                                             str) else None
        published = {"port": port, "dir_sha256": _sha(directory),
                     "dir_is_disposable": bool(re.match(r"^/tmp/kalillac-e0x-s2-[A-Za-z0-9_]{1,32}$", directory)),
                     "loopback_only": record.get("listen_addresses") == "127.0.0.1",
                     "removed": record.get("removed") is True,
                     "server_version": sm.group(1) if sm else None,
                     "password_field": any(re.search(r"(?i)pass", str(k)) for k in record)}
        results["clusters"][name] = published
        for flag, category in (("loopback_only", "cluster-not-loopback"), ("removed", "cluster-teardown-unverified"),
                               ("dir_is_disposable", "cluster-directory-not-disposable")):
            if not published[flag]:
                problems.append({"category": category, "cluster": name})
        if published["password_field"]:
            problems.append({"category": "cluster-password-field", "cluster": name})
        if published["server_version"] is None:
            problems.append({"category": "cluster-not-postgresql-16", "cluster": name})
        endpoints.append((port, directory))
    if len({e[0] for e in endpoints}) != len(endpoints) or len({e[1] for e in endpoints}) != len(endpoints):
        problems.append({"category": "clusters-not-distinct"})
    try:
        b = _boundary_result(candidate)
        b.pop("_raw")
        results["boundary"] = b
        if b["violations"] or not b["allowlist_exact"]:
            problems.append({"category": "boundary-violations", "count": b["violations"]})
    except Exception:                                          # noqa: BLE001 - fixed category only
        problems.append({"category": "boundary-unavailable"})
        results["boundary"] = {"available": False}
    return problems, results


def check(expected_file: Path, raw: Path, candidate: Path) -> int:
    tests, worlds = _expected(expected_file)
    known = set(worlds) | {i for ids in tests.values() for i in ids} | set(REPORTS) | set(CLUSTERS)
    problems, results = evaluate(expected_file, raw, candidate)
    for report, j in results["junit"].items():
        print(f"{report}: suite {json.dumps(j['suite'], sort_keys=True)}")
    _print_problems(problems, known)
    return 1 if problems else 0


# --- the publication boundary -------------------------------------------------------------------------------------------
CATEGORIES = frozenset({
    "provenance-missing", "provenance-failed", "provenance-malformed", "inventory-missing-report", "report-missing",
    "report-unparsable", "report-without-suite", "report-suite-attribute-malformed", "case-failed", "case-error",
    "case-skipped", "case-duplicate", "case-missing", "case-unexpected", "suite-total-mismatch",
    "suite-failures-nonzero", "suite-errors-nonzero", "suite-skipped-nonzero", "worlds-missing", "worlds-malformed",
    "worlds-unexpected", "worlds-repeated", "worlds-missing-world", "worlds-without-governed-attempts",
    "worlds-auth-only-with-attempts", "cluster-report-missing", "cluster-report-malformed", "cluster-not-loopback",
    "cluster-teardown-unverified", "cluster-directory-not-disposable", "cluster-password-field",
    "cluster-not-postgresql-16", "clusters-not-distinct", "boundary-violations", "boundary-unavailable",
    "dependency-install-report-missing", "dependency-install-report-malformed", "dependency-install-entry-malformed",
    "dependency-unapproved-package", "dependency-unapproved-source", "dependency-hash-missing",
    "dependency-freeze-missing", "dependency-freeze-malformed", "dependency-freeze-empty", "dependency-check-missing",
    "dependency-check-failed", "dependency-install-exit-nonzero-or-missing", "dependency-check-exit-nonzero-or-missing",
    "dependency-pinned-version-mismatch", "dependency-report-freeze-mismatch"})
FIELDS = frozenset({
    # provenance
    "python", "pip", "distributions", "psycopg_impl", "pq_module_is_binary", "libpq", "pins_ok", "server_version",
    "actions", "actions_all_immutable", "libpq_connection_variables_set", "other_pg_variables_count", "github_sha",
    "run_id", "run_attempt", "git_head", "image_os", "image_version", "setup_python_version", "passed", "present",
    "valid",
    # dependencies
    "install_report_present", "install_report_sha256", "installed", "unapproved_package_count",
    "approved_source_count", "unapproved_source_count", "hash_count", "freeze_present", "freeze_sha256",
    "freeze_entries", "freeze_malformed_lines", "pip_check_passed", "install_exit", "check_exit",
    "pinned_versions_agree", "report_freeze_agree", "name", "version",
    # junit
    "suite", "cases_counted", "cases", "unknown_identity_sha256", "tests", "failures", "errors", "skipped",
    # clusters
    "port", "dir_sha256", "dir_is_disposable", "loopback_only", "removed", "password_field",
    # server logs
    "connections_authorized", "statement_keywords", "other_statements",
    # worlds, boundary, check
    "test", "attempts", "runtime_files", "findings", "violations", "violations_by_rule", "allowlist_exact",
    "available", "problems", "category", "report", "test_id", "count", "cluster"})
STATUSES = frozenset({"passed", "failed", "error", "skipped", "duplicate"})
IMPLEMENTATIONS = frozenset({"binary", "c", "python"})
_TYPED = (re.compile(r"^[0-9a-f]{40}$"), re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[0-9]{1,20}$"), _VERSION,
          re.compile(r"^3\.[0-9]{1,2}\.[0-9]{1,2}$"), re.compile(r"^16\.[0-9]{1,3}$"), _IMAGE_OS, _IMAGE_VERSION)


def _allowed_string(value, known):
    return (value in known or value in CATEGORIES or value in STATUSES or value in IMPLEMENTATIONS
            or value in RULES or value in KEYWORDS or value in LIBPQ_CONNECTION_VARIABLES or _approved_action(value)
            or any(p.match(value) for p in _TYPED))


def _validate(value, known):
    """Every published key is a field name or a known name; every string is from an explicit set or a narrow typed
    form. Anything else (including a fresh value never seen before) makes the publication invalid."""
    if value is None or isinstance(value, bool) or (isinstance(value, int) and 0 <= value <= MAX_COUNT * 10):
        return
    if isinstance(value, str):
        if _allowed_string(value, known):
            return
        raise Malformed("publication-string")
    if isinstance(value, list):
        for v in value:
            _validate(v, known)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not (isinstance(k, str) and (k in FIELDS or k in known or k in KEYWORDS or k in RULES
                                            or k in PINNED_DISTRIBUTIONS)):
                raise Malformed("publication-key")
            _validate(v, known)
        return
    raise Malformed("publication-type")


def _print_problems(problems, known):
    for p in problems:
        try:
            _validate(p, known)
            print("CHECK FAILURE: " + json.dumps(p, sort_keys=True))
        except Malformed:
            print("CHECK FAILURE: {\"category\": \"problem-withheld\"}")


def publish(expected_file: Path, raw: Path, out: Path, candidate: Path, github_output: Path | None) -> int:
    tests, worlds = _expected(expected_file)
    known = set(worlds) | {i for ids in tests.values() for i in ids} | set(REPORTS) | set(CLUSTERS) \
        | _approved_packages()
    problems, results = evaluate(expected_file, raw, candidate)
    files = {
        "provenance.json": results["provenance"],
        "dependencies.json": results["dependencies"],
        "junit-summary.json": results["junit"],
        "clusters.json": results["clusters"],
        "server-log-summary.json": {name: _server_log_summary(raw / rel) for name, rel in SERVER_LOGS.items()},
        "governed-worlds.json": results["worlds"],
        "boundary.json": results["boundary"],
        "check.json": {"passed": not problems, "problems": problems},
    }
    assert set(files) == set(PUBLISHABLE)
    if out.exists():
        shutil.rmtree(out)
    staging = Path(tempfile.mkdtemp(prefix=".s2-publish-", dir=str(out.parent)))
    try:
        for name in PUBLISHABLE:
            _validate(files[name], known)
            (staging / name).write_text(json.dumps(files[name], indent=2, sort_keys=True))
        for name in PUBLISHABLE:                                 # re-read and re-validate what was written
            _validate(json.loads((staging / name).read_text()), known)
        if sorted(p.name for p in staging.iterdir()) != sorted(PUBLISHABLE):
            raise Malformed("publication-incomplete")
        os.replace(staging, out)                                 # atomic: complete and valid, or nothing
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if github_output is not None:
        with open(github_output, "a") as f:
            f.write("published=true\n")
    _print_problems(problems, known)
    print(f"publication: {len(PUBLISHABLE)} validated files; check {'passed' if not problems else 'failed'}")
    return 0 if not problems else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("provenance")
    p.add_argument("--report", type=Path, required=True)
    b = sub.add_parser("boundary")
    b.add_argument("--candidate", type=Path, required=True)
    b.add_argument("--raw", type=Path, required=True)
    s = sub.add_parser("summary")
    s.add_argument("--junit", type=Path, required=True)
    s.add_argument("--expected", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("--expected", type=Path, required=True)
    c.add_argument("--raw", type=Path, required=True)
    c.add_argument("--candidate", type=Path, required=True)
    u = sub.add_parser("publish")
    u.add_argument("--expected", type=Path, required=True)
    u.add_argument("--raw", type=Path, required=True)
    u.add_argument("--out", type=Path, required=True)
    u.add_argument("--candidate", type=Path, required=True)
    u.add_argument("--github-output", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        print("encryption_s2_ci: invalid arguments")
        return 2
    try:
        if args.command == "provenance":
            return provenance(args.report)
        if args.command == "boundary":
            return boundary(args.candidate, args.raw)
        if args.command == "summary":
            return summary(args.junit, args.expected)
        if args.command == "check":
            return check(args.expected, args.raw, args.candidate)
        return publish(args.expected, args.raw, args.out, args.candidate, args.github_output)
    except Malformed as m:
        print(f"encryption_s2_ci {args.command}: malformed input ({m.args[0] if m.args else 'unknown'})")
        return 3
    except BaseException:                                        # noqa: BLE001 - never echo raw content or a trace
        print(f"encryption_s2_ci {args.command}: internal error")
        return 3


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    sys.exit(main())

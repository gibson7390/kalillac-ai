"""Phase 4C.3B S2 CI: provenance, the boundary step, the evidence gate and the structured publication boundary.

Raw material (JUnit, pytest output, PostgreSQL server logs, per-test observations, pip logs and reports, cluster
records, checker output) lives only in a raw scratch directory outside the workspace ($RUNNER_TEMP). It is never
uploaded and never printed. Everything this script prints or publishes is *constructed* from validated fields only:

* test identities that are in the reviewed inventory (an unknown identity is counted and hashed, never shown);
* fixed categories (report names, cluster names, problem categories, statuses, rule names, keyword names);
* package identities that the repository's own requirement files declare, with validated version strings;
* bounded integers, booleans, validated version and runtime fields, and SHA-256 hashes.

Every required input is read strictly before anything is constructed from it: strict UTF-8, JSON without duplicate
members or NaN, exact JSON types (a boolean is never an integer), whole-string formats, required keys present,
lists valid as a whole (never filtered), subprocess output accepted only from a process that exited 0, and all three
reviewed requirement files present with non-null matching digests. Missing evidence is never a default success.
JUnit reports must have pytest's structure in UTF-8, with every testcase inside the suite whose totals count it;
every cluster must report the PostgreSQL minor of the one probed binary; every expected world must be a case of the
governed Space report. A malformed report is one fixed category and never stops the rest of the publication.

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
REQUIREMENT_FILES = ("requirements-production-lock.txt", "requirements-dev.txt", "requirements-database.txt",
                     "requirements-files.txt")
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
         "governed-internal", "event-api", "event-api-escape", "event-api-noncanonical", "scope-unresolved",
         "analysis-incomplete", "unparsable", "allow-list")
PIP_REPORT_VERSIONS = frozenset({"1"})          # pip's installation report format version(s) this gate understands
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
# `postgres --version`: the upstream form, or a Debian/Ubuntu package build of the same release, for example
# `postgres (PostgreSQL) 16.11 (Ubuntu 16.11-1.pgdg24.04+1)` or `... 16.2 (Debian 16.2-1.pgdg120+2)`. Only major 16;
# a suffix must name the same minor (a contradictory suffix is refused). Only the bare `16.x` is ever published.
_SERVER = re.compile(r"^postgres \(PostgreSQL\) (16\.[0-9]{1,3})"
                     r"(?: \((?:Ubuntu|Debian) (16\.[0-9]{1,3})-[0-9A-Za-z.+~]{1,40}\))?$")
_PY_VERSION = re.compile(r"^3\.[0-9]{1,2}\.[0-9]{1,2}$")
_PG_VARIABLE = re.compile(r"^PG[A-Za-z0-9_]{0,126}$")


class Malformed(Exception):
    """Raised for unusable input; carries a fixed category only, never input contents."""


def _read_text(path: Path, category: str) -> str:
    """Strict UTF-8: undecodable evidence is malformed evidence, never repaired by substitution."""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise Malformed(category) from None


def _strict_json(text: str, category: str):
    """JSON with no duplicate member at any depth and no NaN/Infinity: a contradictory duplicate is never resolved
    by keeping the last value."""
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise Malformed(category)
            out[key] = value
        return out

    def no_constant(name):
        raise Malformed(category)
    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=no_constant)
    except ValueError:
        raise Malformed(category) from None


def _server_minor(value):
    """The PostgreSQL 16 minor (`16.x`) of a `postgres --version` line, or None."""
    if type(value) is not str:
        return None
    m = _SERVER.fullmatch(value)
    if not m or (m.group(2) is not None and m.group(2) != m.group(1)):
        return None
    return m.group(1)


def _exact_object(value, spec: dict) -> bool:
    """An object with exactly the keys of `spec`, each of exactly the given type (bool is not int)."""
    return type(value) is dict and set(value) == set(spec) and all(type(value[k]) is t for k, t in spec.items())


def _exit_status(path: Path):
    """The recorded exit status of a step's subprocess: exactly one canonical decimal line, else None."""
    try:
        text = _read_text(path, "exit")
    except (Malformed, OSError):
        return None
    m = re.fullmatch(r"(0|[1-9][0-9]{0,2})\n?", text)
    return int(m.group(1)) if m else None


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _count(value):
    """A bounded non-negative integer: an int (not bool) or a string of digits only (no sign, space or newline)."""
    if type(value) is int:
        text = str(value)
    elif type(value) is str:
        text = value
    else:
        raise Malformed("count")
    if not _DIGITS.fullmatch(text) or int(text) > MAX_COUNT:
        raise Malformed("count")
    return int(text)


def _version_or_none(value):
    return value if type(value) is str and _VERSION.fullmatch(value) else None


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


def _requirement_texts(problems=None):
    """Each reviewed requirement file's text. A missing or undecodable input is a problem, never skipped silently."""
    texts = {}
    for f in REQUIREMENT_FILES:
        path = REPO / f
        if not path.is_file():
            if problems is not None:
                problems.append({"category": "dependency-requirement-missing"})
            continue
        try:
            texts[f] = _read_text(path, "dependency-requirement-undecodable")
        except Malformed as m:
            if problems is not None:
                problems.append({"category": m.args[0]})
    return texts


def _requirement_roots(problems=None):
    """The reviewed requirement files' exact pins: normalized name -> version (`name==version`, extras ignored)."""
    roots = {}
    for f, text in _requirement_texts(problems).items():
        for line in text.splitlines():
            m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)(\[[^\]]*\])?\s*==\s*([^\s;#]+)", line)
            if m:
                name, version = _norm(m.group(1)), m.group(3)
                if roots.get(name, version) != version and problems is not None:
                    problems.append({"category": "dependency-requirement-conflict"})
                roots.setdefault(name, version)
    return roots


def _requirement_digests():
    """The current SHA-256 of each reviewed requirement file (None for a missing one, which is never a match)."""
    return {f: hashlib.sha256((REPO / f).read_bytes()).hexdigest() if (REPO / f).is_file() else None
            for f in REQUIREMENT_FILES}


def _checkout_head():
    """The workspace checkout's commit at the time of the call (None outside a Git checkout)."""
    head = _run("git", "-C", str(REPO), "rev-parse", "HEAD")
    return head if _HEX40.fullmatch(head or "") else None


def _approved_packages():
    """The approved package identities: every name the repository's requirement files declare, and the dependency
    closure of those names (Requires-Dist of the installed distributions, extras included). An installed package
    that no declared requirement reaches is not approved."""
    roots = set(_requirement_roots())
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
    """A probe's output, only when the process exited 0; otherwise (nonzero, timeout, not runnable) nothing."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _approved_action(a) -> bool:
    return isinstance(a, str) and bool(_ACTION.fullmatch(a)) and a.split("@")[0] in APPROVED_ACTIONS


# Every required raw provenance field: exact JSON type, exact keys for nested objects, exact format. A field that is
# missing, null, of another type (bool is not int), malformed or partly malformed fails as a whole: nothing is
# filtered, coerced or defaulted. Unknown extra top-level keys are ignored (and never published).
_PROVENANCE_RAW = {
    "python": lambda v: type(v) is str and bool(_PY_VERSION.fullmatch(v)),
    "pip": lambda v: type(v) is str and bool(re.match(r"pip ([0-9][0-9.]{0,20})(?: |$)", v))
                     and _VERSION.fullmatch(re.match(r"pip ([0-9][0-9.]{0,20})", v).group(1)) is not None,
    "runner": lambda v: _exact_object(v, {"ImageOS": str, "ImageVersion": str}),
    "github": lambda v: _exact_object(v, {"GITHUB_SHA": str, "GITHUB_RUN_ID": str, "GITHUB_RUN_ATTEMPT": str}),
    "git_head": lambda v: type(v) is str and bool(_HEX40.fullmatch(v)),
    "ambient_pg_variable_names": lambda v: type(v) is list and len(set(map(repr, v))) == len(v) and all(
        type(x) is str and bool(_PG_VARIABLE.fullmatch(x)) for x in v),
    "setup_python": lambda v: _exact_object(v, {"python_version": str}),
    "actions": lambda v: type(v) is list and all(type(x) is str for x in v),
    "distributions": lambda v: _exact_object(v, {k: str for k in PINNED_DISTRIBUTIONS}),
    "psycopg_impl": lambda v: type(v) is str,
    "pq_module": lambda v: type(v) is str,
    "libpq": lambda v: type(v) is int and 0 < v < 10 ** 7,
    "pins_ok": lambda v: type(v) is bool,
    "server_version": lambda v: _server_minor(v) is not None,
    "requirements_sha256": lambda v: _exact_object(v, {f: str for f in REQUIREMENT_FILES}) and all(
        _HEX64.fullmatch(x) for x in v.values()),
    "passed": lambda v: type(v) is bool,
    "problems": lambda v: type(v) is list and all(type(x) is str for x in v),
}


def _provenance_raw_problems(raw: dict) -> list:
    return [field for field, valid in _PROVENANCE_RAW.items() if field not in raw or not valid(raw[field])]


def _validated_provenance(raw: dict) -> dict:
    """The published projection of provenance: validated fields only."""
    def pick(value, pattern):
        return value if type(value) is str and pattern.fullmatch(value) else None
    dists = raw.get("distributions") if isinstance(raw.get("distributions"), dict) else {}
    pip = raw.get("pip") if isinstance(raw.get("pip"), str) else ""
    m = re.match(r"^pip ([0-9][0-9.]{0,20})(?: |$)", pip)
    github = raw.get("github") if isinstance(raw.get("github"), dict) else {}
    runner = raw.get("runner") if isinstance(raw.get("runner"), dict) else {}
    actions = raw.get("actions") if isinstance(raw.get("actions"), list) else []
    # The ambient list is valid as a whole or not at all: a malformed element is never filtered away.
    ambient = raw.get("ambient_pg_variable_names")
    ambient = ambient if _PROVENANCE_RAW["ambient_pg_variable_names"](ambient) else None
    return {
        "python": pick(raw.get("python"), _PY_VERSION),
        "pip": m.group(1) if m and _VERSION.fullmatch(m.group(1)) else None,
        "distributions": {k: _version_or_none(dists.get(k)) for k in PINNED_DISTRIBUTIONS},
        "psycopg_impl": raw.get("psycopg_impl") if raw.get("psycopg_impl") in ("binary", "c", "python") else None,
        "pq_module_is_binary": raw.get("pq_module") == "psycopg_binary.pq",
        "libpq": raw.get("libpq") if _PROVENANCE_RAW["libpq"](raw.get("libpq")) else None,
        "pins_ok": raw.get("pins_ok") is True,
        "server_version": _server_minor(raw.get("server_version")),
        "actions": [a for a in actions if _approved_action(a)],
        "actions_all_immutable": bool(actions) and all(_approved_action(a) for a in actions),
        "libpq_connection_variables_set": None if ambient is None else sorted(
            v for v in ambient if v in LIBPQ_CONNECTION_VARIABLES),
        "other_pg_variables_count": None if ambient is None else len(
            [v for v in ambient if v not in LIBPQ_CONNECTION_VARIABLES]),
        "github_sha": pick(github.get("GITHUB_SHA"), _HEX40),
        "run_id": pick(github.get("GITHUB_RUN_ID"), _DIGITS),
        "run_attempt": pick(github.get("GITHUB_RUN_ATTEMPT"), _DIGITS),
        "git_head": pick(raw.get("git_head"), _HEX40),
        "image_os": pick(runner.get("ImageOS"), _IMAGE_OS),
        "image_version": pick(runner.get("ImageVersion"), _IMAGE_VERSION),
        "setup_python_version": pick((raw.get("setup_python") or {}).get("python_version")
                                     if isinstance(raw.get("setup_python"), dict) else None,
                                     _PY_VERSION),
        "requirements_sha256": {f: pick((raw.get("requirements_sha256") or {}).get(f), _HEX64)
                                if isinstance(raw.get("requirements_sha256"), dict) else None
                                for f in REQUIREMENT_FILES},
        "passed": raw.get("passed") is True,
    }


def _provenance_field_problems(v: dict) -> list:
    """Every required runtime field, validated independently of any recorded verdict: the names of the fields that
    are missing, malformed or contradictory. Used by the provenance step and, again, by the final gate."""
    bad = []
    expect = {
        "python": v.get("python") == PINNED_PYTHON,
        "pip": v.get("pip") is not None,
        "distributions": v.get("distributions") == PINNED_DISTRIBUTIONS,
        "psycopg_impl": v.get("psycopg_impl") == "binary",
        "pq_module_is_binary": v.get("pq_module_is_binary") is True,
        "libpq": v.get("libpq") is not None,
        "pins_ok": v.get("pins_ok") is True,
        "server_version": v.get("server_version") is not None,
        "actions": sorted(a.split("@")[0] for a in v.get("actions") or []) == sorted(APPROVED_ACTIONS),
        "actions_all_immutable": v.get("actions_all_immutable") is True,
        "libpq_connection_variables_set": v.get("libpq_connection_variables_set") == [],
        "github_sha": v.get("github_sha") is not None,
        "git_head": v.get("git_head") is not None and v.get("git_head") == v.get("github_sha"),
        "run_id": v.get("run_id") is not None,
        "run_attempt": v.get("run_attempt") is not None,
        "image_os": v.get("image_os") is not None,
        "image_version": v.get("image_version") is not None,
        "setup_python_version": v.get("setup_python_version") == PINNED_PYTHON,
        # every reviewed input present (no null digest on either side) and unchanged since the runtime record
        "requirements_sha256": None not in _requirement_digests().values()
                               and v.get("requirements_sha256") == _requirement_digests(),
    }
    bad += [field for field, ok in expect.items() if not ok]
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # On the runner the checkout itself is re-read now: it must still be the recorded, triggering commit.
        if not (_checkout_head() == v.get("git_head") == os.environ.get("GITHUB_SHA")):
            bad.append("checkout")
    return bad


def provenance(report: Path) -> int:
    from importlib import metadata
    info = {"python": platform.python_version(),
            "runner": {k: os.environ.get(k) for k in ("ImageOS", "ImageVersion")},
            "github": {k: os.environ.get(k) for k in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")},
            "git_head": _checkout_head(),
            "pip": _run(sys.executable, "-m", "pip", "--version"),
            "ambient_pg_variable_names": sorted(k for k in os.environ if k.startswith("PG")),
            "setup_python": {"python_version": os.environ.get("S2_SETUP_PYTHON_VERSION")},
            "requirements_sha256": _requirement_digests()}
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
    problems = list(dict.fromkeys(_provenance_raw_problems({**info, "passed": True, "problems": []}) +
                                  _provenance_field_problems(_validated_provenance({**info, "passed": True}))))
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
# --- JUnit: the pytest 8.4.2 report contract ---------------------------------------------------------------------
# One authoritative boundary: the bytes are decoded once as strict UTF-8; the text must consist of XML 1.0
# characters only (no NUL, no other C0 control except TAB/LF/CR, no U+FFFE/U+FFFF); the XML declaration, if any,
# must name UTF-8; and the parser consumes that validated TEXT (expat is then told UTF-8), never the original bytes,
# so no encoding is detected or declared anywhere else.
#
# The supported grammar is exactly what pytest 8.4.2's junitxml writes (junit_family xunit2), every element checked
# for its tag, its parent, its attributes, its children and its text:
#   testsuites   root; attributes name [+ optional aggregate tests/failures/errors/skipped/time]; children testsuite
#   testsuite    root, or child of testsuites; attributes name tests failures errors skipped [time timestamp
#                hostname]; children: at most one properties, then testcase*
#   testcase     child of testsuite; attributes classname name [time]; children: at most one properties, then one
#                of the outcome sequences (), (failure), (error), (skipped), (skipped, error), and at most one
#                system-out and one system-err per reported phase (setup, call, teardown: at most three each)
#   failure, error, skipped   child of testcase; attributes [message type]; text only, no child element
#   system-out, system-err    child of testcase; no attribute; text only (captured output is text, never markup)
#   properties   child of testsuite or testcase; no attribute, no text; children property*
#   property     child of properties; attributes exactly name value; empty
# Anything else is refused with a fixed category: an element in an unsupported position (an outcome inside captured
# output, a testcase inside a testcase), an unknown element or attribute, stray text.
#
# Counts follow pytest's own accounting. `failures`, `errors` and `skipped` count the testcase elements carrying
# that outcome. `tests` is pytest's per-report stats sum minus its double records: a passing call that then errors
# in teardown counts 2 (passed, error) in one element; a skip that then errors in teardown counts 2 (skipped, error)
# in one element; a failing call that then errors in teardown is two consecutive elements of one identity (failure,
# then error "failed on teardown with ...") counted once. That one pattern is one test with status `error`; any other
# repeated identity is `duplicate`. No unsuccessful element can ever produce a `passed` identity.
_XML_DECLARATION = re.compile(r'<\?xml version="1\.0"(?: encoding="([A-Za-z0-9._-]{1,40})")?'
                              r'(?: standalone="(?:yes|no)")?\s*\?>')
_NOT_XML_CHAR = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")
_COUNTS = ("tests", "failures", "errors", "skipped")
_OUTCOMES = ("failure", "error", "skipped")
_CAPTURES = ("system-out", "system-err")
_OUTCOME_SEQUENCES = {(), ("failure",), ("error",), ("skipped",), ("skipped", "error")}
_ALLOWED_ATTRIBUTES = {
    "testsuites": frozenset({"name", "tests", "failures", "errors", "skipped", "time"}),
    "testsuite": frozenset({"name", "tests", "failures", "errors", "skipped", "time", "timestamp", "hostname"}),
    "testcase": frozenset({"classname", "name", "time"}),
    "failure": frozenset({"message", "type"}), "error": frozenset({"message", "type"}),
    "skipped": frozenset({"message", "type"}),
    "system-out": frozenset(), "system-err": frozenset(), "properties": frozenset(),
    "property": frozenset({"name", "value"}),
}
_ALLOWED_PARENTS = {
    "testsuites": {None}, "testsuite": {None, "testsuites"}, "testcase": {"testsuite"},
    "failure": {"testcase"}, "error": {"testcase"}, "skipped": {"testcase"},
    "system-out": {"testcase"}, "system-err": {"testcase"}, "properties": {"testsuite", "testcase"},
    "property": {"properties"},
}
_TEXT_ELEMENTS = frozenset(_OUTCOMES + _CAPTURES)
_TEARDOWN_ERROR = "failed on teardown with "


def _blank(text) -> bool:
    return text is None or not text.strip()


def _case_identity(classname: str, name: str, known: set) -> str:
    """The pytest node id for a testcase: `classname` is the dotted module path, possibly followed by class names,
    so every split is tried and only an identity in the reviewed inventory is accepted (two would be ambiguous)."""
    parts = classname.split(".")
    candidates = ["/".join(parts[:k]) + ".py::" + "::".join(parts[k:] + [name]) for k in range(len(parts), 0, -1)]
    matches = [c for c in candidates if c in known]
    if len(matches) > 1:
        raise Malformed("report-testcase-malformed")
    return matches[0] if matches else candidates[0]


def _junit_text(data: bytes) -> str:
    """The encoding boundary: validated UTF-8 text of XML characters with, at most, a UTF-8 declaration."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Malformed("report-undecodable") from None
    if _NOT_XML_CHAR.search(text):                    # NUL (e.g. BOM-less UTF-16 read as UTF-8), C0, U+FFFE/F
        raise Malformed("report-invalid-characters")
    if text.startswith("﻿"):
        raise Malformed("report-structure-unsupported")
    declaration = _XML_DECLARATION.match(text)
    if text.startswith("<?xml") and not declaration:
        raise Malformed("report-encoding-unsupported")
    if declaration and declaration.group(1) is not None and declaration.group(1).lower() != "utf-8":
        raise Malformed("report-encoding-unsupported")
    body = text[declaration.end():] if declaration else text
    if "<?" in body or re.search(r"<!(?!--)", body):  # no DTD, entity or further processing instruction
        raise Malformed("report-structure-unsupported")
    return text


def _junit_grammar(root):
    """Every element against the contract: tag, parent, attributes, children, text."""
    parents = {child: parent for parent in root.iter() for child in parent}
    for element in root.iter():
        tag = element.tag
        if tag not in _ALLOWED_PARENTS:
            raise Malformed("report-structure-unsupported")
        parent = parents.get(element)
        if (parent.tag if parent is not None else None) not in _ALLOWED_PARENTS[tag]:
            raise Malformed("report-testcase-misplaced" if tag == "testcase" else
                            "report-outcome-misplaced" if tag in _OUTCOMES else "report-structure-unsupported")
        if not set(element.attrib) <= _ALLOWED_ATTRIBUTES[tag]:
            raise Malformed("report-attribute-unsupported")
        if parent is not None and not _blank(element.tail):   # no stray text between any two elements
            raise Malformed("report-structure-unsupported")
        if tag in _TEXT_ELEMENTS:
            continue                                  # text content (already escaped by pytest); children refused
        if not _blank(element.text):
            raise Malformed("report-structure-unsupported")
        if tag == "property" and (set(element.attrib) != {"name", "value"} or len(element)):
            raise Malformed("report-structure-unsupported")
    for container in [root] + list(root.iter("testsuite")) + list(root.iter("testcase")):
        if sum(1 for c in container if c.tag == "properties") > 1:
            raise Malformed("report-structure-unsupported")


def _case_outcomes(case) -> tuple:
    tags = [c.tag for c in case if c.tag != "properties"]
    outcomes = tuple(t for t in tags if t in _OUTCOMES)
    if outcomes not in _OUTCOME_SEQUENCES:
        raise Malformed("report-outcome-misplaced")
    if any(tags.count(t) > 3 for t in _CAPTURES):    # at most one per reported phase (setup, call, teardown)
        raise Malformed("report-structure-unsupported")
    return outcomes


def _junit(path: Path, known: set):
    """Structured report under the pytest 8.4.2 contract: per-suite totals validated against pytest's accounting of
    the suite's own testcase elements, and per known identity its status. Unknown identities are counted and hashed.
    Never any message, type, body or captured output. Anything outside the contract is a fixed category
    (Malformed), never an exception that escapes."""
    text = _junit_text(path.read_bytes())             # FileNotFoundError: the caller reports `missing`
    try:
        root = ET.fromstring(text)                    # the validated text, never the original bytes
    except Exception:                                 # noqa: BLE001 - any parser failure is one category
        raise Malformed("report-unparsable") from None
    _junit_grammar(root)
    if root.tag == "testsuites":
        suites = list(root)
        if not suites:
            raise Malformed("report-without-suite")
    else:
        suites = [root]
    totals, consistent = {k: 0 for k in _COUNTS}, True
    cases, unknown, all_outcomes = {}, [], []
    for suite in suites:
        if any(suite.get(k) is None for k in _COUNTS):
            raise Malformed("report-suite-attribute-missing")
        try:
            declared = {k: _count(suite.get(k)) for k in _COUNTS}
        except Malformed:
            raise Malformed("report-suite-attribute-malformed") from None
        observed = {k: 0 for k in _COUNTS}
        previous = None                               # (identity, outcomes) of the previous testcase element
        for case in (c for c in suite if c.tag == "testcase"):
            classname, name = case.get("classname"), case.get("name")
            if not (type(classname) is str and type(name) is str and classname and name
                    and not _blank(classname) and classname == classname.strip()):
                raise Malformed("report-testcase-malformed")
            outcomes = _case_outcomes(case)
            all_outcomes.extend(outcomes)
            ident = _case_identity(classname, name, known)
            teardown_error = outcomes == ("error",) and any(
                c.tag == "error" and (c.get("message") or "").startswith(_TEARDOWN_ERROR) for c in case)
            double = (previous == (ident, ("failure",)) and teardown_error)
            for k, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
                observed[k] += tag in outcomes
            if double:
                observed["tests"] += 0                # pytest: (failure 1 + error 1) - 1 double record
            elif outcomes == ("skipped", "error") or (teardown_error and outcomes == ("error",)):
                observed["tests"] += 2                # pytest counts the call outcome and the teardown error
            else:
                observed["tests"] += 1
            status = ("passed" if not outcomes else "failed" if outcomes == ("failure",)
                      else "skipped" if outcomes == ("skipped",) else "error")
            if ident in known:
                if double:
                    cases[ident] = "error"            # one test: failed in its call, errored in teardown
                else:
                    cases[ident] = "duplicate" if ident in cases else status
            else:
                if not double:
                    unknown.append(_sha(ident))
            previous = (ident, outcomes)
        consistent = consistent and observed == declared
        for k in _COUNTS:
            totals[k] += declared[k]
    if root.tag == "testsuites":                      # optional aggregate attributes must agree
        for k in _COUNTS:
            if root.get(k) is not None:
                try:
                    consistent = consistent and _count(root.get(k)) == totals[k]
                except Malformed:
                    raise Malformed("report-suite-attribute-malformed") from None
    counted = {"tests": len(cases) + len(unknown), "failures": sum(v == "failed" for v in cases.values()),
               "errors": sum(v == "error" for v in cases.values()),
               "skipped": sum(v == "skipped" for v in cases.values())}
    return {"suite": totals, "cases_counted": counted, "cases": cases, "unknown_identity_sha256": sorted(unknown),
            "consistent": consistent, "unsuccessful_elements": len(all_outcomes) > 0}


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
    try:
        lines = _read_text(path, "server-log-undecodable").splitlines()
    except Malformed:
        return {"present": True, "decodable": False}
    for line in lines:
        m = _LOG.search(line)
        if m:
            kw = m.group(1).upper()
            if kw in counts:
                counts[kw] += 1
            else:
                other += 1
        elif "LOG:  connection authorized" in line:
            connections += 1
    return {"present": True, "decodable": True, "connections_authorized": connections,
            "statement_keywords": counts, "other_statements": other}


# --- dependency evidence ------------------------------------------------------------------------------------------------
def _dependencies(raw: Path, problems: list, provenance_pip):
    """The installation evidence, validated completely: supported report schema and pip version, unique normalized
    identities in the report and in the freeze, approved identities, versions, sources and hashes, strict UTF-8,
    the actual exit status of install, check and freeze, and agreement between the report, the freeze, the runtime
    provenance and the reviewed requirement files. Any missing, malformed, duplicate or contradictory evidence is a
    fixed-category problem; nothing is overwritten or repaired."""
    approved = _approved_packages()
    roots = _requirement_roots(problems)
    out = {"install_report_present": False, "install_report_sha256": None, "install_report_version": None,
           "pip_version": None, "report_python_matches": False, "installed": [], "duplicate_install_entries": 0,
           "unapproved_package_count": 0, "approved_source_count": 0, "unapproved_source_count": 0,
           "direct_install_count": 0, "hash_count": 0, "hash_inconsistent_count": 0, "freeze_present": False,
           "freeze_sha256": None, "freeze_entries": 0, "freeze_malformed_lines": 0, "duplicate_freeze_entries": 0,
           "pip_check_passed": False, "install_exit": None, "check_exit": None, "freeze_exit": None,
           "pinned_versions_agree": False, "report_freeze_agree": False, "pip_versions_agree": False,
           "requirement_roots": len(roots), "requirement_mismatch_count": 0}
    report = raw / "pip-install-report.json"
    installed = {}
    if not report.exists():
        problems.append({"category": "dependency-install-report-missing"})
    else:
        out["install_report_present"] = True
        items = []
        try:
            data_text = _read_text(report, "dependency-install-report-undecodable")
            out["install_report_sha256"] = _sha(data_text)
            data = _strict_json(data_text, "dependency-install-report-malformed")
            if type(data) is not dict:
                raise Malformed("dependency-install-report-malformed")
            version = data.get("version")
            if type(version) is not str or version not in PIP_REPORT_VERSIONS:   # any type, never a TypeError
                problems.append({"category": "dependency-install-report-schema-unsupported"})
            else:
                out["install_report_version"] = version
            out["pip_version"] = _version_or_none(data.get("pip_version"))
            if out["pip_version"] is None:
                problems.append({"category": "dependency-pip-version-missing"})
            env = data.get("environment")
            out["report_python_matches"] = type(env) is dict and type(env.get("python_full_version")) is str \
                and env["python_full_version"] == PINNED_PYTHON
            if not out["report_python_matches"]:
                problems.append({"category": "dependency-report-environment-mismatch"})
            items = data.get("install")
            if type(items) is not list or not items:
                raise Malformed("dependency-install-report-malformed")
        except Malformed as m:
            problems.append({"category": m.args[0]})
            items = []
        except ValueError:
            problems.append({"category": "dependency-install-report-malformed"})
            items = []
        for item in items:
            meta = item.get("metadata") if isinstance(item, dict) else None
            name = _norm(meta.get("name")) if isinstance(meta, dict) and isinstance(meta.get("name"), str) else None
            version = _version_or_none(meta.get("version")) if isinstance(meta, dict) else None
            if not name or not _NAME.fullmatch(name) or version is None:
                problems.append({"category": "dependency-install-entry-malformed"})
                continue
            if name in installed:
                out["duplicate_install_entries"] += 1             # never overwritten: the gate fails instead
                continue
            if name not in approved:
                out["unapproved_package_count"] += 1
                problems.append({"category": "dependency-unapproved-package"})
                continue
            if item.get("is_direct") is not False:
                out["direct_install_count"] += 1
                problems.append({"category": "dependency-direct-install"})
            info = item.get("download_info") if isinstance(item.get("download_info"), dict) else {}
            url = info.get("url") if isinstance(info.get("url"), str) else ""
            m = re.match(r"^https://([A-Za-z0-9.\-]{1,100})/", url)
            source_ok = bool(m and m.group(1) in APPROVED_SOURCE_HOSTS and "@" not in url.split("/")[2])
            out["approved_source_count" if source_ok else "unapproved_source_count"] += 1
            if not source_ok:
                problems.append({"category": "dependency-unapproved-source"})
            archive = info.get("archive_info") if isinstance(info.get("archive_info"), dict) else {}
            hashes = archive.get("hashes")
            sha = hashes.get("sha256") if isinstance(hashes, dict) else None
            if isinstance(sha, str) and _HEX64.fullmatch(sha):
                out["hash_count"] += 1
                if "hash" in archive and archive.get("hash") != f"sha256={sha}":
                    out["hash_inconsistent_count"] += 1
                    problems.append({"category": "dependency-hash-inconsistent"})
            else:
                problems.append({"category": "dependency-hash-missing"})
            installed[name] = version
        if out["duplicate_install_entries"]:
            problems.append({"category": "dependency-install-duplicate", "count": out["duplicate_install_entries"]})
        out["installed"] = [{"name": n, "version": installed[n]} for n in sorted(installed)]
    freeze = raw / "pip-freeze.txt"
    frozen = {}
    if not freeze.exists():
        problems.append({"category": "dependency-freeze-missing"})
    else:
        try:
            text = _read_text(freeze, "dependency-freeze-undecodable")
        except Malformed as m:
            problems.append({"category": m.args[0]})
            text = None
        if text is not None:
            out["freeze_present"], out["freeze_sha256"] = True, _sha(text)
            # Lines exactly as pip writes them (LF-separated, no surrounding space, no CR): nothing is normalized.
            for line in text.split("\n")[:-1] if text.endswith("\n") else text.split("\n"):
                m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._\-]{0,99})==([^\s]{1,40})", line)
                if m and _VERSION.fullmatch(m.group(2)):
                    key = _norm(m.group(1))
                    if key in frozen:
                        out["duplicate_freeze_entries"] += 1     # never overwritten: the gate fails instead
                    else:
                        frozen[key] = m.group(2)
                else:
                    out["freeze_malformed_lines"] += 1
            out["freeze_entries"] = len(frozen)
            if out["freeze_malformed_lines"]:
                problems.append({"category": "dependency-freeze-malformed", "count": out["freeze_malformed_lines"]})
            if out["duplicate_freeze_entries"]:
                problems.append({"category": "dependency-freeze-duplicate", "count": out["duplicate_freeze_entries"]})
            if not frozen:
                problems.append({"category": "dependency-freeze-empty"})
    check = raw / "pip-check.txt"
    if not check.exists():
        problems.append({"category": "dependency-check-missing"})
    else:
        try:
            out["pip_check_passed"] = re.fullmatch(r"No broken requirements found\.\n?", _read_text(
                check, "dependency-check-undecodable")) is not None
        except Malformed as m:
            problems.append({"category": m.args[0]})
        if not out["pip_check_passed"]:
            problems.append({"category": "dependency-check-failed"})
    for key, file in (("install_exit", "pip-install-exit.txt"), ("check_exit", "pip-check-exit.txt"),
                      ("freeze_exit", "pip-freeze-exit.txt")):
        out[key] = _exit_status(raw / file)
        if out[key] != 0:
            problems.append({"category": f"dependency-{key.replace('_', '-')}-nonzero-or-missing"})
    out["pinned_versions_agree"] = all(frozen.get(n) == v for n, v in PINNED_DISTRIBUTIONS.items())
    if not out["pinned_versions_agree"]:
        problems.append({"category": "dependency-pinned-version-mismatch"})
    out["report_freeze_agree"] = bool(installed) and all(frozen.get(n) == v for n, v in installed.items())
    if installed and not out["report_freeze_agree"]:
        problems.append({"category": "dependency-report-freeze-mismatch"})
    out["pip_versions_agree"] = out["pip_version"] is not None and \
        out["pip_version"] == frozen.get("pip") == provenance_pip
    if not out["pip_versions_agree"]:
        problems.append({"category": "dependency-pip-version-inconsistent"})
    out["requirement_mismatch_count"] = sum(1 for n, v in roots.items() if frozen.get(n) != v
                                            or (n in installed and installed[n] != v))
    if not roots or out["requirement_mismatch_count"]:
        problems.append({"category": "dependency-requirement-mismatch", "count": out["requirement_mismatch_count"]})
    return out


# --- the gate ---------------------------------------------------------------------------------------------------------
def evaluate(expected_file: Path, raw: Path, candidate: Path):
    tests, worlds = _expected(expected_file)
    problems, results = [], {}
    prov = raw / "provenance.json"
    # The published provenance always has the same fields: the projection of the record, or of nothing (every field
    # null/false) when the record is missing or malformed, with `present` and `valid` saying which.
    if not prov.exists():
        problems.append({"category": "provenance-missing"})
        results["provenance"] = {**_validated_provenance({}), "present": False, "valid": False}
    else:
        try:
            p = _strict_json(_read_text(prov, "provenance-malformed"), "provenance-malformed")
            if type(p) is not dict:
                raise ValueError
            results["provenance"] = {**_validated_provenance(p), "present": True, "valid": True}
            # The recorded verdict is necessary but never sufficient: every required raw field is validated for its
            # exact type and format, and every projected field again here.
            for field in dict.fromkeys(_provenance_raw_problems(p) +
                                       _provenance_field_problems(results["provenance"])):
                problems.append({"category": "provenance-field-invalid", "field": field})
            if not results["provenance"]["passed"] or p.get("problems") != []:
                problems.append({"category": "provenance-failed"})
        except (ValueError, Malformed):
            problems.append({"category": "provenance-malformed"})
            results["provenance"] = {**_validated_provenance({}), "present": True, "valid": False}
    results["dependencies"] = _dependencies(raw, problems, results["provenance"]["pip"])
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
        # The distinct identities must equal the inventory; a fully passing report must also declare exactly that
        # count. An unsuccessful report's declared total follows pytest's accounting (checked as `consistent`).
        if j["cases_counted"]["tests"] != len(wanted) or (
                not j["unsuccessful_elements"] and suite["tests"] != len(wanted)):
            problems.append({"category": "suite-total-mismatch", "report": report})
        if not j["consistent"]:
            problems.append({"category": "report-suite-count-mismatch", "report": report})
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
            try:
                world_lines = _read_text(attempts_file, "worlds-malformed").splitlines()
            except Malformed:
                world_lines, malformed = [], 1
            for line in world_lines:
                if not line.strip():
                    continue
                try:
                    r = _strict_json(line, "worlds-malformed")
                    if not (type(r) is dict and type(r.get("test")) is str
                            and type(r.get("attempts")) is int):
                        raise Malformed("worlds")
                    records.append((r["test"], _count(r["attempts"])))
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
            governed_space_cases = (results["junit"].get("spaces-governed.xml") or {}).get("cases", {})
            for ident in sorted(worlds):
                if ident not in governed_space_cases:
                    problems.append({"category": "worlds-not-in-report", "test_id": ident})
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
            record = _strict_json(_read_text(path, "cluster-report-malformed"), "cluster-report-malformed")
            if type(record) is not dict:
                raise Malformed("record")
            port = record["port"]
            if type(port) is not int or not 0 < port < 65536:
                raise Malformed("port")
            directory = record["dir"]
            if type(directory) is not str:
                raise Malformed("dir")
        except (ValueError, KeyError, TypeError, Malformed):
            problems.append({"category": "cluster-report-malformed", "cluster": name})
            continue
        server_minor = _server_minor(record.get("server_version"))
        published = {"port": port, "dir_sha256": _sha(directory),
                     "dir_is_disposable": bool(re.fullmatch(r"/tmp/kalillac-e0x-s2-[A-Za-z0-9_]{1,32}", directory)),
                     "loopback_only": record.get("listen_addresses") == "127.0.0.1",
                     "removed": record.get("removed") is True,
                     "server_version": server_minor,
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
        runtime_minor = (results["provenance"] or {}).get("server_version")
        if published["server_version"] is not None and published["server_version"] != runtime_minor:
            problems.append({"category": "cluster-postgresql-version-mismatch", "cluster": name})
        endpoints.append((port, directory))
    if len({e[0] for e in endpoints}) != len(endpoints) or len({e[1] for e in endpoints}) != len(endpoints):
        problems.append({"category": "clusters-not-distinct"})
    results["server_logs"] = {name: _server_log_summary(raw / rel) for name, rel in SERVER_LOGS.items()}
    for name, summary_ in results["server_logs"].items():
        if not summary_.get("present"):
            problems.append({"category": "server-log-missing", "cluster": name})
        elif not summary_.get("decodable"):
            problems.append({"category": "server-log-undecodable", "cluster": name})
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
    "dependency-pinned-version-mismatch", "dependency-report-freeze-mismatch",
    # S2 admission and evidence correction
    "provenance-field-invalid", "report-suite-attribute-missing", "server-log-missing", "server-log-undecodable",
    "dependency-install-report-undecodable", "dependency-install-report-schema-unsupported",
    "dependency-pip-version-missing", "dependency-report-environment-mismatch", "dependency-install-duplicate",
    "dependency-direct-install", "dependency-hash-inconsistent", "dependency-freeze-undecodable",
    "dependency-freeze-duplicate", "dependency-check-undecodable", "dependency-freeze-exit-nonzero-or-missing",
    "dependency-pip-version-inconsistent", "dependency-requirement-mismatch", "dependency-requirement-conflict",
    # S2 evidence validation closure
    "dependency-requirement-missing", "dependency-requirement-undecodable",
    # S2 evidence consistency closure
    "report-undecodable", "report-encoding-unsupported", "report-structure-unsupported", "report-testcase-misplaced",
    "report-testcase-malformed", "report-suite-count-mismatch", "worlds-not-in-report",
    "cluster-postgresql-version-mismatch",
    # S2 JUnit validation closure
    "report-invalid-characters", "report-outcome-misplaced", "report-attribute-unsupported"})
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
    "available", "problems", "category", "report", "test_id", "count", "cluster",
    # S2 admission and evidence correction
    "install_report_version", "pip_version", "report_python_matches", "duplicate_install_entries",
    "direct_install_count", "hash_inconsistent_count", "duplicate_freeze_entries", "freeze_exit",
    "pip_versions_agree", "requirement_roots", "requirement_mismatch_count", "requirements_sha256", "checkout",
    "field", "decodable",
    # S2 evidence validation closure: raw provenance field names (problem fields only, never raw values)
    "pq_module", "ambient_pg_variable_names", "runner", "github", "setup_python",
    # S2 evidence consistency closure
    "consistent",
    # S2 JUnit validation closure
    "unsuccessful_elements"})
STATUSES = frozenset({"passed", "failed", "error", "skipped", "duplicate"})
IMPLEMENTATIONS = frozenset({"binary", "c", "python"})
_TYPED = (re.compile(r"^[0-9a-f]{40}$"), re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[0-9]{1,20}$"), _VERSION,
          re.compile(r"^3\.[0-9]{1,2}\.[0-9]{1,2}$"), re.compile(r"^16\.[0-9]{1,3}$"), _IMAGE_OS, _IMAGE_VERSION)


def _allowed_string(value, known):
    return (value in known or value in CATEGORIES or value in STATUSES or value in IMPLEMENTATIONS
            or value in FIELDS
            or value in RULES or value in KEYWORDS or value in LIBPQ_CONNECTION_VARIABLES or _approved_action(value)
            or any(p.fullmatch(value) for p in _TYPED))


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
                                            or k in PINNED_DISTRIBUTIONS or k in REQUIREMENT_FILES)):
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
        "server-log-summary.json": results["server_logs"],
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

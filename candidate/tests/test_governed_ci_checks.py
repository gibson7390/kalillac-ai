"""Phase 4C.3B S2 mechanism closure: the CI gate and the structured publication boundary
(.github/scripts/encryption_s2_ci.py), with no database.

Every test plants a FRESH synthetic token (random, generated per test, in no pattern or exclusion list anywhere) into
every raw input field the hosted job can see: JUnit failure messages, failure types, captured output and suite
attributes; malformed XML; server-log application labels, statements and passwords; observations; cluster-record
fields; provenance fields; pip report entries, sources and freeze lines; world records; and a boundary registration
identifier. The token must not appear on stdout, on stderr or in any published file, on success, on failure, on
malformed input, on an invalid publication and on an interrupted publication. Publication is all-or-nothing, and only
a complete, validated publication signals `published=true`.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github" / "scripts" / "encryption_s2_ci.py"


def _load():
    spec = importlib.util.spec_from_file_location("encryption_s2_ci", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = _load()

REPORT_CASES = {
    "static.xml": [("tests.test_a", "test_one"), ("tests.test_a", "test_two[x]")],
    "governed.xml": [("tests.test_g", "test_g1")],
    "spaces-ungoverned.xml": [("tests.test_s", "test_s1")],
    # As in the real inventory, every governed world is a case of the governed Space report.
    "spaces-governed.xml": [("tests.test_s", "test_s1"), ("tests.test_w", "test_governed"),
                            ("tests.test_w", "test_auth_only")],
}
EXPECTED = "".join(f"{r} {c.replace('.', '/')}.py::{n}\n" for r, cases in REPORT_CASES.items() for c, n in cases) + \
    "world positive tests/test_w.py::test_governed\nworld zero tests/test_w.py::test_auth_only\n"
BOUNDARY_OK = {"runtime_files": 168, "findings": 6, "violations": 0, "allowlist_exact": True,
               "violations_by_rule": {r: 0 for r in ci.RULES}, "_raw": []}
FIXTURE_SHA = "0123456789abcdef0123456789abcdef01234567"     # a synthetic commit identity
FIXTURE_PIP = "25.0.1"
WORKFLOW_ACTIONS = ["actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
                    "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
                    "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"]


def _provenance(tok, **edit):
    """A complete, consistent raw provenance record (the shape `provenance` writes). Fresh values go only into
    fields that are never published (paths, platform strings, unknown keys)."""
    record = {
        "python": "3.12.15", "pip": f"pip {FIXTURE_PIP} from /{tok}/site-packages/pip (python 3.12)",
        "runner": {"ImageOS": "ubuntu24", "ImageVersion": "20261123.1"},
        "github": {"GITHUB_SHA": FIXTURE_SHA, "GITHUB_RUN_ID": "1234567890", "GITHUB_RUN_ATTEMPT": "1"},
        "git_head": FIXTURE_SHA, "ambient_pg_variable_names": [],
        "setup_python": {"python_version": "3.12.15"}, "actions": list(WORKFLOW_ACTIONS),
        "distributions": {"psycopg": "3.3.6", "psycopg-binary": "3.3.6", "sqlalchemy": "2.0.54"},
        "psycopg_impl": "binary", "pq_module": "psycopg_binary.pq", "libpq": 180006, "pins_ok": True,
        "server_version": "postgres (PostgreSQL) 16.2", "requirements_sha256": ci._requirement_digests(),
        "os_release": tok, "platform": tok, tok: tok, "passed": True, "problems": []}
    for key, value in edit.items():
        if value is _DROP:
            record.pop(key, None)
        else:
            record[key] = value
    return record


_DROP = object()


def _tainted_provenance(tok):
    """The earlier fixture: a recorded `passed` verdict with fresh values in every runner field."""
    return {
        "passed": True, "python": "3.12.15", "pip": f"pip 25.0.1 from /{tok} (python 3.12)",
        "distributions": {"psycopg": "3.3.6", "psycopg-binary": "3.3.6", "sqlalchemy": "2.0.54"},
        "psycopg_impl": "binary", "pq_module": "psycopg_binary.pq", "libpq": 180006, "pins_ok": True,
        "server_version": "postgres (PostgreSQL) 16.2", "os_release": tok, "platform": tok,
        "actions": ["actions/checkout@11d5960a326750d5838078e36cf38b85af677262", f"{tok}/x@{'a' * 40}"],
        "ambient_pg_variable_names": [f"PG{tok.upper()}"], "runner": {"ImageOS": tok, "ImageVersion": tok},
        "github": {"GITHUB_SHA": tok, "GITHUB_RUN_ID": "123"}, "setup_python": {"python_version": tok}}


def _complete_freeze(text):
    """The given freeze lines plus every reviewed requirement pin and pip itself that the text does not name."""
    named = {ci._norm(line.split("==")[0]) for line in text.splitlines() if "==" in line}
    extra = [f"{n}=={v}" for n, v in sorted(ci._requirement_roots().items()) if n not in named]
    if "pip" not in named:
        extra.append(f"pip=={FIXTURE_PIP}")
    return text + "".join(line + "\n" for line in extra)


def fresh():
    """A token never seen before: no blacklist, pattern or exclusion list contains it."""
    return "Fq" + uuid.uuid4().hex[:20] + "Zx"


def _junit(path, cases, tok, fail=(), skip=(), suite_override=None):
    body = []
    for cls, name in cases:
        inner = ""
        if (cls, name) in fail:
            inner = (f'<failure type="{tok}Error" message="{tok}Error: SELECT \'{tok}\' FROM t">'
                     f'Traceback {tok} locals secret=\'{tok}\'</failure>')
        elif (cls, name) in skip:
            inner = f'<skipped message="{tok}"/>'
        body.append(f'<testcase classname="{cls}" name="{name}">{inner}<system-out>{tok}</system-out></testcase>')
    attrs = {"tests": len(cases), "failures": len(fail), "errors": 0, "skipped": len(skip)}
    attrs.update(suite_override or {})
    a = " ".join(f'{k}="{v}"' for k, v in attrs.items())
    path.write_text(f'<testsuites><testsuite name="{tok}" {a}>{"".join(body)}</testsuite></testsuites>')


def _pip_report(tok, entries=None, host="files.pythonhosted.org"):
    entries = entries or [("psycopg", "3.3.6"), ("psycopg-binary", "3.3.6"), ("SQLAlchemy", "2.0.54"),
                          ("pytest", "8.4.2")]
    return {"version": "1", "pip_version": FIXTURE_PIP,
            "environment": {"note": tok, "python_full_version": "3.12.15", "platform_release": tok},
            "install": [{"download_info": {"url": f"https://{host}/packages/{tok}/{n}-{v}-py3-none-any.whl",
                                           "archive_info": {"hashes": {"sha256": uuid.uuid4().hex * 2}}},
                         "is_direct": False, "requested": True, "requested_extras": [tok],
                         "metadata": {"name": n, "version": v, "summary": tok}} for n, v in entries]}


def _tree(tmp_path, tok, *, fail=(), skip=(), suite_override=None, drop_cluster=None, cluster_edit=None,
          worlds=None, provenance="passed", drop_report=None, cases=None, pip=None, freeze=None, pip_check=None,
          exits=(0, 0, 0), drop=(), freeze_exact=False):
    raw = tmp_path / "raw"
    for name in ci.CLUSTERS:
        (raw / name).mkdir(parents=True)
    for report, report_cases in (cases or REPORT_CASES).items():
        if report != drop_report:
            _junit(raw / report, report_cases, tok, fail=fail, skip=skip,
                   suite_override=(suite_override or {}).get(report))
    for i, name in enumerate(ci.CLUSTERS):
        record = {"dir": f"/tmp/kalillac-e0x-s2-{name.replace('-', '_')}", "port": 40001 + i,
                  "listen_addresses": "127.0.0.1", "socket_dir": f"/tmp/{tok}", "pg_hba": [tok],
                  "server_version": "postgres (PostgreSQL) 16.2", "removed": True, "note": tok}
        record.update((cluster_edit or {}).get(name, {}))
        if name != drop_cluster:
            (raw / name / "cluster-config.json").write_text(json.dumps(record))
        (raw / name / "server.log").write_text(
            f"2026-11-29 10:00:00 [42] app={tok} xid=0 LOG:  statement: CREATE ROLE r PASSWORD '{tok}'\n"
            f"2026-11-29 10:00:01 [42] app={tok} xid=0 LOG:  execute <unnamed>: INSERT INTO t VALUES ($1)\n"
            f"2026-11-29 10:00:01 [42] app={tok} xid=0 DETAIL:  parameters: $1 = '{tok}'\n"
            f"2026-11-29 10:00:02 [42] app={tok} xid=0 LOG:  statement: {tok} something\n"
            "2026-11-29 10:00:03 [42] app=g xid=0 LOG:  connection authorized: user=app database=nd5\n"
            "2026-11-29 10:00:04 [42] app=g xid=0 LOG:  statement: COMMIT\n")
    lines = worlds if worlds is not None else [{"test": "tests/test_w.py::test_governed", "attempts": 5},
                                               {"test": "tests/test_w.py::test_auth_only", "attempts": 0}]
    (raw / "spaces-governed" / "governed-world-attempts.jsonl").write_text(
        "".join((json.dumps(r) if isinstance(r, dict) else r) + "\n" for r in lines))
    (raw / "governed" / "observations").mkdir()
    (raw / "governed" / "observations" / "x.json").write_text(json.dumps({"sql": f"SELECT '{tok}'"}))
    if provenance is not None:
        record = (_provenance(tok) if provenance == "passed" else
                  _provenance(tok, passed=False, problems=["pins_ok"]) if provenance == "failed" else
                  _tainted_provenance(tok) if provenance == "tainted" else provenance)
        (raw / "provenance.json").write_text(record if isinstance(record, str) else json.dumps(record))
    if "pip-install-report.json" not in drop:
        (raw / "pip-install-report.json").write_text(
            pip if isinstance(pip, str) else json.dumps(pip if pip is not None else _pip_report(tok)))
    if "pip-freeze.txt" not in drop:
        text = freeze if freeze is not None else "psycopg==3.3.6\npsycopg-binary==3.3.6\nSQLAlchemy==2.0.54\n" \
                                                 "pytest==8.4.2\n"
        # exact bytes, as pip writes them on the runner (LF; a lone surrogate stands for an invalid UTF-8 byte)
        (raw / "pip-freeze.txt").write_bytes((text if freeze_exact else _complete_freeze(text)).encode(
            "utf-8", "surrogateescape"))
    if "pip-check.txt" not in drop:
        (raw / "pip-check.txt").write_bytes((pip_check if pip_check is not None else
                                             "No broken requirements found.\n").encode("utf-8", "surrogateescape"))
    for name, status in zip(("pip-install-exit.txt", "pip-check-exit.txt", "pip-freeze-exit.txt"), exits):
        if name not in drop:
            # exact bytes, as `echo "$rc" > file` writes them on the runner (no platform newline translation)
            (raw / name).write_bytes((status if isinstance(status, str) else f"{status}\n").encode())
    expected = tmp_path / "expected.txt"
    expected.write_text(EXPECTED)
    return expected, raw


@pytest.fixture()
def no_boundary_scan(monkeypatch):
    monkeypatch.setattr(ci, "_boundary_result", lambda candidate: json.loads(json.dumps(BOUNDARY_OK)))


def _everything(out, captured):
    texts = [captured.out, captured.err]
    if out.exists():
        texts += [p.read_text() for p in out.iterdir()]
    return "\n".join(texts)


def _publish(tmp_path, expected, raw, capsys):
    out, gh = tmp_path / "out", tmp_path / "github-output"
    rc = ci.main(["publish", "--expected", str(expected), "--raw", str(raw), "--out", str(out),
                  "--candidate", str(tmp_path / "unused"), "--github-output", str(gh)])
    return rc, out, gh, capsys.readouterr()


def test_success_publishes_only_structured_fields_and_no_fresh_value(tmp_path, capsys, no_boundary_scan):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 0, cap.out
    assert sorted(p.name for p in out.iterdir()) == sorted(ci.PUBLISHABLE)
    assert tok not in _everything(out, cap) and tok.lower() not in _everything(out, cap).lower()
    assert gh.read_text() == "published=true\n"
    deps = json.loads((out / "dependencies.json").read_text())
    assert deps["installed"] == [{"name": "psycopg", "version": "3.3.6"}, {"name": "psycopg-binary", "version": "3.3.6"},
                                 {"name": "pytest", "version": "8.4.2"}, {"name": "sqlalchemy", "version": "2.0.54"}]
    assert deps["approved_source_count"] == 4 and deps["hash_count"] == 4 and deps["report_freeze_agree"]
    logs = json.loads((out / "server-log-summary.json").read_text())["governed"]
    assert logs["statement_keywords"]["CREATE"] == 1 and logs["other_statements"] == 1   # counts, no labels
    assert json.loads((out / "check.json").read_text()) == {"passed": True, "problems": []}


def test_failure_keeps_safe_diagnostics_and_no_fresh_value(tmp_path, capsys, no_boundary_scan):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok, fail=(("tests.test_g", "test_g1"),))
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 1 and gh.read_text() == "published=true\n"           # a failed check still publishes safely
    assert tok not in _everything(out, cap)
    problems = json.loads((out / "check.json").read_text())["problems"]
    assert {"category": "case-failed", "report": "governed.xml", "test_id": "tests/test_g.py::test_g1"} in problems
    assert json.loads((out / "junit-summary.json").read_text())["governed.xml"]["cases"] == {
        "tests/test_g.py::test_g1": "failed"}


def test_the_step_summary_never_echoes_a_message_or_type(tmp_path, capsys):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok, fail=(("tests.test_g", "test_g1"),))
    assert ci.main(["summary", "--junit", str(raw / "governed.xml"), "--expected", str(expected)]) == 1
    cap = capsys.readouterr()
    assert "failed: tests/test_g.py::test_g1" in cap.out and tok not in cap.out + cap.err


@pytest.mark.parametrize("variant", ["suite-attribute", "unparsable-xml", "unknown-identity"])
def test_malformed_reports_produce_fixed_categories_on_stdout_and_nothing_on_stderr(tmp_path, variant):
    """Through the real command line, so stderr and the interpreter's own error paths are covered."""
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    if variant == "suite-attribute":
        _junit(raw / "governed.xml", REPORT_CASES["governed.xml"], tok, suite_override={"tests": f"1{tok}"})
        category = "report-suite-attribute-malformed"
    elif variant == "unparsable-xml":
        (raw / "governed.xml").write_text(f"<testsuites><testsuite name='{tok}'><{tok}")
        category = "report-unparsable"
    else:
        _junit(raw / "governed.xml", REPORT_CASES["governed.xml"] + [("tests.test_g", f"test_{tok}")], tok)
        category = "unexpected identity: sha256"
    run = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "summary", "--junit", str(raw / "governed.xml"),
                          "--expected", str(expected)], capture_output=True, text=True)
    assert run.returncode == 1 and category in run.stdout
    assert tok not in run.stdout + run.stderr and run.stderr == ""
    out = tmp_path / "out"
    pub = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "check", "--expected", str(expected), "--raw",
                          str(raw), "--candidate", str(REPO / "candidate")], capture_output=True, text=True)
    assert pub.returncode == 1 and tok not in pub.stdout + pub.stderr and pub.stderr == ""
    assert not out.exists()


def test_fresh_values_in_worlds_clusters_and_provenance_never_cross(tmp_path, capsys, no_boundary_scan):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok, worlds=[
        {"test": "tests/test_w.py::test_governed", "attempts": 5}, {"test": "tests/test_w.py::test_auth_only",
                                                                     "attempts": 0},
        {"test": f"tests/test_w.py::test_{tok}", "attempts": 1}, f'{{"test": "{tok}", "attempts": "x{tok}"}}'],
        cluster_edit={"governed": {"dir": f"/tmp/{tok}", "server_version": tok}}, provenance="tainted")
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 1 and tok not in _everything(out, cap)
    categories = {p["category"] for p in json.loads((out / "check.json").read_text())["problems"]}
    assert {"worlds-unexpected", "worlds-malformed", "cluster-directory-not-disposable",
            "cluster-not-postgresql-16"} <= categories
    prov = json.loads((out / "provenance.json").read_text())
    assert prov["image_os"] is None and prov["github_sha"] is None and prov["setup_python_version"] is None
    assert prov["actions"] == ["actions/checkout@11d5960a326750d5838078e36cf38b85af677262"]
    assert prov["actions_all_immutable"] is False and prov["other_pg_variables_count"] == 1


@pytest.mark.parametrize("entries", [2, 5])
def test_realistic_multi_entry_dependency_reports_are_read_and_verified(tmp_path, capsys, no_boundary_scan, entries):
    tok = fresh()
    pairs = [("psycopg", "3.3.6"), ("psycopg-binary", "3.3.6"), ("SQLAlchemy", "2.0.54"), ("pytest", "8.4.2"),
             ("PyYAML", "6.0.3")][:entries] if entries == 5 else [("psycopg", "3.3.6"), ("SQLAlchemy", "2.0.54")]
    freeze = "".join(f"{n}=={v}\n" for n, v in pairs) + ("psycopg-binary==3.3.6\n" if entries == 2 else "")
    expected, raw = _tree(tmp_path, tok, pip=_pip_report(tok, pairs), freeze=freeze)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    deps = json.loads((out / "dependencies.json").read_text())
    assert [i["name"] for i in deps["installed"]] == sorted(ci._norm(n) for n, _ in pairs)
    assert deps["install_report_present"] and deps["report_freeze_agree"] and deps["pinned_versions_agree"]
    assert rc == 0 and tok not in _everything(out, cap)


DEPENDENCY_CONTROLS = {
    "report-missing": ({"drop": ("pip-install-report.json",)}, "dependency-install-report-missing"),
    "report-malformed": ({"pip": "{not json FRESH"}, "dependency-install-report-malformed"),
    "report-empty": ({"pip": {"version": "1", "install": []}}, "dependency-install-report-malformed"),
    "unapproved-package": ({"pip_entries": [("psycopg", "3.3.6"), ("FRESH-pkg", "1.0")]},
                           "dependency-unapproved-package"),
    "unapproved-source": ({"pip_host": "mirror.invalid"}, "dependency-unapproved-source"),
    "freeze-missing": ({"drop": ("pip-freeze.txt",)}, "dependency-freeze-missing"),
    "freeze-malformed": ({"freeze": "psycopg==3.3.6\nFRESH garbage line\n"}, "dependency-freeze-malformed"),
    "check-missing": ({"drop": ("pip-check.txt",)}, "dependency-check-missing"),
    "check-failed": ({"pip_check": "FRESH has requirement x, but you have y\n"}, "dependency-check-failed"),
    "install-exit": ({"exits": (1, 0, 0)}, "dependency-install-exit-nonzero-or-missing"),
    "check-exit": ({"exits": (0, 1, 0)}, "dependency-check-exit-nonzero-or-missing"),
    "pinned-mismatch": ({"freeze": "psycopg==3.3.5\npsycopg-binary==3.3.6\nSQLAlchemy==2.0.54\npytest==8.4.2\n"},
                        "dependency-pinned-version-mismatch"),
    "report-freeze-mismatch": ({"freeze": "psycopg==3.3.6\npsycopg-binary==3.3.6\nSQLAlchemy==2.0.54\n"
                                          "pytest==8.4.1\n"}, "dependency-report-freeze-mismatch"),
}


@pytest.mark.parametrize("name", sorted(DEPENDENCY_CONTROLS))
def test_negative_control_dependency_evidence_is_mandatory(tmp_path, capsys, no_boundary_scan, name):
    tok = fresh()
    mods, category = DEPENDENCY_CONTROLS[name]
    mods = json.loads(json.dumps(mods).replace("FRESH", tok))
    if "pip_entries" in mods:
        mods["pip"] = _pip_report(tok, [tuple(e) for e in mods.pop("pip_entries")])
    if "pip_host" in mods:
        mods["pip"] = _pip_report(tok, host=mods.pop("pip_host"))
    if "exits" in mods:
        mods["exits"] = tuple(mods["exits"])
    if "drop" in mods:
        mods["drop"] = tuple(mods["drop"])
    expected, raw = _tree(tmp_path, tok, **mods)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 1 and tok not in _everything(out, cap)
    assert category in {p["category"] for p in json.loads((out / "check.json").read_text())["problems"]}


GATE_CONTROLS = {
    "missing-identity": ({"cases": {**REPORT_CASES, "static.xml": REPORT_CASES["static.xml"][:1]}}, "case-missing"),
    "unexpected-identity": ({"cases": {**REPORT_CASES, "governed.xml": REPORT_CASES["governed.xml"] +
                                       [("tests.test_g", "test_extra")]}}, "case-unexpected"),
    "duplicated-identity": ({"cases": {**REPORT_CASES, "governed.xml": REPORT_CASES["governed.xml"] * 2}},
                            "case-duplicate"),
    "skipped-case": ({"skip": (("tests.test_a", "test_one"),)}, "case-skipped"),
    "suite-level-error": ({"suite_override": {"governed.xml": {"errors": 1}}}, "suite-errors-nonzero"),
    "suite-level-skip": ({"suite_override": {"static.xml": {"skipped": 1}}}, "suite-skipped-nonzero"),
    "suite-level-failure": ({"suite_override": {"spaces-governed.xml": {"failures": 1}}}, "suite-failures-nonzero"),
    "suite-total-mismatch": ({"suite_override": {"spaces-ungoverned.xml": {"tests": 2}}}, "suite-total-mismatch"),
    "missing-report": ({"drop_report": "spaces-governed.xml"}, "report-missing"),
    "missing-governed-cluster-report": ({"drop_cluster": "governed"}, "cluster-report-missing"),
    "missing-plain-space-cluster-report": ({"drop_cluster": "spaces-ungoverned"}, "cluster-report-missing"),
    "missing-governed-space-cluster-report": ({"drop_cluster": "spaces-governed"}, "cluster-report-missing"),
    "teardown-not-verified": ({"cluster_edit": {"spaces-governed": {"removed": False}}},
                              "cluster-teardown-unverified"),
    "shared-port": ({"cluster_edit": {"spaces-governed": {"port": 40001}}}, "clusters-not-distinct"),
    "shared-data-directory": ({"cluster_edit": {"spaces-ungoverned": {"dir": "/tmp/kalillac-e0x-s2-governed"}}},
                              "clusters-not-distinct"),
    "non-loopback": ({"cluster_edit": {"governed": {"listen_addresses": "*"}}}, "cluster-not-loopback"),
    "password-in-record": ({"cluster_edit": {"governed": {"admin_password": "x"}}}, "cluster-password-field"),
    "provenance-missing": ({"provenance": None}, "provenance-missing"),
    "provenance-failed": ({"provenance": "failed"}, "provenance-failed"),
    "repeated-world": ({"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5}] * 2 +
                        [{"test": "tests/test_w.py::test_auth_only", "attempts": 0}]}, "worlds-repeated"),
    "missing-world": ({"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5}]},
                      "worlds-missing-world"),
    "ungoverned-world": ({"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 0},
                                     {"test": "tests/test_w.py::test_auth_only", "attempts": 0}]},
                         "worlds-without-governed-attempts"),
    "auth-only-world-with-work": ({"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5},
                                              {"test": "tests/test_w.py::test_auth_only", "attempts": 1}]},
                                  "worlds-auth-only-with-attempts"),
}


@pytest.mark.parametrize("name", sorted(GATE_CONTROLS))
def test_negative_control_each_incomplete_run_fails_with_its_category(tmp_path, capsys, no_boundary_scan, name):
    tok = fresh()
    mods, category = GATE_CONTROLS[name]
    expected, raw = _tree(tmp_path, tok, **mods)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 1 and tok not in _everything(out, cap)
    assert category in {p["category"] for p in json.loads((out / "check.json").read_text())["problems"]}


def test_an_invalid_publication_is_never_made_available(tmp_path, capsys, monkeypatch, no_boundary_scan):
    """If a constructed value fails validation (here: a server-log summary forced to carry a fresh label), nothing is
    moved into place, no upload is signalled, and only a fixed line is printed."""
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    monkeypatch.setattr(ci, "_server_log_summary", lambda path: {"present": True, tok: 1})
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 3 and not out.exists() and not gh.exists()
    assert tok not in cap.out + cap.err and "malformed input (publication-key)" in cap.out
    assert not list(tmp_path.glob(".s2-publish-*"))                  # the staging directory was removed


def test_an_interrupted_publication_leaves_nothing_to_upload(tmp_path, capsys, monkeypatch, no_boundary_scan):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    calls = {"n": 0}
    real = Path.write_text

    def interrupted(self, *a, **k):
        if self.parent.name.startswith(".s2-publish-"):
            calls["n"] += 1
            if calls["n"] == 4:
                raise KeyboardInterrupt()
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", interrupted)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 3 and not out.exists() and not gh.exists() and calls["n"] == 4
    assert "internal error" in cap.out and tok not in cap.out + cap.err
    assert not list(tmp_path.glob(".s2-publish-*"))


def test_a_stale_publication_is_replaced_never_merged(tmp_path, capsys, no_boundary_scan):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    out = tmp_path / "out"
    out.mkdir()
    (out / "stale.txt").write_text(tok)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 0 and sorted(p.name for p in out.iterdir()) == sorted(ci.PUBLISHABLE)


def test_the_boundary_step_and_publication_never_copy_a_registration_identifier(tmp_path, capsys):
    """The real checker on a copy of the real tree with one planted registration whose identifier is fresh."""
    tok = fresh()
    candidate = tmp_path / "candidate"
    shutil.copytree(REPO / "candidate", candidate, ignore=shutil.ignore_patterns(
        "tests", "__pycache__", "node_modules", "frontend", "*.ttf", "*.otf", "*.png", "*.jpg", "*.woff*"))
    (candidate / "kalillac_db" / "planted.py").write_text(
        f"from sqlalchemy import event\ndef f(e, h):\n    event.listen(e, '{tok}', h)\n", encoding="utf-8")
    raw = tmp_path / "raw-boundary"
    assert ci.main(["boundary", "--candidate", str(candidate), "--raw", str(raw)]) == 1
    cap = capsys.readouterr()
    assert tok not in cap.out + cap.err
    printed = json.loads(cap.out)
    assert printed["violations"] >= 2 and printed["violations_by_rule"]["listener"] >= 1
    assert printed["violations_by_rule"]["event-api"] >= 1
    assert tok in (raw / "boundary.txt").read_text()                   # the detail stays in raw scratch


def test_command_line_errors_print_a_fixed_line_without_a_traceback(tmp_path):
    tok = fresh()
    run = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "check", "--expected", str(tmp_path / tok),
                          "--raw", str(tmp_path / tok), "--candidate", str(tmp_path / tok)],
                         capture_output=True, text=True)
    assert run.returncode == 3 and run.stdout.strip() == "encryption_s2_ci check: internal error"
    assert run.stderr == "" and tok not in run.stdout
    bad = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "publish", f"--{tok}"], capture_output=True,
                         text=True)
    assert bad.returncode == 2 and tok not in bad.stdout + bad.stderr


# --- S2 admission and evidence correction: complete dependency and runtime evidence validation ---------------------
@pytest.fixture(autouse=True)
def _not_on_a_runner(monkeypatch):
    """The synthetic fixtures are not the runner's checkout: the runner-only checkout comparison is exercised
    explicitly below, with controlled values, and never by the ambient hosted environment of this test job."""
    for name in ("GITHUB_ACTIONS", "GITHUB_SHA"):
        monkeypatch.delenv(name, raising=False)


def _report_with(tok, entries, edit=None):
    report = _pip_report(tok, entries)
    (edit or (lambda r: None))(report)
    return report


def _drop_key(key):
    def edit(report):
        report.pop(key)
    return edit


def _set(key, value):
    def edit(report):
        report[key] = value
    return edit


def _entry(index, **fields):
    def edit(report):
        report["install"][index].update(fields)
    return edit


def _env(**fields):
    def edit(report):
        report["environment"].update(fields)
    return edit


BASE_ENTRIES = [("psycopg", "3.3.6"), ("psycopg-binary", "3.3.6"), ("SQLAlchemy", "2.0.54"), ("pytest", "8.4.2")]
EVIDENCE_CONTROLS = {
    # the six independently reproduced defects
    "report-contradictory-duplicate": (lambda tok: {"pip": _pip_report(tok, [("pytest", "7.0.0")] + BASE_ENTRIES)},
                                       "dependency-install-duplicate"),
    "freeze-contradictory-duplicate": (lambda tok: {"freeze": "PyTest==7.0.0\npsycopg==3.3.6\n"
                                                              "psycopg-binary==3.3.6\nSQLAlchemy==2.0.54\n"
                                                              "pytest==8.4.2\n"}, "dependency-freeze-duplicate"),
    "report-unsupported-schema": (lambda tok: {"pip": _report_with(tok, BASE_ENTRIES, _set("version", "unknown"))},
                                  "dependency-install-report-schema-unsupported"),
    "report-without-pip-version": (lambda tok: {"pip": _report_with(tok, BASE_ENTRIES, _drop_key("pip_version"))},
                                   "dependency-pip-version-missing"),
    "report-invalid-utf8": (lambda tok: {"pip": json.dumps(_pip_report(tok)).replace(tok, "\udcff", 1)},
                            "dependency-install-report-undecodable"),
    "freeze-failed-with-plausible-output": (lambda tok: {"exits": (0, 0, 1)},
                                            "dependency-freeze-exit-nonzero-or-missing"),
    # equivalent missing-field and contradictory-value conditions
    "report-same-name-different-spelling": (lambda tok: {"pip": _pip_report(tok, [("PyTest", "8.4.2")] +
                                                                            BASE_ENTRIES)},
                                            "dependency-install-duplicate"),
    "report-pip-version-malformed": (lambda tok: {"pip": _report_with(tok, BASE_ENTRIES,
                                                                      _set("pip_version", f"x{tok}"))},
                                     "dependency-pip-version-missing"),
    "report-environment-other-python": (lambda tok: {"pip": _report_with(tok, BASE_ENTRIES,
                                                                         _env(python_full_version="3.12.14"))},
                                        "dependency-report-environment-mismatch"),
    "report-environment-missing": (lambda tok: {"pip": _report_with(tok, BASE_ENTRIES, _drop_key("environment"))},
                                   "dependency-report-environment-mismatch"),
    "report-direct-url-install": (lambda tok: {"pip": _report_with(tok, BASE_ENTRIES, _entry(0, is_direct=True))},
                                  "dependency-direct-install"),
    "report-contradictory-hash-fields": (
        lambda tok: {"pip": _report_with(tok, BASE_ENTRIES, lambda r: r["install"][0]["download_info"][
            "archive_info"].update(hash="sha256=" + "0" * 64))}, "dependency-hash-inconsistent"),
    "freeze-invalid-utf8": (lambda tok: {"freeze": "psycopg==3.3.6\n\udcff\n"}, "dependency-freeze-undecodable"),
    "check-invalid-utf8": (lambda tok: {"pip_check": "No broken requirements found.\udcff\n"},
                           "dependency-check-undecodable"),
    "freeze-exit-missing": (lambda tok: {"drop": ("pip-freeze-exit.txt",)},
                            "dependency-freeze-exit-nonzero-or-missing"),
    "exit-status-not-an-integer": (lambda tok: {"exits": ("0 ok\n", 0, 0)},
                                   "dependency-install-exit-nonzero-or-missing"),
    "exit-status-two-lines": (lambda tok: {"exits": (0, "0\n1\n", 0)}, "dependency-check-exit-nonzero-or-missing"),
    "pip-version-differs-from-freeze": (lambda tok: {"freeze": _complete_freeze(
        "psycopg==3.3.6\npsycopg-binary==3.3.6\nSQLAlchemy==2.0.54\npytest==8.4.2\npip==25.0.2\n"),
        "freeze_exact": True}, "dependency-pip-version-inconsistent"),
    "freeze-without-pip": (lambda tok: {"freeze": "".join(
        line + "\n" for line in _complete_freeze("psycopg==3.3.6\npsycopg-binary==3.3.6\nSQLAlchemy==2.0.54\n"
                                                 "pytest==8.4.2\n").splitlines() if not line.startswith("pip==")),
        "freeze_exact": True}, "dependency-pip-version-inconsistent"),
    "freeze-differs-from-reviewed-requirements": (lambda tok: {"freeze": _complete_freeze(
        "psycopg==3.3.6\npsycopg-binary==3.3.6\nSQLAlchemy==2.0.54\npytest==8.4.2\n" + "".join(
            f"{n}==0.0.1\n" for n in sorted(set(ci._requirement_roots()) - {"psycopg", "sqlalchemy", "pytest"})[:1])),
        "freeze_exact": True}, "dependency-requirement-mismatch"),
    "provenance-only-a-verdict": (lambda tok: {"provenance": {"passed": True}}, "provenance-field-invalid"),
    "provenance-invalid-utf8": (lambda tok: {"provenance": json.dumps(_provenance(tok)).replace(tok, "\udcff", 1)},
                                "provenance-malformed"),
    "provenance-recorded-problems": (lambda tok: {"provenance": _provenance(tok, problems=["pins_ok"])},
                                     "provenance-failed"),
    "junit-suite-attribute-missing": (lambda tok: {"suite_override": {"governed.xml": {"failures": None}}},
                                      "report-suite-attribute-missing"),
    "world-attempts-not-an-integer": (lambda tok: {"worlds": [{"test": "tests/test_w.py::test_governed",
                                                               "attempts": "5"},
                                                              {"test": "tests/test_w.py::test_auth_only",
                                                               "attempts": 0}]}, "worlds-malformed"),
    "cluster-port-not-an-integer": (lambda tok: {"cluster_edit": {"governed": {"port": True}}},
                                    "cluster-report-malformed"),
}


def _write_text_surrogates(path_text):
    """Encode a test string to bytes with lone surrogates turned into an invalid UTF-8 byte (0xff)."""
    return path_text.encode("utf-8", "surrogateescape")


@pytest.mark.parametrize("name", sorted(EVIDENCE_CONTROLS))
def test_s2a_negative_control_inconsistent_or_incomplete_evidence_fails(tmp_path, capsys, no_boundary_scan,
                                                                        monkeypatch, name):
    tok = fresh()
    build, category = EVIDENCE_CONTROLS[name]
    mods = build(tok)
    real_write_text = Path.write_text

    def write_text(self, data, *a, **k):                 # lone surrogates become an invalid UTF-8 byte on disk
        if isinstance(data, str) and "\udcff" in data:
            return self.write_bytes(data.encode("utf-8", "surrogateescape"))
        return real_write_text(self, data, *a, **k)
    monkeypatch.setattr(Path, "write_text", write_text)
    if name == "junit-suite-attribute-missing":
        expected, raw = _tree(tmp_path, tok)
        text = (raw / "governed.xml").read_text().replace(' failures="None"', "")
        (raw / "governed.xml").write_text(text.replace(' failures="0"', ""))
    else:
        expected, raw = _tree(tmp_path, tok, **mods)
    monkeypatch.setattr(Path, "write_text", real_write_text)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 1 and gh.read_text() == "published=true\n"
    assert sorted(p.name for p in out.iterdir()) == sorted(ci.PUBLISHABLE)
    assert tok not in _everything(out, cap) and "�" not in _everything(out, cap)
    categories = {p["category"] for p in json.loads((out / "check.json").read_text())["problems"]}
    assert category in categories, (name, sorted(categories))


@pytest.mark.parametrize("field", ["python", "pip", "distributions", "psycopg_impl", "pq_module", "libpq", "pins_ok",
                                   "server_version", "actions", "ambient_pg_variable_names", "github", "git_head",
                                   "runner", "setup_python", "requirements_sha256"])
def test_s2a_negative_control_each_required_provenance_field_is_revalidated(tmp_path, capsys, no_boundary_scan,
                                                                            field):
    """The recorded verdict says passed; the field is missing. The gate still refuses, naming the field."""
    tok = fresh()
    expected, raw = _tree(tmp_path, tok, provenance=_provenance(tok, **{field: _DROP}))
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    assert rc == 1 and tok not in _everything(out, cap)
    invalid = {p.get("field") for p in json.loads((out / "check.json").read_text())["problems"]
               if p["category"] == "provenance-field-invalid"}
    assert invalid, field


@pytest.mark.parametrize("edit,field", [
    ({"git_head": "f" * 40}, "git_head"),                                        # checkout != triggering commit
    ({"setup_python": {"python_version": "3.12.14"}}, "setup_python_version"),
    ({"actions": WORKFLOW_ACTIONS[:2]}, "actions"),                              # an action record is missing
    ({"actions": WORKFLOW_ACTIONS + ["actions/checkout@" + "b" * 40]}, "actions"),
    ({"ambient_pg_variable_names": ["PGHOST"]}, "libpq_connection_variables_set"),
    ({"requirements_sha256": {f: "0" * 64 for f in ci.REQUIREMENT_FILES}}, "requirements_sha256"),
    ({"distributions": {"psycopg": "3.3.6", "psycopg-binary": "3.3.5", "sqlalchemy": "2.0.54"}}, "distributions"),
    ({"pins_ok": False}, "pins_ok"),
])
def test_s2a_negative_control_contradictory_provenance_values_fail(tmp_path, capsys, no_boundary_scan, edit, field):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok, provenance=_provenance(tok, **edit))
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    problems = json.loads((out / "check.json").read_text())["problems"]
    assert rc == 1 and {"category": "provenance-field-invalid", "field": field} in problems, problems


@pytest.mark.parametrize("runner_sha,head,ok", [(FIXTURE_SHA, FIXTURE_SHA, True), ("e" * 40, FIXTURE_SHA, False),
                                                (FIXTURE_SHA, None, False)])
def test_s2a_on_the_runner_the_gate_rereads_the_checkout_identity(tmp_path, capsys, no_boundary_scan, monkeypatch,
                                                                  runner_sha, head, ok):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", runner_sha)
    monkeypatch.setattr(ci, "_checkout_head", lambda: head)
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    problems = json.loads((out / "check.json").read_text())["problems"]
    assert ({"category": "provenance-field-invalid", "field": "checkout"} not in problems) is ok, problems
    assert (rc == 0) is ok


@pytest.mark.parametrize("variant", ["missing", "invalid-utf8"])
def test_s2a_negative_control_server_logs_are_required_and_strictly_decoded(tmp_path, capsys, no_boundary_scan,
                                                                            variant):
    tok = fresh()
    expected, raw = _tree(tmp_path, tok)
    log = raw / "spaces-governed" / "server.log"
    if variant == "missing":
        log.unlink()
    else:
        log.write_bytes(log.read_bytes().replace(tok.encode(), b"\xff", 1))
    rc, out, gh, cap = _publish(tmp_path, expected, raw, capsys)
    category = "server-log-missing" if variant == "missing" else "server-log-undecodable"
    problems = json.loads((out / "check.json").read_text())["problems"]
    assert rc == 1 and {"category": category, "cluster": "spaces-governed"} in problems
    assert tok not in _everything(out, cap)


def test_s2a_the_reviewed_requirement_pins_are_read_from_the_repository():
    roots = ci._requirement_roots()
    assert roots["psycopg"] == "3.3.6" and roots["sqlalchemy"] == "2.0.54" and len(roots) >= 3
    assert set(ci._requirement_digests()) == set(ci.REQUIREMENT_FILES) and all(ci._requirement_digests().values())


def test_s2a_the_workflow_records_and_enforces_the_freeze_exit_status():
    workflow = (REPO / ".github" / "workflows" / "encryption-s2-governed-verification.yml").read_text()
    assert 'freeze=$?; echo "$freeze" > "$RAW/pip-freeze-exit.txt"' in workflow
    assert '[ "$rc" -eq 0 ] && [ "$check" -eq 0 ] && [ "$freeze" -eq 0 ]' in workflow


# --- S2 evidence validation closure: the systematic evidence-schema campaign --------------------------------------
# One table per required evidence input. For every required field, every applicable case is generated: missing, null,
# each other JSON type (bool is never an int), invalid formats (including a trailing newline, which `$` would
# accept), contradictory values, and a contradictory DUPLICATE member placed before the valid one (a last-wins parser
# would silently keep the valid value). Each case runs the real gate and must produce its fixed category, and the
# result must still be publishable (schema-valid, no fresh value). The expectations are written independently of the
# script's own validators.
OTHER_TYPES = {
    str: [None, True, 0, 1.5, [], {}],
    int: [None, True, False, "180006", 1.5, [], {}],
    bool: [None, 0, 1, "true", [], {}],
    list: [None, "x", 0, True, {}],
    dict: [None, "x", 0, True, []],
}
_MISSING = object()


def _contradiction(value):
    if type(value) is bool:
        return not value
    if type(value) is int:
        return value + 1
    if type(value) is str:
        return value + "-contradiction"
    return [] if type(value) is list else {}


def _json_with_duplicate(obj, path):
    """`obj` as JSON text with the member at `path` duplicated: a contradictory value first, the valid one last."""
    def emit(o, cur):
        if type(o) is dict:
            parts = []
            for k, v in o.items():
                if cur + (k,) == path:
                    parts.append(f"{json.dumps(k)}: {json.dumps(_contradiction(v))}")
                parts.append(f"{json.dumps(k)}: {emit(v, cur + (k,))}")
            return "{" + ", ".join(parts) + "}"
        if type(o) is list:
            return "[" + ", ".join(emit(v, cur + (i,)) for i, v in enumerate(o)) + "]"
        return json.dumps(o)
    return emit(obj, ())


def _set_path(obj, path, value):
    *parents, last = path
    for key in parents:
        obj = obj[key]
    if value is _MISSING:
        del obj[last]
    else:
        obj[last] = value


def _json_file_case(rel, path, value=_MISSING, duplicate=False, line=None):
    """Mutate one member of a JSON evidence file (or of one line of a JSON-lines file) written by `_tree`."""
    def apply(raw, monkeypatch):
        target = raw / rel
        text = target.read_bytes().decode("utf-8")
        lines = text.split("\n") if line is not None else None
        obj = json.loads(lines[line] if line is not None else text)
        if duplicate:
            out = _json_with_duplicate(obj, path)
        else:
            _set_path(obj, path, value)
            out = json.dumps(obj)
        if line is not None:
            lines[line] = out
            out = "\n".join(lines)
        target.write_bytes(out.encode("utf-8"))
    return apply


def _bytes_case(rel, data):
    def apply(raw, monkeypatch):
        (raw / rel).write_bytes(data)
    return apply


def _field_cases(target, rel, field_path, expected_type, extra, expected, duplicate_expected, line=None,
                 optional_missing_ok=False):
    """missing, null, every other type, the extra invalid/contradictory values, and a contradictory duplicate."""
    name = "/".join(str(p) for p in field_path)
    if not optional_missing_ok:
        yield f"{target}:{name}:missing", _json_file_case(rel, field_path, _MISSING, line=line), expected
    for value in OTHER_TYPES[expected_type]:
        yield (f"{target}:{name}:type-{type(value).__name__}-{json.dumps(value)}",
               _json_file_case(rel, field_path, value, line=line), expected)
    for value, override in extra:
        yield (f"{target}:{name}:value-{json.dumps(value)[:40]}",
               _json_file_case(rel, field_path, value, line=line), override or expected)
    yield f"{target}:{name}:duplicate-member", _json_file_case(rel, field_path, duplicate=True, line=line), \
        duplicate_expected


def _prov(field):
    return {"category": "provenance-field-invalid", "field": field}


_DIGESTS = ci._requirement_digests()
PROVENANCE_TABLE = {
    # raw field: (type, [(invalid or contradictory value, expected problem when not the raw field itself)])
    "python": (str, [("3.12", None), ("3.12.15\n", None), ("3.11.9", None)]),
    "pip": (str, [("", None), ("pip", None), ("pip x.y from /p", None), ("25.0.1", None)]),
    "runner": (dict, [({"ImageOS": "ubuntu24"}, None), ({"ImageOS": "ubuntu24", "ImageVersion": 20261123}, None),
                      ({"ImageOS": "ubuntu24", "ImageVersion": "20261123.1", "x": "y"}, None),
                      ({"ImageOS": "Ubuntu-24", "ImageVersion": "20261123.1"}, _prov("image_os")),
                      ({"ImageOS": "ubuntu24", "ImageVersion": "20261123.1\n"}, _prov("image_version"))]),
    "github": (dict, [({"GITHUB_SHA": FIXTURE_SHA, "GITHUB_RUN_ID": "1"}, None),
                      ({"GITHUB_SHA": FIXTURE_SHA, "GITHUB_RUN_ID": 1, "GITHUB_RUN_ATTEMPT": "1"}, None),
                      ({"GITHUB_SHA": FIXTURE_SHA.upper(), "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1"},
                       _prov("github_sha")),
                      ({"GITHUB_SHA": FIXTURE_SHA, "GITHUB_RUN_ID": "1\n", "GITHUB_RUN_ATTEMPT": "1"},
                       _prov("run_id"))]),
    "git_head": (str, [("", None), (FIXTURE_SHA[:39], None), (FIXTURE_SHA + "\n", None),
                       ("f" * 40, _prov("git_head"))]),
    "ambient_pg_variable_names": (list, [([1], None), ([None], None), ([{"name": "PGHOST"}], None),
                                         (["HOME"], None), (["PGTZ", "PGTZ"], None), (["PG\n"], None),
                                         (["PGHOST"], _prov("libpq_connection_variables_set"))]),
    "setup_python": (dict, [({}, None), ({"python_version": 3.12}, None),
                            ({"python_version": "3.12.14"}, _prov("setup_python_version"))]),
    "actions": (list, [([1], None), ([], _prov("actions")), (WORKFLOW_ACTIONS[:2], _prov("actions")),
                       (WORKFLOW_ACTIONS + ["actions/checkout@v4"], _prov("actions_all_immutable"))]),
    "distributions": (dict, [({}, None), ({"psycopg": "3.3.6", "psycopg-binary": "3.3.6"}, None),
                             ({"psycopg": 3.36, "psycopg-binary": "3.3.6", "sqlalchemy": "2.0.54"}, None),
                             ({"psycopg": "3.3.6", "psycopg-binary": "3.3.5", "sqlalchemy": "2.0.54"},
                              _prov("distributions"))]),
    "psycopg_impl": (str, [("python", None), ("", None)]),
    "pq_module": (str, [("psycopg.pq", _prov("pq_module_is_binary"))]),
    "libpq": (int, [(0, None), (-1, None), (10 ** 7, None)]),
    "pins_ok": (bool, [(False, _prov("pins_ok"))]),
    "server_version": (str, [("postgres (PostgreSQL) 15.5", None), ("postgres (PostgreSQL) 16", None),
                             ("postgres (PostgreSQL) 16.2\n", None), ("PostgreSQL 16.2", None),
                             ("postgres (PostgreSQL) 16.2 (Ubuntu 16.3-1.pgdg24.04+1)", None),
                             ("postgres (PostgreSQL) 17.1 (Ubuntu 17.1-1.pgdg24.04+1)", None),
                             ("postgres (PostgreSQL) 16.2 (Fedora 16.2-1)", None)]),
    "requirements_sha256": (dict, [({}, None), ({f: None for f in _DIGESTS}, None),
                                   ({f: "0" * 64 for f in _DIGESTS}, _prov("requirements_sha256")),
                                   ({f: d.upper() for f, d in _DIGESTS.items()}, None),
                                   ({f: d + "\n" for f, d in _DIGESTS.items()}, None)]),
    "passed": (bool, [(False, {"category": "provenance-failed"})]),
    "problems": (list, [(["pins_ok"], {"category": "provenance-failed"}), ([1], None)]),
}


def _provenance_cases():
    for field, (kind, extra) in PROVENANCE_TABLE.items():
        nested = next(iter(_provenance("x")[field])) if kind is dict else None
        for label, apply, expected in _field_cases("provenance", "provenance.json", (field,), kind, extra,
                                                   _prov(field), {"category": "provenance-malformed"}):
            yield label, apply, expected
        if nested is not None:                           # a contradictory duplicate inside the nested object
            yield (f"provenance:{field}/{nested}:duplicate-member",
                   _json_file_case("provenance.json", (field, nested), duplicate=True),
                   {"category": "provenance-malformed"})


def _report_cases():
    rel = "pip-install-report.json"
    malformed = {"category": "dependency-install-report-malformed"}
    yield from _field_cases("report", rel, ("version",), str, [("2", None), ("1\n", None)],
                            {"category": "dependency-install-report-schema-unsupported"}, malformed)
    yield from _field_cases("report", rel, ("pip_version",), str,
                            [("", None), ("x", None), (FIXTURE_PIP + "\n", None),
                             ("25.0.2", {"category": "dependency-pip-version-inconsistent"})],
                            {"category": "dependency-pip-version-missing"}, malformed)
    env = {"category": "dependency-report-environment-mismatch"}
    yield from _field_cases("report", rel, ("environment",), dict, [], env, malformed)
    yield from _field_cases("report", rel, ("environment", "python_full_version"), str,
                            [("3.12.14", None), ("3.12.15\n", None)], env, malformed)
    yield from _field_cases("report", rel, ("install",), list, [([], None)], malformed, malformed)
    entry = {"category": "dependency-install-entry-malformed"}
    for value in ("x", None, [], 1):
        yield f"report:install/0:type-{json.dumps(value)}", _json_file_case(rel, ("install", 0), value), entry
    yield from _field_cases("report", rel, ("install", 0, "metadata", "name"), str, [("", None)], entry, malformed)
    yield from _field_cases("report", rel, ("install", 0, "metadata", "version"), str,
                            [("", None), ("3.3.6\n", None), ("v3", None)], entry, malformed)
    yield from _field_cases("report", rel, ("install", 0, "is_direct"), bool, [(True, None)],
                            {"category": "dependency-direct-install"}, malformed)
    yield from _field_cases("report", rel, ("install", 0, "download_info", "url"), str,
                            [("http://files.pythonhosted.org/packages/x.whl", None),
                             ("https://mirror.invalid/x.whl", None),
                             ("https://user@files.pythonhosted.org/x.whl", None)],
                            {"category": "dependency-unapproved-source"}, malformed)
    yield from _field_cases("report", rel, ("install", 0, "download_info", "archive_info", "hashes", "sha256"), str,
                            [("abc", None), ("A" * 64, None), ("a" * 64 + "\n", None)],
                            {"category": "dependency-hash-missing"}, malformed)


def _cluster_cases():
    rel = "governed/cluster-config.json"
    malformed = {"category": "cluster-report-malformed", "cluster": "governed"}
    yield from _field_cases("cluster", rel, ("port",), int, [(0, None), (65536, None), (-1, None)],
                            malformed, malformed)
    yield from _field_cases("cluster", rel, ("dir",), str,
                            [("/tmp/other", {"category": "cluster-directory-not-disposable", "cluster": "governed"}),
                             ("/tmp/kalillac-e0x-s2-governed\n",
                              {"category": "cluster-directory-not-disposable", "cluster": "governed"})],
                            malformed, malformed)
    loopback = {"category": "cluster-not-loopback", "cluster": "governed"}
    yield from _field_cases("cluster", rel, ("listen_addresses",), str, [("*", None), ("127.0.0.1\n", None)],
                            loopback, malformed)
    removed = {"category": "cluster-teardown-unverified", "cluster": "governed"}
    yield from _field_cases("cluster", rel, ("removed",), bool, [(False, None)], removed, malformed)
    pg16 = {"category": "cluster-not-postgresql-16", "cluster": "governed"}
    yield from _field_cases("cluster", rel, ("server_version",), str,
                            [("postgres (PostgreSQL) 15.5", None), ("postgres (PostgreSQL) 16.2\n", None),
                             ("postgres (PostgreSQL) 16.2 (Debian 16.3-1.pgdg120+2)", None)], pg16, malformed)


def _world_cases():
    rel = "spaces-governed/governed-world-attempts.jsonl"
    malformed = {"category": "worlds-malformed", "count": 1}
    yield from _field_cases("world", rel, ("test",), str, [], malformed, malformed, line=0)
    yield from _field_cases("world", rel, ("attempts",), int, [(-1, None)], malformed, malformed, line=0)


def _exit_cases():
    for rel, category in (("pip-install-exit.txt", "dependency-install-exit-nonzero-or-missing"),
                          ("pip-check-exit.txt", "dependency-check-exit-nonzero-or-missing"),
                          ("pip-freeze-exit.txt", "dependency-freeze-exit-nonzero-or-missing")):
        for data in (b"", b"00\n", b"0 \n", b" 0\n", b"+0\n", b"0\r\n", b"1\n", b"0\n0\n", b"\xff\n", b"0x0\n"):
            yield f"exit:{rel}:{data!r}", _bytes_case(rel, data), {"category": category}

        def drop(raw, monkeypatch, rel=rel):
            (raw / rel).unlink()
        yield f"exit:{rel}:missing", drop, {"category": category}


def _junit_cases():
    for value in ("", " 0", "0 ", "-1", "true", "0x0", "1.0"):
        def apply(raw, monkeypatch, value=value):
            text = (raw / "static.xml").read_text()
            (raw / "static.xml").write_bytes(text.replace('failures="0"', f'failures="{value}"', 1).encode())
        yield f"junit:failures:{value!r}", apply, {"category": "report-suite-attribute-malformed",
                                                    "report": "static.xml"}

    def duplicate(raw, monkeypatch):
        text = (raw / "static.xml").read_text()
        (raw / "static.xml").write_bytes(text.replace('failures="0"', 'failures="1" failures="0"', 1).encode())
    yield "junit:failures:duplicate-attribute", duplicate, {"category": "report-unparsable", "report": "static.xml"}

    def missing(raw, monkeypatch):
        text = (raw / "static.xml").read_text()
        (raw / "static.xml").write_bytes(text.replace(' failures="0"', "", 1).encode())
    yield "junit:failures:missing", missing, {"category": "report-suite-attribute-missing", "report": "static.xml"}


def _requirement_cases():
    """The three reviewed requirement inputs: each must exist and decode; the recorded digests must match."""
    for f in ci.REQUIREMENT_FILES:
        for variant in ("missing", "undecodable"):
            def apply(raw, monkeypatch, f=f, variant=variant):
                copy = raw.parent / "repo-copy"
                copy.mkdir(exist_ok=True)
                for name in ci.REQUIREMENT_FILES:
                    if name != f:
                        (copy / name).write_bytes((ci.REPO / name).read_bytes())
                if variant == "undecodable":
                    (copy / f).write_bytes((ci.REPO / f).read_bytes() + b"\n# \xff\n")
                monkeypatch.setattr(ci, "REPO", copy)
            category = "dependency-requirement-missing" if variant == "missing" else \
                "dependency-requirement-undecodable"
            yield f"requirements:{f}:{variant}", apply, {"category": category}
            yield f"requirements:{f}:{variant}:recorded-digest", apply, _prov("requirements_sha256")


CAMPAIGN = {"provenance": _provenance_cases, "report": _report_cases, "cluster": _cluster_cases,
            "world": _world_cases, "exit": _exit_cases, "junit": _junit_cases, "requirements": _requirement_cases}


def _known():
    return set(ci.REPORTS) | set(ci.CLUSTERS) | ci._approved_packages() | {
        line.split(" ", 2)[-1] for line in EXPECTED.splitlines()}


def _campaign_case(tmp_path, monkeypatch, index, apply, expected, known):
    """Run one case through the real gate. Returns (met, categories): met when a problem carries every expected key
    and value, the result is still a valid publication and the case's fresh value appears nowhere in it."""
    tok = fresh()
    base = tmp_path / f"case-{index}"
    base.mkdir()
    expected_file, raw = _tree(base, tok)
    with monkeypatch.context() as m:
        apply(raw, m)
        problems, results = ci.evaluate(expected_file, raw, REPO / "candidate")
        for value in (results["provenance"], results["dependencies"], results["junit"], results["clusters"],
                      results["server_logs"], results["worlds"], {"passed": not problems, "problems": problems}):
            ci._validate(value, known)                   # still a valid, publishable structure
    met = any(expected.items() <= p.items() for p in problems) and tok not in json.dumps([problems, results])
    return met, sorted({p["category"] for p in problems})


@pytest.mark.parametrize("target", sorted(CAMPAIGN))
def test_s2v_evidence_schema_campaign(tmp_path, monkeypatch, no_boundary_scan, target):
    cases = list(CAMPAIGN[target]())
    assert cases
    unmet, known = [], _known()
    for index, (label, apply, expected) in enumerate(cases):
        met, categories = _campaign_case(tmp_path, monkeypatch, index, apply, expected, known)
        if not met:
            unmet.append((label, expected, categories))
    assert not unmet, unmet


def test_s2v_the_unmodified_campaign_baseline_passes(tmp_path, no_boundary_scan):
    """The fixture every campaign case starts from is complete, consistent evidence that passes the gate."""
    expected_file, raw = _tree(tmp_path, fresh())
    problems, _ = ci.evaluate(expected_file, raw, REPO / "candidate")
    assert problems == []


@pytest.mark.parametrize("variant", ["upstream", "ubuntu-pgdg", "ubuntu-archive", "debian-pgdg"])
def test_s2v_postgresql_16_distribution_version_strings_are_accepted(tmp_path, no_boundary_scan, variant):
    """Synthetic strings in the documented package formats (the runner binary itself is not available locally)."""
    version = {"upstream": "postgres (PostgreSQL) 16.11",
               "ubuntu-pgdg": "postgres (PostgreSQL) 16.11 (Ubuntu 16.11-1.pgdg24.04+1)",
               "ubuntu-archive": "postgres (PostgreSQL) 16.11 (Ubuntu 16.11-0ubuntu0.24.04.1)",
               "debian-pgdg": "postgres (PostgreSQL) 16.2 (Debian 16.2-1.pgdg120+2)"}[variant]
    tok = fresh()
    expected_file, raw = _tree(tmp_path, tok, provenance=_provenance(tok, server_version=version),
                               cluster_edit={c: {"server_version": version} for c in ci.CLUSTERS})
    problems, results = ci.evaluate(expected_file, raw, REPO / "candidate")
    minor = version.split()[2]
    assert problems == [] and results["provenance"]["server_version"] == minor
    assert all(c["server_version"] == minor for c in results["clusters"].values())


def test_s2v_a_failed_probe_supplies_no_output():
    plausible = "print('postgres (PostgreSQL) 16.2')"
    assert ci._run(sys.executable, "-I", "-B", "-c", plausible) == "postgres (PostgreSQL) 16.2"
    assert ci._run(sys.executable, "-I", "-B", "-c", plausible + "; raise SystemExit(23)") == ""
    assert ci._run(str(REPO / "no-such-binary")) == ""


def test_s2v_provenance_records_nothing_from_failed_probes(tmp_path, monkeypatch, capsys):
    """Every probe (pip, PostgreSQL, the checkout) prints plausible output but exits nonzero: none is recorded and
    each becomes a provenance problem."""
    real = subprocess.run
    outputs = {"pip": "pip 25.0.1 from /x (python 3.12)", "postgres": "postgres (PostgreSQL) 16.2",
               "git": FIXTURE_SHA}

    def failing(cmd, *a, **k):
        name = next((key for key in outputs if any(key in str(part) for part in cmd)), None)
        if name is None:
            return real(cmd, *a, **k)
        return subprocess.CompletedProcess(cmd, 23, stdout=outputs[name] + "\n", stderr="")
    monkeypatch.setattr(ci.subprocess, "run", failing)
    report = tmp_path / "provenance.json"
    assert ci.provenance(report) == 1
    record = json.loads(report.read_text())
    assert record["pip"] == "" and record["server_version"] == "" and record["git_head"] is None
    assert {"pip", "server_version", "git_head"} <= set(record["problems"])
    capsys.readouterr()


# --- S2 evidence consistency closure: the supported JUnit structure and cross-report consistency ------------------
import xml.etree.ElementTree as ET  # noqa: E402


def _rewrite_report(rel, edit):
    """A case that rewrites one JUnit report: edit(text) returns new bytes (or text, written as UTF-8)."""
    def apply(raw, monkeypatch):
        path = raw / rel
        out = edit(path.read_bytes().decode("utf-8"))
        path.write_bytes(out if isinstance(out, bytes) else out.encode("utf-8"))
    return apply


def _xml_tree_case(rel, edit):
    """A case that edits a JUnit report's element tree, written back compactly as UTF-8."""
    def apply(raw, monkeypatch):
        path = raw / rel
        root = ET.fromstring(path.read_bytes())
        edit(root)
        path.write_bytes(ET.tostring(root, encoding="utf-8"))
    return apply


def _move_cases_to_root(count):
    def edit(root):
        suite = root.find("testsuite")
        for case in list(suite.findall("testcase"))[:count]:
            suite.remove(case)
            root.append(case)
    return edit


def _nest_first_case(root):
    suite = root.find("testsuite")
    first, second = suite.findall("testcase")[:2]
    suite.remove(second)
    first.append(second)


def _split_suites(swap):
    def edit(root):
        suite = root.find("testsuite")
        cases = suite.findall("testcase")
        other = ET.SubElement(root, "testsuite", dict(suite.attrib))
        suite.remove(cases[-1])
        other.append(cases[-1])
        # consistent: each suite declares its own count; swapped: the totals add up but describe the other suite
        first, second = (len(cases) - 1, 1) if not swap else (len(cases), 0)
        suite.set("tests", str(first))
        other.set("tests", str(second))
    return edit


def _set_attr(tag, attr, value, index=0):
    def edit(root):
        target = list(root.iter(tag))[index]
        if value is None:
            del target.attrib[attr]
        else:
            target.set(attr, value)
    return edit


def _add_child(tag, child):
    def edit(root):
        ET.SubElement(list(root.iter(tag))[0], child)
    return edit


def _junit_structure_cases():
    r = "static.xml"

    def cat(c):
        return {"category": c, "report": r}
    declaration = '<?xml version="1.0" encoding="{}"?>'
    yield ("junit-structure:latin1-declaration-and-bytes", _rewrite_report(r, lambda t: (declaration.format(
        "ISO-8859-1") + t.replace('name="test_one"', 'name="test_oneé"')).encode("latin-1")),
        cat("report-undecodable"))
    yield ("junit-structure:invalid-utf8-no-declaration",
           _rewrite_report(r, lambda t: t.encode("utf-8").replace(b"test_one", b"test_\xffone")),
           cat("report-undecodable"))
    yield ("junit-structure:latin1-declaration-ascii-content",
           _rewrite_report(r, lambda t: declaration.format("ISO-8859-1") + t), cat("report-encoding-unsupported"))
    yield ("junit-structure:unknown-encoding-declaration",
           _rewrite_report(r, lambda t: declaration.format("x-" + fresh()) + t), cat("report-encoding-unsupported"))
    yield ("junit-structure:utf16-declaration",
           _rewrite_report(r, lambda t: declaration.format("UTF-16") + t), cat("report-encoding-unsupported"))
    yield ("junit-structure:malformed-declaration",
           _rewrite_report(r, lambda t: '<?xml version="1.1" encoding="utf-8"?>' + t),
           cat("report-encoding-unsupported"))
    yield "junit-structure:byte-order-mark", _rewrite_report(r, lambda t: "﻿" + t), \
        cat("report-structure-unsupported")
    yield ("junit-structure:doctype-entity", _rewrite_report(r, lambda t: '<!DOCTYPE t [<!ENTITY e "x">]>' + t),
           cat("report-structure-unsupported"))
    yield ("junit-structure:processing-instruction",
           _rewrite_report(r, lambda t: t.replace("<testsuite ", "<?pi x?><testsuite ", 1)),
           cat("report-structure-unsupported"))
    yield "junit-structure:truncated", _rewrite_report(r, lambda t: t[:-20]), cat("report-unparsable")
    yield "junit-structure:other-root", _rewrite_report(r, lambda t: "<report>" + t + "</report>"), \
        cat("report-structure-unsupported")
    yield ("junit-structure:empty-testsuites", _rewrite_report(r, lambda t: "<testsuites></testsuites>"),
           cat("report-without-suite"))
    yield "junit-structure:all-cases-moved-to-root", _xml_tree_case(r, _move_cases_to_root(99)), \
        cat("report-testcase-misplaced")
    yield "junit-structure:one-case-moved-to-root", _xml_tree_case(r, _move_cases_to_root(1)), \
        cat("report-testcase-misplaced")
    yield "junit-structure:case-nested-in-case", _xml_tree_case(r, _nest_first_case), cat("report-testcase-misplaced")
    yield "junit-structure:nested-suite", _xml_tree_case(r, _add_child("testsuite", "testsuite")), \
        cat("report-structure-unsupported")
    yield "junit-structure:unknown-suite-child", _xml_tree_case(r, _add_child("testsuite", "foo")), \
        cat("report-structure-unsupported")
    yield "junit-structure:unknown-case-child", _xml_tree_case(r, _add_child("testcase", "foo")), \
        cat("report-structure-unsupported")
    yield ("junit-structure:text-in-suite",
           _rewrite_report(r, lambda t: t.replace("<testcase ", "stray<testcase ", 1)),
           cat("report-structure-unsupported"))
    yield "junit-structure:case-without-name", _xml_tree_case(r, _set_attr("testcase", "name", None)), \
        cat("report-testcase-malformed")
    yield "junit-structure:case-without-classname", _xml_tree_case(r, _set_attr("testcase", "classname", None)), \
        cat("report-testcase-malformed")
    yield "junit-structure:case-empty-classname", _xml_tree_case(r, _set_attr("testcase", "classname", "")), \
        cat("report-testcase-malformed")
    yield "junit-structure:declared-failure-without-element", \
        _xml_tree_case(r, _set_attr("testsuite", "failures", "1")), cat("report-suite-count-mismatch")
    yield "junit-structure:declared-tests-exceed-elements", \
        _xml_tree_case(r, _set_attr("testsuite", "tests", "3")), cat("report-suite-count-mismatch")

    def duplicate_case(root):
        suite = root.find("testsuite")
        suite.append(ET.fromstring(ET.tostring(suite.find("testcase"))))
    yield "junit-structure:extra-element-same-identity", _xml_tree_case(r, duplicate_case), \
        cat("report-suite-count-mismatch")
    yield "junit-structure:two-suites-with-swapped-totals", _xml_tree_case(r, _split_suites(swap=True)), \
        cat("report-suite-count-mismatch")
    yield "junit-structure:aggregate-attribute-disagrees", \
        _xml_tree_case(r, lambda root: root.set("tests", "7")), cat("report-suite-count-mismatch")
    yield "junit-structure:aggregate-attribute-malformed", \
        _xml_tree_case(r, lambda root: root.set("failures", " 0")), cat("report-suite-attribute-malformed")


def _cross_report_cases():
    def cluster_version(names, version):
        def apply(raw, monkeypatch):
            for name in names:
                path = raw / name / "cluster-config.json"
                record = json.loads(path.read_text())
                record["server_version"] = version
                path.write_bytes(json.dumps(record).encode())
        return apply
    for name in ci.CLUSTERS:
        yield (f"cross-report:cluster-{name}-other-minor", cluster_version([name], "postgres (PostgreSQL) 16.12"),
               {"category": "cluster-postgresql-version-mismatch", "cluster": name})
    yield ("cross-report:all-clusters-agree-but-differ-from-runtime",
           cluster_version(list(ci.CLUSTERS), "postgres (PostgreSQL) 16.12 (Ubuntu 16.12-1.pgdg24.04+1)"),
           {"category": "cluster-postgresql-version-mismatch", "cluster": "governed"})
    yield ("cross-report:runtime-probe-version-invalid",
           _json_file_case("provenance.json", ("server_version",), "postgres (PostgreSQL) 15.5"),
           {"category": "cluster-postgresql-version-mismatch", "cluster": "governed"})
    yield ("cross-report:runtime-probe-version-missing", _json_file_case("provenance.json", ("server_version",)),
           {"category": "cluster-postgresql-version-mismatch", "cluster": "spaces-governed"})

    def drop_world_case(test_name):
        def apply(raw, monkeypatch):
            path = raw / "spaces-governed.xml"
            root = ET.fromstring(path.read_bytes())
            suite = root.find("testsuite")
            for case in suite.findall("testcase"):
                if case.get("name") == test_name:
                    suite.remove(case)
            suite.set("tests", str(len(suite.findall("testcase"))))
            path.write_bytes(ET.tostring(root, encoding="utf-8"))
        return apply
    for test_name in ("test_governed", "test_auth_only"):
        yield (f"cross-report:world-{test_name}-absent-from-governed-space-report", drop_world_case(test_name),
               {"category": "worlds-not-in-report", "test_id": f"tests/test_w.py::{test_name}"})
    # Relationships already enforced by earlier corrections, exercised here as cross-report contradictions.
    yield ("cross-report:report-python-differs-from-runtime",
           _json_file_case("pip-install-report.json", ("environment", "python_full_version"), "3.12.14"),
           {"category": "dependency-report-environment-mismatch"})
    yield ("cross-report:report-pip-differs-from-runtime",
           _json_file_case("pip-install-report.json", ("pip_version",), "25.0.2"),
           {"category": "dependency-pip-version-inconsistent"})
    yield ("cross-report:runtime-distribution-differs-from-freeze",
           _json_file_case("provenance.json", ("distributions", "sqlalchemy"), "2.0.53"),
           {"category": "provenance-field-invalid", "field": "distributions"})
    yield ("cross-report:checkout-differs-from-trigger",
           _json_file_case("provenance.json", ("git_head",), "e" * 40),
           {"category": "provenance-field-invalid", "field": "git_head"})


CONSISTENCY_CAMPAIGN = {"junit-structure": _junit_structure_cases, "cross-report": _cross_report_cases}
CAMPAIGN.update(CONSISTENCY_CAMPAIGN)             # one table for the evidence report (campaign_report.py)


@pytest.mark.parametrize("target", sorted(CONSISTENCY_CAMPAIGN))
def test_s2c_evidence_consistency_campaign(tmp_path, monkeypatch, no_boundary_scan, target):
    """The supported JUnit structure and the cross-report relationships, case by case through the real gate."""
    cases = list(CONSISTENCY_CAMPAIGN[target]())
    assert cases
    unmet, known = [], _known()
    for index, (label, apply, expected) in enumerate(cases):
        met, categories = _campaign_case(tmp_path, monkeypatch, index, apply, expected, known)
        if not met:
            unmet.append((label, expected, categories))
    assert not unmet, unmet


def _properties_and_capture(root):
    case = list(root.iter("testcase"))[0]
    for child in list(case):
        case.remove(child)
    properties = ET.SubElement(case, "properties")
    ET.SubElement(properties, "property", {"name": "key", "value": "value"})
    ET.SubElement(case, "system-out").text = "captured stdout"
    ET.SubElement(case, "system-err").text = "captured stderr"


ACCEPTED_VARIANTS = {
    "utf8-declaration-lowercase": _rewrite_report("static.xml", lambda t: '<?xml version="1.0" encoding="utf-8"?>' + t),
    "utf8-declaration-uppercase": _rewrite_report("static.xml", lambda t: '<?xml version="1.0" encoding="UTF-8"?>' + t),
    "no-declaration": _rewrite_report("static.xml", lambda t: t),
    "single-root-testsuite": _rewrite_report("static.xml", lambda t: t.replace("<testsuites>", "").replace(
        "</testsuites>", "")),
    "two-suites-each-consistent": _xml_tree_case("static.xml", _split_suites(swap=False)),
    "aggregate-attributes-consistent": _xml_tree_case("static.xml", lambda root: [root.set(k, v) for k, v in (
        ("tests", "2"), ("failures", "0"), ("errors", "0"), ("skipped", "0"))]),
    "testsuite-properties": _xml_tree_case("static.xml", _add_child("testsuite", "properties")),
    # pytest's own shape (S2 JUnit closure): properties first, then one captured-output pair for the reported phase
    "testcase-properties-and-capture": _xml_tree_case("static.xml", _properties_and_capture),
    "upstream-cluster-with-ubuntu-runtime": lambda raw, mp: (
        _json_file_case("provenance.json", ("server_version",),
                        "postgres (PostgreSQL) 16.2 (Ubuntu 16.2-1.pgdg24.04+1)")(raw, mp)),
}


@pytest.mark.parametrize("variant", sorted(ACCEPTED_VARIANTS))
def test_s2c_supported_report_and_version_variants_pass(tmp_path, monkeypatch, no_boundary_scan, variant):
    expected_file, raw = _tree(tmp_path, fresh())
    ACCEPTED_VARIANTS[variant](raw, monkeypatch)
    problems, _ = ci.evaluate(expected_file, raw, REPO / "candidate")
    assert problems == [], problems


def test_s2c_class_based_testcases_map_to_their_exact_node_identities():
    known = {"tests/test_probe.py::TestK::test_m", "tests/test_probe.py::test_ok"}
    assert ci._case_identity("tests.test_probe.TestK", "test_m", known) == "tests/test_probe.py::TestK::test_m"
    assert ci._case_identity("tests.test_probe", "test_ok", known) == "tests/test_probe.py::test_ok"
    assert ci._case_identity("tests.test_probe", "test_new", known) == "tests/test_probe.py::test_new"  # unknown
    with pytest.raises(ci.Malformed):
        ci._case_identity("a.b", "t", {"a/b.py::t", "a.py::b::t"})                            # ambiguous


@pytest.mark.parametrize("variant", ["unknown-encoding", "non-utf8", "cases-outside-suite"])
def test_s2c_a_malformed_report_keeps_the_complete_diagnostic_publication(tmp_path, variant):
    """Through the real command line (and the real boundary scan): a malformed report is one fixed category; the
    other reports' sanitized evidence, the eight files and the upload marker are kept."""
    tok = fresh()
    expected_file, raw = _tree(tmp_path, tok)
    report = raw / "governed.xml"
    text = report.read_bytes().decode("utf-8")
    if variant == "unknown-encoding":
        report.write_bytes((f'<?xml version="1.0" encoding="{tok}"?>' + text).encode())
    elif variant == "non-utf8":
        report.write_bytes(('<?xml version="1.0" encoding="ISO-8859-1"?>' + text.replace(
            'name="test_g1"', 'name="test_g1é"')).encode("latin-1"))
    else:
        root = ET.fromstring(report.read_bytes())
        suite = root.find("testsuite")
        for case in list(suite.findall("testcase")):
            suite.remove(case)
            root.append(case)
        report.write_bytes(ET.tostring(root, encoding="utf-8"))
    out, gh = tmp_path / "published", tmp_path / "github-output"
    run = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "publish", "--expected", str(expected_file),
                          "--raw", str(raw), "--out", str(out), "--candidate", str(REPO / "candidate"),
                          "--github-output", str(gh)], capture_output=True, text=True, timeout=120)
    assert run.returncode == 1 and run.stderr == "" and gh.read_text() == "published=true\n"
    assert sorted(p.name for p in out.iterdir()) == sorted(ci.PUBLISHABLE)
    assert tok not in run.stdout + "".join(p.read_text() for p in out.iterdir())
    check = json.loads((out / "check.json").read_text())
    category = {"unknown-encoding": "report-encoding-unsupported", "non-utf8": "report-undecodable",
                "cases-outside-suite": "report-testcase-misplaced"}[variant]
    assert {"category": category, "report": "governed.xml"} in check["problems"]
    junit = json.loads((out / "junit-summary.json").read_text())
    assert set(junit) == set(ci.REPORTS) - {"governed.xml"}            # the other reports' evidence is kept


# --- S2 JUnit validation closure: the pytest 8.4.2 report contract -----------------------------------------------
def _bytes_report(rel, make):
    def apply(raw, monkeypatch):
        path = raw / rel
        path.write_bytes(make(path.read_bytes().decode("utf-8")))
    return apply


def _wrap_in(parent_tag, child_tag, position="first-case"):
    """Put a `child_tag` element inside a new or existing `parent_tag` element of the first testcase."""
    def edit(root):
        case = list(root.iter("testcase"))[0]
        holder = case.find(parent_tag)
        if holder is None:
            holder = ET.SubElement(case, parent_tag)
        ET.SubElement(holder, child_tag, {"message": "x"} if child_tag in ("failure", "error", "skipped") else {})
    return edit


def _case_children(*tags):
    def edit(root):
        case = list(root.iter("testcase"))[0]
        for child in list(case):
            case.remove(child)
        for tag in tags:
            ET.SubElement(case, tag, {"message": "x"} if tag in ("failure", "error", "skipped") else {})
    return edit


def _junit_contract_cases():
    r = "static.xml"

    def cat(c):
        return {"category": c, "report": r}
    utf16 = '<?xml version="1.0" encoding="UTF-16"?>'
    # the encoding boundary
    yield ("junit-contract:utf16-le-without-bom", _bytes_report(r, lambda t: (utf16 + t).encode("utf-16-le")),
           cat("report-invalid-characters"))
    yield ("junit-contract:utf16-be-without-bom", _bytes_report(r, lambda t: (utf16 + t).encode("utf-16-be")),
           cat("report-invalid-characters"))
    yield ("junit-contract:utf16-with-bom", _bytes_report(r, lambda t: (utf16 + t).encode("utf-16")),
           cat("report-undecodable"))
    yield ("junit-contract:nul-character", _bytes_report(r, lambda t: t.replace("test_one", "test_\x00one").encode()),
           cat("report-invalid-characters"))
    yield ("junit-contract:c0-control-in-capture",
           _bytes_report(r, lambda t: t.replace("<system-out>", "<system-out>\x01", 1).encode()),
           cat("report-invalid-characters"))
    yield ("junit-contract:noncharacter-in-capture",
           _bytes_report(r, lambda t: t.replace("<system-out>", "<system-out>￾", 1).encode()),
           cat("report-invalid-characters"))
    for ref in ("&#0;", "&#1;", "&#xFFFE;"):
        yield (f"junit-contract:character-reference-{ref}",
               _bytes_report(r, lambda t, ref=ref: t.replace("<system-out>", "<system-out>" + ref, 1).encode()),
               cat("report-unparsable"))
    # outcome elements only in their supported positions
    for parent, child in (("system-out", "failure"), ("system-err", "error"), ("failure", "skipped"),
                          ("properties", "failure")):
        yield f"junit-contract:{child}-inside-{parent}", _xml_tree_case(r, _wrap_in(parent, child)), \
            cat("report-outcome-misplaced")
    yield ("junit-contract:outcome-directly-in-suite", _xml_tree_case(r, _add_child("testsuite", "failure")),
           cat("report-outcome-misplaced"))
    yield ("junit-contract:testcase-inside-capture", _xml_tree_case(r, _wrap_in("system-out", "testcase")),
           cat("report-testcase-misplaced"))
    yield ("junit-contract:markup-inside-capture", _xml_tree_case(r, _wrap_in("system-out", "b")),
           cat("report-structure-unsupported"))
    # outcome sequences, captures and properties
    for tags in (("failure", "failure"), ("failure", "error"), ("error", "skipped"), ("skipped", "skipped"),
                 ("error", "failure")):
        yield (f"junit-contract:outcomes-{'-'.join(tags)}", _xml_tree_case(r, _case_children(*tags)),
               cat("report-outcome-misplaced"))
    yield ("junit-contract:four-captures-for-three-phases",
           _xml_tree_case(r, _case_children(*["system-out"] * 4)), cat("report-structure-unsupported"))
    yield ("junit-contract:two-properties-in-case",
           _xml_tree_case(r, _case_children("properties", "properties")), cat("report-structure-unsupported"))

    def property_edit(attrs, child=None, text=None, parent="properties"):
        def edit(root):
            case = list(root.iter("testcase"))[0]
            holder = ET.SubElement(case, parent) if parent else case
            prop = ET.SubElement(holder, "property", attrs)
            if child:
                ET.SubElement(prop, child)
            if text:
                prop.text = text
        return edit
    yield ("junit-contract:property-without-value", _xml_tree_case(r, property_edit({"name": "k"})),
           cat("report-structure-unsupported"))
    yield ("junit-contract:property-with-child", _xml_tree_case(r, property_edit({"name": "k", "value": "v"}, "x")),
           cat("report-structure-unsupported"))
    yield ("junit-contract:property-with-text", _xml_tree_case(r, property_edit({"name": "k", "value": "v"},
                                                                                text="t")),
           cat("report-structure-unsupported"))
    yield ("junit-contract:property-outside-properties",
           _xml_tree_case(r, property_edit({"name": "k", "value": "v"}, parent=None)),
           cat("report-structure-unsupported"))
    yield ("junit-contract:properties-on-the-root", _xml_tree_case(r, lambda root: ET.SubElement(root, "properties")),
           cat("report-structure-unsupported"))
    # attributes
    for tag in ("testcase", "testsuite", "failure", "system-out", "properties"):
        def edit(root, tag=tag):
            if tag == "failure":
                _case_children("failure")(root)
            elif tag in ("system-out", "properties"):
                _case_children(tag)(root)
            list(root.iter(tag))[0].set("extra", "x")
        yield f"junit-contract:unknown-attribute-on-{tag}", _xml_tree_case(r, edit), cat("report-attribute-unsupported")
    # stray text
    yield ("junit-contract:text-after-outcome",
           _bytes_report(r, lambda t: t.replace("</system-out>", "</system-out>stray", 1).encode()),
           cat("report-structure-unsupported"))
    yield ("junit-contract:text-after-suite",
           _bytes_report(r, lambda t: t.replace("</testsuite>", "</testsuite>stray", 1).encode()),
           cat("report-structure-unsupported"))


@pytest.mark.parametrize("target", ["junit-contract"])
def test_s2j_junit_contract_campaign(tmp_path, monkeypatch, no_boundary_scan, target):
    """The pytest 8.4.2 report contract, case by case through the real gate."""
    cases = list(_junit_contract_cases())
    assert cases
    unmet, known = [], _known()
    for index, (label, apply, expected) in enumerate(cases):
        met, categories = _campaign_case(tmp_path, monkeypatch, index, apply, expected, known)
        if not met:
            unmet.append((label, expected, categories))
    assert not unmet, unmet


CAMPAIGN["junit-contract"] = _junit_contract_cases     # in the evidence report table as well


# Real pytest 8.4.2 reports: every outcome this workflow can produce.
PYTEST_PROBE = '''
import sys
import pytest


@pytest.fixture
def setup_error():
    raise RuntimeError("setup")


@pytest.fixture
def teardown_error():
    yield
    raise RuntimeError("teardown")


@pytest.fixture
def skip_in_setup():
    pytest.skip("setup skip")


def test_pass():
    pass


def test_fail():
    assert 0


def test_skip():
    pytest.skip("s")


def test_setup_error(setup_error):
    pass


def test_pass_then_teardown_error(teardown_error):
    pass


def test_fail_then_teardown_error(teardown_error):
    assert 0


def test_skip_then_teardown_error(teardown_error):
    pytest.skip("s")


def test_skip_in_setup(skip_in_setup):
    pass


@pytest.mark.xfail(reason="x")
def test_xfail():
    assert 0


@pytest.mark.xfail(reason="x", strict=True)
def test_xpass_strict():
    pass


@pytest.mark.xfail(reason="x")
def test_xpass_nonstrict():
    pass


def test_output_and_property(record_property):
    record_property("key", "value")
    print("captured stdout")
    print("captured stderr", file=sys.stderr)


def test_suite_property(record_testsuite_property):
    record_testsuite_property("suite_key", "suite_value")


@pytest.mark.parametrize("v", ["a::b", "c.d", "e f"])
def test_param(v):
    pass


class TestK:
    @pytest.mark.parametrize("v", ["a::b"])
    def test_m(self, v):
        pass
'''
PYTEST_EXPECTED = {
    "test_pass": "passed", "test_fail": "failed", "test_skip": "skipped", "test_setup_error": "error",
    "test_pass_then_teardown_error": "error", "test_fail_then_teardown_error": "error",
    "test_skip_then_teardown_error": "error", "test_skip_in_setup": "skipped", "test_xfail": "skipped",
    "test_xpass_strict": "failed", "test_xpass_nonstrict": "passed", "test_output_and_property": "passed",
    "test_suite_property": "passed", "test_param[a::b]": "passed", "test_param[c.d]": "passed",
    "test_param[e f]": "passed", "TestK::test_m[a::b]": "passed",
}


def _actual_pytest_report(tmp_path, source, logging, passing_logs="false"):
    """Run pinned pytest on `source` and return (node ids, report bytes, pytest exit status)."""
    run_dir = tmp_path / f"pytest-run-{logging}-{passing_logs}"
    (run_dir / "tests").mkdir(parents=True)
    (run_dir / "tests" / "test_probe.py").write_text(source, encoding="utf-8")
    report = run_dir / "report.xml"
    collected = subprocess.run([sys.executable, "-I", "-B", "-m", "pytest", "-p", "no:cacheprovider",
                                "--collect-only", "-q", "tests/test_probe.py"], cwd=run_dir, capture_output=True,
                               text=True, timeout=60)
    ids = [line for line in collected.stdout.splitlines() if "::" in line]
    run = subprocess.run([sys.executable, "-I", "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q",
                          "-o", f"junit_logging={logging}", "-o", f"junit_log_passing_tests={passing_logs}",
                          f"--junitxml={report}", "tests/test_probe.py"], cwd=run_dir, capture_output=True,
                         text=True, timeout=120)
    return ids, report.read_bytes(), run.returncode


def _with_static_report(tmp_path, ids, data):
    expected_file, raw = _tree(tmp_path, fresh())
    (raw / "static.xml").write_bytes(data)
    expected_file.write_text("".join(f"static.xml {i}\n" for i in ids) + "".join(
        line + "\n" for line in expected_file.read_text().splitlines() if not line.startswith("static.xml ")))
    return expected_file, raw


@pytest.mark.parametrize("logging,passing_logs", [("no", "false"), ("all", "true")])
def test_s2j_actual_pytest_reports_are_exact_and_never_pass_an_unsuccessful_test(
        tmp_path, no_boundary_scan, logging, passing_logs):
    ids, data, pytest_exit = _actual_pytest_report(tmp_path, PYTEST_PROBE, logging, passing_logs)
    assert pytest_exit == 1 and len(ids) == len(PYTEST_EXPECTED)
    expected_file, raw = _with_static_report(tmp_path, ids, data)
    problems, results = ci.evaluate(expected_file, raw, REPO / "candidate")
    j = results["junit"]["static.xml"]
    categories = {p["category"] for p in problems if p.get("report") == "static.xml"}
    # the real report is inside the contract and its counts agree with pytest's own accounting
    assert j["consistent"] and not any(c.startswith("report-") for c in categories), categories
    assert {i.split("::", 1)[1]: s for i, s in j["cases"].items()} == PYTEST_EXPECTED
    # only the passing tests are `passed`; every other outcome fails the gate with its own case category
    assert {"case-failed", "case-skipped", "case-error", "suite-failures-nonzero", "suite-errors-nonzero",
            "suite-skipped-nonzero"} <= categories and "case-duplicate" not in categories
    assert "suite-total-mismatch" not in categories and "case-missing" not in categories


def test_s2j_an_actual_passing_pytest_report_with_properties_and_capture_passes(tmp_path, no_boundary_scan):
    source = PYTEST_PROBE.split("def test_pass():")[0] + '''
def test_output_and_property(record_property):
    record_property("key", "value")
    print("captured stdout")


def test_suite_property(record_testsuite_property):
    record_testsuite_property("suite_key", "suite_value")


@pytest.mark.parametrize("v", ["a::b", "c.d"])
def test_param(v):
    pass


class TestK:
    @pytest.mark.parametrize("v", ["a::b"])
    def test_m(self, v):
        pass
'''
    ids, data, pytest_exit = _actual_pytest_report(tmp_path, source, "all", "true")
    assert pytest_exit == 0
    expected_file, raw = _with_static_report(tmp_path, ids, data)
    problems, results = ci.evaluate(expected_file, raw, REPO / "candidate")
    assert problems == [], problems
    assert set(results["junit"]["static.xml"]["cases"].values()) == {"passed"}


def test_s2j_a_real_failure_with_a_teardown_error_is_one_errored_test_without_a_count_mismatch(
        tmp_path, no_boundary_scan):
    """pytest writes one test as two testcase elements (failure, then the teardown error) and declares tests=1."""
    source = '''
import pytest


@pytest.fixture
def with_teardown():
    yield
    raise RuntimeError("synthetic")


class TestEvidence:
    def test_value(self, with_teardown):
        assert False, "synthetic"
'''
    ids, data, pytest_exit = _actual_pytest_report(tmp_path, source, "no")
    suite = ET.fromstring(data).find("testsuite")
    assert pytest_exit == 1 and len(suite.findall("testcase")) == 2 and suite.get("tests") == "1"
    expected_file, raw = _with_static_report(tmp_path, ids, data)
    problems, results = ci.evaluate(expected_file, raw, REPO / "candidate")
    j = results["junit"]["static.xml"]
    assert j["consistent"] and j["cases"] == {"tests/test_probe.py::TestEvidence::test_value": "error"}
    categories = {p["category"] for p in problems if p.get("report") == "static.xml"}
    assert {"case-error", "suite-failures-nonzero", "suite-errors-nonzero"} <= categories
    assert not categories & {"report-suite-count-mismatch", "case-duplicate", "suite-total-mismatch"}

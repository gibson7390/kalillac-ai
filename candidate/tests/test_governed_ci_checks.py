"""Phase 4C.3B S2: the CI evidence gate and the publishable-evidence boundary (.github/scripts/encryption_s2_ci.py),
with no database.

A synthetic raw tree that satisfies a small inventory passes. Its raw files deliberately carry synthetic canaries in
the forms the real raw material can (password literals and CREATE ROLE … PASSWORD in server logs, SQL and parameter
values in statements and observations, a connection URL in a pip log, exception text and a traceback with locals in a
JUnit failure), and the published directory must contain none of them, on success and on failure. Then each control
breaks one property the gate enforces.
"""
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "encryption_s2_ci.py"


def _load():
    spec = importlib.util.spec_from_file_location("encryption_s2_ci", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = _load()

CANARY = "zzcicanary"
REPORT_CASES = {
    "static.xml": [("tests.test_a", "test_one"), ("tests.test_a", "test_two[x]")],
    "governed.xml": [("tests.test_g", "test_g1")],
    "spaces-ungoverned.xml": [("tests.test_s", "test_s1")],
    "spaces-governed.xml": [("tests.test_s", "test_s1")],
}
EXPECTED = "# synthetic inventory\n" + "".join(
    f"{report} {cls.replace('.', '/')}.py::{name}\n" for report, cases in REPORT_CASES.items() for cls, name in cases
) + "world positive tests/test_w.py::test_governed\nworld zero tests/test_w.py::test_auth_only\n"

RAW_LOG = (f"2026-11-29 10:00:00 [42] app=g1 xid=0 LOG:  statement: CREATE ROLE r LOGIN PASSWORD '{CANARY}-pw'\n"
           f"2026-11-29 10:00:01 [42] app=g1 xid=0 LOG:  execute <unnamed>: INSERT INTO items (note) VALUES ($1)\n"
           f"2026-11-29 10:00:01 [42] app=g1 xid=0 DETAIL:  parameters: $1 = '{CANARY}-param'\n"
           f"2026-11-29 10:00:02 [42] app=g1 xid=0 LOG:  statement: SELECT '{CANARY}-content' AS c\n"
           "2026-11-29 10:00:03 [42] app=g1 xid=0 LOG:  connection authorized: user=app database=nd5\n"
           "2026-11-29 10:00:04 [42] app=g1 xid=0 LOG:  statement: COMMIT\n")
FAILURE_TEXT = (f"AssertionError: assert 'postgresql://app:{CANARY}-pw@127.0.0.1/db' == 'x'\n"
                f"Traceback (most recent call last):\n  File \"tests/test_g.py\", line 3\n"
                f"    secret = '{CANARY}-local'\nSELECT note FROM items WHERE note = '{CANARY}-content'")


def _junit(path, cases, fail=(), skip=(), suite_override=None):
    body = []
    for cls, name in cases:
        inner = ""
        if (cls, name) in fail:
            inner = f'<failure message="{FAILURE_TEXT[:60]}">{FAILURE_TEXT}</failure>'
        elif (cls, name) in skip:
            inner = '<skipped message="skip"/>'
        body.append(f'<testcase classname="{cls}" name="{name}">{inner}'
                    f'<system-out>{CANARY}-captured-output password=\'x\'</system-out></testcase>')
    attrs = {"tests": len(cases), "failures": len(fail), "errors": 0, "skipped": len(skip)}
    attrs.update(suite_override or {})
    a = " ".join(f'{k}="{v}"' for k, v in attrs.items())
    path.write_text(f'<testsuites><testsuite name="pytest" {a}>{"".join(body)}</testsuite></testsuites>')


def _tree(tmp_path, *, fail=(), skip=(), suite_override=None, drop_cluster=None, cluster_edit=None, worlds=None,
          provenance="passed", drop_report=None, cases=None):
    raw = tmp_path / "raw"
    for name in ci.CLUSTERS:
        (raw / name).mkdir(parents=True)
    for report, report_cases in (cases or REPORT_CASES).items():
        if report != drop_report:
            _junit(raw / report, report_cases, fail=fail, skip=skip,
                   suite_override=(suite_override or {}).get(report))
    for i, name in enumerate(ci.CLUSTERS):
        record = {"dir": f"/tmp/kalillac-e0x-s2-{name}", "port": 40001 + i, "listen_addresses": "127.0.0.1",
                  "socket_dir": f"/tmp/kalillac-e0x-s2-{name}/sock", "pg_hba": ["local all all trust"],
                  "server_version": "postgres (PostgreSQL) 16.2", "removed": True}
        if cluster_edit and name in cluster_edit:
            record.update(cluster_edit[name])
        if name != drop_cluster:
            (raw / name / "cluster-config.json").write_text(json.dumps(record))
        (raw / name / "server.log").write_text(RAW_LOG)
    lines = worlds if worlds is not None else [{"test": "tests/test_w.py::test_governed", "attempts": 5},
                                               {"test": "tests/test_w.py::test_auth_only", "attempts": 0}]
    (raw / "spaces-governed" / "governed-world-attempts.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines))
    (raw / "governed" / "observations").mkdir()
    (raw / "governed" / "observations" / "x.json").write_text(json.dumps({"sql": f"SELECT '{CANARY}'"}))
    if provenance is not None:
        (raw / "provenance.json").write_text(json.dumps({"passed": provenance == "passed", "python": "3.12.15",
                                                         "os_release": f"postgresql://u:{CANARY}@h/db"}))
    (raw / "pip-freeze.txt").write_text(f"psycopg==3.3.6\nprivate @ https://u:{CANARY}@example.invalid/x.whl\n")
    (raw / "pip-check.txt").write_text("No broken requirements found.\n")
    (raw / "pip-install.log").write_text(f"Looking in indexes: https://u:{CANARY}@example.invalid/simple\n")
    (raw / "boundary.txt").write_text("governed boundary: 168 runtime files, 6 findings, 0 violations\n")
    expected = tmp_path / "expected.txt"
    expected.write_text(EXPECTED)
    return expected, raw


def _published(out):
    return {p.name: p.read_text() for p in out.iterdir()}


def _assert_private(out):
    files = _published(out)
    assert set(files) <= set(ci.PUBLISHABLE)
    for name, text in files.items():
        assert CANARY not in text, name
        for label, pattern in ci.FORBIDDEN.items():
            assert not pattern.search(text), (name, label)
    return files


def test_a_complete_run_passes_and_publishes_only_sanitized_allowlisted_files(tmp_path):
    expected, raw = _tree(tmp_path)
    out = tmp_path / "out"
    assert ci.publish(expected, raw, out) == 0
    files = _assert_private(out)
    assert set(files) == set(ci.PUBLISHABLE)
    assert json.loads(files["check.json"]) == {"passed": True, "problems": []}
    logs = json.loads(files["server-log-summary.json"])
    assert logs["governed"]["statement_keywords_by_application"]["g1"] == {
        "CREATE": 1, "INSERT": 1, "SELECT": 1, "COMMIT": 1}                 # counts only, never statements
    assert json.loads(files["privacy-scan.json"])["passed"] is True
    assert json.loads(files["provenance.json"])["os_release"] == "<redacted>"   # second layer: a URL is redacted
    assert json.loads(files["pip-summary.json"])["freeze"] == ["psycopg==3.3.6"]


def test_a_failed_run_keeps_safe_diagnostics_and_publishes_nothing_raw(tmp_path, capsys):
    failing = ("tests.test_g", "test_g1")
    expected, raw = _tree(tmp_path, fail=(failing,))
    out = tmp_path / "out"
    assert ci.publish(expected, raw, out) == 1
    printed = capsys.readouterr().out
    files = _assert_private(out)
    assert CANARY not in printed and not ci.FORBIDDEN["url"].search(printed)
    problems = json.loads(files["check.json"])["problems"]
    assert "governed.xml: failed: tests/test_g.py::test_g1 (AssertionError)" in problems   # id and type only
    summary = json.loads(files["junit-summary.json"])["governed.xml"]
    assert summary["cases"] == [{"id": "tests/test_g.py::test_g1", "status": "failed", "type": "AssertionError"}]


def test_the_step_log_summary_is_sanitized(tmp_path, capsys):
    failing = ("tests.test_g", "test_g1")
    expected, raw = _tree(tmp_path, fail=(failing,))
    assert ci.summary(raw / "governed.xml") == 1
    printed = capsys.readouterr().out
    assert "failed: tests/test_g.py::test_g1 (AssertionError)" in printed
    assert CANARY not in printed and "Traceback" not in printed and "://" not in printed


def test_the_privacy_scan_withholds_any_published_file_that_carries_forbidden_content(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "check.json").write_text(json.dumps({"leak": "PASSWORD 'x'"}))
    (out / "clusters.json").write_text(json.dumps({"ok": True}))
    hits = ci._scan(out)
    assert {h["file"] for h in hits} == {"check.json"}
    assert {"sql-password-clause", "password-literal"} <= {h["pattern"] for h in hits}


CONTROLS = {
    "missing-identity": {"cases": {**REPORT_CASES, "static.xml": REPORT_CASES["static.xml"][:1]}},
    "unexpected-identity": {"cases": {**REPORT_CASES, "governed.xml": REPORT_CASES["governed.xml"] +
                                      [("tests.test_g", "test_extra")]}},
    "duplicated-identity": {"cases": {**REPORT_CASES, "governed.xml": REPORT_CASES["governed.xml"] * 2}},
    "skipped-case": {"skip": (("tests.test_a", "test_one"),)},
    "failed-case": {"fail": (("tests.test_a", "test_one"),)},
    "suite-level-error": {"suite_override": {"governed.xml": {"errors": 1}}},
    "suite-level-skip": {"suite_override": {"static.xml": {"skipped": 1}}},
    "suite-level-failure": {"suite_override": {"spaces-governed.xml": {"failures": 1}}},
    "suite-total-mismatch": {"suite_override": {"spaces-ungoverned.xml": {"tests": 2}}},
    "missing-report": {"drop_report": "spaces-governed.xml"},
    "missing-governed-cluster-report": {"drop_cluster": "governed"},
    "missing-plain-space-cluster-report": {"drop_cluster": "spaces-ungoverned"},
    "missing-governed-space-cluster-report": {"drop_cluster": "spaces-governed"},
    "teardown-not-verified": {"cluster_edit": {"spaces-governed": {"removed": False}}},
    "shared-port": {"cluster_edit": {"spaces-governed": {"port": 40001}}},
    "shared-data-directory": {"cluster_edit": {"spaces-ungoverned": {"dir": "/tmp/kalillac-e0x-s2-governed"}}},
    "non-loopback": {"cluster_edit": {"governed": {"listen_addresses": "*"}}},
    "password-in-record": {"cluster_edit": {"governed": {"admin_password": "synthetic"}}},
    "provenance-missing": {"provenance": None},
    "provenance-failed": {"provenance": "failed"},
    "repeated-world": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5}] * 2 +
                       [{"test": "tests/test_w.py::test_auth_only", "attempts": 0}]},
    "missing-world": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5}]},
    "ungoverned-world": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 0},
                                    {"test": "tests/test_w.py::test_auth_only", "attempts": 0}]},
    "auth-only-world-with-work": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5},
                                             {"test": "tests/test_w.py::test_auth_only", "attempts": 1}]},
}


@pytest.mark.parametrize("name", sorted(CONTROLS))
def test_negative_control_each_incomplete_run_fails_and_stays_private(tmp_path, name, capsys):
    expected, raw = _tree(tmp_path, **CONTROLS[name])
    out = tmp_path / "out"
    assert ci.publish(expected, raw, out) == 1
    printed = capsys.readouterr().out
    assert "CHECK FAILURE" in printed and CANARY not in printed
    files = _assert_private(out)
    assert json.loads(files["check.json"])["passed"] is False

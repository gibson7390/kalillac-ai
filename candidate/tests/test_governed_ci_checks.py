"""Phase 4C.3B S2 correction: the CI evidence checker (.github/scripts/encryption_s2_ci.py check) fails on every way
a hosted run could look complete without being complete (no database).

A synthetic evidence tree that satisfies a small expected inventory passes; then each control breaks one property
the checker must enforce: a missing, unexpected, duplicated, skipped or failed test identity; a missing report; a
repeated world, a missing world, a world without governed work, an authentication-only world with governed work;
two clusters on one endpoint; a cluster record that mentions a password.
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

EXPECTED = """# synthetic inventory
static.xml tests/test_a.py::test_one
static.xml tests/test_a.py::test_two[x]
world positive tests/test_w.py::test_governed
world zero tests/test_w.py::test_auth_only
"""


def _junit(path, cases):
    body = "".join(
        f'<testcase classname="{c}" name="{n}">' + ("<skipped/>" if s == "skip" else
                                                     '<failure message="x"/>' if s == "fail" else "") + "</testcase>"
        for c, n, s in cases)
    path.write_text(f'<testsuites><testsuite name="pytest" tests="{len(cases)}">{body}</testsuite></testsuites>')


def _tree(tmp_path, cases=None, worlds=None, clusters=None):
    evidence = tmp_path / "evidence"
    (evidence / "spaces-governed").mkdir(parents=True)
    _junit(evidence / "static.xml", cases if cases is not None else
           [("tests.test_a", "test_one", "ok"), ("tests.test_a", "test_two[x]", "ok")])
    lines = worlds if worlds is not None else [
        {"test": "tests/test_w.py::test_governed", "attempts": 5},
        {"test": "tests/test_w.py::test_auth_only", "attempts": 0}]
    (evidence / "spaces-governed" / "governed-world-attempts.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in lines))
    for i, record in enumerate(clusters if clusters is not None else [
            {"port": 40001, "dir": "/tmp/kalillac-e0x-s2-a", "listen_addresses": "127.0.0.1"},
            {"port": 40002, "dir": "/tmp/kalillac-e0x-s2-b", "listen_addresses": "127.0.0.1"}]):
        d = evidence / f"c{i}"
        d.mkdir()
        (d / "cluster-config.json").write_text(json.dumps(record))
    expected = tmp_path / "expected.txt"
    expected.write_text(EXPECTED)
    return expected, evidence


def test_a_complete_synthetic_run_passes(tmp_path):
    expected, evidence = _tree(tmp_path)
    assert ci.check(expected, evidence) == 0


OK = [("tests.test_a", "test_one", "ok"), ("tests.test_a", "test_two[x]", "ok")]
CONTROLS = {
    "missing-identity": {"cases": OK[:1]},
    "unexpected-identity": {"cases": OK + [("tests.test_a", "test_three", "ok")]},
    "duplicated-identity": {"cases": OK + OK[:1]},
    "skipped": {"cases": [OK[0], ("tests.test_a", "test_two[x]", "skip")]},
    "failed": {"cases": [OK[0], ("tests.test_a", "test_two[x]", "fail")]},
    "repeated-world": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5}] * 2 +
                       [{"test": "tests/test_w.py::test_auth_only", "attempts": 0}]},
    "missing-world": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5}]},
    "ungoverned-world": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 0},
                                    {"test": "tests/test_w.py::test_auth_only", "attempts": 0}]},
    "auth-only-world-with-work": {"worlds": [{"test": "tests/test_w.py::test_governed", "attempts": 5},
                                             {"test": "tests/test_w.py::test_auth_only", "attempts": 1}]},
    "shared-endpoint": {"clusters": [{"port": 40001, "dir": "/tmp/a", "listen_addresses": "127.0.0.1"},
                                     {"port": 40001, "dir": "/tmp/b", "listen_addresses": "127.0.0.1"}]},
    "password-in-record": {"clusters": [{"port": 40001, "dir": "/tmp/a", "listen_addresses": "127.0.0.1",
                                         "admin_password": "synthetic"}]},
    "non-loopback": {"clusters": [{"port": 40001, "dir": "/tmp/a", "listen_addresses": "*"}]},
}


@pytest.mark.parametrize("name", sorted(CONTROLS))
def test_negative_control_each_incomplete_run_fails(tmp_path, name, capsys):
    expected, evidence = _tree(tmp_path, **CONTROLS[name])
    assert ci.check(expected, evidence) == 1
    assert "CHECK FAILURE" in capsys.readouterr().out


def test_negative_control_a_missing_report_fails(tmp_path, capsys):
    expected, evidence = _tree(tmp_path)
    (evidence / "static.xml").unlink()
    assert ci.check(expected, evidence) == 1
    assert "static.xml: missing" in capsys.readouterr().out

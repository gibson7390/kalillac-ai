"""Stage S4 (F6): the S4 evidence oracle (.github/scripts/encryption_s4_ci.py), with no database.

The cases the independent review replayed as false successes of the previous control predicate are reproduced here
and must be rejected: a missing intended identity next to an unrelated setup error; an unqualified setup error alone;
a generic error at an intended identity; duplicates overwriting each other; a count-only baseline. So are the hosted
gate's gaps: testcases scanned anywhere in the document, suite totals not checked, classnames not tied to the report's
own modules, and identifiers printed verbatim. A real pytest run (this interpreter, a generated test module) checks
that genuine pytest 8 reports are read as valid and classified by phase.
"""
from __future__ import annotations

import importlib.util
import json
import secrets
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github" / "scripts" / "encryption_s4_ci.py"


def _load():
    spec = importlib.util.spec_from_file_location("encryption_s4_ci", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = _load()
MOD = "tests.test_m"
A, B, C = MOD + "::test_a", MOD + "::test_b[x]", MOD + "::test_c"
BASELINE = {A, B, C}


def case(identity, outcome="passed", text="", message=None):
    classname, name = identity.split("::")
    body = {"passed": "",
            "failed": f'<failure message="{message or text}">{text}</failure>',
            "setup_error": f'<error message="failed on setup with &quot;{message or text}&quot;">{text}</error>',
            "teardown_error": f'<error message="failed on teardown with &quot;{text}&quot;">{text}</error>',
            "error": f'<error message="{message or text}">{text}</error>',
            "skipped": f'<skipped type="pytest.skip" message="{text}">{text}</skipped>'}[outcome]
    return f'<testcase classname="{classname}" name="{name}" time="0.1">{body}</testcase>'


def suite(cases, counts=None):
    outcomes = [c[1] if len(c) > 1 else "passed" for c in cases]
    tests = len(cases)
    failures = outcomes.count("failed")
    errors = sum(o in ("setup_error", "teardown_error", "error") for o in outcomes)
    skipped = outcomes.count("skipped")
    tests, failures, errors, skipped = counts or (tests, failures, errors, skipped)
    inner = "".join(case(*c) for c in cases)
    return (f'<testsuite name="pytest" errors="{errors}" failures="{failures}" skipped="{skipped}" '
            f'tests="{tests}" time="1.0">{inner}</testsuite>')


def report(tmp_path, xml, name="r.xml"):
    path = tmp_path / name
    path.write_text(xml, encoding="utf-8")
    return ci.read(path, [MOD])


def doc(*suites):
    return '<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">' + "".join(suites) + "</testsuites>"


INTENDED = {A: ("failed", "S4-MARK")}


def test_a_genuine_detection_and_a_clean_baseline_are_accepted(tmp_path):
    clean = report(tmp_path, doc(suite([(A,), (B,), (C,)])))
    assert clean["valid"] and ci.baseline_ok(clean, 0, BASELINE)["ok"]
    mutant = report(tmp_path, doc(suite([(A, "failed", "AssertionError: S4-MARK"), (B,), (C,)])))
    assert ci.attribute(mutant, 1, BASELINE, INTENDED)["detected"]
    # A declared setup error with its marker (a migration the mutant made refuse, say) is attributable.
    setup = report(tmp_path, doc(suite([(A, "setup_error", "KL099 refused"), (B,), (C,)])))
    assert ci.attribute(setup, 1, BASELINE, {A: ("setup_error", "KL099")})["detected"]


def test_codex_false_successes_are_rejected(tmp_path):
    # 1. An intended identity missing, next to an unrelated setup error.
    missing = report(tmp_path, doc(suite([(B, "setup_error", "connection refused"), (C,)])))
    result = ci.attribute(missing, 1, BASELINE, INTENDED)
    assert not result["detected"] and result["intended"][A]["observed"] == "not_run"
    # 2. An unqualified setup error alone, at the intended identity (declared as a call failure).
    alone = report(tmp_path, doc(suite([(A, "setup_error", "connection refused"), (B,), (C,)])))
    assert not ci.attribute(alone, 1, BASELINE, INTENDED)["detected"]
    # ... and declared as a setup error, but without its marker: not attributable to the mechanism.
    assert not ci.attribute(alone, 1, BASELINE, {A: ("setup_error", "KL099")})["detected"]
    # 3. A generic error (not a failure of the call) at the intended identity.
    generic = report(tmp_path, doc(suite([(A, "error", "S4-MARK internal error"), (B,), (C,)])))
    assert not ci.attribute(generic, 1, BASELINE, INTENDED)["detected"]
    # 4. A failure without the declared marker (it failed for another reason).
    other = report(tmp_path, doc(suite([(A, "failed", "AssertionError: something else"), (B,), (C,)])))
    assert not ci.attribute(other, 1, BASELINE, INTENDED)["detected"]
    # 5. A duplicate: the failing copy must not hide a passing one (nor the reverse), and the count is checked.
    duplicated = report(tmp_path, doc(suite([(A, "failed", "S4-MARK"), (A,), (B,), (C,)])))
    assert not ci.attribute(duplicated, 1, BASELINE, INTENDED)["detected"]
    assert not ci.baseline_ok(report(tmp_path, doc(suite([(A,), (A,), (B,)]))), 0, BASELINE)["ok"]
    # 6. A count-only baseline: the same number of identities, but not the same identities.
    swapped = report(tmp_path, doc(suite([(A,), (B,), (MOD + "::test_d",)])))
    assert not ci.baseline_ok(swapped, 0, BASELINE)["ok"]


def test_every_other_way_a_run_can_be_wrong_is_rejected(tmp_path):
    good = [(A, "failed", "S4-MARK"), (B,), (C,)]
    assert not ci.attribute(report(tmp_path, doc(suite(good))), 0, BASELINE, INTENDED)["detected"], "S4-ORACLE-EXIT"
    assert not ci.attribute(report(tmp_path, doc(suite(good))), 2, BASELINE, INTENDED)["detected"]      # interrupted
    for broken in ([(A, "failed", "S4-MARK"), (B, "skipped", "x"), (C,)],
                   [(A, "failed", "S4-MARK"), (B, "teardown_error", "x"), (C,)],
                   [(A, "failed", "S4-MARK"), (B, "failed", "x"), (C,)],
                   [(A, "skipped", "S4-MARK"), (B,), (C,)],
                   [(A, "failed", "S4-MARK"), (B,), (C,), (MOD + "::test_unexpected",)]):
        assert not ci.attribute(report(tmp_path, doc(suite(broken))), 1, BASELINE, INTENDED)["detected"], broken
    assert not ci.baseline_ok(report(tmp_path, doc(suite([(A,), (B,), (C,)]))), 1, BASELINE)["ok"]
    assert not ci.baseline_ok(report(tmp_path, doc(suite([(A,), (B, "skipped", "x"), (C,)]))), 0, BASELINE)["ok"]
    with pytest.raises(ValueError):
        ci.attribute(report(tmp_path, doc(suite(good))), 1, BASELINE, {MOD + "::test_z": ("failed", "S4-MARK")})
    with pytest.raises(ValueError):
        ci.attribute(report(tmp_path, doc(suite(good))), 1, BASELINE, {A: ("error", "S4-MARK")})
    with pytest.raises(ValueError):
        ci.attribute(report(tmp_path, doc(suite(good))), 1, BASELINE, {A: ("failed", "")})


def test_malformed_reports_are_invalid_never_a_pass(tmp_path):
    rows = [(A,), (B,), (C,)]
    cases = {
        "report_missing": None,
        "report_unreadable": doc(suite(rows))[:-5],
        "root_not_testsuites": suite(rows),
        "report_without_cases": doc(),
        "suite_counts_disagree_with_cases": doc(suite(rows, counts=(2, 0, 0, 0))),
        "suite_counts_missing_or_invalid": doc(suite(rows).replace('tests="3"', 'tests="three"')),
        "case_outside_a_suite": doc(suite(rows)).replace("</testsuites>", case(MOD + "::test_e") + "</testsuites>"),
        "root_holds_other_than_suites": doc(suite(rows)).replace("</testsuites>", "<other/></testsuites>"),
        "case_outside_owned_modules": doc(suite([(A,), (B,), ("tests.test_other::test_c",)])),
        "case_identity_malformed": doc(suite([(A,), (B,), ("tests.test_m::helper",)])),
        "case_holds_unexpected_element": doc(suite(rows).replace('time="0.1"></testcase>',
                                                                 'time="0.1"><testcase classname="tests.test_m" '
                                                                 'name="test_f"/></testcase>', 1)),
        "suite_holds_unexpected_element": doc(suite(rows).replace("</testsuite>",
                                                                  "<testsuite name='n' tests='0' failures='0' "
                                                                  "errors='0' skipped='0'/></testsuite>")),
        "root_counts_disagree_with_cases": doc(suite(rows)).replace('name="pytest tests"',
                                                                    'name="pytest tests" tests="9"'),
    }
    for problem, xml in cases.items():
        path = tmp_path / f"{problem}.xml"
        if xml is not None:
            path.write_text(xml, encoding="utf-8")
        result = ci.read(path, [MOD])
        assert not result["valid"] and problem in result["problems"], (problem, result["problems"])
        assert not ci.baseline_ok(result, 0, BASELINE)["ok"]
        assert not ci.gate([result], BASELINE)["passed"]


def _gate_cli(tmp_path, xml, inventory):
    (tmp_path / "inventory.txt").write_bytes(("\n".join(sorted(inventory)) + "\n").encode())
    (tmp_path / "g.xml").write_text(xml, encoding="utf-8")
    done = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "gate", "--inventory",
                           str(tmp_path / "inventory.txt"), "--report", str(tmp_path / "g.xml"), "--owns", MOD,
                           "--out", str(tmp_path / "summary.json")], capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr, (tmp_path / "summary.json").read_text(encoding="utf-8")


def test_the_hosted_gate_is_exact_and_prints_no_fixture_data(tmp_path):
    code, output, written = _gate_cli(tmp_path, doc(suite([(A,), (B,), (C,)])), BASELINE)
    assert code == 0 and json.loads(written)["passed"]
    token = "s4tok" + secrets.token_hex(12)                    # fresh: in no pattern or list anywhere
    rows = [(A, "failed", f"AssertionError: {token}"), (B,), (MOD + f"::test_{token}",)]
    code, output, written = _gate_cli(tmp_path, doc(suite(rows)), BASELINE)
    summary = json.loads(written)
    assert code == 1 and not summary["passed"]
    assert token not in output and token not in written
    assert summary["missing"] == [C] and summary["not_passed"] == [A]
    assert summary["unexpected"] == ["digest:" + ci.digest(MOD + f"::test_{token}")]
    # Malformed input: rejected as such, never a pass, and still nothing of its content printed.
    code, output, written = _gate_cli(tmp_path, f"<testsuites><{token}", BASELINE)
    assert code == 1 and token not in output + written
    assert json.loads(written)["report_problems"] == ["report_unreadable"]
    # The inventory itself must be exact (sorted, unique, LF).
    (tmp_path / "inventory.txt").write_bytes(b"b\r\na\r\n")
    done = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "gate", "--inventory",
                           str(tmp_path / "inventory.txt"), "--report", str(tmp_path / "g.xml"), "--owns", MOD],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode != 0


def test_real_pytest_reports_are_read_and_classified_by_phase(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "__init__.py").write_text("", encoding="utf-8")
    (tests / "test_m.py").write_text(textwrap.dedent("""
        import pytest

        @pytest.fixture
        def broken():
            raise RuntimeError("S4-SETUP-MARK")

        @pytest.fixture
        def bad_teardown():
            yield
            raise RuntimeError("teardown")

        def test_a():
            assert 1 == 2, "S4-MARK"

        @pytest.mark.parametrize("p", ["x"])
        def test_b(p):
            pass

        def test_c(broken):
            pass

        def test_d(bad_teardown):
            pass

        def test_e():
            pytest.skip("not here")
        """), encoding="utf-8")
    done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "-o",
                           "junit_logging=no", "--junitxml", str(tmp_path / "real.xml"), "tests/test_m.py"],
                          cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert done.returncode == 1
    result = ci.read(tmp_path / "real.xml", [MOD])
    outcomes = {c["identity"]: c["outcome"] for c in result["cases"]}
    assert outcomes[A] == "failed" and outcomes[B] == "passed" and outcomes[C] == "setup_error"
    assert outcomes[MOD + "::test_e"] == "skipped"
    assert "teardown_error" in outcomes[MOD + "::test_d"]
    # pytest counts a passing test with a teardown error twice: never a valid report (never evidence).
    assert not result["valid"] and result["problems"] == ["suite_counts_disagree_with_cases"]
    # Without the teardown case the genuine report is valid, and the attribution reads the marker in the failure.
    (tests / "test_m.py").write_text((tests / "test_m.py").read_text(encoding="utf-8").replace(
        "def test_d(bad_teardown):\n    pass\n", ""), encoding="utf-8")
    subprocess.run([sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "-o", "junit_logging=no",
                    "--junitxml", str(tmp_path / "real2.xml"), "tests/test_m.py", "-k", "not test_e"],
                   cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    result = ci.read(tmp_path / "real2.xml", [MOD])
    assert result["valid"], result["problems"]
    baseline = {A, B, C}
    assert ci.attribute(result, 1, baseline, {A: ("failed", "S4-MARK"),
                                              C: ("setup_error", "S4-SETUP-MARK")})["detected"]
    assert not ci.attribute(result, 1, baseline, {A: ("failed", "S4-MARK")})["detected"]    # C's error: unrelated

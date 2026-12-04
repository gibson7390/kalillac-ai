"""The manifest scanner, the suite acceptance rules, JUnit reading and tool expectations (stdlib unittest)."""
from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import _junit  # noqa: E402
import catalogue  # noqa: E402
import evidence  # noqa: E402
import manifest  # noqa: E402
import run_tool  # noqa: E402


def scan(source: str) -> dict:
    return manifest.scan_source(textwrap.dedent(source), "tests/test_x.py")


class ScannerTest(unittest.TestCase):
    def test_functions_classes_and_parametrize_minimums(self):
        found = scan('''
            import pytest
            from helpers import test_shared
            CASES = [1, 2, 3]
            pytestmark = [pytest.mark.slow]

            @pytest.fixture
            def test_fixture_is_not_a_test(): ...

            def helper(): ...

            def test_plain(): ...

            async def test_async(): ...

            @pytest.mark.parametrize("a", [1, 2])
            @pytest.mark.parametrize("b", CASES)
            def test_product(a, b): ...

            @pytest.mark.parametrize("a", make_cases())
            def test_dynamic(a): ...

            @pytest.mark.parametrize("a", [])
            def test_empty(a): ...

            @pytest.mark.parametrize("a", [*CASES, 4])
            def test_starred(a): ...

            if True:
                def test_conditional(): ...

            if __name__ == "__main__":
                def test_main_only(): ...

            @pytest.mark.parametrize("p", ["x", "y"])
            class TestGroup:
                def test_one(self): ...

                @pytest.mark.parametrize("q", (1, 2, 3))
                def test_two(self, q): ...

                class TestNested:
                    def test_inner(self): ...

            class TestBase:
                def test_inherited(self): ...
                def test_overridden(self): ...

            class TestChild(TestBase):
                def test_overridden(self): ...
                def test_own(self): ...

            class TestWithInit:
                def __init__(self): ...
                def test_never(self): ...

            class TestDisabled:
                __test__ = False
                def test_never(self): ...

            class NotATestClass:
                def test_never(self): ...

            class Legacy(unittest.TestCase):
                def test_legacy(self): ...

            def test_plain(): ...
        ''')
        p = "tests/test_x.py::"
        self.assertEqual(found, {
            p + "test_shared": 1, p + "test_async": 1, p + "test_product": 6, p + "test_dynamic": 1,
            p + "test_empty": 1, p + "test_starred": 1, p + "test_conditional": 1,
            p + "TestGroup::test_one": 2, p + "TestGroup::test_two": 6, p + "TestGroup::TestNested::test_inner": 2,
            p + "TestBase::test_inherited": 1, p + "TestBase::test_overridden": 1,
            p + "TestChild::test_inherited": 1, p + "TestChild::test_overridden": 1, p + "TestChild::test_own": 1,
            p + "Legacy::test_legacy": 1, p + "test_plain": 1})

    def test_module_pytestmark_parametrize_multiplies_everything(self):
        found = scan('''
            import pytest
            pytestmark = pytest.mark.parametrize("backend", ["sqlite", "postgres"])
            def test_a(backend): ...
            class TestB:
                def test_c(self, backend): ...
        ''')
        self.assertEqual(found, {"tests/test_x.py::test_a": 2, "tests/test_x.py::TestB::test_c": 2})

    def test_an_unresolvable_base_class_is_an_error_not_a_guess(self):
        with self.assertRaises(manifest.ScanError):
            scan('''
                from elsewhere import Mixin
                class TestThing(Mixin):
                    def test_a(self): ...
            ''')

    def test_a_syntax_error_is_reported(self):
        with self.assertRaises(manifest.ScanError):
            scan("def test_(:\n")

    def test_manifest_round_trip_and_digest_ignore_line_endings(self):
        text = "# c\nfile tests/test_x.py\ndeselect tests/test_x.py::test_b\ncase tests/test_x.py::test_a 3\n"
        parsed = manifest.parse(text)
        self.assertEqual(parsed, {"files": ["tests/test_x.py"], "deselect": ["tests/test_x.py::test_b"],
                                  "cases": {"tests/test_x.py::test_a": 3}})
        self.assertEqual(manifest.digest(text.encode()), manifest.digest(text.replace("\n", "\r\n").encode()))
        for bad in ("case tests/test_x.py::test_a 0\nfile f\n", "bogus\n", "file tests/test_x.py\n"):
            with self.assertRaises(ValueError):
                manifest.parse(bad)

    def test_every_committed_manifest_parses_and_names_its_suite(self):
        self.assertEqual({p.stem for p in manifest.MANIFESTS.glob("*.txt")}, set(catalogue.SUITES))
        for name in catalogue.SUITES:
            parsed, dig = manifest.load(name)
            self.assertTrue(parsed["cases"], name)
            self.assertEqual(len(dig["sha256"]), 64)

    def test_the_new_acceptance_files_are_mandatory_and_never_skippable(self):
        listed = {nid.split("::")[0] for name in catalogue.SUITES for nid in manifest.load(name)[0]["cases"]}
        for rel in catalogue.REQUIRED_FILES:
            self.assertIn(rel, listed)
            self.assertIn(rel, catalogue.NO_SKIP_FILES)


MANIFEST = {"files": ["tests/test_x.py"], "deselect": [],
            "cases": {"tests/test_x.py::test_a": 1, "tests/test_x.py::test_p": 2}}
SUITE = "admin-privileges"                                           # a no-skip suite
SKIPPABLE = "postgres-shard-1"                                       # skips allowed when allowlisted


def _run(exit_code=0, **extra):
    env = dict(catalogue.SUITES[SUITE].env)
    run = {"files": ["tests/test_x.py"], "deselect": [], "missing_paths": [], "environment": env,
           "environment_problems": [], "initial": {"exit": exit_code, "exit_category": "x", "timed_out": False}}
    run.update(extra)
    return run


JUNIT_OK = {"readable": True, "consistent": True, "problem": None}
GOOD = [["tests/test_x.py::test_a", "", "passed", 0.1], ["tests/test_x.py::test_p", "[1]", "passed", 0.1],
        ["tests/test_x.py::test_p", "[2]", "passed", 0.1]]


class VerificationTest(unittest.TestCase):
    def verify(self, cases, run=None, junit=JUNIT_OK, suite=SUITE, allow=None, parsed=MANIFEST):
        return evidence.verify_suite(suite, parsed, cases, _run() if run is None else run, junit, allow or {})

    def test_the_complete_run_is_accepted(self):
        v = self.verify(GOOD)
        self.assertTrue(v["accepted"], v["problems"])

    def test_a_passing_subset_is_never_complete(self):
        self.assertIn("tests/test_x.py::test_a", self.verify(GOOD[1:])["missing"])
        v = self.verify(GOOD[:2])
        self.assertEqual(v["under_count"], [["tests/test_x.py::test_p", 1, 2]])
        self.assertFalse(v["accepted"])

    def test_unexpected_tests_and_collection_errors_fail(self):
        v = self.verify(GOOD + [["tests/test_x.py::test_new", "", "passed", 0.1]])
        self.assertEqual(v["unexpected"], ["tests/test_x.py::test_new"])
        v = self.verify(GOOD + [["tests/test_y.py", "", "error", 0.0]])
        self.assertEqual(v["collection_errors"], ["tests/test_y.py"])
        self.assertFalse(v["accepted"])

    def test_empty_runs_bad_exits_and_unreadable_reports_fail(self):
        self.assertFalse(self.verify([])["accepted"])
        for code in (1, 2, 3, 4, 5, 124):
            self.assertFalse(self.verify(GOOD, run=_run(code))["accepted"], code)
        self.assertFalse(self.verify(GOOD, run=None or {})["accepted"])
        self.assertFalse(evidence.verify_suite(SUITE, MANIFEST, GOOD, None, JUNIT_OK, {})["accepted"])
        self.assertFalse(self.verify(GOOD, junit={"readable": False, "problem": "report-missing"})["accepted"])
        self.assertFalse(self.verify(GOOD, junit={"readable": True, "consistent": False})["accepted"])
        self.assertFalse(evidence.verify_suite(SUITE, None, GOOD, _run(), JUNIT_OK, {})["accepted"])

    def test_failures_errors_wrong_selection_and_environment_fail(self):
        self.assertFalse(self.verify([GOOD[0], GOOD[1], ["tests/test_x.py::test_p", "[2]", "failed", 0]])["accepted"])
        self.assertFalse(self.verify([GOOD[0], GOOD[1], ["tests/test_x.py::test_p", "[2]", "error", 0]])["accepted"])
        self.assertFalse(self.verify(GOOD, run=_run(files=["tests/test_other.py"]))["accepted"])
        self.assertFalse(self.verify(GOOD, run=_run(environment={}))["accepted"])
        self.assertFalse(self.verify(GOOD, run=_run(missing_paths=["tests/test_x.py"]))["accepted"])

    def test_skips_need_an_allowlist_entry_and_never_pass_in_no_skip_suites(self):
        skipped = [GOOD[0], GOOD[1], ["tests/test_x.py::test_p", "[2]", "skipped", 0]]
        allow = {"tests/test_x.py::test_p[2]": "a written justification of thirty characters"}
        self.assertFalse(self.verify(skipped, allow=allow)["accepted"])                  # no-skip suite
        run = _run(environment=dict(catalogue.SUITES[SKIPPABLE].env))
        self.assertFalse(self.verify(skipped, run=run, suite=SKIPPABLE)["accepted"])     # not allowlisted
        self.assertTrue(self.verify(skipped, run=run, suite=SKIPPABLE, allow=allow)["accepted"])
        mandatory = {"files": ["tests/test_x.py"], "deselect": [],
                     "cases": {"tests/test_billing_deadlines.py::test_a": 1}}
        v = evidence.verify_suite(SKIPPABLE, mandatory, [["tests/test_billing_deadlines.py::test_a", "", "skipped",
                                                           0]], {**run, "files": ["tests/test_x.py"]}, JUNIT_OK,
                                  {"tests/test_billing_deadlines.py::test_a": "x" * 40})
        self.assertFalse(v["accepted"])                                                   # mandatory file

    def test_the_committed_skip_allowlist_is_valid(self):
        evidence.load_skip_allowlist()


def _write(directory: Path, text: str) -> Path:
    path = directory / "r.xml"
    path.write_text(text, encoding="utf-8")
    return path


class JUnitTest(unittest.TestCase):
    def test_ids_outcomes_collection_errors_and_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), '<testsuites><testsuite tests="3" failures="1" errors="1" skipped="0">'
                          '<testcase classname="tests.test_a.TestK" name="test_x[1-2]" time="0.25"/>'
                          '<testcase classname="tests.test_a" name="test_y"><failure message="m" type="E"/></testcase>'
                          '<testcase classname="" name="tests.test_b"><error message="boom"/></testcase>'
                          '</testsuite></testsuites>')
            report = _junit.parse(path)
            self.assertTrue(report["readable"] and report["consistent"])
            self.assertEqual(set(report["cases"]), {"tests/test_a.py::TestK::test_x[1-2]", "tests/test_a.py::test_y",
                                                    "tests/test_b.py"})
            self.assertEqual(report["cases"]["tests/test_b.py"]["outcome"], "error")
            bad = _write(Path(tmp), '<testsuite tests="5" failures="0" errors="0" skipped="0">'
                         '<testcase classname="tests.test_a" name="test_y"/></testsuite>')
            self.assertFalse(_junit.parse(bad)["consistent"])
            self.assertEqual(_junit.parse(Path(tmp) / "absent.xml")["problem"], "report-missing")
            self.assertEqual(_junit.parse(_write(Path(tmp), "<x/>"))["problem"], "report-not-junit")
            self.assertEqual(_junit.parse(_write(Path(tmp), "<testsuite"))["problem"], "report-unreadable")

    def test_base_and_parameter_parts(self):
        self.assertEqual(_junit.base_id("tests/a.py::T::test_x[a::b[c]]"), "tests/a.py::T::test_x")
        self.assertEqual(_junit.param_part("tests/a.py::T::test_x[a::b[c]]"), "[a::b[c]]")
        self.assertEqual(_junit.base_id("tests/a.py::test_x[p]"), "tests/a.py::test_x")
        self.assertEqual(_junit.param_part("tests/a.py::test_x[p]"), "[p]")
        self.assertEqual(_junit.param_part("tests/a.py::test_x"), "")


class ToolTest(unittest.TestCase):
    def test_expectations(self):
        line = {"kind": "line", "where": "last", "line": "RESULT: 14/14 checks passed"}
        self.assertTrue(run_tool.evaluate(line, 0, "x\nRESULT: 14/14 checks passed\n\n")[0])
        self.assertFalse(run_tool.evaluate(line, 0, "RESULT: 14/14 checks passed\nmore\n")[0])
        self.assertFalse(run_tool.evaluate(line, 1, "RESULT: 14/14 checks passed\n")[0])
        anywhere = dict(line, where="any")
        self.assertTrue(run_tool.evaluate(anywhere, 0, "RESULT: 14/14 checks passed\nmore\n")[0])
        js = {"kind": "json-last-line", "equals": {"tests": 27, "failures": 0}, "truthy": ["synthetic_only"]}
        self.assertTrue(run_tool.evaluate(js, 0, '{"tests": 27, "failures": 0, "synthetic_only": true}\n')[0])
        self.assertFalse(run_tool.evaluate(js, 0, '{"tests": 26, "failures": 0, "synthetic_only": true}\n')[0])
        self.assertFalse(run_tool.evaluate(js, 0, '{"tests": 27, "failures": false, "synthetic_only": true}\n')[0])
        self.assertFalse(run_tool.evaluate(js, 0, '{"tests": 27, "failures": 0}\n')[0])
        self.assertFalse(run_tool.evaluate(js, 0, "not json\n")[0])
        self.assertTrue(run_tool.evaluate({"kind": "exit0"}, 0, "")[0])


if __name__ == "__main__":
    unittest.main()

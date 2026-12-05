"""The production commercial preflight (commercialcheck.py): its result line and that it fails closed.

    python -m pytest deploy/release/tests/test_commercialcheck.py -v

No database is reached: the catalog mode is shown to refuse when the release's modules or settings are absent, and
the application mode to refuse a process environment that is not bound to the release and deployment. The checks
against a real database run in the hosted schema rehearsal and on staging.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parents[1]
TOOL = HERE / "commercialcheck.py"
RELEASE = "b" * 40


def run(*args, cwd=None, env=None):
    done = subprocess.run([sys.executable, "-I", "-B", str(TOOL), *args], capture_output=True, text=True,
                          timeout=120, cwd=cwd, env=env)
    lines = done.stdout.strip().splitlines()
    return done.returncode, (lines[-1] if lines else "")


@pytest.mark.parametrize("args", [[], ["nonsense"], ["imports", sys.executable], ["catalog", sys.executable],
                                  ["app", "1", sys.executable, "."]])
def test_a_wrong_invocation_is_a_usage_failure(args):
    assert run(*args) == (2, "COMMERCIAL_CHECK_FAILED usage")


def test_present_runtime_modules_pass_and_a_missing_one_names_itself(tmp_path):
    assert run("imports", sys.executable, str(tmp_path), "json", "hashlib") == (0, "COMMERCIAL_CHECK_OK imports json hashlib")
    code, line = run("imports", sys.executable, str(tmp_path), "json", "kalillac_no_such_module")
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED imports missing: kalillac_no_such_module"


def test_the_catalog_check_fails_closed_without_the_release(tmp_path):
    code, line = run("catalog", sys.executable, str(tmp_path))
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED catalog import: ModuleNotFoundError"


def test_no_value_or_exception_text_is_printed(tmp_path):
    secret = "postgresql://user:hunter2@db/kalillac"
    env = dict(os.environ, KALILLAC_DATABASE_URL=secret)
    code, line = run("catalog", sys.executable, str(tmp_path), env=env)
    assert code == 1 and "hunter2" not in line


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_the_application_check_refuses_a_process_not_bound_to_this_release(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                               env={"KALILLAC_RELEASE_SHA": "c" * 40, "KALILLAC_DEPLOYMENT_ID": "prod-1"})
    try:
        code, line = run("app", str(process.pid), sys.executable, str(tmp_path), RELEASE, "prod-1")
        assert code == 1 and line == "COMMERCIAL_CHECK_FAILED app KALILLAC_RELEASE_SHA is not this release"
    finally:
        process.kill()
        process.wait()

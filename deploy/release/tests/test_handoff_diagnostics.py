"""The activated handoff's exported diagnostics: the gate's own diagnose() (activated-restore-handoff.sh) and the
fixture probe's handoff allowlist, run on a handoff log shaped like r7's (hosted run 48729755431), which exported only
"rebind dry run" and so could not name the failing step. Every outcome line of the remaining handoff is exported as a
fixed identifier or a sentence cut before any path, URL, credential or row."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GATE = HERE / "activated-restore-handoff.sh"
PROBE = HERE / "activated-restore-fixture.py"
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="GNU bash, grep and sed")

LOG = """\
[06:38:40Z] registration rebind (check): REGISTRATION_REBIND_READY
[06:38:40Z] registration rebind (apply): REFUSED: the rebind authorization names another recovery_deployment
[06:38:42Z] registration V2's JSON credential holds the new password of kalillac_registration, issued for recovery deployment hosted-activated-recovery
[06:38:41Z] traffic fence on: connections from khedge_1 to port 38001 are refused until verification
[06:38:43Z] LOGIN restored for [kalillac_app kalillac_registration] with new passwords, behind the traffic fence
refused: KALILLAC_DEPLOYMENT_ID must name the recovery deployment, not the restored binding's (a rebind of this deployment is resumed only with its own operator record)
{"secret": "row data never exported"}
failed: S could not log in through the application path; S and P are NOLOGIN again
refused: the administrative connection postgresql+psycopg://fixture_admin:hunter2@/db?host=/run/x is wrong
unexpected_error OperationalError
ERROR: the rebind dry run did not pass
ERROR: the outstanding obligations could not be listed (see /run/kalillac-activated-handoff.x/rollbacks/s.txt)
RESTORE_HANDOFF_HALTED_UNVERIFIED in phase rebind (line 650)
  NOT ESTABLISHED: v1_refence v1_latch_read
  halt step traffic_fence ok
  halt step v1_refence failed exit_1
  halt check service_inactive verified
"""

EXPECTED = [
    "ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind (check)",
    "ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind (apply)",
    "ACTIVATED_HANDOFF_DIAGNOSTIC issued for recovery deployment",
    "ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind apply REFUSED - the rebind authorization names another "
    "recovery_deployment",
    "ACTIVATED_HANDOFF_DIAGNOSTIC traffic fence on:",
    "ACTIVATED_HANDOFF_DIAGNOSTIC LOGIN restored",
    "ACTIVATED_HANDOFF_DIAGNOSTIC rebind dry run",
    "ACTIVATED_HANDOFF_DIAGNOSTIC outstanding obligations",
    "ACTIVATED_HANDOFF_DIAGNOSTIC RESTORE_HANDOFF_HALTED_UNVERIFIED in phase rebind (line 650)",
    "ACTIVATED_HANDOFF_DIAGNOSTIC NOT ESTABLISHED: v1_refence v1_latch_read",
    "ACTIVATED_HANDOFF_DIAGNOSTIC halt step traffic_fence ok",
    "ACTIVATED_HANDOFF_DIAGNOSTIC halt step v1_refence failed exit_1",
    "ACTIVATED_HANDOFF_DIAGNOSTIC halt check service_inactive verified",
    "ACTIVATED_HANDOFF_DIAGNOSTIC tool refused - KALILLAC_DEPLOYMENT_ID must name the recovery deployment, not the "
    "restored binding's (a rebind of this deployment is resumed only with its own operator record)",
    "ACTIVATED_HANDOFF_DIAGNOSTIC tool failed - S could not log in through the application path; S and P are NOLOGIN "
    "again",
    "ACTIVATED_HANDOFF_DIAGNOSTIC tool refused - the administrative connection postgresql",
    "ACTIVATED_HANDOFF_DIAGNOSTIC tool unexpected_error OperationalError",
    "ACTIVATED_HANDOFF_DIAGNOSTIC error the rebind dry run did not pass",
    "ACTIVATED_HANDOFF_DIAGNOSTIC error the outstanding obligations could not be listed (see ",
]


def _gate_diagnose(log: Path) -> list[str]:
    text = GATE.read_text()
    function = re.search(r"^diagnose\(\) \{\n.*?^\}\n", text, re.M | re.S).group(0)
    script = "set -euo pipefail\n" + function + 'diagnose "$1"\n'
    result = subprocess.run(["bash", "-c", script, "diagnose", str(log)], capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


def test_the_remaining_handoff_outcome_is_exported_without_secrets_or_paths(tmp_path, capsys):
    log = tmp_path / "signed.log"
    log.write_text(LOG)
    lines = _gate_diagnose(log)
    assert sorted(lines) == sorted(EXPECTED)
    joined = "\n".join(lines)
    for leak in ("hunter2", "fixture_admin", "/run/", "row data", "khedge_1", "38001", "@"):
        assert leak not in joined
    spec = importlib.util.spec_from_file_location("activated_restore_fixture_probe", PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    handoff = tmp_path / "activated-handoff.log"
    handoff.write_text(joined + "\nACTIVATED_HANDOFF_DIAGNOSTIC tool refused - /etc/shadow\n"
                       "ACTIVATED_HANDOFF_DIAGNOSTIC error x:y@z\n")
    probe.diagnose(str(handoff), "handoff")
    assert sorted(capsys.readouterr().out.splitlines()) == sorted(EXPECTED)     # the forged lines are not exported


def test_an_empty_or_clean_log_exports_nothing_and_never_fails(tmp_path):
    log = tmp_path / "clean.log"
    log.write_text("[06:38:40Z] Preflight passed\n")
    assert _gate_diagnose(log) == []

"""The activated handoff's exported diagnostics: the gate's diagnose() (activated-restore-handoff.sh and
activated-second-recovery.sh) and the fixture probe's publication filter (activated-restore-fixture.py handoff).

Only fixed classifications are exported: every word comes from the probe's vocabularies, chosen by matching the
log. Nothing a child process printed is copied, so an opaque value planted in any message family (a URL-safe
token, as a password could be) survives neither filter (r9 independent acceptance, finding 2)."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GATES = (HERE / "activated-restore-handoff.sh", HERE / "activated-second-recovery.sh")
PROBE = HERE / "activated-restore-fixture.py"
HANDOFF = HERE.parent / "restore-handoff.sh"
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="GNU bash")

spec = importlib.util.spec_from_file_location("activated_restore_fixture_probe", PROBE)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

# Opaque synthetic values only: no real credential exists here. The second fits every lower-case identifier slot.
SECRETS = ("kQ7-x_Z9pLm2vT4wR8sY1u", "zzopaquesyntheticvalue")
TOKEN, WORD = SECRETS

LOG = """\
[06:38:40Z] registration rebind (check): REGISTRATION_REBIND_READY
[06:38:40Z] registration rebind (apply): REFUSED: the rebind authorization names another recovery_deployment
[06:38:42Z] registration V2's JSON credential holds the new password, issued for recovery deployment hosted-1
[06:38:41Z] traffic fence on: connections from khedge_1 to port 38001 are refused until verification
[06:38:43Z] LOGIN restored for [kalillac_app kalillac_registration] with new passwords, behind the traffic fence
refused: KALILLAC_DEPLOYMENT_ID must name the recovery deployment (resumed only with its own operator record)
{"secret": "row data never exported"}
failed: S could not log in through the application path; S and P are NOLOGIN again
unexpected_error OperationalError
ERROR: the rebind dry run did not pass
RESTORE_HANDOFF_HALTED_UNVERIFIED in phase rebind (line 650)
  NOT ESTABLISHED: v1_refence v1_latch_read
  halt step edge_fence_on ok
  halt step v1_refence failed exit_1
  halt check service_stopped verified
  halt step transient_unit_stop ok kalillac-v1-transition-cc15862f-x-rebind.service
"""

EXPECTED = [
    "progress registration rebind (check)",
    "progress traffic fence on:",
    "progress LOGIN restored",
    "progress rebind dry run",
    "progress registration rebind (apply)",
    "progress issued for recovery deployment",
    "registration rebind apply REFUSED reason=authorization_names_another_recovery_deployment",
    "tool refused class=operator_record",
    "tool failed class=service_login",
    "tool unexpected_error OperationalError",
    "error class=v1_rebind_dry_run",
    "halted_unverified phase=rebind",
    "not_established v1_refence v1_latch_read",
    "halt step edge_fence_on ok",
    "halt step v1_refence failed exit_1",
    "halt check service_stopped verified",
    "halt step transient_unit_stop ok unit",
]

# One line per message family, each carrying the planted values in its free-text or identifier position.
PLANTED = {
    "halted": f"RESTORE_HANDOFF_HALTED in phase {WORD} (line 9)",
    "not_established": f"  NOT ESTABLISHED: v1_refence {WORD}",
    "halt_name": f"  halt step {WORD} failed nft_refused",
    "halt_reason": f"  halt check database_fence unverified {WORD}",
    "halt_typed_reason": f"  halt check service_stopped unverified active_state={WORD}",
    "halt_unit": f"  halt step transient_unit_stop failed kalillac-{TOKEN}.service",
    "tool_refused": f"refused: postgresql+psycopg://fixture_admin:{TOKEN}@/db?host=/run/x and {WORD}",
    "tool_failed": f"failed: the password {TOKEN} was refused ({WORD})",
    "tool_rolled_back": f"failed and rolled back: {TOKEN} {WORD}",
    "unexpected_error": f"unexpected_error {TOKEN}",
    "unexpected_error_word": f"unexpected_error {WORD}",
    "rebind_refused": f"[06:38:40Z] registration rebind (check): REFUSED: the endpoint {TOKEN} {WORD} is wrong",
    "rebind_field": f"[06:38:40Z] registration rebind (apply): FAILED: the rebind authorization names another {WORD}",
    "error": f"ERROR: the traffic fence could not be set for {TOKEN} ({WORD})",
}


def _gate_diagnose(gate: Path, log: Path) -> list[str]:
    text = gate.read_text()
    function = re.search(r"^diagnose\(\) \{.*?\}\n", text, re.M | re.S).group(0)
    script = f"set -euo pipefail\nhelper={PROBE}\n" + function + 'diagnose "$1"\n'
    result = subprocess.run(["bash", "-c", script, "diagnose", str(log)], capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


def _published(tmp_path: Path, lines: list[str], capsys) -> list[str]:
    log = tmp_path / "activated-handoff.log"
    log.write_text("\n".join(lines) + "\n")
    capsys.readouterr()
    probe.diagnose(str(log), "handoff")
    return capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("gate", GATES, ids=lambda g: g.name)
def test_the_handoff_outcome_is_exported_as_fixed_classifications(gate, tmp_path, capsys):
    log = tmp_path / "signed.log"
    log.write_text(LOG)
    lines = _gate_diagnose(gate, log)
    assert lines == [f"ACTIVATED_HANDOFF_DIAGNOSTIC {line}" for line in EXPECTED]
    assert _published(tmp_path, lines, capsys) == lines           # every classification passes publication
    for leak in ("fixture_admin", "/run/", "row data", "khedge_1", "38001", "hosted-1", "@", "transition-cc15862f"):
        assert leak not in "\n".join(lines)


@pytest.mark.parametrize("family", sorted(PLANTED))
def test_a_planted_value_survives_neither_filter(family, tmp_path, capsys):
    log = tmp_path / "planted.log"
    log.write_text(PLANTED[family] + "\n")
    lines = _gate_diagnose(GATES[0], log)
    assert lines                                                    # still classified, never silently dropped
    published = _published(tmp_path, lines, capsys)
    assert published == lines
    for secret in SECRETS:
        assert secret not in lines[0] and secret not in "\n".join(published)


FORGED = [
    f"ACTIVATED_HANDOFF_FAILED stage={WORD} line=1",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC progress {TOKEN}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC halted phase={WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC not_established {WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC halt step {WORD} ok",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC halt check edge_fence unverified {WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC halt check service_stopped unverified active_state={WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC tool refused class={WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC tool refused - {TOKEN}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC tool unexpected_error {TOKEN}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind check REFUSED reason={WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind check REFUSED reason=authorization_names_another_{WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind apply REFUSED - the endpoint {TOKEN}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC error class={WORD}",
    f"ACTIVATED_HANDOFF_DIAGNOSTIC error the rebind dry run did not pass {TOKEN}",
    f"{TOKEN}",
]


def test_forged_lines_carrying_a_planted_value_are_not_published(tmp_path, capsys):
    assert _published(tmp_path, FORGED, capsys) == []


@pytest.mark.parametrize("gate", GATES, ids=lambda g: g.name)
def test_an_empty_or_clean_log_exports_nothing_and_never_fails(gate, tmp_path):
    log = tmp_path / "clean.log"
    log.write_text("[06:38:40Z] Preflight passed\n")
    assert _gate_diagnose(gate, log) == []


def test_the_vocabularies_cover_what_the_production_handoff_prints():
    text = HANDOFF.read_text()
    assert set(re.findall(r"halt_note (?:step|check) ([a-z0-9_]+)", text)) <= set(probe.HALT_NAMES)
    assert set(re.findall(r"\bPHASE=([a-z_]+)", text)) <= set(probe.PHASES)
    literal = set(re.findall(r"halt_note (?:step|check) [a-z0-9_]+ [a-z]+ ([a-z_]+)$", text, re.M))
    assert literal <= set(probe.HALT_REASONS)
    sys.path.insert(0, str(HERE.parent))
    import registration_rebind
    assert tuple(registration_rebind.AUTH_FIELDS) == probe.AUTH_FIELDS

"""The activated recovery fixture's sequence (r9 independent acceptance, finding 3), checked before a hosted run:
the signed D1 -> D2 handoff halted after the V1 rebind committed, refused to another deployment, continued by the
same deployment through an interrupted publication; D2's own point taken before the clone phase; D3 restored onto a
fresh, independently custodied target after it; and every marker the workflow requires actually printed."""
from __future__ import annotations

import importlib.util
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURE = (HERE / "activated-restore-fixture.sh").read_text()
GATE = (HERE / "activated-restore-handoff.sh").read_text()
SECOND = (HERE / "activated-second-recovery.sh").read_text()
WORKFLOW = (HERE.parents[2] / ".github/workflows/deploy-tooling-verification.yml").read_text()
spec = importlib.util.spec_from_file_location("activated_restore_fixture_probe", HERE / "activated-restore-fixture.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def _order(text, *needles):
    positions = [text.index(needle) for needle in needles]
    for (before, a), (after, b) in zip(zip(needles, positions), list(zip(needles, positions))[1:]):
        assert a < b, f"{after!r} does not follow {before!r}"


def test_the_first_recovery_halts_after_v1_commits_and_the_same_deployment_continues():
    _order(GATE, "stage=unsigned", "stage=untrusted-temporary", "stage=outstanding-obligations",
           "stage=interrupted-after-v1", "coproc HOLD", 'handoff "$fixture/authorization" >"$logdir/interrupted.log"',
           'kill "$holder"\nwait "$holder"', "RESTORE_HANDOFF_HALTED in phase started", 'v1_rebound=$recovery $2',
           "halt step v1_refence ok", "ACTIVATED_HANDOFF_HALTED_AFTER_V1_COMMIT",
           "stage=other-deployment", 'DEPLOYMENT_ID=$recovery-other', "RESTORE_HANDOFF_HALTED in phase preflight",
           "ACTIVATED_HANDOFF_OTHER_DEPLOYMENT_CONTINUATION_REFUSED_UNCHANGED",
           "stage=continuation", 'ln -- "$protected/$final" "$protected/$temporary"',
           'handoff "$fixture/authorization" >"$logdir/signed.log"', "a halted handoff's qualification is continued",
           "ACTIVATED_HANDOFF_SAME_DEPLOYMENT_CONTINUATION_PASS", "stage=evidence",
           "ACTIVATED_HANDOFF_RECOVERY_DEPLOYMENT_PASS",
           "'ACTIVATED_HANDOFF_SIGNED_SYSTEMD_EDGE_AND_REGISTRATION_PASS' 'KALILLAC_RESTORE_HANDOFF_COMPLETE'")
    assert '"$helper" interrupt' not in GATE      # no publication is seeded before V1 moves to the new deployment


def test_the_second_recovery_is_d2s_own_point_on_a_fresh_custodied_target():
    _order(FIXTURE, "fixture_step activated-handoff", "mark second-recovery-point", 'fixture_step d2-stop-app',
           '"$recovery_deployment" "$point3"', "fixture_step d2-recovery-create d2_authorized",
           'chown -R "$rec:$rec" "$collection2"', "fixture_step d2-recovery-inspect dr inspect",
           "ACTIVATED_SECOND_RECOVERY_POINT_PASS", "mark physical-cluster-substitution",
           "ACTIVATED_HANDOFF_COLD_CLONE_REFUSED", "mark retire-d2-service", "fixture_step d2-service-stop",
           "fixture_step d2-service-inactive", 'rm -f -- "/run/systemd/system/$service"',
           "fixture_step d2-service-retire-reload", "fixture_step d2-service-retired", "ACTIVATED_D2_SERVICE_RETIRED",
           "mark second-recovery-target", "postgres-init-target3",
           "recovery-register-target3", "recovery-restore-d2-point", "target3-custody take_custody",
           "ACTIVATED_SECOND_RECOVERY_TARGET_CUSTODY_PASS", '"$third_deployment" target3 3',
           "fixture_step install-second-application-unit", "fixture_step systemd-load-second-unit",
           "credential_step second-credential-residue", "credential_step second-credential-loaders",
           "fixture_step second-credential-preflight packaged", "fixture_step credential-decoy-load",
           "credential_step credential-decoy-loaders", "credential-decoy-refused.log",
           "fixture_step credential-decoy-unload", "credential_step second-credential-residue-final",
           "credential_step second-credential-loaders-final", "fixture_step second-credential-preflight-final",
           "ACTIVATED_SECOND_RECOVERY_CREDENTIAL_PREFLIGHT_PASS",
           "fixture_step second-recovery-handoff", "ACTIVATED_RESTORE_QUALIFICATION_PASS")
    # D2's unit is gone before D3's is installed; nothing after the retirement installs or starts D2's service again.
    after = FIXTURE[FIXTURE.index("fixture_step d2-service-retired"):]
    assert 'systemctl start "$service"' not in after and '"/run/systemd/system/$service"' not in after
    assert FIXTURE.rstrip().endswith("printf '%s\\n' ACTIVATED_RESTORE_QUALIFICATION_PASS")
    # Every D3 credential, URL and authorization names target3 and D3, never D2's target.
    d3 = FIXTURE[FIXTURE.index("mark second-recovery-target"):]
    assert '"$fixture/operator/target-' not in d3 and '"$target/' not in d3
    _order(SECOND, "stage=second-reused-authorization", 'handoff "$fixture/authorization" >',
           "the rebind authorization names another", "REUSED_AUTHORIZATION_REFUSED_UNCHANGED",
           "stage=second-previous-rebind", "a different rebind is already in place",
           "PREVIOUS_REBIND_REFUSED_UNCHANGED", 'mv -- "$protected/$final" "$fixture/private/d2-rebind.json"',
           'handoff "$fixture/authorization3" >"$logdir/signed.log"', "stage=second-evidence",
           '[[ $(latch) == "active $recovery" ]]', "registration-contract", "ACTIVATED_SECOND_RECOVERY_D3_PASS")
    # D1's receipt and activation files are compared before the refusals and again after the D3 handoff.
    assert SECOND.count('"$(<"$fixture/private/d1-receipt.json")"') == 2
    assert SECOND.count('"$(<"$fixture/private/d1-activation.sha256")"') == 2


def test_cleanup_never_removes_through_a_mount_still_in_place():
    cleanup = FIXTURE[FIXTURE.index("cleanup() {"):FIXTURE.index("trap cleanup EXIT")]
    _order(cleanup, 'umount -- "$snapshot"', 'umount -- "$snapshot2"', 'if [[ $unmounted == yes ]]', 'rm -rf -- "$fixture"')
    assert '"$target3/pg"' in cleanup and '"$service3"' in cleanup


def test_every_marker_the_workflow_requires_is_printed_and_published():
    block = WORKFLOW[WORKFLOW.index("for marker in \\"):WORKFLOW.index('grep -qxF "$marker"')]
    required = re.findall(r"^\s+([A-Z0-9_]+) \\$|^\s+([A-Z0-9_]+); do$", block, re.M)
    required = [a or b for a, b in required]
    assert len(required) == 25
    for marker in required:
        printed_by_gate = marker in GATE or marker in SECOND
        assert printed_by_gate or marker in FIXTURE, marker
        if printed_by_gate and marker != "KALILLAC_RESTORE_HANDOFF_COMPLETE":
            assert marker in probe.HANDOFF_MARKERS, marker          # passes the publication filter


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bash coproc and Linux sockets")
def test_the_port_holder_is_ready_before_the_handoff_and_refuses_the_application_bind():
    holder = GATE[GATE.index("coproc HOLD"):GATE.index("[[ $held == held ]]")]
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]
    script = ("set -euo pipefail\nlocal_base=http://127.0.0.1:%d\n" % port) + holder + (
        '[[ $held == held ]]\n'
        'python3 -c "import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n'
        'try:\n    s.bind((\'127.0.0.1\', int(sys.argv[1])))\nexcept OSError as e:\n    print(\'refused\', e.errno)" '
        "%d\n" % port + 'kill "$holder"\nwait "$holder" 2>/dev/null || true\n')
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["refused", "98"]                 # EADDRINUSE, as uvicorn's own bind would get


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bash and GNU stat semantics")
def test_every_take_custody_invocation_runs_with_its_target_database_and_target_id():
    """The fixture's own take_custody and each of its invocation lines, verbatim, under set -euo pipefail. Only the
    custody tool and stat are replaced, to record what each invocation asked for (hosted run 48833992440 halted at
    clone-custody, which called take_custody without its three arguments)."""
    definition = re.search(r"^take_custody\(\) \{.*?^\}\n", FIXTURE, re.M | re.S).group(0)
    invocations = re.findall(r"^fixture_step [a-z0-9-]+ take_custody\b.*\n", FIXTURE, re.M)
    assert len(invocations) == FIXTURE.replace(definition, "").count("take_custody") == 3   # every use of it
    script = "\n".join((
        "set -euo pipefail",
        "package=/fixture/package db=fixture-db",
        "target=/fixture/target database=kalillac_restore target_id=target-one",
        "target3=/fixture/target3 database3=kalillac_restore3 target3_id=target-three",
        'fixture_step() { printf "%s " "$1" >>"$RECORD"; shift; "$@"; }',
        'python3() { printf "%s\\n" "$*" >>"$RECORD"; case $6 in',
        "    /fixture/target) echo 'REGISTRATION_TARGET_CUSTODY target-one' ;;",
        "    /fixture/target3) echo 'REGISTRATION_TARGET_CUSTODY target-three' ;; *) return 1 ;; esac; }",
        'stat() { case ${!#} in */.kalillac-dr-target.json) echo 0:0:444 ;; *) echo 0:0:711 ;; esac; }',
        definition, *invocations, "echo EVERY_TAKE_CUSTODY_PASS"))
    with __import__("tempfile").NamedTemporaryFile("r") as record:
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                                env={"PATH": "/usr/bin:/bin", "RECORD": record.name})
        recorded = record.read().splitlines()
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["EVERY_TAKE_CUSTODY_PASS"]
    tool = "-I -B /fixture/package/registration_rebind.py custody --recovery-target {} --database {} --db-os-user fixture-db"
    assert recorded == [
        "target-custody " + tool.format("/fixture/target", "kalillac_restore"),
        "clone-custody " + tool.format("/fixture/target", "kalillac_restore"),   # the substituted cluster, same target
        "target3-custody " + tool.format("/fixture/target3", "kalillac_restore3"),
    ]

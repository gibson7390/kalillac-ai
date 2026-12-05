"""The migration window's decision after a migration ran, or was interrupted (lib.sh migration_settle,
migration_outcome), and its rejection of old workers on the migrated schema (writer_may_run_new, unfence_only,
old_release_processes).

    python -m pytest deploy/release/tests/test_migration_outcome.py -v

Each scenario runs the REAL lib.sh functions in bash. Only the edges are replaced: systemd (unit states and
stop requests), the migration user's processes, and the database reads (sessions, prepared transactions,
identity, revision, schema digest), each as a scripted sequence of answers. Nothing is started, stopped or
connected to. The invariant under test: the previous release may run again only when the migration has
provably ended and the database is exactly in its source state; anything not proven is `unknown`, and nothing
is started or unfenced.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash")

SOURCE = "1" * 64
RELEASE = "2" * 64
IDENTITY = "7312345678901234567 16384 kalillac /var/lib/postgresql/16/main 5432"
OTHER = "7312345678901234568 16384 kalillac /var/lib/postgresql/16/main 5432"
PREV, HEAD = "0015_finance_ledger", "0034_commercial_checkout_fence"

PRELUDE = r'''
source "$LIB"
set +e +u
T=$KD_TEST
log() { printf '%s\n' "$*" >>"$T/log"; }
sleep() { :; }
SETTLE_TRIES=4
MIGRATION_OS_USER=kalillac_mig; MIGRATION_DB_ROLE=kalillac_migrator; DB_NAME=kalillac; DB_SCHEMA=kalillac
PREVIOUS_DB_REVISION=0015_finance_ledger; DB_REVISION=0034_commercial_checkout_fence
SOURCE_SCHEMA=$KD_SOURCE; RELEASE_SCHEMA=$KD_RELEASE; DB_IDENTITY=$KD_IDENTITY
MIGRATION_UNIT=kalillac-migration-test-upgrade.service
# next <name>: the first scripted answer; the last one repeats. ERR makes the read fail.
next() {
    local f=$T/$1 v
    [[ -f $f ]] || { echo "unscripted $1" >>"$T/calls"; return 1; }
    v=$(head -n 1 "$f")
    if [[ $(grep -c '' "$f") -gt 1 ]]; then tail -n +2 "$f" >"$f.tmp" && mv "$f.tmp" "$f"; fi
    echo "read $1" >>"$T/calls"
    [[ $v == ERR ]] && return 1
    printf '%s' "$v"
}
unit_state() { next unit; }
systemctl() { echo "systemctl $*" >>"$T/calls"; return 0; }
migration_user_processes() { next procs; }
migration_sessions() { next sessions; }
terminate_migration_sessions() { echo "terminate" >>"$T/calls"; }
prepared_transactions() { next prepared; }
db_identity() { next identity; }
read_revision() { next revision; }
schema_digest() { next digest; }
'''


def run(tmp_path, body, **answers):
    for name, values in answers.items():
        (tmp_path / name).write_text("\n".join(values) + "\n", encoding="utf-8")
    env = dict(os.environ, LIB=str(HERE / "lib.sh"), KD_TEST=str(tmp_path), KD_SOURCE=SOURCE, KD_RELEASE=RELEASE,
               KD_IDENTITY=IDENTITY)
    script = tmp_path / "scenario.sh"
    script.write_bytes((PRELUDE + body + "\n").encode("utf-8"))
    done = subprocess.run([BASH, str(script)], capture_output=True, text=True, env=env, timeout=60)
    calls = (tmp_path / "calls").read_text(encoding="utf-8") if (tmp_path / "calls").exists() else ""
    log = (tmp_path / "log").read_text(encoding="utf-8") if (tmp_path / "log").exists() else ""
    return done, calls, log


def outcome(tmp_path, **answers):
    settled = dict(unit=["inactive"], procs=[""], sessions=["0"], prepared=["0"], identity=[IDENTITY],
                   revision=[PREV], digest=[SOURCE])
    settled.update(answers)
    done, calls, log = run(tmp_path, 'migration_outcome; echo "OUTCOME=$MIGRATION_OUTCOME"', **settled)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1].split("=", 1)[1], calls, log


# ---------------------------------------------------------------- settled outcomes
def test_a_settled_migration_in_the_source_state_is_not_migrated(tmp_path):
    result, calls, _ = outcome(tmp_path)
    assert result == "not_migrated" and "systemctl stop" not in calls


def test_a_settled_migration_in_the_rehearsed_release_state_is_migrated(tmp_path):
    assert outcome(tmp_path, revision=[HEAD], digest=[RELEASE])[0] == "migrated"


# ---------------------------------------------------------------- interruption
def test_an_interrupted_migration_still_running_is_stopped_and_settled_before_the_database_is_read(tmp_path):
    # The window was interrupted while systemd-run waited: the unit is still active and its session open.
    result, calls, log = outcome(tmp_path, unit=["active", "deactivating", "inactive"], sessions=["1", "0"])
    assert result == "not_migrated"
    stop = calls.index("systemctl stop kalillac-migration-test-upgrade.service")
    assert stop < calls.index("terminate") < calls.index("read revision")
    assert "SETTLE: the migration unit kalillac-migration-test-upgrade.service is 'active': stopping it" in log


def test_the_revision_is_never_read_while_the_migration_has_not_ended(tmp_path):
    # Mid-transaction the revision still reads 0015: reading it now would restart the old release on a
    # database the migration is about to commit. The unit never ends, so nothing is read and nothing runs.
    result, calls, log = outcome(tmp_path, unit=["active"])
    assert result == "unknown"
    assert "read revision" not in calls and "read digest" not in calls
    assert "is still 'active'" in log


@pytest.mark.parametrize("answers, reason", [
    ({"procs": ["4242"]}, "processes of kalillac_mig remain"),
    ({"sessions": ["1"]}, "sessions of kalillac_migrator"),
    ({"sessions": ["ERR"]}, "sessions of kalillac_migrator in kalillac: unreadable"),
    ({"prepared": ["1"]}, "prepared transactions"),
    ({"prepared": ["ERR"]}, "prepared transactions in kalillac: unreadable"),
])
def test_a_migration_that_cannot_be_shown_to_have_ended_has_an_unknown_outcome(tmp_path, answers, reason):
    result, calls, log = outcome(tmp_path, **answers)
    assert result == "unknown" and reason in log
    assert "read revision" not in calls


# ---------------------------------------------------------------- delayed commit
def test_a_commit_its_caller_did_not_see_is_found_and_never_restarts_the_previous_release(tmp_path):
    # systemd-run returned failure (or the terminal died) but the transaction committed while the unit wound
    # down: once settled the database holds the release state, so the outcome is migrated, not a retry or a
    # restart of the previous release.
    result, calls, _ = outcome(tmp_path, unit=["deactivating", "inactive"], sessions=["1", "1", "0"],
                               revision=[HEAD], digest=[RELEASE])
    assert result == "migrated"
    assert calls.count("terminate") == 2


# ---------------------------------------------------------------- unknown states of the database
@pytest.mark.parametrize("answers, reason", [
    ({"identity": [OTHER]}, "not the fenced database"),
    ({"identity": ["ERR"]}, "unreadable"),
    ({"revision": ["ERR"]}, "revision 'unreadable'"),
    ({"digest": ["ERR"]}, "schema unreadable"),
    ({"digest": ["3" * 64]}, "neither the source nor the release state"),            # 0015 with other objects
    ({"revision": [HEAD], "digest": [SOURCE]}, "neither the source nor the release state"),
    ({"revision": [HEAD], "digest": ["3" * 64]}, "neither the source nor the release state"),
    ({"revision": ["0022_partial"], "digest": [RELEASE]}, "neither the source nor the release state"),
])
def test_a_database_in_neither_recorded_state_has_an_unknown_outcome(tmp_path, answers, reason):
    result, _, log = outcome(tmp_path, **answers)
    assert result == "unknown" and reason in log


# ---------------------------------------------------------------- old workers on the migrated schema
WRITERS = r'''
OLD_RELEASE=/opt/kalillac-ai-54e38ecf
systemctl() {
    case "$1 $2" in
        "cat clean.service") echo "ExecStart=/opt/kalillac-ai-b0c01415/candidate/tools/job.py" ;;
        "cat old.service") echo "WorkingDirectory=/opt/kalillac-ai-54e38ecf/candidate" ;;
        "cat clean.timer"|"cat old-trigger.timer") echo "[Timer]" ;;
        "cat broken.service") return 1 ;;
        "show -p") case "$4 $5" in "--value old-trigger.timer") echo "old.service" ;; "--value clean.timer") echo "clean.service" ;; esac ;;
    esac
}
for unit in clean.service old.service clean.timer old-trigger.timer broken.service; do
    if writer_may_run_new "$unit"; then echo "START $unit"; else echo "STOPPED $unit"; fi
done
'''


def test_a_writer_that_runs_or_triggers_the_previous_release_stays_stopped(tmp_path):
    done, _, log = run(tmp_path, WRITERS)
    assert done.stdout.split("\n")[:5] == ["START clean.service", "STOPPED old.service", "START clean.timer",
                                           "STOPPED old-trigger.timer", "STOPPED broken.service"]
    assert "triggers old.service, which references /opt/kalillac-ai-54e38ecf" in log


UNFENCE = r'''
ROLLBACK_DIR=$T/rollback; mkdir -p "$ROLLBACK_DIR/state"
printf 'kalillac_app kalillac_worker kalillac_registration\n' >"$ROLLBACK_DIR/state/fenced-roles"
psql_admin() { echo "SQL $1" >>"$T/calls"; }
unfence_only kalillac_app kalillac_registration; echo "first=$?"
unfence_only kalillac_owner; echo "second=$?"
'''


def test_after_the_migration_only_the_named_roles_log_in_again(tmp_path):
    done, calls, log = run(tmp_path, UNFENCE)
    assert done.stdout.split() == ["first=0", "second=1"]
    # kalillac_worker (an old worker's login) stays NOLOGIN; a role this run did not fence is never touched.
    assert calls.strip().splitlines() == ["SQL ALTER ROLE kalillac_app LOGIN; ALTER ROLE kalillac_registration LOGIN;"]
    assert "kalillac_owner was not fenced by this run" in log


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_a_process_running_from_the_previous_release_is_found(tmp_path):
    old = tmp_path / "kalillac-ai-54e38ecf"
    (old / "candidate").mkdir(parents=True)
    worker = subprocess.Popen(["sleep", "30"], cwd=old / "candidate")
    try:
        done, _, _ = run(tmp_path, f'OLD_RELEASE={old}; old_release_processes')
        assert str(worker.pid) in done.stdout.split()
        done, _, _ = run(tmp_path, f'OLD_RELEASE={tmp_path}/kalillac-ai-00000000; old_release_processes')
        assert str(worker.pid) not in done.stdout.split()
    finally:
        worker.kill()
        worker.wait()

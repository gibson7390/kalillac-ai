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


# ---------------------------------------------------------------- runtime access bound to the release
# After `migrated`, LOGIN comes back only with a new password per POST_MIGRATION_LOGIN_ROLES role, written only to
# that role's credential file; the database gets only the SCRAM verifier. The hosted schema rehearsal applies a
# verifier from scram_verifier to a real PostgreSQL role: the new password logs in, the previous one does not.
CRED = r'''
command -v cygpath >/dev/null && T=$(cygpath -u "$T")
ROLLBACK_DIR=$T/rollback; mkdir -p "$ROLLBACK_DIR/state" "$T/units"
DB_OS_USER=postgres; RELEASE_COMMIT=$(printf 'c%.0s' {1..40}); RELEASE_SHORT=cccccccc
DEPLOYMENT_ID=prod-1; SERVICE=kalillac; WRITER_UNITS="kalillac-jobs.service old-worker.service"
POST_MIGRATION_LOGIN_ROLES=kalillac_app
printf 'previous-password' >"$T/app.cred"
RUNTIME_CREDENTIALS="kalillac_app:$T/app.cred"
UNIT_DIRS=$T/units
# psql as the database OS user. A statement on stdin is recorded (ALTER ROLE ... PASSWORD '<verifier>'). The
# read-back of pg_authid (psql_ro) answers what the server would store: the verifier of that role's last recorded
# ALTER ROLE, nothing if there is none, or KD_STORED when set (missing: no row; anything else: that stored value).
# lib.sh's own verification (credential_probe.py scram) then decides; nothing here accepts or refuses.
runuser() {
    shift 3; echo "ARGV $*" >>"$T/calls"
    # registration V2's activation state (lib.sh registration_json_role): KD_REG_STATE, else no such table.
    if [[ $* == *account_registration_activation* ]]; then echo "${KD_REG_STATE:-absent}"; return 0; fi
    if [[ $* =~ FROM\ pg_catalog\.pg_authid\ WHERE\ rolname\ =\ \'([a-z_][a-z0-9_]*)\' ]]; then
        echo "READ pg_authid ${BASH_REMATCH[1]}" >>"$T/calls"
        if [[ -n ${KD_STORED+x} ]]; then [[ $KD_STORED == missing ]] || printf '%s\n' "$KD_STORED"
        else sed -n "s/^ALTER ROLE ${BASH_REMATCH[1]} PASSWORD '\([^']*\)';\$/\1/p" "$T/sql" 2>/dev/null | tail -n 1; fi
        return 0
    fi
    cat >>"$T/sql"; return "${KD_PSQL_RC:-0}"
}
# The facts of the path itself: owner root, and a device:inode per path unless KD_INODE makes two the same file.
stat() {
    if [[ -n ${KD_REAL_STAT-} ]]; then command stat "$@" | sed 's/^\([^|]*\)|[^|]*|/\1|root|/'; return; fi
    echo "${KD_TYPE:-regular file}|root|${KD_MODE:-600}|${KD_LINKS:-1}|2049:${KD_INODE:-$(printf %s "${!#}" | cksum | cut -d' ' -f1)}"
}
writer_may_run_new() { [[ $1 != old-worker.service ]]; }
die() { echo "DIE $*"; exit 3; }
# The effective configuration: the REAL credential_probe.py, with busctl answering typed properties built from the
# simulated units (fake_systemd_bus.py). The application's own login (authenticate) is replaced: KD_AUTH=ok or a
# refusal; credential_probe.py authenticate itself is covered by test_credential_probe.py. (Git Bash would rewrite
# the /... paths for a native Windows python: MSYS2_ARG_CONV_EXCL keeps them as the harness wrote them.)
KD_UNITS_NATIVE=$T/units; command -v cygpath >/dev/null && KD_UNITS_NATIVE=$(cygpath -w "$T/units")
credential_probe() {   # the scenario's unit settings are shell variables: export them to the bus (unset stays unset)
    (export KD_SHOW_CRED KD_UNIT_ENV KD_PASS_ENV KD_LOAD_STATE KD_RELOAD
     MSYS2_ARG_CONV_EXCL="*" "$KD_PYTHON" -I -B "$KD_FAKEBUS" "$KD_DEPLOY" "$KD_UNITS_NATIVE" "$@")
}
credential_probe_app() {
    echo "probe-app $*" >>"$T/calls"
    [[ ${KD_AUTH-ok} == ok ]] || { echo "CREDENTIAL_REFUSED $KD_AUTH" >&2; return 1; }
    echo "RUNTIME_AUTHENTICATED unit=$2 pid=$3 role=$4 name=$5"
}
# systemd: the loaded LoadCredential= of a unit (its unit file and drop-ins, or KD_SHOW_CRED), its main process
# (KD_STATE, KD_PID, KD_START: monotonic us) and which units run (KD_ACTIVE).
systemctl() {
    echo "systemctl $*" >>"$T/calls"
    case $1 in
        show)
            if [[ $* == *"-p LoadCredential"* ]]; then
                if [[ -n ${KD_SHOW_CRED+x} ]]; then [[ $KD_SHOW_CRED == none ]] || printf '%s\n' $KD_SHOW_CRED
                else cat "$T/units/$2" "$T/units/$2.d/"*.conf 2>/dev/null | sed -n 's/^[[:space:]]*\(LoadCredential=\)/\1/p'; fi
            else
                printf 'ActiveState=%s\nMainPID=%s\nExecMainStartTimestampMonotonic=%s\n' \
                    "${KD_STATE-active}" "${KD_PID-4242}" "${KD_START-2000}"
            fi ;;
        is-active) [[ " ${KD_ACTIVE:-} " == *" ${!#} "* ]]; return ;;
        stop) return "${KD_STOP_RC:-0}" ;;
    esac
    return 0
}
'''


def cred_run(tmp_path, body, **env):
    extra = dict(KD_PYTHON=sys.executable.replace("\\", "/"), **env)
    extra.update(KD_FAKEBUS=str(Path(__file__).resolve().parent / "fake_systemd_bus.py"), KD_DEPLOY=str(HERE))
    old = dict(os.environ)
    os.environ.update(extra)
    try:
        return run(tmp_path, CRED + body)
    finally:
        os.environ.clear()
        os.environ.update(old)


def _verifies(verifier, password):
    import base64, hashlib, hmac
    head, keys = verifier.split("$", 2)[1:]
    rounds, salt = head.split(":")
    stored, server = keys.split(":")
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
    client = hmac.new(salted, b"Client Key", "sha256").digest()
    return (base64.b64decode(stored) == hashlib.sha256(client).digest()
            and base64.b64decode(server) == hmac.new(salted, b"Server Key", "sha256").digest())


@pytest.mark.skipif(not os.path.exists("/usr/bin/python3"), reason="lib.sh pins SYSTEM_PYTHON=/usr/bin/python3")
def test_runtime_access_gets_a_new_password_and_the_database_only_its_verifier(tmp_path):
    done, calls, log = cred_run(tmp_path, 'rotate_runtime_credentials; echo "rc=$?"; cat "$T/app.cred"; echo')
    rc, password = done.stdout.split()[:2]
    assert rc == "rc=0", done.stderr + log
    assert len(password) == 64 and all(c in "0123456789abcdef" for c in password)
    sql = (tmp_path / "sql").read_text(encoding="utf-8")
    verifier = sql.split("PASSWORD '", 1)[1].split("'", 1)[0]
    assert sql.startswith("ALTER ROLE kalillac_app PASSWORD 'SCRAM-SHA-256$4096:") and _verifies(verifier, password)
    assert not _verifies(verifier, "previous-password")
    assert password not in sql and password not in calls and password not in log     # never on argv or in a log
    assert "ARGV psql -X -A -t -q -v ON_ERROR_STOP=1 -d" in calls and "PASSWORD" not in calls
    # The server's stored verifier was read back and checked by lib.sh itself (new matches, previous does not).
    assert "READ pg_authid kalillac_app" in calls
    assert calls.index("READ pg_authid kalillac_app") > calls.index("ARGV psql -X -A -t -q -v ON_ERROR_STOP=1 -d")
    state = (tmp_path / "rollback" / "state" / "state.txt").read_text(encoding="utf-8")
    assert state.strip() == "runtime_credential=kalillac_app release=" + "c" * 40 + " deployment=prod-1"
    assert not (tmp_path / "app.cred.kalillac-new").exists()
    # Kept (root-only state) for the post-start check that the server refuses it; removed by that check.
    assert (tmp_path / "rollback" / "state" / "obsolete-kalillac_app").read_text() == "previous-password"


def _scram(password, salt=b"kalillac-test-salt", rounds=4096):
    import base64, hashlib, hmac
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    stored = hashlib.sha256(hmac.new(salted, b"Client Key", "sha256").digest()).digest()
    server = hmac.new(salted, b"Server Key", "sha256").digest()
    return "SCRAM-SHA-256$%d:%s$%s:%s" % (rounds, base64.b64encode(salt).decode(), base64.b64encode(stored).decode(),
                                          base64.b64encode(server).decode())


NOT_SCRAM = "CREDENTIAL_REFUSED the stored password is not a SCRAM-SHA-256 verifier"


# Negative controls: whatever the server returns for the role, the rotation completes only when that stored verifier
# accepts the new password and refuses the previous one. Otherwise it fails before the credential file is replaced
# or anything is recorded; the new password stays only in its own root 600 file for the operator.
@pytest.mark.skipif(not os.path.exists("/usr/bin/python3"), reason="lib.sh pins SYSTEM_PYTHON=/usr/bin/python3")
@pytest.mark.parametrize("stored, reason", [
    pytest.param("missing", NOT_SCRAM, id="no-stored-verifier"),
    pytest.param("", NOT_SCRAM, id="empty-stored-verifier"),
    pytest.param("SCRAM-SHA-256$4096:not-base64$x:y", NOT_SCRAM, id="malformed-verifier"),
    pytest.param("md5" + "0" * 32, NOT_SCRAM, id="md5-not-scram"),
    pytest.param(_scram("previous-password"), None, id="still-the-previous-password"),
    pytest.param(_scram("another-password"), None, id="mismatched-verifier"),
])
def test_a_rotation_whose_stored_verifier_does_not_accept_the_new_password_fails_closed(tmp_path, stored, reason):
    done, calls, log = cred_run(tmp_path, 'rotate_runtime_credentials; echo "rc=$?"; cat "$T/app.cred"; echo',
                                KD_STORED=stored)
    assert done.stdout.split()[:2] == ["rc=1", "previous-password"], done.stdout + done.stderr + log
    # Refused for this reason, by the probe's verification: never an unreadable file or a crash. A well-formed
    # verifier of another password is read and answered "nomatch" (no refusal printed).
    assert "Traceback" not in done.stderr and "No such file" not in done.stderr, done.stderr
    if reason:
        assert reason in done.stderr, done.stderr
    else:
        assert "CREDENTIAL_REFUSED" not in done.stderr, done.stderr
    assert "READ pg_authid kalillac_app" in calls
    assert "the server's verifier for kalillac_app does not accept the new password" in log
    assert not (tmp_path / "rollback" / "state" / "state.txt").exists()
    new = (tmp_path / "app.cred.kalillac-new").read_text(encoding="utf-8")
    assert len(new) == 64 and new not in log and new not in calls and new not in done.stdout + done.stderr


@pytest.mark.skipif(not os.path.exists("/usr/bin/python3"), reason="lib.sh pins SYSTEM_PYTHON=/usr/bin/python3")
def test_a_refused_password_change_leaves_the_credential_file_and_fails(tmp_path):
    done, calls, log = cred_run(tmp_path, 'rotate_runtime_credentials; echo "rc=$?"; cat "$T/app.cred"; echo',
                                KD_PSQL_RC="1")
    assert done.stdout.split()[:2] == ["rc=1", "previous-password"]
    assert "the password of kalillac_app was not replaced" in log
    assert not (tmp_path / "rollback" / "state" / "state.txt").exists()


@pytest.mark.parametrize("setup, refusal", [
    ("", None),
    ('echo "LoadCredential=kalillac_db_password:$T/app.cred" >"$T/units/stray.service"',
     "stray.service loads the runtime credential"),
    ('echo "LoadCredential=kalillac_db_password:$T/app.cred" >"$T/units/old-worker.service"',
     "old-worker.service loads the runtime credential"),
    ('rm "$T/units/kalillac.service"', "kalillac.service does not load"),
    ('echo "Environment=X=$T/app.cred" >"$T/units/kalillac.service"', "is not handed to the service by a plain LoadCredential"),
    ('RUNTIME_CREDENTIALS="$RUNTIME_CREDENTIALS kalillac_app:$T/other.cred"', "exactly one credential file for kalillac_app"),
    ('RUNTIME_CREDENTIALS="$RUNTIME_CREDENTIALS kalillac_worker:$T/w.cred"', "names kalillac_worker, which is not in"),
    ('RUNTIME_CREDENTIALS=', "exactly one credential file for kalillac_app"),
    ("KD_MODE=644", "must be owned by root with mode 600 or 400"),
    ('mkdir -p "$T/units/kalillac.service.d"; echo "LoadCredential=x:$T/app.cred" >"$T/units/kalillac.service.d/c.conf";'
     ' mkdir -p "$T/units/cron-sync.service.d"; echo "LoadCredential=x:$T/app.cred" >"$T/units/cron-sync.service.d/c.conf"',
     "cron-sync.service loads the runtime credential"),
])
def test_only_the_service_and_writers_on_the_new_release_may_load_the_runtime_credential(tmp_path, setup, refusal):
    body = ('echo "LoadCredential=kalillac_db_password:$T/app.cred" >"$T/units/kalillac.service"\n'
            + setup + '\nruntime_credentials_ok; echo PASSED')
    done, _, _ = cred_run(tmp_path, body)
    if refusal is None:
        assert done.stdout.strip().splitlines()[-1] == "PASSED", done.stdout + done.stderr
    else:
        assert "PASSED" not in done.stdout and refusal in done.stdout, done.stdout + done.stderr


SERVICE_LOADS = 'echo "LoadCredential=kalillac_db_password:$T/app.cred" >"$T/units/kalillac.service"\n'
TWO_ROLES = ('POST_MIGRATION_LOGIN_ROLES="kalillac_app kalillac_jobs"; printf x >"$T/jobs.cred"; '
             'echo "LoadCredential=kalillac_jobs_password:$T/jobs.cred" >>"$T/units/kalillac.service"; ')
POSIX = pytest.mark.skipif(os.name == "nt", reason="real symbolic and hard links (Linux runner)")


@pytest.mark.parametrize("setup, refusal", [
    pytest.param(TWO_ROLES + 'RUNTIME_CREDENTIALS="kalillac_app:$T/app.cred kalillac_jobs:$T/jobs.cred"', None,
                 id="two-roles-two-files"),
    pytest.param(TWO_ROLES + 'RUNTIME_CREDENTIALS="kalillac_app:$T/app.cred kalillac_jobs:$T/app.cred"',
                 "is the credential file of another", id="two-roles-one-path"),
    pytest.param(TWO_ROLES + 'RUNTIME_CREDENTIALS="kalillac_app:$T/app.cred kalillac_jobs:$T/jobs.cred"; KD_INODE=7',
                 "is the credential file of another", id="two-roles-one-inode"),
    pytest.param("KD_LINKS=2", "exactly one link (no alias)", id="hard-link-count"),
    pytest.param('RUNTIME_CREDENTIALS="kalillac_app:$T/./app.cred"', "must be a canonical path", id="dot-component"),
    pytest.param('RUNTIME_CREDENTIALS="kalillac_app:$T//app.cred"', "must be a canonical path", id="double-slash"),
    pytest.param('CREDSTORE_DIRS="$T"', "inside the credential store", id="in-credential-store"),
    pytest.param('echo "LoadCredential=all:$T" >"$T/units/stray.service"', "stray.service loads the runtime credential",
                 id="directory-of-the-file"),
    pytest.param('mkdir -p "$T/store"; CREDSTORE_DIRS="$T/store"; echo "LoadCredential=x:../app.cred" >"$T/units/stray.service"',
                 "stray.service loads the runtime credential", id="credential-store-relative"),
    pytest.param('echo "LoadCredentialEncrypted=x:$T/app.cred" >"$T/units/stray.service"',
                 "stray.service loads the runtime credential", id="encrypted-form"),
    pytest.param("KD_SHOW_CRED=none", "effective configuration of kalillac.service does not load", id="not-loaded"),
    pytest.param('KD_SHOW_CRED="LoadCredential=a:$T/app.cred LoadCredential=b:$T/app.cred"',
                 "effective configuration of kalillac.service does not load", id="loaded-twice"),
    pytest.param('mkdir -p "$T/real"; mv "$T/app.cred" "$T/real/app.cred"; ln -s "$T/real" "$T/dir";'
                 ' RUNTIME_CREDENTIALS="kalillac_app:$T/dir/app.cred";'
                 ' echo "LoadCredential=kalillac_db_password:$T/dir/app.cred" >"$T/units/kalillac.service"',
                 "must be a canonical path", id="symlinked-directory", marks=POSIX),
    pytest.param('ln -s "$T/app.cred" "$T/link.cred"; RUNTIME_CREDENTIALS="kalillac_app:$T/link.cred";'
                 ' echo "LoadCredential=kalillac_db_password:$T/link.cred" >"$T/units/kalillac.service"',
                 "expected a regular file", id="symlinked-file", marks=POSIX),
    pytest.param('ln -s "$T/app.cred" "$T/alias.cred"; echo "LoadCredential=x:$T/alias.cred" >"$T/units/stray.service"',
                 "stray.service loads the runtime credential", id="symlink-alias-in-another-unit", marks=POSIX),
    pytest.param('KD_REAL_STAT=1; chmod 600 "$T/app.cred"; ln "$T/app.cred" "$T/hard.cred"',
                 "exactly one link (no alias)", id="real-hard-link", marks=POSIX),
    pytest.param('KD_REAL_STAT=1; chmod 600 "$T/app.cred"', None, id="real-file", marks=POSIX),
])
def test_a_runtime_credential_file_is_never_shared_or_reachable_under_another_name(tmp_path, setup, refusal):
    done, _, _ = cred_run(tmp_path, SERVICE_LOADS + setup + '\nruntime_credentials_ok; echo PASSED')
    if refusal is None:
        assert done.stdout.strip().splitlines()[-1] == "PASSED", done.stdout + done.stderr
    else:
        assert "PASSED" not in done.stdout and refusal in done.stdout, done.stdout + done.stderr


# The effective configuration, as typed D-Bus properties: a mounted copy of the file is not enough. The service must
# load it under the name the application reads, from no other source, log in as the rotated role and set nothing
# that bypasses the file.
@pytest.mark.parametrize("setup, refusal", [
    pytest.param("", None, id="as-the-application-reads-it"),
    pytest.param('echo "LoadCredential=db:$T/app.cred" >"$T/units/kalillac.service"',
                 "as 'db', but the application reads 'kalillac_db_password'", id="another-name"),
    pytest.param('mkdir -p "$T/units/kalillac.service.d"; echo "SetCredential=kalillac_db_password:x"'
                 ' >"$T/units/kalillac.service.d/set.conf"', "other source(s) for the credential", id="set-credential"),
    pytest.param('echo "ImportCredential=kalillac_*" >>"$T/units/kalillac.service"', "other source(s) for the credential",
                 id="import-credential"),
    pytest.param('KD_UNIT_ENV="KALILLAC_DB_ENABLED=1 KALILLAC_DATABASE_URL=postgresql://x"',
                 "sets KALILLAC_DATABASE_URL", id="database-url"),
    pytest.param('KD_UNIT_ENV="KALILLAC_DB_ENABLED=1"; KD_PASS_ENV=PGPASSWORD', "sets PGPASSWORD", id="passed-pgpassword"),
    pytest.param('KD_UNIT_ENV="KALILLAC_DB_ENABLED=1 KALILLAC_DB_USER=kalillac_admin"',
                 "logs in as kalillac_admin, which is not in POST_MIGRATION_LOGIN_ROLES", id="another-role"),
    pytest.param('KD_UNIT_ENV=""', "cannot be read from its effective configuration", id="database-disabled"),
    pytest.param("KD_RELOAD=1", "daemon-reload pending", id="daemon-reload-pending"),
    pytest.param("KD_LOAD_STATE=not-found", "kalillac.service is not loaded", id="not-loaded"),
])
def test_the_effective_configuration_must_load_the_file_as_the_application_reads_it(tmp_path, setup, refusal):
    done, _, log = cred_run(tmp_path, SERVICE_LOADS + setup + '\nruntime_credentials_ok; echo PASSED')
    if refusal is None:
        assert done.stdout.strip().splitlines()[-1] == "PASSED", done.stdout + done.stderr + log
        assert "LoadUnit s kalillac.service" in (tmp_path / "units" / ".busctl").read_text(encoding="utf-8")
    else:
        assert "PASSED" not in done.stdout and refusal in done.stdout + log, done.stdout + done.stderr + log


CONSUMED = SERVICE_LOADS + r'''printf rotated >"$T/app.cred"; printf 1000.5 >"$ROLLBACK_DIR/state/rotated-epoch"
runtime_credential_copy() { printf '%s' "${KD_COPY:-rotated}" >"$T/copy.$1"; printf '%s' "$T/copy.$1"; }
'''


@pytest.mark.parametrize("setup, refusal", [
    pytest.param("", None, id="started-after-the-rotation-on-the-rotated-file"),
    pytest.param("KD_START=999", "started before the rotation", id="started-before"),
    pytest.param("KD_START=1000", "started before the rotation", id="started-at-the-same-instant"),
    pytest.param("KD_PID=4243", "runs pid 4243, not the verified 4242", id="another-process"),
    pytest.param("KD_STATE=activating", "is not running a main process", id="not-running"),
    pytest.param("KD_START=", "is not running a main process", id="start-unknown"),
    pytest.param("KD_COPY=previous-password", "was not given the rotated", id="previous-copy"),
    pytest.param("KD_SHOW_CRED=none", "does not load", id="not-in-the-loaded-configuration"),
    pytest.param('KD_AUTH="the previous password of kalillac_app still logs in"', "previous password of kalillac_app still",
                 id="previous-password-still-accepted"),
    pytest.param('KD_AUTH="kalillac.service sets PGPASSWORD"', "sets PGPASSWORD", id="process-bypass"),
    pytest.param('rm "$ROLLBACK_DIR/state/rotated-epoch"', "the rotation time was not recorded", id="no-rotation-time"),
    pytest.param('KD_UNIT_ENV="KALILLAC_DB_ENABLED=1 KALILLAC_DB_PASSWORD=x"', "bypasses the rotated credential",
                 id="unit-bypass"),
])
def test_the_service_must_be_shown_to_run_on_the_rotated_credential(tmp_path, setup, refusal):
    done, _, log = cred_run(tmp_path, CONSUMED + setup + '\nruntime_credentials_consumed 1000 4242; echo "rc=$?"')
    if refusal is None:
        assert done.stdout.strip().splitlines()[-1] == "rc=0", done.stdout + log
        assert "kalillac.service (pid 4242) runs on the rotated" in log
    else:
        assert done.stdout.strip().splitlines()[-1] == "rc=1" and refusal in log, done.stdout + log


WRITER = CONSUMED + 'echo "LoadCredential=kalillac_db_password:$T/app.cred" >"$T/units/kalillac-jobs.service"\n'


@pytest.mark.parametrize("setup, rc, stopped", [
    pytest.param("", 0, False, id="not-running"),
    pytest.param('KD_ACTIVE="kalillac-jobs.service"', 0, False, id="running-on-the-rotated-file"),
    pytest.param('KD_ACTIVE="kalillac-jobs.service"; KD_START=10', 1, True, id="running-since-before-the-rotation"),
    pytest.param('KD_ACTIVE="kalillac-jobs.service"; KD_COPY=previous', 1, True, id="running-on-the-previous-file"),
])
def test_a_writer_not_running_on_the_rotated_credential_is_stopped(tmp_path, setup, rc, stopped):
    done, calls, log = cred_run(tmp_path, WRITER + setup + '\nruntime_credential_writers_settled 1000; echo "rc=$?"')
    assert done.stdout.strip().splitlines()[-1] == f"rc={rc}", done.stdout + log
    assert ("systemctl stop kalillac-jobs.service" in calls) is stopped
    assert "systemctl stop kalillac.service" not in calls          # the verified service is never touched here


@pytest.mark.parametrize("active, rc", [("", 0), ("kalillac-jobs.service", 1), ("kalillac.service", 1)])
def test_nothing_that_loads_a_runtime_credential_runs_when_it_is_rotated(tmp_path, active, rc):
    done, _, log = cred_run(tmp_path, WRITER + f'KD_ACTIVE="{active}"\nruntime_credential_loaders_stopped; echo "rc=$?"')
    assert done.stdout.strip().splitlines()[-1] == f"rc={rc}", done.stdout + log
    assert (f"{active} loads a runtime credential and is still running" in log) is bool(active)


def test_the_window_rotates_with_nothing_running_and_opens_the_edge_only_on_the_rotated_credential():
    source = (HERE / "window.sh").read_text(encoding="utf-8")
    steps = ["traffic_fence_on || die", "runtime_credential_loaders_stopped || die", "rotate_runtime_credentials || die",
             "ROTATED_AT=$(monotonic_us)", "unfence_only $POST_MIGRATION_LOGIN_ROLES", 'systemctl start "$SERVICE"',
             'runtime_credentials_consumed "$ROTATED_AT" "$NEW_PID" || die', "traffic_fence_off || die",
             "writers_restart new", 'runtime_credential_writers_settled "$ROTATED_AT"']
    at = [source.index(step, source.index("PHASE=started")) for step in steps]
    assert at == sorted(at), dict(zip(steps, at))


# ---------------------------------------------------------------- the launcher, readable by a non-root service only
LAUNCHER = r'''
LAUNCHER_OWNER=root:root; LAUNCHER_MODE=600; SERVICE=kalillac
systemctl() { case "$*" in *"-p User "*) echo "${KD_USER-}" ;; *"-p Group "*) echo "${KD_GROUP-}" ;; esac; }
id() { echo kalillac; }
getent() {
    case $1 in
        group) echo "kalillac:x:991:${KD_MEMBERS-}" ;;
        passwd) printf 'root:x:0:0::/root:/bin/bash\nkalillac:x:991:991::/srv:/usr/sbin/nologin\n'
                [[ -z ${KD_SHARED-} ]] || echo "other:x:992:991::/home/other:/bin/bash" ;;
    esac
}
launcher_expected; echo " rc=$?"
'''


@pytest.mark.parametrize("env, expected", [
    ({"KD_USER": ""}, "root:root 600 rc=0"),                                   # a root service: unchanged
    ({"KD_USER": "kalillac"}, "root:kalillac 640 rc=0"),                       # non-root: group-readable only
    ({"KD_USER": "kalillac", "KD_GROUP": "kalillac"}, "root:kalillac 640 rc=0"),
    ({"KD_USER": "kalillac", "KD_MEMBERS": "kalillac"}, "root:kalillac 640 rc=0"),
    ({"KD_USER": "kalillac", "KD_MEMBERS": "deploy"}, "rc=1"),                 # another member could read it
    ({"KD_USER": "kalillac", "KD_SHARED": "1"}, "rc=1"),                       # another user's primary group
    ({"KD_USER": "kalillac", "KD_GROUP": "root"}, "rc=1"),
])
def test_the_launcher_is_readable_by_a_non_root_service_and_nobody_else(tmp_path, env, expected):
    old = dict(os.environ)
    os.environ.update(env)
    try:
        done, _, _ = run(tmp_path, LAUNCHER)
    finally:
        os.environ.clear()
        os.environ.update(old)
    assert done.stdout.strip() == expected, done.stdout + done.stderr


# ---------------------------------------------------------------- R-d: the registration login in a release window
# Once registration V2 is activated, its login's password lives in two places: the LoadCredential file the window
# rotates and the JSON credential the release's registration bootstrap reads. The window gives the registration role a
# password in the bootstrap's form (32 bytes, unpadded base64url: 43 characters) and replaces the JSON credential's
# password with it, after the server is shown to hold exactly it and before the LoadCredential file is replaced.
REG_SETUP = r"""
POST_MIGRATION_LOGIN_ROLES="kalillac_app kalillac_registration"
printf 'previous-registration' >"$T/reg.cred"
RUNTIME_CREDENTIALS="$RUNTIME_CREDENTIALS kalillac_registration:$T/reg.cred"
mkdir -p "$T/protected"; REGISTRATION_PROTECTED_DIR=$T/protected
printf '%s' '{"database_instance_id":"6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11","deployment_id":"prod-1","format_version":1,"password":"previous-registration","role":"kalillac_registration"}' >"$T/protected/registration-credential.json"
"""
REG_RUN = 'rotate_runtime_credentials; echo "rc=$?"; cat "$T/reg.cred"; echo; cat "$T/app.cred"; echo'


@pytest.mark.skipif(not os.path.exists("/usr/bin/python3"), reason="lib.sh pins SYSTEM_PYTHON=/usr/bin/python3")
def test_an_activated_registration_login_gets_a_bootstrap_password_in_both_files(tmp_path):
    import base64
    import json
    done, calls, log = cred_run(tmp_path, REG_SETUP + REG_RUN, KD_REG_STATE="active_zero_legacy")
    rc, reg, app = done.stdout.split()[:3]
    assert rc == "rc=0", done.stdout + done.stderr + log
    assert len(reg) == 43 and base64.urlsafe_b64encode(base64.urlsafe_b64decode(reg + "=")).decode().rstrip("=") == reg
    assert len(app) == 64 and all(c in "0123456789abcdef" for c in app)
    credential = json.loads((tmp_path / "protected" / "registration-credential.json").read_text(encoding="utf-8"))
    assert credential == {"database_instance_id": "6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11", "deployment_id": "prod-1",
                          "format_version": 1, "password": reg, "role": "kalillac_registration"}
    assert not (tmp_path / "protected" / "registration-credential.json.kalillac-new").exists()
    sql = (tmp_path / "sql").read_text(encoding="utf-8")
    verifier = sql.split("ALTER ROLE kalillac_registration PASSWORD '", 1)[1].split("'", 1)[0]
    assert _verifies(verifier, reg) and not _verifies(verifier, "previous-registration")
    for secret in (reg, app):
        assert secret not in sql and secret not in calls and secret not in log
    assert "registration V2's JSON credential holds the new password of kalillac_registration" in log


@pytest.mark.skipif(not os.path.exists("/usr/bin/python3"), reason="lib.sh pins SYSTEM_PYTHON=/usr/bin/python3")
def test_before_the_activation_the_registration_login_rotates_as_any_other(tmp_path):
    done, _, log = cred_run(tmp_path, REG_SETUP + REG_RUN, KD_REG_STATE="unactivated")
    rc, reg = done.stdout.split()[:2]
    assert rc == "rc=0" and len(reg) == 64, done.stdout + done.stderr + log
    assert '"password":"previous-registration"' in (tmp_path / "protected" / "registration-credential.json").read_text()


@pytest.mark.skipif(not os.path.exists("/usr/bin/python3"), reason="lib.sh pins SYSTEM_PYTHON=/usr/bin/python3")
@pytest.mark.parametrize("change, message", [
    ('POST_MIGRATION_LOGIN_ROLES=kalillac_app', "would stay NOLOGIN"),
    ('rm "$T/protected/registration-credential.json"', "is missing"),
    ('REGISTRATION_PROTECTED_DIR=', "is missing"),
    ("printf '{}' >\"$T/protected/registration-credential.json\"", "is not a registration credential"),
], ids=["not-a-login-role", "no-json", "no-protected-dir", "not-a-credential"])
def test_an_activated_registration_without_its_credential_refuses_before_any_change(tmp_path, change, message):
    done, calls, log = cred_run(tmp_path, REG_SETUP + change + "\n" + REG_RUN, KD_REG_STATE="active_zero_legacy")
    assert done.stdout.split()[0] == "rc=1", done.stdout + done.stderr + log
    assert message in log + done.stderr
    assert not (tmp_path / "sql").exists() or "ALTER ROLE" not in (tmp_path / "sql").read_text(encoding="utf-8")
    assert (tmp_path / "app.cred").read_text(encoding="utf-8") == "previous-password"

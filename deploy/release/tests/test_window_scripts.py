"""Static guarantees of the window scripts (window.sh, backup-window.sh, reconfigure.sh) and of the package.

    python -m pytest deploy/release/tests/test_window_scripts.py -v

The windows stop services, fence database logins and mount file systems, so they are exercised for real only in
hosted rehearsals. These tests pin the properties a reviewer relies on, from the source: the order of the steps,
who runs the DR tool, when success may be printed, and that the package carries every helper the scripts call.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
SCRIPTS = ("lib.sh", "window.sh", "backup-window.sh", "reconfigure.sh", "stage.sh", "activate.sh", "check.sh",
           "rollback.sh", "package.sh", "restore-handoff.sh")


def text(name):
    return (HERE / name).read_text(encoding="utf-8")


def packaged():
    source = text("package.sh")
    files = re.search(r"readonly FILES=\(([^)]*)\)", source).group(1).split()
    profiles = re.search(r"readonly PROFILES=\(([^)]*)\)", source).group(1).split()
    return set(files), set(profiles)


@pytest.mark.skipif(BASH is None, reason="bash")
@pytest.mark.parametrize("name", SCRIPTS)
def test_every_script_parses(name):
    assert subprocess.run([BASH, "-n", str(HERE / name)], capture_output=True).returncode == 0


@pytest.mark.parametrize("name", SCRIPTS)
def test_every_script_is_lf_text(name):
    assert b"\r" not in (HERE / name).read_bytes()


def test_the_package_carries_every_helper_the_scripts_call():
    files, profiles = packaged()
    called = set()
    for name in files:
        if name.endswith(".sh"):
            called |= set(re.findall(r"\$KD_DIR/([A-Za-z0-9_.-]+)", text(name)))
    called.discard("PACKAGE.txt")      # written by package.sh itself
    called.discard("release.env")      # written by package.sh from releases/<short>.env
    called.discard("production.env")
    called.discard("kalillac-source-")   # the bundle package.sh writes ($KD_DIR/kalillac-source-<short>.bundle)
    assert called <= files, called - files
    assert {"window.sh", "backup-window.sh", "reconfigure.sh", "rehearsalcheck.py", "volumecheck.py",
            "recoverycheck.py", "restorecheck.py", "provision_roles.py", "migrationcheck.py",
            "commercialcheck.py"} <= files
    assert profiles == {p.name for p in (HERE / "profiles").glob("*.env.template")}
    for name in files:
        assert (HERE / name).is_file(), name


def test_the_dr_tool_never_runs_as_root():
    # recovery.py refuses root (root_execution_refused) and any collection not private to its user. Every run of
    # it is in lib.sh (as_recovery, dr_create_point), shared by window.sh and backup-window.sh.
    joined = text("lib.sh").replace("\\\n", " ")       # one logical command per line
    runs = [line for line in joined.splitlines() if '"$RECOVERY_TOOL"' in line and "expect_file" not in line
            and "for key in" not in line]
    assert len(runs) == 2, runs
    for line in runs:
        assert 'runuser -u "$RECOVERY_OS_USER"' in line, line
    assert "recovery_user_ok" in text("lib.sh")
    for name in ("window.sh", "backup-window.sh"):
        assert '"$RECOVERY_TOOL"' not in text(name), name
        assert "dr_inputs_ok" in text(name)


def ordered(body, steps):
    position = 0
    for step in steps:                  # each step strictly after the one before it
        found = body.find(step, position)
        assert found >= 0, f"{step} missing or out of order"
        position = found + len(step)


def test_the_migration_window_requires_the_rehearsal_and_encryption_before_the_fence():
    source = text("window.sh")
    gate = source.index('"$KD_DIR/rehearsalcheck.py"')
    encryption = source.index('verify_volume_encryption required "$OLD_PID"')
    isolation = source.index('verify_process_isolation "$OLD_PID" required')
    fence = source.index("\nfence_logins\n")
    lock = source.index("\nacquire_deploy_lock\n")
    migrate = source.index('migration_unit upgrade keep "$VENV_PYTHON" -m alembic -c alembic.ini upgrade "$DB_REVISION"')
    assert lock < gate < fence < migrate and lock < encryption < fence and isolation < fence
    for flag in ('--source-sha "$PREVIOUS_COMMIT"', '--source-revision "$PREVIOUS_DB_REVISION"',
                 '--release-commit "$RELEASE_COMMIT"', '--release-revision "$DB_REVISION"',
                 '--source-system-id "$(identity_field "$DB_IDENTITY" 0)"', '--source-schema "$SOURCE_SCHEMA"'):
        assert flag in source
    # The typed cutover authorization names exactly this window's own fenced recovery point.
    assert "MIGRATE\\ *)" in source
    assert '[[ ${answer#MIGRATE } == "$RECOVERY_POINT" ]]' in source


def test_the_migration_window_fences_creates_and_binds_its_own_point_before_migrating():
    source = text("window.sh")
    body = source[source.index("\nfence_logins\n"):]
    ordered(body, ["fence_holds", "verify_migration_login", "dr_create_point", "dr_inspect_point",
                   'dr_bound "$POINT" "$PREVIOUS_COMMIT" "$PREVIOUS_DB_REVISION" fence', "MIGRATE\\ *)", 'echo "migration_unit=$MIGRATION_UNIT"',
                   "migration_unit upgrade keep", "migration_outcome"])


def test_the_migration_outcome_decides_never_the_exit_status():
    source = text("window.sh")
    after = source[source.index("migration_unit upgrade keep"):]
    after = after[:after.index("# ======", 1)]
    assert "migration_outcome" in after
    assert re.search(r'case \$MIGRATION_OUTCOME in', after)
    for outcome in ("migrated)", "not_migrated)", "*)"):
        assert outcome in after, outcome
    on_exit = source[source.index("on_exit() {"):source.index("trap 'FAILED_LINE=$LINENO' ERR")]
    assert "trap '' INT TERM HUP" in on_exit         # the recovery is never itself interrupted
    assert "migration_outcome" in on_exit and "WINDOW_HALTED_OUTCOME_UNKNOWN" in on_exit
    # The previous release restarts only from the settled source state (restore_previous re-reads it).
    restore = source[source.index("restore_previous() {"):source.index("on_exit() {")]
    ordered(restore, ['$id != "$DB_IDENTITY"', "verify_effective_unit", "traffic_fence_on", "unfence_logins",
                      "wait_healthy", "listener_owned_by", "traffic_fence_proven running", "then",
                      "systemctl stop", "fence_logins", "return 1", "traffic_fence_off", "writers_restart previous"])


def test_after_the_migration_only_the_post_migration_roles_log_in_and_old_workers_stay_out():
    source = text("window.sh")
    after = source[source.index("migration_unit upgrade keep"):]
    assert 'unfence_only $POST_MIGRATION_LOGIN_ROLES' in after
    assert "unfence_logins" not in after[:after.index("restore_previous") if "restore_previous" in after else None]
    ordered(after, ["old_release_processes", "traffic_fence_on", "unfence_only $POST_MIGRATION_LOGIN_ROLES",
                    'verify_process_isolation "$NEW_PID" required', "traffic_fence_proven running",
                    "traffic_fence_off", "verify_public", "writers_restart new"])
    assert "writer_may_run_new" in source


def test_commercial_activation_requires_encryption_and_isolation_in_production():
    source = text("reconfigure.sh")
    assert 'verify_volume_encryption required "$OLD_PID"' in source
    assert 'verify_process_isolation "$OLD_PID" required' in source
    assert 'verify_process_isolation "$NEW_PID" required' in source
    lib = text("lib.sh")
    body = lib[lib.index("verify_volume_encryption() {"):]
    assert "$ENVIRONMENT_KIND" in body[:1500] and "die" in body[:1500]


def test_the_commercial_activation_order():
    source = text("reconfigure.sh")
    body = source[source.index("# ================================================================ preflight"):]
    ordered(body, ["read_profile", "PROTECTED_AI_FLAGS", "identify_live", "traffic_fence_ready", "v1_latch",
                   "e2_inputs_ok", "e2 check check", "cc \"$SVC_USER\" imports", "cc_catalog",
                   "READY_TO_RECONFIGURE",
                   "dropin.before", "env.before", 'mv -T -- "$DROPIN_TMP"', "ENV_EXPECT=$ENV_EXPECT_NEXT",
                   'env_check "$OLD_PID" "" "$ROLLBACK_DIR/env.approved"',
                   "traffic_fence_on", "stop_writers", 'systemctl stop "$SERVICE"',
                   'e2 activate-dry activate --release-sha "$RELEASE_COMMIT"',
                   'e2 activate activate --release-sha "$RELEASE_COMMIT" --apply', "latch_is_bound",
                   "wait_healthy", 'env_check "$NEW_PID" "$ROLLBACK_DIR/env.approved"',
                   'verify_process_isolation "$NEW_PID" required', "verify_flags", "cc \"$SVC_USER\" app",
                   "latch_is_bound", "traffic_fence_proven running", "record_billing_authority || die",
                   "PHASE=exposed", "traffic_fence_off",
                   "verify_public", "start_writers", 'record_active_profile || die "the profile could not be recorded as active"',
                   'echo "KALILLAC_PROFILE_${PROFILE_NAME}_ACTIVE"'])
    assert body.count("KALILLAC_PROFILE_${PROFILE_NAME}_ACTIVE") == 1
    assert 'ENV_EXPECT_NEXT="KALILLAC_RELEASE_SHA=$RELEASE_COMMIT KALILLAC_DEPLOYMENT_ID=$DEPLOYMENT_ID"' in body


def test_a_failed_commercial_activation_rolls_the_latch_back_behind_the_fence():
    source = text("reconfigure.sh")
    on_exit = source[source.index("on_exit() {"):source.index("trap 'FAILED_LINE=$LINENO' ERR")]
    assert "trap '' INT TERM HUP" in on_exit
    rest = on_exit[on_exit.index("        *)"):]
    ordered(rest, ["traffic_fence_on", 'systemctl stop "$SERVICE"', "rollback_v1", "restore_profile_dropin",
                   "verify_started", 'env_check "$(main_pid)" "$ROLLBACK_DIR/env.before"',
                   "traffic_fence_proven running", "traffic_fence_off", "start_writers", "RECONFIGURE_ROLLED_BACK"])
    # Phase dropin: a fence set in it is lifted only once proven.
    dropin = on_exit[on_exit.index("        dropin)"):on_exit.index("        exposed)")]
    ordered(dropin, ["restore_profile_dropin", "traffic_fence_proven running && traffic_fence_off",
                     "RECONFIGURE_ROLLED_BACK"])
    rollback = source[source.index("rollback_v1() {"):source.index("on_exit() {")]
    ordered(rollback, ["e2_settle", "v1_latch", "e2 rollback-dry rollback", "e2 rollback rollback --apply",
                       "e2_settle", "prepared"])
    # The latch is read only once the E2 unit has ended.
    assert "systemctl stop \"$E2_UNIT\"" in source[source.index("e2_settle() {"):]


def test_the_backup_window_order_and_its_only_success():
    source = text("backup-window.sh")
    body = source[source.index("# ================================================================ preflight"):]
    ordered(body, ["traffic_fence_ready", "acquire_deploy_lock", "identify_live", "verify_volume_encryption required",
                   "verify_process_isolation", "dr_profile_user", "env.approved", "fence_logins", "fence_holds || die",
                   "dr_create_point", "restore_service || die", "record create", "dr_inspect_point",
                   "dr_bound \"$POINT\" \"$LIVE_COMMIT\" \"$LIVE_REVISION\" fence", "attest inspect",
                   "record inspect", "VERIFY_RECORDED=1", "DONE=1", 'echo "BACKUP_VERIFIED $POINT"'])
    assert body.count("BACKUP_VERIFIED") == 1 and body.rstrip().endswith('echo "BACKUP_VERIFIED $POINT"')
    # The status the DR tool printed is checked, for this point, before anything is recorded or attested.
    lib = text("lib.sh")
    assert '[[ $status == backup_created && $named == "$POINT" ]]' in lib
    assert '[[ $status == contents_verified && $named == "$1" ]]' in lib
    create = lib[lib.index("dr_create_point() {"):lib.index("dr_inspect_point() {")]
    ordered(create, ["fence_holds", "mount --bind", "remount,bind,ro", "fence_holds", "--apply --authorize",
                     "fence_holds", "umount"])
    # The recorder is the one in the release being backed up: the previous release has none.
    assert 'RECORDER=$NEW_RELEASE/candidate/tools/ops_record_recovery.py' in source
    # A scheduled run needs the owner's approval for this release (the timer stays disabled until staging).
    assert "backup-schedule.approved" in source and "kalillac-backup-schedule v1" in source


def test_a_failed_backup_restores_the_service_and_records_the_failure():
    source = text("backup-window.sh")
    on_exit = source[source.index("on_exit() {"):source.index("trap 'FAILED_LINE=$LINENO' ERR")]
    assert "trap '' INT TERM HUP" in on_exit
    assert on_exit.index("restore_service") < on_exit.index('report_monitoring create "$(failure_text')
    assert "report_monitoring inspect" in on_exit and "BACKUP_FAILED_SERVICE_RESTORED" in on_exit
    assert "BACKUP_FAILED_SERVICE_NOT_RESTORED" in on_exit and "BACKUP_NOT_STARTED" in on_exit
    # A preflight failure is recorded too (it is a failed backup), never a replayed success line.
    preflight = on_exit[on_exit.index("PHASE == preflight"):on_exit.index("restore_service")]
    assert 'report_monitoring create ""' in preflight
    failure = source[source.index("failure_text() {"):source.index("on_exit() {")]
    assert "backup_created|contents_verified" in failure
    restore = source[source.index("restore_service() {"):source.index("on_exit() {")]
    for step in ("umount", "unfence_logins", "verify_effective_unit", "wait_healthy", "verify_running",
                 "OLD_CONFIG_HASH", "OLD_CEILING_HASH", "verify_flags", "verify_ceilings", "quiet.active",
                 "traffic_fence_on", "traffic_fence_off", "verify_process_isolation", "env_check"):
        assert step in restore, step
    # A restarted process gets edge traffic only after it is verified; a failed one is stopped and re-fenced.
    assert restore.index("traffic_fence_on") < restore.index("traffic_fence_off")
    assert "fence_logins" in restore[restore.index("traffic_fence_off"):]


def test_the_backup_evidence_is_public_material_only():
    source = text("backup-window.sh")
    prepare = source[source.index("evidence_prepare() {"):source.index("record() {")]
    assert re.findall(r"for name in ([^;]+);", prepare) == ["manifest.json manifest.json.sig COMPLETE"]
    for secret in ("RECOVERY_IDENTITY", "BACKUP_SIGNING_KEY", "BACKUP_ATTESTATION_KEY", "RECOVERY_CUSTODY"):
        assert secret not in prepare


# ---------------------------------------------------------------- C2: a failure once billing has been exposed
# reconfigure.sh's REAL on_exit and billing-authority functions, extracted and run in bash with the systemd, fence
# and verification edges replaced by recorders. Immediately after the edge reaches a billing-on process, payment
# obligations can exist: the failure handling must never turn billing off or stop reconciliation.
import os
import shutil as _shutil
import subprocess as _subprocess

_BASH = _shutil.which("bash")


def _function(text, name):
    start = text.index("\n" + name + "() {") + 1
    return text[start:text.index("\n}\n", start) + 3]


EXPOSURE_STUBS = r'''
set +e
T=$KD_T
command -v cygpath >/dev/null && T=$(cygpath -u "$T")
log() { echo "LOG $*" >>"$T/calls"; }
systemctl() {
    echo "systemctl $*" >>"$T/calls"
    case $1 in
        is-active) return "${KD_ACTIVE:-0}" ;;
        show) echo "${KD_SERVICE_STATE:-active}" ;;
    esac
}
traffic_fence_holds() { echo fence_holds >>"$T/calls"; return 1; }
traffic_fence_on() { echo FENCE_ON >>"$T/calls"; return "${KD_FENCE_RC:-0}"; }
traffic_fence_off() { echo FENCE_OFF >>"$T/calls"; }
traffic_fence_proven() { echo "FENCE_PROVEN $*" >>"$T/calls"; }
restore_profile_dropin() { echo RESTORE_DROPIN >>"$T/calls"; }
start_writers() { echo START_WRITERS >>"$T/calls"; }
rollback_v1() { echo ROLLBACK_V1 >>"$T/calls"; }
verify_started() { echo VERIFY_STARTED >>"$T/calls"; }
env_check() { echo ENV_CHECK >>"$T/calls"; }
policy_load() { echo "POLICY_LOAD $1" >>"$T/calls"; }
main_pid() { echo 4242; }
verify_public() { echo VERIFY_PUBLIC >>"$T/calls"; }
v1_latch() { echo "active prod-1 cccc"; }
health_ok() { :; }; verify_effective_unit() { :; }; verify_flags() { :; }; verify_ceilings() { :; }
SERVICE=kalillac.service; WRITER_UNITS=kalillac-jobs.service; PROFILE_NAME=C2; PROFILE_FILE=/etc/kalillac/C2.env
ROLLBACK_DIR=$T/rollback; ROLLBACK_PARENT=$T/parent; TRAFFIC_FENCED=1; DONE=0; FAILED_LINE=""; OLD_PID=1
RESTARTED=1; TRANSITION=${KD_TRANSITION:-0}; PHASE=$KD_PHASE
REG_COMMITTED=${KD_REG_COMMITTED:-0}; REG_RUN_DIR=""; REG_POINT=""
RELEASE_COMMIT=$(printf 'c%.0s' {1..40}); DEPLOYMENT_ID=prod-1
'''


def _on_exit(tmp_path, phase, **env):
    text = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    script = tmp_path / "exposure.sh"
    script.write_bytes((EXPOSURE_STUBS + _function(text, "on_exit") + "\non_exit 1\n").encode("utf-8"))
    done = _subprocess.run([_BASH, str(script)], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, KD_T=str(tmp_path), KD_PHASE=phase, **env))
    calls = (tmp_path / "calls").read_text(encoding="utf-8") if (tmp_path / "calls").exists() else ""
    return done, calls


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("transition", ["0", "1"])
@pytest.mark.parametrize("active", ["0", "3"])
def test_a_failure_immediately_after_billing_exposure_never_turns_billing_off(tmp_path, transition, active):
    done, calls = _on_exit(tmp_path, "exposed", KD_TRANSITION=transition, KD_ACTIVE=active)
    assert done.returncode == 1
    assert "RECONFIGURE_HALTED_BILLING_LIVE: MANUAL ACTION REQUIRED. Billing stays ON under profile C2" in done.stdout
    assert "RECONFIGURE_ROLLED_BACK" not in done.stdout
    # billing is not turned off: the profile's drop-in stays, no stop or restart, no previous policy, latch untouched
    for forbidden in ("RESTORE_DROPIN", "systemctl stop", "systemctl restart", "POLICY_LOAD BEFORE_", "ROLLBACK_V1",
                      "FENCE_OFF"):
        assert forbidden not in calls, forbidden
    # reconciliation keeps running: a stopped service is started again under the profile; stopped writers restart
    assert ("systemctl start kalillac.service" in calls) == (active != "0")
    assert ("START_WRITERS" in calls) == (transition == "1")


@pytest.mark.skipif(_BASH is None, reason="bash")
def test_before_exposure_the_failed_profile_is_still_rolled_back(tmp_path):
    # Negative control: still fenced (no payment obligation can exist yet), the previous configuration returns.
    done, calls = _on_exit(tmp_path, "restarted")
    assert "RESTORE_DROPIN" in calls and "POLICY_LOAD BEFORE_" in calls
    assert "RECONFIGURE_HALTED_BILLING_LIVE" not in done.stdout


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("fence_rc, service_state, disposition", [
    ("0", "active", "ACTIVE"),
    ("1", "inactive", "ACTIVE"),
    ("1", "active", "UNCONTAINED"),
])
def test_registration_commit_failure_keeps_the_new_profile_and_contains_the_service(
        tmp_path, fence_rc, service_state, disposition):
    done, calls = _on_exit(tmp_path, "restarted", KD_REG_COMMITTED="1", KD_FENCE_RC=fence_rc,
                           KD_SERVICE_STATE=service_state)
    assert done.returncode == 1
    assert f"RECONFIGURE_HALTED_REGISTRATION_{disposition}:" in done.stdout
    assert ("systemctl stop kalillac.service" in calls) == (fence_rc == "1")
    assert "RESTORE_DROPIN" not in calls and "FENCE_OFF" not in calls


@pytest.mark.skipif(_BASH is None or os.name != "posix", reason="bash, POSIX modes (install -m 700)")
def test_the_billing_authority_is_appended_and_kept(tmp_path):
    text = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    body = (EXPOSURE_STUBS + 'BILLING_AUTHORITY=$ROLLBACK_PARENT/profile/billing-authority\n'
            + _function(text, "record_billing_authority")
            + 'record_billing_authority; echo "rc=$?"; PROFILE_NAME=C2b; record_billing_authority; echo "rc=$?"\n')
    script = tmp_path / "authority.sh"
    script.write_bytes(body.encode("utf-8"))
    done = _subprocess.run([_BASH, str(script)], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, KD_T=str(tmp_path), KD_PHASE="exposed"))
    assert done.stdout.split() == ["rc=0", "rc=0"], done.stderr
    lines = (tmp_path / "parent" / "profile" / "billing-authority").read_text(encoding="utf-8").splitlines()
    assert [l.split(" since=")[0] for l in lines] == [
        "kalillac-billing-authority v1 release=" + "c" * 40 + " deployment=prod-1 profile=C2",
        "kalillac-billing-authority v1 release=" + "c" * 40 + " deployment=prod-1 profile=C2b"]


def test_billing_authority_is_persisted_before_the_edge_is_opened_and_refuses_billing_off():
    text = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    main = text[text.index("# ================================================================ verification (still fenced)"):]
    authority = main.index("record_billing_authority || die")
    assert main.index("wait_healthy \"$NEW_CWD\" same") < authority < main.index("record_active_profile || die \"the profile could not be recorded before exposure\"") \
        < main.index("PHASE=exposed") < main.index("traffic_fence_off || die") < main.index("verify_public")
    assert 'if [[ -e $BILLING_AUTHORITY ]] && ! is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then' in text
    # The refusal is part of the preflight (before any production change).
    assert text.index("if [[ -e $BILLING_AUTHORITY ]]") < text.index("PHASE=backup\nROLLBACK_DIR=")


# --- the restore handoff (restore-handoff.sh) ------------------------------------------------------------------


def _function(source, name):
    start = source.index(f"{name}() {{")
    return source[start:source.index("\n}\n", start) + 3]


def test_the_restore_handoff_runs_the_v1_tool_exactly_as_reconfigure_does():
    """No second recovery mechanism: the handoff's latch reader, service context and E2 runner are reconfigure.sh's."""
    handoff, reconfigure = text("restore-handoff.sh"), text("reconfigure.sh")
    for name in ("v1_latch", "service_context", "e2", "e2_settle", "e2_inputs_ok"):
        assert _function(handoff, name) == _function(reconfigure, name), name


def test_the_restore_handoff_order_fenced_until_verified():
    source = text("restore-handoff.sh")
    body = source[source.index("# ================================================================ 0. preflight"):]
    ordered(body, [
        'db_revision', 'verify_effective_unit "$NEW_RELEASE"',
        "runtime_credential_loaders_stopped", "runtime_credentials_ok", "e2_inputs_ok", "service_context",
        "v1_latch", "acquire_deploy_lock",
        'SELECT state FROM $DB_SCHEMA.account_registration_activation',
        'unactivated) ;;', 'active_zero_legacy)', 'credential_probe registration-unit', 'REG_ACTIVE=1 ;;',
        'restorecheck "${fenced[@]}"', "restore_binding qualified",      # the live qualification, judged whole
        'restore_binding restored "$RECOVERY_TARGET" --point "$RESTORE_POINT" --database "$DB_NAME"',
        '--identity "$IDENTITY" --files-root "$RECOVERY_FILES_ROOT"',     # the qualified database's own cluster
        '((REG_ACTIVE == 0)) || registration_rebind check || die',        # authorized for this target, read-only
        '((REG_ACTIVE == 0)) || REGISTRATION_CREDENTIAL_DEPLOYMENT=$DEPLOYMENT_ID',   # the recovery deployment, verified
        "traffic_fence_on",                                              # 1. nothing public from here
        "restore_fence_holds rotation $POST_MIGRATION_LOGIN_ROLES",       # the actual fence, before any change
        "rotate_runtime_credentials", "unfence_only $POST_MIGRATION_LOGIN_ROLES",
        "restore_fence_holds rebind",
        'e2 rebind-dry rebind --release-sha "$RELEASE_COMMIT" --expect-target "$IDENTITY"',
        'e2 rebind rebind --release-sha "$RELEASE_COMMIT" --expect-target "$IDENTITY" --apply',
        "e2_settle", '"active $DEPLOYMENT_ID $RELEASE_COMMIT"',
        'reconcile list --include-active --expect-target "$IDENTITY"',
        'reconcile apply --apply --expect-stripe-mode "$STRIPE_MODE" --include-active --expect-target "$IDENTITY"',
        "restore_binding reconciled",                                    # per account, not the exit code
        '--identity "$IDENTITY") \\',                                  # every account, on the qualified target
        'registration_rebind apply || die',                               # behind the fence, before the start
        '[[ $(restore_identity) == "$IDENTITY" ]]',                     # still the qualified target
        'systemctl start "$SERVICE"', "wait_healthy", 'runtime_credentials_consumed "$ROTATED_AT" "$NEW_PID"',
        'restored_filestore_served "$NEW_PID" || die',                  # the FileStore restored with it
        "verify_running", "verify_flags", "verify_process_isolation", "db_check",
        '((REG_ACTIVE == 0)) || verify_registration_contract || die',   # registration V2 live, still fenced
        "traffic_fence_proven running",                                  # the fence shown on the public path
        "traffic_fence_off",                                             # 6. exposure only after all of it
        "verify_public", "DONE=1", "KALILLAC_RESTORE_HANDOFF_COMPLETE"])
    assert body.count("traffic_fence_off") == 1 and body.count("KALILLAC_RESTORE_HANDOFF_COMPLETE") == 1


def test_a_halted_restore_handoff_stays_fenced():
    source = text("restore-handoff.sh")
    halt = _function(source, "halt_fenced")
    ordered(halt, ["traffic_fence_on",                                   # the edge first
                   'systemctl stop "$SERVICE"', "systemctl kill --signal=SIGKILL",
                   'systemctl stop "$unit"',
                   'latch=$(v1_latch 2>/dev/null)', '$latch == "active $DEPLOYMENT_ID "*',
                   'e2 refence refence --expect-target "$IDENTITY" --apply', "e2_settle", "kill -KILL",
                   "$REFENCE_VERIFIED", "NOLOGIN", "pg_terminate_backend", "halt_verify"])
    assert "traffic_fence_off" not in halt
    on_exit = _function(source, "on_exit")
    ordered(on_exit, ["if ((DONE)); then exit 0; fi", "trap '' INT TERM HUP", "halt_fenced",
                      'if [[ -z $HALT_UNVERIFIED ]]; then', "RESTORE_HANDOFF_HALTED in phase $PHASE",
                      "halt_unverified", "RESTORE_HANDOFF_HALTED_UNVERIFIED in phase $PHASE"])
    # Success is printed only after the verification, never before it.
    assert on_exit.index("halt_fenced") < on_exit.index("RESTORE_HANDOFF_HALTED in phase $PHASE")


def test_an_unverified_halt_blocks_every_rerun_from_the_preflight():
    source = text("restore-handoff.sh")
    body = source[source.index("# ================================================================ 0. preflight"):]
    ordered(body, ["UNVERIFIED_HALT=$ROLLBACK_PARENT/restore-handoff-unverified-$DB_NAME",
                   "[[ ! -e $UNVERIFIED_HALT && ! -L $UNVERIFIED_HALT ]]", "db_revision", "acquire_deploy_lock",
                   "traffic_fence_on"])


def test_the_halt_reads_the_v1_tools_own_verified_refence_and_the_fences_own_lines():
    """The halt's patterns are exactly what the tools print: the refence summary json.dumps(..., sort_keys=True)
    (v1_security_transition.run) and restorecheck.py --fence's check line for V1 authority."""
    import json
    source = text("restore-handoff.sh")
    pattern = re.search(r"readonly REFENCE_VERIFIED='([^']+)'", source).group(1)
    summary = {"command": "refence", "to": "fenced", "applied": True, "sessions_ended": 2, "logins": 0,
               "sessions_remaining": 0}
    assert re.fullmatch(pattern, json.dumps(summary, sort_keys=True))
    for unfenced in ({**summary, "sessions_remaining": 1}, {**summary, "logins": 1},
                     {k: v for k, v in summary.items() if k not in ("logins", "sessions_remaining")}):
        assert not re.fullmatch(pattern, json.dumps(unfenced, sort_keys=True))
    line = json.dumps({"check": "v1_authority_logins", "value": "0", "ok": True}, sort_keys=True)
    assert f"'{line}'" in _function(source, "halt_verify")
    assert 'print(json.dumps(result, sort_keys=True))' in text("restorecheck.py")


def test_the_restore_handoff_takes_no_receipt_as_recovery_authority():
    """B3: no success line, revision grep, file age or exit code alone. The qualification is run live and judged
    whole; a rerun continues only exactly the recorded binding; the fence is read live before each change."""
    source = text("restore-handoff.sh")
    body = source[source.index("# ================================================================ 0. preflight"):]
    for trusted in ("RESTORE_RECEIPT", "stat -c %Y", "grep -qx RESTORE_QUALIFIED", "RECEIPT_MAX_AGE"):
        assert trusted not in source, trusted
    binding = _function(source, "qualification_binding")
    for field in ("point=", "identity=", "database=", "revision=", "deployment=", "release=",
                  "$RESTORE_POINT", "$DB_NAME", "$DB_REVISION", "$DEPLOYMENT_ID", "$RELEASE_COMMIT"):
        assert field in binding, field
    assert '[[ $recorded == "$(qualification_binding "$IDENTITY")" ]]' in body
    assert 'restorecheck --fence "${fenced[@]}"' in _function(source, "restore_fence_holds")
    assert 'restore_binding fence "$out"' in _function(source, "restore_fence_holds")
    assert '--identity "$IDENTITY"' in _function(source, "restore_fence_holds")
    # restorecheck's target_identity and the handoff's own reading are the same expression.
    restorecheck = text("restorecheck.py")
    assert "system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text" in restorecheck
    assert "system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text" in _function(
        source, "restore_identity")



# ---------------------------------------------------------------- B5: account recovery before payments
# reconfigure.sh's REAL recovery_gate and recovery_ready, extracted and run in bash; die records the refusal.
GATE_STUBS = r"""
set +e
T=$KD_T
command -v cygpath >/dev/null && T=$(cygpath -u "$T")
die() { echo "DIE $*"; exit 3; }
log() { :; }
stat() { [[ $1 == -c ]] && { echo "${KD_MODE:-root 600}"; return 0; }; command stat "$@"; }
is_on()  { local ref=${1}FLAGS_ON; [[ " ${!ref-} " == *" $2 "* ]]; }
readonly RECOVERY_FLAG=KALILLAC_ACCOUNT_RECOVERY_ENABLED
ROLLBACK_PARENT=$T/parent
RECOVERY_READINESS=$ROLLBACK_PARENT/profile/recovery-readiness
RECOVERY_STAGING=$ROLLBACK_PARENT/recovery-staging.approved
RELEASE_COMMIT=$(printf 'c%.0s' {1..40}); DEPLOYMENT_ID=${KD_DEPLOYMENT-prod-1}
BEFORE_FLAGS_ON=$KD_BEFORE; PROFILE_POLICY_FLAGS_ON=$KD_PROFILE
"""

C = "c" * 40
RECOVERY, BILLING = "KALILLAC_ACCOUNT_RECOVERY_ENABLED", "KALILLAC_BILLING_ENABLED"
READY = f"kalillac-recovery-readiness v1 release={C} deployment=prod-1 profile=C2 verified=2026-12-05T10:00:00Z"
ATTESTED = f"kalillac-recovery-staging v1 {C} passed"


def _gate(tmp_path, before, profile, readiness=READY, staging=ATTESTED, **env):
    text = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    (tmp_path / "parent" / "profile").mkdir(parents=True, exist_ok=True)
    if readiness is not None:
        (tmp_path / "parent" / "profile" / "recovery-readiness").write_bytes((readiness + "\n").encode())
    if staging is not None:
        (tmp_path / "parent" / "recovery-staging.approved").write_bytes((staging + "\n").encode())
    script = tmp_path / "gate.sh"
    script.write_bytes((GATE_STUBS + _function(text, "recovery_ready") + _function(text, "recovery_gate")
                        + 'recovery_gate; echo "GATE_PASSED turns_on=$BILLING_TURNS_ON"\n').encode("utf-8"))
    done = _subprocess.run([_BASH, str(script)], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, KD_T=str(tmp_path), KD_BEFORE=" ".join(before),
                                    KD_PROFILE=" ".join(profile), **env))
    return done.stdout + done.stderr


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("before,profile,expected", [
    pytest.param([], [], "GATE_PASSED turns_on=0", id="no-billing"),
    pytest.param([], [RECOVERY], "GATE_PASSED turns_on=0", id="recovery-alone-C2"),
    pytest.param([RECOVERY], [RECOVERY, BILLING], "GATE_PASSED turns_on=1", id="billing-after-verified-recovery-C3"),
    pytest.param([RECOVERY, BILLING], [RECOVERY, BILLING], "GATE_PASSED turns_on=0", id="billing-already-on"),
])
def test_billing_is_turned_on_only_after_verified_account_recovery(tmp_path, before, profile, expected):
    assert expected in _gate(tmp_path, before, profile)


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("case,refusal", [
    ("billing_without_recovery", "must keep account recovery on"),
    ("billing_with_recovery_in_the_same_step", "apply profile C2 first"),
    ("recovery_turned_off_under_billing", "must keep account recovery on"),
    ("no_readiness", "does not hold a verified recovery readiness"),
    ("readiness_of_another_release", "does not hold a verified recovery readiness"),
    ("readiness_of_another_deployment", "does not hold a verified recovery readiness"),
    ("readiness_not_root_600", "does not hold a verified recovery readiness"),
    ("readiness_without_deployment", "does not hold a verified recovery readiness"),
    ("no_staging_attestation", "must hold the owner's attestation"),
    ("staging_attestation_of_another_release", "must hold the owner's attestation"),
])
def test_paid_activation_without_verified_recovery_is_refused(tmp_path, case, refusal):
    before, profile, kwargs, env = [RECOVERY], [RECOVERY, BILLING], {}, {}
    if case == "billing_without_recovery":
        before, profile = [], [BILLING]
    elif case == "billing_with_recovery_in_the_same_step":
        before = []
    elif case == "recovery_turned_off_under_billing":
        before, profile = [RECOVERY, BILLING], [BILLING]
    elif case == "no_readiness":
        kwargs = {"readiness": None}
    elif case == "readiness_of_another_release":
        kwargs = {"readiness": READY.replace(C, "d" * 40)}
    elif case == "readiness_of_another_deployment":
        kwargs = {"readiness": READY.replace("prod-1", "prod-2")}
    elif case == "readiness_not_root_600":
        env = {"KD_MODE": "root 644"}
    elif case == "readiness_without_deployment":            # no DEPLOYMENT_ID: even a record without one refuses
        env = {"KD_DEPLOYMENT": ""}
        kwargs = {"readiness": READY.replace("deployment=prod-1", "deployment=")}
    elif case == "no_staging_attestation":
        kwargs = {"staging": None}
    elif case == "staging_attestation_of_another_release":
        kwargs = {"staging": ATTESTED.replace(C, "d" * 40)}
    out = _gate(tmp_path, before, profile, **kwargs, **env)
    assert "GATE_PASSED" not in out and "DIE" in out and refusal in out, out


def test_the_recovery_route_is_verified_live_before_billing_and_before_exposure():
    text = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    # The gate is part of the preflight (check and apply), before any production change.
    assert text.index("\nrecovery_gate\n") < text.index("PHASE=backup\nROLLBACK_DIR=")
    assert text.index("\nrecovery_gate\n") < text.index("if ((BILLING_TURNS_ON)); then\n    verify_recovery_route")
    assert text.index('identify_live "$NEW_RELEASE"') < text.index("if ((BILLING_TURNS_ON)); then\n    verify_recovery_route")
    main = text[text.index("# ================================================================ verification (still fenced)"):]
    # The restarted process serves the reset route before the edge is opened, and the readiness is recorded only
    # once the profile is verified.
    assert main.index('verify_recovery_route "$NEW_PID" || die') < main.index("traffic_fence_off || die")
    assert 'verify_recovery_route "$OLD_PID" || die' in text and "OLD_PID=$LIVE_PID" in text
    assert main.index("verify_public") < main.index("record_recovery_readiness || die")
    probe = _function(text, "verify_recovery_route")
    assert "/api/account/recovery/confirm" in probe and "/request" not in probe       # never sends an email
    assert """'{"error":"invalid_or_expired_token"} 400'""" in probe


# reconfigure.sh's REAL verify_recovery_route, run in bash against a stand-in for the running process: curl answers
# as the application's request-origin guard and reset route do (request_guard.has_canonical_origin: exactly one
# Origin field, byte-equal to the configured origin; candidate/tests/test_unsafe_request_guard.py proves the real
# application answers so). KD_APP selects a broken application.
PROBE_STUBS = r"""
set +e
T=$KD_T
command -v cygpath >/dev/null && T=$(cygpath -u "$T")
log() { echo "LOG $*"; }
LOCAL_BASE=http://127.0.0.1:8001
proc_env() { [[ $1 == 4242 && $2 == KALILLAC_SITE_ORIGIN ]] && printf '%s' "$KD_ORIGIN"; }
curl() {
    local origins=() arg url body prev=""
    for arg in "$@"; do
        [[ $prev == -H && $arg == Origin:* ]] && origins+=("${arg#Origin: }")
        [[ $prev == --data ]] && body=$arg
        [[ $arg == http* ]] && url=$arg
        prev=$arg
    done
    printf '%s|%s|%s\n' "$url" "${origins[*]-}" "$body" >>"$T/requests"
    if [[ $KD_APP != open_guard && ( ${#origins[@]} != 1 || ${origins[0]} != "$KD_CONFIGURED" ) ]]; then
        printf '%s' '{"error":"origin_rejected"} 403'
    elif [[ $KD_APP == unmounted ]]; then
        printf '%s' '{"detail":"Not Found"} 404'
    else
        printf '%s' '{"error":"invalid_or_expired_token"} 400'
    fi
}
"""
PROBE_BODY = '{"token": "kalillac-readiness-probe", "password": "kalillac-readiness-probe"}'
SITE = "https://kalillac.ai"


def _probe(tmp_path, origin=SITE, configured=SITE, app="real"):
    text = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    script = tmp_path / "probe.sh"
    script.write_bytes((PROBE_STUBS + _function(text, "verify_recovery_route")
                        + 'verify_recovery_route 4242 && echo PROBE_PASSED\n').encode("utf-8"))
    done = _subprocess.run([_BASH, str(script)], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, KD_T=str(tmp_path), KD_ORIGIN=origin, KD_CONFIGURED=configured,
                                    KD_APP=app))
    requests = (tmp_path / "requests").read_text().splitlines() if (tmp_path / "requests").exists() else []
    return done.stdout + done.stderr, requests


@pytest.mark.skipif(_BASH is None, reason="bash")
def test_the_recovery_probe_sends_the_configured_origin_and_proves_the_guard_still_rejects_others(tmp_path):
    out, requests = _probe(tmp_path)
    assert "PROBE_PASSED" in out, out
    url = "http://127.0.0.1:8001/api/account/recovery/confirm"
    assert requests == [f"{url}|{SITE}|{PROBE_BODY}",                           # reaches the route
                        f"{url}|https://kalillac-readiness-probe.invalid|{PROBE_BODY}",   # still rejected
                        f"{url}||{PROBE_BODY}"]                                 # still rejected


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("origin,configured,app,refusal,sent", [
    pytest.param("", SITE, "real", "no exact https KALILLAC_SITE_ORIGIN", 0, id="process-without-origin"),
    pytest.param("http://kalillac.ai", SITE, "real", "no exact https KALILLAC_SITE_ORIGIN", 0, id="not-https"),
    pytest.param("https://kalillac.ai/", SITE, "real", "no exact https KALILLAC_SITE_ORIGIN", 0, id="trailing-slash"),
    pytest.param("https://kalillac.ai\nOrigin: x", SITE, "real", "no exact https", 0, id="header-injection"),
    pytest.param(SITE, "https://www.kalillac.ai", "real", "did not reach the reset route", 1, id="another-origin"),
    pytest.param(SITE, SITE, "unmounted", "did not reach the reset route", 1, id="route-not-mounted"),
    pytest.param(SITE, SITE, "open_guard", "a foreign origin was not rejected", 2, id="guard-removed"),
])
def test_the_recovery_probe_fails_unless_the_route_answers_the_canonical_origin_alone(tmp_path, origin, configured,
                                                                                       app, refusal, sent):
    out, requests = _probe(tmp_path, origin=origin, configured=configured, app=app)
    assert "PROBE_PASSED" not in out and refusal in out, out
    assert len(requests) == sent


# ---------------------------------------------------------------- RH-2: the halt is verified, never assumed
# restore-handoff.sh's REAL halt (halt_fenced, halt_verify, halt_unverified, on_exit and their helpers), extracted and
# run in bash. Every outside effect is a stub driven by KD_* variables: systemd, nft, psql, pgrep, the V1 tool and
# restorecheck.py. Each case injects partial or complete cleanup failures; success may be printed only when every
# condition is read back as established.
HALT_STUBS = r"""
set +e
T=$KD_T
command -v cygpath >/dev/null && T=$(cygpath -u "$T")
CALLS=$T/calls
log() { :; }
sleep() { :; }
timeout() { shift 3; "$@"; }
id() { [[ $1 == -u ]] && { echo 33; return 0; }; command id "$@"; }
sql_names() { local n out=""; for n in "$@"; do out+="${out:+,}'$n'"; done; printf 'ARRAY[%s]::name[]' "${out:-NULL}"; }
systemctl() {
    echo "systemctl $*" >>"$CALLS"
    [[ ${KD_SYSTEMD_DOWN:-0} == 1 ]] && return 1
    case "$1 $2" in
        "stop $SERVICE") return "${KD_STOP:-0}" ;;
        "stop kalillac-"*) return "${KD_UNIT_STOP:-0}" ;;
        "kill --signal=SIGKILL") return "${KD_KILL:-0}" ;;
        "is-enabled $SERVICE") echo enabled ;;
        "disable --quiet") return "${KD_DISABLE:-0}" ;;
        "show -p")
            case "$3 $5" in
                "ActiveState $SERVICE") echo "${KD_SERVICE_STATE:-inactive}" ;;
                "MainPID $SERVICE") echo "${KD_MAINPID:-0}" ;;
                "ActiveState "*) echo "${KD_UNIT_STATE:-inactive}" ;;
            esac ;;
    esac
}
traffic_fence_on() { echo "traffic_fence_on" >>"$CALLS"; return "${KD_EDGE_ON:-0}"; }
traffic_fence_holds() { return "${KD_EDGE_HOLDS:-0}"; }
traffic_fence_proven() { echo "traffic_fence_proven $*" >>"$CALLS"; return "${KD_EDGE_PATH:-0}"; }
nft() { [[ ${KD_EDGE_HOLDS:-0} == 0 ]] || return 1
        printf 'table inet %s {\n\tchain output {\n' "$TRAFFIC_TABLE"
        printf '\t\tmeta skuid %s tcp dport %s counter packets 0 bytes 0 reject with tcp reset\n' \
            "${KD_EDGE_RULE_USER:-www-data}" "${KD_EDGE_RULE_PORT:-8000}"
        printf '\t}\n}\n'; }
v1_latch() { [[ ${KD_DB_DOWN:-0} == 1 || ( -n ${KD_LATCH+x} && -z $KD_LATCH ) ]] && return 1
             printf '%s' "${KD_LATCH:-active prod-1 $(printf 'c%.0s' {1..40})}"; }
e2() { echo "e2 $*" >>"$CALLS"
       [[ ${KD_REFENCE_HANGS:-0} == 1 ]] && command sleep 3
       [[ ${KD_DB_DOWN:-0} == 1 ]] && { echo "unexpected_error OperationalError"; return 1; }
       [[ -n ${KD_REFENCE_OUT+x} ]] && { printf '%s\n' "$KD_REFENCE_OUT"; return "${KD_REFENCE_RC:-0}"; }
       printf '{"applied": true, "command": "refence", "logins": 0, "sessions_ended": 1, '
       printf '"sessions_remaining": 0, "to": "fenced"}\n'
       return "${KD_REFENCE_RC:-0}"; }
e2_settle() { return 0; }
runuser() {
    local sql=${!#}
    echo "psql $sql" | tr '\n' ' ' >>"$CALLS"; echo >>"$CALLS"
    [[ ${KD_DB_DOWN:-0} == 1 ]] && return 2
    case $sql in
        *"ALTER ROLE"*) return "${KD_NOLOGIN_RC:-0}" ;;
        *pg_terminate_backend*) echo 1; return "${KD_TERMINATE_RC:-0}" ;;
        *"SELECT count(*) FROM pg_catalog.pg_stat_activity"*) echo "${KD_SESSIONS:-0}" ;;
    esac
}
pgrep() { [[ ${KD_PGREP_FAILS:-0} == 1 ]] && return 3; [[ -n ${KD_PROCS:-} ]] || return 1; printf '%s\n' $KD_PROCS; }
restorecheck() {
    [[ ${KD_DB_DOWN:-0} == 1 ]] && return 2
    local check ok broken=""
    for check in target_identity revision prepared_transactions fenced_roles_present fenced_roles_that_can_log_in \
                 v1_authority_logins application_sessions_open; do
        ok=true; [[ " ${KD_BROKEN:-} " == *" $check "* ]] && { ok=false; broken+=" $check"; }
        printf '{"check": "%s", "ok": %s, "value": "0"}\n' "$check" "$ok"
    done
    if [[ -n $broken ]]; then echo "FENCE_BROKEN${broken}"; return 2; fi
    echo FENCE_HOLDS
}
restore_binding() { [[ $1 == fence ]] && grep -qx FENCE_HOLDS "$2" && echo fence_holds; }
SERVICE=kalillac.service SVC_USER=kalillac EDGE_USER=${KD_EDGE_USER-www-data} LISTEN_PORT=8000
TRAFFIC_TABLE=kalillac_traffic_fence POST_MIGRATION_LOGIN_ROLES="kalillac_app kalillac_worker"
DB_OS_USER=postgres DB_NAME=kalillac DB_REVISION=0039_billing_closure_guard DEPLOYMENT_ID=prod-1
IDENTITY=7311234567890123456:16384 RELEASE_SHORT=cccccccccccc TS=20261205T000000Z E2_UNIT=""
REBIND_APPLIED=${KD_REBIND:-1} PHASE=${KD_PHASE:-reconciliation} FAILED_LINE=342 DONE=0
ROLLBACK_PARENT=$T ROLLBACK_DIR=$T/run
mkdir -p "$ROLLBACK_DIR/state"; : >"$CALLS"
[[ -z ${KD_UNITS:-} ]] || printf '%s\n' $KD_UNITS >"$ROLLBACK_DIR/reconcile-units"
"""


def _halt(tmp_path, **env):
    source = text("restore-handoff.sh")
    block = source[source.index("# ---------------------------------------------------------------- the halt: fenced"):
                   source.index('FAILED_LINE=""\ntrap')]
    script = tmp_path / "halt.sh"
    script.write_bytes((HALT_STUBS + _function(source, "restore_fence_holds") + block
                        + "UNVERIFIED_HALT=$T/restore-handoff-unverified-kalillac\non_exit 1\n").encode())
    done = _subprocess.run([_BASH, str(script)], capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, KD_T=str(tmp_path), **{k: str(v) for k, v in env.items()}))
    calls = (tmp_path / "calls").read_text(encoding="utf-8") if (tmp_path / "calls").exists() else ""
    evidence = tmp_path / "run" / "state" / "halt.txt"
    return done.returncode, done.stdout + done.stderr, calls, evidence.read_text() if evidence.exists() else ""


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("env", [{}, {"KD_REBIND": 0, "KD_LATCH": "active restored-7 -"}, {"KD_PHASE": "exposed"}],
                         ids=["committed_rebind_refenced", "no_rebind_restored_fence", "exposure_failed"])
def test_a_halt_whose_every_condition_is_shown_reports_halted(tmp_path, env):
    code, out, calls, evidence = _halt(tmp_path, **env)
    assert code != 0 and "RESTORE_HANDOFF_HALTED in phase" in out and "Verified live" in out, out
    assert "UNVERIFIED" not in out and not (tmp_path / "restore-handoff-unverified-kalillac").exists()
    assert "disable" not in calls
    for check in ("edge_fence", "service_stopped", "transient_units_ended", "application_processes",
                  "database_fence", "s_and_p_fenced", "login_role_sessions"):
        assert f"halt check {check} verified" in evidence, check
    # The edge fence before the service stop; every cleanup statement before any verification read.
    assert calls.index("traffic_fence_on") < calls.index("systemctl stop kalillac.service")
    assert ("e2 refence refence" in calls) == (env.get("KD_REBIND", 1) == 1)


UNVERIFIED_CASES = {
    # partial cleanup failures
    "stop_failed_but_killed": ({"KD_STOP": 1}, ["service_stop"]),
    "service_still_running": ({"KD_STOP": 1, "KD_KILL": 1, "KD_SERVICE_STATE": "deactivating", "KD_MAINPID": 4242},
                              ["service_stop", "service_kill", "service_stopped"]),
    "application_process_left": ({"KD_PROCS": "4243 4244"}, ["application_processes"]),
    "reconciliation_unit_left": ({"KD_UNITS": "kalillac-restore-reconcile-cccc-x-apply.service",
                                  "KD_UNIT_STATE": "active", "KD_UNIT_STOP": 1},
                                 ["transient_unit_stop", "transient_units_ended"]),
    "refence_failed": ({"KD_REFENCE_RC": 1, "KD_REFENCE_OUT": "failed: S and P are not shown fenced"},
                       ["v1_refence", "s_and_p_fenced"]),
    "refence_without_verified_counts": ({"KD_REFENCE_OUT": '{"applied": true, "command": "refence", '
                                                           '"sessions_ended": 3, "to": "fenced"}'},
                                        ["v1_refence", "s_and_p_fenced"]),
    "refence_hung": ({"KD_REFENCE_HANGS": 1}, ["v1_refence", "s_and_p_fenced"]),
    "latch_unreadable": ({"KD_REBIND": 0, "KD_LATCH": ""}, ["v1_latch_read", "s_and_p_fenced"]),
    "nologin_failed": ({"KD_NOLOGIN_RC": 1, "KD_BROKEN": "fenced_roles_that_can_log_in"},
                       ["login_roles_nologin", "database_fence"]),
    "sp_login_left": ({"KD_BROKEN": "v1_authority_logins"}, ["database_fence", "s_and_p_fenced"]),
    "application_session_left": ({"KD_BROKEN": "application_sessions_open"}, ["database_fence"]),
    "session_left_in_another_database": ({"KD_SESSIONS": 2}, ["login_role_sessions"]),
    "terminate_failed": ({"KD_TERMINATE_RC": 1}, ["login_role_sessions_end"]),
    "edge_fence_refused": ({"KD_EDGE_ON": 1, "KD_EDGE_HOLDS": 1}, ["edge_fence_on", "edge_fence"]),
    "edge_rule_for_another_port": ({"KD_EDGE_RULE_PORT": 9000}, ["edge_fence"]),
    "edge_rule_for_another_user": ({"KD_EDGE_RULE_USER": "nobody"}, ["edge_fence"]),
    "no_edge_user": ({"KD_EDGE_USER": ""}, ["edge_fence"]),
    "public_path_not_shown_refused": ({"KD_EDGE_PATH": 1}, ["edge_fence"]),
    "process_list_unreadable": ({"KD_PGREP_FAILS": 1}, ["application_processes"]),
    # complete failure: nothing answers
    "complete_failure": ({"KD_SYSTEMD_DOWN": 1, "KD_DB_DOWN": 1, "KD_EDGE_ON": 1, "KD_EDGE_HOLDS": 1,
                          "KD_PGREP_FAILS": 1, "KD_DISABLE": 1},
                         ["edge_fence_on", "service_stop", "service_kill", "v1_latch_read", "v1_refence",
                          "login_roles_nologin", "login_role_sessions_end", "edge_fence", "service_stopped",
                          "application_processes", "database_fence", "s_and_p_fenced", "login_role_sessions",
                          "service_disable"]),
}


@pytest.mark.skipif(_BASH is None, reason="bash")
@pytest.mark.parametrize("case", sorted(UNVERIFIED_CASES))
def test_a_halt_that_cannot_show_a_condition_is_unverified_and_blocks_startup(tmp_path, case):
    env, unverified = UNVERIFIED_CASES[case]
    code, out, calls, evidence = _halt(tmp_path, **env)
    lines = out.splitlines()
    assert code != 0
    assert not any(line.startswith("RESTORE_HANDOFF_HALTED in phase") for line in lines), out
    assert "Verified live" not in out
    assert any(line.startswith("RESTORE_HANDOFF_HALTED_UNVERIFIED in phase") for line in lines), out
    named = next(line for line in lines if "NOT ESTABLISHED:" in line).split(":", 1)[1].split()
    assert set(unverified) <= set(named), (named, unverified)
    assert "OPERATOR INTERVENTION REQUIRED" in out
    # No automatic start: the service is disabled (or its failure recorded), and the rerun is blocked.
    assert "systemctl disable --quiet kalillac.service" in calls
    record = (tmp_path / "restore-handoff-unverified-kalillac").read_text()
    assert "not_established=" in record and all(name in record for name in unverified)
    assert "service_enabled_before=" in record
    # Every cleanup failure is reported, none suppressed; the evidence holds fixed identifiers only.
    for name in unverified:
        assert f" {name} " in out and f" {name} " in evidence
    assert "S and P are not shown fenced" not in out          # the tool's own output stays in its evidence file
    # The edge fence is never lifted by a halt.
    assert "traffic_fence_off" not in calls

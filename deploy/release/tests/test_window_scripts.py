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
           "rollback.sh", "package.sh")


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
                      "wait_healthy", "traffic_fence_off"])


def test_after_the_migration_only_the_post_migration_roles_log_in_and_old_workers_stay_out():
    source = text("window.sh")
    after = source[source.index("migration_unit upgrade keep"):]
    assert 'unfence_only $POST_MIGRATION_LOGIN_ROLES' in after
    assert "unfence_logins" not in after[:after.index("restore_previous") if "restore_previous" in after else None]
    ordered(after, ["old_release_processes", "traffic_fence_on", "unfence_only $POST_MIGRATION_LOGIN_ROLES",
                    'verify_process_isolation "$NEW_PID" required', "traffic_fence_off", "verify_public",
                    "writers_restart new"])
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
                   "latch_is_bound", "traffic_fence_off", "verify_public", "start_writers", "active.env",
                   'echo "KALILLAC_PROFILE_${PROFILE_NAME}_ACTIVE"'])
    assert body.count("KALILLAC_PROFILE_${PROFILE_NAME}_ACTIVE") == 1
    assert 'ENV_EXPECT_NEXT="KALILLAC_RELEASE_SHA=$RELEASE_COMMIT KALILLAC_DEPLOYMENT_ID=$DEPLOYMENT_ID"' in body


def test_a_failed_commercial_activation_rolls_the_latch_back_behind_the_fence():
    source = text("reconfigure.sh")
    on_exit = source[source.index("on_exit() {"):source.index("trap 'FAILED_LINE=$LINENO' ERR")]
    assert "trap '' INT TERM HUP" in on_exit
    rest = on_exit[on_exit.index("        *)"):]
    ordered(rest, ["traffic_fence_on", 'systemctl stop "$SERVICE"', "rollback_v1", "restore_profile_dropin",
                   "verify_started", 'env_check "$(main_pid)" "$ROLLBACK_DIR/env.before"', "traffic_fence_off",
                   "start_writers", "RECONFIGURE_ROLLED_BACK"])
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

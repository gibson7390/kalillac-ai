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
            "recoverycheck.py", "restorecheck.py", "provision_roles.py"} <= files
    assert profiles == {p.name for p in (HERE / "profiles").glob("*.env.template")}
    for name in files:
        assert (HERE / name).is_file(), name


@pytest.mark.parametrize("name", ["window.sh", "backup-window.sh"])
def test_the_dr_tool_never_runs_as_root(name):
    # recovery.py refuses root (root_execution_refused) and any collection not private to its user.
    joined = text(name).replace("\\\n", " ")       # one logical command per line
    runs = [line for line in joined.splitlines()
            if re.search(r'"\$RECOVERY_TOOL" (inspect|create|restore|register-target|retention|"\$)', line)]
    assert runs
    for line in runs:
        assert 'runuser -u "$RECOVERY_OS_USER"' in line, line
    assert "recovery_user_ok" in text(name)


def test_the_migration_window_requires_the_rehearsal_and_encryption_before_the_fence():
    source = text("window.sh")
    gate = source.index('"$KD_DIR/rehearsalcheck.py"')
    encryption = source.index("verify_volume_encryption required")
    fence = source.index("\nfence_logins\n")
    lock = source.index("\nacquire_deploy_lock\n")
    migrate = source.index('run_alembic upgrade "$DB_REVISION"')
    assert gate < lock < fence < migrate and encryption < fence
    for flag in ('--source-sha "$PREVIOUS_COMMIT"', '--source-revision "$PREVIOUS_DB_REVISION"',
                 '--release-commit "$RELEASE_COMMIT"', '--release-revision "$DB_REVISION"'):
        assert flag in source
    assert "MIGRATE\\ *)" in source            # the typed cutover authorization is still required


def test_commercial_activation_requires_encryption_in_production():
    assert "verify_volume_encryption required" in text("reconfigure.sh")
    lib = text("lib.sh")
    body = lib[lib.index("verify_volume_encryption() {"):]
    assert "$ENVIRONMENT_KIND != production" in body[:600] and "die" in body[:600]


def test_the_backup_window_order_and_its_only_success():
    source = text("backup-window.sh")
    body = source[source.index("# ================================================================ preflight"):]
    order = ["verify_volume_encryption required", "acquire_deploy_lock", "identify_live", "fence_logins",
             "fence_holds || die", "mount --bind", "remount,bind,ro", "--apply --authorize", "restore_service || die",
             "record create", "inspect --collection", "attest inspect", "record inspect", "VERIFY_RECORDED=1",
             "DONE=1", 'echo "BACKUP_VERIFIED $POINT"']
    position = 0
    for step in order:                  # each step strictly after the one before it
        found = body.find(step, position)
        assert found >= 0, f"{step} missing or out of order"
        position = found + len(step)
    assert body.count("BACKUP_VERIFIED") == 1 and body.rstrip().endswith('echo "BACKUP_VERIFIED $POINT"')
    # The status the DR tool printed is checked, for this point, before anything is recorded or attested.
    assert '[[ $status == backup_created && $named == "$POINT" ]]' in body
    assert '[[ $status == contents_verified && $named == "$POINT" ]]' in body


def test_a_failed_backup_restores_the_service_and_records_the_failure():
    source = text("backup-window.sh")
    on_exit = source[source.index("on_exit() {"):source.index("trap 'FAILED_LINE=$LINENO' ERR")]
    assert on_exit.index("restore_service") < on_exit.index("record create")
    assert "record inspect" in on_exit and "BACKUP_FAILED_SERVICE_RESTORED" in on_exit
    assert "BACKUP_FAILED_SERVICE_NOT_RESTORED" in on_exit and "BACKUP_NOT_STARTED" in on_exit
    restore = source[source.index("restore_service() {"):source.index("on_exit() {")]
    for step in ("umount", "unfence_logins", "verify_effective_unit", "wait_healthy", "verify_running",
                 "OLD_CONFIG_HASH", "OLD_CEILING_HASH", "verify_flags", "verify_ceilings", "quiet.active"):
        assert step in restore, step


def test_the_backup_evidence_is_public_material_only():
    source = text("backup-window.sh")
    prepare = source[source.index("evidence_prepare() {"):source.index("record() {")]
    assert re.findall(r"for name in ([^;]+);", prepare) == ["manifest.json manifest.json.sig COMPLETE"]
    for secret in ("RECOVERY_IDENTITY", "BACKUP_SIGNING_KEY", "BACKUP_ATTESTATION_KEY", "RECOVERY_CUSTODY"):
        assert secret not in prepare

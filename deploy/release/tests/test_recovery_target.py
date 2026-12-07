"""The recovered database and FileStore come from one verified recovery point, under deploy/recovery's own name.

restore_binding.py `target` and `restored` over real directories laid out as deploy/recovery leaves them (the
identity file of register-target, the receipt and restore/files of restore); lib.sh's staging_environment_ok with
the kalillac_dr_* name of a registered target; restore-handoff.sh's REAL restored_filestore_served in bash.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
_spec = importlib.util.spec_from_file_location("restore_binding_for_targets", HERE / "restore_binding.py")
binding = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = binding
_spec.loader.exec_module(binding)

TARGET_ID = "0123456789abcdef" + "fedcba9876543210"
DATABASE = "kalillac_dr_0123456789abcdef"
POINT = "a" * 32
IDENTITY = "7:16384"           # the registered cluster (system_id "7"), the database oid


def target_dir(tmp_path, *, files=None, identity=None, receipt=None):
    root = tmp_path / "targets" / TARGET_ID
    (root / "restore" / "files").mkdir(parents=True)
    (root / "pg").mkdir()
    info = root.stat()
    value = {"format": 1, "purpose": "isolated-rehearsal", "id": TARGET_ID, "device": info.st_dev,
             "inode": info.st_ino, "database": DATABASE, "port": 55491, "user": "postgres", "system_id": "7"}
    value.update(identity or {})
    (root / ".kalillac-dr-target.json").write_text(json.dumps(value), encoding="utf-8")
    done = {"status": "restored_isolated_review_required", "point": POINT, "target": TARGET_ID, "identity": IDENTITY,
            "revision": "0039_billing_closure_guard", "source_sha": "b" * 40}
    done.update(receipt or {})
    (root / "restore" / "restored.json").write_text(json.dumps(done), encoding="utf-8")
    for name, content in (files if files is not None else {"ab/cd/blob-1": b"one", "ab/ef/blob-2": b"two" * 100}).items():
        path = root / "restore" / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def served_copy(tmp_path, root):
    served = tmp_path / "srv-files-r1"
    shutil.copytree(root / "restore" / "files", served)
    return served


def test_a_registered_target_names_its_own_database(tmp_path):
    root = target_dir(tmp_path)
    assert binding.target(str(root), database=DATABASE)[1] == TARGET_ID
    assert binding.main(["target", str(root), "--database", DATABASE]) == 0


@pytest.mark.parametrize("identity, database, reason", [
    ({}, "kalillac_rehearsal", "is not DB_NAME"),
    ({}, "kalillac_dr_fedcba9876543210", "is not DB_NAME"),
    ({"database": "kalillac_dr_fedcba9876543210"}, "kalillac_dr_fedcba9876543210", "is not DB_NAME"),
    ({"purpose": "production"}, DATABASE, "not a registration"),
    ({"format": 2}, DATABASE, "not a registration"),
    ({"id": "not-hex"}, DATABASE, "not a registration"),
    ({"inode": 1}, DATABASE, "registered for another directory"),
], ids=["another-database", "another-targets-database", "name-not-from-the-id", "wrong-purpose", "wrong-format",
        "invalid-id", "copied-identity-file"])
def test_anything_but_deploy_recoverys_registration_of_db_name_is_refused(tmp_path, identity, database, reason):
    root = target_dir(tmp_path, identity=identity)
    with pytest.raises(binding.Refused, match=reason):
        binding.target(str(root), database=database)


def test_the_database_and_the_served_filestore_come_from_the_same_point(tmp_path):
    root = target_dir(tmp_path)
    served = served_copy(tmp_path, root)
    out = binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served))
    assert re.fullmatch(r"files=2 bytes=303 tree=[0-9a-f]{64}", out)
    assert "blob" not in out                                     # counts and a digest, never a name


def test_an_empty_filestore_binds_as_empty(tmp_path):
    root = target_dir(tmp_path, files={})
    served = served_copy(tmp_path, root)
    assert binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served)).startswith("files=0 ")


def _change(served, how):
    if how == "content":
        (served / "ab" / "cd" / "blob-1").write_bytes(b"ONE")
    elif how == "extra":
        (served / "ab" / "later-blob").write_bytes(b"written after the point")
    elif how == "missing":
        (served / "ab" / "ef" / "blob-2").unlink()
    elif how == "extra-directory":
        (served / "zz").mkdir()


@pytest.mark.parametrize("how", ["content", "extra", "missing", "extra-directory"])
def test_a_filestore_that_is_not_exactly_the_points_is_refused(tmp_path, how):
    root = target_dir(tmp_path)
    served = served_copy(tmp_path, root)
    _change(served, how)
    with pytest.raises(binding.Refused, match="is not the restored point's FileStore"):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served))


def test_the_live_filestore_of_the_lost_system_is_refused(tmp_path):
    """The induced startup failure's cause, caught already here when RECOVERY_FILES_ROOT names it."""
    root = target_dir(tmp_path)
    live = tmp_path / "srv-files"
    shutil.copytree(root / "restore" / "files", live)
    (live / "ab" / "cd" / "blob-3").write_bytes(b"uploaded after the point")
    with pytest.raises(binding.Refused, match=r"\(1 differing entries\)"):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(live))


@pytest.mark.parametrize("receipt, failed, reason", [
    ({"point": "b" * 32}, False, "not this point's complete restore"),
    ({"status": "incomplete"}, False, "not this point's complete restore"),
    ({"target": "f" * 32}, False, "not this point's complete restore"),
    ({}, True, "restore into this target failed"),
], ids=["another-point", "incomplete", "another-target", "failed-restore"])
def test_a_receipt_that_is_not_this_points_complete_restore_is_refused(tmp_path, receipt, failed, reason):
    root = target_dir(tmp_path, receipt=receipt)
    if failed:
        (root / "restore" / "failed.json").write_text("{}", encoding="utf-8")
    served = served_copy(tmp_path, root)
    with pytest.raises(binding.Refused, match=reason):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served))


def test_the_served_filestore_is_a_copy_outside_the_target(tmp_path):
    root = target_dir(tmp_path)
    with pytest.raises(binding.Refused, match="a copy outside the recovery target"):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(root / "restore" / "files"))


def test_a_link_in_the_served_filestore_is_refused(tmp_path):
    root = target_dir(tmp_path)
    served = served_copy(tmp_path, root)
    try:
        (served / "ab" / "link").symlink_to(root / "restore" / "files" / "ab" / "cd" / "blob-1")
    except OSError:
        pytest.skip("symbolic links are not available")
    with pytest.raises(binding.Refused, match="symbolic link"):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served))


# --- staging accepts the registered kalillac_dr_* name, and nothing that weakens its isolation ----------------------

LIB = (HERE / "lib.sh").read_text(encoding="utf-8")


def _lib_function(name):
    start = LIB.index(f"\n{name}() {{") + 1
    return LIB[start:LIB.index("\n}\n", start) + 3]


@pytest.mark.skipif(BASH is None, reason="bash")
@pytest.mark.parametrize("change, registered, accepted, reason", [
    ({"DB_NAME": DATABASE, "RECOVERY_TARGET": f"/srv/kalillac-rehearsal/recovery-targets/{TARGET_ID}",
      "RECOVERY_FILES_ROOT": "/srv/kalillac-rehearsal/files-r1"}, True, True, ""),
    ({"DB_NAME": DATABASE, "RECOVERY_TARGET": f"/srv/kalillac-rehearsal/recovery-targets/{TARGET_ID}",
      "RECOVERY_FILES_ROOT": "/srv/kalillac-rehearsal/files-r1"}, False, False, "is not the database of the registered"),
    ({"DB_NAME": DATABASE}, True, False, "RECOVERY_TARGET and RECOVERY_FILES_ROOT are required"),
    ({"DB_NAME": DATABASE, "RECOVERY_TARGET": f"/srv/kalillac/recovery-targets/{TARGET_ID}",
      "RECOVERY_FILES_ROOT": "/srv/kalillac-rehearsal/files-r1"}, True, False, "RECOVERY_TARGET must lie under"),
    ({"DB_NAME": DATABASE, "RECOVERY_TARGET": f"/srv/kalillac-rehearsal/recovery-targets/{TARGET_ID}",
      "RECOVERY_FILES_ROOT": "/srv/kalillac/files"}, True, False, "RECOVERY_FILES_ROOT must lie under"),
    ({"DB_NAME": "kalillac_dr_0123", "RECOVERY_TARGET": "/srv/kalillac-rehearsal/t",
      "RECOVERY_FILES_ROOT": "/srv/kalillac-rehearsal/f"}, True, False, "registered kalillac_dr_* recovery target"),
    ({"DB_NAME": "kalillac"}, True, False, "registered kalillac_dr_* recovery target"),
    ({"DB_NAME": "kalillac_rehearsal_r1"}, True, True, ""),
], ids=["registered-target", "not-registered", "no-target", "target-outside-staging", "files-outside-staging",
        "not-a-dr-name", "production-database", "rehearsal-database"])
def test_staging_accepts_a_dr_database_only_as_its_registered_target(change, registered, accepted, reason):
    from test_staging_environment import VALID
    lines = ["set -Eeuo pipefail", "die() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 1; }", "log() { :; }",
             "systemctl() { echo not-found; }",
             f"recovery_target_registered() {{ return {0 if registered else 1}; }}"]
    constants = "".join(re.search(rf"^readonly {name}=.*$", LIB, re.M).group(0) + "\n"
                        for name in ("PRODUCTION_SERVICE", "STAGING_SERVICE_RE", "STAGING_FILES", "PRODUCTION_HOSTS_RE"))
    script = "\n".join(lines) + "\n" + constants + _lib_function("staging_environment_ok") \
        + _lib_function("staging_host_isolated")
    for key, value in {"RECOVERY_TARGET": "", "RECOVERY_FILES_ROOT": "", **VALID, **change}.items():
        script += f"{key}='{value}'\n"
    script += "staging_environment_ok\necho STAGING_OK\n"
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60)
    assert ("STAGING_OK" in done.stdout) is accepted, done.stderr
    assert reason in done.stderr


def test_the_registration_is_deploy_recoverys_and_production_never_serves_a_staging_target():
    assert '"$KD_DIR/restore_binding.py" target "$RECOVERY_TARGET" --database "$DB_NAME"' in _lib_function(
        "recovery_target_registered")
    body = _lib_function("load_all_conf")
    production = body[body.index("production.env is not the production environment"):body.index("\n    fi\n")]
    assert '$RECOVERY_TARGET != "$STAGING_FILES"/*' in production and "never serves a staging recovery target" in production
    assert binding.TARGET_IDENTITY_FILE == re.search(r'IDENTITY_FILE = "([^"]+)"', (
        HERE.parents[1] / "deploy" / "recovery" / "guard.py").read_text(encoding="utf-8")).group(1)
    assert '"database": "kalillac_dr_" + target_id[:16]' in (HERE.parents[1] / "deploy" / "recovery" / "recovery.py"
                                                             ).read_text(encoding="utf-8")


# --- the started process serves exactly the bound copy -----------------------------------------------------------

HANDOFF = (HERE / "restore-handoff.sh").read_text(encoding="utf-8")


def _served(tmp_path, process_root, restored_files):
    start = HANDOFF.index("\nrestored_filestore_served() {") + 1
    function = HANDOFF[start:HANDOFF.index("\n}\n", start) + 3]
    (tmp_path / "files-r1").mkdir(exist_ok=True)
    (tmp_path / "files-live").mkdir(exist_ok=True)
    env = "" if process_root is None else f"KALILLAC_FILES_ROOT=$T/{process_root}"
    script = ("set -Eeuo pipefail\nT=$KD_T\ncommand -v cygpath >/dev/null && T=$(cygpath -u \"$T\")\n"
              "log() { echo \"LOG $*\"; }\n"
              f"ENVLINE=\"{env}\"\n"
              "proc_has_env() { [[ -n $ENVLINE && $ENVLINE == \"$2=\"* ]]; }\n"
              "proc_env() { printf '%s' \"${ENVLINE#*=}\"; }\n"
              f"RECOVERY_FILES_ROOT=$T/files-r1 RESTORED_FILES={restored_files} RESTORE_POINT={POINT}\n"
              + function + "if restored_filestore_served 4242; then echo SERVED; else echo REFUSED; fi\n")
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "KD_T": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.skipif(BASH is None, reason="bash")
@pytest.mark.parametrize("process_root, restored_files, result, reason", [
    ("files-r1", 2, "SERVED", "serves"),
    ("files-live", 2, "REFUSED", "(the restored point's FileStore)"),
    (None, 0, "SERVED", "the point restored no file"),
    (None, 2, "REFUSED", "restored 2 file(s)"),
], ids=["the-bound-copy", "the-lost-systems-filestore", "no-filestore-nothing-restored",
        "no-filestore-files-restored"])
def test_the_started_process_must_serve_the_filestore_restored_with_its_database(tmp_path, process_root,
                                                                                  restored_files, result, reason):
    out = _served(tmp_path, process_root, restored_files)
    assert out.splitlines()[-1] == result and reason in out, out


@pytest.mark.parametrize("identity, reason", [
    ("8:16384", "not in the cluster registered"),             # a same-named database in another cluster
    ("70:16384", "not in the cluster registered"),
    ("7", "not <system identifier>:<oid>"), ("", "not <system identifier>:<oid>"),
    ("7:16384:1", "not <system identifier>:<oid>"), ("07:16384", "not <system identifier>:<oid>"),
], ids=["other-cluster", "prefix-cluster", "no-oid", "empty", "extra-field", "leading-zero"])
def test_the_qualified_database_must_be_in_the_targets_registered_cluster(tmp_path, identity, reason):
    root = target_dir(tmp_path)
    served = served_copy(tmp_path, root)
    with pytest.raises(binding.Refused, match=reason):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=identity, files_root=str(served))


@pytest.mark.parametrize("registered", [None, 7, ""], ids=["missing", "not-a-string", "empty"])
def test_a_registration_without_its_cluster_binds_nothing(tmp_path, registered):
    root = target_dir(tmp_path, identity={"system_id": registered})
    served = served_copy(tmp_path, root)
    with pytest.raises(binding.Refused, match="not in the cluster registered"):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served))


def test_the_restored_command_requires_the_qualified_identity(tmp_path):
    root = target_dir(tmp_path)
    served = served_copy(tmp_path, root)
    base = ["restored", str(root), "--point", POINT, "--database", DATABASE, "--files-root", str(served)]
    assert binding.main(base) == 2                            # argparse: --identity is required
    assert binding.main(base + ["--identity", IDENTITY]) == 0
    assert binding.main(base + ["--identity", "8:16384"]) == 2


@pytest.mark.parametrize("receipt, reason", [
    ({"identity": "7:16385"}, "records another database"),       # same cluster, another database oid
    ({"identity": None}, "records another database"),            # a receipt from before identities were recorded
    ({"identity": "8:16384"}, "records another database"),       # (the cluster check refuses this one already)
], ids=["same-cluster-other-oid", "no-identity", "other-cluster"])
def test_the_receipt_must_name_exactly_the_qualified_database(tmp_path, receipt, reason):
    root = target_dir(tmp_path, receipt=receipt)
    served = served_copy(tmp_path, root)
    with pytest.raises(binding.Refused, match=reason):
        binding.restored(str(root), point=POINT, database=DATABASE, identity=IDENTITY, files_root=str(served))


def test_another_database_of_the_registered_cluster_is_refused_against_this_receipt(tmp_path):
    """Negative control: the cluster matches (system_id 7), only the oid differs from the restored database."""
    root = target_dir(tmp_path)
    served = served_copy(tmp_path, root)
    assert binding.restored(str(root), point=POINT, database=DATABASE, identity="7:16384", files_root=str(served))
    with pytest.raises(binding.Refused, match="records another database"):
        binding.restored(str(root), point=POINT, database=DATABASE, identity="7:24576", files_root=str(served))

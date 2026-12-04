"""The `encryption` monitoring component (kalillac_ops.checks.encryption_at_rest): volume encryption at rest,
judged only by deploy/release/volumecheck.py. It must never report a volume encrypted on any other evidence.

    python -m pytest candidate/tests/test_ops_encryption_at_rest.py -v
"""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kalillac_ops import alerts, api, checks, collect, model

VERIFIER = Path(collect.VOLUMECHECK)
VOLUMES = {"database": "/var/lib/postgresql", "files": "/var/lib/kalillac/files"}


def fake(code, *lines):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=code, stdout="".join(line + "\n" for line in lines))
    run.calls = calls
    return run


def test_the_verifier_shipped_with_the_release_is_the_one_used():
    assert VERIFIER.is_file() and VERIFIER.parent.name == "release" and VERIFIER.parents[1].name == "deploy"


def test_unconfigured_is_disabled_never_ok():
    found = checks.encryption_at_rest({}, str(VERIFIER), run=fake(0, "VOLUMES_ENCRYPTED"))()
    assert (found.component, found.status, found.code) == ("encryption", model.DISABLED,
                                                           "encryption_paths_not_configured")


def test_every_path_encrypted_is_ok_and_names_only_the_volume_codes():
    run = fake(0, "ENCRYPTED /var/lib/postgresql luks-pg", "ENCRYPTED /var/lib/kalillac/files root",
               "VOLUMES_ENCRYPTED")
    found = checks.encryption_at_rest(VOLUMES, str(VERIFIER), run=run)()
    assert (found.status, found.code) == (model.OK, "volumes_encrypted")
    assert dict(found.facts) == {"encrypted": ("database", "files")}
    argv = run.calls[0]
    assert argv[:4] == [sys.executable, "-I", "-B", str(VERIFIER)] and set(argv[4:]) == set(VOLUMES.values())


def test_an_unencrypted_path_is_unsafe_and_raises_a_critical_alert():
    run = fake(3, "ENCRYPTED /var/lib/postgresql luks-pg", "NOT_ENCRYPTED /var/lib/kalillac/files no_crypt_layer:ext4",
               "VOLUMES_NOT_ENCRYPTED")
    found = checks.encryption_at_rest(VOLUMES, str(VERIFIER), run=run)()
    assert (found.status, found.code) == (model.UNSAFE, "volumes_not_encrypted")
    assert found.facts["not_encrypted"] == ("files",) and found.facts["encrypted"] == ("database",)
    rule = {r.id: r for r in alerts.default_rules()}["storage_not_encrypted"]
    assert rule.severity == "critical" and rule.component == "encryption"


@pytest.mark.parametrize("code,lines", [
    (0, ["VOLUMES_ENCRYPTED"]),                                                   # no per-path evidence
    (0, ["ENCRYPTED /var/lib/postgresql luks-pg", "VOLUMES_ENCRYPTED"]),          # one path missing
    (0, ["ENCRYPTED /var/lib/postgresql x", "ENCRYPTED /var/lib/kalillac/files x"]),  # no verdict line
    (1, ["ENCRYPTED /var/lib/postgresql x", "ENCRYPTED /var/lib/kalillac/files x", "VOLUMES_ENCRYPTED"]),
    (0, ["ENCRYPTED /var/lib/postgresql x", "ENCRYPTED /var/lib/kalillac/files x", "VOLUMES_ENCRYPTED", "x"]),
    (0, ["ENCRYPTED /var/lib/postgresql x", "ENCRYPTED /other x", "VOLUMES_ENCRYPTED"]),
    (2, ["REFUSED: mountinfo unreadable"]),
    (3, ["VOLUMES_NOT_ENCRYPTED"]),                                               # unsafe needs a named path
    (0, []),
])
def test_anything_short_of_full_evidence_is_unknown_never_ok(code, lines):
    found = checks.encryption_at_rest(VOLUMES, str(VERIFIER), run=fake(code, *lines))()
    assert (found.status, found.code) == (model.UNKNOWN, "encryption_unverifiable")


@pytest.mark.parametrize("error", [OSError("gone"), subprocess.TimeoutExpired("x", 10)])
def test_a_verifier_that_cannot_run_is_unknown(error):
    def run(argv, **kwargs):
        raise error
    found = checks.encryption_at_rest(VOLUMES, str(VERIFIER), run=run)()
    assert (found.status, found.code) == (model.UNKNOWN, "encryption_unverifiable")


@pytest.mark.parametrize("volumes", [{"Files": "/x"}, {"files": "relative"}, {"files": "/a b"},
                                     {"a": "/same", "b": "/same"}])
def test_bad_configuration_is_refused(volumes):
    with pytest.raises(ValueError):
        checks.encryption_at_rest(volumes, str(VERIFIER))


def test_settings_read_the_encrypted_volumes(tmp_path):
    base = {"KALILLAC_OPS_STATE_DIR": str(tmp_path), "KALILLAC_OPS_APP_URL": "http://127.0.0.1:8001"}
    settings = collect.load_settings({**base, "KALILLAC_OPS_ENCRYPTED_VOLUMES": "database=/var/lib/postgresql"})
    assert dict(settings.encrypted_volumes) == {"database": "/var/lib/postgresql"}
    assert dict(collect.load_settings(base).encrypted_volumes) == {}
    with pytest.raises(collect.OpsConfigurationError):
        collect.load_settings({**base, "KALILLAC_OPS_ENCRYPTED_VOLUMES": "a=/x,b=/x"})


def test_the_ops_api_serves_the_component(tmp_path):
    assert "/encryption" in api.ROUTES
    assert "storage_not_encrypted" in alerts.RULE_IDS and "storage_encryption_unverifiable" in alerts.RULE_IDS
    assert model.COMPONENTS["encryption"].critical is False


@pytest.mark.skipif(os.name == "nt", reason="the synthetic /sys tree needs ':' in directory names")
def test_end_to_end_with_the_real_verifier_on_a_synthetic_kernel_view(tmp_path):
    (tmp_path / "proc/self").mkdir(parents=True)
    (tmp_path / "proc/self/mountinfo").write_text(
        "22 1 253:1 / / rw,relatime shared:1 - ext4 /dev/mapper/root rw\n"
        "30 22 8:2 / /boot rw,relatime shared:2 - ext4 /dev/sda2 rw\n")
    node = tmp_path / "sys/dev/block/253:1/dm"
    node.mkdir(parents=True)
    (node / "uuid").write_text("CRYPT-LUKS2-00112233-root\n")
    (node / "name").write_text("root\n")
    (tmp_path / "sys/dev/block/8:2").mkdir(parents=True)

    def rooted(argv, **kwargs):
        return subprocess.run([*argv[:4], "--root", str(tmp_path), *argv[4:]], **kwargs)
    ok = checks.encryption_at_rest({"files": "/var/lib/kalillac/files"}, str(VERIFIER), run=rooted)()
    assert (ok.status, ok.code) == (model.OK, "volumes_encrypted")
    bad = checks.encryption_at_rest({"files": "/var/lib/kalillac/files", "boot": "/boot"}, str(VERIFIER),
                                    run=rooted)()
    assert (bad.status, bad.facts["not_encrypted"]) == (model.UNSAFE, ("boot",))

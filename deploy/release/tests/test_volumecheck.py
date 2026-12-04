"""volumecheck.py against a synthetic /proc/self/mountinfo and /sys/dev/block (no real devices are read).

    python -m pytest deploy/release/tests/test_volumecheck.py -v
"""
import importlib.util
import io
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("kdt_volumecheck", HERE / "volumecheck.py")
volumecheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(volumecheck)

MOUNTINFO = "\n".join([
    "22 1 253:1 / / rw,relatime shared:1 - ext4 /dev/mapper/root rw",
    "30 22 8:2 / /boot rw,relatime shared:2 - ext4 /dev/sda2 rw",
    "31 22 253:3 / /var/lib/postgresql rw,relatime shared:3 - xfs /dev/mapper/vg-pg rw",
    "32 22 0:40 / /run rw,nosuid shared:4 - tmpfs tmpfs rw",
    "33 22 253:4 / /srv/plain rw,relatime shared:5 - ext4 /dev/mapper/vg-plain rw",
    "34 22 253:1 / /mnt/with\\040space rw,relatime shared:6 - ext4 /dev/mapper/root rw",
    "35 22 253:9 / /srv/loop rw,relatime shared:7 - ext4 /dev/mapper/loop rw",
    "36 22 0:41 / /srv/nfs rw,relatime shared:8 - nfs4 host:/export rw",
]) + "\n"


def device(root, number, *, uuid=None, name=None, slaves=()):
    node = root / "sys/dev/block" / number
    node.mkdir(parents=True)
    if uuid is not None:
        (node / "dm").mkdir()
        (node / "dm" / "uuid").write_text(uuid + "\n")
        (node / "dm" / "name").write_text((name or number) + "\n")
    for slave_name, slave_number in slaves:
        (node / "slaves" / slave_name).mkdir(parents=True)
        (node / "slaves" / slave_name / "dev").write_text(slave_number + "\n")


@pytest.fixture()
def root(tmp_path):
    (tmp_path / "proc/self").mkdir(parents=True)
    (tmp_path / "proc/self/mountinfo").write_text(MOUNTINFO)
    device(tmp_path, "253:1", uuid="CRYPT-LUKS2-00112233-root", name="root")
    device(tmp_path, "8:2")
    device(tmp_path, "253:2", uuid="CRYPT-LUKS2-44556677-pg", name="luks-pg")
    device(tmp_path, "253:3", uuid="LVM-AbCdEf", name="vg-pg", slaves=[("dm-2", "253:2")])
    device(tmp_path, "8:3")
    device(tmp_path, "253:4", uuid="LVM-GhIjKl", name="vg-plain", slaves=[("sda3", "8:3")])
    device(tmp_path, "253:9", uuid="LVM-loop", name="loop", slaves=[("dm-9", "253:9")])      # A cycle.
    return tmp_path


def run(root, *paths):
    out = io.StringIO()
    code = volumecheck.main(["--root", str(root), *paths], stdout=out)
    return code, out.getvalue().splitlines()


@pytest.mark.parametrize("path,layer", [("/", "root"), ("/var/lib/kalillac/files", "root"),
                                        ("/var/lib/postgresql/16/main", "luks-pg"),
                                        ("/mnt/with space/backups", "root")])
def test_a_path_on_a_crypt_layer_is_encrypted(root, path, layer):
    code, lines = run(root, path)
    assert code == 0 and lines == [f"ENCRYPTED {path} {layer}", "VOLUMES_ENCRYPTED"]


@pytest.mark.parametrize("path,reason", [("/boot", "no_crypt_layer:ext4"), ("/run/kalillac", "no_block_device:tmpfs"),
                                         ("/srv/plain/x", "no_crypt_layer:ext4"), ("/srv/loop", "no_crypt_layer:ext4"),
                                         ("/srv/nfs/backups", "no_block_device:nfs4")])
def test_anything_else_is_not_encrypted_with_a_reason(root, path, reason):
    code, lines = run(root, path)
    assert code == 3 and lines == [f"NOT_ENCRYPTED {path} {reason}", "VOLUMES_NOT_ENCRYPTED"]


def test_one_unencrypted_path_fails_the_whole_check(root):
    code, lines = run(root, "/var/lib/postgresql", "/boot")
    assert code == 3 and lines[-1] == "VOLUMES_NOT_ENCRYPTED"


def test_a_relative_path_is_refused(root):
    assert run(root, "var/lib/postgresql")[0] == 2


def test_an_unreadable_mountinfo_is_refused(tmp_path):
    assert run(tmp_path, "/")[0] == 2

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


@pytest.mark.parametrize("path,layer", [("/var/lib/kalillac/files", "root"),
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


# ---------------------------------------------------------------- mixed stacks, btrfs, swap and memory
def mixed(root):
    """An LVM volume over a LUKS device AND a bare partition; a RAID set over two LUKS devices."""
    with open(root / "proc/self/mountinfo", "a") as handle:
        handle.write("40 22 253:20 / /srv/mixed rw,relatime shared:9 - ext4 /dev/mapper/vg-mixed rw\n")
        handle.write("41 22 9:0 / /srv/raid rw,relatime shared:10 - ext4 /dev/md0 rw\n")
        handle.write("42 22 0:50 / /srv/btrfs rw,relatime shared:11 - btrfs /dev/mapper/bt-a rw\n")
        handle.write("43 22 0:51 / /srv/btrfs-mixed rw,relatime shared:12 - btrfs /dev/mapper/bt-c rw\n")
    device(root, "253:21", uuid="CRYPT-LUKS2-aa-one", name="luks-one")
    device(root, "8:5")
    device(root, "253:20", uuid="LVM-mixed", name="vg-mixed", slaves=[("dm-21", "253:21"), ("sda5", "8:5")])
    device(root, "253:22", uuid="CRYPT-LUKS2-bb-two", name="luks-two")
    device(root, "253:23", uuid="CRYPT-LUKS2-cc-three", name="luks-three")
    device(root, "9:0", slaves=[("dm-22", "253:22"), ("dm-23", "253:23")])
    for fs, members in (("fs-good", ["253:22", "253:23"]), ("fs-mixed", ["253:21", "8:5"])):
        for i, number in enumerate(members):
            node = root / "sys/fs/btrfs" / fs / "devices" / f"m{i}"
            node.mkdir(parents=True)
            (node / "dev").write_text(number + "\n")
    return root


def test_a_stack_mixing_an_encrypted_and_a_plain_member_is_not_encrypted(root, monkeypatch):
    # Before this correction the first encrypted member was enough: part of the volume group was in clear.
    code, lines = run(mixed(root), "/srv/mixed/pgdata")
    assert code == 3 and lines == ["NOT_ENCRYPTED /srv/mixed/pgdata no_crypt_layer:ext4", "VOLUMES_NOT_ENCRYPTED"]


def test_a_raid_set_whose_every_member_is_encrypted_is_encrypted(root):
    code, lines = run(mixed(root), "/srv/raid/files")
    assert code == 0 and lines == ["ENCRYPTED /srv/raid/files luks-three+luks-two", "VOLUMES_ENCRYPTED"]


def test_a_btrfs_file_system_counts_only_with_every_member_encrypted(root, monkeypatch):
    mixed(root)
    numbers = {"/dev/mapper/bt-a": "253:22", "/dev/mapper/bt-c": "8:5"}
    monkeypatch.setattr(volumecheck, "source_device", lambda _root, source: numbers.get(source))
    assert run(root, "/srv/btrfs/x")[0] == 0
    code, lines = run(root, "/srv/btrfs-mixed/x")
    assert code == 3 and lines[0] == "NOT_ENCRYPTED /srv/btrfs-mixed/x no_crypt_layer:btrfs"


def test_btrfs_without_readable_members_is_not_encrypted(root, monkeypatch):
    with open(root / "proc/self/mountinfo", "a") as handle:
        handle.write("44 22 0:52 / /srv/bt rw,relatime shared:13 - btrfs /dev/mapper/root rw\n")
    monkeypatch.setattr(volumecheck, "source_device", lambda _root, source: "253:1")
    assert run(root, "/srv/bt/x")[1][0] == "NOT_ENCRYPTED /srv/bt/x btrfs_members_unverifiable"


def test_memory_file_systems_pass_only_with_memory_ok_and_the_swap_check(root):
    (root / "proc/swaps").write_text("Filename Type Size Used Priority\n")
    assert run(root, "/run/kalillac")[0] == 3
    out = io.StringIO()
    assert volumecheck.main(["--root", str(root), "--memory-ok", "/run/kalillac"], stdout=out) == 2
    code, lines = run(root, "--swap", "--memory-ok", "/run/kalillac")
    assert code == 0 and lines == ["ENCRYPTED /run/kalillac memory:tmpfs", "SWAP none", "VOLUMES_ENCRYPTED"]


def test_every_swap_area_must_be_encrypted(root, monkeypatch):
    (root / "proc/swaps").write_text("Filename Type Size Used Priority\n"
                                     "/dev/dm-1 partition 1048572 0 -2\n"
                                     "/var/swapfile file 1048572 0 -3\n")
    monkeypatch.setattr(volumecheck, "source_device", lambda _root, source: {"/dev/dm-1": "253:1"}.get(source))
    code, lines = run(root, "--swap", "/var/lib/postgresql")
    assert code == 0 and lines[1:] == ["SWAP ENCRYPTED /dev/dm-1 root", "SWAP ENCRYPTED /var/swapfile root",
                                       "VOLUMES_ENCRYPTED"]
    (root / "proc/swaps").write_text("Filename Type Size Used Priority\n/dev/sda4 partition 1048572 0 -2\n")
    monkeypatch.setattr(volumecheck, "source_device", lambda _root, source: {"/dev/sda4": "8:2"}.get(source))
    code, lines = run(root, "--swap", "/var/lib/postgresql")
    assert code == 3 and "SWAP NOT_ENCRYPTED /dev/sda4 no_crypt_layer:swap" in lines


def test_unreadable_swaps_fail_closed(root):
    code, lines = run(root, "--swap", "/var/lib/postgresql")
    assert code == 3 and "SWAP_NOT_VERIFIED /proc/swaps unreadable" in lines


# ---------------------------------------------------------------- nested mounts
NESTED = MOUNTINFO + "\n".join([
    "40 31 8:2 / /var/lib/postgresql/16/main/pg_wal rw,relatime shared:9 - ext4 /dev/sda2 rw",
    "41 22 253:1 / /var/lib/kalillac rw,relatime shared:10 - ext4 /dev/mapper/root rw",
    "42 41 253:3 / /var/lib/kalillac/files rw,relatime shared:11 - xfs /dev/mapper/vg-pg rw",
    "43 41 0:42 / /var/lib/kalillac/spool rw,nosuid shared:12 - tmpfs tmpfs rw",
    "44 41 0:5 / /var/lib/kalillac/proc rw shared:13 - proc proc rw",
]) + "\n"


def nested_root(root):
    (root / "proc/self/mountinfo").write_text(NESTED)
    (root / "proc/swaps").write_text("Filename Type Size Used Priority\n")
    return root


def test_a_plain_mount_nested_below_an_encrypted_path_makes_it_not_encrypted(root):
    # The data directory is on the encrypted LVM volume, but its WAL is a plain partition mounted below it.
    code, lines = run(nested_root(root), "/var/lib/postgresql")
    assert code == 3 and lines == ["NOT_ENCRYPTED /var/lib/postgresql nested:/var/lib/postgresql/16/main/pg_wal:no_crypt_layer:ext4",
                                   "VOLUMES_NOT_ENCRYPTED"]


def test_root_counts_every_mount_below_it(root):
    code, lines = run(root, "/")
    assert code == 3 and lines[0] == "NOT_ENCRYPTED / nested:/boot:no_crypt_layer:ext4"


def test_nested_encrypted_mounts_pass_and_are_named_and_pseudo_file_systems_are_skipped(root):
    out = io.StringIO()
    code = volumecheck.main(["--root", str(nested_root(root)), "--swap", "--memory-ok", "/var/lib/kalillac"], stdout=out)
    lines = out.getvalue().splitlines()
    assert code == 0, lines
    assert lines[0] == ("ENCRYPTED /var/lib/kalillac root nested=/var/lib/kalillac/files:luks-pg,"
                        "/var/lib/kalillac/spool:memory:tmpfs")
    assert "/var/lib/kalillac/proc" not in lines[0]


def test_a_nested_memory_file_system_needs_memory_ok(root):
    code, lines = run(nested_root(root), "/var/lib/kalillac")
    assert code == 3 and lines[0] == "NOT_ENCRYPTED /var/lib/kalillac nested:/var/lib/kalillac/spool:no_block_device:tmpfs"

#!/usr/bin/python3 -I
"""Read-only check that each named path is stored on a dm-crypt (LUKS or plain) encrypted block device.

    /usr/bin/python3 -I -B deploy/release/volumecheck.py [--swap] [--memory-ok] /var/lib/postgresql ...

This is the launch's at-rest protection for everything the application stores, conversations, messages,
uploaded files, account records, sessions and ledgers alike, until per-record encryption exists
(docs/LAUNCH_ENCRYPTION_BOUNDARY.md). It changes nothing: it reads /proc/self/mountinfo and /sys/dev/block.

A path counts as encrypted when the block device backing its mount is a device-mapper device whose dm uuid
starts with CRYPT- (cryptsetup), or when EVERY device it is built on is (LVM, RAID or another dm layer,
followed through `slaves/`): a stack that mixes an encrypted member with a plain one (an LVM volume group or a
RAID set spanning a LUKS device and a bare partition) stores part of its data in clear and is not encrypted. A
btrfs file system counts only if every one of its member devices does. Anything that cannot be read is not
encrypted (fail closed). Everything else is reported with a reason: no block device (overlay, network file
systems), a plain partition, or a device-mapper stack without a crypt layer on every path. Encryption that a
hosting provider applies below the virtual disk is invisible from inside the machine; it is reported as
not_encrypted and is the owner's decision to accept (docs/LAUNCH_ENCRYPTION_BOUNDARY.md, E-2).

Every mount NESTED below a named path counts as part of it (a plain partition mounted at <FileStore>/uploads stores
the uploads in clear even when the FileStore's own file system is encrypted): the path is encrypted only when its
own mount and every non-pseudo mount below it are. Pseudo file systems that store nothing (proc, sysfs, cgroup and
the like) are skipped; a nested memory file system follows --memory-ok.

--memory-ok: a path on tmpfs or ramfs (process memory, gone at reboot) is accepted as `memory`; memory reaches a
disk only through swap, so the caller passes --swap with it. --swap: every active swap area (/proc/swaps) must be
encrypted the same way (a swap partition on a crypt device, or a swap file on an encrypted file system); no swap
at all passes.

Output: one line per path, `ENCRYPTED <path> <dm name>` or `NOT_ENCRYPTED <path> <reason>`, one `SWAP ...` line
per swap area with --swap, then exactly one of VOLUMES_ENCRYPTED (exit 0) or VOLUMES_NOT_ENCRYPTED (exit 3).
Exit 2: refused (bad arguments).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import posixpath
import sys

EXIT_OK, EXIT_REFUSED, EXIT_NOT_ENCRYPTED = 0, 2, 3
MAX_DEPTH = 8
MEMORY_FILESYSTEMS = {"tmpfs", "ramfs"}
# Kernel interfaces that hold no stored data: never a place the application's data can land.
PSEUDO_FILESYSTEMS = {"proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "securityfs", "debugfs", "tracefs",
                      "pstore", "bpf", "mqueue", "hugetlbfs", "configfs", "fusectl", "binfmt_misc", "autofs",
                      "efivarfs", "nsfs", "rpc_pipefs", "selinuxfs"}


def unescape(field: str) -> str:
    """mountinfo octal escapes (\\040 for a space, and so on)."""
    out, i = [], 0
    while i < len(field):
        if field[i] == "\\" and i + 3 < len(field) and field[i + 1:i + 4].isdigit():
            out.append(chr(int(field[i + 1:i + 4], 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def mounts(root: Path) -> list:
    """[(mount point, 'major:minor', fstype, source)] from mountinfo."""
    found = []
    for line in (root / "proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        left, _, right = line.partition(" - ")
        fields, tail = left.split(), right.split()
        if len(fields) < 5 or len(tail) < 2:
            continue
        found.append((unescape(fields[4]), fields[2], tail[0], unescape(tail[1])))
    return found


def mount_for(path: str, table: list):
    best = None
    for entry in table:
        point = entry[0]
        if path == point or path.startswith(point.rstrip("/") + "/") or point == "/":
            if best is None or len(point) > len(best[0]):
                best = entry
    return best


def _node(root: Path, device: str) -> Path:
    return root / "sys/dev/block" / device


def crypt_layer(root: Path, device: str, depth: int = 0):
    """The dm name of the CRYPT- layer under block device 'major:minor' when EVERY path down reaches one, or None.

    A CRYPT- device is encrypted. Any other device is encrypted only if it has members (slaves) and every one of
    them is; a device with no members that is not a crypt device (a partition, a disk, a loop device) is not. A
    member that cannot be read, a cycle and a stack deeper than MAX_DEPTH are not encrypted.
    """
    if depth > MAX_DEPTH:
        return None
    node = _node(root, device)
    if not node.exists():
        return None
    try:
        uuid = (node / "dm" / "uuid").read_text(encoding="utf-8").strip()
    except OSError:
        uuid = ""
    if uuid.startswith("CRYPT-"):
        try:
            return (node / "dm" / "name").read_text(encoding="utf-8").strip() or device
        except OSError:
            return device
    slaves = node / "slaves"
    try:
        members = sorted(slaves.iterdir()) if slaves.is_dir() else []
    except OSError:
        return None
    if not members:
        # A partition of an encrypted whole device does not exist for dm-crypt; nothing further to follow.
        return None
    names = []
    for slave in members:
        try:
            below = (slave / "dev").read_text(encoding="utf-8").strip()
        except OSError:
            below = ""
        if not below:
            try:
                below = (root / "sys/class/block" / slave.name / "dev").read_text(encoding="utf-8").strip()
            except OSError:
                return None
        name = crypt_layer(root, below, depth + 1)
        if not name:
            return None
        names.append(name)
    return names[0] if len(set(names)) == 1 else "+".join(sorted(set(names)))


def btrfs_members(root: Path, device: str):
    """'major:minor' of every member of the btrfs file system that has `device` as a member, or None."""
    base = root / "sys/fs/btrfs"
    try:
        filesystems = sorted(p for p in base.iterdir() if (p / "devices").is_dir())
    except OSError:
        return None
    for fs in filesystems:
        found = []
        try:
            for member in sorted((fs / "devices").iterdir()):
                found.append((member / "dev").read_text(encoding="utf-8").strip())
        except OSError:
            continue
        if device in found:
            return found
    return None


def source_device(root: Path, source: str):
    """'major:minor' of a /dev source (for file systems that report an anonymous device, such as btrfs)."""
    if not source.startswith("/dev/"):
        return None
    try:
        rdev = os.stat(root / source.lstrip("/")).st_rdev
    except OSError:
        return None
    return f"{os.major(rdev)}:{os.minor(rdev)}" if rdev else None


def check(path: str, root: Path, table: list, memory_ok: bool = False):
    real = os.path.realpath(path) if root == Path("/") else posixpath.normpath(path)
    entry = mount_for(real, table)
    if entry is None:
        return False, "no_mount"
    _point, device, fstype, source = entry
    if fstype in MEMORY_FILESYSTEMS:
        return (True, f"memory:{fstype}") if memory_ok else (False, f"no_block_device:{fstype}")
    candidates = [device]
    if device.startswith("0:"):
        other = source_device(root, source)
        if other is None:
            return False, f"no_block_device:{fstype}"
        candidates = [other]
    if fstype == "btrfs":
        members = btrfs_members(root, candidates[0])
        if members is None:
            return False, "btrfs_members_unverifiable"
        candidates = members
    names = []
    for candidate in candidates:
        name = crypt_layer(root, candidate)
        if not name:
            return False, f"no_crypt_layer:{fstype}"
        names.append(name)
    return True, "+".join(sorted(set(names)))


def nested_mounts(real: str, table: list) -> list:
    """Every mount point strictly below `real` that can store data, in order."""
    prefix = real.rstrip("/") + "/"
    return sorted({entry[0] for entry in table
                   if entry[0] != real and entry[0].startswith(prefix) and entry[2] not in PSEUDO_FILESYSTEMS})


def check_tree(path: str, root: Path, table: list, memory_ok: bool = False):
    """check() for the path's own mount and every data-bearing mount nested below it."""
    ok, detail = check(path, root, table, memory_ok)
    if not ok:
        return ok, detail
    real = os.path.realpath(path) if root == Path("/") else posixpath.normpath(path)
    below = []
    for point in nested_mounts(real, table):
        nested_ok, nested_detail = check(point, root, table, memory_ok)
        if not nested_ok:
            return False, f"nested:{point}:{nested_detail}"
        below.append(f"{point}:{nested_detail}")
    return True, detail + ("" if not below else " nested=" + ",".join(below))


def swap_areas(root: Path):
    """[(name, type)] of every active swap area, from /proc/swaps."""
    lines = (root / "proc/swaps").read_text(encoding="utf-8").splitlines()
    return [(unescape(f[0]), f[1]) for f in (line.split() for line in lines[1:]) if len(f) >= 2]


def check_swap(name: str, kind: str, root: Path, table: list):
    """A swap partition must be a crypt device (or every path below it); a swap file, on an encrypted file system."""
    if kind == "file":
        return check(name, root, table)
    number = source_device(root, name)
    if number is None:
        return False, "swap_device_unreadable"
    layer = crypt_layer(root, number)
    return (True, layer) if layer else (False, "no_crypt_layer:swap")


def main(argv=None, stdout=None) -> int:
    stdout = stdout or sys.stdout
    parser = argparse.ArgumentParser(prog="volumecheck")
    parser.add_argument("--root", default="/", help=argparse.SUPPRESS)       # Tests only: a fake /proc and /sys.
    parser.add_argument("--swap", action="store_true")
    parser.add_argument("--memory-ok", action="store_true")
    parser.add_argument("paths", nargs="+")
    try:
        options = parser.parse_args(argv)
    except SystemExit:
        return EXIT_REFUSED
    if any(not os.path.isabs(p) for p in options.paths):
        print("REFUSED: every path must be absolute", file=stdout)
        return EXIT_REFUSED
    root = Path(options.root)
    try:
        table = mounts(root)
    except OSError:
        print("REFUSED: mountinfo unreadable", file=stdout)
        return EXIT_REFUSED
    if options.memory_ok and not options.swap:
        print("REFUSED: --memory-ok needs --swap (memory reaches a disk through swap)", file=stdout)
        return EXIT_REFUSED
    every = True
    for path in options.paths:
        ok, detail = check_tree(path, root, table, options.memory_ok)
        every = every and ok
        print(f"{'ENCRYPTED' if ok else 'NOT_ENCRYPTED'} {path} {detail}", file=stdout)
    if options.swap:
        try:
            areas = swap_areas(root)
        except OSError:
            areas = None
        if areas is None:
            every = False
            print("SWAP_NOT_VERIFIED /proc/swaps unreadable", file=stdout)
        elif not areas:
            print("SWAP none", file=stdout)
        for name, kind in areas or ():
            ok, detail = check_swap(name, kind, root, table)
            every = every and ok
            print(f"SWAP {'ENCRYPTED' if ok else 'NOT_ENCRYPTED'} {name} {detail}", file=stdout)
    print("VOLUMES_ENCRYPTED" if every else "VOLUMES_NOT_ENCRYPTED", file=stdout)
    return EXIT_OK if every else EXIT_NOT_ENCRYPTED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

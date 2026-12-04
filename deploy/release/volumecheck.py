#!/usr/bin/python3 -I
"""Read-only check that each named path is stored on a dm-crypt (LUKS or plain) encrypted block device.

    /usr/bin/python3 -I -B deploy/release/volumecheck.py /var/lib/postgresql /var/lib/kalillac/files ...

This is the launch's at-rest protection for everything the application stores, conversations, messages,
uploaded files, account records, sessions and ledgers alike, until per-record encryption exists
(docs/LAUNCH_ENCRYPTION_BOUNDARY.md). It changes nothing: it reads /proc/self/mountinfo and /sys/dev/block.

A path counts as encrypted when the block device backing its mount is a device-mapper device whose dm uuid
starts with CRYPT- (cryptsetup), or is built on one (LVM, RAID or another dm layer over a CRYPT- device,
followed through `slaves/`). Everything else is reported with a reason: no block device (tmpfs, overlay,
network file systems), a plain partition, or a device-mapper stack without a crypt layer. Encryption that a
hosting provider applies below the virtual disk is invisible from inside the machine; it is reported as
not_encrypted and is the owner's decision to accept (docs/LAUNCH_ENCRYPTION_BOUNDARY.md, E-2).

Output: one line per path, `ENCRYPTED <path> <dm name>` or `NOT_ENCRYPTED <path> <reason>`, then exactly one
of VOLUMES_ENCRYPTED (exit 0) or VOLUMES_NOT_ENCRYPTED (exit 3). Exit 2: refused (bad arguments).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import posixpath
import sys

EXIT_OK, EXIT_REFUSED, EXIT_NOT_ENCRYPTED = 0, 2, 3
MAX_DEPTH = 8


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
    """The dm name of the first CRYPT- layer at or below block device 'major:minor', or None."""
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
    if slaves.is_dir():
        for slave in sorted(slaves.iterdir()):
            try:
                below = (slave / "dev").read_text(encoding="utf-8").strip()
            except OSError:
                below = ""
            if not below:
                try:
                    below = (root / "sys/class/block" / slave.name / "dev").read_text(encoding="utf-8").strip()
                except OSError:
                    continue
            name = crypt_layer(root, below, depth + 1)
            if name:
                return name
    # A partition of an encrypted whole device does not exist for dm-crypt; nothing further to follow.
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


def check(path: str, root: Path, table: list):
    real = os.path.realpath(path) if root == Path("/") else posixpath.normpath(path)
    entry = mount_for(real, table)
    if entry is None:
        return False, "no_mount"
    _point, device, fstype, source = entry
    candidates = [device]
    if device.startswith("0:"):
        other = source_device(root, source)
        if other is None:
            return False, f"no_block_device:{fstype}"
        candidates = [other]
    for candidate in candidates:
        name = crypt_layer(root, candidate)
        if name:
            return True, name
    return False, f"no_crypt_layer:{fstype}"


def main(argv=None, stdout=None) -> int:
    stdout = stdout or sys.stdout
    parser = argparse.ArgumentParser(prog="volumecheck")
    parser.add_argument("--root", default="/", help=argparse.SUPPRESS)       # Tests only: a fake /proc and /sys.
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
    every = True
    for path in options.paths:
        ok, detail = check(path, root, table)
        every = every and ok
        print(f"{'ENCRYPTED' if ok else 'NOT_ENCRYPTED'} {path} {detail}", file=stdout)
    print("VOLUMES_ENCRYPTED" if every else "VOLUMES_NOT_ENCRYPTED", file=stdout)
    return EXIT_OK if every else EXIT_NOT_ENCRYPTED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

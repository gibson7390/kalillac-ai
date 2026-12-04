"""Identity and filesystem checks shared by backup, retention planning and restore."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

HEX = re.compile(r"[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")
POINT = re.compile(r"[0-9a-f]{32}")
LABEL = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
IDENT = re.compile(r"[a-z][a-z0-9_]{0,62}")
REVISION = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
PROTECTED_PORTS = {5432, 8060, 8061, 8070, 55433, 55437, 55440}
IDENTITY_FILE = ".kalillac-dr-target.json"
MAX_METADATA = 8 * 1024 * 1024


class Refused(RuntimeError):
    """A fixed reason suitable for published evidence."""


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def canonical(path):
    path = Path(path)
    require(path.is_absolute() and path == path.resolve(), "noncanonical_path")
    return path


def directory(path, *, private=True):
    path = canonical(path)
    require(path.is_dir() and path != Path(path.anchor), "directory_required")
    if os.name == "posix":
        for part in (path, *path.parents):
            info = part.stat()
            sticky = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            require(info.st_uid in (0, os.geteuid()) and (not info.st_mode & 0o022 or sticky),
                    "untrusted_directory")
        info = path.stat()
        if private:
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "private_directory_required")
    return path


def detached(*paths):
    paths = [canonical(path) for path in paths]
    for index, path in enumerate(paths):
        for other in paths[index + 1:]:
            require(path != other and path not in other.parents and other not in path.parents,
                    "overlapping_paths")
            if path.exists() and other.exists():
                require(not any(path.samefile(parent) for parent in (other, *other.parents))
                        and not any(other.samefile(parent) for parent in path.parents), "aliased_paths")


def reject_nested_mounts(root):
    """A bind mount can alias a protected tree without a symlink or device change."""
    if os.name != "posix":
        return
    with Path("/proc/self/mountinfo").open(encoding="utf-8") as stream:
        for line in stream:
            encoded = line.split()[4]
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), encoded))
            require(root not in mount.parents, "nested_mount_refused")


def stable_stat(info):
    # Windows exposes different creation/change times through path and file-descriptor stat.
    changed_at = info.st_ctime_ns if os.name == "posix" else None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, changed_at)


def open_regular(path, *, private=False):
    path = Path(path)
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "unsafe_file")
    if private and os.name == "posix":
        require(before.st_uid == os.geteuid() and not before.st_mode & 0o077, "private_file_required")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    stream = os.fdopen(fd, "rb")
    try:
        require(stable_stat(before) == stable_stat(os.fstat(fd)), "file_changed")
    except BaseException:
        stream.close()
        raise
    return stream


def sha256(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def file_record(path):
    with open_regular(path) as stream:
        before = stable_stat(os.fstat(stream.fileno()))
        digest = sha256(stream)
        require(before == stable_stat(os.fstat(stream.fileno())) == stable_stat(Path(path).lstat()), "file_changed")
    return {"bytes": before[3], "sha256": digest}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def decode(raw):
    require(len(raw) <= MAX_METADATA, "metadata_too_large")
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except (UnicodeError, ValueError, RecursionError):
        raise Refused("invalid_json") from None


def read_json(path, *, private=False):
    with open_regular(path, private=private) as stream:
        return decode(stream.read(MAX_METADATA + 1))


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def fsync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_new(path, data):
    """Create evidence once. A half-written file is never a completion marker."""
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_dir(path.parent)


def fields(value, expected, reason="invalid_fields"):
    require(type(value) is dict and value.keys() == set(expected.split()), reason)


def match(pattern, value, reason="invalid_identifier"):
    require(type(value) is str and pattern.fullmatch(value), reason)
    return value


def authorized(actual, expected):
    require(actual == expected, "operation_authorization_required")


def target_identity(root, target_id):
    root = directory(root)
    require(not any("preview" in part.lower() or "local-staging" in part.lower() or
                    "production" in part.lower() for part in root.parts), "protected_target")
    match(POINT, target_id)
    config = read_json(root / IDENTITY_FILE, private=True)
    fields(config, "format id purpose device inode database system_id port user")
    require(type(config["format"]) is int and config["format"] == 1 and config["id"] == target_id
            and config["purpose"] == "isolated-rehearsal", "wrong_target_identity")
    info = root.stat()
    require((config["device"], config["inode"]) == (info.st_dev, info.st_ino), "wrong_target_inode")
    match(IDENT, config["database"])
    match(IDENT, config["user"])
    require(config["database"] == "kalillac_dr_" + target_id[:16], "unsafe_target_database")
    require(type(config["port"]) is int and 1024 <= config["port"] <= 65535
            and config["port"] not in PROTECTED_PORTS, "protected_database_port")
    match(re.compile(r"[1-9][0-9]{0,19}"), config["system_id"], "invalid_cluster_identity")
    require(directory(root / "pg") == root / "pg" and directory(root / "socket") == root / "socket",
            "unsafe_target_layout")
    return config
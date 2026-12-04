"""Encrypted recovery components and strict FileStore archive format."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile

from guard import (
    HEX, MAX_METADATA, POINT, Refused, decode, directory, encode, fields, file_record, fsync_dir,
    match, open_regular, require, stable_stat,
)

ARTIFACTS = ("database.age", "files.age", "inventory.age")
MANIFEST = "manifest.json"
SIGNATURE = "manifest.json.sig"
COMPLETE = "COMPLETE"
NAMESPACE = "kalillac-disaster-recovery"
SIGNER = "kalillac-backup"
FILE = re.compile(r"[0-9a-f]{32}/[A-Za-z0-9_-]{22}\.(?:json|bin)")
OWNER = re.compile(r"[0-9a-f]{32}")
LOCK = re.compile(r"[0-9a-f]{64}\.lock")
KEY_VERSION = re.compile(r"[a-zA-Z0-9_.-]{1,64}")


def clean_environment():
    # No ambient libpq options, SSH agent, proxy settings, credentials or launch hooks.
    return {"PATH": os.defpath, "LC_ALL": "C", "PGPASSFILE": os.devnull,
            "PGSERVICEFILE": os.devnull, "PGCONNECT_TIMEOUT": "5"}


def command(name, *arguments, stdin=None, stdout=subprocess.DEVNULL):
    executable = (name if Path(name).is_absolute() and os.access(name, os.X_OK)
                  else shutil.which(name, path=os.defpath))
    require(executable, "required_tool_missing")
    options = {"stdout": stdout, "stderr": subprocess.DEVNULL, "env": clean_environment()}
    try:
        with subprocess.Popen([executable, *map(str, arguments)], stdin=stdin or subprocess.DEVNULL,
                              **options) as process:
            try:
                yield process
                require(process.wait() == 0, "external_command_failed")
            except BaseException:
                if process.poll() is None:
                    process.kill()
                raise
    except OSError:
        raise Refused("external_command_failed") from None


command = contextmanager(command)


def sign(manifest, signing_key):
    with command("ssh-keygen", "-Y", "sign", "-f", signing_key, "-n", NAMESPACE, manifest):
        pass
    require((manifest.parent / SIGNATURE).is_file(), "signature_missing")


def verify_signature(manifest_bytes, signature, allowed_signers):
    with open_regular(signature):
        pass
    with command("ssh-keygen", "-Y", "verify", "-f", allowed_signers, "-I", SIGNER, "-n", NAMESPACE,
                 "-s", signature, stdin=subprocess.PIPE) as process:
        with process.stdin as stream:
            stream.write(manifest_bytes)


@contextmanager
def encrypted(path, recipients):
    with path.open("xb") as output:
        with command("age", "-R", recipients, stdin=subprocess.PIPE, stdout=output) as process:
            with process.stdin as stream:
                yield stream
        output.flush()
        os.fsync(output.fileno())


@contextmanager
def decrypted(path, identity):
    with open_regular(path) as source:
        with command("age", "-d", "-i", identity, stdin=source, stdout=subprocess.PIPE) as process:
            # Drain on a successful parse so age must authenticate the complete ciphertext.
            with process.stdout as stream:
                yield stream
                while stream.read(1024 * 1024):
                    pass


class DigestReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def _check_pairs(records, pairs):
    require(set(pairs) == {name[:-4] for name in records if name.endswith(".bin")}, "incomplete_file_pair")
    for prefix, size in pairs.items():
        require(records[prefix + ".bin"]["bytes"] == size, "file_record_size_mismatch")


def _meta(raw, path):
    value = decode(raw)
    require(type(value) is dict and value.get("file_id") == Path(path).stem
            and type(value.get("size")) is int and value["size"] >= 0, "invalid_file_record")
    return value["size"]


def file_paths(root):
    found = []
    for folder in sorted(root.iterdir()):
        info = folder.lstat()
        require(folder.is_dir() and not folder.is_symlink() and info.st_dev == root.stat().st_dev,
                "unsafe_file_store_layout")
        if folder.name == ".operation-locks":
            for lock in folder.iterdir():
                match(LOCK, lock.name, "unsafe_file_store_layout")
                with open_regular(lock):
                    pass
            continue
        match(OWNER, folder.name, "unsafe_file_store_layout")
        for entry in sorted(folder.iterdir()):
            name = entry.relative_to(root).as_posix()
            match(FILE, name, "unsafe_file_store_layout")
            found.append((name, entry))
    return found


def create_files(root, output):
    records, pairs = {}, {}
    paths = file_paths(root)
    with tarfile.open(fileobj=output, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        for name, path in paths:
            with open_regular(path) as stream:
                identity = stable_stat(os.fstat(stream.fileno()))
                entry = tarfile.TarInfo(name)
                entry.size = identity[3]
                entry.mode = 0o600
                if name.endswith(".json"):
                    pairs[name[:-5]] = _meta(stream.read(MAX_METADATA + 1), name)
                    stream.seek(0)
                reader = DigestReader(stream)
                archive.addfile(entry, reader)
                require(identity == stable_stat(os.fstat(stream.fileno())) == stable_stat(path.lstat()),
                        "file_changed")
                records[name] = {"bytes": entry.size, "sha256": reader.digest.hexdigest()}
    require(paths == file_paths(root), "file_store_changed")
    _check_pairs(records, pairs)
    return files_summary(records)


def files_summary(records):
    return {"files": len(records), "bytes": sum(item["bytes"] for item in records.values()),
            "tree_sha256": hashlib.sha256(encode(records)).hexdigest()}


def read_files(source, expected, destination=None):
    """Verify full member inventory and optionally write into a fresh, private directory."""
    records, pairs = {}, {}
    total = 0
    if destination is not None:
        require(not any(directory(destination).iterdir()), "restore_file_target_not_empty")
    with tarfile.open(fileobj=source, mode="r|") as archive:
        for entry in archive:
            name = match(FILE, entry.name, "unsafe_archive_member")
            require(entry.type == tarfile.REGTYPE and entry.size >= 0 and name not in records,
                    "unsafe_archive_member")
            total += entry.size
            require(len(records) < expected["files"] and total <= expected["bytes"], "file_inventory_mismatch")
            if name.endswith(".json"):
                require(entry.size <= MAX_METADATA, "invalid_file_record")
            with archive.extractfile(entry) as member:
                reader = DigestReader(member)
                if name.endswith(".json"):
                    raw = reader.read(entry.size)
                    pairs[name[:-5]] = _meta(raw, name)
                    if destination is not None:
                        _write_member(destination, name, lambda stream: stream.write(raw))
                elif destination is not None:
                    _write_member(destination, name, lambda stream: shutil.copyfileobj(reader, stream))
                else:
                    shutil.copyfileobj(reader, _Discard())
                require(not member.read(1), "archive_size_mismatch")
                records[name] = {"bytes": entry.size, "sha256": reader.digest.hexdigest()}
    _check_pairs(records, pairs)
    require(files_summary(records) == expected, "file_inventory_mismatch")


def _write_member(root, name, write):
    target = root / name
    target.parent.mkdir(mode=0o700, exist_ok=True)
    directory(target.parent)
    with target.open("xb") as stream:
        write(stream)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_dir(target.parent)
    fsync_dir(root)


class _Discard:
    def write(self, data):
        pass


def inventory(path, identity):
    with decrypted(path, identity) as stream:
        return decode(stream.read(MAX_METADATA + 1))


def check_artifacts(point, manifest):
    fields(manifest, "format point created_at artifacts")
    require(type(manifest["format"]) is int and manifest["format"] == 1
            and manifest["point"] == match(POINT, point.name), "invalid_point")
    fields(manifest["artifacts"], " ".join(ARTIFACTS))
    allowed = {*ARTIFACTS, MANIFEST, SIGNATURE, COMPLETE}
    require({entry.name for entry in point.iterdir()} == allowed, "incomplete_point")
    for name in (SIGNATURE, COMPLETE):
        with open_regular(point / name):
            pass
    for name, expected in manifest["artifacts"].items():
        fields(expected, "bytes sha256")
        require(type(expected["bytes"]) is int and expected["bytes"] > 0, "invalid_artifact_size")
        match(HEX, expected["sha256"])
        require(file_record(point / name) == expected, "artifact_integrity_failed")
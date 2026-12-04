"""Small private state files for operations: atomic JSON replace and bounded JSON-lines append.

Operational state never needs a database write (the monitoring login has none). Files are created mode 0600
inside an operator-chosen private directory; a symlinked path is refused. The application's own outputs for
monitoring (its metrics snapshot and job heartbeats) may instead be 0640 in a setgid directory of the
monitoring group, so a separate monitoring user can read them (finding F-1); nothing else is ever 0640. An interrupted append leaves at
most one partial last line, which readers skip; an interrupted replace leaves the previous file intact.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

MAX_STATE_BYTES = 1 << 20
MODES = (0o600, 0o640)


class StateError(Exception):
    """A state file is missing a safe directory, is a link, or is not valid."""


def _check_parent(path: Path) -> None:
    parent = path.parent
    if not parent.is_dir() or parent.is_symlink():
        raise StateError("state directory missing")
    if path.is_symlink():
        raise StateError("state path is a link")


def write_json(path, value, *, mode: int = 0o600) -> None:
    """Replace path with value as JSON, atomically (temporary file, fsync, os.replace)."""
    if mode not in MODES:
        raise ValueError("mode")
    path = Path(path)
    _check_parent(path)
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    if len(data) > MAX_STATE_BYTES:
        raise StateError("state too large")
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    path = Path(path)
    if path.is_symlink():
        raise StateError("state path is a link")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_STATE_BYTES + 1)
    except FileNotFoundError:
        return default
    if len(data) > MAX_STATE_BYTES:
        raise StateError("state too large")
    try:
        return json.loads(data)
    except ValueError:
        raise StateError("state unreadable") from None


def append_line(path, value, *, max_bytes: int, keep: int) -> None:
    """Append one JSON line. When the file would pass max_bytes it is rotated first (path.1 ... path.<keep>;
    the oldest is dropped), so the total is bounded by about (keep + 1) * max_bytes."""
    path = Path(path)
    _check_parent(path)
    line = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(line) > max_bytes:
        raise StateError("record too large")
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        size = 0
    if size and size + len(line) > max_bytes:
        rotate(path, keep)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def rotate(path: Path, keep: int) -> None:
    for index in range(keep, 0, -1):
        older = path.with_name(f"{path.name}.{index}")
        newer = path if index == 1 else path.with_name(f"{path.name}.{index - 1}")
        if index == keep and older.exists():
            older.unlink()
        if newer.exists():
            os.replace(newer, older)


def read_lines(path, *, limit: int = 10000) -> list:
    """The valid JSON objects of a JSON-lines file, oldest first; a torn or invalid line is skipped."""
    path = Path(path)
    if path.is_symlink():
        raise StateError("state path is a link")
    records = []
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                if not raw.endswith(b"\n"):
                    break                       # An interrupted last append.
                try:
                    value = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    records.append(value)
    except FileNotFoundError:
        return []
    return records[-limit:]

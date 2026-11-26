"""Customer files on disk: uploads, generated files and edited copies, each owned by one account.

Not reachable from the application unless KALILLAC_FILES_ENABLED is set (see FILE_GENERATION.md).

    store = FileStore(root)
    stored = store.put(owner, data, filename, media_type, origin="generated")
    stored, data = store.get(owner, stored.file_id)

Rules:
  * Every file belongs to exactly one owner (an account id). get(), list() and delete() see only
    the caller's own files; another owner's file and a file that does not exist are the same
    FileNotFound, so an identifier reveals nothing about anyone else.
  * Identifiers are 128-bit random values; nothing a customer supplies ever becomes a path. Owner
    directories are named by an unkeyed SHA-256 of the owner id, never the id itself.
  * Quotas per owner (bytes and count) are checked before anything is written, over what is physically
    in the owner's folder: every file's data whether or not its record exists (an upload interrupted
    between the two), every upload temporary, every record, expired ones included. An account's storage
    is bounded by its quota whether or not the retention cleanup has run, and however its uploads ended.
    A file past its availability period cannot be read (get(), record()) and is listed only on request
    (list(include_expired=True)); its owner can still delete it at once. The retention cleanup
    (kalillac_files/retention.py: the application's scheduled run and tools/data_lifecycle.py) deletes it
    from disk once it has been expired for the configured period.
  * One write at a time per owner, across threads and (POSIX) processes: put() and delete() hold the
    owner's lock (an flock on the owner's folder). While put() holds it no other upload of that owner can
    be in progress, so data without a record and upload temporaries found then are abandoned (their
    writer failed or died): put() removes them, in that owner's folder only, before checking the quota.
  * Writes are atomic (temporary file, then rename), metadata included; a write that fails removes its
    temporary, and an upload whose record cannot be written removes its data.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from contextlib import contextmanager

ORIGINS = ("uploaded", "generated", "edited")
_ID = re.compile(r"[A-Za-z0-9_-]{22}")
_ENTRY = re.compile(r"([A-Za-z0-9_-]{22})\.(bin|json)(\.[0-9a-f]{12}\.tmp)?")
# A file made for a durable operation carries its identity in its own record, written with the file (Phase 3E
# corrections): "space:<operation uuid>", and the model's tool invocation that made it.
_OPERATION = re.compile(r"[a-z]{1,16}:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_INVOCATION = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
MAX_FILE_BYTES = 10 * 1024 * 1024
_FLOCK = os.name == "posix" and hasattr(os, "O_NOFOLLOW")

# The operation locks' directory under the root (not an owner folder: retention leaves it alone; its files persist
# and are never removed while the application runs), and how long one acquisition waits before failing closed.
OPERATION_LOCKS = ".operation-locks"
OPERATION_LOCK_SECONDS = 30.0


class FileNotFound(LookupError):
    """No such file for this owner (whether it does not exist or belongs to someone else)."""


class OperationUncertain(RuntimeError):
    """Whether an operation already has a file could not be established (a record could not be read, or is not
    one this release understands). transient: a read error that may pass; otherwise the record itself is the
    problem and needs an operator. Nothing may be generated or stored for the operation meanwhile."""

    def __init__(self, transient):
        super().__init__("transient" if transient else "unreadable")
        self.transient = transient


@dataclass(frozen=True)
class OperationScan:
    """Every record of an owner's folder examined for one operation. records: its files (expired ones included).
    complete: every record was read and understood, so `records` is all there is; otherwise transient says
    whether the failure was a read error (retry) or a malformed or incompatible record (an operator's)."""
    records: tuple
    complete: bool
    transient: bool = False


class OperationLockTimeout(RuntimeError):
    """The operation's lock was not acquired in time (another worker holds it): nothing was decided or stored."""


class OperationLockRequired(RuntimeError):
    """A store or scan for an operation was attempted without holding that operation's lock (operation_lock)."""


class QuotaExceeded(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class StoredFile:
    file_id: str
    filename: str
    media_type: str
    size: int
    origin: str
    created_at: str          # ISO 8601, UTC
    expires_at: str
    parent_id: str | None = None
    # The durable operation that made this file, and the tool invocation within it (None for every other file).
    # Recovery evidence only: never shown to a client (public() leaves them out).
    operation: str | None = None
    invocation: str | None = None

    def public(self):
        """What a customer's client may see: never the owner or a path."""
        return {"id": self.file_id, "filename": self.filename, "media_type": self.media_type, "size": self.size,
                "origin": self.origin, "created_at": self.created_at, "expires_at": self.expires_at,
                "parent_id": self.parent_id}


@dataclass(frozen=True)
class StorageUsage:
    """An owner's storage as the quota counts it (FileStore.usage). used_*: committed files, expired ones awaiting
    cleanup included; reserved_*: uncommitted entries the quota also counts (never part of used_*); expired_*: the
    part of used_* past its availability period; limit_*: the quota."""
    used_bytes: int
    used_files: int
    reserved_bytes: int
    reserved_files: int
    expired_bytes: int
    expired_files: int
    limit_bytes: int
    limit_files: int

    def report(self, can_add):
        """GET /api/account/storage's body. remaining_* is what the next upload can still take: the quota less
        used and reserved, never negative."""
        return {
            "status": "active",
            "used_bytes": self.used_bytes,
            "limit_bytes": self.limit_bytes,
            "reserved_bytes": self.reserved_bytes,
            "remaining_bytes": max(0, self.limit_bytes - self.used_bytes - self.reserved_bytes),
            "files_used": self.used_files,
            "files_limit": self.limit_files,
            "files_reserved": self.reserved_files,
            "files_remaining": max(0, self.limit_files - self.used_files - self.reserved_files),
            "expired_files": self.expired_files,
            "expired_bytes": self.expired_bytes,
            "can_add": bool(can_add),
        }


class FileStore:
    def __init__(self, root, *, max_owner_bytes=250 * 1024 * 1024, max_owner_files=300,
                 retention=timedelta(days=30), clock=None):
        self.root = Path(root)
        self.max_owner_bytes, self.max_owner_files = max_owner_bytes, max_owner_files
        self.retention = retention
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._locks, self._guard = {}, threading.Lock()
        self._operation_locks = {}          # Without flock only: this process's lock per operation.
        self._held = threading.local()      # The operations whose lock this thread holds.
        self.root.mkdir(parents=True, exist_ok=True)

    # --- paths ------------------------------------------------------------------------------

    def _folder(self, owner):
        if type(owner) is not str or not owner or len(owner) > 200:
            raise ValueError("owner must be a non-empty string")
        return self.root / hashlib.sha256(owner.encode("utf-8")).hexdigest()[:32]

    def _lock(self, owner):
        with self._guard:
            return self._locks.setdefault(owner, threading.Lock())

    @contextmanager
    def _exclusive(self, owner, folder):
        """The owner's lock: this process's threads, and on POSIX every process using this root (an flock on
        the owner's folder, released by the kernel if its holder dies). Yields whether it spans processes."""
        with self._lock(owner):
            if not _FLOCK:
                yield False
                return
            import fcntl
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield True
            finally:
                os.close(fd)

    # --- the operation lock ---------------------------------------------------------------------------

    def _holding(self):
        held = getattr(self._held, "operations", None)
        if held is None:
            held = self._held.operations = set()
        return held

    def _require_operation_lock(self, owner, operation):
        if (owner, operation) not in self._holding():
            raise OperationLockRequired("the operation's lock is not held")

    @contextmanager
    def operation_lock(self, owner, operation, timeout=None):
        """One operation's exclusive lock, independent of any database: held by at most one thread of one process
        at a time, across every process using this root. Every store (put) and scan (operation_scan) for an
        operation requires it, so a worker that proved its ownership under this lock and then lost its database
        session still finishes -- or abandons -- its write before any other worker can scan for, or store, the
        operation's files; and a worker that takes it afterwards meets the new owner in the database.

        The lock is an flock on root/.operation-locks/<sha256(owner, operation)>.lock: exclusive between
        separate open files, so between threads as well as processes, and released by the kernel when its
        holder's process ends however it ends.

        Lifecycle. The lock file stays at its path for good: it is created once, never removed or replaced by the
        application (retention leaves the folder alone), so every process and thread that locks the operation
        locks the same inode. Release unlocks it (LOCK_UN, which also covers a copy of the descriptor inherited by
        a forked child) and closes the descriptor in an unconditional finally: whatever fails -- the body, the
        unlock, an acquisition that times out or is interrupted -- the descriptor is closed and the kernel lock
        released.

        Exclusion holds only while nothing outside the application deletes or replaces an operation's lock file
        while application processes run (cleanup is a maintenance step with every application process stopped).
        If the file were replaced anyway, a process holding the old file and a newcomer locking the new one could
        hold the operation at the same time; no check here can prevent that. The one thing the check below does
        limit: after locking, a holder verifies that the path still names the inode it locked, and if not it
        starts again on the current file, so a waiter that was queued on a replaced file does not proceed on it.

        Acquisition polls without blocking and raises OperationLockTimeout after `timeout` seconds
        (OPERATION_LOCK_SECONDS when not given). Not reentrant. Order: this lock, then the database, then the
        owner's lock. Without flock (not POSIX) it is this process's lock only."""
        if type(operation) is not str or _OPERATION.fullmatch(operation) is None:
            raise ValueError("invalid operation")
        self._folder(owner)                                         # Validates the owner.
        key = (owner, operation)
        held = self._holding()
        if key in held:
            raise RuntimeError("the operation lock is not reentrant")
        name = hashlib.sha256(f"{owner}\x00{operation}".encode("utf-8")).hexdigest() + ".lock"
        timeout = OPERATION_LOCK_SECONDS if timeout is None else timeout
        deadline = time.monotonic() + timeout
        if not _FLOCK:
            with self._guard:
                lock = self._operation_locks.setdefault(name, threading.Lock())
            if not lock.acquire(timeout=max(0.0, timeout)):
                raise OperationLockTimeout(name)
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
                lock.release()
            return
        import fcntl
        folder = self.root / OPERATION_LOCKS
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / name
        while True:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
            try:
                if self._lock_current(fcntl, fd, path, deadline, name):
                    break
            except BaseException:
                os.close(fd)                                        # Not acquired: never left open.
                raise
            os.close(fd)                                            # Replaced from outside: lock the current one.
        try:
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass                                            # The close below releases it all the same.
        finally:
            os.close(fd)                                            # Unconditional: releases the kernel lock.

    @staticmethod
    def _lock_current(fcntl, fd, path, deadline, name):
        """Lock fd (polling until deadline, then OperationLockTimeout); then whether the path still names it."""
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OperationLockTimeout(name) from None
                time.sleep(0.01)
        try:
            current = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return False
        mine = os.fstat(fd)
        return (current.st_dev, current.st_ino) == (mine.st_dev, mine.st_ino)

    @staticmethod
    def _write(path, data):
        temporary = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
        try:
            with open(temporary, "xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _usage(folder):
        """What is physically in an owner's folder: (file ids, data bytes, abandoned entry names). Data is
        counted whether or not its record exists, temporaries included; a file id counts once whatever of it
        is on disk. Abandoned: data without a record, and temporaries (only ever so while the owner's lock is
        held). Entries FileStore does not write (another name, a link, a directory) are left alone."""
        ids, size, leftover = set(), 0, []
        try:
            entries = list(os.scandir(folder))
        except FileNotFoundError:
            return ids, size, leftover
        names = {entry.name for entry in entries}
        for entry in entries:
            match = _ENTRY.fullmatch(entry.name)
            if match is None:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            file_id, kind, temporary = match.groups()
            ids.add(file_id)
            if kind == "bin":
                size += info.st_size
            if temporary or (kind == "bin" and file_id + ".json" not in names):
                leftover.append(entry.name)
        return ids, size, leftover

    @staticmethod
    def _remove(folder, names):
        for name in names:
            try:
                (folder / name).unlink()
            except FileNotFoundError:
                pass

    def _records(self, folder, include_expired=False):
        now = self.clock()
        found = []
        if not folder.is_dir():
            return found
        for meta in folder.glob("*.json"):
            try:
                record = StoredFile(**json.loads(meta.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                continue
            if include_expired or datetime.fromisoformat(record.expires_at) > now:
                found.append(record)
        return found

    def available(self, record):
        """Whether a record is still within its availability period (readable and downloadable)."""
        return datetime.fromisoformat(record.expires_at) > self.clock()

    # --- operations -------------------------------------------------------------------------

    def put(self, owner, data, filename, media_type, origin, parent_id=None, operation=None, invocation=None):
        """Store one file and its record together. operation/invocation, when given, are written into the
        record in the same step, so a file made for a durable operation is findable by it (operation_scan) from
        the moment it exists: there is no window in which it exists without that evidence. Under the owner's
        lock, a file this operation already stored for this invocation is returned instead of storing another,
        and when that cannot be established (OperationUncertain) nothing is stored."""
        if operation is not None:
            self._require_operation_lock(owner, operation)          # Before anything is read or written.
        if type(data) is not bytes or not data or len(data) > MAX_FILE_BYTES:
            raise QuotaExceeded("file_too_large")
        if origin not in ORIGINS or type(filename) is not str or not filename or len(filename) > 255 \
                or "/" in filename or "\\" in filename or type(media_type) is not str or len(media_type) > 120:
            raise ValueError("invalid file record")
        if parent_id is not None and _ID.fullmatch(parent_id) is None:
            raise ValueError("invalid parent")
        if (operation is None) != (invocation is None) or (operation is not None and (
                type(operation) is not str or _OPERATION.fullmatch(operation) is None
                or type(invocation) is not str or _INVOCATION.fullmatch(invocation) is None)):
            raise ValueError("invalid operation")
        folder = self._folder(owner)
        folder.mkdir(parents=True, exist_ok=True)
        with self._exclusive(owner, folder) as across_processes:
            if operation is not None:
                scan = self._scan(folder, operation)
                if not scan.complete:
                    raise OperationUncertain(scan.transient)
                for existing in scan.records:
                    if existing.invocation == invocation:
                        return existing                             # Already stored: never a second copy.
            ids, size, leftover = self._usage(folder)               # Everything on disk counts.
            if leftover and across_processes:
                # No other upload of this owner can be running: these were abandoned. Reclaim them.
                self._remove(folder, leftover)
                ids, size, _leftover = self._usage(folder)
            if len(ids) + 1 > self.max_owner_files:
                raise QuotaExceeded("file_count_quota_exceeded")
            if size + len(data) > self.max_owner_bytes:
                raise QuotaExceeded("storage_quota_exceeded")
            now = self.clock()
            record = StoredFile(secrets.token_urlsafe(16), filename, media_type, len(data), origin,
                                now.isoformat(), (now + self.retention).isoformat(), parent_id, operation, invocation)
            blob = folder / (record.file_id + ".bin")
            self._write(blob, data)
            try:
                self._write(folder / (record.file_id + ".json"), json.dumps(asdict(record)).encode("utf-8"))
            except BaseException:
                self._remove(folder, [blob.name])                   # No data is left without its record.
                raise
            return record

    def _own(self, owner, file_id):
        """The owner's record, expired or not."""
        if type(file_id) is not str or _ID.fullmatch(file_id) is None:
            raise FileNotFound(file_id)
        meta = self._folder(owner) / (file_id + ".json")
        try:
            return StoredFile(**json.loads(meta.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            raise FileNotFound(file_id) from None

    def record(self, owner, file_id):
        record = self._own(owner, file_id)
        if not self.available(record):
            raise FileNotFound(file_id)
        return record

    def get(self, owner, file_id):
        record = self.record(owner, file_id)
        try:
            data = (self._folder(owner) / (file_id + ".bin")).read_bytes()
        except OSError:
            raise FileNotFound(file_id) from None
        if len(data) != record.size:
            raise FileNotFound(file_id)
        return record, data

    def operation_scan(self, owner, operation):
        """Every file the owner has for this operation, expired ones included, oldest first, under the owner's
        lock, and whether that answer is complete. Unlike list(), a record that cannot be read or understood is
        never passed over as absent: the scan is then incomplete, and recovery must not take it as "no file"."""
        if type(operation) is not str or _OPERATION.fullmatch(operation) is None:
            raise ValueError("invalid operation")
        self._require_operation_lock(owner, operation)
        folder = self._folder(owner)
        if not folder.is_dir():
            return OperationScan((), True)
        with self._exclusive(owner, folder):
            return self._scan(folder, operation)

    def operation_files(self, owner, operation):
        """The owner's available files made for this operation, oldest first. Raises OperationUncertain when the
        scan is incomplete."""
        scan = self.operation_scan(owner, operation)
        if not scan.complete:
            raise OperationUncertain(scan.transient)
        return [record for record in scan.records if self.available(record)]

    def _scan(self, folder, operation):
        found, transient, unreadable = [], False, False
        try:
            entries = list(os.scandir(folder))
        except FileNotFoundError:
            return OperationScan((), True)
        except OSError:
            return OperationScan((), False, True)
        for entry in entries:
            match = _ENTRY.fullmatch(entry.name)
            if match is None or match.group(2) != "json" or match.group(3):
                continue                                    # Data, temporaries and other names hold no record.
            try:
                raw = (folder / entry.name).read_text(encoding="utf-8")
            except FileNotFoundError:
                continue                                    # Deleted meanwhile (by its owner): not an output.
            except (OSError, UnicodeDecodeError) as error:
                if isinstance(error, UnicodeDecodeError):
                    unreadable = True
                else:
                    transient = True
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                unreadable = True                           # Cannot tell whose operation it was.
                continue
            if not isinstance(data, dict):
                unreadable = True
                continue
            if data.get("operation") != operation:
                continue                                    # Readable, and not this operation's.
            try:
                found.append(StoredFile(**data))
            except TypeError:
                unreadable = True                           # This operation's, but not a record this release reads.
        complete = not transient and not unreadable
        return OperationScan(tuple(sorted(found, key=lambda record: (record.created_at, record.file_id))), complete,
                             transient and not unreadable)

    def list(self, owner, include_expired=False):
        return sorted(self._records(self._folder(owner), include_expired), key=lambda record: record.created_at,
                      reverse=True)

    def usage(self, owner):
        """What the owner's quota counts against the next upload, for reporting (GET /api/account/storage). Read
        only: nothing is created, reclaimed or removed.

        Taken under the owner's lock, so it is the figure put() would check at this moment, by put()'s own rules
        (_usage): every file with a record, expired files awaiting cleanup included (reported again, separately, as
        expired_*), and their data. Entries without a record (data whose record was never written, upload
        temporaries) are the difference between what is committed and what is on disk:
          * across processes (POSIX flock, the production case) no upload of this owner can be in progress while
            the lock is held, so they are abandoned, and put() reclaims them before its check: they do not count,
            and nothing is reserved;
          * without flock, put() counts them (they may belong to an upload still running in another process):
            they are reported as reserved, never also as used.
        A record that cannot be read still counts as a file (put() counts it), but not as expired."""
        folder = self._folder(owner)
        if not folder.is_dir():
            return StorageUsage(0, 0, 0, 0, 0, 0, self.max_owner_bytes, self.max_owner_files)
        try:
            with self._exclusive(owner, folder) as across_processes:
                return self._measure(folder, across_processes)
        except FileNotFoundError:                       # The folder was removed meanwhile: nothing is stored.
            return StorageUsage(0, 0, 0, 0, 0, 0, self.max_owner_bytes, self.max_owner_files)

    def _measure(self, folder, across_processes):
        now = self.clock()
        records, data, pending_ids, pending_bytes = set(), {}, set(), 0
        try:
            entries = list(os.scandir(folder))
        except FileNotFoundError:
            entries = []
        for entry in entries:
            match = _ENTRY.fullmatch(entry.name)
            if match is None:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            file_id, kind, temporary = match.groups()
            if temporary:
                pending_ids.add(file_id)
                pending_bytes += info.st_size if kind == "bin" else 0
            elif kind == "json":
                records.add(file_id)
            else:
                data[file_id] = info.st_size
        used_bytes = sum(size for file_id, size in data.items() if file_id in records)
        # Data without its record is uncommitted, like a temporary; a file id counts once (as _usage does).
        orphans = {file_id: size for file_id, size in data.items() if file_id not in records}
        pending_ids = (pending_ids | set(orphans)) - records
        pending_bytes += sum(orphans.values())
        expired_files = expired_bytes = 0
        for file_id in records:
            try:
                record = StoredFile(**json.loads((folder / (file_id + ".json")).read_text(encoding="utf-8")))
                expired = datetime.fromisoformat(record.expires_at) <= now
            except (OSError, ValueError, TypeError):
                continue
            if expired:
                expired_files += 1
                expired_bytes += data.get(file_id, 0)
        if across_processes:
            pending_ids, pending_bytes = set(), 0          # Abandoned: put() reclaims them before it counts.
        return StorageUsage(used_bytes, len(records), pending_bytes, len(pending_ids), expired_bytes, expired_files,
                            self.max_owner_bytes, self.max_owner_files)

    def delete(self, owner, file_id):
        """Delete one of the owner's files, expired or not: its data, then its record."""
        self._own(owner, file_id)
        folder = self._folder(owner)
        with self._exclusive(owner, folder):
            for suffix in (".bin", ".json"):
                try:
                    (folder / (file_id + suffix)).unlink()
                except FileNotFoundError:
                    pass

    def purge(self, delete_after=timedelta(0)):
        """Delete files expired for longer than delete_after (plus retention.SAFETY_MARGIN), abandoned
        upload temporaries and orphaned data, through kalillac_files.retention's rules; returns how many
        files were deleted, or None when another run holds the retention lock. The application's scheduled
        run and the operator command (tools/data_lifecycle.py files) share that lock."""
        from .retention import run_exclusive
        report = run_exclusive(self.root, delete_after=delete_after, now=self.clock(), apply=True)
        return None if report is None else report.deleted_files

"""Phase 3E operation-lock lifecycle (Codex's review of 40d07e2).

(1) P2: release ran os.unlink(path) before os.close(fd); when the unlink failed (the lock folder had lost write
permission), the descriptor, and with it the flock, stayed open until the process ended, and the retry could not
recover the stored document (503). (2) Removing a lock file's path while other processes may have it open risks two
lock domains for one operation (a waiter on the old inode, a newcomer on a new one).

Now the lock file stays at its path; release unlocks and closes the descriptor in an unconditional finally; and a
holder re-checks that the path still names the inode it locked. Everything here uses real Linux flock on disposable
files, real child processes, and (for the end-to-end case) the real Space send on a disposable SQLite.
"""
from __future__ import annotations

import fcntl
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import app_fastapi_candidate as app
from kalillac_files import store as store_module
from kalillac_files.store import OPERATION_LOCKS, FileStore, OperationLockTimeout
from spaces_test_support import new_request_id
from test_space_file_recovery import api, files  # noqa: F401
from test_space_files import new_space, provider, send, world  # noqa: F401

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real Linux flock and /proc")

OPERATION = "space:3f0c8a52-6a1e-4c55-9d8e-0d6c1f2b7a10"
CANDIDATE = Path(app.__file__).resolve().parent

# A separate process that takes and releases the operation's lock on command, and reports the inode of the file it
# holds the lock on (read through its own open descriptor, not the path).
LOCKER = r"""
import os, sys
from kalillac_files.store import FileStore, OperationLockTimeout, OPERATION_LOCKS
root, owner, operation = sys.argv[1:4]
store = FileStore(root)
folder = os.path.join(root, OPERATION_LOCKS)

def held_inode():
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}").startswith(folder):
                return os.stat(f"/proc/self/fd/{fd}").st_ino
        except OSError:
            pass
    return None

print("ready", flush=True)
current = None
for line in sys.stdin:
    command = line.split()
    if command[0] == "acquire":
        current = store.operation_lock(owner, operation, timeout=float(command[1]))
        try:
            current.__enter__()
            print("held", held_inode(), flush=True)
        except OperationLockTimeout:
            current = None
            print("timeout", flush=True)
    elif command[0] == "release":
        current.__exit__(None, None, None)
        current = None
        print("released", flush=True)
    else:
        break
"""


class Locker:
    def __init__(self, root):
        env = dict(os.environ, PYTHONPATH=str(CANDIDATE), PYTHONDONTWRITEBYTECODE="1")
        self.process = subprocess.Popen([sys.executable, "-B", "-c", LOCKER, str(root), "o", OPERATION],
                                        cwd=str(CANDIDATE), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        assert self.expect(30) == "ready", self.process.stderr.read()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line.strip())

    def send(self, command):
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()

    def expect(self, timeout):
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty:
            return None

    def held(self, timeout):
        line = self.expect(timeout)
        assert line is not None and line.startswith("held "), line
        return int(line.split()[1])

    def close(self):
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGKILL)
        self.process.wait(10)


@pytest.fixture
def lockers(tmp_path):
    made = []

    def make():
        locker = Locker(tmp_path)
        made.append(locker)
        return locker
    yield make
    for locker in made:
        locker.close()


def lock_path(root):
    [path] = list((Path(root) / OPERATION_LOCKS).iterdir())
    return path


def open_lock_descriptors(root):
    """This process's descriptors open on a file of the lock folder (the kernel's view, through /proc)."""
    folder, found = str(Path(root) / OPERATION_LOCKS), []
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}").startswith(folder):
                found.append(int(fd))
        except OSError:
            pass
    return found


def held_inode(root):
    [fd] = open_lock_descriptors(root)
    return os.stat(f"/proc/self/fd/{fd}").st_ino


# --- 1. a filesystem error cannot leave the operation locked ---------------------------------------------------------


def test_codex_round4_a_lock_folder_without_write_permission_does_not_leave_the_operation_locked(files, api,
                                                                                                monkeypatch):
    """Codex's reproduction: the document is stored; the lock folder loses write permission before the lock is
    released; permission is restored; the retry must recover the document."""
    space_id, conversation_id = new_space(api)
    monkeypatch.setattr(store_module, "OPERATION_LOCK_SECONDS", 1.0)
    locks = files.store.root / OPERATION_LOCKS
    real_put = files.store.put

    def put(*args, **kwargs):
        record = real_put(*args, **kwargs)
        os.chmod(locks, 0o500)
        return record
    monkeypatch.setattr(files.store, "put", put)
    key = new_request_id()
    try:
        first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    finally:
        if locks.exists():
            os.chmod(locks, 0o700)
    monkeypatch.setattr(files.store, "put", real_put)
    assert open_lock_descriptors(files.store.root) == []
    assert first.status_code == 200, first.text                   # Release no longer writes to the folder.
    [made] = files.stored()
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert retried.status_code == 200, retried.text                # The same key: replayed, nothing made again.
    assert [f["id"] for f in retried.json()["assistant_message"]["files"]] == [made.file_id]
    assert len(files.stored()) == 1 and files.model.calls == 2


def test_a_failing_unlock_still_closes_the_descriptor_and_another_process_gets_the_lock(tmp_path, lockers,
                                                                                         monkeypatch):
    store = FileStore(tmp_path)
    real_flock = fcntl.flock

    def flock(fd, operation):
        if operation == fcntl.LOCK_UN:
            raise OSError(5, "synthetic I/O error on unlock")
        return real_flock(fd, operation)
    monkeypatch.setattr(fcntl, "flock", flock)
    with store.operation_lock("o", OPERATION):
        pass
    monkeypatch.setattr(fcntl, "flock", real_flock)
    assert open_lock_descriptors(tmp_path) == []
    other = lockers()
    other.send("acquire 2")
    assert other.held(5) == lock_path(tmp_path).stat().st_ino


# --- 2. every descriptor closes, whatever happens ------------------------------------------------------------------


def test_every_descriptor_closes_after_an_error_an_interruption_and_a_timeout(tmp_path, lockers):
    store = FileStore(tmp_path)
    with pytest.raises(RuntimeError, match="storage failed"):
        with store.operation_lock("o", OPERATION):
            raise RuntimeError("storage failed")
    assert open_lock_descriptors(tmp_path) == []
    with pytest.raises(KeyboardInterrupt):
        with store.operation_lock("o", OPERATION):
            raise KeyboardInterrupt()
    assert open_lock_descriptors(tmp_path) == []
    holder = lockers()
    holder.send("acquire 5")
    holder.held(5)
    with pytest.raises(OperationLockTimeout):
        with store.operation_lock("o", OPERATION, timeout=0.3):
            pass
    assert open_lock_descriptors(tmp_path) == []                   # A timed-out acquisition leaves nothing open.
    holder.send("release")
    assert holder.expect(5) == "released"
    with store.operation_lock("o", OPERATION, timeout=5):           # Not reentrant: refused, nothing more opened.
        with pytest.raises(RuntimeError, match="not reentrant"):
            with store.operation_lock("o", OPERATION):
                pass
        assert len(open_lock_descriptors(tmp_path)) == 1
    assert open_lock_descriptors(tmp_path) == []


def test_a_lock_folder_that_cannot_be_written_fails_closed_without_opening_anything(tmp_path):
    store = FileStore(tmp_path)
    (tmp_path / OPERATION_LOCKS).mkdir(mode=0o500)
    try:
        with pytest.raises(PermissionError):
            with store.operation_lock("o", OPERATION, timeout=0.3):   # The file cannot be created.
                pass
    finally:
        (tmp_path / OPERATION_LOCKS).chmod(0o700)
    assert open_lock_descriptors(tmp_path) == []
    with store.operation_lock("o", OPERATION, timeout=1):
        pass


# --- 3-4. the lock file persists and is reused ---------------------------------------------------------------------


def test_a_released_lock_leaves_its_file_for_the_next_holder(tmp_path, lockers):
    store = FileStore(tmp_path)
    with store.operation_lock("o", OPERATION):
        first = held_inode(tmp_path)
    path = lock_path(tmp_path)
    assert path.stat().st_ino == first and path.stat().st_size == 0
    with store.operation_lock("o", OPERATION, timeout=1):         # A second attempt, the same file.
        assert held_inode(tmp_path) == first
    other = lockers()
    other.send("acquire 2")
    assert other.held(5) == first                                    # And another process, the same file.
    other.send("release")
    assert other.expect(5) == "released"
    assert lock_path(tmp_path).stat().st_ino == first


# --- 5-6. every process locks the same file; release cannot split the operation -------------------------------------


def test_three_processes_lock_the_same_file_one_at_a_time(tmp_path, lockers):
    a, b, c = lockers(), lockers(), lockers()
    a.send("acquire 5")
    inode = a.held(5)
    b.send("acquire 20")
    c.send("acquire 20")
    assert b.expect(0.5) is None and c.expect(0.5) is None          # Both wait on the held lock.
    a.send("release")
    assert a.expect(5) == "released"
    lines = {}
    deadline = time.monotonic() + 5
    while not lines and time.monotonic() < deadline:
        for name, locker in (("b", b), ("c", c)):
            line = locker.expect(0.05)
            if line is not None:
                lines[name] = line
    [(first, line)] = lines.items()                                  # Exactly one of them got it.
    second = c if first == "b" else b
    holder = b if first == "b" else c
    assert int(line.split()[1]) == inode
    assert second.expect(1.0) is None                                # The other still waits.
    holder.send("release")
    assert holder.expect(5) == "released"
    assert second.held(5) == inode                                   # The same inode throughout.
    assert lock_path(tmp_path).stat().st_ino == inode


def test_a_waiter_on_a_replaced_lock_file_does_not_proceed_on_it(tmp_path, lockers):
    """Codex's inode-replacement race, three processes: A holds the lock on inode X; B has opened X and waits; the
    path is replaced (by something outside the application -- forbidden while it runs) by inode Y; C locks Y.

    This shows why replacement is forbidden: A (on X) and C (on Y) then hold the operation at the same time, and
    nothing in the lock can prevent that. What the inode check does limit: when A releases, B gets the kernel lock
    on X, finds that the path names Y, and does not proceed on X; it waits for C. Exclusion is guaranteed only while
    active lock files are never deleted or replaced."""
    a, b, c = lockers(), lockers(), lockers()
    a.send("acquire 5")
    x = a.held(5)
    b.send("acquire 30")
    assert b.expect(0.5) is None                                     # B has opened X and waits.
    path = lock_path(tmp_path)
    path.unlink()                                                    # Replaced from outside: a new inode, Y.
    path.touch(mode=0o600)
    y = path.stat().st_ino
    assert y != x
    c.send("acquire 5")
    assert c.held(5) == y                                            # C holds Y while A still holds X.
    a.send("release")
    assert a.expect(5) == "released"
    assert b.expect(1.5) is None                                     # B locked X, saw Y, and waits for C.
    c.send("release")
    assert c.expect(5) == "released"
    assert b.held(5) == y                                            # Only now, and on the current file.


# --- 7. a dead process releases the lock -----------------------------------------------------------------------------


def test_a_killed_process_releases_the_lock_on_the_same_file(tmp_path, lockers):
    store = FileStore(tmp_path)
    holder = lockers()
    holder.send("acquire 5")
    inode = holder.held(5)
    holder.process.send_signal(signal.SIGKILL)
    holder.process.wait(10)
    started = time.monotonic()
    with store.operation_lock("o", OPERATION, timeout=5):
        assert held_inode(tmp_path) == inode
    assert time.monotonic() - started < 2

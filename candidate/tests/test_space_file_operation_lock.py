"""Phase 3E final concurrency correction: the operation's own lock, independent of the database.

Codex's review of 734a597: the operation fence was a database transaction. When the old worker's database session
ended after it proved ownership, PostgreSQL released its lock; the clock passed the lease (901 s); a retry took the
operation over, scanned, found nothing and stored a document; the old worker resumed and stored a second one (its
invocation differed, so invocation de-duplication could not help).

Now every scan for and store of an operation's files runs under FileStore.operation_lock (an flock per operation,
across threads and processes), taken before the database fence and held until the action has ended. The suites run
the real Spaces router, Space generation, quota, file service, store and document worker, on SQLite and on a fresh
database of the disposable PostgreSQL (KALILLAC_REGISTRATION_TEST_POSTGRES_URL), the old worker's session ended for
real (pg_terminate_backend); separate worker processes are real child processes.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

pytest.importorskip("docx")
pytest.importorskip("typst")

import app_fastapi_candidate as app
from kalillac_db.models import SpaceFileOperation
from kalillac_files import retention
from kalillac_files import store as store_module
from kalillac_files.store import (OPERATION_LOCKS, FileStore, OperationLockRequired, OperationLockTimeout)
from kalillac_spaces import repository as repo
from space_files_pg_support import kill_session, provider, world  # noqa: F401  (fixtures: both databases)
from spaces_test_support import client
from test_space_file_fence import fail_first_attempt_after_storing
from test_space_file_recovery import files, operations  # noqa: F401
from test_space_files import _post, body, charged, new_space, send

OPERATION = "space:3f0c8a52-6a1e-4c55-9d8e-0d6c1f2b7a10"
CANDIDATE = Path(app.__file__).resolve().parent

# A separate worker process: takes the operation's lock, says so, waits for a line, then stores a tagged file
# ("store") or writes only a data file, as a publication cut short would ("partial"), and waits to be killed.
CHILD = r"""
import sys
from kalillac_files.store import FileStore
root, owner, operation, mode = sys.argv[1:5]
store = FileStore(root)
with store.operation_lock(owner, operation, timeout=20):
    print("held", flush=True)
    sys.stdin.readline()
    if mode == "store":
        record = store.put(owner, b"%PDF-1.4 made by another process", "plan.pdf", "application/pdf", "generated",
                           operation=operation, invocation="call_other_process")
        print("stored " + record.file_id, flush=True)
    else:
        folder = store._folder(owner)
        folder.mkdir(parents=True, exist_ok=True)
        store._write(folder / ("H" * 22 + ".bin"), b"%PDF-1.4 cut short")
        print("partial", flush=True)
        sys.stdin.readline()
"""


class Child:
    def __init__(self, root, owner, operation, mode="store"):
        env = dict(os.environ, PYTHONPATH=str(CANDIDATE), PYTHONDONTWRITEBYTECODE="1")
        self.process = subprocess.Popen([sys.executable, "-B", "-c", CHILD, str(root), owner, operation, mode],
                                        cwd=str(CANDIDATE), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
        assert self.line() == "held", self.process.stderr.read()

    def line(self):
        return self.process.stdout.readline().strip()

    def go(self):
        self.process.stdin.write("\n")
        self.process.stdin.flush()
        return self.line()

    def finish(self, timeout=30):
        self.process.stdin.close()
        return self.process.wait(timeout)

    def kill(self):
        self.process.send_signal(signal.SIGKILL)
        self.process.wait(10)


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the operation lock spans processes on POSIX (flock)")


@pytest.fixture
def api(files):
    with client(files.application()) as c:
        yield c


def operation_attempt(files, conversation_id):
    with files.world.factory() as session:
        return session.scalar(select(SpaceFileOperation.attempt).where(
            SpaceFileOperation.conversation_id == uuid.UUID(conversation_id)))


async def until_taken_over(files, conversation_id, old_attempt, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if await asyncio.to_thread(operation_attempt, files, conversation_id) != old_attempt:
            return True
        await asyncio.sleep(0.05)
    return False


def http(files):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=files.application()), base_url="https://testserver",
                             timeout=300)


# --- Codex's sequence: the old worker's database session ends after it proved ownership ------------------------------


@pytest.mark.parametrize("moment", ["before", "during", "after"])
def test_codex_a_lost_database_session_cannot_let_a_second_file_be_stored(files, api, monkeypatch, moment):
    """The old worker proves ownership; its database session is ended (its row lock with it) before, during or after
    it publishes its file; the clock passes the 900-second lease; the real begin_send takes the operation over; the
    retry tries to recover and store; the old worker resumes. One file, the retry saves it, nothing is made again."""
    space_id, conversation_id = new_space(api)
    paused, resume = threading.Event(), threading.Event()
    state = {"session": None, "attempt": None, "armed": True}
    real_fence, real_write, real_put = repo.fence_operation, FileStore._write, files.store.put

    def interrupt():
        state["armed"] = False
        try:
            kill_session(files.world, state["session"])
        finally:
            paused.set()
        assert resume.wait(120)

    def fence_operation(session, *args, **kwargs):
        real_fence(session, *args, **kwargs)
        if state["armed"]:
            state["session"], state["attempt"] = session, args[3]
            if moment == "before":
                interrupt()                                  # Ownership proven; nothing written yet.

    def write(path, data):
        if state["armed"] and moment == "during" and state["session"] is not None and str(path).endswith(".bin"):
            interrupt()                                      # The data file is about to be written.
        return real_write(path, data)

    def put(*args, **kwargs):
        record = real_put(*args, **kwargs)
        if state["armed"] and moment == "after" and state["session"] is not None:
            interrupt()                                      # Published; its transaction not yet committed.
        return record
    monkeypatch.setattr(repo, "fence_operation", fence_operation)
    monkeypatch.setattr(FileStore, "_write", staticmethod(write))
    monkeypatch.setattr(files.store, "put", put)
    data = body("Plan", file_format="docx")

    async def scenario():
        async with http(files) as h:
            old = asyncio.create_task(_post(space_id, conversation_id, data)(h))
            assert await asyncio.to_thread(paused.wait, 60), "the old worker never reached its store"
            files.world.advance(901)
            retry = asyncio.create_task(_post(space_id, conversation_id, data)(h))
            took_over = await until_taken_over(files, conversation_id, state["attempt"])
            await asyncio.wait([retry], timeout=3)
            waited = not retry.done()                       # It cannot decide while the old worker holds the lock.
            resume.set()
            return took_over, waited, await retry, await old
    took_over, waited, retry, old = asyncio.run(scenario())
    [made] = files.stored()
    assert took_over and waited
    assert retry.status_code == 200, retry.text
    assert [f["id"] for f in retry.json()["assistant_message"]["files"]] == [made.file_id]
    assert made.invocation == "c1" and files.model.calls == 1          # The old worker's one call; none since.
    assert old.status_code != 200 and charged(files.world) == 1 and operations(files.world) == 0


# --- separate processes ---------------------------------------------------------------------------------------------


def test_a_worker_in_another_process_holding_the_lock_is_waited_for_and_its_file_recovered(files, api):
    space_id, conversation_id = new_space(api)
    key = uuid.uuid4()
    fingerprint = repo.request_fingerprint("Plan", "pdf", None, None)
    with files.world.factory() as session, session.begin():
        prepared = repo.begin_send(session, files.world.users["a"], uuid.UUID(space_id), uuid.UUID(conversation_id),
                                   key, "Plan", files.world.clock(), 900, fingerprint=fingerprint, file_send=True)
    child = Child(files.store.root, files.owner(), prepared.operation.tag)   # Proved ownership; about to store.
    try:
        files.world.advance(901)

        async def scenario():
            async with http(files) as h:
                retry = asyncio.create_task(_post(space_id, conversation_id, {
                    "message": "Plan", "client_request_id": str(key), "file_format": "pdf"})(h))
                took_over = await until_taken_over(files, conversation_id, prepared.attempt)
                await asyncio.wait([retry], timeout=2)
                waited = not retry.done()
                stored = await asyncio.to_thread(child.go)  # The other process stores, then releases.
                return took_over, waited, stored, await retry
        took_over, waited, stored, retry = asyncio.run(scenario())
        assert child.finish() == 0
    finally:
        if child.process.poll() is None:
            child.kill()
    assert took_over and waited and stored.startswith("stored ")
    assert retry.status_code == 200, retry.text
    assert [f["id"] for f in retry.json()["assistant_message"]["files"]] == [stored.split()[1]]
    assert files.model.calls == 0 and len(files.stored()) == 1 and charged(files.world) == 1


def test_another_process_holds_the_lock_exclusively_until_it_releases(tmp_path):
    store = FileStore(tmp_path)
    child = Child(tmp_path, "o", OPERATION)
    try:
        with pytest.raises(OperationLockTimeout):
            with store.operation_lock("o", OPERATION, timeout=0.3):
                pass
        assert child.go().startswith("stored ")
        assert child.finish() == 0
    finally:
        if child.process.poll() is None:
            child.kill()
    with store.operation_lock("o", OPERATION, timeout=5):
        [made] = store.operation_scan("o", OPERATION).records
    assert made.invocation == "call_other_process"


def test_a_process_killed_while_publishing_releases_the_lock_and_leaves_no_record(tmp_path):
    store = FileStore(tmp_path)
    child = Child(tmp_path, "o", OPERATION, mode="partial")
    assert child.go() == "partial"                          # Data written, no record yet.
    child.kill()
    started = time.monotonic()
    with store.operation_lock("o", OPERATION, timeout=5):  # The kernel released it with the process.
        scan = store.operation_scan("o", OPERATION)
    assert time.monotonic() - started < 2
    # Nothing was published: the scan is complete and empty (the data alone is not an output; retention reclaims it).
    assert scan.complete and scan.records == ()
    assert (store._folder("o") / ("H" * 22 + ".bin")).exists()


# --- threads, errors, timeouts and the guard ------------------------------------------------------------------------


def test_threads_of_one_process_exclude_each_other(tmp_path):
    store = FileStore(tmp_path)
    inside, overlaps, lock = [0], [], threading.Lock()

    def work():
        with store.operation_lock("o", OPERATION, timeout=10):
            with lock:
                inside[0] += 1
                overlaps.append(inside[0])
            time.sleep(0.02)
            with lock:
                inside[0] -= 1
    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert overlaps == [1] * 8


def test_the_lock_is_released_after_an_error_and_its_file_kept(tmp_path):
    store = FileStore(tmp_path)
    with pytest.raises(RuntimeError, match="storage failed"):
        with store.operation_lock("o", OPERATION):
            raise RuntimeError("storage failed")
    with store.operation_lock("o", OPERATION, timeout=0.2):
        with pytest.raises(RuntimeError, match="not reentrant"):
            with store.operation_lock("o", OPERATION):
                pass
    assert len(list((tmp_path / OPERATION_LOCKS).iterdir())) == 1     # The lock file stays, for the next holder.


def test_no_file_of_an_operation_is_stored_or_scanned_without_its_lock(tmp_path):
    store = FileStore(tmp_path)
    with pytest.raises(OperationLockRequired):
        store.put("o", b"%PDF-1", "a.pdf", "application/pdf", "generated", operation=OPERATION, invocation="c1")
    with pytest.raises(OperationLockRequired):
        store.operation_scan("o", OPERATION)
    other = "space:8b1e2d34-5c6f-4a7b-8c9d-0e1f2a3b4c5d"
    with store.operation_lock("o", other):              # Another operation's lock does not count.
        with pytest.raises(OperationLockRequired):
            store.put("o", b"%PDF-1", "a.pdf", "application/pdf", "generated", operation=OPERATION,
                      invocation="c1")
    assert store.list("o") == []
    store.put("o", b"%PDF-2", "b.pdf", "application/pdf", "uploaded")   # A chat file needs no operation lock.


def test_retention_leaves_the_operation_locks_alone(tmp_path):
    store = FileStore(tmp_path)
    store.put("o", b"%PDF-2", "b.pdf", "application/pdf", "uploaded")
    (tmp_path / OPERATION_LOCKS).mkdir(exist_ok=True)
    (tmp_path / OPERATION_LOCKS / "left-by-a-crash.lock").write_bytes(b"")
    from datetime import timedelta
    report = retention.clean(tmp_path, delete_after=timedelta(days=30), apply=True)
    assert report.skipped_entries == 0 and (tmp_path / OPERATION_LOCKS / "left-by-a-crash.lock").exists()


def test_a_recovery_that_cannot_get_the_lock_fails_closed_and_the_retry_recovers(files, api, monkeypatch):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    [made] = files.stored()
    monkeypatch.setattr(store_module, "OPERATION_LOCK_SECONDS", 0.5)
    holding, release = threading.Event(), threading.Event()

    def stuck_worker():
        with files.store.operation_lock(files.owner(), made.operation, timeout=5):
            holding.set()
            release.wait(60)
    thread = threading.Thread(target=stuck_worker)
    thread.start()
    try:
        assert holding.wait(10)
        calls = files.model.calls
        unknown = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
        assert unknown.status_code == 503 and unknown.json() == {"error": "operation_recovery_unavailable"}
        assert files.model.calls == calls and len(files.stored()) == 1      # Nothing made, nothing touched.
    finally:
        release.set()
        thread.join(30)
    recovered = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert recovered.status_code == 200 and files.model.calls == calls
    assert [f["id"] for f in recovered.json()["assistant_message"]["files"]] == [made.file_id]


def test_a_store_that_cannot_get_the_lock_stores_nothing(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    real_lock = files.store.operation_lock

    def taken(owner, operation, timeout=None):
        raise OperationLockTimeout("held elsewhere")
    monkeypatch.setattr(files.store, "operation_lock", taken)
    failed = send(api, space_id, conversation_id, "Plan", request_id=str(uuid.uuid4()), file_format="xlsx")
    assert failed.status_code == 502 and failed.json() == {"error": "operation_unavailable"}
    assert files.stored() == [] and charged(files.world) == 0
    monkeypatch.setattr(files.store, "operation_lock", real_lock)

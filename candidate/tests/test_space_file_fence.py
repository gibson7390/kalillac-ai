"""Phase 3E targeted recovery corrections: the operation fence, the complete recovery scan, and the idempotency
check of an active key.

Codex's re-review of 05f374f: (1) the recovery scan skipped records it could not read, so an incomplete scan was
taken as "no file" and the document was made again; (2) the ownership check and the store were separate
transactions, so a worker paused between them, whose lease was taken over, stored a second file for the same
operation; (3) an active key reused with other inputs was answered conversation_busy, not idempotency_conflict.

The same fixtures as test_space_files and test_space_file_recovery: the real Spaces router, Space generation,
quota, file service, file store and document worker, on a file-backed SQLite whose transactions take the write lock
up front (BEGIN IMMEDIATE, as PostgreSQL's row lock serializes them); only the model is replaced.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

pytest.importorskip("docx")
pytest.importorskip("typst")

from kalillac_db.models import SpaceFileOperation
from kalillac_files.store import FileStore, OperationUncertain
from kalillac_spaces import repository as repo
from spaces_test_support import headers, new_request_id
from test_space_file_recovery import api, files, operations  # noqa: F401
from test_space_files import _post, body, charged, lease_held, new_space, provider, send, world  # noqa: F401

OPERATION = "space:3f0c8a52-6a1e-4c55-9d8e-0d6c1f2b7a10"
OTHER = "space:8b1e2d34-5c6f-4a7b-8c9d-0e1f2a3b4c5d"


def tags(files):
    return sorted((r.operation, r.invocation) for r in files.stored())


def run(scenario):
    """One event loop throughout, as in the server."""
    return asyncio.run(scenario())


def client_for(files):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=files.application()), base_url="https://testserver")


def fail_first_attempt_after_storing(files, api, monkeypatch, file_format="pdf"):
    """A first attempt that stores its file, cannot record it and cannot save: the file exists, tagged, and the
    operation is left pending for a retry to recover. Returns the key and the model calls made so far."""
    space_id, conversation_id = new_space(api)
    real_finish = repo.finish_send
    monkeypatch.setattr(repo, "record_output", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("record down")))
    fails = [repo.Busy()]

    def finish(*a, **k):
        if fails:
            raise fails.pop()
        return real_finish(*a, **k)
    monkeypatch.setattr(repo, "finish_send", finish)
    key = new_request_id()
    first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format=file_format)
    assert first.status_code == 409 and len(files.stored()) == 1 and operations(files.world) == 1
    assert not lease_held(files.world, conversation_id)
    return space_id, conversation_id, key


def owner_folder(files):
    return pathlib.Path(files.store._folder(files.owner()))


# --- 1. A complete scan, or no generation ---------------------------------------------------------------------------


def test_codex_r1_a_transient_metadata_read_error_during_recovery_fails_closed_and_the_retry_recovers(
        files, api, monkeypatch):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    folder, [made] = str(owner_folder(files)), files.stored()
    before = sorted(p.name for p in owner_folder(files).iterdir())
    real_read, once = pathlib.Path.read_text, [1]

    def read_text(self, *a, **k):
        if once and str(self).startswith(folder) and str(self).endswith(".json"):
            once.pop()
            raise OSError("transient")
        return real_read(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    calls = files.model.calls
    unknown = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert unknown.status_code == 503 and unknown.json() == {"error": "operation_recovery_unavailable"}
    assert unknown.headers.get("retry-after") == "5"
    # Nothing generated, nothing touched on disk, the operation still pending, the lease released, nothing charged.
    assert files.model.calls == calls and sorted(p.name for p in owner_folder(files).iterdir()) == before
    assert operations(files.world, state="pending") == 1 and not lease_held(files.world, conversation_id)
    assert charged(files.world) == 0
    recovered = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert recovered.status_code == 200, recovered.text
    assert [f["id"] for f in recovered.json()["assistant_message"]["files"]] == [made.file_id]
    assert files.model.calls == calls and len(files.stored()) == 1 and charged(files.world) == 1


@pytest.mark.parametrize("content", [
    "{not json",                                                     # malformed: whose operation is unknown
    "[1, 2]",                                                        # not a record at all
    b"\xff\xfe\x00 bytes",                                           # not text
])
def test_a_malformed_record_blocks_recovery_and_is_left_for_an_operator(files, api, monkeypatch, content):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    bad = owner_folder(files) / ("B" * 22 + ".json")
    bad.write_bytes(content if isinstance(content, bytes) else content.encode())
    calls = files.model.calls
    blocked = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert blocked.status_code == 503 and blocked.json() == {"error": "operation_recovery_blocked"}
    assert "retry-after" not in blocked.headers
    assert files.model.calls == calls and len(files.stored()) == 1 and bad.exists()   # Nothing made or removed.
    assert operations(files.world, state="pending") == 1 and charged(files.world) == 0
    bad.unlink()                                                     # The operator's repair.
    recovered = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert recovered.status_code == 200 and files.model.calls == calls and len(files.stored()) == 1


def test_an_incompatible_record_of_this_operation_blocks_recovery(files, api, monkeypatch):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    [made] = files.stored()
    meta = owner_folder(files) / f"{made.file_id}.json"
    record = json.loads(meta.read_text(encoding="utf-8"))
    meta.write_text(json.dumps({**record, "written_by": "a later release"}), encoding="utf-8")
    calls = files.model.calls
    blocked = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert blocked.status_code == 503 and blocked.json() == {"error": "operation_recovery_blocked"}
    assert files.model.calls == calls and json.loads(meta.read_text(encoding="utf-8"))["written_by"]
    assert (owner_folder(files) / f"{made.file_id}.bin").exists()


def test_an_incompatible_record_of_another_operation_does_not_block_recovery(files, api, monkeypatch):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    other = owner_folder(files) / ("C" * 22 + ".json")
    other.write_text(json.dumps({"operation": OTHER, "unknown": 1}), encoding="utf-8")
    calls = files.model.calls
    recovered = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert recovered.status_code == 200 and files.model.calls == calls and other.exists()


def test_an_expired_file_of_this_operation_blocks_recovery_rather_than_making_it_again(files, api, monkeypatch):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    [made] = files.stored()
    meta = owner_folder(files) / f"{made.file_id}.json"
    record = json.loads(meta.read_text(encoding="utf-8"))
    meta.write_text(json.dumps({**record, "expires_at": "2000-01-01T00:00:00+00:00"}), encoding="utf-8")
    calls = files.model.calls
    blocked = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert blocked.status_code == 503 and blocked.json() == {"error": "operation_recovery_blocked"}
    assert files.model.calls == calls and meta.exists()


@pytest.fixture
def locked_store(tmp_path):
    """A store whose operation locks for OPERATION and OTHER this test's thread holds (as a worker would)."""
    store = FileStore(tmp_path)
    with store.operation_lock("o", OPERATION), store.operation_lock("o", OTHER):
        yield store


def test_the_store_scan_reports_what_it_could_not_read(locked_store, monkeypatch):
    store = locked_store
    assert store.operation_scan("o", OPERATION).complete                     # No folder yet: nothing exists.
    mine = store.put("o", b"%PDF-1", "a.pdf", "application/pdf", "generated", operation=OPERATION, invocation="c1")
    store.put("o", b"%PDF-2", "b.pdf", "application/pdf", "uploaded")
    store.put("o", b"%PDF-3", "c.pdf", "application/pdf", "generated", operation=OTHER, invocation="c1")
    folder = store._folder("o")
    (folder / ("D" * 22 + ".json.0123456789ab.tmp")).write_text("{partial", encoding="utf-8")   # A temporary.
    (folder / ("E" * 22 + ".bin")).write_bytes(b"orphan")                                       # Data, no record.
    scan = store.operation_scan("o", OPERATION)
    assert scan.complete and [r.file_id for r in scan.records] == [mine.file_id]

    real_read = pathlib.Path.read_text

    def failing(self, *a, **k):
        if self.name == f"{mine.file_id}.json":
            raise PermissionError("denied")
        return real_read(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", failing)
    scan = store.operation_scan("o", OPERATION)
    assert not scan.complete and scan.transient and scan.records == ()       # Never "no file".
    with pytest.raises(OperationUncertain) as raised:
        store.operation_files("o", OPERATION)
    assert raised.value.transient
    monkeypatch.setattr(pathlib.Path, "read_text", real_read)

    (folder / ("F" * 22 + ".json")).write_text("{oops", encoding="utf-8")
    scan = store.operation_scan("o", OPERATION)
    assert not scan.complete and not scan.transient
    assert [r.file_id for r in scan.records] == [mine.file_id]              # What it could read, still reported.


def test_put_reuses_an_invocations_file_and_stores_nothing_when_that_cannot_be_established(locked_store):
    store = locked_store
    first = store.put("o", b"%PDF-1", "a.pdf", "application/pdf", "generated", operation=OPERATION, invocation="c1")
    again = store.put("o", b"%PDF-1 again", "a.pdf", "application/pdf", "generated", operation=OPERATION,
                      invocation="c1")
    assert again == first and len(list(store._folder("o").glob("*.bin"))) == 1
    second = store.put("o", b"%PDF-2", "b.pdf", "application/pdf", "generated", operation=OPERATION, invocation="c2")
    assert second.file_id != first.file_id
    (store._folder("o") / ("G" * 22 + ".json")).write_text("{oops", encoding="utf-8")
    with pytest.raises(OperationUncertain):
        store.put("o", b"%PDF-3", "c.pdf", "application/pdf", "generated", operation=OPERATION, invocation="c3")
    assert len(list(store._folder("o").glob("*.bin"))) == 2
    # A chat file (no operation) is not affected by another record's damage.
    store.put("o", b"%PDF-4", "d.pdf", "application/pdf", "uploaded")


# --- 2. The operation fence -----------------------------------------------------------------------------------------


def test_codex_r2_a_worker_paused_before_storing_is_rejected_after_a_takeover(files, api, monkeypatch):
    """Codex's scenario: the old worker has rendered and reached its store, then pauses; the clock passes the lease
    (901 s); the real begin_send takes the operation over and the new attempt stores; the old worker resumes."""
    space_id, conversation_id = new_space(api)
    paused, resume, first = threading.Event(), threading.Event(), [True]
    real_assist = files.service.assist

    async def assist(*args, fence=None, **kwargs):
        def paused_fence(action):
            if first:
                first.pop()
                paused.set()                       # Rendered; about to store.
                assert resume.wait(60)
            return fence(action)
        return await real_assist(*args, fence=paused_fence, **kwargs)
    monkeypatch.setattr(files.service, "assist", assist)
    data = body("Plan", file_format="docx")

    async def scenario():
        async with client_for(files) as http:
            old = asyncio.create_task(_post(space_id, conversation_id, data)(http))
            assert await asyncio.to_thread(paused.wait, 60)
            files.world.advance(901)               # Past the 900-second lease.
            new = await _post(space_id, conversation_id, data)(http)
            resume.set()
            return new, await old
    new, old = run(scenario)
    assert new.status_code == 200, new.text
    assert old.status_code == 502 and old.json() == {"error": "operation_unavailable"}   # Its store refused.
    [(operation, invocation)] = tags(files)        # One file for the operation: the new attempt's.
    [made] = new.json()["assistant_message"]["files"]
    assert operation.startswith("space:") and [r.file_id for r in files.stored()] == [made["id"]]
    assert charged(files.world) == 1 and operations(files.world) == 0
    calls = files.model.calls
    replay = send(api, space_id, conversation_id, "Plan", request_id=data["client_request_id"], file_format="docx")
    assert replay.status_code == 200 and files.model.calls == calls and len(files.stored()) == 1


def test_a_takeover_waits_for_a_store_in_progress_and_recovers_its_file_without_generating(files, api, monkeypatch):
    """The old worker pauses inside its fence (ownership proven, conversation locked, file not yet written). The
    clock passes the lease and a new attempt arrives: it waits for the lock, then finds the old worker's file."""
    space_id, conversation_id = new_space(api)
    paused, resume, first = threading.Event(), threading.Event(), [True]
    real_fence = repo.fence_operation

    def fence_operation(*args, **kwargs):
        real_fence(*args, **kwargs)
        if first:
            first.pop()
            paused.set()
            assert resume.wait(60)
    monkeypatch.setattr(repo, "fence_operation", fence_operation)
    data = body("Plan", file_format="xlsx")

    async def scenario():
        async with client_for(files) as http:
            old = asyncio.create_task(_post(space_id, conversation_id, data)(http))
            assert await asyncio.to_thread(paused.wait, 60)
            files.world.advance(901)
            new = asyncio.create_task(_post(space_id, conversation_id, data)(http))
            await asyncio.sleep(1.0)
            waited = not new.done()                # The takeover cannot pass the fence.
            resume.set()
            return waited, await new, await old
    waited, new, old = run(scenario)
    assert waited and new.status_code == 200, new.text
    # It lost the save: its lease was taken over, or its own request deadline passed with the clock.
    assert old.json() in ({"error": "conversation_busy"}, {"error": "service_unavailable"}), old.text
    [made] = files.stored()
    assert [f["id"] for f in new.json()["assistant_message"]["files"]] == [made.file_id]
    assert made.invocation == "c1" and files.model.calls == 2      # The old worker's two calls only.
    assert charged(files.world) == 1 and operations(files.world) == 0


def test_a_commit_that_fails_after_the_file_is_written_leaves_it_recoverable(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    real_fence, first = repo.fence_operation, [True]

    def boom(_session):
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    def fence_operation(session, *args, **kwargs):
        real_fence(session, *args, **kwargs)
        if first:
            first.pop()
            event.listen(session, "before_commit", boom, once=True)
    monkeypatch.setattr(repo, "fence_operation", fence_operation)
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert failed.status_code == 502 and failed.json() == {"error": "operation_unavailable"}
    [made] = files.stored()                        # Written before the commit; tagged with the operation.
    assert made.operation.startswith("space:") and charged(files.world) == 0
    calls = files.model.calls
    recovered = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert recovered.status_code == 200, recovered.text
    assert [f["id"] for f in recovered.json()["assistant_message"]["files"]] == [made.file_id]
    assert files.model.calls == calls and len(files.stored()) == 1 and charged(files.world) == 1


def test_a_database_outage_inside_the_fence_stores_nothing(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    real_fence, failures = repo.fence_operation, [OperationalError("SELECT", {}, Exception("down"))]

    def fence_operation(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_fence(*args, **kwargs)
    monkeypatch.setattr(repo, "fence_operation", fence_operation)
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert failed.status_code == 502 and failed.json() == {"error": "operation_unavailable"}
    assert files.stored() == [] and charged(files.world) == 0 and not lease_held(files.world, conversation_id)
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert retried.status_code == 200 and len(files.stored()) == 1


def test_a_database_outage_at_the_recovery_scan_generates_nothing(files, api, monkeypatch):
    space_id, conversation_id, key = fail_first_attempt_after_storing(files, api, monkeypatch)
    real_fence, failures = repo.fence_operation, [OperationalError("SELECT", {}, Exception("down"))]

    def fence_operation(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_fence(*args, **kwargs)
    monkeypatch.setattr(repo, "fence_operation", fence_operation)
    calls = files.model.calls
    unknown = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert unknown.status_code == 503 and unknown.json() == {"error": "operation_recovery_unavailable"}
    assert files.model.calls == calls and len(files.stored()) == 1
    recovered = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert recovered.status_code == 200 and files.model.calls == calls and len(files.stored()) == 1


def test_different_conversations_make_their_documents_at_the_same_time(files, api):
    space_id, first_conversation = new_space(api)
    second = api.post(f"/api/spaces/{space_id}/conversations", json={}, headers=headers("a"))
    second_conversation = second.json()["conversation"]["id"]
    files.model.hold = threading.Event()

    async def scenario():
        async with client_for(files) as http:
            one = asyncio.create_task(_post(space_id, first_conversation, body("Plan", file_format="docx"))(http))
            two = asyncio.create_task(_post(space_id, second_conversation, body("Budget", file_format="xlsx"))(http))
            for _ in range(100):                   # Both in generation at once.
                if files.model.calls >= 2:
                    break
                await asyncio.sleep(0.05)
            both = files.model.calls >= 2
            files.model.hold.set()
            return both, await one, await two
    both, one, two = run(scenario)
    assert both and one.status_code == two.status_code == 200, (one.text, two.text)
    stored = files.stored()
    assert len(stored) == 2 and len({r.operation for r in stored}) == 2 and charged(files.world) == 2


# --- 3. An active key reused with other inputs ----------------------------------------------------------------------


def test_codex_r3_an_active_key_reused_with_other_inputs_is_an_idempotency_conflict(files, api):
    space_id, conversation_id = new_space(api)
    files.model.hold = threading.Event()
    data = body("Plan", file_format="docx")

    async def scenario():
        async with client_for(files) as http:
            first = asyncio.create_task(_post(space_id, conversation_id, data)(http))
            assert await asyncio.to_thread(files.model.entered.wait, 30)
            other_format = await _post(space_id, conversation_id, {**data, "file_format": "xlsx"})(http)
            other_words = await _post(space_id, conversation_id, {**data, "message": "Budget"})(http)
            plain = await _post(space_id, conversation_id, {k: v for k, v in data.items() if k != "file_format"})(http)
            same = await _post(space_id, conversation_id, data)(http)
            other_key = await _post(space_id, conversation_id, body("Budget", file_format="xlsx"))(http)
            files.model.hold.set()
            return other_format, other_words, plain, same, other_key, await first
    other_format, other_words, plain, same, other_key, first = run(scenario)
    for conflict in (other_format, other_words, plain):
        assert conflict.status_code == 409 and conflict.json() == {"error": "idempotency_conflict"}
    for busy in (same, other_key):                 # The same request again, or another request: wait.
        assert busy.status_code == 409 and busy.json() == {"error": "conversation_busy"}
    assert first.status_code == 200 and len(files.stored()) == 1 and charged(files.world) == 1
    replay = send(api, space_id, conversation_id, "Plan", request_id=data["client_request_id"], file_format="docx")
    assert replay.status_code == 200 and replay.json()["assistant_message"] == first.json()["assistant_message"]

"""Phase 3E corrections: recovery, idempotency, Space instructions and cleanup for files in Space conversations.

The same fixtures as test_space_files (the real Spaces router and Space generation, the real quota, file service,
file store and document worker; only the model replaced). Each test injects one failure and checks that no
document is ever made twice for one idempotency key, that a key reused with different inputs is refused, that
spending stays accounted for, and that the save is the only success.

Codex review of 6d4f666: (1) a final model failure after a file was stored returned 502 and its retry made a
second document; (2) a recording failure that was ignored, then a failed save, let the retry generate again;
(3) a reused key with a different format, attachments or reasoning mode replayed the first result; (4) Space
instructions fell out of the file assistant's eight-turn window; (5) a detached worker's lease release ran
blocking database work on the event loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy.exc import OperationalError

pytest.importorskip("docx")
pytest.importorskip("typst")

import app_fastapi_candidate as app
from kalillac_db.models import Conversation, SpaceFileOperation, SpaceMessageFile
from kalillac_spaces import repository as repo
from spaces_test_support import headers, new_request_id
from test_space_files import (FileModel, Files, _post, body, charged, lease_held, new_space, send,  # noqa: F401
                              provider, world)


class Recorder(FileModel):
    """The file model, also keeping every input it was given, and able to fail one chosen call."""

    def __init__(self):
        super().__init__()
        self.inputs = []
        self.fail_final = False

    def __call__(self, items):
        self.inputs.append(json.loads(json.dumps(items)))
        last = items[-1]
        if self.fail_final and isinstance(last, dict) and last.get("type") == "function_call_output":
            self.fail_final = False
            self.calls += 1
            raise RuntimeError("synthetic final model failure")
        return super().__call__(items)


@pytest.fixture
def files(world, tmp_path, monkeypatch):
    f = Files(world, tmp_path, monkeypatch)
    f.model = Recorder()
    f.service.call_model = f.model
    return f


@pytest.fixture
def api(files):
    from spaces_test_support import client
    with client(files.application()) as c:
        yield c


def operations(world, **filters):
    return world.count(SpaceFileOperation, **filters)


# --- Codex's reproductions ------------------------------------------------------------------------------------------


def test_codex_1_a_final_model_failure_delivers_the_stored_file_and_its_retry_makes_no_second(files, api):
    space_id, conversation_id = new_space(api)
    files.model.fail_final = True
    key = new_request_id()
    first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    # The file exists, so it is delivered (a fixed reply says the explanation could not be completed); a 502 that
    # hid it is what invited the second document.
    assert first.status_code == 200, first.text
    [made] = first.json()["assistant_message"]["files"]
    assert first.json()["assistant_message"]["content"].startswith("Here is the file Kalillac made")
    calls = files.model.calls
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert retried.status_code == 200 and retried.json()["assistant_message"]["files"] == [made]
    assert [f.file_id for f in files.stored()] == [made["id"]] and files.model.calls == calls
    assert charged(files.world) == 1


def test_codex_2_recording_and_saving_fail_and_the_retry_recovers_the_file_without_generating(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    monkeypatch.setattr(repo, "record_output", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("record down")))
    real_finish, failures = repo.finish_send, [repo.Busy()]

    def finish(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_finish(*args, **kwargs)
    monkeypatch.setattr(repo, "finish_send", finish)
    key = new_request_id()
    first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert first.status_code == 409 and charged(files.world) == 0          # Not saved, not charged.
    assert operations(files.world, state="pending") == 1 and len(files.stored()) == 1
    calls = files.model.calls
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert retried.status_code == 200, retried.text
    [made] = retried.json()["assistant_message"]["files"]
    assert [f.file_id for f in files.stored()] == [made["id"]]            # The same document, found by its tag,
    assert files.model.calls == calls and charged(files.world) == 1       # with no model call, charged once.
    assert retried.json()["assistant_message"]["content"] == "Here is the file Kalillac made for this request."
    assert operations(files.world) == 0


# --- failures injected through the operation's life -------------------------------------------------------------------


def test_a_failure_before_any_file_is_made_marks_the_operation_failed_and_the_retry_makes_one(files, api):
    space_id, conversation_id = new_space(api)
    files.worker.failures = ["worker_failed"]
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="xlsx")
    assert failed.status_code == 502 and failed.json() == {"error": "file_generation_failed"}
    assert operations(files.world, state="failed") == 1 and files.stored() == [] and charged(files.world) == 0
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="xlsx")
    assert retried.status_code == 200 and len(files.stored()) == 1 and charged(files.world) == 1


def test_a_failure_while_the_file_is_being_stored_stores_nothing_and_the_retry_makes_one(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    real_put, failures = files.store.put, [OSError("disk")]

    def put(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_put(*args, **kwargs)
    monkeypatch.setattr(files.store, "put", put)
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pptx")
    assert failed.status_code == 502 and files.stored() == [] and charged(files.world) == 0
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pptx")
    assert retried.status_code == 200 and len(files.stored()) == 1


def test_files_are_tagged_with_their_operation_and_invocation_the_moment_they_are_stored(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    seen = []
    real_put = files.store.put

    def put(*args, **kwargs):
        record = real_put(*args, **kwargs)
        # Immediately after storage, before anything else happens: already findable by the operation.
        seen.append((record.operation, record.invocation, [r.file_id for r in files.store.operation_files(
            files.owner(), record.operation)]))
        return record
    monkeypatch.setattr(files.store, "put", put)
    send(api, space_id, conversation_id, "Plan", file_format="docx")
    [(operation, invocation, found)] = seen
    assert operation.startswith("space:") and invocation == "c1" and len(found) == 1
    # The tags are recovery evidence only: never shown to a client.
    assert set(files.stored()[0].public()) == {"id", "filename", "media_type", "size", "origin", "created_at",
                                               "expires_at", "parent_id"}


def test_a_crash_after_storage_is_recovered_by_the_operation_tag_once_the_lease_has_expired(files, api):
    space_id, conversation_id = new_space(api)
    key = uuid.uuid4()
    fingerprint = repo.request_fingerprint("Plan", "docx", None, None)
    with files.world.factory() as session, session.begin():
        # As a process that died after storing its file would leave it: the operation pending, the lease held.
        prepared = repo.begin_send(session, files.world.users["a"], uuid.UUID(space_id), uuid.UUID(conversation_id),
                                   key, "Plan", files.world.clock(), 60, fingerprint=fingerprint, file_send=True)
    tag = prepared.operation.tag
    from kalillac_files.worker import run_generate
    import local_staging_sim as sim
    made = run_generate(sim._sample_spec("docx", "Plan"), "docx")
    with files.store.operation_lock(files.owner(), tag):
        record = files.store.put(files.owner(), made.data, made.filename, made.media_type, "generated",
                                 operation=tag, invocation="call_crashed")
    # While the dead process's lease is live, nothing may run for this conversation.
    live = send(api, space_id, conversation_id, "Plan", request_id=str(key), file_format="docx")
    assert live.status_code == 409 and live.json() == {"error": "conversation_busy"}
    files.world.advance(61)                                             # The lease expires.
    recovered = send(api, space_id, conversation_id, "Plan", request_id=str(key), file_format="docx")
    assert recovered.status_code == 200, recovered.text
    assert [f["id"] for f in recovered.json()["assistant_message"]["files"]] == [record.file_id]
    assert files.model.calls == 0 and len(files.stored()) == 1 and charged(files.world) == 1


def test_a_database_outage_at_the_store_check_stores_nothing_and_fails_closed(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    real_fence, failures = repo.fence_operation, [OperationalError("SELECT", {}, Exception("down"))]

    def fence(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_fence(*args, **kwargs)
    monkeypatch.setattr(repo, "fence_operation", fence)
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert failed.status_code == 502 and failed.json() == {"error": "operation_unavailable"}
    assert files.stored() == [] and charged(files.world) == 0 and not lease_held(files.world, conversation_id)
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert retried.status_code == 200 and len(files.stored()) == 1


def test_a_database_outage_before_the_lease_runs_nothing(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)

    def down(*args, **kwargs):
        raise OperationalError("SELECT", {}, Exception("down"))
    monkeypatch.setattr(repo, "begin_send", down)
    response = send(api, space_id, conversation_id, "Plan", file_format="docx")
    assert response.status_code == 503 and response.json() == {"error": "database_unavailable"}
    assert files.model.calls == 0 and files.stored() == []


def test_a_database_outage_at_the_save_keeps_the_output_and_the_retry_after_recovery_saves_it_once(files, api,
                                                                                                  monkeypatch):
    space_id, conversation_id = new_space(api)
    real_finish, failures = repo.finish_send, [OperationalError("COMMIT", {}, Exception("down"))]

    def finish(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_finish(*args, **kwargs)
    monkeypatch.setattr(repo, "finish_send", finish)
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="xlsx")
    assert failed.status_code == 503 and operations(files.world, state="recorded") == 1
    calls = files.model.calls
    saved = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="xlsx")
    again = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="xlsx")
    assert saved.status_code == again.status_code == 200
    assert again.json()["assistant_message"] == saved.json()["assistant_message"]
    assert len(files.stored()) == 1 and files.model.calls == calls and charged(files.world) == 1


# --- one fingerprint for every stage -----------------------------------------------------------------------------


def test_a_completed_key_replays_only_with_identical_inputs(files, api):
    space_id, conversation_id = new_space(api)
    note = files.store.put(files.owner(), b"notes\n", "notes.txt", "text/plain; charset=utf-8", "uploaded")
    key = new_request_id()
    first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx", file_ids=[note.file_id])
    assert first.status_code == 200
    for different in ({"file_format": "xlsx", "file_ids": [note.file_id]},        # another format
                      {"file_format": "docx"},                                      # without the attachment
                      {"file_format": None, "file_ids": [note.file_id]}):           # no format
        response = send(api, space_id, conversation_id, "Plan", request_id=key, **different)
        assert response.status_code == 409 and response.json() == {"error": "idempotency_conflict"}, different
    mode = api.post(f"/api/spaces/{space_id}/conversations/{conversation_id}/messages",
                    json={**body("Plan", request_id=key, file_format="docx", file_ids=[note.file_id]),
                          "reasoning_mode": "deep"}, headers=headers("a"))
    assert mode.status_code == 409 and mode.json() == {"error": "idempotency_conflict"}     # another reasoning mode
    # Repeats in the attachment list are one attachment (the normalization is the same at every stage).
    same = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx",
                file_ids=[note.file_id, note.file_id])
    assert same.status_code == 200 and same.json() == first.json()
    assert len(files.stored()) == 2                                       # The note and one document.


def test_a_pending_key_is_compared_on_the_same_fingerprint(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    real_finish, failures = repo.finish_send, [repo.Busy()]

    def finish(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_finish(*args, **kwargs)
    monkeypatch.setattr(repo, "finish_send", finish)
    key = new_request_id()
    assert send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx").status_code == 409
    assert operations(files.world, state="recorded") == 1
    other = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert other.status_code == 409 and other.json() == {"error": "idempotency_conflict"}
    plain = send(api, space_id, conversation_id, "Plan", request_id=key)    # The same words, no format.
    assert plain.status_code == 409 and plain.json() == {"error": "idempotency_conflict"}
    saved = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert saved.status_code == 200 and len(files.stored()) == 1


def test_an_ordinary_space_message_is_compared_on_its_reasoning_mode_too(files, api, provider):
    space_id, conversation_id = new_space(api)
    key = new_request_id()
    assert send(api, space_id, conversation_id, "What is a ledger?", request_id=key).status_code == 200
    different = api.post(f"/api/spaces/{space_id}/conversations/{conversation_id}/messages",
                         json={**body("What is a ledger?", request_id=key), "reasoning_mode": "quick"},
                         headers=headers("a"))
    assert different.status_code == 409 and different.json() == {"error": "idempotency_conflict"}
    assert send(api, space_id, conversation_id, "What is a ledger?", request_id=key).status_code == 200


def test_the_fingerprint_is_deterministic_and_covers_every_input():
    base = repo.request_fingerprint("Plan", "docx", ["a", "b"], None)
    assert base == repo.request_fingerprint("Plan", "docx", ["a", "b", "a"], None)       # repeats removed
    assert base != repo.request_fingerprint("Plan", "docx", ["b", "a"], None)            # order kept
    assert base != repo.request_fingerprint("Plan ", "docx", ["a", "b"], None)          # words exactly
    assert base != repo.request_fingerprint("Plan", "pdf", ["a", "b"], None)
    assert base != repo.request_fingerprint("Plan", "docx", ["a", "b"], "deep")
    assert repo.request_fingerprint("Plan", None, None, None) == repo.request_fingerprint("Plan", None, [], None)
    assert repo.plain_fingerprint("Plan") == repo.request_fingerprint("Plan", None, None, None)


# --- Space instructions survive long conversations -------------------------------------------------------------------


def _space_with_instructions(api, text):
    response = api.post("/api/spaces", json={"name": "Reports", "instructions": text}, headers=headers("a"))
    space_id = response.json()["space"]["id"]
    conversation = api.post(f"/api/spaces/{space_id}/conversations", json={}, headers=headers("a"))
    return space_id, conversation.json()["conversation"]["id"]


def test_space_instructions_reach_every_file_request_however_long_the_conversation(files, api):
    space_id, conversation_id = _space_with_instructions(api, "Write every document in British English.")
    for turn in range(7):                                        # More than four exchanges: eight-turn window.
        response = send(api, space_id, conversation_id, f"Report {turn}", file_format="md")
        assert response.status_code == 200, response.text
    first_items = [inputs[0] for inputs in files.model.inputs if isinstance(inputs[-1], dict)
                   and inputs[-1].get("role") == "user"]
    assert len(first_items) == 7
    for item in first_items:                                     # Always first, always the customer's authority.
        assert item["role"] == "user" and "Write every document in British English." in item["content"]
    assert all(item.get("role") != "system" for inputs in files.model.inputs for item in inputs
               if isinstance(item, dict))
    # The history window itself is unchanged: at most eight earlier turns besides the instructions.
    last = [inputs for inputs in files.model.inputs if inputs[-1].get("role") == "user"][-1]
    assert len(last) <= 1 + 8 + 1


def test_space_instructions_reach_every_ordinary_reply_however_long_the_conversation(files, api, provider):
    space_id, conversation_id = _space_with_instructions(api, "Answer in exactly one sentence.")
    for turn in range(7):
        assert send(api, space_id, conversation_id, f"Tell me about item {turn}.").status_code == 200
    for payload in provider.payloads[-3:]:
        assert "Answer in exactly one sentence." in json.dumps(payload)


# --- cleanup off the event loop, and a detached worker's lease ------------------------------------------------------


def test_a_slow_lease_release_after_a_detached_worker_does_not_block_other_requests(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    files.model.hold = threading.Event()
    releasing, real_release = threading.Event(), repo.release_lease

    def slow_release(*args, **kwargs):
        releasing.set()
        time.sleep(3)                                    # A slow database.
        return real_release(*args, **kwargs)
    monkeypatch.setattr(repo, "release_lease", slow_release)
    application = files.application()
    data = body("Plan", file_format="pdf")

    async def scenario():
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as http:
            task = asyncio.create_task(_post(space_id, conversation_id, data)(http))
            assert await asyncio.to_thread(files.model.entered.wait, 30)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            files.model.hold.set()                       # The worker ends; its release starts and is slow.
            assert await asyncio.to_thread(releasing.wait, 60)
            started = time.monotonic()
            other = await http.get("/api/spaces", headers=headers("a"))
            elapsed = time.monotonic() - started
            deadline = time.monotonic() + 30
            while lease_held(files.world, conversation_id) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            return other, elapsed, lease_held(files.world, conversation_id)
    other, elapsed, still_held = asyncio.run(scenario())
    assert other.status_code == 200 and elapsed < 1.5, elapsed           # Answered while the release slept.
    assert not still_held                                                # And the release still completed.


def test_a_failed_lease_release_is_logged_not_lost(files, api, monkeypatch, capsys):
    space_id, conversation_id = new_space(api)
    files.model.hold = threading.Event()

    def failing_release(*args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("down"))
    monkeypatch.setattr(repo, "release_lease", failing_release)
    application = files.application()

    async def scenario():
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as http:
            task = asyncio.create_task(_post(space_id, conversation_id, body("Plan", file_format="md"))(http))
            assert await asyncio.to_thread(files.model.entered.wait, 30)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            files.model.hold.set()
            deadline = time.monotonic() + 30
            while "FILE_CLEANUP_FAILED" not in capsys.readouterr().out and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            return time.monotonic() < deadline
    assert asyncio.run(scenario())                       # Logged; the lease expires on its own.
    assert lease_held(files.world, conversation_id)


# --- provider spending stays accounted for ----------------------------------------------------------------------


def test_dispatched_provider_calls_stay_charged_when_the_reply_fails_and_a_retry_adds_none(files, api, tmp_path,
                                                                                         monkeypatch):
    import finance_test_support as f
    from kalillac_routing import provider_controls, provider_usage
    from test_finance_ledger import make
    from kalillac_db.models import FinanceReservation, User
    (tmp_path / "ledger").mkdir()
    ledger = make(tmp_path / "ledger")
    # A signed-in request's reservation names its account (finance_reservations.account_id references
    # kalillac.users, enforced here as in PostgreSQL): the ledger's database holds the same accounts as the
    # Space world, as one deployment database does.
    with ledger.factory() as session, session.begin():
        for key, user in files.world.users.items():
            session.add(User(id=user, email=f"ledger-{key}@example.test", password_hash="synthetic-hash"))
    monkeypatch.setattr(provider_controls, "SERVICE", ledger.service)
    files.service.request_scope = app._file_request_scope             # The application's own provider controls.
    model = files.model
    state = {"fail_after_dispatch": True}

    def through_the_seam(items):
        def terminal(*_args, **_kwargs):
            provider_usage.dispatched()                               # The provider has the request.
            last = items[-1]
            if state["fail_after_dispatch"] and isinstance(last, dict) \
                    and last.get("type") == "function_call_output":
                state["fail_after_dispatch"] = False
                raise f.ProviderFailure()
            return model(items)
        return provider_controls.protect(provider_usage.observe_model(terminal), "openai")(dict(f.PAYLOAD))
    files.service.call_model = through_the_seam
    space_id, conversation_id = new_space(api)
    key = new_request_id()
    first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert first.status_code == 200 and len(first.json()["assistant_message"]["files"]) == 1   # Delivered.
    reserved = f.reservations(ledger.factory)
    # Both dispatched calls are accounted for: settled and charged (the failed one at its full reservation, its
    # cost being unknown), never released because the reply around them failed.
    assert len(reserved) == 2 and all(r["state"] == "settled" and r["charged"] > 0 for r in reserved), reserved
    with ledger.factory() as session:                                # Each charged to the signed-in account.
        assert [r.account_id for r in session.query(FinanceReservation)] == [files.world.users["a"]] * 2
    settled_before = f.buckets(ledger.factory)
    assert all(values[1] > 0 for values in settled_before.values())
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert retried.status_code == 200
    assert f.reservations(ledger.factory) == reserved and f.buckets(ledger.factory) == settled_before
    ledger.engine.dispose()

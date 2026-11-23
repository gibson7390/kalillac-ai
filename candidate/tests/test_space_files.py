"""Files in Space conversations (Phase 3E), through the real Spaces router and the real Space generation
(app._space_generate): the real account quota, the real file service, file store and document worker, with only the
model replaced (it asks for the preview simulator's benchmark specifications) and the ordinary chat's provider
mocked at its lowest layer (test_spaces_chat). SQLite, a temporary file store; nothing else is touched.

Covered: Word, Excel, PowerPoint and PDF made in a Space and saved with the reply; a typed request; attachments;
the files after the conversation is opened again; conversation deletion (references go, files stay); another
account's file and a Free account; one charge per send and none on failure; the recorded output reused on retry
(no second document); concurrent sends; an interrupted request whose worker finishes; a failed generation and its
safe retry.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest

pytest.importorskip("docx")
pytest.importorskip("typst")

import app_fastapi_candidate as app
from kalillac_db.models import AccountUsageDaily, Conversation, SpaceMessageFile, SpaceFileOperation
from kalillac_files import worker as real_worker
from kalillac_files.intent import valid_menu_format, wants_file, with_menu_format
from kalillac_files.router import FileAccount, FileService
from kalillac_files.store import FileStore
from kalillac_files.worker import WorkerError
from spaces_test_support import COOKIE, build_app, client, headers, new_request_id, token_for
from test_spaces_chat import provider, world  # noqa: F401  (fixtures: the ordinary chat's provider, the world)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import local_staging_sim as sim  # noqa: E402

MAGIC = {"docx": b"PK", "xlsx": b"PK", "pptx": b"PK", "pdf": b"%PDF"}


class FileModel:
    """The file assistant's model, replaced: asks for the simulator's benchmark specification in the format the
    message names (as GPT-6 Luna would from the same words), then answers. Can be held open."""

    def __init__(self):
        self.calls = 0
        self.texts = []
        self.hold = None
        self.entered = threading.Event()

    def __call__(self, items):
        self.calls += 1
        self.entered.set()
        if self.hold is not None:
            assert self.hold.wait(60), "the test never released the held model call"
        last = items[-1]
        if isinstance(last, dict) and last.get("type") == "function_call_output":
            result = json.loads(last["output"])
            text = f"Done: {result.get('status')} {result.get('filename', '')}".strip()
            return {"output": [{"type": "message", "role": "assistant",
                                "content": [{"type": "output_text", "text": text}]}]}
        user = [i for i in items if isinstance(i, dict) and i.get("role") == "user"][-1]
        content = user["content"]
        text = content if isinstance(content, str) else " ".join(p.get("text", "") for p in content)
        self.texts.append(text)
        if text.startswith("Summarize"):
            return {"output": [{"type": "message", "role": "assistant",
                                "content": [{"type": "output_text", "text": "A short summary."}]}]}
        fmt = sim._format(text)
        return {"output": [{"type": "function_call", "call_id": f"c{self.calls}", "name": "create_file",
                            "arguments": json.dumps({"format": fmt, "spec": sim._sample_spec(fmt, text)})}]}


class Worker:
    """The real document worker, with failures that can be queued (a timeout under load, say)."""

    def __init__(self):
        self.failures = []
        self.run_outline, self.run_edit = real_worker.run_outline, real_worker.run_edit

    def run_generate(self, spec, file_format):
        if self.failures:
            raise WorkerError(self.failures.pop(0))
        return real_worker.run_generate(spec, file_format)


class Files:
    def __init__(self, world, tmp_path, monkeypatch):
        self.world = world
        self.store = FileStore(tmp_path / "files")
        self.model = FileModel()
        self.worker = Worker()
        accounts = {token_for("a"): FileAccount(str(world.users["a"]), True),
                    token_for("b"): FileAccount(str(world.users["b"]), False)}

        async def authenticate(request):
            return accounts.get(request.cookies.get(COOKIE, ""))

        self.service = FileService(store=self.store, authenticate=authenticate, call_model=self.model,
                                   required_tier="paid", worker_module=self.worker)
        monkeypatch.setattr(app, "_space_file_service", (self.service, with_menu_format))
        monkeypatch.setattr(app, "_file_request_intent", wants_file)
        self.sends = app._SpaceFileSends(self.service, wants_file, valid_menu_format)

    def application(self):
        return build_app(self.world, generate=app._space_generate, lease_seconds=35, file_sends=self.sends)

    def owner(self, key="a"):
        return str(self.world.users[key])

    def stored(self, key="a"):
        return self.store.list(self.owner(key))


@pytest.fixture
def files(world, tmp_path, monkeypatch):
    return Files(world, tmp_path, monkeypatch)


@pytest.fixture
def api(files):
    with client(files.application()) as c:
        yield c


def new_space(api, key="a"):
    response = api.post("/api/spaces", json={"name": "Reports", "instructions": ""}, headers=headers(key))
    assert response.status_code == 201, response.text
    space_id = response.json()["space"]["id"]
    response = api.post(f"/api/spaces/{space_id}/conversations", json={}, headers=headers(key))
    assert response.status_code == 201, response.text
    return space_id, response.json()["conversation"]["id"]


def body(message, request_id=None, file_format=None, file_ids=None):
    data = {"message": message, "client_request_id": request_id or new_request_id()}
    if file_format is not None:
        data["file_format"] = file_format
    if file_ids is not None:
        data["file_ids"] = file_ids
    return data


def send(api, space_id, conversation_id, message, key="a", **kwargs):
    return api.post(f"/api/spaces/{space_id}/conversations/{conversation_id}/messages",
                    json=body(message, **kwargs), headers=headers(key))


def charged(world, key="a"):
    with world.factory() as session:
        return sum(row.successful_chats for row in session.query(AccountUsageDaily).filter_by(user_id=world.users[key]))


def lease_held(world, conversation_id):
    with world.factory() as session:
        return session.get(Conversation, uuid.UUID(conversation_id)).active_request_id is not None


# --- documents made in a Space ------------------------------------------------------------------------------------


@pytest.mark.parametrize("file_format", ["docx", "xlsx", "pptx", "pdf"])
def test_a_document_chosen_in_the_menu_is_made_in_a_space_and_saved_with_its_reply(files, api, file_format):
    space_id, conversation_id = new_space(api)
    response = send(api, space_id, conversation_id, "Quarterly results summary", file_format=file_format)
    assert response.status_code == 200, response.text
    saved = response.json()
    [made] = saved["assistant_message"]["files"]
    assert made["kind"] == "created" and made["filename"].endswith("." + file_format) and made["size"] > 1000
    assert "files" not in saved["user_message"]
    # Made by the real engine, stored once for its owner, and readable by that owner.
    record, data = files.store.get(files.owner(), made["id"])
    assert data[:len(MAGIC[file_format])] == MAGIC[file_format] and record.filename == made["filename"]
    assert [f.file_id for f in files.stored()] == [made["id"]]
    assert charged(files.world) == 1 and not lease_held(files.world, conversation_id)
    assert files.world.count(SpaceFileOperation) == 0               # The recorded output became the exchange.


def test_a_typed_request_in_a_space_makes_the_document_too(files, api):
    space_id, conversation_id = new_space(api)
    response = send(api, space_id, conversation_id, "Create a Word document explaining how a computer works. "
                    "Include a title, an introduction, three sections, and a conclusion.")
    assert response.status_code == 200, response.text
    [made] = response.json()["assistant_message"]["files"]
    assert made["filename"].endswith(".docx")
    assert "X-Kalillac-File-Notice" not in response.headers


def test_files_are_there_when_the_conversation_is_opened_again_and_still_download(files, api):
    space_id, conversation_id = new_space(api)
    made = send(api, space_id, conversation_id, "Budget", file_format="xlsx").json()["assistant_message"]["files"][0]
    with client(files.application()) as fresh:                       # A new application instance: from the database.
        page = fresh.get(f"/api/spaces/{space_id}/conversations/{conversation_id}", headers=headers("a"))
        assert page.status_code == 200
        user_message, reply = page.json()["messages"]
        assert reply["files"] == [made] and "files" not in user_message
    assert files.store.get(files.owner(), made["id"])[1][:2] == b"PK"


def test_an_attached_file_goes_with_the_message_and_is_saved_on_it(files, api):
    space_id, conversation_id = new_space(api)
    note = files.store.put(files.owner(), b"Meeting notes: launch on Friday.\n", "notes.txt",
                           "text/plain; charset=utf-8", "uploaded")
    response = send(api, space_id, conversation_id, "Summarize the attached file.", file_ids=[note.file_id])
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["user_message"]["files"] == [{"id": note.file_id, "filename": "notes.txt",
                                               "media_type": "text/plain; charset=utf-8", "size": note.size,
                                               "kind": "attached"}]
    assert "files" not in saved["assistant_message"]
    # The model was told about the attachment, as in the chat.
    assert "notes.txt" in files.model.texts[-1] and "Files the customer attached" in files.model.texts[-1]


# --- deletion and retention ---------------------------------------------------------------------------------------


def test_deleting_a_conversation_removes_its_references_and_keeps_the_files(files, api):
    space_id, conversation_id = new_space(api)
    made = send(api, space_id, conversation_id, "Plan", file_format="pdf").json()["assistant_message"]["files"][0]
    assert files.world.count(SpaceMessageFile) == 1
    assert api.delete(f"/api/spaces/{space_id}/conversations/{conversation_id}", headers=headers("a")).status_code == 204
    assert files.world.count(SpaceMessageFile) == 0
    # The file is the account's: still listed, still downloadable, under the store's own retention.
    [kept] = files.stored()
    assert kept.file_id == made["id"] and files.store.get(files.owner(), made["id"])[1][:4] == b"%PDF"


def test_deleting_a_space_removes_its_references_and_keeps_the_files(files, api):
    space_id, conversation_id = new_space(api)
    send(api, space_id, conversation_id, "Plan", file_format="docx")
    assert api.delete(f"/api/spaces/{space_id}", headers=headers("a")).status_code == 204
    assert files.world.count(SpaceMessageFile) == 0 and len(files.stored()) == 1


# --- access ---------------------------------------------------------------------------------------------------------


def test_another_accounts_file_cannot_be_attached_and_nothing_is_saved(files, api):
    space_id, conversation_id = new_space(api)
    theirs = files.store.put(files.owner("b"), b"private\n", "theirs.txt", "text/plain; charset=utf-8", "uploaded")
    response = send(api, space_id, conversation_id, "Summarize the attached file.", file_ids=[theirs.file_id])
    assert response.status_code == 404 and response.json() == {"error": "file_not_found"}
    assert files.world.count(SpaceMessageFile) == 0 and charged(files.world) == 0
    assert not lease_held(files.world, conversation_id) and files.model.calls == 0


def test_another_accounts_conversation_is_not_found(files, api):
    space_id, conversation_id = new_space(api)
    # Account b (Free) is refused files before anything is looked up: nothing about a's conversation is shown.
    chosen = send(api, space_id, conversation_id, "Plan", key="b", file_format="docx")
    assert chosen.status_code == 403 and chosen.json() == {"error": "files_require_premium"}
    plain = send(api, space_id, conversation_id, "Plan", key="b")
    assert plain.status_code == 404 and plain.json() == {"error": "not_found"}
    assert files.model.calls == 0 and files.stored("a") == [] and files.stored("b") == []


def test_a_free_account_cannot_choose_or_attach_files_and_gets_the_notice_for_a_typed_request(files, api, provider):
    space_id, conversation_id = new_space(api, key="b")
    chosen = send(api, space_id, conversation_id, "Plan", key="b", file_format="docx")
    assert chosen.status_code == 403 and chosen.json() == {"error": "files_require_premium"}
    assert not lease_held(files.world, conversation_id)
    typed = send(api, space_id, conversation_id, "Create a Word document about volcanoes", key="b")
    assert typed.status_code == 200, typed.text                      # The ordinary answer, saved,
    assert typed.headers["X-Kalillac-File-Notice"] == "files_require_premium"   # with the fixed notice.
    assert "files" not in typed.json()["assistant_message"]
    assert files.model.calls == 0 and files.stored("b") == []


def test_an_unknown_format_and_malformed_file_ids_are_refused_before_anything_runs(files, api):
    space_id, conversation_id = new_space(api)
    assert send(api, space_id, conversation_id, "Plan", file_format="exe").status_code == 422
    for bad in (["x" * 65], ["a"] * 6, "abc"):
        response = api.post(f"/api/spaces/{space_id}/conversations/{conversation_id}/messages",
                            json={**body("Plan"), "file_ids": bad}, headers=headers("a"))
        assert response.status_code == 422, bad
    assert files.model.calls == 0 and not lease_held(files.world, conversation_id)


# --- one charge, one document ----------------------------------------------------------------------------------------


def test_a_repeated_key_replays_without_another_document_or_charge(files, api):
    space_id, conversation_id = new_space(api)
    key = new_request_id()
    first = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pptx")
    again = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pptx")
    assert first.status_code == again.status_code == 200
    assert again.json()["assistant_message"] == first.json()["assistant_message"]
    assert len(files.stored()) == 1 and charged(files.world) == 1 and files.model.calls == 2


def test_a_save_that_fails_keeps_the_output_and_its_retry_saves_it_without_making_it_again(files, api, monkeypatch):
    space_id, conversation_id = new_space(api)
    from kalillac_spaces import repository as repo
    real_finish, failures = repo.finish_send, [repo.Busy()]

    def finish_once(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_finish(*args, **kwargs)
    monkeypatch.setattr(repo, "finish_send", finish_once)
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert failed.status_code == 409                                  # Not saved, not charged,
    assert charged(files.world) == 0 and files.world.count(SpaceFileOperation) == 1   # but recorded.
    assert len(files.stored()) == 1 and not lease_held(files.world, conversation_id)
    calls = files.model.calls
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="docx")
    assert retried.status_code == 200, retried.text
    [made] = retried.json()["assistant_message"]["files"]
    assert [f.file_id for f in files.stored()] == [made["id"]]          # The same document, made once,
    assert files.model.calls == calls and charged(files.world) == 1   # with no model call and one charge.
    assert files.world.count(SpaceFileOperation) == 0
    # The recorded output belongs to its message: other words under the same key are refused.
    other = new_request_id()
    monkeypatch.setattr(repo, "finish_send", finish_once)
    failures.append(repo.Busy())
    assert send(api, space_id, conversation_id, "Budget", request_id=other, file_format="xlsx").status_code == 409
    assert send(api, space_id, conversation_id, "Different words", request_id=other).status_code == 409
    assert send(api, space_id, conversation_id, "Different words", request_id=other).json() == \
        {"error": "idempotency_conflict"}


def test_a_failed_generation_is_an_error_not_a_success_and_its_retry_makes_one_file(files, api):
    space_id, conversation_id = new_space(api)
    files.worker.failures = ["timeout"]                               # The worker timed out (a loaded machine).
    key = new_request_id()
    failed = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert failed.status_code == 502 and failed.json() == {"error": "file_generation_failed"}
    assert files.stored() == [] and charged(files.world) == 0 and files.world.count(SpaceMessageFile) == 0
    assert files.world.count(SpaceFileOperation, state="failed") == 1 and not lease_held(files.world, conversation_id)
    retried = send(api, space_id, conversation_id, "Plan", request_id=key, file_format="pdf")
    assert retried.status_code == 200, retried.text
    assert len(files.stored()) == 1 and charged(files.world) == 1


def test_a_specification_the_engine_refuses_is_still_answered_by_the_model(files, api):
    space_id, conversation_id = new_space(api)
    files.worker.failures = ["invalid_structure"]                     # The model's to fix: not a system failure.
    response = send(api, space_id, conversation_id, "Plan", file_format="docx")
    assert response.status_code == 200 and "files" not in response.json()["assistant_message"]
    assert files.stored() == [] and charged(files.world) == 1


# --- concurrency and interruption -----------------------------------------------------------------------------------


def _post(space_id, conversation_id, data, key="a"):
    async def go(http):
        return await http.post(f"/api/spaces/{space_id}/conversations/{conversation_id}/messages", json=data,
                               headers=headers(key))
    return go


def test_one_send_at_a_time_while_a_document_is_being_made(files, api):
    space_id, conversation_id = new_space(api)
    files.model.hold = threading.Event()
    application = files.application()
    first_body = body("Plan", file_format="docx")

    async def scenario():
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as http:
            first = asyncio.create_task(_post(space_id, conversation_id, first_body)(http))
            assert await asyncio.to_thread(files.model.entered.wait, 30)
            other = await _post(space_id, conversation_id, body("Budget", file_format="xlsx"))(http)
            same = await _post(space_id, conversation_id, first_body)(http)
            files.model.hold.set()
            return await first, other, same
    first, other, same = asyncio.run(scenario())
    assert other.status_code == same.status_code == 409 and other.json() == {"error": "conversation_busy"}
    assert first.status_code == 200 and len(files.stored()) == 1 and charged(files.world) == 1


def test_an_interrupted_request_hands_its_lease_to_the_worker_and_the_retry_saves_its_document(files, api):
    space_id, conversation_id = new_space(api)
    files.model.hold = threading.Event()
    application = files.application()
    data = body("Plan", file_format="pptx")

    async def scenario():
        # One event loop throughout, as in the server: the worker's completion is seen when the worker ends.
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as http:
            task = asyncio.create_task(_post(space_id, conversation_id, data)(http))
            assert await asyncio.to_thread(files.model.entered.wait, 30)
            task.cancel()                                            # The request goes away mid-generation.
            with contextlib.suppress(asyncio.CancelledError):
                await task
            # The worker still runs and owns the lease: a retry now is refused, not a second document.
            held_after_cancel = lease_held(files.world, conversation_id)
            early = await _post(space_id, conversation_id, data)(http)
            calls = files.model.calls
            files.model.hold.set()
            deadline = time.monotonic() + 60
            while lease_held(files.world, conversation_id) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            released = not lease_held(files.world, conversation_id)
            recorded = files.world.count(SpaceFileOperation)
            stored = len(files.stored())
            before = charged(files.world)
            retried = await _post(space_id, conversation_id, data)(http)
            return held_after_cancel, early, calls, released, recorded, stored, before, retried
    held_after_cancel, early, calls, released, recorded, stored, before, retried = asyncio.run(scenario())
    assert held_after_cancel and early.status_code == 409 and early.json() == {"error": "conversation_busy"}
    assert released and recorded == 1 and stored == 1 and before == 0   # Recorded, then the lease released.
    assert retried.status_code == 200, retried.text
    [made] = retried.json()["assistant_message"]["files"]
    assert [f.file_id for f in files.stored()] == [made["id"]]        # The one document, saved now,
    assert files.model.calls == calls + 1                              # the worker's own final call, no new run,
    assert charged(files.world) == 1 and files.world.count(SpaceFileOperation) == 0   # and one charge.


def test_a_conversation_deleted_while_its_document_is_made_saves_and_stores_nothing(files, api):
    space_id, conversation_id = new_space(api)
    files.model.hold = threading.Event()
    application = files.application()

    async def scenario():
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as http:
            first = asyncio.create_task(_post(space_id, conversation_id, body("Plan", file_format="docx"))(http))
            assert await asyncio.to_thread(files.model.entered.wait, 30)
            deleted = await http.delete(f"/api/spaces/{space_id}/conversations/{conversation_id}",
                                        headers=headers("a"))
            files.model.hold.set()
            return deleted, await first
    deleted, first = asyncio.run(scenario())
    assert deleted.status_code == 204 and first.status_code in (404, 499)
    assert files.world.count(SpaceMessageFile) == 0 and files.world.count(SpaceFileOperation) == 0
    # Each store first proves the operation still exists: once its conversation is deleted, nothing is stored.
    # (A file stored before the deletion would stay in the account's files, as any file does.)
    assert charged(files.world) == 0 and files.stored() == []


# --- the ordinary chat is unchanged ---------------------------------------------------------------------------------


def test_an_ordinary_space_message_is_unchanged(files, api, provider):
    space_id, conversation_id = new_space(api)
    response = send(api, space_id, conversation_id, "What is a balance sheet?")
    assert response.status_code == 200 and response.json()["assistant_message"]["content"] == provider.reply
    assert "files" not in response.json()["assistant_message"] and files.model.calls == 0
    assert "X-Kalillac-File-Notice" not in response.headers

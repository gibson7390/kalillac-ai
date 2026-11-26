"""Phase 4C.3: the customer's response-length preference in the chat (Concise, Standard, Detailed).

Every model answer here is synthetic and the transport is replaced at its lowest layer: no provider is called. What is
checked is what would be sent: Standard (or no preference) leaves every request byte-for-byte as it was; Concise and
Detailed add exactly one guidance block, only to the calls that write the customer's answer, with the customer's own
instructions, safety, accuracy and completeness stated as taking precedence."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

os.environ.setdefault("GROQ_API_KEY", "test-not-real")

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, SystemMessage

import app_fastapi_candidate as app
from kalillac_routing import response_length as length
from kalillac_spaces import repository as space_repository
from spaces_test_support import headers, new_request_id
from test_spaces_chat import api, new_conversation, new_space, provider, world  # noqa: F401


# --- the module --------------------------------------------------------------------------------------------------------

def test_values_and_validation():
    assert length.VALUES == ("concise", "standard", "detailed") and length.DEFAULT == "standard"
    for value in length.VALUES:
        assert length.validate(value) == value
    assert length.validate(None) is None
    for bad in ("Concise", "brief", "", 1, ["concise"], {"v": "concise"}, True):
        with pytest.raises(length.ResponseLengthRefused):
            length.validate(bad)


@pytest.mark.parametrize("value", [None, "standard"])
def test_standard_and_no_preference_add_nothing(value):
    token = length.begin(value)
    try:
        assert length.guidance() == "" and length.with_guidance("SYSTEM") == "SYSTEM"
        messages = [SystemMessage(content="SYSTEM"), HumanMessage(content="hi")]
        assert app._with_length_guidance(messages) is messages               # The very same list: nothing changes.
    finally:
        length.end(token)


@pytest.mark.parametrize("value,first", [("concise", "Prefer a brief, direct answer"),
                                         ("detailed", "Prefer a thorough answer")])
def test_concise_and_detailed_add_one_block_that_yields_to_the_customer_safety_and_completeness(value, first):
    token = length.begin(value)
    try:
        block = length.guidance()
        assert block.startswith(f"RESPONSE LENGTH PREFERENCE: {value.title()}.") and first in block
        for must in ("instructions in the current message take precedence", "complete document, full code",
                     "safety and privacy requirements, tool rules, factual accuracy",
                     "code, documents, data, tables and step-by-step instructions are always given in full",
                     "not a limit"):
            assert must in block, must
        assert length.with_guidance("SYSTEM") == "SYSTEM\n\n" + block
        messages = [HumanMessage(content="earlier"), SystemMessage(content="SYSTEM"), HumanMessage(content="hi")]
        guided = app._with_length_guidance(messages)
        assert [type(m) for m in guided] == [HumanMessage, SystemMessage, HumanMessage]
        assert guided[1].content == "SYSTEM\n\n" + block and messages[1].content == "SYSTEM"   # Copied, not mutated.
    finally:
        length.end(token)
    assert length.selected() is None


# --- the chat boundary -------------------------------------------------------------------------------------------------

@pytest.fixture
def boundary(monkeypatch):
    calls = []

    async def dispatch(request, req, history, session):
        calls.append((req.message, length.selected()))
        return JSONResponse(content={"reply": "synthetic", "session_id": "synthetic"})

    monkeypatch.setattr(app, "_api_chat_dispatch", dispatch)
    with TestClient(app.api) as client:
        yield client, calls


def test_the_boundary_binds_a_valid_length_for_one_request_and_refuses_anything_else(boundary):
    client, calls = boundary
    for message, value in (("a", None), ("b", "concise"), ("c", "standard"), ("d", "detailed")):
        body = {"message": message} if value is None else {"message": message, "response_length": value}
        assert client.post("/api/chat", json=body).status_code == 200
    assert calls == [("a", None), ("b", "concise"), ("c", "standard"), ("d", "detailed")]
    for bad in ("brief", "CONCISE", 2, ["concise"], ""):
        refused = client.post("/api/chat", json={"message": "e", "response_length": bad})
        assert (refused.status_code, refused.json()) == (422, {"error": "invalid_response_length"}), bad
    assert len(calls) == 4                                   # A refused request never reaches the pipeline.
    assert length.selected() is None                         # Nothing leaks past a request.


# --- what is sent: the native answer rounds ----------------------------------------------------------------------------

def _response(text):
    return {"status": "completed", "output": [{"type": "message", "role": "assistant",
                                               "content": [{"type": "output_text", "text": text}]}]}


_NONCE = re.compile(r"kalillac-sources [0-9a-f]{8,64}")   # The per-request source marker (random by design).
FIXED_NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


def _same(value):
    """A payload as JSON, with only the per-request random source marker masked (the clock is frozen)."""
    return _NONCE.sub("kalillac-sources <nonce>", json.dumps(value, sort_keys=True, ensure_ascii=False))


def _native(monkeypatch, value):
    payloads = []

    def fake_post(payload, timeout=90):
        payloads.append(payload)
        return _response("Synthetic answer.")

    render = app.render_current_time_context
    monkeypatch.setattr(app, "render_current_time_context",
                        lambda now=None, message="", results=None: render(FIXED_NOW, message, results))
    monkeypatch.setattr(app, "OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(app, "_post_openai_responses", fake_post)
    token = length.begin(value)
    try:
        app._run_v31_native_tool_chat("What is a hash map?", [], app.get_session_state_by_id(f"length-{value}"))
    finally:
        length.end(token)
    return payloads


def test_native_answers_are_unchanged_for_standard_and_guided_otherwise(monkeypatch):
    plain, standard = _native(monkeypatch, None), _native(monkeypatch, "standard")
    assert _same(plain) == _same(standard)
    for value in ("concise", "detailed"):
        guided = _native(monkeypatch, value)
        token = length.begin(value)
        block = length.guidance()
        length.end(token)
        assert _same(guided[0]["instructions"]) == _same(plain[0]["instructions"] + "\n\n" + block)
        assert _same({k: v for k, v in guided[0].items() if k != "instructions"}) == \
            _same({k: v for k, v in plain[0].items() if k != "instructions"})   # Tokens, tools, effort: unchanged.


def test_a_continuation_of_an_explanation_gets_no_length_guidance(monkeypatch):
    monkeypatch.setattr(app, "is_explanation_continuation_request", lambda message, history: True)
    assert _same(_native(monkeypatch, "concise")) == _same(_native(monkeypatch, None))


# --- what is sent: the general answer ----------------------------------------------------------------------------------

def test_code_repair_and_other_internal_calls_never_get_the_guidance(monkeypatch):
    seen = []

    def fake_invoke(messages, max_tokens=None):
        seen.append(messages)
        return SimpleNamespace(content="print('ok')", incomplete=False, incomplete_reason=None)

    monkeypatch.setattr(app, "invoke_llm", fake_invoke)
    token = length.begin("concise")
    try:
        try:
            app.repair_python_output("write code", "print(", ["SyntaxError"])
        except Exception:
            pass
    finally:
        length.end(token)
    assert seen and all("RESPONSE LENGTH PREFERENCE" not in str(m.content) for call in seen for m in call)


def test_the_answer_seams_are_exactly_the_three_answer_writing_calls():
    """Source rule: the guidance is applied where the customer's answer is written (the general answer except a code
    continuation, the web-search answer, the native answer rounds except an explanation continuation) and nowhere
    else; the chat pipeline never reads a profile (the value arrives with the request)."""
    source = (app.__file__ and open(app.__file__, encoding="utf-8").read())
    assert source.count("response_length.with_guidance(") == 3          # Web answer, native rounds, the helper.
    assert source.count("messages = _with_length_guidance(messages)") == 1
    assert 'if route != "code_continuation":\n            messages = _with_length_guidance(messages)' in source
    assert "SystemMessage(content=response_length.with_guidance(_search_provider_text(_system_prompt())))" in source
    assert "repositories.profiles" not in source and "AccountProfile" not in source


# --- a Space send: the same preference, through the real pipeline -----------------------------------------------------

def _send(api, space_id, conversation_id, value=None, message="Explain keys."):
    body = {"message": message, "client_request_id": new_request_id()}
    if value is not None:
        body["response_length"] = value
    return api.post(f"/api/spaces/{space_id}/conversations/{conversation_id}/messages", json=body,
                    headers=headers("a"))


def _sent_text(payload):
    return json.dumps({k: payload.get(k) for k in ("instructions", "input")}, ensure_ascii=False)


def test_a_space_send_applies_the_length_it_names_and_standard_changes_nothing(world, api, provider):  # noqa: F811
    space_id = new_space(api)
    conversation_id = new_conversation(api, space_id)
    assert _send(api, space_id, conversation_id).status_code == 200
    plain = provider.payloads[-1]
    assert _send(api, space_id, conversation_id, "standard").status_code == 200
    # The history grew by one exchange: compare everything but the conversation itself.
    standard = provider.payloads[-1]
    assert _same({k: v for k, v in standard.items() if k != "input"}) == _same({k: v for k, v in plain.items() if k != "input"})
    assert "RESPONSE LENGTH PREFERENCE" not in _sent_text(standard)
    assert _send(api, space_id, conversation_id, "concise").status_code == 200
    assert "RESPONSE LENGTH PREFERENCE: Concise." in _sent_text(provider.payloads[-1])
    assert length.selected() is None


def test_a_malformed_space_length_is_refused_before_any_model_work(world, api, provider):  # noqa: F811
    space_id = new_space(api)
    conversation_id = new_conversation(api, space_id)
    for bad in ("brief", "Concise"):
        refused = _send(api, space_id, conversation_id, bad)
        assert (refused.status_code, refused.json()["error"]) == (422, "invalid_response_length"), bad
    assert provider.payloads == []
    assert _send(api, space_id, conversation_id, "detailed").status_code == 200    # The lease was released.


def test_space_fingerprints_without_a_length_are_unchanged():
    before = space_repository.request_fingerprint("m", None, ["a"], "quick")
    assert space_repository.request_fingerprint("m", None, ["a"], "quick", None) == before
    assert space_repository.request_fingerprint("m", None, ["a"], "quick", "concise") != before
    assert space_repository.request_fingerprint("m", None, ["a"], "quick", "concise") != \
        space_repository.request_fingerprint("m", None, ["a"], "quick", "detailed")

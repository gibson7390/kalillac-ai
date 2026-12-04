"""The chat's file menu and file notices, in the real application with files enabled.

* A format chosen in the file menu (file_format) is an explicit file request: a Premium account's message goes to
  the same file assistant a typed request reaches, with the chosen format stated; anything but a known format is
  refused, and an account without file access is refused (never silently answered without the file).
* A typed file request from an account without file access gets the ordinary answer plus one fixed notice code
  (X-Kalillac-File-Notice): files_require_premium for a signed-in Free account, files_require_sign_in without an
  account. A Space answer to a typed file request that is not a file send (the account has no file access)
  carries files_require_premium (Phase 3E: with access, it is a file send). Nothing else carries a notice.
* On a files deployment, the ordinary chat's document capability statement says Premium makes files in the
  ordinary chat (not inside Spaces), instead of "planned, not launched".
* GET /api/plan states only what the deployment enforces, names no account and carries no price.

The account lookup and the model are substituted inside the child process; the routes, the handoff, the worker
and the store are the real code.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("docx")
pytest.importorskip("typst")

from test_unsafe_request_guard import ORIGIN, _run_app  # noqa: E402

SCRIPT = r'''
import asyncio, json, sys
sys.path.insert(0, "tests")
import app_fastapi_candidate as a
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from kalillac_files.router import FileAccount

ACCOUNTS = {"paid": FileAccount("acct-paid", True), "free": FileAccount("acct-free", False)}
async def authenticate(request):
    return ACCOUNTS.get(request.cookies.get("kalillac_session", ""))
a._file_service.authenticate = authenticate

import copy, quality_benchmark
SPEC = copy.deepcopy(quality_benchmark.RESEARCH_DOCUMENT)
SPEC["title"] = "Caring for Houseplants"
seen = []
def model(items):
    user = [item for item in items if isinstance(item, dict) and item.get("role") == "user"][-1]
    seen.append(user["content"] if isinstance(user["content"], str) else str(user["content"]))
    if len(seen) % 2 == 1:
        return {"output": [{"type": "function_call", "call_id": "c1", "name": "create_file",
                            "arguments": json.dumps({"format": "docx", "spec": SPEC})}]}
    return {"output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "Here is your guide."}]}]}
a._file_service.call_model = model

# The ordinary chat answers anything the file assistant does not take (no model is called for it here).
ordinary = []
async def dispatch(request, req, history, session):
    ordinary.append(req.message)
    return JSONResponse(content={"reply": "An ordinary answer.", "session_id": "s" * 32})
a._api_chat_dispatch = dispatch

client = TestClient(a.api, base_url="https://testserver")
paid, free = {"cookie": "kalillac_session=paid"}, {"cookie": "kalillac_session=free"}

def chat(body, headers=None):
    response = client.post("/api/chat", json=body, headers=headers or {})
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return {"status": response.status_code, "notice": response.headers.get("X-Kalillac-File-Notice"),
            "body": payload}

# A message that names no file at all: with the Word format chosen in the menu it still goes to the file assistant.
menu = chat({"message": "A short guide to caring for houseplants", "file_format": "docx"}, paid)
body = menu["body"] if isinstance(menu["body"], dict) else {}
results = {
    "menu": {"status": menu["status"], "notice": menu["notice"], "reply": body.get("reply"), "body": body,
             "files": [f["filename"] for f in body.get("files") or []],
             "model_saw": seen[0] if seen else None},
    "same_without_menu": chat({"message": "A short guide to caring for houseplants"}, paid),
    "unknown_format": chat({"message": "A short guide", "file_format": "exe"}, paid),
    "format_not_text": chat({"message": "A short guide", "file_format": ["docx"]}, paid),
    "free_with_format": chat({"message": "A short guide", "file_format": "docx"}, free),
    "signed_out_with_format": chat({"message": "A short guide", "file_format": "pdf"}),
    "free_typed_request": chat({"message": "Make me a PDF of my study plan"}, free),
    "signed_out_typed_request": chat({"message": "Create a Word document about volcanoes"}),
    "free_plain_question": chat({"message": "What is the capital of Peru?"}, free),
    "paid_plain_question": chat({"message": "What is the capital of Peru?"}, paid),
    "ordinary": ordinary,
    "model_calls": len(seen),
}
print(json.dumps(results))

# A Space answer: the generated reply is substituted; the notice is decided by _space_generate itself.
async def within(request, user_id, lock_key, message, history, workspace, budget, finalize, limits):
    return JSONResponse(content={"assistant_message": {"content": "ok"}})
a._space_generate_within = within
a._request_limits = object()
a._usage_quota = object()
class SpaceRequest:
    cookies = {}
def space(message):
    response = asyncio.run(a._space_generate(SpaceRequest(), user_id="u", lock_key="k", message=message, history=[],
                                             workspace=None, budget=None, finalize=None))
    return [response.status_code, response.headers.get("X-Kalillac-File-Notice")]
print(json.dumps({"space_file_request": space("Create a Word document explaining how a computer works."),
                  "space_question": space("How does a computer work?"),
                  "space_code": space("Write Python that creates a PDF")}))

plan = client.get("/api/plan")
print(json.dumps({"plan_status": plan.status_code, "plan": plan.json(), "cache": plan.headers.get("cache-control"),
                  "files_context": a.DOCUMENT_CAPABILITY_CONTEXT == a.FILES_DOCUMENT_CAPABILITY_CONTEXT}))
'''


def _lines(tmp_path, extra=None):
    environment = {"KALILLAC_SITE_ORIGIN": ORIGIN, "KALILLAC_FILES_ENABLED": "true",
                   "KALILLAC_FILES_ROOT": str(tmp_path / "files"), "OPENAI_API_KEY": "sk-test-not-real",
                   **(extra or {})}
    result = _run_app(environment, SCRIPT)
    assert result.returncode == 0, result.stderr[-3000:]
    return [json.loads(line) for line in result.stdout.strip().splitlines() if line.startswith("{")][-3:]


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    return _lines(tmp_path_factory.mktemp("menu"))


def test_a_format_chosen_in_the_menu_reaches_the_file_assistant_with_that_format(results):
    chat = results[0]
    assert chat["menu"]["status"] == 200 and chat["menu"]["notice"] is None, chat["menu"]
    assert chat["menu"]["files"] == ["caring-for-houseplants.docx"] and chat["menu"]["reply"] == "Here is your guide."
    # The customer's words, then the choice they made in the menu, for the file assistant.
    assert chat["menu"]["model_saw"].startswith("A short guide to caring for houseplants\n\n")
    assert "create a Word document (.docx)" in chat["menu"]["model_saw"]
    # Without the menu, the same words name no file: the ordinary chat answers, with no notice.
    assert chat["same_without_menu"]["status"] == 200 and chat["same_without_menu"]["body"]["reply"] == "An ordinary answer."
    assert chat["same_without_menu"]["notice"] is None


def test_only_a_known_format_is_accepted_and_only_for_an_account_with_file_access(results):
    chat = results[0]
    assert chat["unknown_format"]["status"] == 422 and chat["unknown_format"]["body"] == {"error": "invalid_request"}
    assert chat["format_not_text"]["status"] == 422
    # A chosen format is never answered without its file: the refusal is returned, as for an attachment.
    assert chat["free_with_format"]["status"] == 403
    assert chat["free_with_format"]["body"] == {"error": "files_require_premium"}
    assert chat["signed_out_with_format"]["status"] == 401
    assert chat["signed_out_with_format"]["body"] == {"error": "not_authenticated"}
    # Refused requests reached neither the model nor the ordinary chat.
    assert chat["model_calls"] == 2
    assert "A short guide" not in chat["ordinary"]


def test_a_typed_file_request_without_access_gets_the_ordinary_answer_and_a_fixed_notice(results):
    chat = results[0]
    assert chat["free_typed_request"]["status"] == 200
    assert chat["free_typed_request"]["body"]["reply"] == "An ordinary answer."
    assert chat["free_typed_request"]["notice"] == "files_require_premium"
    assert chat["signed_out_typed_request"]["status"] == 200
    assert chat["signed_out_typed_request"]["notice"] == "files_require_sign_in"
    # A question that asks for no file carries no notice, whoever asks it.
    assert chat["free_plain_question"]["notice"] is None and chat["paid_plain_question"]["notice"] is None


def test_a_space_answer_to_a_typed_file_request_without_file_access_says_files_need_premium(results):
    space = results[1]
    assert space["space_file_request"] == [200, "files_require_premium"]
    assert space["space_question"] == [200, None]
    assert space["space_code"] == [200, None]          # Programming about files is not a file request.


def test_the_plan_facts_state_only_what_the_deployment_enforces(results):
    facts = results[2]
    assert facts["plan_status"] == 200 and facts["cache"] == "no-store"
    plan = facts["plan"]
    assert set(plan) == {"daily_responses", "reasoning", "files"}          # No price, no account.
    assert plan["daily_responses"] == {"anonymous": None, "free": None, "premium": None}   # None configured here.
    assert plan["reasoning"] is None
    assert plan["files"] == {"tier": "paid", "in_spaces": False,
                             "create_formats": ["pdf", "docx", "xlsx", "pptx", "csv", "md"],
                             "upload_types": ["pdf", "docx", "xlsx", "pptx", "txt", "md", "csv", "json"],
                             "upload_max_mb": 10, "storage_mb": 250, "max_stored_files": 300, "kept_days": 30}
    assert facts["files_context"] is True


def test_with_files_for_any_account_a_free_account_may_add_files_and_the_plan_says_so(tmp_path):
    """KALILLAC_FILES_TIER=any (the supported alternative to paid): the real application lets a signed-in Free
    account use the file assistant, and GET /api/plan publishes that tier, which is what the account pages read.
    The customer FAQ (site/src/faq) must therefore never state that files need Premium (test_faq.py)."""
    chat, _, facts = _lines(tmp_path, {"KALILLAC_FILES_TIER": "any"})
    assert facts["plan"]["files"]["tier"] == "any"
    assert chat["free_with_format"]["status"] == 200 and chat["free_with_format"]["notice"] is None
    assert chat["free_with_format"]["body"]["reply"] == "Here is your guide."
    assert chat["free_typed_request"]["notice"] is None          # No "files are part of Premium" notice.
    # Without an account, files still need one, whatever the tier.
    assert chat["signed_out_with_format"]["status"] == 401


def test_the_files_document_statement_is_accurate_and_keeps_the_no_fabrication_rule():
    import app_fastapi_candidate as app
    text = app.FILES_DOCUMENT_CAPABILITY_CONTEXT
    assert text.startswith("KALILLAC DOCUMENT CAPABILITIES - AUTHORITATIVE:")
    assert "Kalillac Premium" in text and "in the chat and in Spaces" in text and "planned" not in text.lower()
    assert "not available inside Spaces" not in text
    assert "cannot create, attach, send, or export a file" in text
    assert "Never claim or imply that a file" in text
    # Without files, the original statement is unchanged.
    assert "Planned, not launched" in app.DOCUMENT_CAPABILITY_CONTEXT


def test_the_menu_formats_are_the_file_assistants_create_formats():
    from kalillac_files.assistant import CREATE_FORMATS
    from kalillac_files.intent import MENU_FORMATS, valid_menu_format, with_menu_format
    assert set(MENU_FORMATS) == set(CREATE_FORMATS)
    assert valid_menu_format(None) and valid_menu_format("xlsx")
    assert not any(valid_menu_format(value) for value in ("XLSX", "exe", "", 1, ["pdf"], {"pdf": 1}))
    assert with_menu_format("Budget", None) == "Budget"
    assert with_menu_format("Budget", "xlsx").endswith("create an Excel spreadsheet (.xlsx). Create the file in that format.)")

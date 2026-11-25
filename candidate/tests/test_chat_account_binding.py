"""Phase 4C.2 chat account binding, in real windows of one headless Chrome (the project's synthetic harness: the
real chat page, a fake account API that enforces the expected-account contract on arrival, as the server does).

The final acceptance review of 1f836b7 showed, in a browser without BroadcastChannel and a window that stays in
view: Alice's chat listing Bob's Spaces after another window switched to Bob, and Alice's temporary question being
accepted under Bob's session. Now every account-associated chat request names the account the page shows (or
"anonymous"), the server refuses any other with 409 account_changed, and the chat then withholds everything, asks
who is signed in and lets only that answer decide. Nothing is retried or re-sent for another account.

Backend enforcement itself is tested in test_chat_expected_account.py and test_chat_expected_account_postgres.py;
the fake here only models it. Every account is fabricated."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import json
from pathlib import Path
import re
import uuid

from test_account_cross_window import ALICE, BOB, NO_CHANNEL, settle, sign_in, sign_out, wait_greeting
from test_account_protected_state import (A, COMPOSER, HI_BOB, alice_seen, alice_shown, attach, browser,  # noqa: F401
                                          chat_without_channel, composer, open_chat, return_to_view, switch_to_bob,
                                          two_windows, windows)
from test_account_ui import FETCH_RECORDER

APP_JS = Path(__file__).resolve().parents[2] / "frontend" / "app.js"
ALICE_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, ALICE["email"]))
BOB_SPACE = "Bob Garden Plans"
CHECKING = "!document.getElementById('account-check').hidden"


def since(site, start, path=None, method=None):
    return [c for c in site.api.calls[start:]
            if (path is None or c["path"] == path or c["path"].startswith(path + "/"))
            and (method is None or c["method"] == method)]


def body(window):
    return window.eval("return document.body.innerText;")


def anonymous_chat(window, site):
    """The chat for a visitor who is not signed in, once its own first question (the Spaces answer, 401) has
    established that it shows no account. (The page's markup already says "Free" before that answer, so the label
    alone is not evidence; requests before the first answer name no one, a documented exception.)"""
    start = len(site.api.calls)
    window.open("/app/", ready=COMPOSER)
    for _ in range(100):
        if since(site, start, "/api/spaces"):
            break
        settle(window, 0.05)
    assert since(site, start, "/api/spaces")
    window.wait_for("document.getElementById('app-plan').textContent.startsWith('Free')")
    settle(window, 0.4)


def pending_state(window):
    return window.eval("""return {
      checking: !document.getElementById('account-check').hidden,
      readOnly: document.getElementById('composer-input').readOnly,
      dialogOpen: document.getElementById('spaces-dialog').open,
      text: document.body.innerText};""")


def test_every_account_request_of_the_chat_names_the_account_it_shows(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)                       # Alice's saved conversation, a draft typed.
    start = len(site.api.calls)
    a.click_selector("#spaces-btn")
    a.wait_for("document.querySelector('#spaces-list .spaces-item')")
    a.key("Escape", "Escape", 27)
    settle(a, 0.3)
    a.click_selector("#send-btn")
    a.wait_for("document.body.innerText.includes('Alice Private saved reply')")
    calls = since(site, start)
    assert any(c["path"] == "/api/spaces" for c in calls) and any(c["path"].endswith("/messages") for c in calls)
    for call in calls:
        if call["path"] == "/api/account/me":
            assert call["expected"] is None, call                    # The question itself names no one.
        else:
            assert call["expected"] == ALICE_ID and not call["refused"], call


def test_the_spaces_list_after_an_unobserved_switch_shows_nothing_of_the_other_account(windows):
    """The review's c1: without the notice and without a return to view, the Spaces list is refused for Bob's
    session, the chat withholds Alice's content and asks who is signed in; Bob's page then replaces it."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    switch_to_bob(b)
    settle(b, 0.8)
    held = site.api.chat_answer(hold=True)
    start = len(site.api.calls)
    a.click_selector("#spaces-btn")
    assert held.arrived.wait(10)
    a.wait_for(CHECKING)
    pending = pending_state(a)
    listed = since(site, start, "/api/spaces")
    assert listed and all(c["refused"] and c["expected"] == ALICE_ID for c in listed), listed
    assert BOB_SPACE not in pending["text"] and alice_shown(a) == [], pending
    assert pending["readOnly"] is True and pending["dialogOpen"] is False, pending
    held.release()
    wait_greeting(a, HI_BOB)                                        # Bob's own, new page.
    assert alice_seen(a) == [] and composer(a) == ""
    assert [c for c in since(site, start) if c["method"] != "GET"] == []


def test_a_temporary_message_after_an_unobserved_switch_is_refused_and_never_resent(windows):
    """The review's c2: Alice's question was accepted under Bob's session. Now it is refused before any work, the
    page withholds it, and Bob's page never receives or re-sends it."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=(NO_CHANNEL, FETCH_RECORDER))
    open_chat(a)
    a.type_into("#composer-input", "Alice Zephyr private question")
    switch_to_bob(b)
    settle(b, 0.8)
    held = site.api.chat_answer(hold=True)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.click_selector("#send-btn")
    assert held.arrived.wait(10)
    chats = since(site, start, "/api/chat", "POST")
    assert len(chats) == 1 and chats[0]["refused"] and chats[0]["expected"] == ALICE_ID, chats
    assert site.api.sent[sent:] == []                               # Nothing reached the chat.
    assert alice_shown(a) == []
    held.release()
    wait_greeting(a, HI_BOB)
    settle(a, 1.0)
    assert composer(a) == "" and "Zephyr" not in body(a)
    assert site.api.sent[sent:] == [] and len(since(site, start, "/api/chat", "POST")) == 1   # Never re-sent.


def test_a_space_message_after_an_unobserved_switch_saves_nothing_and_is_never_resent(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    switch_to_bob(b)
    settle(b, 0.8)
    held = site.api.chat_answer(hold=True)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.click_selector("#send-btn")
    assert held.arrived.wait(10)
    posted = since(site, start, f"/api/spaces/{A['space']['id']}", "POST")
    assert len(posted) == 1 and posted[0]["refused"] and posted[0]["expected"] == ALICE_ID, posted
    held.release()
    wait_greeting(a, HI_BOB)
    settle(a, 1.0)
    assert site.api.sent[sent:] == [] and len(since(site, start, f"/api/spaces/{A['space']['id']}", "POST")) == 1
    assert alice_seen(a) == [] and composer(a) == ""


def test_an_attachment_after_an_unobserved_switch_is_never_stored_for_the_other_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=(NO_CHANNEL, FETCH_RECORDER))
    open_chat(a)
    a.wait_for("!document.getElementById('attach-btn').hidden")
    switch_to_bob(b)
    settle(b, 0.8)
    start = len(site.api.calls)
    attach(a, "alice-zephyr-upload.pdf")
    wait_greeting(a, HI_BOB)
    uploads = since(site, start, "/api/files", "POST")
    assert len(uploads) == 1 and uploads[0]["refused"] and uploads[0]["expected"] == ALICE_ID, uploads
    assert "alice-zephyr-upload" not in body(a)


def test_an_anonymous_draft_never_becomes_a_signed_in_accounts(windows):
    """Anonymous to signed in: the page shows no account; another window signs in as Bob. The anonymous message
    names "anonymous", is refused for Bob's session, and Bob's page starts empty."""
    open_window, site = windows
    b = open_window()
    a = open_window(scripts=(NO_CHANNEL, FETCH_RECORDER))
    anonymous_chat(a, site)
    a.type_into("#composer-input", "anonymous private draft")
    sign_in(b, BOB)
    settle(b, 0.8)
    held = site.api.chat_answer(hold=True)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.click_selector("#send-btn")
    assert held.arrived.wait(10)
    chats = since(site, start, "/api/chat", "POST")
    assert len(chats) == 1 and chats[0]["expected"] == "anonymous" and chats[0]["refused"], chats
    held.release()
    wait_greeting(a, HI_BOB)
    settle(a, 1.0)
    assert composer(a) == "" and "anonymous private draft" not in body(a)
    assert site.api.sent[sent:] == [] and len(since(site, start, "/api/chat", "POST")) == 1


def test_an_anonymous_page_still_chats_anonymously(windows):
    open_window, site = windows
    a = open_window(scripts=(NO_CHANNEL, FETCH_RECORDER))
    anonymous_chat(a, site)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.type_into("#composer-input", "an anonymous question")
    a.click_selector("#send-btn")
    a.wait_for("document.body.innerText.includes('A temporary reply')")
    chats = since(site, start, "/api/chat", "POST")
    assert len(chats) == 1 and chats[0]["expected"] == "anonymous" and not chats[0]["refused"], chats
    assert [s[0] for s in site.api.sent[sent:]] == [None]           # Anonymous, as before.


def test_a_refusal_overtaken_by_a_newer_account_answer_changes_nothing(windows):
    """Alice, Bob, Alice: a Spaces list sent under Bob's session is refused, but its answer arrives only after a
    return to view has confirmed Alice again. The newer answer decides: the late refusal starts no new question and
    withholds nothing (latest wins)."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    switch_to_bob(b)
    settle(b, 0.8)
    held = site.api.hold("GET", "/api/spaces")
    a.click_selector("#spaces-btn")
    assert held.arrived.wait(10)
    sign_out(b)
    sign_in(b, ALICE)
    settle(b, 0.8)
    return_to_view(a)
    a.wait_for("document.documentElement.getAttribute('data-account-check') === null")
    a.wait_for(f"document.getElementById('space-bar-name').textContent === {json.dumps(A['space']['name'])}")
    questions = len(since(site, 0, "/api/account/me"))
    held.release()
    settle(a, 1.2)
    assert len(since(site, 0, "/api/account/me")) == questions
    assert a.eval("return document.getElementById('account-check').hidden;") is True
    assert a.eval("return document.getElementById('space-bar-name').textContent;") == A["space"]["name"]
    assert composer(a) == "Alice Zephyr draft"                     # Her own draft, untouched.


def test_the_chats_requests_are_bound_in_the_source():
    """The rule in the code: every request of the chat goes through accountRequest (which names the account) except
    the two sends, which name it themselves, the session question (never named), and two requests that are not
    account-associated: Sign out (ends whichever session this browser holds) and End & erase (a temporary session
    id only)."""
    source = APP_JS.read_text(encoding="utf-8")
    direct = re.findall(r"(?<![\w.])fetch\(([^,]+?),", source)
    assert sorted(d.strip() for d in direct) == sorted([
        "url", '"/api/chat"', "spaceUrl(open.space.id",
        '"/api/account/logout"', '"/api/chat/session/end"']), direct
    assert source.count('headers: boundHeaders({ "Content-Type": "application/json" }, expectedAccount()),') == 2
    unbound = re.findall(r'accountRequest\(([^;]*?), "text", true\)', source, re.S)
    assert len(unbound) == 1 and unbound[0].startswith('"/api/account/me"'), unbound
    assert len(re.findall(r'"(?:text|blob)", true\)', source)) == 1      # Only the question is unbound.
    assert 'var ACCOUNT_HEADER = "X-Kalillac-Account";' in source
    assert "localStorage" not in source.split("var ACCOUNT_HEADER")[1].split("function accountRequest")[0]

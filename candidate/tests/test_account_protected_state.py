"""Phase 4C.2 protected frontend state correction: what one account saw never reaches the next.

Real windows of one headless browser, sharing its cookies (as test_account_cross_window.py): the built site, the real
chat (frontend/app.js, unmodified, marked as an accounts, Spaces and files deployment) and a deterministic fake of the
account, Spaces, files and chat contracts with two accounts, Alice and Bob, each with a Space, a saved conversation and
files. Every window stays visible throughout (checked); window B signs out and in through the account pages' own
interface, as Codex did.

Everything Alice owns carries the word "Zephyr" (her Space's name and instructions, her conversation's title and
messages, her files' names, her draft, her replies); `alice_seen` looks for it, and for her name, everywhere a person
could read it: the page's text, every field's value, every title, label and download name, and the document title.

The first two tests are Codex's two confirmed failures (on ce94047), reproduced exactly: each records what window A
shows once B has switched to Bob (and, for the first, once Alice's held answer is released)."""
from __future__ import annotations

import json
import re
import shutil
import time
import uuid

import pytest

from test_account_cross_window import (ALICE, BOB, LISTENER, NO_CHANNEL, SIGNAL, ChatAccountSite, TwoAccountApi,
                                       new_window, settle, sign_in, sign_out, wait_greeting)
from test_account_ui import FETCH_RECORDER, PASSWORD, Raw, browser_page, open_tab, require_browser_and_build
from test_homepage_handoff import SITE_SRC

DESKTOP = (1280, 800)
HI_ALICE = "Hey there, Alice Private!"
HI_BOB = "Hey there, Bob Current!"
COMPOSER = "document.getElementById('composer-input')"


def uid(n):
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def file_entry(file_id, filename, media_type="application/pdf"):
    assert len(file_id) == 22
    return {"id": file_id, "filename": filename, "size": 2048, "media_type": media_type}


def account_data(who, space_name, instructions, title, question, answer, attached, made):
    return {
        "space": {"id": uid(who), "name": space_name, "instructions": instructions, "version": 3},
        "conversation": {"id": uid(who + 1), "title": title},
        "messages": [
            {"id": uid(who + 2), "seq": 1, "role": "user", "content": question, "files": attached},
            {"id": uid(who + 3), "seq": 2, "role": "assistant", "content": answer, "files": made},
        ],
    }


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DATA = {
    ALICE["email"]: account_data(0x100, "Alice Zephyr Merger", "Alice instructions: Zephyr stays confidential",
                                 "Alice Zephyr board notes", "Alice question about Zephyr pricing",
                                 "Alice answer: Zephyr closes at 41 million",
                                 [file_entry("aliceAttachedFile00001", "alice-zephyr-terms.pdf")],
                                 [file_entry("aliceMadeFileZephyr001", "alice-zephyr-summary.docx", DOCX)]),
    BOB["email"]: account_data(0x200, "Bob Garden Plans", "", "Bob tomato notes", "Bob question about tomatoes",
                               "Bob answer about tomatoes", [], []),
}
A = DATA[ALICE["email"]]
ALICE_LINK = f"/app/?space={A['space']['id']}&conversation={A['conversation']['id']}"
SPACE_PATH = f"/api/spaces/{A['space']['id']}"
CONVERSATION_PATH = f"{SPACE_PATH}/conversations/{A['conversation']['id']}"
ALICE_UPLOAD = file_entry("aliceUploadZephyr00001", "alice-zephyr-upload.pdf")
# Alice is on Premium with a subscription renewing in 2031; Bob is on Free, with no billing.
ALICE_BILLING = {"subscription_status": "active", "cancel_at_period_end": False,
                 "current_period_end": "2031-07-19T00:00:00+00:00", "portal_available": True}


def entitlements(paid):
    return 200, {"entitlements": {"tier": "paid" if paid else "free", "saved_mode_access": paid,
                                  "higher_usage_access": paid, "persistent_memory_access": False}}, {}


ALICE_ME = (200, {"user": {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, ALICE["email"])), "email": ALICE["email"],
                           "created_at": "2026-03-14T09:30:00+00:00", "display_name": ALICE["name"]}}, {})


class SpacesTwoAccountApi(TwoAccountApi):
    """TwoAccountApi with each account's Space, saved conversation and files, and the chat's message routes."""

    def reset(self, **kwargs):
        super().reset(**kwargs)
        with self.lock:
            self.data = json.loads(json.dumps(DATA))
            self.sent = []          # (account email or None, path, body) of every message the server received
            # The account pages' stored files, per account (None: not a files deployment for them). A file is listed
            # for, and can be deleted by, its own account only: another account's request for it finds nothing.
            self.account_files = None
            self.file_deletes = []  # (account email or None, file id) of every deletion request the server received

    def default(self, method, path, body, authed, session):
        unauth = (401, {"error": "not_authenticated"}, {})
        mine = self.data[self.current["email"]] if authed else None
        alice = self.current["email"] == ALICE["email"]
        if (method, path) == ("GET", "/api/account/entitlements") and authed:
            return entitlements(paid=alice)
        if (method, path) == ("GET", "/api/account/billing") and authed:
            return (200, {"billing": ALICE_BILLING}, {}) if alice else (404, {"detail": "Not Found"}, {})
        if path.startswith("/api/spaces"):
            if not authed:
                return unauth
            space, conversation = mine["space"], mine["conversation"]
            parts = path.split("/")[3:]            # [space id, "conversations", conversation id, "messages"]
            if (method, parts) == ("GET", []):
                return 200, {"spaces": [{"id": space["id"], "name": space["name"], "conversation_count": 1}],
                             "next_cursor": None}, {}
            if not parts or parts[0] != space["id"]:
                return 404, {"error": "not_found"}, {}
            if (method, parts[1:]) == ("GET", []):
                return 200, {"space": space}, {}
            if (method, parts[1:]) == ("GET", ["conversations"]):
                return 200, {"conversations": [{"id": conversation["id"], "title": conversation["title"],
                                                "message_count": len(mine["messages"])}], "next_cursor": None}, {}
            if (method, parts[1:]) == ("POST", ["conversations"]):
                return 201, {"conversation": {"id": str(uuid.uuid4()), "title": None}}, {}
            if len(parts) < 3 or parts[2] != conversation["id"]:
                return 404, {"error": "not_found"}, {}
            if (method, parts[3:]) == ("GET", []):
                return 200, {"conversation": conversation, "messages": mine["messages"], "next_before_seq": None}, {}
            if (method, parts[3:]) == ("POST", ["messages"]):
                self.sent.append((self.current["email"], path, body))
                return 200, saved_exchange(conversation, body["message"], f"{self.current['name']} saved reply"), {}
            return 404, {"error": "not_found"}, {}
        if self.account_files is not None and (path == "/api/files" or path.startswith("/api/files/")):
            if method == "DELETE":
                self.file_deletes.append((self.current["email"] if authed else None, path[len("/api/files/"):]))
            if not authed:
                return unauth
            own = self.account_files[self.current["email"]]
            if (method, path) == ("GET", "/api/files"):
                return 200, {"files": own, "can_add": True}, {}
            found = [f for f in own if f["id"] == path[len("/api/files/"):]]
            if method == "DELETE" and found:
                own.remove(found[0])
                return 200, {"deleted": True}, {}
            return 404, {"error": "file_not_found"}, {}
        if path == "/api/files":
            if not authed:
                return unauth
            if method == "GET":
                return 200, {"files": [], "can_add": True}, {}
            return 201, {"file": file_entry("uploadedFile0000000001", "upload.pdf")}, {}
        if (method, path) == ("POST", "/api/chat"):
            self.sent.append((self.current["email"] if authed else None, path, body))
            return 200, {"reply": "A temporary reply", "session_id": "temporary-session"}, {}
        return super().default(method, path, body, authed, session)


def saved_exchange(conversation, message, reply):
    return {"conversation": conversation,
            "user_message": {"id": str(uuid.uuid4()), "role": "user", "content": message},
            "assistant_message": {"id": str(uuid.uuid4()), "role": "assistant", "content": reply, "files": []}}


def conversation_answer(data, messages=None):
    return 200, {"conversation": data["conversation"], "messages": messages or data["messages"],
                 "next_before_seq": None}, {}


class SpacesSite(ChatAccountSite):
    def __init__(self):
        super().__init__()
        self.api = SpacesTwoAccountApi()

    def route(self, raw_path):
        status, kind, body = super().route(raw_path)
        if raw_path.split("?", 1)[0] == "/app/":
            body = body.replace(b'data-kalillac-spaces="on"', b'data-kalillac-spaces="on" data-kalillac-files="on"', 1)
            assert b'data-kalillac-files="on"' in body
        return status, kind, body


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    chrome = require_browser_and_build()
    profile = tmp_path_factory.mktemp("protected-state")
    site = SpacesSite()
    with site:
        with browser_page(chrome, profile, DESKTOP, False) as (dt, session):
            yield dt, site
    shutil.rmtree(profile, ignore_errors=True)


@pytest.fixture
def windows(browser):
    dt, site = browser
    site.api.reset(display_name="named", security=True)
    site.files_mark = False
    dt.call("Storage.clearCookies", {})
    opened = []

    def open_window(**kwargs):
        window = new_window(dt, site, **kwargs)
        opened.append(window)
        return window
    yield open_window, site
    for window in opened:
        assert window.eval("return localStorage.length + sessionStorage.length;") == 0
        assert window.eval("return (await indexedDB.databases()).length;") == 0
        assert window.eval("return document.cookie;") == ""
        assert window.page_errors() == []
        dt.call("Target.closeTarget", {"targetId": window.target})


# --- what a person could read in a window --------------------------------------------------------------------------
FIND_ALICE = """(() => {
  const values = [...document.querySelectorAll('input, textarea')].map((e) => e.value);
  const labels = [...document.querySelectorAll('[title], [aria-label], a[download]')].flatMap(
    (e) => [e.getAttribute('title') || '', e.getAttribute('aria-label') || '', e.getAttribute('download') || '']);
  const dialogs = [...document.querySelectorAll('dialog')].map((d) => d.textContent);
  const found = [];
  for (const text of [document.title, document.body.textContent, document.body.innerText, ...values, ...labels, ...dialogs]) {
    let at = text.toLowerCase().indexOf('zephyr');
    if (at < 0) at = text.indexOf('Alice Private');
    if (at >= 0) found.push(text.slice(Math.max(0, at - 45), at + 45).replace(/\\s+/g, ' ').trim());
  }
  return [...new Set(found)];
})()"""


def alice_seen(window):
    """Excerpts of everything of Alice's a person could read in the window (empty: nothing)."""
    for _ in range(60):
        try:
            return window.eval(f"return {FIND_ALICE};")
        except RuntimeError:            # Between two documents (a page being replaced): look again.
            time.sleep(0.1)
    raise AssertionError("the window never settled on a document")


def observe(window):
    for _ in range(60):
        try:
            return {"alice": window.eval(f"return {FIND_ALICE};"),
                    "greeting": window.greeting(),
                    "space_bar": window.eval("const n = document.getElementById('space-bar-name'); return n ? n.textContent : null;"),
                    "visible": window.eval("return document.visibilityState;")}
        except RuntimeError:
            time.sleep(0.1)
    raise AssertionError("the window never settled on a document")


def wait_alice_gone(window, timeout=10):
    window.wait_for(f"{FIND_ALICE}.length === 0", timeout)


def shown(window, text, timeout=10):
    window.wait_for(f"document.body.innerText.includes({json.dumps(text)})", timeout)


def after_switch(a, *held):
    """What window A shows once it has had every chance to settle on Bob, and once anything held is released."""
    try:
        wait_greeting(a, HI_BOB)
    except AssertionError:
        pass                                            # Recorded below.
    before = observe(a)
    for gate in held:
        gate.release()
    settle(a, 1.2)
    return before, observe(a)


def assert_bob_only(before, after):
    assert before["alice"] == [] and after["alice"] == [], {"before release": before, "after release": after}
    assert after["greeting"] == {"hidden": False, "text": HI_BOB}, after
    assert before["visible"] == after["visible"] == "visible"


def open_alice_conversation(window):
    """Alice's saved conversation, by the account pages' way back (/app/?space=…&conversation=…)."""
    window.open(ALICE_LINK, ready=COMPOSER)
    shown(window, A["messages"][1]["content"])
    window.wait_for(f"document.getElementById('space-bar-name').textContent === {json.dumps(A['space']['name'])}")


def open_chat(window):
    window.open("/app/", ready=COMPOSER)
    wait_greeting(window, HI_ALICE)


def open_spaces(window):
    window.wait_for("document.getElementById('spaces-btn')")
    window.click_selector("#spaces-btn")
    window.wait_for("document.getElementById('spaces-dialog').open")


def choose(window, text):
    """Press the Spaces dialog's item named `text`."""
    found = f"[...document.querySelectorAll('#spaces-dialog button')].find((b) => b.textContent.includes({json.dumps(text)}))"
    window.wait_for(f"!!{found}")
    window.eval(f"{found}.click(); return true;")


def switch_to_bob(b):
    # From the account page as it is now (it re-reads its own session whenever it hears a notice).
    b.open("/account", ready="document.querySelector('[data-testid=\"account-tab-security\"]')")
    sign_out(b)
    sign_in(b, BOB)


def notify(rogue):
    """The generic notice, from a page that changed nothing (the server still names whoever it named)."""
    rogue.eval("new BroadcastChannel('kalillac-account').postMessage('auth-changed'); return true;")


def requests_for(window, path):
    return len([f for f in window.fetches() if f["url"].split("?")[0] == path])


def composer(window):
    return window.eval("return document.getElementById('composer-input').value;")


def attach(window, filename, content="private"):
    """Choose a file in the chat's file chooser, as a person picking one would."""
    window.wait_for("document.getElementById('attach-input')")
    window.eval(f"""const input = document.getElementById('attach-input');
      const data = new DataTransfer();
      data.items.add(new File([{json.dumps(content)}], {json.dumps(filename)}, {{type: 'application/pdf'}}));
      input.files = data.files;
      input.dispatchEvent(new Event('change', {{bubbles: true}}));
      return true;""")


def send(window, text):
    window.type_into("#composer-input", text)
    window.click_selector("#send-btn")


def two_windows(open_window, *, chat_scripts=(FETCH_RECORDER, LISTENER)):
    b = open_window()
    sign_in(b, ALICE)
    a = open_window(scripts=chat_scripts)
    return a, b


def rogue_window(open_window):
    rogue = open_window(scripts=(FETCH_RECORDER,))
    rogue.open("/privacy", ready="document.querySelector('main')")
    return rogue


# --- Codex's two confirmed failures ----------------------------------------------------------------------------------
def test_codex_a_held_saved_conversation_never_reaches_the_next_account(windows):
    """Window A opens Alice's saved conversation; its answer is held. B signs Alice out and Bob in; A shows Bob's
    greeting. Releasing Alice's answer must not show her messages or her Space's name in A."""
    open_window, site = windows
    a, b = two_windows(open_window)
    open_chat(a)
    held = site.api.hold("GET", CONVERSATION_PATH, response=conversation_answer(A))
    open_spaces(a)
    choose(a, A["space"]["name"])
    choose(a, A["conversation"]["title"])
    assert held.arrived.wait(10)
    assert a.visible() and b.visible()
    switch_to_bob(b)
    before, after = after_switch(a, held)
    assert_bob_only(before, after)


def test_codex_b_a_displayed_saved_conversation_leaves_when_the_account_changes(windows):
    """Window A shows Alice's saved conversation; B signs Alice out and Bob in: A must stop showing it."""
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    assert a.visible() and b.visible()
    sign_out(b)
    signed_out = observe(a)
    sign_in(b, BOB)
    before, after = after_switch(a)
    assert signed_out["alice"] == [], signed_out             # Withdrawn at the sign-out already.
    assert_bob_only(before, after)


# --- delayed answers of every kind -----------------------------------------------------------------------------------
def test_a_held_conversation_opened_from_the_address_never_reaches_the_next_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    held = site.api.hold("GET", CONVERSATION_PATH, response=conversation_answer(A))
    a.open(ALICE_LINK, ready=COMPOSER)
    assert held.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, held))


def test_delayed_space_details_never_show_the_name_or_the_instructions(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    # The Space itself, asked when the address names it.
    held = site.api.hold("GET", SPACE_PATH, response=(200, {"space": A["space"]}, {}))
    a.open(ALICE_LINK, ready=COMPOSER)
    assert held.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, held))
    # Its instructions, asked when they are opened for editing.
    sign_out(b)
    sign_in(b, ALICE)
    open_chat(a)
    open_spaces(a)
    choose(a, A["space"]["name"])
    held = site.api.hold("GET", SPACE_PATH, response=(200, {"space": A["space"]}, {}))
    choose(a, "Instructions")
    assert held.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, held))


def test_delayed_lists_never_show_space_names_or_conversation_titles(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_chat(a)
    alice_list = (200, {"spaces": [{"id": A["space"]["id"], "name": A["space"]["name"], "conversation_count": 1}],
                        "next_cursor": None}, {})
    held = site.api.hold("GET", "/api/spaces", response=alice_list)
    open_spaces(a)
    assert held.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, held))
    # The conversations of a Space.
    sign_out(b)
    sign_in(b, ALICE)
    open_chat(a)
    titles = (200, {"conversations": [{"id": A["conversation"]["id"], "title": A["conversation"]["title"],
                                       "message_count": 2}], "next_cursor": None}, {})
    held = site.api.hold("GET", f"{SPACE_PATH}/conversations", response=titles)
    open_spaces(a)
    choose(a, A["space"]["name"])
    assert held.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, held))


def test_pending_and_shown_file_information_never_reaches_the_next_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    # Files shown with a saved conversation (attached and made) leave with it.
    open_alice_conversation(a)
    assert "alice-zephyr-summary.docx" in a.eval("return document.body.innerText;")
    # An upload whose answer is still on its way.
    held = site.api.hold("POST", "/api/files", response=(201, {"file": ALICE_UPLOAD}, {}))
    attach(a, "alice-zephyr-upload.pdf")
    assert held.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, held))
    assert a.eval("return document.querySelectorAll('#attachments li').length;") == 0


def test_a_pending_saved_reply_never_lands_and_nothing_is_sent_again(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    reply = saved_exchange(A["conversation"], "Next Zephyr question", "Alice saved reply about Zephyr")
    held = site.api.hold("POST", CONVERSATION_PATH + "/messages", response=(200, reply, {}))
    send(a, "Next Zephyr question")
    assert held.arrived.wait(10)
    switch_to_bob(b)
    before, after = after_switch(a, held)
    settle(a, 1.0)
    assert_bob_only(before, after)
    # Nothing was sent again, saved, or retried on Bob's behalf, and nothing of the message is left to send.
    assert [s for s in site.api.sent if s[0] == BOB["email"]] == []
    assert composer(a) == ""


def test_a_pending_temporary_reply_never_lands_in_the_next_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_chat(a)
    held = site.api.hold("POST", "/api/chat", response=(200, {"reply": "Alice temporary answer about Zephyr",
                                                                "session_id": "alice-session"}, {}))
    send(a, "Alice temporary Zephyr question")
    assert held.arrived.wait(10)
    switch_to_bob(b)
    before, after = after_switch(a, held)
    settle(a, 1.0)
    assert_bob_only(before, after)
    assert [s for s in site.api.sent if s[0] == BOB["email"]] == []


# --- account changes of every kind -------------------------------------------------------------------------------------
def test_rapid_sign_out_and_in_ends_on_the_server_answer_with_nothing_of_alice(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    sign_out(b)
    sign_in(b, BOB)
    sign_out(b)
    sign_in(b, BOB)
    assert_bob_only(*after_switch(a))


@pytest.mark.parametrize("change", ["sign-out-everywhere", "account-deletion"])
def test_signing_out_everywhere_or_deleting_the_account_withdraws_everything(windows, change):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    b.open("/account", ready="document.querySelector('[data-testid=\"account-greeting\"]')")
    open_tab(b, "security")
    # The Security section's actions appear once the server has said which it offers.
    if change == "sign-out-everywhere":
        b.wait_for("document.querySelector(\"[data-testid='button-revoke-all']\")")
        b.click_selector("[data-testid='button-revoke-all']")
    else:
        b.wait_for("document.querySelector(\"[data-testid='button-open-deletion']\")")
        b.click_selector("[data-testid='button-open-deletion']")
        b.wait_for("document.activeElement?.id === 'deletion-current-password'")
        b.type_into("#deletion-current-password", PASSWORD)
        b.click_selector("[data-testid='button-request-deletion']")
    b.wait_for("location.pathname === '/account/sign-in'")
    settle(a, 1.5)
    wait_alice_gone(a)
    seen = observe(a)
    assert seen["alice"] == [], seen
    assert seen["greeting"] == {"hidden": True, "text": ""}, seen


def test_the_same_account_confirmed_again_sees_only_what_the_server_sends_now(windows):
    """A notice that changes nothing (the server still names Alice): what A shows comes back only from fresh answers,
    and what changed on the server meanwhile is what is shown. Her draft comes back to her, unsent."""
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    asked = requests_for(a, CONVERSATION_PATH)
    newer = json.loads(json.dumps(A["messages"]))
    newer[1]["content"] = "Alice answer, edited elsewhere: Zephyr closes at 43 million"
    site.api.data[ALICE["email"]]["messages"] = newer
    rogue = rogue_window(open_window)
    held = site.api.chat_answer(hold=True)               # A's account check, held: A shows nothing of Alice meanwhile.
    notify(rogue)
    assert held.arrived.wait(10)
    wait_alice_gone(a)
    assert a.eval("return document.getElementById('composer-input').readOnly;") is True
    held.release()
    shown(a, newer[1]["content"])
    assert requests_for(a, CONVERSATION_PATH) == asked + 1   # Read again from the server, not from memory.
    assert A["messages"][1]["content"] not in a.eval("return document.body.innerText;")
    assert composer(a) == "Alice Zephyr draft"
    assert a.eval("return document.getElementById('composer-input').readOnly;") is False
    assert site.api.sent == []                               # Nothing was sent by itself.


def test_switching_to_another_account_and_back_never_brings_the_earlier_screen_back(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    switch_to_bob(b)
    assert_bob_only(*after_switch(a))
    sign_out(b)
    sign_in(b, ALICE)
    wait_greeting(a, HI_ALICE)                               # Alice is greeted again, from the server,
    settle(a, 1.0)
    seen = observe(a)
    assert [t for t in seen["alice"] if "zephyr" in t.lower()] == [], seen   # but nothing of the earlier screen returns.
    assert composer(a) == ""


@pytest.mark.parametrize("answer", ["unavailable", "malformed", "network"])
def test_when_the_account_cannot_be_established_nothing_protected_is_shown(windows, answer):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    rogue = rogue_window(open_window)
    if answer == "network":
        a.dt.call("Network.emulateNetworkConditions", {"offline": True, "latency": 0, "downloadThroughput": -1,
                                                       "uploadThroughput": -1}, a.session)
    else:
        site.api.chat_answer({"unavailable": (503, {"error": "account_unavailable"}, {}),
                              "malformed": (200, Raw("application/json", b"{not json"), {})}[answer])
    try:
        notify(rogue)
        settle(a, 1.0)
        seen = observe(a)
        assert seen["alice"] == [], seen
        a.wait_for("document.getElementById('account-check') && !document.getElementById('account-check').hidden "
                   "&& !document.getElementById('account-check-retry').hidden", 10)
        assert a.eval("return document.getElementById('composer-input').readOnly;") is True
    finally:
        if answer == "network":
            a.dt.call("Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1,
                                                           "uploadThroughput": -1}, a.session)
    # Try again: the server names Alice now; only fresh answers are shown, and her draft comes back to her.
    a.click_selector("#account-check-retry")
    shown(a, A["messages"][1]["content"])
    assert composer(a) == "Alice Zephyr draft"


def test_overlapping_answers_from_earlier_checks_never_restore_anything(windows):
    """A's first check says Alice and starts a reread of her conversation (held); a second notice's check is held with
    an answer naming Alice. Both arrive only after B has switched to Bob: neither may show anything."""
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    rogue = rogue_window(open_window)
    reread = site.api.hold("GET", CONVERSATION_PATH, response=conversation_answer(A))
    notify(rogue)
    assert reread.arrived.wait(10)
    late = site.api.chat_answer(hold=True, response=ALICE_ME)
    notify(rogue)
    assert late.arrived.wait(10)
    switch_to_bob(b)
    assert_bob_only(*after_switch(a, reread, late))


def test_drafts_and_attachments_stay_with_their_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_chat(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    site.api.hold("POST", "/api/files", response=(201, {"file": ALICE_UPLOAD}, {})).release()
    attach(a, "alice-zephyr-upload.pdf")
    a.wait_for("document.querySelectorAll('#attachments li').length === 1")
    sign_out(b)
    signed_out = observe(a)
    sign_in(b, BOB)
    before, after = after_switch(a)
    assert signed_out["alice"] == [], signed_out             # Withdrawn at once: the draft and the attachment.
    assert_bob_only(before, after)
    assert composer(a) == ""
    assert a.eval("return document.querySelectorAll('#attachments li').length;") == 0
    assert site.api.sent == []                               # Never sent, saved or carried into Bob's account.


def test_the_account_page_never_shows_an_earlier_accounts_plan_or_billing(windows):
    """The account pages too: A's dashboard asked for Alice's plan and billing (held). B signs Alice out and Bob in
    quickly (both notices at once, as from a fast sign-out and sign-in), so A goes straight from Alice to Bob. Alice's
    answers, released afterwards, must not appear on Bob's dashboard."""
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    b.open("/privacy", ready="document.querySelector('main')")
    plan = site.api.hold("GET", "/api/account/entitlements", response=entitlements(paid=True))
    billing = site.api.hold("GET", "/api/account/billing", response=(200, {"billing": ALICE_BILLING}, {}))
    a = open_window()
    a.open("/account", ready="document.querySelector('[data-testid=\"account-greeting\"]')")
    assert plan.arrived.wait(10) and billing.arrived.wait(10)
    b.eval(f"""await fetch('/api/account/logout', {{method: 'POST'}});
      await fetch('/api/account/login', {{method: 'POST', headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{email: {json.dumps(BOB['email'])}, password: {json.dumps(BOB['password'])}}})}});
      const c = new BroadcastChannel('kalillac-account');
      c.postMessage('auth-changed');
      c.postMessage('auth-changed');
      return true;""")
    a.wait_for("document.querySelector('[data-testid=\"account-greeting\"]')?.textContent === 'Hey there, Bob Current!'")
    a.wait_for("document.querySelector('[data-testid=\"account-plan\"]')?.textContent.includes('Free')")
    plan.release()
    billing.release()
    settle(a, 1.2)
    shown = a.eval("return document.body.innerText;")
    assert "Kalillac Premium" not in a.eval("return document.querySelector('[data-testid=\"account-plan\"]').textContent;")
    assert "2031" not in shown and "Alice" not in shown, shown[:400]


# --- navigation and visibility --------------------------------------------------------------------------------------
def test_back_and_forward_never_bring_back_an_earlier_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    a.open("/privacy", ready="document.querySelector('main')")
    switch_to_bob(b)
    a.eval("history.back(); return true;")
    a.wait_for("location.pathname === '/app/' && document.getElementById('composer-input')")
    assert_bob_only(*after_switch(a))
    a.eval("history.forward(); return true;")
    a.wait_for("location.pathname === '/privacy'")
    a.eval("history.back(); return true;")
    a.wait_for("location.pathname === '/app/' && document.getElementById('composer-input')")
    settle(a, 1.0)
    assert alice_seen(a) == []


def test_a_page_coming_back_from_the_back_forward_cache_asks_before_showing_anything(windows, record_property):
    """A browser without the notice: A leaves Alice's conversation for another page (the browser may keep A's copy in
    its back/forward cache), B switches to Bob, A goes back. Whether the browser restores the cached copy (recorded)
    or loads the page again, nothing of Alice's is shown, and A ends on Bob."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=(NO_CHANNEL, FETCH_RECORDER))
    open_alice_conversation(a)
    a.eval("window.__sameDocument = true; return true;")
    a.open("/privacy", ready="document.querySelector('main')")
    switch_to_bob(b)
    a.eval("history.back(); return true;")
    a.wait_for("location.pathname === '/app/' && document.getElementById('composer-input')")
    record_property("restored_from_back_forward_cache", a.try_eval("return window.__sameDocument === true;") is True)
    # When the browser did not use its cache, the reasons it gives (Page.backForwardCacheNotUsed), for the record.
    reasons = [r.get("reason") for e in list(a.dt.events) if e.get("sessionId") == a.session
               and e.get("method") == "Page.backForwardCacheNotUsed" for r in e["params"].get("notRestoredExplanations", [])]
    record_property("back_forward_cache_not_used_because", ",".join(reasons))
    assert_bob_only(*after_switch(a))


def test_without_broadcastchannel_a_return_to_view_withdraws_an_earlier_account(windows):
    """A browser without BroadcastChannel hears nothing; its return to view (emulated: the page's visibility is
    reported hidden, then visible) asks the server and withdraws what belonged to Alice."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=(NO_CHANNEL, FETCH_RECORDER))
    open_alice_conversation(a)
    switch_to_bob(b)
    a.eval("""let state = 'hidden';
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => state});
      document.dispatchEvent(new Event('visibilitychange'));
      state = 'visible';
      document.dispatchEvent(new Event('visibilitychange'));
      return true;""")
    assert_bob_only(*after_switch(a))


def test_the_notice_is_only_the_generic_word(windows):
    open_window, site = windows
    a, b = two_windows(open_window)
    open_alice_conversation(a)
    listener = rogue_window(open_window)
    listener.eval("window.__heard = []; new BroadcastChannel('kalillac-account').addEventListener('message', (e) => window.__heard.push(e.data)); return true;")
    switch_to_bob(b)
    assert_bob_only(*after_switch(a))
    settle(listener)
    assert listener.eval("return window.__heard;") == [SIGNAL, SIGNAL]


# --- returning to a page: fail closed (Phase 4C.2 final fail-closed correction) -------------------------------------
# A browser without the notice learns of a change only when the page comes back into view (emulated: its visibility
# is reported hidden, then visible). What Alice owned must not be shown while that check is pending, nor after it
# fails; only the server naming Alice again brings it back. "Shown" here is what a person can see or reach: the
# rendered text, and the values and labels of rendered elements (a covered page keeps its content, unrendered).
SHOWN_MARKS = ("zephyr", "alice private", "2031")
FIND_SHOWN = """(() => {
  const rendered = (e) => !e.checkVisibility || e.checkVisibility({visibilityProperty: true});
  const values = [...document.querySelectorAll('input, textarea')].filter(rendered).map((e) => e.value);
  const labels = [...document.querySelectorAll('[title], [aria-label], a[download]')].filter(rendered).flatMap(
    (e) => [e.getAttribute('title') || '', e.getAttribute('aria-label') || '', e.getAttribute('download') || '']);
  const found = [];
  for (const text of [document.title, document.body.innerText, ...values, ...labels]) {
    const low = text.toLowerCase();
    for (const mark of MARKS) {
      const at = low.indexOf(mark);
      if (at >= 0) found.push(text.slice(Math.max(0, at - 40), at + 40).replace(/\\s+/g, ' ').trim());
    }
  }
  return [...new Set(found)];
})()""".replace("MARKS", json.dumps(list(SHOWN_MARKS)))


def alice_shown(window):
    for _ in range(60):
        try:
            return window.eval(f"return {FIND_SHOWN};")
        except RuntimeError:
            time.sleep(0.1)
    raise AssertionError("the window never settled on a document")


def return_to_view(window):
    window.eval("""let state = 'hidden';
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => state});
      document.dispatchEvent(new Event('visibilitychange'));
      state = 'visible';
      document.dispatchEvent(new Event('visibilitychange'));
      return true;""")


FAILED_ME = {"unavailable": (503, {"error": "account_unavailable"}, {}),
             "malformed": (200, Raw("application/json", b"{not json"), {}),
             "no-id": (200, {"user": {"email": BOB["email"], "created_at": "2026-03-14T09:30:00+00:00"}}, {})}


def offline(window, on):
    window.dt.call("Network.emulateNetworkConditions", {"offline": on, "latency": 0, "downloadThroughput": -1,
                                                        "uploadThroughput": -1}, window.session)


def chat_without_channel(open_window):
    a, b = two_windows(open_window, chat_scripts=(NO_CHANNEL, FETCH_RECORDER))
    open_alice_conversation(a)
    a.type_into("#composer-input", "Alice Zephyr draft")
    return a, b


def withheld_with_retry(a):
    a.wait_for("!document.getElementById('account-check').hidden && !document.getElementById('account-check-retry').hidden")
    assert a.eval("return document.getElementById('composer-input').readOnly;") is True


def test_returning_while_the_check_is_pending_shows_nothing_of_the_earlier_account(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    switch_to_bob(b)
    held = site.api.chat_answer(hold=True)
    return_to_view(a)
    assert held.arrived.wait(10)
    pending = alice_shown(a)
    held.release()
    before, after = after_switch(a)
    assert pending == [], pending                            # Nothing while the server had not answered.
    assert_bob_only(before, after)


@pytest.mark.parametrize("answer", ["unauthorized", "unavailable", "network", "malformed", "no-id"])
def test_a_failed_check_on_return_after_a_change_leaves_nothing_of_the_earlier_account(windows, answer):
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    if answer == "unauthorized":
        sign_out(b)                                          # Signed out elsewhere: the server answers 401.
    else:
        switch_to_bob(b)
    if answer == "network":
        offline(a, True)
    elif answer in FAILED_ME:
        site.api.chat_answer(FAILED_ME[answer])
    try:
        return_to_view(a)
        settle(a, 1.2)
        seen = observe(a)
        assert seen["alice"] == [] and alice_shown(a) == [], seen
        if answer == "unauthorized":
            assert seen["greeting"] == {"hidden": True, "text": ""}, seen
        else:
            withheld_with_retry(a)
    finally:
        if answer == "network":
            offline(a, False)
    if answer != "unauthorized":
        # Try again: the server now names Bob. Nothing of Alice's comes back.
        a.click_selector("#account-check-retry")
        assert_bob_only(*after_switch(a))
        assert composer(a) == ""
    assert site.api.sent == []


def test_after_a_failed_check_the_original_account_gets_its_content_back(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    site.api.chat_answer(FAILED_ME["unavailable"])
    return_to_view(a)
    withheld_with_retry(a)
    assert alice_seen(a) == []                               # Off the page, not merely hidden.
    a.click_selector("#account-check-retry")
    shown(a, A["messages"][1]["content"])                    # Read again from the server, for Alice.
    assert composer(a) == "Alice Zephyr draft"
    assert site.api.sent == []


def test_a_return_confirmed_for_the_same_account_shows_everything_again(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    return_to_view(a)
    shown(a, A["messages"][1]["content"])
    a.wait_for("document.getElementById('account-check').hidden")
    assert composer(a) == "Alice Zephyr draft"
    assert a.eval("return document.getElementById('composer-input').readOnly;") is False
    assert site.api.sent == []


# The account pages, in a browser without the notice.
ACCOUNT_READY = "document.querySelector('[data-testid=\"account-greeting\"]')"
BOB_ON_ACCOUNT_PAGE = "document.querySelector('[data-testid=\"account-greeting\"]')?.textContent === 'Hey there, Bob Current!'"


def account_page_without_channel(open_window):
    b = open_window()
    sign_in(b, ALICE)
    a = open_window(scripts=(NO_CHANNEL, FETCH_RECORDER))
    a.open("/account", ready=ACCOUNT_READY)
    a.wait_for("document.body.innerText.includes('2031')")   # Alice's renewal date: her billing is shown.
    return a, b


def test_the_account_page_shows_nothing_while_its_check_on_return_is_pending(windows):
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    switch_to_bob(b)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    pending = alice_shown(a)
    held.release()
    a.wait_for(BOB_ON_ACCOUNT_PAGE)
    settle(a, 1.0)
    assert pending == [], pending
    assert alice_shown(a) == []


@pytest.mark.parametrize("answer", ["unauthorized", "unavailable", "network", "malformed"])
def test_a_failed_check_on_return_leaves_the_account_page_neutral_and_recoverable(windows, answer):
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    if answer == "unauthorized":
        sign_out(b)
    else:
        switch_to_bob(b)
    if answer == "network":
        offline(a, True)
    elif answer in FAILED_ME:
        site.api.hold("GET", "/api/account/me", response=FAILED_ME[answer]).release()
    try:
        return_to_view(a)
        settle(a, 1.2)
        assert alice_shown(a) == []
        if answer == "unauthorized":
            a.wait_for("location.pathname === '/account/sign-in'")
        else:
            a.wait_for("document.querySelector('[data-testid=\"account-unreachable\"]')")
    finally:
        if answer == "network":
            offline(a, False)
    if answer != "unauthorized":
        a.eval("[...document.querySelectorAll('[data-testid=\"account-unreachable\"] button')]"
               ".find((b) => b.textContent.trim() === 'Try again').click(); return true;")
        a.wait_for(BOB_ON_ACCOUNT_PAGE)
        settle(a, 1.0)
        assert alice_shown(a) == []


def test_a_return_confirmed_for_the_same_account_keeps_the_account_page(windows):
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    return_to_view(a)
    settle(a, 0.8)
    a.wait_for("document.body.innerText.includes('2031')")
    assert a.eval("return document.querySelector('[data-testid=\"account-greeting\"]').textContent;") == HI_ALICE


# --- only the latest account check decides (Phase 4C.2 response-ordering correction) --------------------------------
# The independent acceptance review's reproductions, on 2ee9d2d. A browser without the notice; window A shows Alice's
# saved Space conversation and an unsent draft. Checks overlap (two returns to view, Try again and a return, a
# restoration and a return) and their answers are held and released in a chosen order. An answer to any question
# but the latest must change nothing, whenever it arrives and whatever it says; a latest answer that could not
# establish the account leaves nothing of an account on the page. Nothing here depends on timing: every answer is
# released by the test.
def chat_state(a):
    return a.eval("""return {
      covered: document.documentElement.getAttribute('data-account-check'),
      readOnly: document.getElementById('composer-input').readOnly,
      draft: document.getElementById('composer-input').value,
      spaceBarHidden: document.getElementById('space-bar').hidden,
      retry: !document.getElementById('account-check').hidden && !document.getElementById('account-check-retry').hidden,
      path: location.pathname + location.search};""")


def nothing_of_alice_and_locked(a, when):
    """While the latest check is unanswered: nothing of Alice's rendered or reachable, and the composer locked."""
    state = chat_state(a)
    assert alice_shown(a) == [], (when, alice_shown(a), state)
    assert state["readOnly"] is True, (when, state)
    assert state["path"].startswith("/app/?space="), (when, state)      # Still this page: not replaced, not restored.


def watch_for_alice(a, seconds=1.5):
    """Everything of Alice's shown at any moment of the next `seconds` (not only at their end)."""
    seen, deadline = [], time.monotonic() + seconds
    while time.monotonic() < deadline:
        seen.extend(x for x in alice_shown(a) if x not in seen)
        time.sleep(0.05)
    return seen


@pytest.mark.parametrize("newer", ["another-account", "unavailable", "unauthorized", "malformed"])
def test_an_earlier_answer_never_uncovers_while_a_newer_check_is_pending(windows, newer):
    """The first return's check is answered "Alice" late. Meanwhile B switched to Bob and A returned to view again:
    a newer check is pending. The earlier answer must not uncover anything; then the newer answer alone decides,
    including when it fails (the review's A-2: Alice's content stayed on screen after a 503)."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    older = site.api.chat_answer(hold=True, response=ALICE_ME)
    return_to_view(a)
    assert older.arrived.wait(10)
    if newer == "unauthorized":
        sign_out(b)
    else:
        switch_to_bob(b)
    latest = site.api.chat_answer(hold=True, response=FAILED_ME.get(newer))
    return_to_view(a)
    assert latest.arrived.wait(10)
    nothing_of_alice_and_locked(a, "both pending")
    older.release()
    seen = watch_for_alice(a)
    assert seen == [], seen
    nothing_of_alice_and_locked(a, "the earlier answer arrived")
    latest.release()
    if newer == "another-account":
        assert_bob_only(*after_switch(a))
    elif newer == "unauthorized":
        settle(a, 1.2)
        seen = observe(a)
        assert seen["alice"] == [] and seen["greeting"] == {"hidden": True, "text": ""}, seen
    else:
        withheld_with_retry(a)
        assert alice_seen(a) == []                           # Off the page, not merely covered.
        settle(a, 0.8)
        assert alice_seen(a) == [] and chat_state(a)["retry"] is True
        a.click_selector("#account-check-retry")             # The server now names Bob.
        assert_bob_only(*after_switch(a))
    assert composer(a) == ""
    assert site.api.sent == []


def test_answers_in_the_reverse_order_leave_nothing_of_the_earlier_account(windows):
    """The newer answer (Bob) first, then the earlier one (Alice): the earlier one changes nothing."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    older = site.api.chat_answer(hold=True, response=ALICE_ME)
    return_to_view(a)
    assert older.arrived.wait(10)
    switch_to_bob(b)
    latest = site.api.chat_answer(hold=True)
    return_to_view(a)
    assert latest.arrived.wait(10)
    latest.release()
    before, _ = after_switch(a)
    older.release()
    seen = watch_for_alice(a, 1.0)
    assert seen == [], seen
    assert_bob_only(before, observe(a))
    assert site.api.sent == []


def test_three_overlapping_checks_follow_only_the_last(windows):
    """Three returns to view: two checks answered "Alice" late (in either order), then one after the switch."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    first = site.api.chat_answer(hold=True, response=ALICE_ME)
    return_to_view(a)
    assert first.arrived.wait(10)
    second = site.api.chat_answer(hold=True, response=ALICE_ME)
    return_to_view(a)
    assert second.arrived.wait(10)
    switch_to_bob(b)
    third = site.api.chat_answer(hold=True)
    return_to_view(a)
    assert third.arrived.wait(10)
    second.release()
    assert watch_for_alice(a, 1.0) == []
    nothing_of_alice_and_locked(a, "the second answer arrived")
    first.release()
    assert watch_for_alice(a, 1.0) == []
    nothing_of_alice_and_locked(a, "the first answer arrived")
    third.release()
    assert_bob_only(*after_switch(a))
    assert site.api.sent == []


def test_overlapping_checks_for_the_same_account_restore_only_from_the_latest(windows):
    """Same-account recovery stays safe: nothing comes back from the earlier answer; the latest one, naming the same
    account, shows everything again, with the draft, unsent."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    older = site.api.chat_answer(hold=True, response=ALICE_ME)
    return_to_view(a)
    assert older.arrived.wait(10)
    latest = site.api.chat_answer(hold=True, response=ALICE_ME)
    return_to_view(a)
    assert latest.arrived.wait(10)
    older.release()
    assert watch_for_alice(a, 1.0) == []
    nothing_of_alice_and_locked(a, "the earlier answer arrived")
    latest.release()
    shown(a, A["messages"][1]["content"])
    a.wait_for("document.getElementById('account-check').hidden && !document.getElementById('composer-input').readOnly")
    assert chat_state(a)["covered"] is None
    assert composer(a) == "Alice Zephyr draft"
    assert a.eval("return document.getElementById('space-bar-name').textContent;") == A["space"]["name"]
    assert site.api.sent == []


def test_try_again_is_superseded_by_a_newer_check(windows):
    """Withheld after a failed check. Try again is answered "Alice" late; meanwhile B switched to Bob and A returned
    to view (a newer check). The Try again answer must give nothing back: not the draft, not the composer."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    site.api.chat_answer(FAILED_ME["unavailable"])
    return_to_view(a)
    withheld_with_retry(a)
    older = site.api.chat_answer(hold=True, response=ALICE_ME)
    a.click_selector("#account-check-retry")
    assert older.arrived.wait(10)
    switch_to_bob(b)
    latest = site.api.chat_answer(hold=True)
    return_to_view(a)
    assert latest.arrived.wait(10)
    older.release()
    assert watch_for_alice(a) == []
    assert alice_seen(a) == [] and composer(a) == ""
    assert a.eval("return document.getElementById('composer-input').readOnly;") is True
    latest.release()
    assert_bob_only(*after_switch(a))
    assert composer(a) == "" and site.api.sent == []


@pytest.mark.parametrize("newer", ["another-account", "same-account"])
def test_a_delayed_restoration_never_overrides_a_newer_check(windows, newer):
    """Try again names Alice and starts reading her Space and conversation again; those answers (given as they were
    before any change) are delayed. A returns to view: a newer check. The delayed restoration must restore nothing.
    If the newer answer names Bob, nothing of Alice's is ever shown; if it names Alice, her conversation comes back
    from a new reading that the newer answer started."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    site.api.chat_answer(FAILED_ME["unavailable"])
    return_to_view(a)
    withheld_with_retry(a)
    space = site.api.hold("GET", SPACE_PATH, response=(200, {"space": A["space"]}, {}))
    conversation = site.api.hold("GET", CONVERSATION_PATH, response=conversation_answer(A))
    site.api.chat_answer(response=ALICE_ME)
    a.click_selector("#account-check-retry")
    assert space.arrived.wait(10)                            # The restoration is under way.
    if newer == "another-account":
        switch_to_bob(b)
    # Every further check of the chat is held, so nothing but the delayed restoration can act meanwhile.
    held = [site.api.chat_answer(hold=True) for _ in range(3)]
    return_to_view(a)
    assert held[0].arrived.wait(10)
    space.release()
    seen = watch_for_alice(a, 2.0)
    conversation.release()                                   # Whether or not it was asked for: nothing may land.
    seen += watch_for_alice(a, 1.0)
    assert seen == [], seen
    assert alice_seen(a) == [] and composer(a) == ""
    assert a.eval("return document.getElementById('composer-input').readOnly;") is True
    for gate in held:
        gate.release()
    if newer == "another-account":
        assert_bob_only(*after_switch(a))
        assert composer(a) == ""
    else:
        shown(a, A["messages"][1]["content"])                # Read again, for the latest answer.
        a.wait_for("!document.getElementById('composer-input').readOnly")
        assert composer(a) == "Alice Zephyr draft"
    assert site.api.sent == []


def test_a_failed_check_asked_without_a_cover_withholds_too(windows):
    """A check that is not a return to view (leaving the Space shows the empty workspace, which asks who is signed
    in) and cannot be answered: nothing of the account stays; the same account gets its draft back with Try again."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    site.api.chat_answer(FAILED_ME["unavailable"])
    a.click_selector("#space-leave")
    withheld_with_retry(a)
    assert alice_seen(a) == [] and composer(a) == ""
    a.click_selector("#account-check-retry")
    wait_greeting(a, HI_ALICE)
    a.wait_for("!document.getElementById('composer-input').readOnly")
    assert composer(a) == "Alice Zephyr draft"
    assert site.api.sent == []


# --- account dialogs and actions during the account check (Phase 4C.2 dialog correction) ----------------------------
# The review's reproductions on 2ee9d2d: the account page was covered while it confirmed the account, but an open
# native dialog stayed in the browser's top layer: visible, focused, in the accessibility tree, and its Save or
# Delete sent a request under whoever was signed in by then. Here, in a browser without the notice, window A opens
# a dialog as Alice, B switches to Bob, and A returns to view with its check held.
PROFILE_DIALOG = "document.querySelector('[data-testid=\"profile-dialog\"]')"
DELETE_DIALOG = "document.querySelector('[data-testid=\"dialog-delete-file\"]')"
UNCOVERED = "document.documentElement.getAttribute('data-account-check') === null"
ALICE_FILE = {"id": "aliceStoredZephyr00001", "filename": "alice-zephyr-plan.pptx", "media_type": "x", "size": 186_257,
              "origin": "generated", "created_at": "2026-11-10T09:00:00+00:00",
              "expires_at": "2026-12-10T09:00:00+00:00", "parent_id": None, "available": True}
BOB_FILE = {**ALICE_FILE, "id": "bobStoredGarden0000001", "filename": "bob-garden-plan.pdf"}
DIALOG_STATE = """(() => {
  const rendered = (e) => !!e && e.checkVisibility({visibilityProperty: true});
  const active = document.activeElement;
  return {
    covered: document.documentElement.getAttribute('data-account-check'),
    open: [...document.querySelectorAll('dialog')].filter((d) => d.open).length,
    modal: document.querySelectorAll('dialog:modal').length,
    rendered: [...document.querySelectorAll('dialog, dialog *')].filter(rendered).length,
    values: [...document.querySelectorAll('dialog input')].map((i) => i.value),
    text: [...document.querySelectorAll('dialog')].map((d) => d.textContent).join(' '),
    active: active ? (active.dataset.testid || active.className || active.tagName) : null,
    activeInCovered: !!(active && active.closest('.acct-body, .premium-status, dialog')),
  };
})()"""


def dialog_state(window):
    return window.eval(f"return {DIALOG_STATE};")


def accessibility_texts(window):
    """Every name, value and description the browser exposes to assistive technology, lower case."""
    window.dt.call("Accessibility.enable", {}, window.session)
    tree = window.dt.call("Accessibility.getFullAXTree", {}, window.session)
    texts = []
    for node in tree.get("nodes", []):
        if node.get("ignored"):
            continue
        role = str((node.get("role") or {}).get("value", ""))
        for key in ("name", "value", "description"):
            text = str((node.get(key) or {}).get("value", ""))
            if text:
                texts.append((role, text.lower()))
    return texts


def exposed(window, *needles):
    return [(role, text) for role, text in accessibility_texts(window) if any(n in text for n in needles)]


def account_requests(site, start):
    """Requests the server received since `start`, other than the session question itself."""
    return [(c["method"], c["path"]) for c in site.api.calls[start:] if c["path"] != "/api/account/me"]


def tab_stops(window, presses=12):
    """Where focus lands on each press of Tab (real key events)."""
    stops = []
    for _ in range(presses):
        window.key("Tab", "Tab", 9)
        stops.append(window.eval("""const e = document.activeElement;
          return {inCovered: !!(e && e.closest('.acct-body, .premium-status, dialog')),
                  what: e ? (e.dataset.testid || e.className || e.tagName) : null};"""))
    return stops


def open_profile_dialog(a):
    a.click_selector("[data-testid='button-update-profile']")
    a.wait_for(f"{PROFILE_DIALOG}.open && document.activeElement === document.querySelector('[data-testid=\"input-display-name\"]')")


def type_name(a, value):
    a.eval("const i = document.querySelector('[data-testid=\"input-display-name\"]'); i.focus(); i.select(); return true;")
    a.dt.call("Input.insertText", {"text": value}, a.session)


def check_pending(a):
    a.wait_for("document.documentElement.getAttribute('data-account-check') === 'pending'")


def assert_withdrawn(a, site, start, *private):
    """While the account is being confirmed: no dialog is open, rendered, focused or exposed; nothing private is
    shown or announced; focus is on nothing covered; and nothing was sent."""
    state = dialog_state(a)
    assert state["open"] == 0 and state["modal"] == 0 and state["rendered"] == 0, state
    assert state["covered"] == "pending" and state["activeInCovered"] is False, state
    assert all(value == "" for value in state["values"]), state
    assert alice_shown(a) == []
    assert exposed(a, "alice", "zephyr", "update your profile", "permanently delete", *private) == []
    assert account_requests(site, start) == []


def test_an_open_profile_dialog_is_withdrawn_while_the_account_is_confirmed(windows):
    """The review's reproduction (Codex's Finding B). Alice's dialog, with a name typed and not saved, must be gone
    the moment the check begins; the keyboard, a real click where Save was, and Save and Suggest pressed by script
    (so regardless of what is visible) must send nothing; and Bob's page never shows what Alice typed."""
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    open_profile_dialog(a)
    type_name(a, "Zephyr Typed Name")
    spot = a.eval("const r = document.querySelector('[data-testid=\"button-save-profile\"]').getBoundingClientRect();"
                  " return {x: r.left + r.width / 2, y: r.top + r.height / 2};")
    switch_to_bob(b)
    start = len(site.api.calls)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    assert_withdrawn(a, site, start)
    assert dialog_state(a)["active"] == "acct-check"             # Focus rests on the status line.
    # The keyboard: text and Enter go nowhere; Tab never reaches the covered page or a dialog.
    a.dt.call("Input.insertText", {"text": "Typed While Pending"}, a.session)
    a.key("Enter", "Enter", 13, "\r")
    stops = tab_stops(a)
    assert not any(stop["inCovered"] for stop in stops), stops
    # A real click where Save was.
    for kind in ("mousePressed", "mouseReleased"):
        a.dt.call("Input.dispatchMouseEvent", {"type": kind, "x": spot["x"], "y": spot["y"], "button": "left",
                                               "clickCount": 1}, a.session)
    # Pressed by script, whatever is visible: the actions themselves refuse.
    a.eval("""document.querySelector('[data-testid="input-display-name"]').value = 'Forced Zephyr Name';
      document.querySelector('[data-testid="button-save-profile"]').click();
      document.querySelector('[data-testid="profile-dialog"] form').requestSubmit();
      document.querySelector('[data-testid="button-suggest-name"]').click();
      document.querySelector('[data-testid="button-update-profile"]').click();
      await new Promise((r) => setTimeout(r, 300));
      document.querySelector('[data-testid="input-display-name"]').value = '';
      return true;""")
    state = dialog_state(a)
    assert state["open"] == 0 and state["rendered"] == 0, state
    assert account_requests(site, start) == []
    assert a.eval("return location.pathname;") == "/account"
    held.release()
    a.wait_for(BOB_ON_ACCOUNT_PAGE)
    settle(a, 1.0)
    assert alice_seen(a) == [] and alice_shown(a) == []
    assert dialog_state(a)["open"] == 0
    # Bob's own dialog starts from Bob's name: nothing typed for Alice carried over.
    open_profile_dialog(a)
    assert a.eval("return document.querySelector('[data-testid=\"input-display-name\"]').value;") == BOB["name"]
    assert "zephyr" not in dialog_state(a)["text"].lower()
    assert [c for c in site.api.calls if c["path"].startswith("/api/account/profile")] == []


@pytest.mark.parametrize("answer", ["unauthorized", "unavailable", "network", "malformed"])
def test_a_failed_check_leaves_no_dialog_and_nothing_of_the_earlier_account(windows, answer):
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    open_profile_dialog(a)
    type_name(a, "Zephyr Typed Name")
    if answer == "unauthorized":
        sign_out(b)
    else:
        switch_to_bob(b)
    start = len(site.api.calls)
    if answer == "network":
        offline(a, True)
    elif answer in FAILED_ME:
        site.api.hold("GET", "/api/account/me", response=FAILED_ME[answer]).release()
    try:
        return_to_view(a)
        if answer == "unauthorized":
            a.wait_for("location.pathname === '/account/sign-in'")
        else:
            a.wait_for("document.querySelector('[data-testid=\"account-unreachable\"]')")
        settle(a, 0.8)
        state = dialog_state(a)
        assert state["open"] == 0 and state["rendered"] == 0 and state["covered"] is None, state
        assert alice_seen(a) == [] and alice_shown(a) == []
        assert exposed(a, "alice", "zephyr", "update your profile") == []
    finally:
        if answer == "network":
            offline(a, False)
    assert [c for c in site.api.calls[start:] if c["path"].startswith("/api/account/profile")] == []
    if answer != "unauthorized":
        a.eval("[...document.querySelectorAll('[data-testid=\"account-unreachable\"] button')]"
               ".find((b) => b.textContent.trim() === 'Try again').click(); return true;")
        a.wait_for(BOB_ON_ACCOUNT_PAGE)
        settle(a, 0.8)
        assert alice_seen(a) == [] and dialog_state(a)["open"] == 0


def test_the_same_account_confirmed_finds_its_dialog_closed_and_its_actions_working(windows):
    """Same-account recovery: the dialog was withdrawn (what was typed in it is discarded, never saved by itself);
    the page comes back as it was, focus returns to Update your profile, and a new opening starts from the saved
    name and saves normally."""
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    open_profile_dialog(a)
    type_name(a, "Zephyr Typed Name")
    start = len(site.api.calls)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    assert_withdrawn(a, site, start)
    held.release()
    a.wait_for(UNCOVERED)
    a.wait_for("document.body.innerText.includes('2031')")
    assert a.eval("return document.querySelector('[data-testid=\"account-greeting\"]').textContent;") == HI_ALICE
    a.wait_for("document.activeElement === document.querySelector('[data-testid=\"button-update-profile\"]')")
    assert dialog_state(a)["open"] == 0 and account_requests(site, start) == []
    open_profile_dialog(a)
    assert a.eval("return document.querySelector('[data-testid=\"input-display-name\"]').value;") == ALICE["name"]
    type_name(a, "Alice Renamed")
    a.key("Enter", "Enter", 13, "\r")
    a.wait_for(f"!{PROFILE_DIALOG}.open")
    assert [(c["method"], c["body"]) for c in site.api.calls if c["path"] == "/api/account/profile"] \
        == [("PUT", {"display_name": "Alice Renamed"})]


@pytest.mark.parametrize("then", ["another-account", "same-account"])
def test_answers_a_dialog_was_waiting_for_are_dropped_when_the_check_begins(windows, then):
    """A suggestion, and later a save, are on their way when an account check begins. Their answers arrive during
    the check: neither is used. No name appears from them, no "Profile updated", nothing in the next opening of the
    dialog, under either account."""
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    open_profile_dialog(a)
    suggestion = site.api.hold("GET", "/api/account/profile/suggestion", response=(200, {"suggestion": "ZephyrLate"}, {}))
    a.click_selector("[data-testid='button-suggest-name']")
    assert suggestion.arrived.wait(10)
    if then == "another-account":
        switch_to_bob(b)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    suggestion.release()
    settle(a, 0.6)
    state = dialog_state(a)
    assert state["open"] == 0 and all(value == "" for value in state["values"]), state
    assert "zephyrlate" not in state["text"].lower(), state
    held.release()
    a.wait_for(BOB_ON_ACCOUNT_PAGE if then == "another-account" else UNCOVERED)
    settle(a, 0.8)
    assert "ZephyrLate" not in a.eval("return document.body.textContent;")
    open_profile_dialog(a)
    expected = BOB["name"] if then == "another-account" else ALICE["name"]
    assert a.eval("return document.querySelector('[data-testid=\"input-display-name\"]').value;") == expected
    assert a.eval("return document.querySelector('[data-testid=\"profile-suggestion-status\"]').textContent;") == ""
    # A save on its way when a second check begins: its late answer is not used either.
    type_name(a, "Zephyr Saved Late")
    save = site.api.hold("PUT", "/api/account/profile", response=(200, {"profile": {"display_name": "Zephyr Saved Late"}}, {}))
    a.key("Enter", "Enter", 13, "\r")
    assert save.arrived.wait(10)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    save.release()
    settle(a, 0.6)
    assert dialog_state(a)["open"] == 0
    held.release()
    a.wait_for(UNCOVERED)
    settle(a, 0.8)
    text = a.eval("return document.body.textContent;")
    assert "Zephyr Saved Late" not in text and "Profile updated" not in text
    # The name shown is the one the server gives for the session (this fake keeps each account's own).
    assert a.eval("return document.querySelector('[data-testid=\"account-greeting\"]').textContent;") \
        == (HI_BOB if then == "another-account" else HI_ALICE)


def account_files_page(open_window, site):
    site.files_mark = True
    site.api.account_files = {ALICE["email"]: [dict(ALICE_FILE)], BOB["email"]: [dict(BOB_FILE)]}
    a, b = account_page_without_channel(open_window)
    a.wait_for("document.querySelector('[data-testid=\"files-list\"]')")
    open_tab(a, "files")
    a.click_selector("[data-testid='button-delete-file']")
    a.wait_for(f"{DELETE_DIALOG}.open")
    assert a.eval("return document.querySelector('[data-testid=\"dialog-delete-file-name\"]').textContent;") == ALICE_FILE["filename"]
    return a, b


def test_an_open_file_deletion_dialog_is_withdrawn_while_the_account_is_confirmed(windows):
    """The review's second reproduction: the confirmation naming Alice's file stayed open, and Tab, Enter sent a
    deletion under Bob's session. Now it is gone when the check begins; the keyboard and Delete file pressed by
    script send nothing; and Bob's page offers only Bob's file. (This fake gives each account its own files and
    refuses another account's: the frontend rule is tested here, not the server's ownership check.)"""
    open_window, site = windows
    a, b = account_files_page(open_window, site)
    switch_to_bob(b)
    start = len(site.api.calls)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    assert_withdrawn(a, site, start, "pptx")
    a.key("Tab", "Tab", 9)                                       # The review's keys: Tab, then Enter.
    assert dialog_state(a)["activeInCovered"] is False
    stops = tab_stops(a)
    assert not any(stop["inCovered"] for stop in stops), stops
    a.eval("""document.querySelector('[data-testid="button-confirm-delete-file"]').click();
      document.querySelectorAll('[data-testid="button-delete-file"]').forEach((b) => b.click());
      await new Promise((r) => setTimeout(r, 300)); return true;""")
    state = dialog_state(a)
    assert state["open"] == 0 and state["rendered"] == 0, state
    assert account_requests(site, start) == [] and site.api.file_deletes == []
    held.release()
    a.wait_for(BOB_ON_ACCOUNT_PAGE)
    a.wait_for("document.querySelector('[data-testid=\"files-list\"]')")
    settle(a, 0.8)
    assert alice_seen(a) == [] and dialog_state(a)["open"] == 0
    open_tab(a, "files")
    a.click_selector("[data-testid='button-delete-file']")
    a.wait_for(f"{DELETE_DIALOG}.open")
    assert a.eval("return document.querySelector('[data-testid=\"dialog-delete-file-name\"]').textContent;") == BOB_FILE["filename"]
    assert site.api.file_deletes == []
    assert [f["filename"] for f in site.api.account_files[ALICE["email"]]] == [ALICE_FILE["filename"]]


def test_the_same_account_confirmed_can_delete_its_file_afterwards(windows):
    open_window, site = windows
    a, b = account_files_page(open_window, site)
    start = len(site.api.calls)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    assert_withdrawn(a, site, start, "pptx")
    held.release()
    a.wait_for(UNCOVERED)
    settle(a, 0.6)
    assert dialog_state(a)["open"] == 0 and site.api.file_deletes == []
    assert a.eval("return document.querySelectorAll('[data-testid=\"file-row\"]').length;") == 1
    a.click_selector("[data-testid='button-delete-file']")       # Asked again, for the same file, deliberately.
    a.wait_for(f"{DELETE_DIALOG}.open")
    a.click_selector("[data-testid='button-confirm-delete-file']")
    a.wait_for("document.querySelector('[data-testid=\"files-empty\"]')")
    assert site.api.file_deletes == [(ALICE["email"], ALICE_FILE["id"])]


def test_no_account_action_sends_anything_while_the_account_is_confirmed(windows):
    """Every button and form of the covered dashboard, pressed and submitted by script (so whatever the style sheet
    hides): profile, billing, sign-out, sessions, password, deletion request, files. Nothing is sent and no dialog
    opens while the check is unresolved; once the same account is confirmed the actions work again."""
    open_window, site = windows
    site.files_mark = True
    site.api.account_files = {ALICE["email"]: [dict(ALICE_FILE)], BOB["email"]: [dict(BOB_FILE)]}
    a, b = account_page_without_channel(open_window)
    a.wait_for("document.querySelector('[data-testid=\"files-list\"]')")
    a.wait_for("document.querySelector('[data-testid=\"button-revoke-others\"]')")
    start = len(site.api.calls)
    held = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert held.arrived.wait(10)
    check_pending(a)
    pressed = a.eval("""const body = document.querySelector('.acct-body');
      const names = [];
      for (let round = 0; round < 2; round++) {                 // Twice: a first press may reveal further controls.
        for (const input of body.querySelectorAll('input[type="password"]')) input.value = 'a long passphrase 1234';
        for (const button of body.querySelectorAll('button')) {
          if (button.getAttribute('role') === 'tab') continue;
          names.push(button.dataset.testid || button.textContent.trim());
          button.click();
        }
        for (const form of body.querySelectorAll('form')) form.requestSubmit();
        for (const dialog of document.querySelectorAll('dialog')) {
          for (const button of dialog.querySelectorAll('button')) button.click();
          for (const form of dialog.querySelectorAll('form')) form.requestSubmit();
        }
        await new Promise((r) => setTimeout(r, 250));
      }
      return [...new Set(names)];""")
    for expected in ("button-update-profile", "button-sign-out", "button-revoke-others", "button-revoke-all",
                     "button-manage-billing", "button-delete-file", "button-open-deletion", "button-request-deletion"):
        assert expected in pressed, (expected, pressed)
    assert account_requests(site, start) == [] and site.api.file_deletes == []
    state = dialog_state(a)
    assert state["open"] == 0 and state["rendered"] == 0, state
    assert a.eval("return location.pathname;") == "/account"
    held.release()
    a.wait_for(UNCOVERED)
    settle(a, 0.6)
    assert account_requests(site, start) == []
    a.click_selector("[data-testid='button-revoke-others']")     # Confirmed for the same account: actions work.
    a.wait_for("document.body.innerText.includes('Other sessions were signed out')")
    assert account_requests(site, start) == [("POST", "/api/account/sessions/revoke-others")]


def test_overlapping_account_page_checks_follow_only_the_latest(windows):
    """The account page's own checks: the first return's answer ("Alice", late) arrives while a newer check, asked
    after B switched to Bob, is pending. It uncovers nothing; the newer answer shows Bob."""
    open_window, site = windows
    a, b = account_page_without_channel(open_window)
    older = site.api.hold("GET", "/api/account/me", response=ALICE_ME)
    return_to_view(a)
    assert older.arrived.wait(10)
    switch_to_bob(b)
    latest = site.api.hold("GET", "/api/account/me")
    return_to_view(a)
    assert latest.arrived.wait(10)
    older.release()
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        assert alice_shown(a) == []
        assert a.eval("return document.documentElement.getAttribute('data-account-check');") == "pending"
        time.sleep(0.05)
    latest.release()
    a.wait_for(BOB_ON_ACCOUNT_PAGE)
    settle(a, 0.8)
    assert alice_shown(a) == [] and alice_seen(a) == []


def test_a_notice_closes_an_open_dialog_at_once(windows):
    """With the notice (BroadcastChannel): another window's sign-in or sign-out withdraws an open dialog as the page
    hears it. A listener that runs right after the page's own finds the dialog closed, nothing typed left in it and
    nothing of the account rendered; nothing is sent from it."""
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    a = open_window()
    a.open("/account", ready=ACCOUNT_READY)
    open_profile_dialog(a)
    type_name(a, "Zephyr Typed Name")
    a.eval("""window.__atNotice = null;
      new BroadcastChannel('kalillac-account').addEventListener('message', () => {
        if (window.__atNotice) return;
        const d = document.querySelector('[data-testid="profile-dialog"]');
        window.__atNotice = {open: !!d && d.open, value: d ? d.querySelector('input').value : '',
                             modal: document.querySelectorAll('dialog:modal').length, shown: FIND_SHOWN};
      });
      return true;""".replace("FIND_SHOWN", FIND_SHOWN))
    start = len(site.api.calls)
    switch_to_bob(b)
    a.wait_for("window.__atNotice !== null")
    assert a.eval("return window.__atNotice;") == {"open": False, "value": "", "modal": 0, "shown": []}
    a.wait_for(BOB_ON_ACCOUNT_PAGE)
    settle(a, 0.8)
    assert alice_seen(a) == [] and dialog_state(a)["open"] == 0
    assert [c for c in site.api.calls[start:] if c["path"].startswith("/api/account/profile")] == []


def test_every_account_action_in_the_source_goes_through_the_account_check():
    """The rule in the code, so a new action cannot quietly skip it: on the account pages, the account client is
    called directly only to read (answers bound to their session) and to sign in, register, recover or verify by
    link (no account is shown yet); everything that changes or acts for the signed-in account goes through
    protectedCall, which sends nothing while the account is being confirmed."""
    source = (SITE_SRC / "account" / "account-pages.tsx").read_text(encoding="utf-8")
    direct = set(re.findall(r"await api\.(\w+)\(", source))
    assert direct == {"getSession", "getEntitlements", "getBilling", "getAccountSecurity", "listFiles",
                      "login", "register", "requestRecovery", "confirmRecovery", "confirmVerification",
                      "logout"}, direct                          # logout: the header's Sign out (always this browser's).
    assert source.count("await api.logout(") == 1
    protected = set(re.findall(r"protectedCall\(\(\) => api\.(\w+)\(", source))
    assert protected == {"updateProfile", "getNameSuggestion", "requestVerification", "logout", "revokeOtherSessions",
                         "revokeAllSessions", "changePassword", "requestAccountDeletion", "deleteFile"}, protected
    # Checkout and the billing portal are started through the same rule.
    assert "const result = await protectedCall(start);" in source
    assert re.findall(r"go\((?:checkout|portal), api\.(\w+)\)", source) == ["startCheckout", "openBillingPortal"]
    assert not re.search(r"(?<!\w)api\.(startCheckout|openBillingPortal)\(", source)
    # The two dialogs withdraw themselves when a check begins.
    assert source.count("useEffect(() => onAccountWithdrawal(") == 2


def test_no_chat_action_changes_or_sends_anything_while_the_account_is_confirmed(windows):
    """The chat's own rule, whatever is visible: while its check is unanswered, the Space bar's actions, the Spaces
    button, the send button and Enter, pressed by script, change nothing and send nothing; the same account
    confirmed finds its conversation and draft as they were."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    held = site.api.chat_answer(hold=True)
    start = len(site.api.calls)
    return_to_view(a)
    assert held.arrived.wait(10)
    a.eval("""for (const id of ['space-new', 'space-leave', 'space-conversations', 'spaces-btn', 'attach-btn', 'send-btn']) {
        const control = document.getElementById(id);
        if (control) control.click();
      }
      document.getElementById('composer').requestSubmit();
      await new Promise((r) => setTimeout(r, 300)); return true;""")
    a.key("Enter", "Enter", 13, "\r")
    settle(a, 0.4)
    state = chat_state(a)
    assert state["covered"] == "pending" and state["readOnly"] is True and state["spaceBarHidden"] is False, state
    assert a.eval("return [...document.querySelectorAll('dialog')].filter((d) => d.open).length;") == 0
    assert alice_shown(a) == []
    assert [(c["method"], c["path"]) for c in site.api.calls[start:] if c["method"] != "GET"] == []
    # No further question either (the held one is recorded only once it is released): nothing superseded it.
    assert [c["path"] for c in site.api.calls[start:] if c["path"] == "/api/account/me"] == []
    assert site.api.sent == []
    held.release()
    shown(a, A["messages"][1]["content"])
    a.wait_for("!document.getElementById('composer-input').readOnly")
    assert composer(a) == "Alice Zephyr draft"
    assert a.eval("return document.getElementById('space-bar-name').textContent;") == A["space"]["name"]
    assert site.api.sent == []

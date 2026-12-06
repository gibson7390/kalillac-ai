"""Phase 4C.2 frontend authentication corrections: the chat's initial account verification, the homepage's handoff,
and a current 401 to a request that named an account. Real windows of one headless Chrome (the project's synthetic
harness: the real chat page and homepage, and a fake account API that enforces the expected-account contract on
arrival, as the server does; the server itself is verified in test_chat_expected_account*.py).

The independent acceptance review of c6f8681 confirmed two blockers:
  1. The chat learned whom it showed only through one unrepeated request (the Spaces question, then /me), so a failed
     first answer, a deployment without Spaces, a message typed in the first moment, or a homepage message (sent as
     the chat loads) went out naming no account: another account's Spaces were listed and messages were accepted under
     another account (review probes b2-b6).
  2. A 401 to a request that named an account (signed out elsewhere) only showed "Sign in to continue.": the earlier
     account's content stayed on the page and no check started (review probes b5a, b5b).
Each test below reproduces one of those situations and fails on c6f8681. Every account is fabricated."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import json
import uuid

from test_account_cross_window import ALICE, BOB, NO_CHANNEL, settle, sign_in, sign_out, wait_greeting
from test_account_protected_state import (A, ALICE_ME, COMPOSER, HI_ALICE, HI_BOB, alice_shown, browser,  # noqa: F401
                                          chat_without_channel, open_chat, return_to_view, switch_to_bob,
                                          two_windows, windows)
from test_account_ui import HERO, SIGNED_IN_HOME

ALICE_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, ALICE["email"]))
BOB_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, BOB["email"]))
CHECKING = "Checking which account is signed in…"
UNCONFIRMED = "Kalillac couldn’t confirm which account is signed in, so nothing from it is shown."
OTHER_ACCOUNT = "isn’t the one you were using on the homepage"
HOME_READY = "document.querySelector('[data-testid=\"input-home-composer\"]')"
# Every fetch of the window, with the account it names (null: none). Test instrumentation only.
RECORDER = """
(() => {
  const original = window.fetch.bind(window);
  window.__sent = [];
  window.fetch = (input, init = {}) => {
    const h = init.headers || {};
    window.__sent.push({url: String(input).split('?')[0], method: init.method || 'GET',
      account: Object.prototype.hasOwnProperty.call(h, 'X-Kalillac-Account') ? h['X-Kalillac-Account'] : null});
    return original(input, init);
  };
})();
"""
SCRIPTS = (NO_CHANNEL, RECORDER)
STATE = """return {
  path: location.pathname,
  checking: !document.getElementById('account-check').hidden,
  checkText: document.getElementById('account-check-text').textContent,
  retry: !document.getElementById('account-check-retry').hidden,
  readOnly: document.getElementById('composer-input').readOnly,
  sendDisabled: document.getElementById('send-btn').disabled,
  draft: document.getElementById('composer-input').value,
  plan: document.getElementById('app-plan').textContent,
  spacesButton: !!document.getElementById('spaces-btn'),
  attachShown: !!document.getElementById('attach-btn') && !document.getElementById('attach-btn').hidden,
  notice: document.getElementById('handoff-notice').hidden ? '' : document.getElementById('handoff-notice-text').textContent,
  text: document.body.innerText,
  record: sessionStorage.getItem('kalillac.handoff.from'),
  sent: window.__sent || []
};"""


def state(window):
    return window.eval(STATE)


def since(site, start, path=None, method=None):
    return [c for c in site.api.calls[start:]
            if (path is None or c["path"] == path or c["path"].startswith(path + "/"))
            and (method is None or c["method"] == method)]


def chats(site, start):
    return since(site, start, "/api/chat", "POST")


def chat_actions(site, start):
    """Every request since `start` that changes something, except the other window's sign-in and sign-out."""
    return [c for c in site.api.calls[start:] if c["method"] != "GET" and not c["path"].startswith("/api/account/")]


def accepted(site, sent_before):
    return [who for who, _path, _body in site.api.sent[sent_before:]]


def named(requests):
    """What a window sent after its account question, as (method, path, account named)."""
    return [(r["method"], r["url"], r["account"]) for r in requests if r["url"] != "/api/account/me"]


def wait_until(window, predicate, seconds=10):
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return
        settle(window, 0.05)
    raise AssertionError("timed out")


def forget_handoff_ledger(*windows):
    """The handoff's own nonce ledger (pre-existing, 65 s): cleared so the fixture's empty-storage check holds."""
    for window in windows:
        window.try_eval("sessionStorage.clear(); return true;")


# --- Blocker 1: initial account verification ---------------------------------------------------------------------

def test_a_delayed_first_answer_holds_everything_account_associated(windows):
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)            # The browser is Alice's.
    held = site.api.chat_answer(hold=True)
    a.open("/app/", ready=COMPOSER)
    assert held.arrived.wait(10)
    settle(a, 0.8)                                                   # Past the 400 ms before "Checking…" appears.
    pending = state(a)
    assert [(r["method"], r["url"]) for r in pending["sent"]] == [("GET", "/api/account/me")], pending["sent"]
    assert pending["readOnly"] and pending["sendDisabled"], pending
    assert pending["checking"] and pending["checkText"] == CHECKING and not pending["retry"], pending
    assert "Free" not in pending["plan"] and "Premium" not in pending["plan"]   # Never inferred.
    assert not pending["spacesButton"] and not pending["attachShown"]
    held.release()
    wait_greeting(a, HI_ALICE)
    settle(a, 0.8)
    after = state(a)
    reads = named(after["sent"])
    assert {path for _m, path, _a in reads} >= {"/api/spaces", "/api/files", "/api/account/entitlements"}, reads
    assert all(account == ALICE_ID for _m, _p, account in reads), reads
    assert not after["checking"] and not after["readOnly"]


def test_a_failed_first_answer_fails_closed_and_is_never_retried_by_itself(windows):
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    site.api.chat_answer(response=(503, {"error": "account_unavailable"}, {}))
    a.open("/app/", ready=COMPOSER)
    a.wait_for("!document.getElementById('account-check-retry').hidden")
    settle(a, 2.5)                                                   # No timer asks again.
    failed = state(a)
    assert [(r["method"], r["url"]) for r in failed["sent"]] == [("GET", "/api/account/me")], failed["sent"]
    assert failed["checkText"] == UNCONFIRMED and failed["retry"], failed
    assert failed["readOnly"] and failed["sendDisabled"] and not failed["spacesButton"], failed
    assert "Free" not in failed["plan"] and "Premium" not in failed["plan"]


def test_try_again_after_a_failed_first_answer_establishes_the_account(windows):
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    site.api.chat_answer(response=(503, {"error": "account_unavailable"}, {}))
    a.open("/app/", ready=COMPOSER)
    a.wait_for("!document.getElementById('account-check-retry').hidden")
    a.click_selector("#account-check-retry")
    wait_greeting(a, HI_ALICE)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.type_into("#composer-input", "Alice Zephyr question after Try again")
    a.click_selector("#send-btn")
    a.wait_for("document.body.innerText.includes('A temporary reply')")
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]
    assert accepted(site, sent) == [ALICE["email"]]
    assert all(account == ALICE_ID for _m, _p, account in named(state(a)["sent"]))


def test_a_message_cannot_be_sent_before_the_first_answer(windows):
    """Review probe b2: the composer was usable and a message went out naming no one."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    held = site.api.chat_answer(hold=True)
    a.open("/app/", ready=COMPOSER)
    assert held.arrived.wait(10)
    start = len(site.api.calls)
    a.eval("""const box = document.getElementById('composer-input');
      box.value = 'early question'; box.dispatchEvent(new Event('input', {bubbles: true})); return true;""")
    a.click_selector("#send-btn")
    a.key("Enter", "Enter", 13, "\r")
    a.eval("document.querySelector('.hint') && document.querySelector('.hint').click(); return true;")
    settle(a, 0.6)
    assert chats(site, start) == [] and "/api/chat" not in [r["url"] for r in state(a)["sent"]]
    held.release()
    wait_greeting(a, HI_ALICE)
    settle(a, 1.0)
    assert chats(site, start) == []                                  # Nothing is sent by itself afterwards either.


def test_nothing_account_associated_is_offered_while_unresolved(windows):
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    held = site.api.chat_answer(hold=True)
    a.open("/app/", ready=COMPOSER)
    assert held.arrived.wait(10)
    settle(a, 0.5)
    offered = a.eval("""return {
      erase: document.getElementById('erase-btn').disabled,
      hintsFill: (() => { const h = document.querySelector('.hint'); if (!h) return null; h.click();
                          return document.getElementById('composer-input').value; })(),
      fileMenuOpen: (() => { const m = document.getElementById('file-menu'); return !!m && !m.hidden; })()
    };""")
    pending = state(a)
    held.release()
    wait_greeting(a, HI_ALICE)
    assert offered["erase"] is True and offered["hintsFill"] in ("", None) and offered["fileMenuOpen"] is False
    assert not pending["spacesButton"] and not pending["attachShown"]
    assert [(r["method"], r["url"]) for r in pending["sent"]] == [("GET", "/api/account/me")]


def test_a_signed_in_page_whose_first_answer_failed_never_works_unbound(windows):
    """Review probe b3b: after a failed first answer the chat listed Bob's Space and sent Alice's question as Bob."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    site.api.chat_answer(response=(503, {"error": "account_unavailable"}, {}))
    a.open("/app/", ready=COMPOSER)
    a.wait_for("!document.getElementById('account-check-retry').hidden")
    switch_to_bob(b)
    settle(b, 0.8)
    start, sent = len(site.api.calls), len(site.api.sent)
    failed = state(a)
    assert not failed["spacesButton"] and failed["readOnly"] and failed["sendDisabled"]
    a.click_selector("#account-check-retry")                         # The answer now names Bob: Bob's own page.
    wait_greeting(a, HI_BOB)
    settle(a, 0.6)
    assert accepted(site, sent) == [] and chats(site, start) == []
    assert all(c["expected"] == BOB_ID for c in since(site, start, "/api/spaces")), since(site, start, "/api/spaces")
    assert all(account == BOB_ID for _m, _p, account in named(state(a)["sent"]))


def test_an_anonymous_page_whose_first_answer_failed_never_sends_for_a_signed_in_account(windows):
    """Review probe b3a: the anonymous page never learned it was anonymous; its draft was accepted for Bob."""
    open_window, site = windows
    b = open_window()
    a = open_window(scripts=SCRIPTS)
    site.api.chat_answer(response=(503, {"error": "account_unavailable"}, {}))
    a.open("/app/", ready=COMPOSER)
    a.wait_for("!document.getElementById('account-check-retry').hidden")
    sign_in(b, BOB)
    settle(b, 0.8)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.eval("""const box = document.getElementById('composer-input');
      box.value = 'anonymous private draft'; box.dispatchEvent(new Event('input', {bubbles: true})); return true;""")
    a.click_selector("#send-btn")
    settle(a, 0.8)
    assert chats(site, start) == [] and accepted(site, sent) == []


def test_without_spaces_the_chat_still_establishes_and_names_its_account(windows):
    """Review probe b4: with accounts on and Spaces off, the chat never asked who was signed in."""
    open_window, site = windows
    original = site.route

    def route(raw_path):
        status, kind, body = original(raw_path)
        if raw_path.split("?", 1)[0] == "/app/":
            body = body.replace(b' data-kalillac-spaces="on"', b"", 1)
            assert b"data-kalillac-spaces" not in body and b'data-kalillac-accounts="on"' in body
        return status, kind, body
    site.route = route
    try:
        a, b = two_windows(open_window, chat_scripts=SCRIPTS)
        a.open("/app/", ready=COMPOSER)
        wait_greeting(a, HI_ALICE)
        start, sent = len(site.api.calls), len(site.api.sent)
        a.type_into("#composer-input", "Alice Zephyr question one")
        a.click_selector("#send-btn")
        a.wait_for("document.body.innerText.includes('A temporary reply')")
        assert [c["expected"] for c in chats(site, start)] == [ALICE_ID] and accepted(site, sent) == [ALICE["email"]]
        switch_to_bob(b)
        settle(b, 0.8)
        a.type_into("#composer-input", "Alice Zephyr question two")
        a.click_selector("#send-btn")
        wait_greeting(a, HI_BOB)                                     # Refused (409), checked, Bob's own page.
        settle(a, 1.0)
        assert [(c["expected"], c["refused"]) for c in chats(site, start)] == [(ALICE_ID, False), (ALICE_ID, True)]
        assert accepted(site, sent) == [ALICE["email"]]              # Never accepted for Bob.
        assert alice_shown(a) == [] and "Zephyr" not in state(a)["text"]
    finally:
        del site.route


# --- Blocker 1: the homepage's handoff -----------------------------------------------------------------------------

def homepage(open_window, site, ready):
    site.accounts_mark = True
    home = open_window(scripts=SCRIPTS)                              # A homepage that hears no notice.
    home.open("/", ready=HOME_READY)
    home.wait_for(ready)
    settle(home, 0.4)                                                # Its one-way account tag is ready.
    return home


def send_from_homepage(home, text):
    home.type_into("[data-testid='input-home-composer']", text)
    home.click_selector("[data-testid='button-home-send']")
    home.wait_for("location.pathname === '/app/' && !!document.getElementById('composer-input')", 15)


def test_a_homepage_message_waits_for_the_account_and_is_sent_once_for_it(windows):
    open_window, site = windows
    try:
        b = open_window()
        sign_in(b, ALICE)
        home = homepage(open_window, site, SIGNED_IN_HOME)
        held = site.api.chat_answer(hold=True)
        start, sent = len(site.api.calls), len(site.api.sent)
        send_from_homepage(home, "Alice Zephyr homepage question")
        assert held.arrived.wait(10)
        settle(home, 0.8)
        waiting = state(home)
        assert chats(site, start) == [] and waiting["draft"] == "" and "Zephyr" not in waiting["text"], waiting
        assert waiting["record"] is None                             # Read and removed at once.
        held.release()
        home.wait_for("document.body.innerText.includes('A temporary reply')")
        settle(home, 1.0)
        assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]
        assert accepted(site, sent) == [ALICE["email"]]
        home.open("/app/", ready=COMPOSER)                           # Opened again: never sent a second time.
        wait_greeting(home, HI_ALICE)
        settle(home, 1.0)
        assert len(chats(site, start)) == 1 and accepted(site, sent) == [ALICE["email"]]
        forget_handoff_ledger(home)
    finally:
        site.accounts_mark = False


def test_an_anonymous_homepage_message_is_sent_anonymously_once(windows):
    open_window, site = windows
    try:
        home = homepage(open_window, site, HERO + " && document.querySelector('[data-testid=\"link-create-account-hero\"]')")
        start, sent = len(site.api.calls), len(site.api.sent)
        send_from_homepage(home, "an anonymous homepage question")
        home.wait_for("document.body.innerText.includes('A temporary reply')")
        settle(home, 0.8)
        assert [c["expected"] for c in chats(site, start)] == ["anonymous"] and accepted(site, sent) == [None]
        forget_handoff_ledger(home)
    finally:
        site.accounts_mark = False


def test_an_anonymous_homepage_message_is_never_sent_for_an_account_signed_in_elsewhere(windows):
    """Review probe b6: the homepage showed no account; another window signed in as Bob; the chat sent the
    homepage's draft, unnamed, as Bob."""
    open_window, site = windows
    try:
        b = open_window()
        home = homepage(open_window, site, HERO + " && document.querySelector('[data-testid=\"link-create-account-hero\"]')")
        sign_in(b, BOB)
        settle(b, 0.8)
        start, sent = len(site.api.calls), len(site.api.sent)
        send_from_homepage(home, "anonymous homepage draft")
        wait_greeting(home, HI_BOB)
        home.wait_for("!document.getElementById('handoff-notice').hidden")
        settle(home, 1.0)
        after = state(home)
        assert chats(site, start) == [] and accepted(site, sent) == []
        assert OTHER_ACCOUNT in after["notice"] and after["draft"] == "" and "anonymous homepage draft" not in after["text"]
        forget_handoff_ledger(home)
    finally:
        site.accounts_mark = False


def test_a_homepage_message_is_never_moved_to_another_account(windows):
    """The homepage showed Alice; another window switched to Bob before the chat confirmed its account."""
    open_window, site = windows
    try:
        b = open_window()
        sign_in(b, ALICE)
        home = homepage(open_window, site, SIGNED_IN_HOME)
        switch_to_bob(b)                                             # The homepage still shows Alice.
        settle(b, 0.8)
        start, sent = len(site.api.calls), len(site.api.sent)
        send_from_homepage(home, "Alice Zephyr homepage question")
        wait_greeting(home, HI_BOB)
        home.wait_for("!document.getElementById('handoff-notice').hidden")
        settle(home, 1.0)
        after = state(home)
        assert chats(site, start) == [] and accepted(site, sent) == []
        assert OTHER_ACCOUNT in after["notice"] and after["draft"] == "" and "Zephyr" not in after["text"]
        forget_handoff_ledger(home)
    finally:
        site.accounts_mark = False


def test_a_homepage_message_whose_account_check_failed_waits_for_the_customers_send(windows):
    """Failed verification neither discards the message nor sends it later by itself."""
    open_window, site = windows
    try:
        b = open_window()
        sign_in(b, ALICE)
        home = homepage(open_window, site, SIGNED_IN_HOME)
        site.api.chat_answer(response=(503, {"error": "account_unavailable"}, {}))
        start, sent = len(site.api.calls), len(site.api.sent)
        send_from_homepage(home, "Alice Zephyr homepage question")
        home.wait_for("!document.getElementById('account-check-retry').hidden")
        failed = state(home)
        assert failed["draft"] == "" and "Zephyr" not in failed["text"] and chats(site, start) == []
        home.click_selector("#account-check-retry")
        home.wait_for("!document.getElementById('handoff-notice').hidden")
        settle(home, 1.0)
        recovered = state(home)
        assert chats(site, start) == [] and recovered["draft"] == "Alice Zephyr homepage question"
        assert "Press Send" in recovered["notice"] and not recovered["readOnly"]
        home.click_selector("#send-btn")                             # The customer's own Send: once, for Alice.
        home.wait_for("document.body.innerText.includes('A temporary reply')")
        assert [c["expected"] for c in chats(site, start)] == [ALICE_ID] and accepted(site, sent) == [ALICE["email"]]
        forget_handoff_ledger(home)
    finally:
        site.accounts_mark = False


def test_a_homepage_message_without_an_account_record_is_neither_shown_nor_sent(windows):
    """An older homepage (no record): the account it was written in is unknown, so the chat does not assume it is the
    one now signed in. Revised in the handoff failure corrections: c79ba18 placed such a message in the composer for
    an explicit Send; an unverifiable message is now neither shown nor sent (test_chat_handoff_failures.py covers the
    other unverifiable origins)."""
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    home = open_window(scripts=SCRIPTS)
    home.open("/", ready=HOME_READY)                                 # No accounts mark: the homepage writes no record.
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr homepage question")
    home.wait_for("!document.getElementById('handoff-notice').hidden")
    settle(home, 0.8)
    after = state(home)
    # The handed message is nowhere; the only Alice content on her own page is her Space's name, listed by My Spaces
    # (Phase 5) from the server's answer for her -- nothing else marked "Zephyr" (conversation, messages, drafts).
    assert chats(site, start) == [] and after["draft"] == "" and "Alice Zephyr homepage question" not in after["text"]
    assert "zephyr" not in after["text"].replace(A["space"]["name"], "").lower()
    assert "couldn’t confirm that your message from the homepage was written" in after["notice"]
    forget_handoff_ledger(home)


# --- Blocker 2: a current 401 to a request that named an account -------------------------------------------------

def test_a_401_to_a_space_message_withdraws_everything_and_checks(windows):
    """Review probe b5a: signed out elsewhere, the Space message got 401 and the page kept Alice's Space, messages,
    file names, draft and plan."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    sign_out(b)
    settle(b, 0.8)
    held = site.api.chat_answer(hold=True)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.click_selector("#send-btn")
    assert held.arrived.wait(10)                                     # The check started by the 401.
    withheld = state(a)
    shown = alice_shown(a)
    held.release()
    a.wait_for("document.getElementById('account-check').hidden && !document.getElementById('space-bar-name').textContent", 15)
    settle(a, 1.0)
    posted = since(site, start, f"/api/spaces/{A['space']['id']}", "POST")
    assert len(posted) == 1 and posted[0]["unmet"] and posted[0]["expected"] == ALICE_ID
    assert shown == [] and withheld["checking"] and withheld["readOnly"], (shown, withheld)
    assert accepted(site, sent) == [] and len(since(site, start, f"/api/spaces/{A['space']['id']}", "POST")) == 1
    assert alice_shown(a) == [] and state(a)["draft"] == ""


def test_a_401_to_a_temporary_message_withdraws_everything_and_never_resends(windows):
    """Review probe b5b."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    open_chat(a)
    a.type_into("#composer-input", "Alice Zephyr first question")
    a.click_selector("#send-btn")
    a.wait_for("document.body.innerText.includes('A temporary reply')")
    sign_out(b)
    settle(b, 0.8)
    start, sent = len(site.api.calls), len(site.api.sent)
    a.type_into("#composer-input", "Alice Zephyr second question")
    a.click_selector("#send-btn")
    a.wait_for("!document.body.innerText.includes('Zephyr') && document.getElementById('account-check').hidden", 15)
    settle(a, 1.0)
    posted = chats(site, start)
    assert len(posted) == 1 and posted[0]["unmet"] and posted[0]["expected"] == ALICE_ID
    assert accepted(site, sent) == [] and alice_shown(a) == []
    assert "Sign in to continue." not in state(a)["text"]


def test_an_overtaken_401_changes_nothing(windows):
    """A Spaces list sent while the browser was signed out is answered 401 only after a return to view has confirmed
    Alice again: the newer answer decides; the late 401 starts nothing and withholds nothing."""
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    sign_out(b)
    settle(b, 0.8)
    held = site.api.hold("GET", "/api/spaces")
    a.click_selector("#spaces-btn")
    assert held.arrived.wait(10)
    sign_in(b, ALICE)
    settle(b, 0.8)
    return_to_view(a)
    a.wait_for("document.documentElement.getAttribute('data-account-check') === null")
    a.wait_for(f"document.getElementById('space-bar-name').textContent === {json.dumps(A['space']['name'])}")
    questions = len(since(site, 0, "/api/account/me"))
    held.release()
    settle(a, 1.2)
    assert len(since(site, 0, "/api/account/me")) == questions
    after = state(a)
    assert not after["checking"] and after["draft"] == "Alice Zephyr draft"
    assert a.eval("return document.getElementById('space-bar-name').textContent;") == A["space"]["name"]


def test_after_a_401_the_same_account_gets_its_draft_back_unsent(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)                         # Alice's saved conversation and her draft.
    sign_out(b)
    settle(b, 0.8)
    held = site.api.chat_answer(response=ALICE_ME, hold=True)        # Whoever answers then: Alice again.
    start = len(site.api.calls)
    a.click_selector("#spaces-btn")                                  # Named Alice, answered 401.
    assert held.arrived.wait(10)
    withheld = state(a)
    shown = alice_shown(a)
    sign_in(b, ALICE)
    settle(b, 0.8)
    held.release()
    a.wait_for(f"document.getElementById('space-bar-name').textContent === {json.dumps(A['space']['name'])}")
    settle(a, 0.8)
    assert shown == [] and withheld["checking"] and withheld["draft"] == ""
    assert state(a)["draft"] == "Alice Zephyr draft"
    assert chat_actions(site, start) == []                                         # Nothing sent or re-sent.


def test_after_a_401_another_account_gets_a_clean_page(windows):
    open_window, site = windows
    a, b = chat_without_channel(open_window)
    sign_out(b)
    settle(b, 0.8)
    held = site.api.chat_answer(hold=True)
    start = len(site.api.calls)
    a.click_selector("#spaces-btn")
    assert held.arrived.wait(10)
    sign_in(b, BOB)
    settle(b, 0.8)
    held.release()
    wait_greeting(a, HI_BOB, 15)
    settle(a, 1.0)
    assert alice_shown(a) == [] and state(a)["draft"] == "" and "Zephyr" not in state(a)["text"]
    assert chat_actions(site, start) == []


def test_an_anonymous_pages_401_is_an_ordinary_answer(windows):
    """A request naming "anonymous" that is answered 401 (the Spaces question of a visitor) is no account change."""
    open_window, site = windows
    a = open_window(scripts=SCRIPTS)
    a.open("/app/", ready=COMPOSER)
    a.wait_for("document.getElementById('app-plan').textContent.startsWith('Free')")
    settle(a, 0.8)
    after = state(a)
    assert [r["url"] for r in after["sent"]].count("/api/account/me") == 1          # No check started by the 401.
    assert ("GET", "/api/spaces", "anonymous") in named(after["sent"])
    assert not after["checking"] and not after["readOnly"]


# --- The existing 409 handling is unchanged ----------------------------------------------------------------------

def test_a_409_refused_message_is_never_resent_when_the_same_account_returns(windows):
    """Alice, Bob, Alice: refused once on arrival, the page given back to Alice with the message stopped (Retry), not
    sent again (review probe b7)."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    open_chat(a)
    a.type_into("#composer-input", "Alice Zephyr private question")
    switch_to_bob(b)
    settle(b, 0.8)
    held = site.api.hold("POST", "/api/chat")
    start, sent = len(site.api.calls), len(site.api.sent)
    a.click_selector("#send-btn")
    assert held.arrived.wait(10)
    sign_out(b)
    sign_in(b, ALICE)
    held.release()
    a.wait_for("document.body.innerText.includes('Stopped.')", 15)
    settle(a, 1.5)
    posted = chats(site, start)
    assert len(posted) == 1 and posted[0]["refused"] and posted[0]["expected"] == ALICE_ID
    assert accepted(site, sent) == [] and not state(a)["checking"]

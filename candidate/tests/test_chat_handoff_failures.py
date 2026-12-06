"""Phase 4C.2 handoff failure corrections, in real windows of one headless Chrome (the project's synthetic harness:
the real chat page and homepage, a fake account API that enforces the expected-account contract on arrival).

The independent review of c79ba18 confirmed three blockers:
  AUTH-01  a homepage record whose account could not be verified (the comparison failed, or the record could not be
           removed) was treated as "unknown", and the previous account's message was placed in another account's
           composer;
  AUTH-02  a comparison that finished after the 8 s send window, or after a failed check and Try again, still sent
           the message by itself;
  AUTH-03  a current 401 to a request that named an account was recognised only with one body shape.
Its five failing probes are reproduced here (test names marked "review"), with the surrounding failure classes.

Faults are injected into the synthetic browser only (held or rejected hashing, failing storage, a shifted clock in
the page, altered response bodies); the host clock is never changed. Every account is fabricated."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import json
import secrets

import pytest

from test_account_cross_window import ALICE, BOB, settle, sign_in, sign_out, wait_greeting
from test_account_protected_state import (A, COMPOSER, HI_ALICE, HI_BOB, alice_shown, browser,  # noqa: F401
                                          chat_without_channel, open_chat, return_to_view, switch_to_bob,
                                          two_windows, windows)
from test_account_ui import HERO, Raw, SIGNED_IN_HOME
from test_chat_account_initialization import (ALICE_ID, HOME_READY, SCRIPTS, accepted, chats, forget_handoff_ledger,
                                              send_from_homepage, since, state)

OTHER_ACCOUNT = "isn’t the one you were using on the homepage"
UNVERIFIED = "couldn’t confirm that your message from the homepage was written in the account signed in here"
EXPIRED = "waited too long for the account to be confirmed"
PRESS_SEND = "Press Send"
UNCHECKED = "storage didn’t allow its check"
SIGNED_OUT_HOME = HERO + " && document.querySelector('[data-testid=\"link-create-account-hero\"]')"
NOTICE_SHOWN = "!document.getElementById('handoff-notice').hidden"
# Every hashing call of the chat page waits until the test releases (or rejects) the latest one.
HOLD_DIGEST = """
if (location.pathname === '/app/') {
  const digest = crypto.subtle.digest.bind(crypto.subtle);
  crypto.subtle.digest = (...args) => new Promise((resolve, reject) => {
    window.__releaseDigest = () => digest(...args).then(resolve, reject);
    window.__rejectDigest = () => reject(new Error('synthetic digest failure'));
    window.__digests = (window.__digests || 0) + 1;
  });
}
"""
NO_DIGEST = "if (location.pathname === '/app/') { crypto.subtle.digest = undefined; }"
FAIL_RECORD_REMOVAL = """
if (location.pathname === '/app/') {
  const remove = Storage.prototype.removeItem;
  Storage.prototype.removeItem = function (key) {
    if (key === 'kalillac.handoff.from') throw new Error('synthetic removal failure');
    return remove.call(this, key);
  };
}
"""
FAIL_RECORD_READ = """
if (location.pathname === '/app/') {
  const get = Storage.prototype.getItem;
  let failed = false;                     // The chat's own read fails once; later reads (the test's) work.
  Storage.prototype.getItem = function (key) {
    if (key === 'kalillac.handoff.from' && !failed) { failed = true; throw new Error('synthetic read failure'); }
    return get.call(this, key);
  };
}
"""
FAIL_401_BODY = """
if (location.pathname === '/app/') {
  const text = Response.prototype.text;
  Response.prototype.text = function () {
    return this.status === 401 ? Promise.reject(new TypeError('synthetic body failure')) : text.call(this);
  };
}
"""
SHIFT_CLOCK = "const clock = Date.now; Date.now = () => clock() + {ms}; return true;"
# Every hashing call of the chat page is held, in order, until the test releases it by index.
HOLD_EACH_DIGEST = """
if (location.pathname === '/app/') {
  const digest = crypto.subtle.digest.bind(crypto.subtle);
  window.__held = [];
  crypto.subtle.digest = (...args) => new Promise((resolve, reject) => {
    window.__held.push(() => digest(...args).then(resolve, reject));
  });
}
"""


def start_home(open_window, site, ready=SIGNED_IN_HOME, extra=()):
    site.accounts_mark = True
    home = open_window(scripts=SCRIPTS + tuple(extra))
    home.open("/", ready=HOME_READY)
    home.wait_for(ready)
    settle(home, 0.4)                                                # Its one-way account tag is ready.
    return home


def withheld(observed, text):
    """Nothing of the handed message is shown or offered: not in the composer, not anywhere on the page."""
    return observed["draft"] == "" and text not in observed["text"]


def withheld_on_alices_page(observed, message):
    """On a page signed in as Alice herself (Phase 5 navigation): the handed message is nowhere -- not in the composer,
    not on the page -- and the only Alice content on the page is her own Space's name, listed by My Spaces from the
    server's answer for her. Her conversation, its messages and any draft (all marked "Zephyr") stay off the page."""
    rest = observed["text"].replace(A["space"]["name"], "")
    return withheld(observed, message) and "zephyr" not in rest.lower()


@pytest.fixture
def accounts_mark(windows):
    open_window, site = windows
    opened = []

    def home(ready=SIGNED_IN_HOME, extra=()):
        window = start_home(open_window, site, ready, extra)
        opened.append(window)
        return window
    try:
        yield open_window, site, home
    finally:
        forget_handoff_ledger(*opened)
        site.accounts_mark = False


# --- AUTH-01: an origin that cannot be verified is never shown or sent ----------------------------------------------

def test_review_digest_rejection_never_shows_another_accounts_draft(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(HOLD_DIGEST,))
    switch_to_bob(b)
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr private draft under digest failure")
    home.wait_for("window.__digests === 1")
    wait_greeting(home, HI_BOB)
    home.eval("window.__rejectDigest(); return true;")
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.4)
    observed = state(home)
    assert chats(site, start) == [] and withheld(observed, "Zephyr"), observed
    assert UNVERIFIED in observed["notice"]


def test_digest_rejection_withholds_even_for_the_same_account(accounts_mark):
    """A failed comparison is not a match: the message is not assumed to be this account's."""
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(HOLD_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr unverified question")
    home.wait_for("window.__digests === 1")
    home.eval("window.__rejectDigest(); return true;")
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.4)
    observed = state(home)
    assert chats(site, start) == [] and withheld_on_alices_page(observed, "Alice Zephyr unverified question") and UNVERIFIED in observed["notice"]


def test_unavailable_hashing_withholds(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(NO_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr question without hashing")
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.4)
    observed = state(home)
    assert chats(site, start) == [] and withheld_on_alices_page(observed, "Alice Zephyr question without hashing") and UNVERIFIED in observed["notice"]


def test_review_record_removal_failure_never_shows_another_accounts_draft(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(FAIL_RECORD_REMOVAL,))
    switch_to_bob(b)
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr private draft under record cleanup failure")
    wait_greeting(home, HI_BOB)
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.4)
    observed = state(home)
    assert chats(site, start) == [] and withheld(observed, "Zephyr"), observed
    assert OTHER_ACCOUNT in observed["notice"]


def test_record_removal_failure_for_the_same_account_waits_for_the_customers_send(accounts_mark):
    """Verified as this account, but the record could not be consumed: placed unsent, never sent by itself."""
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(FAIL_RECORD_REMOVAL,))
    start, sent = len(site.api.calls), len(site.api.sent)
    send_from_homepage(home, "Alice Zephyr question with a stuck record")
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.8)
    observed = state(home)
    assert chats(site, start) == [] and observed["draft"] == "Alice Zephyr question with a stuck record"
    assert UNCHECKED in observed["notice"] and not observed["readOnly"]
    home.click_selector("#send-btn")                                 # The customer's own Send: once, for Alice.
    home.wait_for("document.body.innerText.includes('A temporary reply')")
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID] and accepted(site, sent) == [ALICE["email"]]


def test_record_read_failure_withholds(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(FAIL_RECORD_READ,))
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr question with an unreadable record")
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.4)
    observed = state(home)
    assert chats(site, start) == [] and withheld_on_alices_page(observed, "Alice Zephyr question with an unreadable record") and UNVERIFIED in observed["notice"]


@pytest.mark.parametrize("record", ["absent", "malformed-json", "wrong-shape", "another-envelope", "declared-unknown",
                                    "unknown-value"])
def test_an_origin_that_cannot_be_verified_is_neither_shown_nor_sent(accounts_mark, record):
    """Missing, malformed or inconsistent records, and a homepage that did not know its account. (c79ba18 placed these
    messages in the composer for an explicit Send; the tightened rule withholds them.)"""
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for()
    nonce = secrets.token_hex(16)
    values = {
        "absent": None,
        "malformed-json": "{not json",
        "wrong-shape": json.dumps({"v": 1, "nonce": nonce, "from": "anonymous", "extra": 1}),
        "another-envelope": json.dumps({"v": 1, "nonce": secrets.token_hex(16), "from": "anonymous"}),
        "declared-unknown": json.dumps({"v": 1, "nonce": nonce, "from": "unknown"}),
        "unknown-value": json.dumps({"v": 1, "nonce": nonce, "from": "someone"}),
    }
    home.eval(f"const nonce = {json.dumps(nonce)}, record = {json.dumps(values[record])};" + """
      sessionStorage.setItem('kalillac.handoff', JSON.stringify({v: 1, draft: 'Alice Zephyr injected question', nonce,
                                                                  createdAt: Date.now()}));
      if (record === null) sessionStorage.removeItem('kalillac.handoff.from');
      else sessionStorage.setItem('kalillac.handoff.from', record);
      return true;""")
    start = len(site.api.calls)
    home.open("/app/", ready=COMPOSER)
    wait_greeting(home, HI_ALICE)
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.4)
    observed = state(home)
    assert chats(site, start) == [] and withheld_on_alices_page(observed, "Alice Zephyr injected question"), observed
    assert UNVERIFIED in observed["notice"] and observed["record"] is None


# --- AUTH-02: a decision overtaken or late never sends by itself --------------------------------------------------

def test_review_a_comparison_finishing_after_the_send_window_waits_for_the_customers_send(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(HOLD_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr must require Send after deadline")
    home.wait_for("window.__digests === 1")
    home.eval(SHIFT_CLOCK.format(ms=9000).replace("return true;", "window.__releaseDigest(); return true;"))
    home.wait_for(NOTICE_SHOWN)
    settle(home, 0.8)
    observed = state(home)
    assert chats(site, start) == [], observed
    assert observed["draft"] == "Alice Zephyr must require Send after deadline" and PRESS_SEND in observed["notice"]


def test_review_a_comparison_overtaken_by_a_failed_check_and_try_again_never_sends_itself(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(HOLD_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr stale pending digest")
    home.wait_for("window.__digests === 1")
    site.api.chat_answer(response=(503, {"error": "account_unavailable"}, {}))
    return_to_view(home)
    home.wait_for("!document.getElementById('account-check-retry').hidden")
    home.click_selector("#account-check-retry")
    home.wait_for("document.getElementById('account-check').hidden")
    home.wait_for("window.__digests === 2")                         # A fresh comparison for the confirmed account.
    home.eval("window.__releaseDigest(); return true;")
    home.wait_for(NOTICE_SHOWN)
    settle(home, 1.0)
    observed = state(home)
    assert chats(site, start) == [], observed
    assert observed["draft"] == "Alice Zephyr stale pending digest" and PRESS_SEND in observed["notice"]


def test_an_overtaken_comparisons_own_result_authorizes_nothing(accounts_mark):
    """The first comparison is released only after a newer confirmation started a second one: nothing changes until
    the second one decides, and it never sends by itself."""
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home2 = home_for(extra=(HOLD_EACH_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(home2, "Alice Zephyr overtaken comparison")
    home2.wait_for("window.__held && window.__held.length === 1")
    return_to_view(home2)                                            # Confirmed again: a second comparison starts.
    home2.wait_for("window.__held.length === 2")
    home2.eval("window.__held[0](); return true;")                   # The overtaken one finishes first.
    settle(home2, 0.8)
    between = state(home2)
    home2.eval("window.__held[1](); return true;")
    home2.wait_for(NOTICE_SHOWN)
    settle(home2, 0.6)
    observed = state(home2)
    assert chats(site, start) == [] and between["draft"] == "" and between["notice"] == "", between
    assert observed["draft"] == "Alice Zephyr overtaken comparison" and PRESS_SEND in observed["notice"]


def test_a_comparison_overtaken_by_another_account_shows_nothing(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(HOLD_DIGEST,))
    start, sent = len(site.api.calls), len(site.api.sent)
    send_from_homepage(home, "Alice Zephyr must never reach Bob")
    home.wait_for("window.__digests === 1")
    switch_to_bob(b)
    settle(b, 0.6)
    return_to_view(home)                                             # Bob: the page is replaced, nothing carried.
    wait_greeting(home, HI_BOB, 15)
    settle(home, 1.0)
    observed = state(home)
    assert chats(site, start) == [] and accepted(site, sent) == [] and withheld(observed, "Zephyr")


def test_an_envelope_that_expires_while_the_account_is_checked_is_discarded(accounts_mark):
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for()
    held = site.api.chat_answer(hold=True)
    try:
        start = len(site.api.calls)
        send_from_homepage(home, "Alice Zephyr expired handoff")
        assert held.arrived.wait(10)
        home.eval(SHIFT_CLOCK.format(ms=61000))
        held.release()
        home.wait_for(NOTICE_SHOWN)
        settle(home, 0.6)
        observed = state(home)
        assert chats(site, start) == [] and withheld_on_alices_page(observed, "Alice Zephyr expired handoff") and EXPIRED in observed["notice"]
    finally:
        held.release()


@pytest.mark.parametrize("match", [True, False])
def test_a_prompt_comparison_still_sends_once_or_drops(accounts_mark, match):
    """Controls: released promptly, the matching comparison sends once; the mismatching one drops the message."""
    open_window, site, home_for = accounts_mark
    b = open_window()
    sign_in(b, ALICE)
    home = home_for(extra=(HOLD_DIGEST,))
    if not match:
        switch_to_bob(b)
    start = len(site.api.calls)
    send_from_homepage(home, "Alice Zephyr prompt comparison")
    home.wait_for("window.__digests === 1")
    home.eval("window.__releaseDigest(); return true;")
    if match:
        home.wait_for("document.body.innerText.includes('A temporary reply')")
        settle(home, 0.6)
        assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]
    else:
        home.wait_for(NOTICE_SHOWN)
        settle(home, 0.4)
        assert chats(site, start) == [] and withheld_on_alices_page(state(home), "Alice Zephyr prompt comparison")


# --- AUTH-03: a current 401 to a request bound to an account, whatever its body -----------------------------------

BODIES = {
    "canonical": (401, {"error": "not_authenticated"}, {}),
    "alternative-json": (401, {"detail": "Not authenticated"}, {}),
    "empty": (401, Raw("application/json", b""), {}),
    "malformed-json": (401, Raw("application/json", b"{not json"), {}),
    "plain-text": (401, Raw("text/plain", b"Unauthorized"), {}),
    "html": (401, Raw("text/html", b"<html><body>401 Unauthorized</body></html>"), {}),
    "unreadable-body": (401, {"error": "not_authenticated"}, {}),
}


@pytest.mark.parametrize("body", list(BODIES))
def test_review_a_current_401_to_a_message_withholds_and_checks_whatever_its_body(windows, body):
    open_window, site = windows
    scripts = SCRIPTS + ((FAIL_401_BODY,) if body == "unreadable-body" else ())
    a, b = two_windows(open_window, chat_scripts=scripts)
    open_chat(a)
    a.type_into("#composer-input", "Alice Zephyr retained content")
    a.click_selector("#send-btn")
    a.wait_for("document.body.innerText.includes('A temporary reply')")
    site.api.override("POST", "/api/chat", *BODIES[body])
    held = site.api.chat_answer(hold=True)
    try:
        start, sent = len(site.api.calls), len(site.api.sent)
        a.type_into("#composer-input", "Alice Zephyr refused question")
        a.click_selector("#send-btn")
        assert held.arrived.wait(10), "no account check was started"
        observed = state(a)
        assert observed["readOnly"] and "Zephyr" not in observed["text"], observed
        held.release()
        # The same account: its conversation comes back (no greeting: the workspace is not empty), unlocked.
        a.wait_for("document.getElementById('account-check').hidden && "
                   "!document.getElementById('composer-input').readOnly")
        settle(a, 0.8)
        assert "Alice Zephyr retained content" in state(a)["text"]
        assert len(chats(site, start)) == 1 and accepted(site, sent) == []   # Never re-sent, never accepted.
    finally:
        held.release()


@pytest.mark.parametrize("body", ["alternative-json", "html"])
def test_a_current_401_to_a_bound_read_or_space_message_withholds_and_checks(windows, body):
    open_window, site = windows
    a, b = chat_without_channel(open_window)                         # Alice's saved conversation and draft.
    site.api.override("GET", "/api/spaces", *BODIES[body])
    held = site.api.chat_answer(hold=True)
    try:
        a.click_selector("#spaces-btn")
        assert held.arrived.wait(10), "no account check was started"
        assert alice_shown(a) == [] and state(a)["readOnly"]
    finally:
        held.release()
    a.wait_for(f"document.getElementById('space-bar-name').textContent === {json.dumps(A['space']['name'])}")
    site.api.override("POST", f"/api/spaces/{A['space']['id']}/conversations/{A['conversation']['id']}/messages",
                      *BODIES[body])
    held = site.api.chat_answer(hold=True)
    try:
        start, sent = len(site.api.calls), len(site.api.sent)
        a.click_selector("#send-btn")
        assert held.arrived.wait(10), "no account check was started"
        assert alice_shown(a) == []
    finally:
        held.release()
    a.wait_for(f"document.getElementById('space-bar-name').textContent === {json.dumps(A['space']['name'])}")
    settle(a, 0.6)
    assert accepted(site, sent) == []


def test_an_obsolete_401_with_any_body_changes_nothing(windows):
    """A 401 (HTML body) overtaken by a newer confirmation of the same account: no check, nothing withheld; the
    message fails with the account-changed copy and is not re-sent."""
    open_window, site = windows
    a, b = two_windows(open_window, chat_scripts=SCRIPTS)
    open_chat(a)
    held = site.api.hold("POST", "/api/chat", BODIES["html"])
    try:
        start = len(site.api.calls)
        a.type_into("#composer-input", "Alice Zephyr obsolete message")
        a.click_selector("#send-btn")
        assert held.arrived.wait(10)
        return_to_view(a)
        a.wait_for("document.documentElement.getAttribute('data-account-check') === null")
        questions = len(since(site, start, "/api/account/me"))
        held.release()
        settle(a, 0.8)
        assert len(since(site, start, "/api/account/me")) == questions
        assert not state(a)["checking"] and "changed, so this message wasn't sent" in state(a)["text"]
    finally:
        held.release()


def test_a_401_with_any_body_to_an_anonymous_pages_request_is_ordinary(windows):
    open_window, site = windows
    site.api.override("GET", "/api/spaces", *BODIES["html"])
    a = open_window(scripts=SCRIPTS)
    a.open("/app/", ready=COMPOSER)
    a.wait_for("document.getElementById('app-plan').textContent.startsWith('Adults') || "
               "document.getElementById('app-plan').textContent.startsWith('Free')")
    settle(a, 1.0)
    observed = state(a)
    assert [r["url"] for r in observed["sent"]].count("/api/account/me") == 1
    assert not observed["checking"] and not observed["readOnly"]

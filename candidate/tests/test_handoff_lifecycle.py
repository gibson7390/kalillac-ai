"""Phase 4C.2 submission lifecycle: the homepage keeps the customer's text until a handoff is prepared and written,
and the chat's End & erase cancels a pending homepage message for good. Real windows of one headless Chrome against
the real homepage and chat and the project's fake account API (which enforces the expected-account contract).

The independent review of 453f87e confirmed:
  HANDOFF-UX-01  an enabled Send, while the homepage's account answer or its tag was still pending, cleared the box
                 and opened the chat with an "unknown" origin, which the chat (correctly) discards: ordinary text lost
                 (four probes: slow account or slow hashing, pointer or keyboard; and a retry after a storage failure
                 while the next tag was pending);
  AUTH-02-CANCEL a homepage message still being compared survived a confirmed End & erase and came back (two probes:
                 before and after the automatic-send window).
Those seven probes are reproduced here ("review" in their names), with the surrounding lifecycle. Faults are injected
into the synthetic browser only; the host clock is never changed. Every account is fabricated."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import json

import pytest

from test_account_cross_window import ALICE, settle, sign_in
from test_account_protected_state import (COMPOSER, browser, return_to_view, switch_to_bob, windows)  # noqa: F401
from test_account_ui import SIGNED_IN_HOME
from test_chat_account_initialization import (ALICE_ID, HOME_READY, RECORDER, SCRIPTS, accepted, chats,
                                              forget_handoff_ledger, send_from_homepage, state)
from test_chat_handoff_failures import HOLD_DIGEST, SHIFT_CLOCK
from test_homepage_handoff import Tab

HOME_INPUT = '[data-testid="input-home-composer"]'
HOME_SEND = '[data-testid="button-home-send"]'
NOTICE_SHOWN = "!document.getElementById('handoff-notice').hidden"
PREPARING = "Getting your message ready…"
HOLD_HOME_ME = """
if (location.pathname === '/') {
  const fetch = window.fetch.bind(window);
  window.fetch = (url, init) => {
    if (String(url) === '/api/account/me') {
      window.__homeMeHeld = true;
      return new Promise(resolve => { window.__releaseHomeMe = () => resolve(fetch(url, init)); });
    }
    return fetch(url, init);
  };
}
"""
HOLD_HOME_DIGEST = """
if (location.pathname === '/') {
  const digest = crypto.subtle.digest.bind(crypto.subtle);
  crypto.subtle.digest = (...args) => {
    window.__homeDigests = (window.__homeDigests || 0) + 1;
    return new Promise((resolve, reject) => {
      window.__releaseHomeDigest = () => digest(...args).then(resolve, reject);
    });
  };
}
"""
HOLD_NEXT_HOME_DIGEST = HOLD_HOME_DIGEST.replace(
    'return new Promise((resolve, reject) => {',
    'if (window.__homeDigests === 1) return digest(...args); return new Promise((resolve, reject) => {')
FAIL_ENVELOPE_WRITE_ONCE = """const set = Storage.prototype.setItem;
  Storage.prototype.setItem = function (key, value) {
    if (key === 'kalillac.handoff') { Storage.prototype.setItem = set;
      throw new DOMException('synthetic transient quota', 'QuotaExceededError'); }
    return set.call(this, key, value);
  }; return true;"""
FAIL_RECORD_WRITE = """const set = Storage.prototype.setItem;
  Storage.prototype.setItem = function (key, value) {
    if (key === 'kalillac.handoff.from') throw new Error('synthetic record-write failure');
    return set.call(this, key, value);
  }; return true;"""


def home_state(page):
    return page.eval("""return {path: location.pathname,
      draft: document.querySelector('[data-testid="input-home-composer"]').value,
      disabled: document.querySelector('[data-testid="button-home-send"]').disabled,
      readOnly: document.querySelector('[data-testid="input-home-composer"]').readOnly,
      status: document.querySelector('[data-testid="home-composer-status"]').textContent,
      alert: document.querySelector('[data-testid="home-composer-alert"]').textContent,
      envelope: sessionStorage.getItem('kalillac.handoff'), record: sessionStorage.getItem('kalillac.handoff.from')};""")


def press(page, mode):
    if mode == "pointer":
        Tab(page.dt, page.session, page.site.origin).click(HOME_SEND)           # A trusted mouse click.
    else:
        page.eval("document.querySelector(" + json.dumps(HOME_INPUT) + ").focus(); return true;")
        page.key("Enter", "Enter", 13, "\r")


@pytest.fixture
def homes(windows):
    open_window, site = windows
    opened = []

    def home(extra=(), scripts=SCRIPTS, ready=SIGNED_IN_HOME, wait=True):
        site.accounts_mark = True
        page = open_window(scripts=scripts + tuple(extra))
        opened.append(page)
        page.open("/", ready=HOME_READY)
        if wait:
            page.wait_for(ready)
            settle(page, 0.4)
        return page
    try:
        yield open_window, site, home
    finally:
        forget_handoff_ledger(*opened)
        site.accounts_mark = False


# --- HANDOFF-UX-01: the homepage keeps the text until the handoff is prepared and written -------------------------

@pytest.mark.parametrize("slow", ["account", "crypto"])
@pytest.mark.parametrize("mode", ["pointer", "keyboard"])
def test_review_ordinary_preparation_keeps_the_text_then_sends_once(homes, slow, mode):
    """The review's four probes (held, never rejected), then the same Send completing once preparation is ready."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_HOME_ME if slow == "account" else HOLD_HOME_DIGEST,), wait=False)
    page.wait_for("window.__homeMeHeld" if slow == "account" else "window.__homeDigests === 1")
    if slow == "crypto":
        page.wait_for(SIGNED_IN_HOME)
    text = f"Customer Zephyr work during slow {slow} via {mode}"
    page.type_into(HOME_INPUT, text)
    start, sent = len(site.api.calls), len(site.api.sent)
    press(page, mode)
    settle(page, 1.0)
    waiting = home_state(page)
    assert chats(site, start) == [] and waiting["path"] == "/" and waiting["draft"] == text, waiting
    assert waiting["status"] == PREPARING and waiting["disabled"] and waiting["envelope"] is None, waiting
    press(page, mode)                                                # A second Send while waiting does nothing.
    page.eval("window.__releaseHomeMe(); return true;" if slow == "account" else "window.__releaseHomeDigest(); return true;")
    page.wait_for("document.body.innerText.includes('A temporary reply')", 20)
    settle(page, 0.6)
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID] and accepted(site, sent) == [ALICE["email"]]


def test_review_a_retry_after_a_storage_failure_keeps_the_text_while_the_next_tag_prepares(homes):
    """The review's retry probe. Its final wait looked for the chat's notice, which exists only after navigating,
    while asserting the page is still the homepage; that wait is corrected here to the homepage's own status. The
    assertions are unchanged: no message sent, still on the homepage, text kept."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_NEXT_HOME_DIGEST,))
    page.eval(FAIL_ENVELOPE_WRITE_ONCE)
    text = "Customer Zephyr retained after transient storage refusal"
    page.type_into(HOME_INPUT, text)
    press(page, "pointer")
    page.wait_for("window.__homeDigests === 2")                      # The written tag was spent; a new one prepares.
    first = home_state(page)
    assert first["draft"] == text and not first["disabled"] and first["alert"], first
    assert first["envelope"] is None and first["record"] is None, first   # Nothing half-written is left behind.
    start = len(site.api.calls)
    press(page, "keyboard")
    page.wait_for("document.querySelector('[data-testid=\"home-composer-status\"]').textContent === "
                  + json.dumps(PREPARING))
    settle(page, 0.8)
    after = home_state(page)
    assert chats(site, start) == []
    assert after["path"] == "/" and after["draft"] == text, (first, after)
    page.eval("window.__releaseHomeDigest(); return true;")          # The fresh tag: sent once.
    page.wait_for("document.body.innerText.includes('A temporary reply')", 20)
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]


def test_a_record_write_failure_never_hands_over_an_unverifiable_message(homes):
    """The record could not be written: no envelope is written either, the text stays, nothing is sent. (On 453f87e
    the envelope was still handed over without its record, and the chat discarded it.)"""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home()
    page.eval(FAIL_RECORD_WRITE)
    start = len(site.api.calls)
    text = "Alice Zephyr record write refused"
    page.type_into(HOME_INPUT, text)
    press(page, "keyboard")
    page.wait_for("document.querySelector('[data-testid=\"home-composer-alert\"]').textContent !== ''")
    settle(page, 0.6)
    after = home_state(page)
    assert after["path"] == "/" and after["draft"] == text and after["envelope"] is None, after
    assert chats(site, start) == []


@pytest.mark.parametrize("fault", ["rejected-digest", "throwing-digest"])
def test_a_tag_that_cannot_be_made_keeps_the_text_with_an_explanation(homes, fault):
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    inject = {
        "rejected-digest": "if (location.pathname === '/') { crypto.subtle.digest = () => Promise.reject(new Error('x')); }",
        # A synchronous exception from the hashing call. (A throwing random generator is covered by
        # test_handoff_account_tag.py: injected here it would also break the homepage's own document identity.)
        "throwing-digest": "if (location.pathname === '/') { crypto.subtle.digest = () => { throw new Error('x'); }; }",
    }[fault]
    page = home(extra=(inject,))
    start = len(site.api.calls)
    text = f"Alice Zephyr question with {fault}"
    page.type_into(HOME_INPUT, text)
    press(page, "pointer")
    page.wait_for("document.querySelector('[data-testid=\"home-composer-alert\"]').textContent !== ''")
    after = home_state(page)
    assert after["path"] == "/" and after["draft"] == text and after["envelope"] is None, after
    assert "couldn’t prepare your message" in after["alert"] and not after["disabled"]
    assert chats(site, start) == []


def test_editing_while_preparing_cancels_that_send(homes):
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_HOME_DIGEST,), wait=False)
    page.wait_for("window.__homeDigests === 1")
    page.wait_for(SIGNED_IN_HOME)
    start = len(site.api.calls)
    page.type_into(HOME_INPUT, "Alice Zephyr first thought")
    press(page, "keyboard")
    page.wait_for("document.querySelector('[data-testid=\"home-composer-status\"]').textContent === "
                  + json.dumps(PREPARING))
    page.type_into(HOME_INPUT, " and more")                          # The customer keeps writing.
    page.eval("window.__releaseHomeDigest(); return true;")
    settle(page, 1.0)
    after = home_state(page)
    assert after["path"] == "/" and after["draft"] == "Alice Zephyr first thought and more" and after["status"] == ""
    assert after["envelope"] is None and chats(site, start) == []


def test_an_account_change_while_preparing_keeps_the_text_on_the_homepage(homes):
    """The homepage hears the change (BroadcastChannel) while the tag is still pending: nothing is handed over."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_HOME_DIGEST,), scripts=(RECORDER,), wait=False)
    page.wait_for("window.__homeDigests === 1")
    page.wait_for(SIGNED_IN_HOME)
    start = len(site.api.calls)
    text = "Alice Zephyr written while Alice was shown"
    page.type_into(HOME_INPUT, text)
    press(page, "pointer")
    page.wait_for("document.querySelector('[data-testid=\"home-composer-status\"]').textContent === "
                  + json.dumps(PREPARING))
    switch_to_bob(b)
    page.wait_for("document.querySelector('[data-testid=\"home-composer-alert\"]').textContent !== ''", 15)
    after = home_state(page)
    assert after["path"] == "/" and after["draft"] == text and after["envelope"] is None, after
    assert "account signed in on this browser changed" in after["alert"]
    assert chats(site, start) == []


def test_an_ordinary_anonymous_send_still_needs_one_press(homes):
    open_window, site, home = homes
    page = home(ready="document.querySelector('[data-testid=\"link-create-account-hero\"]')")
    start, sent = len(site.api.calls), len(site.api.sent)
    page.type_into(HOME_INPUT, "an anonymous question")
    press(page, "keyboard")
    page.wait_for("document.body.innerText.includes('A temporary reply')", 20)
    settle(page, 0.6)
    assert [c["expected"] for c in chats(site, start)] == ["anonymous"] and accepted(site, sent) == [None]


# --- AUTH-02-CANCEL: End & erase cancels a pending homepage message for good -------------------------------------

def erase(page):
    page.wait_for("!document.getElementById('erase-btn').disabled")
    page.click_selector("#erase-btn")
    page.wait_for("document.getElementById('erase-dialog').open")
    page.click_selector("#erase-dialog-confirm")


FIXTURE_SPACE = "Alice Zephyr Merger"     # Alice's own Space (test_account_protected_state.py), not erased text.
ERASED_TEXT = """const label = %s;
const text = document.body.innerText;
// The Space's name as the Spaces navigation (51a8e0d) shows it: the name element of a Space's row in the sidebar or
// the drawer, rendered, holding exactly that name and nothing else.
const labels = [...document.querySelectorAll('#spaces-side-tree > li.nav-space > .nav-space-toggle > .nav-name, '
  + '#spaces-drawer-tree > li.nav-space > .nav-space-toggle > .nav-name')]
  .filter(e => e.getClientRects().length > 0 && e.textContent === label && e.innerText.trim() === label);
return { text, zephyrs: (text.match(/Zephyr/g) || []).length, labels: labels.length };""" % json.dumps(FIXTURE_SPACE)


def no_erased_text(page):
    """Nothing of the erased message is on the page. Since the owner-approved /app/ navigation (51a8e0d) the Spaces
    navigation lists the signed-in account's own Spaces, Alice's fixture Space among them; its one name element there
    is the only "Zephyr" allowed. Every other "Zephyr" on the page -- anywhere else, or that element holding anything
    but that exact name -- would be erased text."""
    seen = page.eval(ERASED_TEXT)
    return seen["zephyrs"] == seen["labels"], seen


@pytest.mark.parametrize("after_send_window", [False, True])
def test_review_confirmed_end_and_erase_cancels_a_pending_comparison(homes, after_send_window):
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(page, "Alice Zephyr homepage message canceled with End and erase")
    page.wait_for("window.__digests === 1")
    page.type_into("#composer-input", "Local unsent draft to erase")
    erase(page)
    cleared = state(page)
    assert cleared["draft"] == "" and chats(site, start) == []
    shift = SHIFT_CLOCK.format(ms=9000).replace("return true;", "") if after_send_window else ""
    page.eval(shift + "window.__releaseDigest(); return true;")
    settle(page, 1.0)
    after = state(page)
    clean, seen = no_erased_text(page)
    assert chats(site, start) == [] and after["draft"] == "" and clean, (after, seen)
    assert "cancelled with this conversation" in after["notice"]


def test_a_cancelled_message_stays_cancelled_after_the_same_account_is_confirmed_again(homes):
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(page, "Alice Zephyr cancelled then reconfirmed")
    page.wait_for("window.__digests === 1")
    page.type_into("#composer-input", "something to erase")
    erase(page)
    return_to_view(page)                                             # Same account confirmed again.
    page.wait_for("document.documentElement.getAttribute('data-account-check') === null")
    page.eval("window.__releaseDigest(); return true;")
    settle(page, 1.2)
    after = state(page)
    assert page.eval("return window.__digests;") == 1                # No renewed comparison was even started.
    clean, seen = no_erased_text(page)
    assert chats(site, start) == [] and after["draft"] == "" and clean, (after, seen)


def test_a_cancelled_message_cannot_be_replayed(homes):
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    capture = "if (location.pathname === '/app/') window.__incoming = sessionStorage.getItem('kalillac.handoff');"
    page = home(extra=(HOLD_DIGEST, capture))
    start = len(site.api.calls)
    send_from_homepage(page, "Alice Zephyr cancelled then replayed")
    page.wait_for("window.__digests === 1")
    envelope = page.eval("return window.__incoming;")
    page.type_into("#composer-input", "something to erase")
    erase(page)
    page.eval("sessionStorage.setItem('kalillac.handoff', " + json.dumps(envelope) + "); return true;")
    page.open("/app/", ready=COMPOSER)
    settle(page, 1.0)
    after = state(page)
    clean, seen = no_erased_text(page)
    assert chats(site, start) == [] and after["draft"] == "" and clean, (after, seen)


def test_text_typed_while_a_message_is_decided_is_kept_and_nothing_is_sent(homes):
    """Typing in the chat while the homepage message is still being compared: the message is added above the typed
    text, unsent (never replaced, never sent by itself)."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_DIGEST,))
    start = len(site.api.calls)
    send_from_homepage(page, "Alice Zephyr homepage question")
    page.wait_for("window.__digests === 1")
    page.type_into("#composer-input", "typed in the chat meanwhile")
    page.eval("window.__releaseDigest(); return true;")
    page.wait_for(NOTICE_SHOWN)
    settle(page, 0.6)
    after = state(page)
    assert chats(site, start) == []
    assert after["draft"] == "Alice Zephyr homepage question\n\ntyped in the chat meanwhile", after
    assert "added above what you typed" in after["notice"]

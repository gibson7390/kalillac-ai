"""Phase 4C.2 account recheck: a homepage Send is one submission intent, bound to the account context it was pressed
in and to one deadline from that press. Real windows of one headless Chrome against the real homepage and chat and the
project's fake account API (which enforces the expected-account contract).

The independent review of c3432df confirmed:
  HANDOFF-ORIGIN-01   a Send pressed while the page could not say who is signed in asked again, heard Alice, then
                      waited for her plan; an account change meanwhile let the same Send be bound to Bob, and Alice's
                      text was sent under Bob's account;
  HANDOFF-TIMEOUT-01  the ten-second deadline started only after that recheck and its plan lookup, so a held answer
                      left Send pending indefinitely, and a late answer then submitted it.
Here the Send is bound to its own recheck's account answer (never the plan, never a later answer); any change of
session afterwards, the same account included, cancels it; and the deadline counts from the press. Faults are injected
into the synthetic browser only; the host clock is never changed. Every account is fabricated."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import json
import time

import pytest

from test_account_cross_window import ALICE, settle, sign_in
from test_account_protected_state import (browser, notify, switch_to_bob, windows)  # noqa: F401
from test_account_cross_window import sign_out
from test_chat_account_initialization import ALICE_ID, RECORDER, accepted, chats
from test_handoff_lifecycle import HOLD_HOME_DIGEST, HOME_INPUT, PREPARING, home_state, homes, press  # noqa: F401

ALERT = "document.querySelector('[data-testid=\"home-composer-alert\"]').textContent"
ALERT_SHOWN = ALERT + " !== ''"
IS_PREPARING = "document.querySelector('[data-testid=\"home-composer-status\"]').textContent === " + json.dumps(PREPARING)
UNRESOLVED_HOME = "document.querySelector('[data-testid=\"link-create-account-hero\"]')"
ALICE_SHOWN = "document.querySelector('[data-testid=\"link-spaces-hero\"]')"
REPLIED = "document.body.innerText.includes('A temporary reply')"
CHANGED = "account signed in on this browser changed"
TIMED_OUT = "taking longer than expected"
DEADLINE_S = 10.0
# The homepage's own account requests, under test control (the chat and the account pages are untouched). Held
# requests honour their AbortSignal, as the network does. `failMe` answers that many /me requests with 503 (the page
# then cannot say who is signed in); `holdMe` and `holdPlan` hold /me and /entitlements until released (never, for the
# plan).
CONTROL = """
if (location.pathname === '/') {
  const fetch = window.fetch.bind(window);
  const c = window.__control = Object.assign({failMe: 0, holdMe: false, holdPlan: false}, window.__controlInit || {});
  c.meCalls = 0; c.heldMe = []; c.planHeld = 0; c.planAborted = 0;
  const later = (url, init, list, onAbort) => new Promise((resolve, reject) => {
    let gone = false;
    const signal = init && init.signal;
    if (signal) signal.addEventListener('abort', () => {
      gone = true; if (onAbort) onAbort();
      reject(new DOMException('synthetic delay aborted', 'AbortError'));
    }, {once: true});
    list.push(() => { if (!gone) resolve(fetch(url, init)); });
  });
  window.__releaseMe = () => { c.holdMe = false; const all = c.heldMe.splice(0); all.forEach(r => r()); return all.length; };
  window.fetch = (url, init) => {
    const path = String(url);
    if (path === '/api/account/me') {
      c.meCalls++;
      if (c.failMe > 0) {
        c.failMe--;
        return Promise.resolve(new Response(JSON.stringify({error: 'synthetic_unavailable'}),
          {status: 503, headers: {'Content-Type': 'application/json'}}));
      }
      if (c.holdMe) return later(url, init, c.heldMe);
    }
    if (path === '/api/account/entitlements' && c.holdPlan) {
      c.planHeld++;
      return later(url, init, [], () => { c.planAborted++; });
    }
    return fetch(url, init);
  };
}
"""


def control(**init):
    return "window.__controlInit = " + json.dumps(init) + ";"


def unresolved_home(home, extra=(), **init):
    """Alice is signed in, but the homepage's first account answer failed: it cannot say who is signed in, and its
    next Send asks again. Cross-window notices stay enabled (RECORDER only)."""
    page = home(extra=(control(failMe=1, **init), CONTROL) + tuple(extra), scripts=(RECORDER,), wait=False)
    page.wait_for("window.__control.meCalls === 1 && " + UNRESOLVED_HOME)
    settle(page, 0.3)
    return page


def nothing_handed_over(page, site, start, text):
    after = home_state(page)
    assert after["path"] == "/" and after["draft"] == text, after
    assert after["envelope"] is None and after["record"] is None, after
    assert chats(site, start) == [], after
    return after


def seconds_until(page, condition, limit=20.0):
    began = time.monotonic()
    page.wait_for(condition, limit)
    return time.monotonic() - began


# --- HANDOFF-ORIGIN-01: the recheck's account answer binds the Send; nothing later can rebind it ------------------

@pytest.mark.parametrize("mode", ["pointer", "keyboard"])
def test_the_recheck_account_answer_binds_the_send_without_waiting_for_the_plan(homes, mode):
    """Account answer before membership, and membership that never settles: the Send is handed over under the account
    its recheck named, well within the deadline, exactly once."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = unresolved_home(home, holdPlan=True)
    text = f"Alice Zephyr sent while her plan never answers ({mode})"
    page.type_into(HOME_INPUT, text)
    start, sent = len(site.api.calls), len(site.api.sent)
    began = time.monotonic()
    press(page, mode)
    page.wait_for(REPLIED, 20)
    elapsed = time.monotonic() - began
    settle(page, 0.8)
    assert elapsed < DEADLINE_S, elapsed
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]
    assert [c["body"]["message"] for c in chats(site, start)] == [text]
    assert accepted(site, sent) == [ALICE["email"]]


def test_an_account_change_after_the_recheck_answered_cancels_the_send(homes):
    """The review's HANDOFF-ORIGIN-01 sequence, with the Send still pending after its recheck named Alice: here its
    tag is held (the plan no longer delays it). Bob signs in through the other window; the Send is cancelled at once
    and never acquires Bob's origin, even once everything it waited for is released."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = unresolved_home(home, extra=(HOLD_HOME_DIGEST,), holdPlan=True)
    text = "Alice Zephyr message whose recheck identified Alice before the account changed"
    page.type_into(HOME_INPUT, text)
    start = len(site.api.calls)
    press(page, "keyboard")
    page.wait_for("window.__homeDigests === 1 && window.__control.planHeld === 1 && " + ALICE_SHOWN)
    pending = home_state(page)
    assert pending["status"] == PREPARING and pending["disabled"] and pending["envelope"] is None, pending
    switch_to_bob(b)
    page.wait_for(ALERT_SHOWN, 15)
    assert CHANGED in home_state(page)["alert"]
    page.wait_for("window.__homeDigests === 2", 15)                  # Bob's own tag, for Bob's own later Sends.
    page.eval("window.__releaseHomeDigest(); return true;")          # Bob's tag ready...
    settle(page, 1.2)
    after = nothing_handed_over(page, site, start, text)             # ...and still nothing of Alice's under Bob.
    assert CHANGED in after["alert"] and not after["disabled"], after


@pytest.mark.parametrize("change", ["notice", "same-account-sign-in"])
def test_same_account_revalidation_supersedes_an_older_send(homes, change):
    """Alice is known and the Send waits for its tag. The session is then revalidated (a notice from another window,
    or Alice signing out and in again there): the answer names Alice again, but in a new context. The old Send is
    cancelled, not continued; a fresh Send then goes through once."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = home(extra=(HOLD_HOME_DIGEST,), scripts=(RECORDER,), wait=False)
    page.wait_for("window.__homeDigests === 1 && " + ALICE_SHOWN)
    text = f"Alice Zephyr older Send superseded by a revalidation ({change})"
    page.type_into(HOME_INPUT, text)
    start = len(site.api.calls)
    press(page, "pointer")
    page.wait_for(IS_PREPARING)
    if change == "notice":
        notify(b)
    else:
        sign_out(b)
        sign_in(b, ALICE)
    page.wait_for(ALERT_SHOWN, 15)
    assert CHANGED in home_state(page)["alert"]
    page.wait_for("window.__homeDigests === 2 && " + ALICE_SHOWN, 15)  # Alice again, with a new tag.
    page.eval("window.__releaseHomeDigest(); return true;")
    settle(page, 1.0)
    nothing_handed_over(page, site, start, text)
    press(page, "keyboard")                                          # A fresh, intentional Send.
    page.wait_for(REPLIED, 20)
    settle(page, 0.6)
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]


def test_an_account_change_during_the_recheck_cancels_the_send_at_once(homes):
    """The recheck's own account answer is held; Bob signs in through the other window meanwhile. The Send is cancelled
    when the session changes hands, without waiting for the held answer or the deadline, and releasing every held
    answer afterwards hands nothing over."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = unresolved_home(home, holdMe=True)
    text = "Alice Zephyr text while her recheck is held"
    page.type_into(HOME_INPUT, text)
    start = len(site.api.calls)
    began = time.monotonic()
    press(page, "keyboard")
    page.wait_for("window.__control.heldMe.length === 1")
    switch_to_bob(b)
    page.wait_for(ALERT_SHOWN, 15)
    assert time.monotonic() - began < DEADLINE_S
    assert CHANGED in home_state(page)["alert"]
    page.eval("window.__releaseMe(); return true;")
    page.wait_for(ALICE_SHOWN, 15)                                   # The page now shows Bob's session.
    settle(page, 1.0)
    nothing_handed_over(page, site, start, text)


# --- HANDOFF-TIMEOUT-01: one deadline from the press; nothing late can revive the Send ---------------------------

@pytest.mark.parametrize("held", ["account", "tag"])
def test_the_deadline_counts_from_the_press_and_late_answers_cannot_revive_the_send(homes, held):
    """The recheck's account answer, or the tag that follows it, is held. Ten seconds after the press the Send ends:
    text kept, Send usable, an explanation. Releasing what was held then writes and sends nothing; one fresh Send
    goes through once."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = unresolved_home(home, extra=(HOLD_HOME_DIGEST,) if held == "tag" else (), holdMe=held == "account")
    text = f"Alice Zephyr deadline while the {held} is held"
    page.type_into(HOME_INPUT, text)
    start = len(site.api.calls)
    began = time.monotonic()
    press(page, "pointer")
    page.wait_for("window.__control.heldMe.length === 1" if held == "account" else "window.__homeDigests === 1")
    page.wait_for(ALERT_SHOWN, 20)
    elapsed = time.monotonic() - began
    assert DEADLINE_S - 0.5 <= elapsed <= DEADLINE_S + 2.5, elapsed
    expired = nothing_handed_over(page, site, start, text)
    assert TIMED_OUT in expired["alert"] and not expired["disabled"] and expired["status"] == "", expired
    page.eval("window.__releaseMe(); return true;" if held == "account" else "window.__releaseHomeDigest(); return true;")
    page.wait_for(ALICE_SHOWN, 15)
    settle(page, 1.2)
    late = nothing_handed_over(page, site, start, text)
    assert TIMED_OUT in late["alert"], late                         # The late answer changed nothing.
    press(page, "keyboard")
    page.wait_for(REPLIED, 20)
    settle(page, 0.6)
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]
    assert [c["body"]["message"] for c in chats(site, start)] == [text]


@pytest.mark.parametrize("how", ["edit", "leave"])
def test_editing_or_leaving_during_the_recheck_cancels_the_send(homes, how):
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = unresolved_home(home, holdMe=True)
    text = "Alice Zephyr draft during a held recheck"
    page.type_into(HOME_INPUT, text)
    start = len(site.api.calls)
    press(page, "keyboard")
    page.wait_for("window.__control.heldMe.length === 1")
    if how == "edit":
        page.type_into(HOME_INPUT, " revised")
        text += " revised"
    else:
        page.eval("dispatchEvent(new PageTransitionEvent('pagehide', {persisted: false})); "
                  "dispatchEvent(new PageTransitionEvent('pageshow', {persisted: false})); return true;")
    # A synthetic page event is rendered on a later task, not at once: wait for the cancelled state.
    page.wait_for("document.querySelector('[data-testid=\"home-composer-status\"]').textContent === '' && "
                  "!document.querySelector('[data-testid=\"button-home-send\"]').disabled", 5)
    cancelled = home_state(page)
    assert cancelled["status"] == "" and not cancelled["disabled"], cancelled
    page.eval("window.__releaseMe(); return true;")
    page.wait_for(ALICE_SHOWN, 15)
    settle(page, 1.0)
    nothing_handed_over(page, site, start, text)
    press(page, "pointer")
    page.wait_for(REPLIED, 20)
    settle(page, 0.6)
    assert [c["body"]["message"] for c in chats(site, start)] == [text]


@pytest.mark.parametrize("mode", ["pointer", "keyboard"])
def test_an_ordinary_send_that_rechecks_happens_exactly_once(homes, mode):
    """Nothing held: the recheck answers, the Send is handed over promptly, and a second press meanwhile adds
    nothing."""
    open_window, site, home = homes
    b = open_window()
    sign_in(b, ALICE)
    page = unresolved_home(home)
    text = f"Alice Zephyr ordinary rechecked Send ({mode})"
    page.type_into(HOME_INPUT, text)
    start, sent = len(site.api.calls), len(site.api.sent)
    press(page, mode)
    page.try_eval("document.querySelector('[data-testid=\"button-home-send\"]').click(); return true;")
    page.wait_for(REPLIED, 20)
    settle(page, 1.0)
    assert [c["expected"] for c in chats(site, start)] == [ALICE_ID]
    assert [c["body"]["message"] for c in chats(site, start)] == [text]
    assert accepted(site, sent) == [ALICE["email"]]

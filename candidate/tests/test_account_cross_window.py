"""Phase 4C.2 final correction: a sign-in or sign-out in one window reaches every other window of the same browser.

Real windows: several pages of one headless browser, sharing its cookies, against the built site, the real chat
(frontend/app.js) and a deterministic fake of the account contracts on one loopback origin (test_account_ui's).
Window A shows a name; window B signs out and in through the account pages' own interface; A must drop the name at
once, without any change of visibility, and show a name again only from a fresh server answer.

The notice between windows is one generic word, "auth-changed", on a same-origin BroadcastChannel: it carries no
name, address, id, session, plan or content, it is never stored, and it never establishes anything by itself."""
from __future__ import annotations

import json
import re
import shutil
import time
import uuid

import pytest

from test_account_ui import (EMAIL, FETCH_RECORDER, PASSWORD, AccountPage, AccountSite, FakeAccountApi, Raw,
                             browser_page, open_tab, require_browser_and_build)
from test_homepage_handoff import FRONTEND, INDEX_HTML, SITE_SRC

DESKTOP = (1280, 800)
ALICE = {"email": EMAIL, "password": PASSWORD, "name": "Alice Private"}
BOB = {"email": "bob.current@example.com", "password": "another long passphrase 99", "name": "Bob Current"}
SIGNAL = "auth-changed"
CHANNEL = "kalillac-account"
GREETING = "document.getElementById('empty-greeting')"
CHAT_READY = "document.getElementById('composer-input') && document.getElementById('app-plan') && /Free|Premium/.test(document.getElementById('app-plan').textContent)"
GREETING_READY = "document.querySelector('[data-testid=\"account-greeting\"]')"


class TwoAccountApi(FakeAccountApi):
    """test_account_ui's fake with two accounts (one signed in at a time, as one browser's cookie allows), the
    Spaces question the chat asks to learn whether it is signed in, and its plan question."""

    def reset(self, **kwargs):
        super().reset(**kwargs)
        with self.lock:
            self.current = ALICE
            # Answers meant for the chat window only (its GET /me is the one whose Referer is the chat): every other
            # window asks too when it hears a notice, and must not take them.
            self.chat_answers: list = []

    def chat_answer(self, response=None, hold=False):
        """The chat's next GET /me answers `response` (or the default); held until released when `hold`."""
        from test_account_ui import Gate
        gate = Gate(response)
        if not hold:
            gate.release()
        with self.lock:
            self.chat_answers.append(gate)
        return gate

    def handle(self, method, path, headers, raw):
        if (method, path) == ("GET", "/api/account/me") and (headers.get("Referer") or "").split("?")[0].endswith("/app/"):
            with self.lock:
                gate = self.chat_answers.pop(0) if self.chat_answers else None
            if gate is not None:
                gate.arrived.set()
                assert gate.released.wait(15), "a held chat answer was never released"
                if gate.response is not None:
                    with self.lock:
                        self.calls.append({"method": method, "path": path, "body": None, "cookie": True})
                    return gate.response
        return super().handle(method, path, headers, raw)

    def user(self):
        found = super().user()
        found["user"]["email"] = self.current["email"]
        found["user"]["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, self.current["email"]))
        if self.display_name is not None:
            found["user"]["display_name"] = self.current["name"]
        return found

    def default(self, method, path, body, authed, session):
        if (method, path) == ("POST", "/api/account/login") and isinstance(body, dict) and set(body) == {"email", "password"}:
            for account in (ALICE, BOB):
                if body["email"] == account["email"] and body["password"] == account["password"]:
                    self.current = account
                    cookie = uuid.uuid4().hex
                    self.sessions.add(cookie)
                    self.owners[cookie] = str(uuid.uuid5(uuid.NAMESPACE_URL, account["email"]))
                    return 200, self.user(), {"Set-Cookie": f"kalillac_account={cookie}; HttpOnly; Path=/; SameSite=Lax"}
            return 401, {"error": "invalid_credentials"}, {}
        if (method, path) == ("GET", "/api/spaces"):
            return (200, {"spaces": [], "next_cursor": None}, {}) if authed else (401, {"error": "not_authenticated"}, {})
        return super().default(method, path, body, authed, session)


class ChatAccountSite(AccountSite):
    """The account site, with the chat at /app/ marked as an accounts and Spaces deployment (as a release marks it)."""

    def __init__(self):
        super().__init__()
        self.api = TwoAccountApi()

    def route(self, raw_path):
        path = raw_path.split("?", 1)[0]
        if path == "/app/":
            # The real chat page exactly as released (no test instrumentation in it), with the deployment's marks.
            body = INDEX_HTML.read_bytes()
            assert body.count(b'<html lang="en"') == 1
            body = body.replace(b'<html lang="en"', b'<html lang="en" data-kalillac-accounts="on" data-kalillac-spaces="on"', 1)
            return 200, "text/html; charset=utf-8", body
        return super().route(raw_path)


# The notices a window receives on the channel, and whether the browser offers the channel at all.
LISTENER = """
(() => {
  window.__notices = [];
  if (typeof BroadcastChannel === 'function') {
    const listen = new BroadcastChannel('kalillac-account');
    listen.addEventListener('message', (event) => window.__notices.push(event.data));
  }
})();
"""
# A browser without BroadcastChannel (an older or restricted one): installed before any page script.
NO_CHANNEL = "delete window.BroadcastChannel;"


class Window(AccountPage):
    def greeting(self):
        return self.eval(f"const g = {GREETING}; return g ? {{hidden: g.hidden, text: g.textContent}} : null;")

    def account_greeting(self):
        return self.eval("const g = document.querySelector('[data-testid=\"account-greeting\"]'); return g ? g.textContent : null;")

    def me_requests(self):
        return len([f for f in self.fetches() if f["url"] == "/api/account/me"])

    def body_text(self):
        return self.eval("return document.body ? document.body.textContent : '';")

    def visible(self):
        return self.eval("return document.visibilityState;") == "visible"

    def page_errors(self):
        return [e for e in self.dt.events if e.get("sessionId") == self.session
                and e.get("method") == "Runtime.exceptionThrown"]


def new_window(dt, site, *, scripts=(FETCH_RECORDER, LISTENER)):
    """Another page in the same browser context (the same cookies), as a second window or tab."""
    # Its own window, so every window stays visible at once (tabs of one window would hide each other).
    target = dt.call("Target.createTarget", {"url": "about:blank", "newWindow": True})["targetId"]
    session = dt.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
    dt.call("Emulation.setDeviceMetricsOverride", {"width": DESKTOP[0], "height": DESKTOP[1], "deviceScaleFactor": 1,
                                                   "mobile": False}, session)
    for domain in ("Page.enable", "Network.enable", "Runtime.enable"):
        dt.call(domain, {}, session)
    for script in scripts:
        dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": script}, session)
    window = Window(dt, session, site)
    window.target = target
    return window


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    chrome = require_browser_and_build()
    profile = tmp_path_factory.mktemp("cross-window")
    site = ChatAccountSite()
    with site:
        with browser_page(chrome, profile, DESKTOP, False) as (dt, session):
            yield dt, site
    shutil.rmtree(profile, ignore_errors=True)


@pytest.fixture
def windows(browser):
    dt, site = browser
    site.api.reset(display_name="named")
    site.accounts_mark = True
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


def sign_in(window, account, path="/account/sign-in?next=%2Faccount"):
    window.open(path, ready="document.querySelector('#email')")
    window.type_into("#email", account["email"])
    window.type_into("#password", account["password"])
    window.key("Enter", "Enter", 13, "\r")
    window.wait_for("location.pathname === '/account' && " + GREETING_READY)


def sign_out(window):
    """Sign out through the account pages (Security, Sign out), as Codex did. An account page that has just heard
    another window's notice shows its loading state until its own check is answered (account-pages.tsx): its navigation
    is waited for, not assumed (the click used to race that check, failing intermittently under load)."""
    if window.eval("return location.pathname;") != "/account":
        window.open("/account", ready=GREETING_READY)
    window.wait_for("document.querySelector(\"[data-testid='account-tab-security']\")")
    open_tab(window, "security")
    window.click_selector("[data-testid='button-sign-out']")
    window.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")


def open_chat(window):
    window.open("/app/", ready=CHAT_READY)


def wait_greeting(window, expected, timeout=10):
    """Until the chat shows exactly `expected` ("" for none)."""
    window.wait_for(f"(() => {{ const g = {GREETING}; return g && (g.hidden ? '' : g.textContent) === {json.dumps(expected)}; }})()", timeout)


def settle(window, seconds=0.6):
    """Let the window run for a moment. A page replaced meanwhile (the chat replaces itself when another account is
    signed in) is waited through, not an error."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        window.try_eval("return 1;")                         # Keeps the browser's events flowing.
        time.sleep(0.05)


def test_codex_two_windows_sign_out_then_another_account(windows):
    """Codex's reproduction: A shows Alice; B signs out (A drops the name without any visibility change); B signs in
    as Bob (A shows Bob, only after asking the server)."""
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    a = open_window()
    open_chat(a)
    wait_greeting(a, "Hey there, Alice Private!")
    a.type_into("#composer-input", "An unsent draft")
    asked = a.me_requests()
    assert a.eval("return document.visibilityState;") == "visible"
    assert a.visible() and b.visible()
    sign_out(b)
    wait_greeting(a, "")                                     # Without A being hidden, shown or reloaded.
    assert "Alice Private" not in a.body_text()
    sign_in(b, BOB)
    wait_greeting(a, "Hey there, Bob Current!")
    # Bob's name came from the server's answer to A's own question. (A was replaced by a new page when another
    # account was confirmed, so its request count starts again: the new page asked at least once.)
    assert a.me_requests() >= 1 and asked >= 1
    assert "Alice Private" not in a.body_text()
    # Alice's unsent draft is never carried into Bob's account (Phase 4C.2 protected-state correction): it left the
    # page at the sign-out, and a different account brings nothing back.
    assert a.eval("return document.getElementById('composer-input').value;") == ""
    assert a.eval("return document.visibilityState;") == "visible"


def test_an_open_account_page_leaves_the_previous_account_at_once(windows):
    open_window, site = windows
    a = open_window()
    sign_in(a, ALICE)
    assert a.account_greeting() == "Hey there, Alice Private!"
    b = open_window()
    sign_out(b)
    a.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    assert "Alice Private" not in a.body_text()
    sign_in(b, BOB)
    a.open("/account", ready=GREETING_READY)
    assert a.account_greeting() == "Hey there, Bob Current!"


def test_every_other_window_is_told_and_the_notice_says_nothing_private(windows):
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    chat = open_window()
    open_chat(chat)
    wait_greeting(chat, "Hey there, Alice Private!")
    account = open_window()
    account.open("/account", ready=GREETING_READY)
    home = open_window()
    home.open("/", ready="document.querySelector('[data-testid=\"section-hero\"]')")
    listener = open_window()
    listener.open("/privacy", ready="document.querySelector('main')")
    assert all(w.visible() for w in (b, chat, account, home, listener))
    assert chat.greeting() == {"hidden": False, "text": "Hey there, Alice Private!"}
    sign_out(b)
    wait_greeting(chat, "")
    account.wait_for("location.pathname === '/account/sign-in'")
    home.wait_for("document.querySelector('[data-testid=\"link-sign-in-nav\"]')")
    sign_in(b, BOB)
    wait_greeting(chat, "Hey there, Bob Current!")
    settle(listener)
    notices = listener.eval("return window.__notices;")
    # One plain word per deliberate change (sign-out, sign-in): no receiver repeats it, nothing else is sent.
    assert notices == [SIGNAL, SIGNAL], notices
    for window in (chat, account, home, listener):
        assert "Alice Private" not in window.body_text()


def test_a_late_answer_from_before_the_change_never_restores_the_previous_name(windows):
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    a = open_window()
    open_chat(a)
    wait_greeting(a, "Hey there, Alice Private!")
    rogue = open_window(scripts=(FETCH_RECORDER,))
    rogue.open("/privacy", ready="document.querySelector('main')")
    # A notice makes A ask; that answer (Alice, as the server would have said then) is held until after the change.
    late = site.api.chat_answer(hold=True, response=(200, {"user": {"id": "x", "email": ALICE["email"],
                                                                  "created_at": "2026-03-14T09:30:00+00:00",
                                                                  "display_name": ALICE["name"]}}, {}))
    assert a.visible()
    rogue.eval("new BroadcastChannel('kalillac-account').postMessage('auth-changed'); return true;")
    assert late.arrived.wait(10)
    wait_greeting(a, "")                                     # Nothing shown while A waits.
    sign_out(b)
    sign_in(b, BOB)                                          # A asks again and hears Bob.
    wait_greeting(a, "Hey there, Bob Current!")
    late.release()
    settle(a)
    assert a.greeting() == {"hidden": False, "text": "Hey there, Bob Current!"}


def test_rapid_and_duplicate_notices_settle_on_the_server_answer_without_a_storm(windows):
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    a = open_window()
    open_chat(a)
    wait_greeting(a, "Hey there, Alice Private!")
    rogue = open_window(scripts=(FETCH_RECORDER,))
    rogue.open("/privacy", ready="document.querySelector('main')")
    assert a.visible() and rogue.visible()
    before = a.me_requests()
    # Ten notices at once, from a page that has not signed anyone in or out: each only makes A ask.
    rogue.eval("const c = new BroadcastChannel('kalillac-account'); for (let i = 0; i < 10; i++) c.postMessage('auth-changed'); return true;")
    settle(a, 1.0)
    asked = a.me_requests() - before
    assert 1 <= asked <= 2, asked                            # Coalesced: no request storm.
    assert a.greeting() == {"hidden": False, "text": "Hey there, Alice Private!"}   # Still Alice: the server says so.
    # Anything that is not the one generic word is ignored entirely.
    before = a.me_requests()
    rogue.eval("const c = new BroadcastChannel('kalillac-account'); c.postMessage({user: 'Mallory'}); c.postMessage('Hey'); return true;")
    settle(a, 0.6)
    assert a.me_requests() == before and a.greeting()["text"] == "Hey there, Alice Private!"
    # Rapid sign-out and sign-in in B: A ends on the server's answer.
    sign_out(b)
    sign_in(b, BOB)
    sign_out(b)
    wait_greeting(a, "")
    sign_in(b, BOB)
    wait_greeting(a, "Hey there, Bob Current!")
    assert "Alice Private" not in a.body_text()


@pytest.mark.parametrize("answer", ["unavailable", "unauthorized", "malformed", "not-json", "network"])
def test_after_a_notice_a_failed_answer_leaves_the_greeting_neutral(windows, answer):
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    a = open_window()
    open_chat(a)
    wait_greeting(a, "Hey there, Alice Private!")
    rogue = open_window(scripts=(FETCH_RECORDER,))
    rogue.open("/privacy", ready="document.querySelector('main')")
    if answer == "network":
        a.dt.call("Network.emulateNetworkConditions", {"offline": True, "latency": 0, "downloadThroughput": -1,
                                                       "uploadThroughput": -1}, a.session)
    elif answer == "unauthorized":
        # Signed out at the server, for every question from now on (a page that hears "signed out" is replaced by a
        # new one, which asks again: a single invented 401 would rightly be followed by the cookie's real answer).
        with site.api.lock:
            site.api.sessions.clear()
    else:
        site.api.chat_answer((*{
            "unavailable": (503, {"error": "account_unavailable"}),
            "malformed": (200, Raw("application/json", b"{not json")),
            "not-json": (200, Raw("text/html", b"<html>proxy</html>")),
        }[answer], {}))
    try:
        assert a.visible() and a.greeting() == {"hidden": False, "text": "Hey there, Alice Private!"}
        rogue.eval("new BroadcastChannel('kalillac-account').postMessage('auth-changed'); return true;")
        wait_greeting(a, "")
        settle(a, 0.6)
        assert a.greeting() == {"hidden": True, "text": ""}
    finally:
        if answer == "network":
            a.dt.call("Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1,
                                                           "uploadThroughput": -1}, a.session)


def test_without_broadcastchannel_the_pages_work_and_keep_their_other_protections(windows):
    """A browser without BroadcastChannel: nothing breaks, nothing is sent or heard, and the greeting still follows
    the server and the page's own visibility and navigation checks."""
    open_window, site = windows
    b = open_window()
    sign_in(b, ALICE)
    old = open_window(scripts=(NO_CHANNEL, FETCH_RECORDER))
    open_chat(old)
    wait_greeting(old, "Hey there, Alice Private!")          # The greeting itself still works.
    assert old.eval("return typeof BroadcastChannel;") == "undefined"
    account = open_window(scripts=(NO_CHANNEL, FETCH_RECORDER))
    account.open("/account", ready=GREETING_READY)
    assert account.account_greeting() == "Hey there, Alice Private!"
    sign_out(account)                                        # Signing out without the channel: no error anywhere.
    old.open("/app/", ready=CHAT_READY)                      # The page's own navigation check still applies:
    settle(old, 1.0)
    assert old.greeting() == {"hidden": True, "text": ""}    # signed out, no name.
    assert old.page_errors() == [] and account.page_errors() == []


def test_only_the_generic_word_is_ever_sent_and_only_from_two_files():
    """Static: BroadcastChannel and its postMessage exist only in site/src/auth-signal.ts and frontend/app.js,
    with one fixed channel name and one fixed payload, and nothing is ever stored."""
    files = {p: p.read_text(encoding="utf-8") for p in [*SITE_SRC.rglob("*.ts"), *SITE_SRC.rglob("*.tsx"),
                                                          FRONTEND / "app.js"]}
    users = {p.name for p, text in files.items() if re.search(r"\bBroadcastChannel\b", text)}
    assert users == {"auth-signal.ts", "app.js"}
    signal = (SITE_SRC / "auth-signal.ts").read_text(encoding="utf-8")
    chat = (FRONTEND / "app.js").read_text(encoding="utf-8")
    assert "const CHANNEL_NAME = 'kalillac-account';" in signal and "const AUTH_CHANGED = 'auth-changed';" in signal
    assert re.findall(r"\.postMessage\(([^)]*)\)", signal) == ["AUTH_CHANGED"]
    assert 'var AUTH_CHANNEL_NAME = "kalillac-account";' in chat and 'var AUTH_CHANGED = "auth-changed";' in chat
    assert re.findall(r"\.postMessage\(([^)]*)\)", chat) == ["AUTH_CHANGED"]
    for source in (signal, chat):
        assert "event.data !== AUTH_CHANGED" in source       # Anything else received is ignored.

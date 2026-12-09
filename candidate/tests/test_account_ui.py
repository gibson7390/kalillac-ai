"""Account UI: the built site's /account pages against a deterministic fake API.

Everything is served from one loopback origin: the built site (site/dist/public)
plus a fake implementation of the account, recovery, verification, entitlement
and billing contracts. The browser runs through the repository's isolated CDP
harness, which resolves no host name except loopback and sends every
non-loopback connection to a dead local proxy. A Stripe redirect is therefore
observed as the navigation the page requests (it fails at that proxy); nothing
reaches Resend, Stripe, DNS, production or any other origin.

Navigations are deliberately not paused with the DevTools Fetch domain: while
a cross-origin navigation request is paused, Chromium holds the page session's
commands, so a test waiting on that session can never answer the pause.
"""
from __future__ import annotations

import http.server
import json
import re
import shutil
import threading
import time
import uuid

import pytest

from test_homepage_handoff import (
    APP_TSX, SITE_DIST, SITE_SRC, Site, browser_page, require_browser_and_build,
)
from test_route_navigation import Page

ACCOUNT_SRC = SITE_SRC / "account"
EMAIL = "member@example.com"
PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "another long passphrase 42"
# Canonical 32-byte URL-safe tokens (43 characters; the last carries 4 bits).
TOKEN = ("Kx9_-Qm3Tz" * 5)[:42] + "g"
OTHER_TOKEN = ("bR7-pLw2_N" * 5)[:42] + "A"
CREATED_AT = "2026-03-14T09:30:00+00:00"
USER_ID = str(uuid.UUID(int=0x1234567890ABCDEF1234567890ABCDEF))
DESKTOP, PHONE, NARROW = (1440, 900), (390, 844), (320, 640)
TABLET, LANDSCAPE = (768, 1024), (844, 390)

# Records every fetch: what it asked for, and whether the address still held a
# fragment when it was made. Test instrumentation only.
FETCH_RECORDER = """
(() => {
  const original = window.fetch.bind(window);
  window.__fetches = [];
  window.fetch = (input, init = {}) => {
    let keys = null;
    try { keys = init.body ? Object.keys(JSON.parse(init.body)).sort() : null; } catch { keys = 'unparsed'; }
    window.__fetches.push({ url: String(input), method: init.method || 'GET', credentials: init.credentials,
      cache: init.cache, redirect: init.redirect, keys, hadFragment: window.location.hash !== '',
      contentType: (init.headers || {})['Content-Type'] || null });
    return original(input, init);
  };
  // Completed JSON reads: once one resolves, the app's await continuation runs
  // in the same task, so a test can wait for a response to be fully handled.
  window.__jsonDone = 0;
  const json = Response.prototype.json;
  Response.prototype.json = function () { return json.call(this).finally(() => { window.__jsonDone += 1; }); };
})();
"""


# --- fake same-origin API ---------------------------------------------------------------------------


class Raw:
    """A response body sent exactly as given (an HTML proxy page, malformed JSON)."""

    def __init__(self, content_type, data):
        self.content_type, self.data = content_type, data


class Gate:
    """Holds one request until the test releases it: `arrived` is set when the
    request reaches the server, and the reply is `response` (or the default)."""

    def __init__(self, response=None):
        self.arrived, self.released, self.response = threading.Event(), threading.Event(), response

    def release(self):
        self.released.set()


class FakeAccountApi:
    """The account contracts, in memory. Sessions use an HttpOnly cookie, so a
    request is authenticated only if the browser sent its credentials."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self, *, enabled=True, non_json_404=False, signed_in=False, tier="free",
              verification=None, billing=None, security=False, files=None, display_name=None,
              usage=None, storage=None, preferences=None):
        with self.lock:
            # Phase 4C.3 integration: the account's preferences, reported by /me beside the user (None: a server
            # without them, so /me reports none and the preferences route is not mounted).
            self.preferences = None if preferences is None else dict(preferences)
            self.preference_puts: list[dict] = []
            # Phase 4C.3: GET /api/account/usage and /api/account/storage, as given (None: the route is not mounted).
            # Synthetic test values only, never real customer figures.
            self.usage = usage
            self.storage = storage
            # The account's display name (Phase 4C.2); None: /me names none (a server without profiles).
            self.display_name = display_name
            self.suggestions = ["NovaRaven", "ArcticFalcon", "CopperBear"]
            self.enabled, self.non_json_404 = enabled, non_json_404
            self.password = PASSWORD
            self.sessions: set[str] = set()
            self.pending_cookie = None
            if signed_in:
                cookie = uuid.uuid4().hex
                self.sessions.add(cookie)
                self.pending_cookie = cookie
            self.tier = tier
            # None: verification off (no email_verified field); else verified?
            self.verified = verification
            self.billing = billing
            # False: the server's account-security mode is off (the routes are not mounted).
            self.security = security
            # None: not a files deployment (/api/files is not mounted); else the account's stored files.
            self.files = None if files is None else [dict(f) for f in files]
            self.deletion_requested = False
            self.recovery_tokens = {TOKEN}
            self.verification_tokens = {TOKEN}
            self.overrides: dict[tuple[str, str], list] = {}
            self.holds: dict[tuple[str, str], list[Gate]] = {}
            self.calls: list[dict] = []
            self.registered: list[str] = []
            # Phase 4C.2 account-request ownership: the account each session belongs to (one account here; the
            # two-account fake records whom each sign-in was for), and the server's expected-account contract: a
            # request naming another account than its session's (X-Kalillac-Account) is refused with 409
            # account_changed, decided when it arrives. enforce_expected=False models a server without it.
            self.owners: dict[str, str] = {}
            self.enforce_expected = True

    def override(self, method, path, status, body=None, headers=None):
        self.overrides.setdefault((method, path), []).append((status, body, headers or {}))

    def owner_of(self, session):
        return self.owners.get(session, USER_ID)

    def hold(self, method, path, response=None):
        gate = Gate(response)
        with self.lock:
            self.holds.setdefault((method, path), []).append(gate)
        return gate

    def user(self):
        user = {"id": USER_ID, "email": EMAIL, "created_at": CREATED_AT}
        if self.verified is not None:
            user["email_verified"] = self.verified
        if self.display_name is not None:
            user["display_name"] = self.display_name
        answer = {"user": user}
        if getattr(self, "preferences", None) is not None:
            answer["preferences"] = dict(self.preferences)
        return answer

    def handle(self, method, path, headers, raw):
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = "invalid"
        cookie = re.search(r"kalillac_account=([0-9a-f]+)", headers.get("Cookie") or "")
        session = cookie.group(1) if cookie else None
        expected = headers.get("X-Kalillac-Account")
        with self.lock:
            # Decided on arrival, as the server decides when it resolves the session (a hold only delays the answer).
            changed = (expected is not None and self.enforce_expected and session in self.sessions
                       and expected != self.owner_of(session))
            # An account is expected and no live session is presented: 401, never served anonymously instead (the
            # chat's routes would otherwise be). "anonymous" without a session is anonymous, as without the header.
            unmet = (expected is not None and self.enforce_expected and expected != "anonymous"
                     and session not in self.sessions)
            self.calls.append({"method": method, "path": path, "body": body, "expected": expected,
                               "refused": changed, "unmet": unmet,
                               "content_type": headers.get("Content-Type"),
                               "cookie": bool(session), "origin": headers.get("Origin"),
                               "fetch_site": headers.get("Sec-Fetch-Site"),
                               "cache": headers.get("Cache-Control")})
            waiting = self.holds.get((method, path))
            gate = waiting.pop(0) if waiting else None
        if gate:
            # Outside the lock: other requests are served while this one waits.
            gate.arrived.set()
            assert gate.released.wait(10), "a held request was never released"
            if changed:
                return 409, {"error": "account_changed"}, {}
            if unmet:
                return 401, {"error": "not_authenticated"}, {}
            if gate.response:
                return gate.response
        if changed:
            return 409, {"error": "account_changed"}, {}
        if unmet:
            return 401, {"error": "not_authenticated"}, {}
        with self.lock:
            if not self.enabled:
                return (404, None, {}) if self.non_json_404 else (404, {"detail": "Not Found"}, {})
            queued = self.overrides.get((method, path))
            if queued:
                return queued.pop(0)
            authed = session in self.sessions
            return self.default(method, path, body, authed, session)

    def default(self, method, path, body, authed, session):
        unauth = (401, {"error": "not_authenticated"}, {})
        exact = lambda *keys: isinstance(body, dict) and set(body) == set(keys)  # noqa: E731
        if (method, path) == ("GET", "/api/account/me"):
            return (200, self.user(), {}) if authed else unauth
        if (method, path) == ("POST", "/api/account/login"):
            if not exact("email", "password"):
                return 400, {"error": "invalid_body"}, {}
            if body["email"] == EMAIL and body["password"] == self.password:
                cookie = uuid.uuid4().hex
                self.sessions.add(cookie)
                return 200, self.user(), {"Set-Cookie": f"kalillac_account={cookie}; HttpOnly; Path=/; SameSite=Lax"}
            return 401, {"error": "invalid_credentials"}, {}
        if (method, path) == ("POST", "/api/account/register"):
            if not exact("email", "password"):
                return 400, {"error": "invalid_body"}, {}
            if body["email"] == EMAIL or body["email"] in self.registered:
                return 409, {"error": "email_already_registered"}, {}
            self.registered.append(body["email"])
            return 201, {"user": {"id": USER_ID, "email": body["email"], "created_at": CREATED_AT}}, {}
        if (method, path) == ("POST", "/api/account/logout"):
            self.sessions.discard(session)
            return 200, {"ok": True}, {"Set-Cookie": "kalillac_account=; Max-Age=0; Path=/; HttpOnly"}
        if (method, path) == ("GET", "/api/account/entitlements"):
            if not authed:
                return unauth
            paid = self.tier == "paid"
            return 200, {"entitlements": {"tier": self.tier, "saved_mode_access": paid,
                                          "higher_usage_access": paid, "persistent_memory_access": False}}, {}
        if (method, path) == ("PUT", "/api/account/profile"):
            if not exact("display_name") or not isinstance(body["display_name"], str):
                return 400, {"error": "invalid_body"}, {}
            if not authed:
                return unauth
            name = " ".join(body["display_name"].split(" ")).strip()
            if not name:
                return 422, {"error": "display_name_required"}, {}
            if len(name) > 32:
                return 422, {"error": "display_name_length"}, {}
            if any(ch in name for ch in '<>&"') or any(ord(ch) < 32 for ch in name):
                return 422, {"error": "display_name_characters"}, {}
            self.display_name = name
            return 200, {"profile": {"display_name": name}}, {}
        if (method, path) == ("GET", "/api/account/profile/suggestion"):
            if not authed:
                return unauth
            suggestion = self.suggestions.pop(0)
            self.suggestions.append(suggestion)
            return 200, {"suggestion": suggestion}, {}
        if (method, path) == ("POST", "/api/account/recovery/request"):
            return (202, {"ok": True}, {}) if exact("email") else (400, {"error": "invalid_body"}, {})
        if (method, path) == ("POST", "/api/account/recovery/confirm"):
            if not exact("token", "password"):
                return 400, {"error": "invalid_body"}, {}
            if body["token"] in self.recovery_tokens:
                self.recovery_tokens.discard(body["token"])
                self.password = body["password"]
                self.sessions.clear()
                return 200, {"ok": True}, {}
            return 400, {"error": "invalid_or_expired_token"}, {}
        if (method, path) == ("POST", "/api/account/email-verification/request"):
            if body != {}:
                return 400, {"error": "invalid_body"}, {}
            return (202, {"ok": True}, {}) if authed else unauth
        if (method, path) == ("POST", "/api/account/email-verification/confirm"):
            if not exact("token"):
                return 400, {"error": "invalid_body"}, {}
            if body["token"] in self.verification_tokens:
                self.verification_tokens.discard(body["token"])
                self.verified = True
                return 200, {"ok": True}, {}
            return 400, {"error": "invalid_or_expired_token"}, {}
        if path in ("/api/account/security", "/api/account/sessions/revoke-others",
                    "/api/account/sessions/revoke-all", "/api/account/password", "/api/account/deletion-request"):
            if not self.security:
                return 404, {"detail": "Not Found"}, {}
            if not authed:
                return unauth
            if (method, path) == ("GET", "/api/account/security"):
                return 200, {"security": {"sessions": True, "password_change": True, "deletion_request": True}}, {}
            if (method, path) == ("POST", "/api/account/sessions/revoke-others"):
                if body != {}:
                    return 400, {"error": "invalid_body"}, {}
                self.sessions = {session}
                return 200, {"ok": True}, {}
            if (method, path) == ("POST", "/api/account/sessions/revoke-all"):
                if body != {}:
                    return 400, {"error": "invalid_body"}, {}
                self.sessions.clear()
                return 200, {"ok": True}, {"Set-Cookie": "kalillac_account=; Max-Age=0; Path=/; HttpOnly"}
            if (method, path) == ("POST", "/api/account/password"):
                if not exact("current_password", "new_password"):
                    return 400, {"error": "invalid_body"}, {}
                if body["current_password"] != self.password:
                    return 403, {"error": "invalid_current_password"}, {}
                if body["new_password"] == body["current_password"]:
                    return 422, {"error": "password_unchanged"}, {}
                self.password = body["new_password"]
                self.sessions = {session}
                return 200, {"ok": True}, {}
            if (method, path) == ("POST", "/api/account/deletion-request"):
                if not exact("current_password"):
                    return 400, {"error": "invalid_body"}, {}
                if body["current_password"] != self.password:
                    return 403, {"error": "invalid_current_password"}, {}
                self.deletion_requested = True
                self.sessions.clear()
                return 200, {"ok": True}, {"Set-Cookie": "kalillac_account=; Max-Age=0; Path=/; HttpOnly"}
        if (method, path) == ("PUT", "/api/account/preferences"):
            if self.preferences is None:
                return 404, {"detail": "Not Found"}, {}
            if not isinstance(body, dict) or not body or not set(body) <= {"reasoning_mode", "response_length"}:
                return 400, {"error": "invalid_body"}, {}
            if not authed:
                return unauth
            self.preference_puts.append(dict(body))
            if "response_length" in body and body["response_length"] not in ("concise", "standard", "detailed"):
                return 422, {"error": "invalid_response_length"}, {}
            mode = body.get("reasoning_mode")
            if mode is not None and mode not in ("quick", "balanced", "deep"):
                return 422, {"error": "invalid_reasoning_mode"}, {}
            if mode == "deep" and self.tier != "paid":
                return 403, {"error": "reasoning_mode_not_allowed"}, {}
            self.preferences.update(body)
            return 200, {"preferences": dict(self.preferences)}, {}
        if (method, path) in (("GET", "/api/account/usage"), ("GET", "/api/account/storage")):
            given = self.usage if path.endswith("/usage") else self.storage
            if given is None:
                return 404, {"detail": "Not Found"}, {}
            return (200, given, {}) if authed else unauth
        if path == "/api/files" or path.startswith("/api/files/"):
            if self.files is None:
                return 404, {"detail": "Not Found"}, {}
            if not authed:
                return unauth
            if (method, path) == ("GET", "/api/files"):
                return 200, {"files": self.files, "can_add": self.tier == "paid"}, {}
            file_id = path[len("/api/files/"):]
            found = [f for f in self.files if f["id"] == file_id]
            if method == "DELETE" and found:
                self.files.remove(found[0])
                return 200, {"deleted": True}, {}
            if method == "GET" and found and found[0]["available"]:
                return 200, Raw("text/plain", b"file bytes"), {"Content-Disposition": "attachment"}
            return 404, {"error": "file_not_found"}, {}
        if path.startswith("/api/account/billing"):
            if self.billing is None:
                return 404, {"detail": "Not Found"}, {}
            if not authed:
                return unauth
            if (method, path) == ("GET", "/api/account/billing"):
                return 200, {"billing": self.billing}, {}
            if (method, path) == ("POST", "/api/account/billing/checkout"):
                return 200, {"checkout_url": "https://checkout.stripe.com/c/pay/cs_test_fake"}, {}
            if (method, path) == ("POST", "/api/account/billing/portal"):
                return 200, {"portal_url": "https://billing.stripe.com/p/session/test_fake"}, {}
        return 404, {"detail": "Not Found"}, {}


class AccountSite(Site):
    """The built site (with its flat account.html entry for every /account
    route) and the fake API on one loopback origin."""

    def __init__(self):
        super().__init__()
        self.api = FakeAccountApi()
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _reply(self, status, ctype, body, extra=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for name, value in (extra or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def _api(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                status, body, extra = site.api.handle(method, self.path.split("?", 1)[0], self.headers, raw)
                if isinstance(body, Raw):
                    self._reply(status, body.content_type, body.data, extra)
                elif body is None:
                    self._reply(status, "text/html; charset=utf-8", b"<!doctype html><p>Not found</p>", extra)
                else:
                    self._reply(status, "application/json", json.dumps(body).encode(), extra)

            def do_GET(self):
                site.http_paths.append(self.path)
                if self.path.startswith("/api/"):
                    return self._api("GET")
                if self.path == "/__session__" and site.api.pending_cookie:
                    cookie, site.api.pending_cookie = site.api.pending_cookie, None
                    return self._reply(204, "text/plain", b"",
                                       {"Set-Cookie": f"kalillac_account={cookie}; HttpOnly; Path=/; SameSite=Lax"})
                self._reply(*site.route(self.path))

            def do_POST(self):
                site.http_paths.append("POST " + self.path)
                if self.path.startswith("/api/"):
                    return self._api("POST")
                self._reply(404, "text/plain", b"")

            def do_PUT(self):
                site.http_paths.append("PUT " + self.path)
                if self.path.startswith("/api/"):
                    return self._api("PUT")
                self._reply(404, "text/plain", b"")

            def do_DELETE(self):
                site.http_paths.append("DELETE " + self.path)
                if self.path.startswith("/api/"):
                    return self._api("DELETE")
                self._reply(404, "text/plain", b"")

            def log_message(self, *args):
                pass

        self.http_paths: list[str] = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    # A deployment that offers accounts marks each of the site's pages exactly as
    # deploy/staging/build_webroot.py does; off by default, as in production today.
    accounts_mark = False
    files_mark = False         # A files deployment marks the site's pages too (data-kalillac-files).
    profile_marks = b""        # Verified profile addresses a deployment supplies for the footer.

    def route(self, raw_path):
        path = raw_path.split("?", 1)[0]
        if path == "/account" or path.startswith("/account/"):
            status, ctype, body = 200, "text/html; charset=utf-8", (SITE_DIST / "account.html").read_bytes()
        else:
            status, ctype, body = super().route(raw_path)
        if self.accounts_mark and ctype.startswith("text/html") and not path.startswith("/app/"):
            body = body.replace(b'<html lang="en">', b'<html lang="en" data-kalillac-accounts="on">', 1)
        if self.files_mark and ctype.startswith("text/html") and not path.startswith("/app/"):
            body = body.replace(b'<html lang="en"', b'<html lang="en" data-kalillac-files="on"', 1)
        if self.profile_marks and ctype.startswith("text/html") and not path.startswith("/app/"):
            body = body.replace(b'<html lang="en"', b'<html lang="en"' + self.profile_marks, 1)
        return status, ctype, body

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)


class AccountPage(Page):
    def __init__(self, dt, session, site):
        super().__init__(dt, session)
        self.site = site
        # Off-origin URLs a test expects the page to request (Stripe redirects).
        self.expected_offsite: list[str] = []

    def offsite(self):
        origin = self.site.origin + "/"
        return [u for u in self.requests() if not (u.startswith(origin) or u.startswith("data:"))]

    def wait_for_offsite(self, timeout=15):
        """Wait for the page to request an off-origin URL (the request goes
        nowhere: the harness resolves no host and proxies to a dead port)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.try_eval("return 1;")          # keeps CDP events flowing
            if self.offsite():
                return self.offsite()
            time.sleep(0.05)
        raise AssertionError("timed out waiting for an off-origin navigation")

    def open(self, path, *, ready="document.querySelector('main')"):
        self.dt.events.clear()
        self.expected_offsite.clear()
        if self.site.api.pending_cookie:
            self.dt.call("Page.navigate", {"url": self.site.origin + "/__session__"}, self.session)
            self.wait_for("document.readyState === 'complete'")
        self.dt.call("Page.navigate", {"url": self.site.origin + path}, self.session)
        self.wait_for(ready)

    def text(self, selector="main"):
        # innerText puts a blank line after each paragraph; one break is enough here.
        value = self.eval(f"return document.querySelector({json.dumps(selector)})?.innerText ?? null;")
        return None if value is None else re.sub(r"\n\s*\n+", "\n", value).strip()

    def type_into(self, selector, value):
        self.eval(f"document.querySelector({json.dumps(selector)}).focus();")
        self.dt.call("Input.insertText", {"text": value}, self.session)

    def click_selector(self, selector):
        self.eval(f"document.querySelector({json.dumps(selector)}).click();")

    def key(self, key, code, vk, text=None, shift=False):
        for kind in ("keyDown", "keyUp"):
            params = {"type": kind, "key": key, "code": code, "windowsVirtualKeyCode": vk,
                      "modifiers": 8 if shift else 0}
            if text and kind == "keyDown":
                params["text"] = text
            self.dt.call("Input.dispatchKeyEvent", params, self.session)

    def active(self):
        return self.eval("const e = document.activeElement; return e.dataset.testid || e.id || "
                         "(e.getAttribute('aria-controls') ? 'reveal:' + e.getAttribute('aria-controls') : '') || "
                         "e.textContent.trim();")

    def requests(self):
        return [e["params"]["request"]["url"] for e in self.dt.events
                if e.get("method") == "Network.requestWillBeSent"]

    def fetches(self):
        return self.eval("return window.__fetches || [];")

    def json_reads(self):
        return self.eval("return window.__jsonDone;")

    def after_json_reads(self, count):
        """Wait until `count` JSON reads have completed, then one task and one
        frame, so the app's continuation and any render it causes are done."""
        self.wait_for(f"window.__jsonDone >= {count}")
        self.eval("await new Promise(r => setTimeout(() => requestAnimationFrame(() => setTimeout(r, 0)), 0));")

    def console(self):
        return [e for e in self.dt.events if e.get("method") in ("Runtime.consoleAPICalled", "Log.entryAdded")]

    def resize(self, size, mobile):
        self.dt.call("Emulation.setDeviceMetricsOverride", {
            "width": size[0], "height": size[1], "deviceScaleFactor": 1, "mobile": mobile}, self.session)
        self.dt.call("Emulation.setTouchEmulationEnabled", {"enabled": mobile, "maxTouchPoints": 5}, self.session)


@pytest.fixture(scope="module")
def browser_site(tmp_path_factory):
    browser = require_browser_and_build()
    assert (SITE_DIST / "account.html").is_file(), "Build the site (account.html entry missing)"
    profile = tmp_path_factory.mktemp("edge-account-ui")
    site = AccountSite()
    with site:
        with browser_page(browser, profile, DESKTOP, False) as (dt, session):
            dt.call("Runtime.enable", {}, session)
            dt.call("Log.enable", {}, session)
            dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": FETCH_RECORDER}, session)
            # Dates are shown in the visitor's own time zone; pin one so the
            # expected local dates do not depend on the machine running this.
            dt.call("Emulation.setTimezoneOverride", {"timezoneId": "America/New_York"}, session)
            yield AccountPage(dt, session, site)
    shutil.rmtree(profile, ignore_errors=True)


@pytest.fixture
def page(browser_site):
    browser_site.site.api.reset()
    browser_site.site.accounts_mark = False
    browser_site.site.files_mark = False
    browser_site.site.profile_marks = b""
    browser_site.resize(DESKTOP, False)
    browser_site.dt.call("Emulation.setEmulatedMedia", {"features": [
        {"name": "prefers-reduced-motion", "value": "no-preference"}]}, browser_site.session)
    browser_site.dt.call("Network.clearBrowserCookies", {}, browser_site.session)
    yield browser_site
    # Every test leaves the browser exactly as clean as it found it.
    assert browser_site.eval("return localStorage.length + sessionStorage.length;") == 0
    assert browser_site.eval("return document.cookie;") == ""
    assert browser_site.eval("return (await indexedDB.databases()).length;") == 0
    assert [u for u in browser_site.offsite() if u not in browser_site.expected_offsite] == []
    for event in browser_site.console():
        rendered = json.dumps(event)
        for secret in (PASSWORD, NEW_PASSWORD, TOKEN, OTHER_TOKEN):
            assert secret not in rendered


def api_calls(page, path=None):
    return [c for c in page.site.api.calls if path is None or c["path"] == path]


# --- static contracts -----------------------------------------------------------------------------------


def account_sources():
    return {p.name: p.read_text(encoding="utf-8") for p in ACCOUNT_SRC.glob("*") if p.is_file()}


def test_account_module_uses_only_fixed_same_origin_paths_and_safe_fetch_options():
    api = (ACCOUNT_SRC / "account-api.ts").read_text(encoding="utf-8")
    assert re.findall(r"fetch\(", api) == ["fetch("]
    assert "credentials: 'same-origin'" in api and "cache: 'no-store'" in api and "redirect: 'error'" in api
    paths = set(re.findall(r"'(/api/[^']*)'", api))
    assert paths == {
        "/api/account/me", "/api/account/register", "/api/account/login", "/api/account/logout",
        "/api/account/entitlements", "/api/account/recovery/request", "/api/account/recovery/confirm",
        "/api/account/email-verification/request", "/api/account/email-verification/confirm",
        "/api/account/billing", "/api/account/billing/checkout", "/api/account/billing/portal",
        # Account security (V1 mode): offered only when the server's /security route answers.
        "/api/account/security", "/api/account/sessions/revoke-others", "/api/account/sessions/revoke-all",
        # What Premium would add for a Free account: the chat's own reasoning-modes answer.
        "/api/chat/reasoning-modes",
        "/api/account/password", "/api/account/deletion-request",
        # The account's stored files (a files deployment): listed here, each deleted at /api/files/<id>.
        "/api/files",
        # What this deployment's plans include (the Premium page): public and read-only.
        "/api/plan",
        # The account's display name (Phase 4C.2): saved, and another one suggested, for the session's account only.
        "/api/account/profile", "/api/account/profile/suggestion",
        # Today's responses and the stored-file space (Phase 4C.3): the server's own figures, for this account only.
        "/api/account/usage", "/api/account/storage",
        # The account's preferences (Phase 4C.3 integration): saved for the session's account only.
        "/api/account/preferences",
    }
    assert "'checkout.stripe.com'" in api and "'billing.stripe.com'" in api
    for name, source in account_sources().items():
        for forbidden in (r"\bconsole\.", r"\blocalStorage\b", r"\bsessionStorage\b", r"\bindexedDB\b",
                          r"document\.cookie", r"\bpushState\b", r"https?://(?!checkout\.stripe\.com|billing\.stripe\.com)",
                          r"dangerouslySetInnerHTML", r"\bpostMessage\b", r"\bsendBeacon\b"):
            assert not re.search(forbidden, source), (name, forbidden)
    pages = (ACCOUNT_SRC / "account-pages.tsx").read_text(encoding="utf-8")
    # The only history change scrubs the fragment in place.
    assert pages.count("replaceState") == 1
    assert "window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search)" in pages
    # Password inputs are uncontrolled: React never mirrors them into an attribute. The only exception is a select's
    # fixed <option> list (the file list's order and filters), and it is narrow: every option's value is a string
    # literal or one of exactly two names, each bound only from fixed lists that hold no account data (the sort orders
    # and the file-type groups). Any other expression in an option -- an email, a name, an id -- fails here.
    options = re.findall(r"<option [^>]*>", pages)
    assert options, "the file tools' options are expected"
    for option in options:
        value = re.search(r' value=(\{[^}]*\}|"[^"]*")', option)
        assert value and (value.group(1).startswith('"') or value.group(1) in ("{sort}", "{group}")), option
    assert "{SORTS.map((sort) => <option key={sort} value={sort}>{SORT_LABELS[sort]}</option>)}" in pages
    assert "{groups.map(([group, n]) => <option key={group} value={group}>{FILE_GROUP_LABELS[group]} ({n})</option>)}" in pages
    assert "const SORTS = Object.keys(SORT_LABELS) as FileSort[];" in pages and "const groups = groupsPresent(all);" in pages
    assert "value={" not in re.sub(r"<option [^>]*>", "", pages) and "defaultValue" not in pages


def test_the_sites_account_entry_points_exist_only_where_the_deployment_offers_accounts():
    app = APP_TSX.read_text(encoding="utf-8")
    home = app[app.index("function HomePage()"):app.index("type DocSectionProps")]
    header = app[app.index("function SiteHeader("):app.index("function SiteFooter(")]
    footer = app[app.index("function SiteFooter("):app.index("function prefersReducedMotion()")]
    # The deployment's mark is the only switch, read once from the page's <html> element (no request).
    assert app.count("const ACCOUNTS_OFFERED = document.documentElement.getAttribute('data-kalillac-accounts') === 'on';") == 1
    for part in (home, header, footer):
        assert "/account" not in part                               # Paths come from ACCOUNT_PATHS only.
    # The footer's one account link, Premium, renders only inside the switch and goes to the Premium page.
    footer_premium = "{ACCOUNTS_OFFERED && <Link href={ACCOUNT_PATHS.premium} data-testid=\"link-footer-premium\">Premium</Link>}"
    assert footer.count(footer_premium) == 1
    # The link to Premium's billing terms (a public page, /premium-terms) is shown only inside the same switch.
    footer_terms = "{ACCOUNTS_OFFERED && <Link href=\"/premium-terms\" data-testid=\"link-footer-premium-terms\">Premium terms</Link>}"
    assert footer.count(footer_terms) == 1
    assert footer.count("ACCOUNT_PATHS") == 1 and footer.count("ACCOUNTS_OFFERED") == 2
    assert "  premium: '/account/premium'," in (ACCOUNT_SRC / "account-routes.ts").read_text(encoding="utf-8")
    # Every account link in the header and on the homepage sits inside an ACCOUNTS_OFFERED block.
    for part, expected in ((header, 4), (home, 1)):
        assert len(re.findall(r"<Link href=\{ACCOUNT_PATHS\.(?:signIn|create)\}", part)) == expected
        guarded = sum(block.count("<Link href={ACCOUNT_PATHS.") for block in
                      re.findall(r"\{ACCOUNTS_OFFERED && (<>.*?</>|<p .*?</p>)\}", part, re.S))
        assert guarded == expected
    # The homepage names what an account and Premium add (and links to the Premium page) only inside that switch:
    # the Premium section renders only with accounts, and what it says about files only with files as well
    # (site/src/home/home-sections.tsx reads both from OFFER, built here from the page's own marks).
    assert "{ACCOUNTS_OFFERED && <PremiumSection offer={OFFER} viewer={viewer}/>}" in home
    assert "const OFFER: Offer = { accounts: ACCOUNTS_OFFERED, files: ACCOUNTS_OFFERED && FILES_OFFERED," in app
    assert app.count("ACCOUNT_PATHS.premium") == 2 and "premiumHref: ACCOUNT_PATHS.premium" in app   # + the footer's
    # A signed-in customer's header exists only on an accounts deployment, once an account page has asked.
    assert "const signedIn = ACCOUNTS_OFFERED && presence === 'signed-in';" in app
    assert "lazy(() => import('@/account/account-pages'))" in app


def test_built_account_entry_is_noindex_and_outside_the_sitemap():
    html = (SITE_DIST / "account.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex, nofollow" />' in html
    assert '<link rel="canonical" href="https://kalillac.ai/account" />' in html
    assert "<title>Your account — Kalillac AI</title>" in html
    assert "/account" not in (SITE_DIST / "sitemap.xml").read_text(encoding="utf-8")
    index = (SITE_DIST / "index.html").read_text(encoding="utf-8")
    assert "account-pages" not in index and '<meta name="robots" content="index, follow" />' in index
    main_css = [p for p in (SITE_DIST / "assets").glob("index-*.css")]
    assert len(main_css) == 1 and ".acct" not in main_css[0].read_text(encoding="utf-8")


# --- homepage account navigation (only where the deployment offers accounts) ---------------------------------

# The homepage once the server has said who is here (Phase 4B corrections: account entries wait, unseen, for it).
HERO = "document.querySelector('[data-testid=\"section-hero\"]') && !document.querySelector('[data-account-pending]')"
ENTRY_IDS = ("link-sign-in-nav", "link-create-account-nav", "link-create-account-hero", "link-create-account-closing",
             "link-mobile-sign-in", "link-mobile-create-account", "link-premium-nav", "link-home-premium")


def shown(page, testid):
    """The element's box when it is rendered and visible, else None."""
    return page.eval(f"""const e = document.querySelector('[data-testid="{testid}"]');
      if (!e || e.offsetParent === null || getComputedStyle(e).visibility === 'hidden') return null;
      const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom];""")


def no_overflow(page):
    return page.eval("return document.documentElement.scrollWidth <= window.innerWidth;")


ACCOUNT_TABS = ("overview", "personalization", "files", "subscription", "privacy", "security")
SECTION_PATHS = {"overview": "/account", "personalization": "/account/personalization", "files": "/account/files",
                 "subscription": "/account/billing", "privacy": "/account/privacy", "security": "/account/security"}
SECTION_HEADINGS = {"overview": "acct-overview-heading", "personalization": "acct-personalization-heading",
                    "files": "acct-files-heading", "subscription": "acct-billing-heading",
                    "privacy": "acct-privacy-heading", "security": "acct-security-heading"}


def open_tab(page, name):
    """Open one of the account dashboard's sections (Overview, Personalization, My Files, Plan & billing, Privacy & data,
    Security) by pressing its link in the account navigation."""
    page.click_selector(f"[data-testid='account-tab-{name}']")
    page.wait_for(f"document.querySelector('[data-testid=\"account-panel-{name}\"]').hidden === false")


def dashboard_state(page):
    return page.eval("""return {
      tabs: [...document.querySelectorAll('.dash-tabs a')].map(t => [t.dataset.testid.replace('account-tab-', ''),
        t.getAttribute('aria-current'), t.getAttribute('href'), t.querySelector('.dash-tab-label').textContent.trim()]),
      list: [document.querySelector('nav.dash-nav').getAttribute('aria-label')],
      panels: [...document.querySelectorAll('.dash-panel')].map(p => [p.id, p.hidden, p.getAttribute('aria-labelledby')]),
      path: location.pathname,
      focus: document.activeElement ? document.activeElement.dataset.testid || document.activeElement.id || null : null };""")


def follow(page, testid, path, ready):
    page.click_selector(f"[data-testid='{testid}']")
    page.wait_for(f"location.pathname === '{path}' && {ready}")


SIGN_IN_READY = "document.querySelector('#email') && document.querySelector('#password')"
CREATE_READY = "document.querySelector('main form #email')"


def test_without_the_accounts_mark_no_page_offers_an_account_entry(page):
    for size, mobile in ((DESKTOP, False), (PHONE, True)):
        page.resize(size, mobile)
        for path in ("/", "/privacy", "/terms"):
            page.open(path, ready="document.querySelector('header')")
            if mobile:
                page.click_selector("[data-testid='button-mobile-menu']")
                page.wait_for("document.querySelector('#mobile-site-menu')")
            assert [t for t in ENTRY_IDS if page.eval(f"return !!document.querySelector('[data-testid=\"{t}\"]');")] == []
            assert page.eval("return !!document.querySelector('[data-testid=\"link-footer-premium\"]');") is False, path
            assert page.eval("return document.querySelectorAll('a[href^=\"/account\"]').length;") == 0, path


def test_with_accounts_offered_the_homepage_asks_only_who_is_signed_in(page):
    """Phase 4B corrections (the owner's finding: a signed-in Premium customer was offered Sign in, Create account and
    Upgrade). On an accounts deployment the homepage asks the server the one question the account pages ask --
    GET /api/account/me -- and, for a visitor who is not signed in, nothing else; it still loads no account code."""
    page.site.accounts_mark = True
    page.open("/", ready=HERO)
    page.wait_for("document.readyState === 'complete'")
    time.sleep(1.5)
    assert shown(page, "link-sign-in-nav") and shown(page, "link-create-account-nav")
    assert page.eval("return document.querySelector('[data-testid=\"link-footer-premium\"]').getAttribute('href');") \
        == "/account/premium"
    assert [(c["method"], c["path"]) for c in api_calls(page)] == [("GET", "/api/account/me")]
    assert not any("account-pages" in url for url in page.requests())      # No account page code or styles.
    assert page.eval("return document.querySelector('meta[name=robots]').content;") == "index, follow"


SIGNED_IN_HOME = HERO + " && document.querySelector('[data-testid=\"link-spaces-hero\"]')"


def home_state(page):
    return page.eval("""const q = s => document.querySelector(s), t = s => (q(s) || {textContent: null}).textContent;
      const seen = id => { const e = q(`[data-testid="${id}"]`);
        return !!e && e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden'; };
      return { premiumHeading: t('#premium-heading'), premiumLead: t('[data-testid="premium-lead"] p'),
        upgrade: seen('link-home-premium') ? t('[data-testid="link-home-premium"]').trim() : null,
        manage: seen('link-home-manage') ? q('[data-testid="link-home-manage"]').getAttribute('href') : null,
        yours: (q('[data-testid="plan-yours"]') || {closest: () => null}).closest('li')?.getAttribute('data-testid') || null,
        heroSpaces: seen('link-spaces-hero') ? q('[data-testid="link-spaces-hero"]').getAttribute('href') : null,
        heroCreate: !!q('[data-testid="link-create-account-hero"]'), start: seen('button-start-session'),
        closingSpaces: seen('link-spaces-closing'), closingCreate: !!q('[data-testid="link-create-account-closing"]'),
        closingChat: seen('link-closing-chat'), freeLine: t('[data-testid="plan-free"] .m-plan-line'),
        downloads: [...document.querySelectorAll('[data-testid^="sample-download-"]')].map(a => a.getAttribute('href')),
        pageText: document.body.innerText.replace(/\s+/g, ' ') };""")


@pytest.mark.parametrize("tier", ["free", "paid"])
@pytest.mark.parametrize("size,mobile", [(DESKTOP, False), (PHONE, True)])
def test_a_signed_in_customer_is_shown_their_own_way_around_the_homepage(page, tier, size, mobile):
    """Free: My Spaces, Account, Open chat and an upgrade. Premium: the same, and managing the subscription instead of
    buying it again. Temporary chat stays on offer; the sample documents stay public."""
    page.site.accounts_mark = page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier=tier)
    page.resize(size, mobile)
    page.open("/", ready=SIGNED_IN_HOME + " && document.querySelector('[data-testid=\"plan-yours\"]')")
    if mobile:
        assert shown(page, "link-sign-in-nav") is None and shown(page, "link-create-account-nav") is None
        page.click_selector("[data-testid='button-mobile-menu']")
        page.wait_for("document.querySelector('#mobile-site-menu')")
        items = page.eval("return [...document.querySelectorAll('#mobile-site-menu a, #mobile-site-menu button')]"
                          ".map(e => e.textContent.trim());")
        assert items == ["Chat", "My Spaces", "Account", "Sign out"], items
        page.key("Escape", "Escape", 27)
    else:
        assert shown(page, "link-chat-nav") and shown(page, "link-spaces-nav") and shown(page, "link-account-nav")
        assert shown(page, "button-sign-out-nav")
        assert shown(page, "link-sign-in-nav") is None and shown(page, "link-create-account-nav") is None
    state = home_state(page)
    assert state["start"] and state["heroSpaces"] == "/app/?spaces=open" and not state["heroCreate"]
    assert state["closingChat"] and state["closingSpaces"] and not state["closingCreate"]
    assert "Create an account" not in state["pageText"] and "Sign in" not in state["pageText"]
    assert len(state["downloads"]) == 4                                          # The samples stay public.
    if tier == "paid":
        assert state["premiumHeading"] == "You’re on Kalillac Premium" and state["yours"] == "plan-premium"
        assert state["manage"] == "/account/billing" and state["upgrade"] is None
        assert "Upgrade" not in state["pageText"], state["pageText"]
        assert state["freeLine"] == "Included with your Premium plan."
    else:
        assert state["premiumHeading"] == "Upgrade to Kalillac Premium" and state["yours"] == "plan-free"
        assert state["freeLine"] == "You’re on the Free plan."             # Owner correction 2026-12-03.
        assert state["upgrade"] == "Upgrade to Premium" and state["manage"] is None
    assert "Create a free account" not in state["pageText"] and "Create free account" not in state["pageText"]
    # The same two questions the account pages and the chat ask, once each; nothing else about the account.
    assert [(c["method"], c["path"]) for c in api_calls(page)] == [("GET", "/api/account/me"),
                                                                   ("GET", "/api/account/entitlements")]


def test_no_account_status_is_shown_before_the_server_answers(page):
    """Before the server has answered, the page shows neither Sign in nor My Spaces: nothing misleading flashes."""
    page.site.accounts_mark = page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier="paid")
    recorder = page.dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": """(() => {
      const seen = window.__accountFrames = [];
      const visible = id => { const e = document.querySelector(`[data-testid="${id}"]`);
        return !!e && e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden'; };
      const sample = () => {
        if (location.pathname === '/' && document.querySelector('[data-testid="section-hero"]')) {
          seen.push(['link-sign-in-nav', 'link-create-account-nav', 'link-create-account-hero', 'link-home-premium',
                     'link-create-account-closing'].filter(visible).concat(
                     /Upgrade to/.test((document.getElementById('premium-heading') || {}).textContent || '')
                       && visible('premium-lead') ? ['upgrade-heading'] : []));
        }
        if (seen.length < 400) requestAnimationFrame(sample);
      };
      requestAnimationFrame(sample);
    })();"""}, page.session)
    try:
        page.open("/", ready=SIGNED_IN_HOME + " && document.querySelector('[data-testid=\"plan-yours\"]')")
        time.sleep(0.5)
        frames = page.eval("return window.__accountFrames;")
    finally:
        page.dt.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": recorder["identifier"]}, page.session)
    assert frames and all(frame == [] for frame in frames), [f for f in frames if f][:5]


def test_refresh_and_the_way_between_the_account_page_and_the_homepage_keep_the_customers_view(page):
    page.site.accounts_mark = page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier="paid")
    page.open("/", ready=SIGNED_IN_HOME)
    page.open("/", ready=SIGNED_IN_HOME)                                       # A refresh asks again.
    page.open("/account", ready="document.querySelector('[data-testid=\"account-email\"]')")
    page.click_selector("[data-testid='link-home-brand']")                     # In-app navigation to the homepage.
    page.wait_for("location.pathname === '/' && " + SIGNED_IN_HOME
                  + " && document.querySelector('[data-testid=\"link-home-manage\"]')")
    assert home_state(page)["premiumHeading"] == "You’re on Kalillac Premium"


def test_signing_out_from_the_homepage_and_an_expired_session_show_the_visitors_view(page):
    page.site.accounts_mark = page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier="paid")
    page.open("/", ready=SIGNED_IN_HOME)
    page.click_selector("[data-testid='button-sign-out-nav']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    assert ("POST", "/api/account/logout") in [(c["method"], c["path"]) for c in api_calls(page)]
    page.open("/", ready=HERO)
    state = home_state(page)
    assert shown(page, "link-sign-in-nav") and state["heroCreate"] and state["upgrade"] == "See what Premium includes"
    assert state["premiumHeading"] == "Upgrade to Kalillac Premium" and state["yours"] is None
    # An expired session: the browser still sends its cookie, the server no longer knows it.
    page.site.api.reset(signed_in=True, tier="paid")
    page.open("/account", ready="document.querySelector('[data-testid=\"account-email\"]')")
    page.site.api.sessions.clear()
    page.open("/", ready=HERO)
    assert shown(page, "link-sign-in-nav") and home_state(page)["heroCreate"]


# ---- account-state ownership (Phase 4B final corrections) -----------------------------------------------------
# Codex reproduced late answers changing the page: a session answer after sign-out, account A's plan after account B,
# a restore during a pending plan, and stale answers on returning to a public page. Here the two questions the public
# pages ask (GET /api/account/me, GET /api/account/entitlements) are answered by a page-level double whose answers the
# test releases one by one, in a chosen order -- deterministic, no sleeps deciding the order. An aborted request still
# gets its late answer, so the page's correctness never depends on cancellation. Everything else uses the scripted
# account server as before.

ACCOUNT_DOUBLE = r"""(() => {
  const real = window.fetch.bind(window);
  const calls = window.__acct = [];
  window.fetch = (url, init) => {
    const path = String(url);
    if (path !== '/api/account/me' && path !== '/api/account/entitlements') return real(url, init);
    const call = { path, aborted: false, settled: false };
    calls.push(call);
    if (init && init.signal) init.signal.addEventListener('abort', () => { call.aborted = true; });
    return new Promise((resolve, reject) => {
      call.answer = (status, body) => { call.settled = true;
        resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })); };
      call.fail = () => { call.settled = true; reject(new TypeError('network')); };
    });
  };
})();"""


def me(email):
    return 200, {"user": {"email": email, "created_at": "2026-11-01T00:00:00Z"}}


NOT_SIGNED_IN = (401, {"error": "not_authenticated"})
SERVER_ERROR = (500, {"error": "internal_error"})


def plan(tier):
    return 200, {"entitlements": {"tier": tier}}


class AccountDouble:
    def __init__(self, page):
        self.page = page
        self.ident = page.dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": ACCOUNT_DOUBLE},
                                  page.session)["identifier"]

    def close(self):
        self.page.dt.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": self.ident}, self.page.session)

    def calls(self):
        return self.page.eval("return window.__acct.map(c => [c.path, c.settled, c.aborted]);")

    def wait_for(self, count):
        self.page.wait_for(f"window.__acct && window.__acct.length >= {count}")

    def answer(self, index, reply):
        status, body = reply
        self.page.eval(f"window.__acct[{index}].answer({status}, {json.dumps(body)});"
                       " await new Promise(r => setTimeout(r, 80)); return true;")

    def fail(self, index):
        self.page.eval(f"window.__acct[{index}].fail(); await new Promise(r => setTimeout(r, 80)); return true;")


@pytest.fixture
def double(page):
    installed = AccountDouble(page)
    yield installed
    installed.close()


def view(page):
    return page.eval("""const q = s => document.querySelector(s);
      const seen = id => { const e = q(`[data-testid="${id}"]`);
        return !!e && e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden'; };
      const lead = q('[data-testid="premium-lead"]');
      return { signIn: seen('link-sign-in-nav'), account: seen('link-account-nav'), heroSpaces: seen('link-spaces-hero'),
        heroCreate: seen('link-create-account-hero'), pending: !!q('[data-account-pending]'),
        heading: lead && getComputedStyle(lead).visibility !== 'hidden' ? q('#premium-heading').textContent : null,
        manage: seen('link-home-manage'), upgrade: seen('link-home-premium') ? q('[data-testid="link-home-premium"]').textContent.trim() : null,
        yours: (q('[data-testid="plan-yours"]') || {closest: () => null}).closest('li')?.getAttribute('data-testid') || null,
        draft: (q('#home-composer-input') || {}).value ?? null, path: location.pathname };""")


HOMEPAGE = "document.querySelector('[data-testid=\"section-hero\"]')"
RESTORE = "window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true})); return true;"


def open_home(page):
    page.site.accounts_mark = page.site.files_mark = True
    page.open("/", ready=HOMEPAGE)


def premium(page, double, first=0, email="a@example.test"):
    """Answers the homepage's check (calls `first` and `first + 1`) as `email` on Premium."""
    double.wait_for(first + 1)
    double.answer(first, me(email))
    double.wait_for(first + 2)
    double.answer(first + 1, plan("paid"))
    page.wait_for("document.querySelector('[data-testid=\"link-home-manage\"]')")


def test_a_session_answer_that_arrives_after_sign_out_changes_nothing(page, double):
    page.site.api.reset(signed_in=True)                      # A real session, so Sign out succeeds at the server.
    open_home(page)
    premium(page, double)
    # Returning to a public page asks again (call 2); before it answers, the customer signs out.
    page.click_selector("[data-testid='link-footer-privacy']")
    double.wait_for(3)
    page.click_selector("[data-testid='button-sign-out-nav']")
    page.wait_for("location.pathname === '/account/sign-in'")
    double.answer(2, me("a@example.test"))                  # The late answer says signed in.
    state = view(page)
    assert state["signIn"] and not state["account"], state
    assert ("POST", "/api/account/logout") in [(c["method"], c["path"]) for c in api_calls(page)]


@pytest.mark.parametrize("second", ["a@example.test", "b@example.test"])
def test_a_plan_asked_for_one_session_is_never_applied_to_the_next(page, double, second):
    """Restored from the back/forward cache while A's plan is pending: the old answer is dropped and the page is not
    left unknown. With another account (B) the late Premium answer for A never shows; with the same account it is
    still the new check's answer that counts."""
    open_home(page)
    double.wait_for(1)
    double.answer(0, me("a@example.test"))
    double.wait_for(2)                                       # A's plan: pending.
    page.eval(RESTORE)
    double.wait_for(3)
    double.answer(2, me(second))
    double.wait_for(4)                                       # The new session's plan: pending.
    double.answer(1, plan("paid"))                           # A's late Premium answer.
    state = view(page)
    assert state["heading"] is None and not state["manage"] and state["yours"] is None, state
    assert double.calls()[1][2] is True                      # It had been aborted, and was still ignored when it came.
    double.answer(3, plan("free"))
    page.wait_for("document.querySelector('[data-testid=\"plan-yours\"]')")
    state = view(page)
    assert state["yours"] == "plan-free" and state["upgrade"] == "Upgrade to Premium" and not state["manage"], state


def test_an_earlier_check_that_answers_last_is_ignored(page, double):
    open_home(page)
    double.wait_for(1)                                       # Check 1: pending.
    page.eval(RESTORE)
    double.wait_for(2)                                       # Check 2.
    double.answer(1, NOT_SIGNED_IN)
    page.wait_for("!document.querySelector('[data-account-pending]')")
    double.answer(0, me("a@example.test"))                   # Check 1 answers last: signed in.
    state = view(page)
    assert state["signIn"] and state["heroCreate"] and not state["heroSpaces"], state
    assert [c[0] for c in double.calls()] == ["/api/account/me", "/api/account/me"]    # No plan was asked.


def test_returning_to_a_public_page_rechecks_an_expired_session(page, double):
    open_home(page)
    premium(page, double)
    page.click_selector("[data-testid='link-footer-privacy']")
    double.wait_for(3)
    double.answer(2, NOT_SIGNED_IN)                          # The session expired meanwhile.
    page.click_selector("[data-testid='link-home-brand']")
    double.wait_for(4)
    double.answer(3, NOT_SIGNED_IN)
    page.wait_for(HOMEPAGE + " && !document.querySelector('[data-account-pending]')")
    state = view(page)
    assert state["signIn"] and state["heroCreate"] and not state["manage"] and state["yours"] is None, state


def test_returning_to_a_public_page_picks_up_a_changed_subscription(page, double):
    open_home(page)
    double.wait_for(1)
    double.answer(0, me("a@example.test"))
    double.wait_for(2)
    double.answer(1, plan("free"))
    page.wait_for("document.querySelector('[data-testid=\"plan-yours\"]')")
    assert view(page)["yours"] == "plan-free"
    page.click_selector("[data-testid='link-footer-privacy']")
    double.wait_for(3)
    double.answer(2, me("a@example.test"))
    double.wait_for(4)
    double.answer(3, plan("paid"))                           # Upgraded meanwhile (in another tab).
    page.click_selector("[data-testid='link-home-brand']")
    premium(page, double, first=4)
    state = view(page)
    assert state["heading"] == "You’re on Kalillac Premium" and state["yours"] == "plan-premium", state


def test_a_failed_session_check_offers_sign_in_and_claims_nothing(page, double):
    open_home(page)
    double.wait_for(1)
    double.fail(0)
    page.wait_for("!document.querySelector('[data-account-pending]')")
    state = view(page)
    assert state["signIn"] and state["heroCreate"] and not state["account"] and not state["manage"], state
    assert state["yours"] is None and len(double.calls()) == 1


def test_a_failed_plan_check_claims_no_plan(page, double):
    open_home(page)
    double.wait_for(1)
    double.answer(0, me("a@example.test"))
    double.wait_for(2)
    double.answer(1, SERVER_ERROR)
    page.wait_for("!document.querySelector('[data-testid=\"premium-lead\"][data-account-pending]')")
    state = view(page)
    assert state["account"] and state["heroSpaces"] and state["heading"] == "Kalillac Premium", state
    assert state["yours"] is None and not state["manage"] and state["upgrade"] == "See what Premium includes"


def test_without_accounts_nothing_is_asked(page, double):
    page.open("/", ready=HOMEPAGE)
    time.sleep(1.0)
    assert page.eval("return window.__acct.length;") == 0
    assert view(page)["signIn"] is False and view(page)["pending"] is False


def test_a_restore_keeps_the_unsent_homepage_draft(page, double):
    open_home(page)
    premium(page, double)
    page.eval("""const i = document.getElementById('home-composer-input');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(i, 'My unsent draft');
      i.dispatchEvent(new Event('input', {bubbles: true})); return true;""")
    page.eval(RESTORE)
    page.wait_for("!!document.querySelector('[data-account-pending]')")   # Nothing claimed while it asks again...
    double.wait_for(3)
    double.answer(2, me("a@example.test"))
    double.wait_for(4)
    double.answer(3, plan("free"))
    page.wait_for("document.querySelector('[data-testid=\"plan-yours\"]')")
    state = view(page)
    assert state["draft"] == "My unsent draft" and state["yours"] == "plan-free" and state["path"] == "/", state
    assert page.eval("return sessionStorage.length;") == 0     # The draft was neither sent nor handed to the chat.


def test_when_the_server_cannot_say_the_page_offers_sign_in_and_claims_no_plan(page):
    page.site.accounts_mark = page.site.files_mark = True
    # Accounts are not mounted on this server although the page is marked: sign-in stays on offer.
    page.site.api.reset(enabled=False)
    page.open("/", ready=HERO)
    assert shown(page, "link-sign-in-nav") and home_state(page)["heroCreate"]
    # Signed in, but the plan cannot be read: no plan is claimed, nothing is sold as if it were missing.
    page.site.api.reset(signed_in=True, tier="gold")
    page.open("/", ready=SIGNED_IN_HOME + " && !document.querySelector('[data-testid=\"premium-lead\"][data-account-pending]')")
    state = home_state(page)
    assert state["premiumHeading"] == "Kalillac Premium" and state["yours"] is None
    assert state["upgrade"] == "See what Premium includes" and state["manage"] is None


@pytest.mark.parametrize("size,mobile", [(DESKTOP, False), ((1024, 768), False), (TABLET, True)])
def test_the_header_offers_sign_in_and_create_account_on_desktop_and_tablet(page, size, mobile):
    page.site.accounts_mark = True
    page.resize(size, mobile)
    page.open("/", ready=HERO)
    sign_in, create = shown(page, "link-sign-in-nav"), shown(page, "link-create-account-nav")
    logo, how = shown(page, "link-home-brand"), shown(page, "link-how-nav")
    assert sign_in and create and no_overflow(page), size
    # In reading order after the other links, side by side on the header's line, inside the viewport.
    assert logo[2] < sign_in[0] < sign_in[2] <= create[0] and create[2] <= size[0]
    assert abs((sign_in[1] + sign_in[3]) / 2 - (create[1] + create[3]) / 2) < 2
    assert sign_in[3] - sign_in[1] >= 44 and create[3] - create[1] >= 40
    menu = page.eval("return document.querySelector('[data-testid=\"button-mobile-menu\"]').offsetParent !== null;")
    if size[0] > 1120:
        assert how and how[2] <= sign_in[0] and not menu
    else:
        # Phase 4B, tablets: the section links move into the menu so the header never wraps (Codex finding).
        assert how is None and menu
    follow(page, "link-sign-in-nav", "/account/sign-in", SIGN_IN_READY)
    assert page.eval("return document.title;") == "Sign in — Kalillac AI"
    page.eval("history.back();")
    page.wait_for(HERO + " && location.pathname === '/'")
    follow(page, "link-create-account-nav", "/account/create", CREATE_READY)
    # The account pages keep the same header, so the way back and the other entry stay at hand.
    assert shown(page, "link-sign-in-nav") and shown(page, "link-create-account-nav")


@pytest.mark.parametrize("size", [PHONE, NARROW])
def test_the_phone_menu_offers_sign_in_and_create_account(page, size):
    page.site.accounts_mark = True
    page.resize(size, True)
    page.open("/", ready=HERO)
    assert shown(page, "link-sign-in-nav") is None and shown(page, "link-create-account-nav") is None
    assert no_overflow(page)
    for testid, path, ready in (("link-mobile-sign-in", "/account/sign-in", SIGN_IN_READY),
                                ("link-mobile-create-account", "/account/create", CREATE_READY)):
        page.open("/", ready=HERO)
        page.click_selector("[data-testid='button-mobile-menu']")
        page.wait_for("document.querySelector('#mobile-site-menu')")
        # Measured after the menu's opening animation (it starts slightly scaled down).
        page.eval("await Promise.all(document.querySelector('#mobile-site-menu').getAnimations().map(a => a.finished));")
        items = page.eval("return [...document.querySelectorAll('#mobile-site-menu a')].map(a => [a.textContent.trim(),"
                          " Math.round(a.getBoundingClientRect().height), a.getBoundingClientRect().right]);")
        assert [label for label, _, _ in items] == ["Open chat", "Features", "Privacy", "How it works", "Premium",
                                                    "Sign in", "Create account"]
        assert all(height >= 44 and right <= size[0] for _, height, right in items), items
        follow(page, testid, path, ready)
        assert page.eval("return document.querySelector('#mobile-site-menu');") is None    # The menu closed.


@pytest.mark.parametrize("size,mobile", [(DESKTOP, False), (TABLET, True), (PHONE, True), (NARROW, True)])
def test_the_hero_offers_account_access_beside_the_private_session(page, size, mobile):
    """Phase 4B (the owner-approved reference): Create an account is the outlined action beside Start a private
    session, which stays the hero's primary action; Sign in is in the header (and the phone menu)."""
    page.site.accounts_mark = True
    page.resize(size, mobile)
    page.open("/", ready=HERO)
    start, create = shown(page, "button-start-session"), shown(page, "link-create-account-hero")
    assert start and create and no_overflow(page), size
    assert page.text("[data-testid='link-create-account-hero']") == "Create an account"
    assert page.text("[data-testid='button-start-session']") == "Start a private session"
    if size[0] > 720:
        assert start[2] <= create[0] and abs(start[1] - create[1]) < 2          # Beside it, on the same row.
    else:
        assert 0 <= create[1] - start[3] <= 24 and create[2] <= size[0]        # Directly under it on phones.
    assert create[3] - create[1] >= 44
    assert page.eval("return document.querySelector('[data-testid=\"link-sign-in-hero\"]');") is None
    follow(page, "link-create-account-hero", "/account/create", CREATE_READY)


# --- homepage and availability ------------------------------------------------------------------------------


def test_homepage_makes_no_account_request_and_loads_no_account_code(page):
    page.open("/", ready="document.querySelector('[data-testid=\"section-hero\"]')")
    page.wait_for("document.readyState === 'complete'")
    time.sleep(1.5)
    assert [c for c in api_calls(page) if c["path"].startswith("/api/account")] == []
    assert not any("account" in url for url in page.requests())
    assert page.eval("return document.querySelectorAll('a[href^=\"/account\"]').length;") == 0
    assert page.eval("return document.querySelector('meta[name=robots]').content;") == "index, follow"


@pytest.mark.parametrize("non_json", [False, True])
def test_unavailable_accounts_show_no_form(page, non_json):
    page.site.api.reset(enabled=False, non_json_404=non_json)
    for path in ("/account/sign-in", "/account/create", "/account", "/account/recovery"):
        page.open(path)
        page.wait_for("document.querySelector('[data-testid=\"account-unavailable\"]')")
        assert page.eval("return document.querySelectorAll('main form, main input').length;") == 0
        assert page.text("h1") == "Accounts aren’t available here yet"
        assert "Temporary chat remains available." in page.text()
        assert page.eval("return document.querySelector('[data-testid=\"account-unavailable\"] a').getAttribute('href');") == "/#chat"


@pytest.mark.parametrize("status,body,state", [
    (200, Raw("text/html; charset=utf-8", b"<!doctype html><p>static fallback</p>"), "account-unavailable"),
    (404, Raw("text/html; charset=utf-8", b"<!doctype html><p>not found</p>"), "account-unavailable"),
    (502, Raw("text/html; charset=utf-8", b"<!doctype html><h1>502 Bad Gateway</h1>"), "account-unreachable"),
    (503, Raw("text/html; charset=utf-8", b"<!doctype html><h1>503 Service Unavailable</h1>"), "account-unreachable"),
    (200, Raw("application/json", b'{"user": {"email": '), "account-unreachable"),
    (200, {"unexpected": True}, "account-unreachable"),
], ids=["html-200", "html-404", "html-502", "html-503", "malformed-json-200", "unexpected-json-200"])
def test_session_responses_are_classified_exactly(page, status, body, state):
    page.site.api.override("GET", "/api/account/me", status, body)
    page.open("/account/sign-in")
    page.wait_for(f"document.querySelector('[data-testid=\"{state}\"]')")
    other = "account-unreachable" if state == "account-unavailable" else "account-unavailable"
    assert page.eval(f"return document.querySelector('[data-testid=\"{other}\"]');") is None
    assert page.eval("return document.querySelectorAll('main form').length;") == 0
    for leaked in ("Bad Gateway", "Service Unavailable", "static fallback", "unexpected"):
        assert leaked not in page.text("body")


def test_unreachable_server_offers_a_retry(page):
    page.site.api.override("GET", "/api/account/me", 503, {"detail": "boom"})
    page.open("/account/sign-in")
    page.wait_for("document.querySelector('[data-testid=\"account-unreachable\"]')")
    assert "boom" not in page.text()
    page.click_selector("[data-testid='account-unreachable'] button")
    page.wait_for("document.querySelector('#email')")


# --- sign in ----------------------------------------------------------------------------------------------------


def sign_in_form(page):
    page.open("/account/sign-in")
    page.wait_for("document.querySelector('#email')")


def test_sign_in_sends_exact_json_with_safe_fetch_options_and_reaches_the_account(page):
    page.open("/account/sign-in?next=%2Faccount")         # As the account page sends a signed-out visitor.
    page.wait_for("document.querySelector('#email')")
    page.type_into("#email", "  Member@Example.com ")
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("location.pathname === '/account' && document.querySelector('[data-testid=\"account-email\"]')")
    # The plan row fills in after its own request; wait for it to settle.
    page.wait_for("!document.querySelector('[data-testid=\"account-plan\"]').textContent.startsWith('Loading')")
    [login] = api_calls(page, "/api/account/login")
    assert login["body"] == {"email": EMAIL, "password": PASSWORD}
    assert login["content_type"] == "application/json"
    assert login["fetch_site"] == "same-origin"
    for call in page.fetches():
        # The account's own requests, and the deployment's public plan facts (Phase 4C.3), never anything else.
        assert call["url"].startswith("/api/account/") or (call["url"], call["method"]) == ("/api/plan", "GET")
        assert (call["credentials"], call["cache"], call["redirect"]) == ("same-origin", "no-store", "error")
        assert call["contentType"] == ("application/json" if call["method"] == "POST" and call["keys"] is not None else None)
    # Later requests carry the HttpOnly session cookie the browser received.
    assert all(c["cookie"] for c in api_calls(page, "/api/account/entitlements"))
    assert page.text("[data-testid='account-email']") == EMAIL
    assert page.text("[data-testid='account-member-since']") == "March 2026"
    assert page.text("[data-testid='account-plan']") == "Free account"
    main = page.text()
    assert USER_ID not in main and USER_ID not in page.eval("return document.documentElement.outerHTML;")
    assert PASSWORD not in page.eval("return document.documentElement.outerHTML;")


def test_unknown_email_and_wrong_password_share_one_message(page):
    messages = []
    for email, password in (("someone@example.com", PASSWORD), (EMAIL, "not the right password")):
        sign_in_form(page)
        page.type_into("#email", email)
        page.type_into("#password", password)
        page.click_selector("button[type=submit]")
        page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
        assert page.active() == "account-notice"
        messages.append(page.text("[data-testid='account-notice']"))
    assert messages[0] == messages[1] == (
        "That email and password don’t match\n"
        "Check both and try again. If you’ve forgotten your password, you can reset it.")


def test_a_mistyped_password_is_a_compact_notice_not_an_alarm(page):
    """An ordinary mismatch: the same words and the same focus, in a compact notice with a small mark and no
    red bar. A real problem (too many attempts) keeps the error presentation."""
    shown = {}
    for name, status, body, extra in (("mismatch", 401, {"error": "invalid_credentials"}, {}),
                                      ("throttled", 429, {"error": "too_many_attempts"}, {"Retry-After": "130"})):
        page.site.api.override("POST", "/api/account/login", status, body, extra)
        sign_in_form(page)
        page.type_into("#email", EMAIL)
        page.type_into("#password", "not the right password")
        page.click_selector("button[type=submit]")
        page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
        shown[name] = page.eval("""
            const n = document.querySelector('[data-testid="account-notice"]');
            const style = getComputedStyle(n);
            const icon = n.querySelector('svg');
            return { classes: n.className, role: n.getAttribute('role'), labelled: !!n.getAttribute('aria-labelledby'),
                     height: n.getBoundingClientRect().height, leftBar: parseFloat(style.borderLeftWidth),
                     icon: icon ? [icon.getAttribute('aria-hidden'), icon.getBoundingClientRect().width] : null,
                     focused: document.activeElement === n, width: n.getBoundingClientRect().width,
                     formWidth: document.querySelector('form').getBoundingClientRect().width };""")
    mismatch, throttled = shown["mismatch"], shown["throttled"]
    assert mismatch["classes"] == "acct-notice acct-notice-caution"
    assert throttled["classes"] == "acct-notice acct-notice-error"
    assert mismatch["icon"] == ["true", 18] and throttled["icon"] is None
    assert mismatch["leftBar"] == 1 and throttled["leftBar"] == 3
    assert mismatch["height"] < throttled["height"] and mismatch["height"] <= 72       # Two short lines.
    # Still announced and focused exactly as before, and no wider than the form it belongs to.
    assert mismatch["role"] == "group" and mismatch["labelled"] and mismatch["focused"]
    assert mismatch["width"] <= mismatch["formWidth"] + 0.5
    # The password-reset way out is still right there.
    assert page.text("[data-testid='link-forgot-password']") == "Forgot password?"


def test_throttling_uses_retry_after_without_naming_the_account(page):
    page.site.api.override("POST", "/api/account/login", 429, {"error": "too_many_attempts"}, {"Retry-After": "130"})
    sign_in_form(page)
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == (
        "Too many sign-in attempts\nWait about 3 minutes, then try again.")


def test_client_validation_is_inline_and_focuses_the_first_problem(page):
    sign_in_form(page)
    height = page.eval("return document.querySelector('form').getBoundingClientRect().height;")
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('#email-error').textContent !== ''")
    assert page.active() == "email"
    assert page.eval("return document.querySelector('#email').getAttribute('aria-invalid');") == "true"
    assert "email-error" in page.eval("return document.querySelector('#email').getAttribute('aria-describedby');")
    assert page.text("#password-error") == "Enter your password."
    # Reserved error lines: the form does not change height.
    assert page.eval("return document.querySelector('form').getBoundingClientRect().height;") == height
    assert api_calls(page, "/api/account/login") == []


def test_duplicate_submissions_are_ignored_while_pending(page):
    page.site.api.override("POST", "/api/account/login", 401, {"error": "invalid_credentials"})
    sign_in_form(page)
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.eval("const b = document.querySelector('button[type=submit]'); b.click(); b.click(); b.click();")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert len(api_calls(page, "/api/account/login")) == 1


def test_pending_submission_is_marked_and_blocks_repeat_activation(page):
    gate = page.site.api.hold("POST", "/api/account/login", (401, {"error": "invalid_credentials"}, {}))
    sign_in_form(page)
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.click_selector("button[type=submit]")
    assert gate.arrived.wait(5)
    page.wait_for("document.querySelector('button[type=submit]').getAttribute('aria-disabled') === 'true'")
    assert page.text("button[type=submit]") == "Signing in…"
    # Repeat activation by click and by Enter is ignored while pending.
    page.click_selector("button[type=submit]")
    page.eval("document.querySelector('#password').focus();")
    page.key("Enter", "Enter", 13, "\r")
    reads = page.json_reads()
    gate.release()
    page.after_json_reads(reads + 1)
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert len(api_calls(page, "/api/account/login")) == 1
    assert page.eval("return document.querySelector('button[type=submit]').getAttribute('aria-disabled');") is None


def test_signed_in_visitors_skip_the_sign_in_form(page):
    page.site.api.reset(signed_in=True)
    page.open("/account/sign-in")
    page.wait_for("location.pathname === '/app/'")                   # The chat, by default.
    page.site.api.reset(signed_in=True)
    page.open("/account/sign-in?next=%2Faccount")
    page.wait_for("location.pathname === '/account' && document.querySelector('[data-testid=\"account-email\"]')")


def test_an_ordinary_sign_in_opens_the_chat_and_a_requested_page_is_kept(page):
    sign_in_form(page)
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("location.pathname === '/app/'")
    # A signed-out visit to the account page is sent to sign in with that page kept, and comes back to it.
    page.site.api.reset()
    page.open("/account?show=billing")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    # The chat's Billing asks for Plan & billing, which has its own address.
    assert page.eval("return location.search;") == "?next=%2Faccount%2Fbilling"
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("location.pathname === '/account/billing' && document.querySelector('[data-testid=\"account-email\"]')"
                  " && document.querySelector('[data-testid=\"account-panel-subscription\"]').hidden === false")


@pytest.mark.parametrize("next_value", ["https%3A%2F%2Fevil.example%2F", "%2F%2Fevil.example", "%2Faccount%2Fsign-in",
                                        "javascript%3Aalert(1)", "%2Fprivacy"])
def test_sign_in_never_follows_a_destination_outside_the_chat_and_account_pages(page, next_value):
    page.site.api.reset(signed_in=True)
    page.open(f"/account/sign-in?next={next_value}")
    page.wait_for("location.pathname === '/app/'")
    assert page.eval("return location.origin;") == page.site.origin


def test_password_reveal_toggle_is_accessible_and_keeps_the_value_out_of_attributes(page):
    sign_in_form(page)
    page.type_into("#password", PASSWORD)
    toggle = "button[aria-controls='password']"
    assert page.eval(f"return document.querySelector(\"{toggle}\").getAttribute('aria-pressed');") == "false"
    assert page.eval(f"return document.querySelector(\"{toggle}\").innerText;").startswith("Show")
    page.click_selector(toggle)
    page.wait_for("document.querySelector('#password').type === 'text'")
    assert page.eval(f"return document.querySelector(\"{toggle}\").getAttribute('aria-pressed');") == "true"
    page.click_selector(toggle)
    page.wait_for("document.querySelector('#password').type === 'password'")
    html = page.eval("return document.documentElement.outerHTML;")
    assert PASSWORD not in html
    assert page.eval("return document.querySelector('#password').autocomplete;") == "current-password"
    assert page.eval("return document.querySelector('#email').autocomplete;") == "email"
    assert page.eval("return [...document.querySelectorAll('label')].map(l => l.htmlFor);") == ["email", "password"]


# --- create account -----------------------------------------------------------------------------------------


def test_registration_sends_only_email_and_password_and_does_not_sign_in(page):
    page.open("/account/create")
    page.wait_for("document.querySelector('#confirm-password')")
    page.type_into("#email", "new@example.com")
    page.type_into("#new-password", PASSWORD)
    page.type_into("#confirm-password", PASSWORD + "x")
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('#confirm-password-error').textContent !== ''")
    assert page.text("#confirm-password-error") == "The passwords don’t match."
    assert api_calls(page, "/api/account/register") == []
    page.eval("document.querySelector('#confirm-password').value = '';")
    page.type_into("#confirm-password", PASSWORD)
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"account-created\"]')")
    [call] = api_calls(page, "/api/account/register")
    assert call["body"] == {"email": "new@example.com", "password": PASSWORD}
    assert page.active() == "account-created"
    assert "Creating an account doesn’t sign you in." in page.text()
    assert page.site.api.sessions == set()
    page.click_selector("[data-testid='account-created'] a")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    assert page.eval("return document.querySelector('#email').value;") == "new@example.com"
    assert page.eval("return document.querySelector('#password').value;") == ""


@pytest.mark.parametrize("password,problem", [("short", "Use 12–256 characters."), ("x" * 257, "Use 12–256 characters.")])
def test_registration_enforces_only_the_approved_length(page, password, problem):
    page.open("/account/create")
    page.wait_for("document.querySelector('#new-password')")
    page.type_into("#email", "new@example.com")
    page.type_into("#new-password", password)
    page.type_into("#confirm-password", password)
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('#new-password-error').textContent !== ''")
    assert page.text("#new-password-error") == problem
    assert page.eval("return document.querySelector('#new-password-hint').textContent;") == "Use 12–256 characters."
    assert api_calls(page, "/api/account/register") == []


def test_duplicate_email_is_explained_with_next_steps(page):
    page.open("/account/create")
    page.wait_for("document.querySelector('#new-password')")
    page.type_into("#email", EMAIL)
    page.type_into("#new-password", PASSWORD)
    page.type_into("#confirm-password", PASSWORD)
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("#email-error") == "An account already uses this email address."
    assert page.eval("return [...document.querySelectorAll('[data-testid=\"account-notice\"] a')].map(a => a.getAttribute('href'));") == [
        "/account/sign-in", "/account/recovery"]


# --- recovery ---------------------------------------------------------------------------------------------------


def test_recovery_request_is_identical_for_every_address(page):
    texts = []
    for email in (EMAIL, "nobody@example.com"):
        page.open("/account/recovery")
        page.wait_for("document.querySelector('#email')")
        page.type_into("#email", email)
        page.click_selector("button[type=submit]")
        page.wait_for("document.querySelector('[data-testid=\"recovery-requested\"]')")
        assert page.active() == "recovery-requested"
        texts.append(page.text("main .acct-body"))
    assert texts[0] == texts[1]
    assert "If an account can be reset for that address" in texts[0]
    assert [c["body"] for c in api_calls(page, "/api/account/recovery/request")] == [
        {"email": EMAIL}, {"email": "nobody@example.com"}]


def test_recovery_request_throttling_and_invalid_email(page):
    page.site.api.override("POST", "/api/account/recovery/request", 429, {"error": "too_many_attempts"}, {"Retry-After": "40"})
    page.open("/account/recovery")
    page.wait_for("document.querySelector('#email')")
    page.type_into("#email", "not-an-address")
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('#email-error').textContent !== ''")
    assert page.text("#email-error") == "Enter an email address like name@example.com."
    page.eval("document.querySelector('#email').value = '';")
    page.type_into("#email", EMAIL)
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == "Too many reset requests\nWait about a minute, then try again."


def open_with_fragment(page, path, fragment):
    page.open(path + fragment, ready="document.querySelector('main .acct-body') && !document.querySelector('.acct-quiet')")


def test_recovery_link_is_scrubbed_before_any_request_and_never_signs_in(page):
    open_with_fragment(page, "/account/recovery/confirm", "#token=" + TOKEN)
    page.wait_for("document.querySelector('#new-password')")
    assert page.eval("return location.href;") == page.site.origin + "/account/recovery/confirm"
    # The password form carries an empty, hidden username field, so the browser
    # logs no diagnostic (which would carry the page address) about the form.
    assert page.eval("""const u = document.querySelector('[data-testid="recovery-username-field"]');
      return [u.hidden, u.value, u.autocomplete, u.tabIndex, u.form === document.querySelector('main form')];""") == [
        True, "", "username", -1, True]
    assert page.fetches() and all(not call["hadFragment"] for call in page.fetches())
    assert TOKEN not in page.eval("return document.documentElement.outerHTML + document.title;")
    page.type_into("#new-password", NEW_PASSWORD)
    page.type_into("#confirm-password", NEW_PASSWORD)
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"recovery-complete\"]')")
    [call] = api_calls(page, "/api/account/recovery/confirm")
    assert call["body"] == {"token": TOKEN, "password": NEW_PASSWORD}
    text = page.text()
    assert "Your password has been changed." in text
    assert "Every device that was signed in to this account has been signed out." in text
    assert "You haven’t been signed in here" in text
    assert page.site.api.sessions == set()
    html = page.eval("return document.documentElement.outerHTML;")
    assert TOKEN not in html and NEW_PASSWORD not in html
    # Reloading the scrubbed address cannot replay the credential.
    page.open("/account/recovery/confirm", ready="document.querySelector('[data-testid=\"invalid-link\"]')")
    assert len(api_calls(page, "/api/account/recovery/confirm")) == 1


@pytest.mark.parametrize("kind", ["missing", "malformed", "wrong-key", "unknown", "replayed"])
@pytest.mark.parametrize("path,endpoint", [
    ("/account/recovery/confirm", "/api/account/recovery/confirm"),
    ("/account/verify", "/api/account/email-verification/confirm"),
])
def test_every_unusable_link_gets_the_same_state(page, kind, path, endpoint):
    fragment = {"missing": "", "malformed": "#token=" + TOKEN[:-1] + "!", "wrong-key": "#code=" + TOKEN,
                "unknown": "#token=" + OTHER_TOKEN, "replayed": "#token=" + TOKEN}[kind]
    if kind == "replayed":
        page.site.api.recovery_tokens.clear()
        page.site.api.verification_tokens.clear()
    open_with_fragment(page, path, fragment)
    if path == "/account/recovery/confirm" and kind in ("unknown", "replayed"):
        page.wait_for("document.querySelector('#new-password')")
        page.type_into("#new-password", NEW_PASSWORD)
        page.type_into("#confirm-password", NEW_PASSWORD)
        page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"invalid-link\"]')")
    assert page.eval("return location.hash;") == ""
    assert "This link is invalid or has expired." in page.text()
    sent = api_calls(page, endpoint)
    assert len(sent) == (1 if kind in ("unknown", "replayed") else 0)
    assert all(not call["hadFragment"] for call in page.fetches())


@pytest.mark.parametrize("path,endpoint", [
    ("/account/recovery/confirm", "/api/account/recovery/confirm"),
    ("/account/verify", "/api/account/email-verification/confirm"),
])
def test_a_link_opened_on_the_same_page_is_taken_and_scrubbed(page, path, endpoint):
    """A second link opened in a tab already on the page changes only the
    fragment: no reload happens, so the page must handle it itself."""
    open_with_fragment(page, path, "")
    page.wait_for("document.querySelector('[data-testid=\"invalid-link\"]')")
    page.dt.call("Page.navigate", {"url": page.site.origin + path + "#token=" + TOKEN}, page.session)
    page.wait_for("location.hash === '' && !document.querySelector('[data-testid=\"invalid-link\"]')")
    assert page.eval("return location.href;") == page.site.origin + path
    if path == "/account/recovery/confirm":
        page.wait_for("document.querySelector('#new-password')")
        page.type_into("#new-password", NEW_PASSWORD)
        page.type_into("#confirm-password", NEW_PASSWORD)
        page.click_selector("button[type=submit]")
        page.wait_for("document.querySelector('[data-testid=\"recovery-complete\"]')")
    else:
        page.wait_for("document.querySelector('[data-testid=\"verification-complete\"]')")
    assert [c["body"]["token"] for c in api_calls(page, endpoint)] == [TOKEN]
    assert all(not call["hadFragment"] for call in page.fetches())
    assert TOKEN not in page.eval("return document.documentElement.outerHTML;")


@pytest.mark.parametrize("stale_reply", [
    (400, {"error": "invalid_or_expired_token"}, {}), (200, {"ok": True}, {}),
], ids=["stale-invalid", "stale-success"])
def test_a_stale_recovery_response_cannot_touch_a_newer_link(page, stale_reply):
    api = page.site.api
    api.recovery_tokens = {TOKEN, OTHER_TOKEN}
    gate = api.hold("POST", "/api/account/recovery/confirm", stale_reply)
    open_with_fragment(page, "/account/recovery/confirm", "#token=" + TOKEN)
    page.wait_for("document.querySelector('#new-password')")
    page.type_into("#new-password", NEW_PASSWORD)
    page.type_into("#confirm-password", NEW_PASSWORD)
    page.click_selector("button[type=submit]")
    assert gate.arrived.wait(5)                                   # request A is in flight
    # Link B opens in the same tab: a same-document fragment change.
    page.dt.call("Page.navigate", {"url": page.site.origin + "/account/recovery/confirm#token=" + OTHER_TOKEN}, page.session)
    page.wait_for("location.hash === '' && document.querySelector('#new-password').value === ''")
    second = PASSWORD + " for link b"
    page.type_into("#new-password", second)
    page.type_into("#confirm-password", second)
    page.eval("document.querySelector('#confirm-password').focus();")
    reads = page.json_reads()
    gate.release()                                                # A answers late
    page.after_json_reads(reads + 1)
    # A changed nothing: B's form, typed fields, focus and credential remain.
    assert page.eval("""return {
      form: !!document.querySelector('#new-password'), invalid: !!document.querySelector('[data-testid="invalid-link"]'),
      done: !!document.querySelector('[data-testid="recovery-complete"]'),
      notice: !!document.querySelector('[data-testid="account-notice"]'),
      typed: document.querySelector('#new-password').value.length, focus: document.activeElement.id };""") == {
        "form": True, "invalid": False, "done": False, "notice": False, "typed": len(second), "focus": "confirm-password"}
    page.click_selector("button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"recovery-complete\"]')")
    assert [(c["body"]["token"], c["body"]["password"]) for c in api_calls(page, "/api/account/recovery/confirm")] == [
        (TOKEN, NEW_PASSWORD), (OTHER_TOKEN, second)]
    exposed = page.eval("return location.href + document.title + document.head.outerHTML + document.documentElement.outerHTML;")
    for secret in (TOKEN, OTHER_TOKEN, NEW_PASSWORD, second):
        assert secret not in exposed


@pytest.mark.parametrize("second_token", [OTHER_TOKEN, TOKEN], ids=["different-token", "same-token-again"])
def test_a_stale_verification_response_cannot_replace_a_newer_result(page, second_token):
    api = page.site.api
    api.reset(verification=False)
    api.verification_tokens = {TOKEN, OTHER_TOKEN}
    gate = api.hold("POST", "/api/account/email-verification/confirm", (400, {"error": "invalid_or_expired_token"}, {}))
    page.open("/account/verify#token=" + TOKEN)
    assert gate.arrived.wait(5)                                   # verification A is in flight
    page.dt.call("Page.navigate", {"url": page.site.origin + "/account/verify#token=" + second_token}, page.session)
    page.wait_for("location.hash === '' && document.querySelector('[data-testid=\"verification-complete\"]')")
    before = page.eval("return document.activeElement.dataset.testid || document.activeElement.tagName;")
    reads = page.json_reads()
    gate.release()                                                # A finishes after B
    page.after_json_reads(reads + 1)
    assert page.eval("""return {
      done: !!document.querySelector('[data-testid="verification-complete"]'),
      invalid: !!document.querySelector('[data-testid="invalid-link"]'),
      notice: !!document.querySelector('[data-testid="account-notice"]'),
      focus: document.activeElement.dataset.testid || document.activeElement.tagName };""") == {
        "done": True, "invalid": False, "notice": False, "focus": before}
    assert [c["body"]["token"] for c in api_calls(page, "/api/account/email-verification/confirm")] == [TOKEN, second_token]
    exposed = page.eval("return location.href + document.title + document.head.outerHTML + document.documentElement.outerHTML;")
    assert TOKEN not in exposed and OTHER_TOKEN not in exposed


# --- email verification ----------------------------------------------------------------------------------------


def test_verification_link_confirms_without_signing_in(page):
    page.site.api.reset(verification=False)
    open_with_fragment(page, "/account/verify", "#token=" + TOKEN)
    page.wait_for("document.querySelector('[data-testid=\"verification-complete\"]')")
    assert page.eval("return location.href;") == page.site.origin + "/account/verify"
    assert [c["body"] for c in api_calls(page, "/api/account/email-verification/confirm")] == [{"token": TOKEN}]
    assert "This doesn’t sign you in or change your password." in page.text()
    assert page.site.api.sessions == set() and page.site.api.verified is True
    assert TOKEN not in page.eval("return document.documentElement.outerHTML;")


def test_unverified_account_can_request_verification(page):
    page.site.api.reset(signed_in=True, verification=False)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-request-verification\"]')")
    assert page.text("[data-testid='account-verification']").startswith("Not verified yet")
    page.click_selector("[data-testid='button-request-verification']")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert [c["body"] for c in api_calls(page, "/api/account/email-verification/request")] == [{}]
    notice = page.text("[data-testid='account-notice']")
    assert notice.startswith("Verification email requested") and "sent" not in notice
    assert page.active() == "account-notice"


def test_verification_state_appears_only_when_the_server_reports_it(page):
    page.site.api.reset(signed_in=True, verification=None)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"account-plan\"]').textContent === 'Free account'")
    assert page.eval("return document.querySelector('[data-testid=\"account-verification\"]');") is None
    page.site.api.reset(signed_in=True, verification=True)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"account-verification\"]')")
    assert page.text("[data-testid='account-verification']") == "Email verified"


# --- overview, entitlements and billing -------------------------------------------------------------------------


# Words that would claim a feature, benefit or price this branch does not have.
UNIMPLEMENTED_CLAIMS = (
    "persistent memory", "memory", "spaces", "space for", "saved conversation", "save your conversation",
    "conversation history", "chat history", "model", "research", "artifact", "export", "pdf", "docx",
    "spreadsheet", "unlimited", "priority", "higher usage", "saved mode", "quota", "usage",
    "per month", "/month", "/mo", "price", "pricing", "$", "€", "£", "plus",
)
# Permanent product claims the locked roadmap retires.
RETIRED_CLAIMS = ("no plan includes", "doesn’t save your conversations", "doesn't save your conversations",
                  "chats stay temporary", "each chat is still a temporary session")


def assert_only_current_functionality(page):
    text = page.text("body").lower()
    for claim in UNIMPLEMENTED_CLAIMS + RETIRED_CLAIMS:
        assert claim not in text, claim
    # The account describes only what the backend holds today: since the Phase 4C.3 refinement in Privacy & data
    # ("What your account keeps"), no longer as a note repeated under every section.
    assert "your account currently holds" not in text


@pytest.mark.parametrize("tier,label", [("paid", "Kalillac Premium"), ("free", "Free account")])
def test_plans_are_described_without_invented_features_or_prices(page, tier, label):
    billing = {"subscription_status": "active" if tier == "paid" else None, "cancel_at_period_end": False,
               "current_period_end": "2026-12-01T17:00:00+00:00" if tier == "paid" else None,
               "portal_available": tier == "paid"}
    page.site.api.reset(signed_in=True, tier=tier, verification=True, billing=billing)
    page.open("/account")
    page.wait_for(f"document.querySelector('[data-testid=\"account-plan\"]').textContent === {json.dumps(label)}"
                  " && document.querySelector('[data-testid=\"billing-section\"]')")
    assert_only_current_functionality(page)
    assert page.eval("return document.querySelector('[data-testid=\"account-plan\"]').textContent;") == label


@pytest.mark.parametrize("path", ["/account/sign-in", "/account/create", "/account/recovery"])
def test_signed_out_pages_make_no_feature_or_price_claims(page, path):
    page.open(path)
    page.wait_for("document.querySelector('main form')")
    text = page.text("body").lower()
    for claim in UNIMPLEMENTED_CLAIMS + RETIRED_CLAIMS:
        assert claim not in text, (path, claim)


def test_billing_unavailable_shows_no_billing_panel(page):
    page.site.api.reset(signed_in=True, billing=None)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"account-plan\"]').textContent === 'Free account'")
    time.sleep(0.4)
    assert page.eval("return document.querySelector('[data-testid=\"billing-section\"]');") is None
    assert page.eval("return document.querySelectorAll('[data-testid=\"button-upgrade\"],[data-testid=\"button-manage-billing\"]').length;") == 0


FREE_BILLING = {"subscription_status": None, "cancel_at_period_end": False, "current_period_end": None, "portal_available": False}


def test_checkout_follows_only_stripe_checkout(page):
    page.site.api.reset(signed_in=True, billing=dict(FREE_BILLING))
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')")
    assert "Paid access is added after Stripe confirms the payment" in page.text("[data-testid='billing-section']")
    page.click_selector("[data-testid='button-upgrade']")
    # Exactly one off-origin request: the top-level navigation to Checkout.
    assert page.wait_for_offsite() == ["https://checkout.stripe.com/c/pay/cs_test_fake"]
    assert [e["params"]["type"] for e in page.dt.events if e.get("method") == "Network.requestWillBeSent"
            and e["params"]["request"]["url"].startswith("https://")] == ["Document"]
    [call] = api_calls(page, "/api/account/billing/checkout")
    assert call["body"] is None
    page.expected_offsite.append("https://checkout.stripe.com/c/pay/cs_test_fake")
    page.open("/account/sign-in")       # back on the origin for the storage checks


@pytest.mark.parametrize("url", [
    "https://evil.example/checkout", "http://checkout.stripe.com/c/pay/x", "https://checkout.stripe.com.evil.example/x",
    "https://user@checkout.stripe.com/x", "https://checkout.stripe.com:8443/x", "javascript:alert(1)", "/relative",
])
def test_untrusted_checkout_redirect_is_refused(page, url):
    page.site.api.reset(signed_in=True, billing=dict(FREE_BILLING))
    page.site.api.override("POST", "/api/account/billing/checkout", 200, {"checkout_url": url})
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')")
    page.click_selector("[data-testid='button-upgrade']")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']").startswith("The billing page couldn’t be opened")
    assert page.eval("return location.pathname;") == "/account" and page.offsite() == []
    assert url not in page.text("body")


@pytest.mark.parametrize("status,code,title", [
    (401, "not_authenticated", None),
    (403, "email_verification_required", "Verify your email first"),
    (409, "already_subscribed", "This account already has a subscription"),
    (409, "subscription_unresolved", "A previous subscription needs attention"),
    (409, "billing_processing", "Your payment is being confirmed"),
    (502, "billing_unavailable", "Billing is temporarily unavailable"),
])
def test_checkout_states(page, status, code, title):
    page.site.api.reset(signed_in=True, billing=dict(FREE_BILLING))
    page.site.api.override("POST", "/api/account/billing/checkout", status, {"error": code})
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')")
    if status == 401:
        page.site.api.sessions.clear()      # the server ended the session
    page.click_selector("[data-testid='button-upgrade']")
    if title is None:
        page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
        assert page.text("[data-testid='account-notice']").startswith("Your session has ended")
        return
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']").startswith(title)
    assert code not in page.text("body")
    assert page.offsite() == []


def test_unverified_free_account_is_asked_to_verify_before_upgrading(page):
    page.site.api.reset(signed_in=True, verification=False, billing=dict(FREE_BILLING))
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"billing-needs-verification\"]')")
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]');") is None


def test_plan_and_billing_offers_the_verification_email_beside_the_upgrade_it_unlocks(page):
    """2026-12-05: the same request as the overview's (POST email-verification/request), its answer shown here. The
    upgrade stays withheld until the server reports the address verified."""
    page.site.api.reset(signed_in=True, verification=False, billing=dict(FREE_BILLING))
    page.open("/account/billing")
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')?.offsetParent")
    page.click_selector("[data-testid='button-billing-request-verification']")
    page.wait_for("document.querySelector('[data-testid=\"billing-section\"] [data-testid=\"account-notice\"]')")
    assert [c["body"] for c in api_calls(page, "/api/account/email-verification/request")] == [{}]
    assert page.text("[data-testid='billing-section'] [data-testid='account-notice']").startswith("Verification email requested")
    assert page.active() == "account-notice"
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]');") is None
    assert page.eval("return location.pathname;") == "/account/billing"


BILLING_NOTICES = "[...document.querySelectorAll('[data-testid=\"billing-section\"] [data-testid=\"account-notice\"]')]"


def refuse_checkout_for_an_unverified_address(page, reported):
    """The page last read the address as verified (or the server reported nothing), and the server refuses checkout:
    email_verification_required, as Codex reproduced on 2026-12-05."""
    page.site.api.reset(signed_in=True, verification=reported, billing=dict(FREE_BILLING))
    page.site.api.override("POST", "/api/account/billing/checkout", 403, {"error": "email_verification_required"})
    page.open("/account/billing")
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')?.offsetParent")
    press_enter_on(page, "button-upgrade")
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')?.offsetParent")


@pytest.mark.parametrize("reported", [True, None])
def test_a_checkout_refused_for_an_unverified_address_offers_the_verification_email_in_its_place(page, reported):
    refuse_checkout_for_an_unverified_address(page, reported)
    page.wait_for(f"{BILLING_NOTICES}.length === 1")
    notice = page.text("[data-testid='billing-section'] [data-testid='account-notice']")
    assert notice.startswith("Verify your email first\n")
    assert "isn’t verified yet" in notice and "Send a verification email" in notice
    assert "above" not in notice and "below" not in notice
    assert page.active() == "account-notice"
    # The refusal comes first and the action it names follows it; the upgrade is withdrawn, never tried again.
    assert page.eval("""const n = document.querySelector('[data-testid="billing-section"] [data-testid="account-notice"]'),
      b = document.querySelector('[data-testid="button-billing-request-verification"]');
      return !!(n.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);""")
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]');") is None
    time.sleep(0.4)
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1
    assert "email_verification_required" not in page.text("body")
    # The whole page now says what the server said: the overview no longer calls the address verified.
    overview = page.eval("return document.querySelector('[data-testid=\"account-panel-overview\"]').textContent;")
    assert "Email verified" not in overview and "Not verified yet" in overview
    assert page.eval("return !!document.querySelector('[data-testid=\"button-request-verification\"]');")


def test_after_a_refused_checkout_one_verification_request_is_sent_however_often_it_is_asked_for(page):
    refuse_checkout_for_an_unverified_address(page, True)
    gate = page.site.api.hold("POST", "/api/account/email-verification/request")
    press_enter_on(page, "button-billing-request-verification")
    assert gate.arrived.wait(10)
    page.key("Enter", "Enter", 13, text="\r")                # Again, while the first is on its way,
    page.click_selector("[data-testid='button-billing-request-verification']")
    page.click_selector("[data-testid='button-request-verification']")   # and from the overview's own button.
    assert page.eval("return document.querySelector('[data-testid=\"button-billing-request-verification\"]')"
                     ".getAttribute('aria-disabled');") == "true"
    gate.release()
    page.wait_for(f"{BILLING_NOTICES}.some(n => n.textContent.startsWith('Verification email requested'))")
    time.sleep(0.4)
    assert [c["body"] for c in api_calls(page, "/api/account/email-verification/request")] == [{}]
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1
    assert page.active() == "account-notice"


def test_a_refused_checkout_holds_for_its_account_context_and_a_fresh_account_read_decides_after(page):
    """The refusal belongs to the account context it was given in. Once the page is shown again (the person verified
    the address elsewhere and came back), the account is read again and the server's answer stands; checkout is still
    only started by the person."""
    refuse_checkout_for_an_unverified_address(page, True)
    reads = len(api_calls(page, "/api/account/me"))
    page.eval("""let state = 'hidden';
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => state});
      document.dispatchEvent(new Event('visibilitychange'));
      state = 'visible';
      document.dispatchEvent(new Event('visibilitychange'));
      return true;""")
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')?.offsetParent")
    assert len(api_calls(page, "/api/account/me")) == reads + 1
    assert page.eval("return document.querySelector('[data-testid=\"button-billing-request-verification\"]');") is None
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


# The account check is over (the page's own marker on <html>) and Plan & billing is shown.
ACCOUNT_SETTLED = ("document.documentElement.getAttribute('data-account-check') !== 'pending' && "
                   "!!document.querySelector('[data-testid=\"billing-section\"]')")


def read_the_account_again(page):
    """The account is confirmed again (the page restored from the back/forward cache): /me is read once more and the
    page's sections are read again for the new context."""
    reads = len(api_calls(page, "/api/account/me"))
    billing_reads = len(api_calls(page, "/api/account/billing"))
    page.eval(RESTORE)
    deadline = time.monotonic() + 10                         # The new check's /me, then its context's billing read.
    while (len(api_calls(page, "/api/account/me")) <= reads
           or len(api_calls(page, "/api/account/billing")) <= billing_reads) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(api_calls(page, "/api/account/me")) > reads
    assert len(api_calls(page, "/api/account/billing")) > billing_reads
    page.wait_for(ACCOUNT_SETTLED)
    time.sleep(0.4)


def verification_shown(page):
    return page.eval("""const q = (t) => document.querySelector(`[data-testid="${t}"]`);
      const overview = q('account-panel-overview').textContent;
      return {upgrade: !!q('button-upgrade'), offer: !!q('button-billing-request-verification'),
              overviewVerified: overview.includes('Email verified'), overviewAsks: overview.includes('Not verified yet')};""")


UNVERIFIED_SHOWN = {"upgrade": False, "offer": True, "overviewVerified": False, "overviewAsks": True}


@pytest.mark.parametrize("reported", [True, None])
def test_a_known_refusal_survives_a_fresh_read_that_says_nothing_about_verification(page, reported):
    """Codex 2026-12-05 (NEEDS CORRECTION): a later read of the same account that omits email_verified doesn't clear
    the server's refusal: the verification email stays offered and the upgrade stays withdrawn."""
    refuse_checkout_for_an_unverified_address(page, reported)
    page.site.api.verified = None                            # /me now says nothing about verification.
    read_the_account_again(page)
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')")
    assert verification_shown(page) == UNVERIFIED_SHOWN
    read_the_account_again(page)                             # And again: still known.
    assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


def test_a_fresh_read_saying_not_verified_keeps_the_verification_offer(page):
    refuse_checkout_for_an_unverified_address(page, True)
    page.site.api.verified = False
    read_the_account_again(page)
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')")
    assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


@pytest.mark.parametrize("reported", [True, None])
def test_a_fresh_read_saying_verified_restores_the_verified_account(page, reported):
    """Explicitly verified: the upgrade comes back and the refusal is over; a still later read that says nothing
    doesn't bring it back."""
    refuse_checkout_for_an_unverified_address(page, reported)
    page.site.api.verified = True
    read_the_account_again(page)
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')")
    assert verification_shown(page) == {"upgrade": True, "offer": False, "overviewVerified": True, "overviewAsks": False}
    assert "Verify your email first" not in page.text("[data-testid='billing-section']")
    page.site.api.verified = None
    read_the_account_again(page)
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')")
    assert verification_shown(page)["upgrade"] is True and verification_shown(page)["offer"] is False
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


def test_a_late_answer_from_an_earlier_check_cannot_end_the_refusal(page):
    """Two checks overlap: the earlier one's answer (verified) arrives after the later one's (nothing said). Only the
    latest check counts, so the refusal stays known."""
    refuse_checkout_for_an_unverified_address(page, None)
    stale = page.site.api.user()
    stale["user"]["email_verified"] = True
    gate = page.site.api.hold("GET", "/api/account/me", (200, stale, {}))
    page.eval(RESTORE)                                       # Check 1: its answer (verified) is held.
    assert gate.arrived.wait(10)
    page.site.api.verified = None
    read_the_account_again(page)                             # Check 2: answers first, says nothing.
    gate.release()
    time.sleep(0.6)
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')")
    assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


@pytest.mark.parametrize("verified", [None, True, False])
def test_a_refusal_for_one_account_never_reaches_another(page, verified):
    """This browser's session moves to another account: the refusal stays with the account it was given for, and the
    other account shows what the server says about its own address (nothing, verified, or not verified)."""
    refuse_checkout_for_an_unverified_address(page, True)
    become_another_account(page, verified)
    page.eval(RESTORE)
    page.wait_for("document.querySelector('[data-testid=\"account-email\"]')?.textContent === 'other@example.test' && "
                  "document.querySelector('[data-testid=\"billing-section\"]')")
    time.sleep(0.4)
    shown = verification_shown(page)
    assert shown["upgrade"] is (verified is not False) and shown["offer"] is (verified is False)
    assert shown["overviewVerified"] is (verified is True) and shown["overviewAsks"] is (verified is False)
    assert "Verify your email first" not in page.text("[data-testid='billing-section']")
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


# --- the refusal across the account-state lifecycle (2026-12-05 billing-state lifecycle correction) -------------------
# Codex: the refusal was kept by the dashboard, which another window's sign-in or sign-out notice replaces with the
# page's neutral state while the account is confirmed again; the refusal vanished with it. It is now kept by the account
# page (useVerificationRefusal), which outlives the dashboard.

UNCERTAIN = """const q = (t) => !!document.querySelector(`[data-testid="${t}"]`);
  return {dashboard: q('account-panel-overview'), email: q('account-email'), billing: q('billing-section'),
          upgrade: q('button-upgrade'), offer: q('button-billing-request-verification'),
          refusal: document.body.textContent.includes('Verify your email first')};"""
NOTHING_SHOWN = {"dashboard": False, "email": False, "billing": False, "upgrade": False, "offer": False, "refusal": False}


def me_saying(page, verified, user=None):
    """A /me answer for this page's account whose email_verified is `verified`: 'missing' (no field), or the value as
    given (an unknown value such as null or a string is not a boolean, and the page treats it as missing)."""
    answer = page.site.api.user()
    if user is not None:
        answer["user"] = dict(user)
    answer["user"].pop("email_verified", None)
    if verified != "missing":
        answer["user"]["email_verified"] = verified
    return 200, answer, {}


def post_auth_notice(page, times=1):
    page.eval("const c = new BroadcastChannel('kalillac-account');"
              f"for (let i = 0; i < {times}; i++) c.postMessage('auth-changed'); c.close(); return true;")


def notice_from_another_window(page, answer=None, times=1, settle=True):
    """Another window signed in or out (auth-signal.ts): this page replaces its dashboard with the neutral state at once
    and asks /me again. The new /me (answered with `answer`, or the fake's default) is held until it is seen that the
    dashboard is gone and nothing about the account is shown; then the page settles on the new answer."""
    reads = len(api_calls(page, "/api/account/me"))
    billing_reads = len(api_calls(page, "/api/account/billing"))
    gate = page.site.api.hold("GET", "/api/account/me", answer)
    post_auth_notice(page, times)
    assert gate.arrived.wait(10)
    assert page.eval(UNCERTAIN) == NOTHING_SHOWN             # Unmounted: identity uncertain, nothing shown.
    gate.release()
    if not settle:
        return
    deadline = time.monotonic() + 10
    while len(api_calls(page, "/api/account/billing")) <= billing_reads and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(api_calls(page, "/api/account/me")) == reads + 1   # A burst of notices asks once.
    page.wait_for(ACCOUNT_SETTLED)
    time.sleep(0.4)


@pytest.mark.parametrize("said", ["missing", None, "yes", False])
def test_a_known_refusal_survives_another_windows_notice_that_replaces_the_dashboard(page, said):
    """The reported defect: the refusal stands after the dashboard is replaced and shown again for the same account,
    when /me then says nothing, something unknown, or false."""
    refuse_checkout_for_an_unverified_address(page, True)
    notice_from_another_window(page, me_saying(page, said))
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')")
    assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1     # Never tried again.


def test_repeated_notices_and_rereads_keep_the_refusal(page):
    refuse_checkout_for_an_unverified_address(page, True)
    page.site.api.verified = None
    notice_from_another_window(page, times=5)                # A burst: one check.
    assert verification_shown(page) == UNVERIFIED_SHOWN
    notice_from_another_window(page)                         # Again, later: its own check.
    assert verification_shown(page) == UNVERIFIED_SHOWN
    read_the_account_again(page)                             # An ordinary re-read (no dashboard replacement).
    assert verification_shown(page) == UNVERIFIED_SHOWN
    page.site.api.verified = False
    notice_from_another_window(page)
    assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


def test_after_another_windows_notice_only_an_explicit_verified_ends_the_refusal(page):
    refuse_checkout_for_an_unverified_address(page, None)
    notice_from_another_window(page, me_saying(page, True))
    page.wait_for("document.querySelector('[data-testid=\"button-upgrade\"]')")
    assert verification_shown(page) == {"upgrade": True, "offer": False, "overviewVerified": True, "overviewAsks": False}
    assert "Verify your email first" not in page.text("[data-testid='billing-section']")
    # Over: a later notice whose /me says nothing doesn't bring it back.
    notice_from_another_window(page, me_saying(page, "missing"))
    assert verification_shown(page)["upgrade"] is True and verification_shown(page)["offer"] is False
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


@pytest.mark.parametrize("overtaken_by", ["notice", "restore"])
def test_a_delayed_verified_answer_overtaken_by_a_newer_check_cannot_end_the_refusal(page, overtaken_by):
    """Two checks overlap across a dashboard replacement: the earlier one's /me (verified) is held and arrives after a
    newer check's answer (nothing said). Only the latest check counts."""
    refuse_checkout_for_an_unverified_address(page, None)
    stale = page.site.api.hold("GET", "/api/account/me", me_saying(page, True))
    if overtaken_by == "notice":
        post_auth_notice(page)                               # Check 1 (a notice): its answer is held.
    else:
        page.eval(RESTORE)                                   # Check 1 (a return to the page): held.
    assert stale.arrived.wait(10)
    notice_from_another_window(page, me_saying(page, "missing"))   # Check 2 answers first.
    stale.release()
    time.sleep(0.8)
    assert page.eval(f"return {ACCOUNT_SETTLED};")
    assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


@pytest.mark.parametrize("verified", [None, True, False])
def test_another_windows_sign_in_as_another_account_replaces_the_refusal(page, verified):
    """The browser's session now belongs to another account: that account shows only what the server says about its
    own address, and the refusal ended with the account it was given for (shown again, that account is as read)."""
    refuse_checkout_for_an_unverified_address(page, True)
    become_another_account(page, verified)
    notice_from_another_window(page)
    assert page.text("[data-testid='account-email']") == "other@example.test"
    shown = verification_shown(page)
    assert shown["upgrade"] is (verified is not False) and shown["offer"] is (verified is False)
    assert shown["overviewVerified"] is (verified is True) and shown["overviewAsks"] is (verified is False)
    assert "Verify your email first" not in page.text("[data-testid='billing-section']")
    # The first account again (its /me says nothing about verification): the refusal was replaced with the account.
    api = page.site.api
    with api.lock:
        api.overrides.pop(("GET", "/api/account/me"), None)
        for session in list(api.sessions):
            api.owners[session] = USER_ID
    api.verified = None
    notice_from_another_window(page)
    assert page.text("[data-testid='account-email']") == EMAIL
    assert verification_shown(page) == {"upgrade": True, "offer": False, "overviewVerified": False, "overviewAsks": False}
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


def test_a_confirmed_sign_out_ends_the_refusal(page):
    """Another window signed out: /me answers 401, the page goes to sign-in. Signing in again in this same document
    reads the account afresh: no refusal is carried over."""
    refuse_checkout_for_an_unverified_address(page, True)
    page.site.api.sessions.clear()
    notice_from_another_window(page, settle=False)
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    assert page.eval(UNCERTAIN) == NOTHING_SHOWN
    page.site.api.verified = None
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("location.pathname.startsWith('/account') && location.pathname !== '/account/sign-in' && "
                  "document.querySelector('[data-testid=\"button-upgrade\"]')")
    assert verification_shown(page) == {"upgrade": True, "offer": False, "overviewVerified": False, "overviewAsks": False}
    assert "Verify your email first" not in page.text("body")
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


@pytest.mark.parametrize("who", ["same", "other"])
def test_a_verification_request_pending_across_an_account_transition(page, who):
    """The verification email is asked for after the refusal, and another window's notice arrives while the request is
    on its way. The same account keeps both the refusal and its request (2026-12-05 verification request lifecycle):
    asked again before the answer, nothing more is sent. The answer, superseded by the check, only releases the guard.
    Another account never sees either."""
    refuse_checkout_for_an_unverified_address(page, True)
    gate = page.site.api.hold("POST", "/api/account/email-verification/request")
    press_enter_on(page, "button-billing-request-verification")
    assert gate.arrived.wait(10)
    if who == "other":
        become_another_account(page, None)
    page.site.api.verified = None
    notice_from_another_window(page)
    if who == "other":
        gate.release()
        time.sleep(0.6)
        assert page.eval(f"return {BILLING_NOTICES}.length;") == 0      # The first account's answer: not shown here.
        assert page.text("[data-testid='account-email']") == "other@example.test"
        assert verification_shown(page) == {"upgrade": True, "offer": False, "overviewVerified": False,
                                            "overviewAsks": False}
        assert len(api_calls(page, "/api/account/email-verification/request")) == 1
    else:
        assert verification_shown(page) == UNVERIFIED_SHOWN
        assert verification_pending(page) == {"overview": True, "billing": True}
        press_enter_on(page, "button-billing-request-verification")    # Still on its way: nothing more is sent.
        page.click_selector("[data-testid='button-request-verification']")
        time.sleep(0.4)
        assert len(api_calls(page, "/api/account/email-verification/request")) == 1
        gate.release()
        released_without_a_word(page)
        again = page.site.api.hold("POST", "/api/account/email-verification/request")
        press_enter_on(page, "button-billing-request-verification")
        assert again.arrived.wait(10)
        page.key("Enter", "Enter", 13, text="\r")            # Asked again while it is on its way: not sent again.
        page.click_selector("[data-testid='button-request-verification']")
        again.release()
        time.sleep(0.6)
        assert len(api_calls(page, "/api/account/email-verification/request")) == 2
        assert verification_shown(page) == UNVERIFIED_SHOWN
    assert len(api_calls(page, "/api/account/billing/checkout")) == 1


# --- the verification request across the account-state lifecycle (2026-12-05 verification request lifecycle) ---------
# Codex: the refusal survived the dashboard's replacement, but the request's one-at-a-time guard didn't: with the first
# request still on its way, another window's notice rebuilt the dashboard for the same account and a second request
# could be sent. The request is now kept by the account page (useVerificationRequest); its answer is still used only in
# the context it was asked in (accountCall), so an answer overtaken by a check only releases its guard.

VERIFY_BUTTONS = {"overview": "button-request-verification", "billing": "button-billing-request-verification"}
VERIFY_PANELS = {"overview": "overview", "billing": "subscription"}
VERIFY_REQUESTS = "/api/account/email-verification/request"
REQUESTED = "Verification email requested"


def verification_pending(page):
    """Whether each of the two Send verification email buttons says a request is on its way."""
    return page.eval("""const p = (t) => document.querySelector(`[data-testid="${t}"]`)?.getAttribute('aria-disabled') === 'true';
      return {overview: p('button-request-verification'), billing: p('button-billing-request-verification')};""")


def verification_answers(page):
    """The notices shown with the overview's callout and in Plan & billing (title and text)."""
    return page.eval("""const t = (sel) => [...document.querySelectorAll(sel)].map(n => n.textContent);
      return {overview: t('[data-testid="account-verification"] ~ [data-testid="account-notice"]'),
              billing: t('[data-testid="billing-section"] [data-testid="account-notice"]')};""")


def unverified_free_account(page, where):
    page.site.api.reset(signed_in=True, verification=False, billing=dict(FREE_BILLING))
    page.open("/account" if where == "overview" else "/account/billing")
    page.wait_for(f"document.querySelector('[data-testid=\"{VERIFY_BUTTONS[where]}\"]')?.offsetParent")


def ask_for_verification(page, where, how, times=1):
    """A person asks for the verification email `times` times, from the overview or Plan & billing (shown first if it
    isn't), by keyboard (focus, then native Enter) or pointer (real presses at the button)."""
    testid = VERIFY_BUTTONS[where]
    if not page.eval(f"return !!document.querySelector('[data-testid=\"{testid}\"]')?.offsetParent;"):
        open_tab(page, VERIFY_PANELS[where])
    for _ in range(times):
        if how == "keyboard":
            press_enter_on(page, testid)
        else:
            presses(page, at(page, f"[data-testid='{testid}']"))


def released_without_a_word(page):
    """The request on its way has ended, its answer superseded by a check: both buttons are free again and nothing is
    shown about it (accountCall: only the context a request was asked in may use its answer)."""
    page.wait_for("!['button-request-verification', 'button-billing-request-verification']"
                  ".some(t => document.querySelector(`[data-testid=\"${t}\"]`)?.getAttribute('aria-disabled') === 'true')")
    time.sleep(0.3)
    assert verification_answers(page) == {"overview": [], "billing": []}


def answered_in(page, where, title=REQUESTED):
    page.wait_for(f"""(() => {{ const t = (sel) => [...document.querySelectorAll(sel)].map(n => n.textContent);
      return {{overview: t('[data-testid="account-verification"] ~ [data-testid="account-notice"]'),
              billing: t('[data-testid="billing-section"] [data-testid="account-notice"]')}}; }})()
      .{where}.some(n => n.startsWith({json.dumps(title)}))""")


@pytest.mark.parametrize("how", ["keyboard", "pointer"])
@pytest.mark.parametrize("where", ["overview", "billing"])
def test_a_request_on_its_way_is_kept_when_the_dashboard_is_rebuilt_for_the_same_account(page, where, how):
    """Codex's finding, exactly: the first request is held, another window's notice replaces the dashboard, the same
    account is confirmed again, and the person asks again from both places before the first answer arrives."""
    unverified_free_account(page, where)
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, where, how)
    assert first.arrived.wait(10)
    notice_from_another_window(page)                         # Rebuilt; the same account, still not verified.
    ask_for_verification(page, where, how, times=2)
    ask_for_verification(page, "billing" if where == "overview" else "overview", how)
    time.sleep(0.5)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 1        # The first is still on its way: nothing more is sent.
    assert verification_pending(page) == {"overview": True, "billing": True}
    first.release()
    released_without_a_word(page)                            # Its end frees the guard; its answer was superseded.
    assert len(api_calls(page, VERIFY_REQUESTS)) == 1
    second = page.site.api.hold("POST", VERIFY_REQUESTS)     # Released: one new request may go, and only one.
    ask_for_verification(page, where, how)
    assert second.arrived.wait(10)
    ask_for_verification(page, where, how, times=2)
    second.release()
    answered_in(page, where)                                 # A current answer, where it was asked for.
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert api_calls(page, "/api/account/billing/checkout") == []


@pytest.mark.parametrize("reconfirmed_by", ["burst", "notices", "restore", "visibility"])
def test_repeated_reconfirmation_never_resets_a_request_on_its_way(page, reconfirmed_by):
    unverified_free_account(page, "overview")
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "overview", "keyboard")
    assert first.arrived.wait(10)
    if reconfirmed_by == "burst":
        notice_from_another_window(page, times=6)
    elif reconfirmed_by == "notices":
        for _ in range(3):
            notice_from_another_window(page)
            ask_for_verification(page, "overview", "pointer")
    elif reconfirmed_by == "restore":
        read_the_account_again(page)
        read_the_account_again(page)
    else:
        page.eval("""let state = 'hidden';
          Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => state});
          document.dispatchEvent(new Event('visibilitychange'));
          state = 'visible';
          document.dispatchEvent(new Event('visibilitychange'));
          return true;""")
        time.sleep(0.6)
        page.wait_for(ACCOUNT_SETTLED)
    assert verification_pending(page) == {"overview": True, "billing": True}
    ask_for_verification(page, "overview", "keyboard", times=2)
    ask_for_verification(page, "billing", "pointer")
    time.sleep(0.4)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 1
    first.release()
    released_without_a_word(page)


@pytest.mark.parametrize("answer,title", [
    ((202, {"ok": True}, {}), REQUESTED),
    ((503, {"error": "unavailable"}, {}), "Kalillac couldn’t be reached"),
    ((429, {"error": "rate_limited"}, {"Retry-After": "120"}), "Too many requests"),
])
@pytest.mark.parametrize("rebuilt", [False, True])
def test_a_request_releases_its_own_guard_when_it_succeeds_or_fails(page, answer, title, rebuilt):
    """Success or failure, the request's end releases its guard (the next press sends one request). Still current, its
    answer is shown where it was asked for, with focus; superseded by a rebuild, it only releases its guard."""
    unverified_free_account(page, "billing")
    first = page.site.api.hold("POST", VERIFY_REQUESTS, answer)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    if rebuilt:
        notice_from_another_window(page)
    first.release()
    if rebuilt:
        released_without_a_word(page)
    else:
        answered_in(page, "billing", title)
        assert page.active() == "account-notice"
        assert verification_answers(page)["overview"] == []
    assert verification_pending(page) == {"overview": False, "billing": False}
    ask_for_verification(page, "overview", "pointer")
    answered_in(page, "overview")
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert page.active() == "account-notice"                 # A current answer takes focus, as before.


def test_moving_between_sections_keeps_one_request_for_both_places(page):
    unverified_free_account(page, "overview")
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "overview", "pointer")
    assert first.arrived.wait(10)
    open_tab(page, "subscription")
    assert verification_pending(page) == {"overview": True, "billing": True}
    ask_for_verification(page, "billing", "keyboard", times=2)
    ask_for_verification(page, "billing", "pointer")
    open_tab(page, "security")
    open_tab(page, "overview")
    ask_for_verification(page, "overview", "keyboard")
    time.sleep(0.4)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 1
    first.release()
    answered_in(page, "overview")
    assert verification_answers(page)["billing"] == []       # Shown where it was asked for, only there.
    open_tab(page, "subscription")
    ask_for_verification(page, "billing", "keyboard")
    answered_in(page, "billing")
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2


def back_to_the_first_account(page, verified=False):
    api = page.site.api
    with api.lock:
        api.overrides.pop(("GET", "/api/account/me"), None)
        for session in list(api.sessions):
            api.owners[session] = USER_ID
    api.verified = verified
    notice_from_another_window(page)
    assert page.text("[data-testid='account-email']") == EMAIL


def test_each_account_has_its_own_request_and_an_older_answer_never_frees_a_newer_one(page):
    """The first account's request is on its way when the session moves to another account: that account has its own
    request (one at a time), the first account's answer is never shown to it and doesn't free its guard; back on the
    first account, its own request has ended and its answer, which arrived meanwhile, is not carried over."""
    unverified_free_account(page, "billing")
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    become_another_account(page, False)
    notice_from_another_window(page)
    assert page.text("[data-testid='account-email']") == "other@example.test"
    assert verification_pending(page) == {"overview": False, "billing": False}      # Not the first account's request.
    second = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "pointer")
    assert second.arrived.wait(10)
    ask_for_verification(page, "billing", "keyboard", times=2)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    first.release()                                          # The older request ends: the newer one's guard stays.
    time.sleep(0.6)
    assert verification_answers(page) == {"overview": [], "billing": []}
    assert verification_pending(page) == {"overview": True, "billing": True}
    ask_for_verification(page, "overview", "pointer")
    time.sleep(0.3)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    second.release()
    answered_in(page, "billing")
    assert verification_pending(page) == {"overview": False, "billing": False}
    back_to_the_first_account(page)
    assert verification_answers(page) == {"overview": [], "billing": []}
    assert verification_pending(page) == {"overview": False, "billing": False}


def test_returning_to_an_account_whose_request_is_still_on_its_way_keeps_it(page):
    unverified_free_account(page, "overview")
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "overview", "keyboard")
    assert first.arrived.wait(10)
    become_another_account(page, False)
    notice_from_another_window(page)
    assert verification_pending(page) == {"overview": False, "billing": False}
    back_to_the_first_account(page)
    assert verification_pending(page) == {"overview": True, "billing": True}
    ask_for_verification(page, "overview", "pointer", times=2)
    ask_for_verification(page, "billing", "keyboard")
    time.sleep(0.4)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 1
    first.release()
    released_without_a_word(page)


def test_a_request_on_its_way_at_a_confirmed_sign_out_changes_nothing_after_it(page):
    """Another window signs out while the request is on its way: the page goes to sign-in, the late answer (refused
    now, 401) changes nothing there, and signing in again starts a fresh account page with no request on its way."""
    unverified_free_account(page, "billing")
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    page.site.api.sessions.clear()
    notice_from_another_window(page, settle=False)
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    first.release()
    time.sleep(0.6)
    assert page.eval("return location.pathname;") == "/account/sign-in"
    assert REQUESTED not in page.text("body") and "Kalillac couldn’t be reached" not in page.text("body")
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')?.offsetParent")
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert verification_answers(page) == {"overview": [], "billing": []}
    ask_for_verification(page, "billing", "keyboard")
    answered_in(page, "billing")
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2


def test_nothing_is_sent_while_the_account_is_being_confirmed(page):
    """A check is under way (its /me held): the page is covered, and a press on either button sends nothing."""
    unverified_free_account(page, "overview")
    check = page.site.api.hold("GET", "/api/account/me")
    page.eval(RESTORE)
    assert check.arrived.wait(10)
    page.wait_for("document.documentElement.getAttribute('data-account-check') === 'pending'")
    page.eval("""for (const t of ['button-request-verification', 'button-billing-request-verification'])
      document.querySelector(`[data-testid="${t}"]`)?.click(); return true;""")
    time.sleep(0.4)
    assert api_calls(page, VERIFY_REQUESTS) == []
    check.release()
    page.wait_for(ACCOUNT_SETTLED)
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert api_calls(page, VERIFY_REQUESTS) == []


# --- an unexpected exception from the client (2026-12-05 verification exception cleanup) ------------------------------
# Codex: an exception escaping accountCall left the request's guard registered for good (the buttons stayed "Requesting…"
# and nothing more could be sent) and surfaced as an unhandled rejection. The guard is now released in a finally block.

UNCONFIRMED = "Your request couldn’t be confirmed"


def fail_reading_verification_answers(page):
    """Fault injection, synthetic: each verification request still reaches the server, but reading its answer throws
    inside the account client (the response's headers can't be read). Lasts for this document only."""
    page.eval("""const real = window.fetch;
      window.fetch = (input, init) => String(input).includes('/api/account/email-verification/request')
        ? real(input, init).then((r) => ({ status: r.status, ok: r.ok, json: () => r.json(),
                                          headers: { get() { throw new Error('synthetic read failure'); } } }))
        : real(input, init);
      return true;""")


def page_exceptions(page, since=0):
    """Exceptions the page left uncaught (an unhandled rejection included), after the first `since` events."""
    return [e["params"]["exceptionDetails"] for e in page.dt.events[since:]
            if e.get("method") == "Runtime.exceptionThrown"]


def unconfirmed_once_in(page, where):
    answered_in(page, where, UNCONFIRMED)
    text = page.text("main")
    assert "synthetic" not in text                               # Fixed wording only; nothing from the exception.
    assert "Kalillac couldn’t be reached" not in text            # Not said to be unsent: its outcome is unknown.
    [shown] = verification_answers(page)[where]
    assert shown.startswith(UNCONFIRMED) and "may already be on its way" in shown


@pytest.mark.parametrize("where", ["overview", "billing"])
def test_an_exception_reading_the_answer_releases_the_guard_and_says_the_outcome_is_unknown(page, where):
    unverified_free_account(page, where)
    fail_reading_verification_answers(page)
    since = len(page.dt.events)
    ask_for_verification(page, where, "keyboard")
    deadline = time.monotonic() + 10
    while not api_calls(page, VERIFY_REQUESTS) and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.8)
    # The request reached the server and its answer couldn't be read: the guard is released, not left stuck.
    assert verification_pending(page) == {"overview": False, "billing": False}
    unconfirmed_once_in(page, where)
    assert page.active() == "account-notice"                 # Current: the notice takes focus, as answers do.
    assert page_exceptions(page, since) == []                # Caught: no unhandled rejection.
    assert len(api_calls(page, VERIFY_REQUESTS)) == 1        # Never tried again by itself.
    ask_for_verification(page, where, "pointer")             # Released: the person may ask again, once.
    time.sleep(0.8)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert verification_pending(page) == {"overview": False, "billing": False}
    unconfirmed_once_in(page, where)
    assert page_exceptions(page, since) == []
    assert api_calls(page, "/api/account/billing/checkout") == []


def test_an_exception_after_the_dashboard_is_rebuilt_releases_the_guard_and_shows_nothing(page):
    unverified_free_account(page, "billing")
    fail_reading_verification_answers(page)
    since = len(page.dt.events)
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    notice_from_another_window(page)                         # The same account, confirmed again.
    page.eval("document.querySelector('[data-testid=\"account-tab-security\"]').focus(); return true;")
    first.release()
    released_without_a_word(page)                            # Superseded: no notice, and focus stays where it was.
    assert page.active() == "account-tab-security"
    assert page_exceptions(page, since) == []
    ask_for_verification(page, "billing", "keyboard")
    unconfirmed_once_in(page, "billing")                     # The new request is current: its outcome is said.
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert page_exceptions(page, since) == []


def test_an_exception_after_switching_accounts_reaches_neither_account(page):
    unverified_free_account(page, "billing")
    fail_reading_verification_answers(page)
    since = len(page.dt.events)
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    become_another_account(page, False)
    notice_from_another_window(page)
    assert page.text("[data-testid='account-email']") == "other@example.test"
    first.release()
    time.sleep(0.6)
    assert verification_answers(page) == {"overview": [], "billing": []}
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert page_exceptions(page, since) == []
    back_to_the_first_account(page)                          # The first account's guard was released too.
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert verification_answers(page) == {"overview": [], "billing": []}
    ask_for_verification(page, "billing", "pointer")
    unconfirmed_once_in(page, "billing")
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert page_exceptions(page, since) == []


def test_an_older_requests_exception_never_frees_another_accounts_request(page):
    unverified_free_account(page, "billing")
    fail_reading_verification_answers(page)
    since = len(page.dt.events)
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    become_another_account(page, False)
    notice_from_another_window(page)
    second = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")        # The other account's own request, on its way.
    assert second.arrived.wait(10)
    first.release()                                          # The first account's request ends in an exception.
    time.sleep(0.6)
    assert verification_pending(page) == {"overview": True, "billing": True}
    ask_for_verification(page, "billing", "pointer", times=2)
    ask_for_verification(page, "overview", "keyboard")
    time.sleep(0.4)
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert verification_answers(page) == {"overview": [], "billing": []}
    second.release()                                         # Then its own: current, so its outcome is said.
    unconfirmed_once_in(page, "billing")
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert page_exceptions(page, since) == []


def test_an_exception_after_a_confirmed_sign_out_changes_nothing(page):
    unverified_free_account(page, "billing")
    fail_reading_verification_answers(page)
    since = len(page.dt.events)
    first = page.site.api.hold("POST", VERIFY_REQUESTS)
    ask_for_verification(page, "billing", "keyboard")
    assert first.arrived.wait(10)
    page.site.api.sessions.clear()
    notice_from_another_window(page, settle=False)
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    first.release()
    time.sleep(0.6)
    assert page.eval("return location.pathname;") == "/account/sign-in"
    assert UNCONFIRMED not in page.text("body")
    assert page_exceptions(page, since) == []
    page.type_into("#email", EMAIL)                          # Signed in again in this same document.
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("document.querySelector('[data-testid=\"button-billing-request-verification\"]')?.offsetParent")
    assert verification_pending(page) == {"overview": False, "billing": False}
    assert verification_answers(page) == {"overview": [], "billing": []}
    ask_for_verification(page, "billing", "keyboard")
    unconfirmed_once_in(page, "billing")
    assert len(api_calls(page, VERIFY_REQUESTS)) == 2
    assert page_exceptions(page, since) == []


def test_paid_plan_period_cancellation_and_portal(page):
    billing = {"subscription_status": "active", "cancel_at_period_end": True,
               "current_period_end": "2026-12-01T00:00:00+00:00", "portal_available": True}
    page.site.api.reset(signed_in=True, tier="paid", billing=billing)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-manage-billing\"]')")
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]');") is None
    assert page.text("[data-testid='billing-period']") == (
        "Renewal is off. Kalillac Premium stays available until November 30, 2026; after that, this account uses the Free plan.")
    # 2026-12-01T00:00:00Z is still November 30 in New York: the local date is shown.
    page.click_selector("[data-testid='button-manage-billing']")
    assert page.wait_for_offsite() == ["https://billing.stripe.com/p/session/test_fake"]
    assert api_calls(page, "/api/account/billing/portal")[0]["body"] is None
    page.expected_offsite.append("https://billing.stripe.com/p/session/test_fake")
    page.open("/account/sign-in")       # back on the origin for the storage checks


def test_renewing_plan_and_portal_failures(page):
    billing = {"subscription_status": "active", "cancel_at_period_end": False,
               "current_period_end": "2026-12-01T00:00:00+00:00", "portal_available": True}
    page.site.api.reset(signed_in=True, tier="paid", billing=billing)
    page.site.api.override("POST", "/api/account/billing/portal", 409, {"error": "billing_profile_unavailable"})
    page.site.api.override("POST", "/api/account/billing/portal", 200, {"portal_url": "https://checkout.stripe.com/x"})
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-manage-billing\"]')")
    assert page.text("[data-testid='billing-period']") == (
        "Your membership renews automatically at the end of each billing period. To cancel it or update how you pay, "
        "use Manage billing.")
    page.click_selector("[data-testid='button-manage-billing']")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']").startswith("There’s no billing profile for this account yet")
    page.click_selector("[data-testid='button-manage-billing']")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')?.textContent.startsWith('The billing page')")
    assert page.offsite() == []


PAID_ACTIVE = {"subscription_status": "active", "cancel_at_period_end": False,
               "current_period_end": "2026-12-01T17:00:00+00:00", "portal_available": True}


def test_return_from_checkout_explains_confirmation_and_rechecks_the_plan(page):
    # Stripe's success URL: the webhook has not arrived yet, so the account is still free.
    page.site.api.reset(signed_in=True, verification=True, billing=dict(FREE_BILLING))
    page.open("/account?checkout=success")
    page.wait_for("document.querySelector('[data-testid=\"checkout-return\"]')")
    assert page.text("[data-testid='checkout-return'] [data-testid='account-notice']") == (
        "Your payment is being confirmed\n"
        "Paid access appears here once Stripe confirms the payment, usually within a few minutes.")
    # No second purchase is offered while Stripe confirms the first.
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]');") is None
    assert "Upgrading opens" not in page.text("[data-testid='billing-section']")
    # The query is removed, so a reload or a copied address does not repeat the notice; Plan & billing is shown, at its
    # own address.
    assert page.eval("return location.pathname + location.search;") == "/account/billing"
    # Stripe confirms; the customer checks again on the same page.
    with page.site.api.lock:
        page.site.api.tier, page.site.api.billing = "paid", dict(PAID_ACTIVE)
    page.click_selector("[data-testid='button-check-plan']")
    page.wait_for("document.querySelector('[data-testid=\"account-plan\"]').textContent === 'Kalillac Premium'"
                  " && document.querySelector('[data-testid=\"checkout-return\"]')")
    assert page.text("[data-testid='checkout-return']") == "Your paid plan is active\nStripe has confirmed your payment."
    assert page.eval("return document.querySelector('[data-testid=\"button-check-plan\"]');") is None
    assert_only_current_functionality(page)
    page.dt.call("Page.reload", {}, page.session)
    page.wait_for("document.querySelector('[data-testid=\"button-manage-billing\"]')")
    assert page.eval("return document.querySelector('[data-testid=\"checkout-return\"]');") is None


@pytest.mark.parametrize("tier,shown", [("free", True), ("paid", False)])
def test_return_from_a_cancelled_checkout(page, tier, shown):
    page.site.api.reset(signed_in=True, tier=tier, verification=True,
                        billing=dict(FREE_BILLING if tier == "free" else PAID_ACTIVE))
    page.open("/account?checkout=cancelled")
    page.wait_for("document.querySelector('[data-testid=\"billing-section\"] .acct-actions')")
    notice = page.eval("return document.querySelector('[data-testid=\"checkout-return\"]')?.innerText ?? null;")
    if shown:
        assert notice.replace("\n\n", "\n").strip() == (
            "Checkout was cancelled\nYou left Stripe’s checkout before paying, so your plan hasn’t changed.")
    else:
        assert notice is None                   # a paid account was not affected by a cancelled checkout
    assert page.eval("return location.search;") == ""


def test_the_earlier_billing_address_is_plan_and_billing_and_unknown_values_show_no_notice(page):
    page.site.api.reset(signed_in=True, verification=True, billing=dict(FREE_BILLING))
    page.open("/account/billing?checkout=success")
    page.wait_for("location.pathname === '/account/billing' && document.querySelector('[data-testid=\"checkout-return\"]')")
    assert page.eval("return location.search;") == ""
    assert page.eval("return document.title;") == "Plan & billing — Your account — Kalillac AI"
    assert page.eval("return document.querySelector('[data-testid=\"account-panel-subscription\"]').hidden;") is False
    # The portal's return address shows Plan & billing; anything else in the query shows the overview; no notice.
    for address, path in (("/account/billing", "/account/billing"), ("/account?checkout=evil", "/account"),
                          ("/account?checkout=SUCCESS", "/account"), ("/account?checkout=success&utm_source=x", "/account")):
        page.open(address)
        page.wait_for(f"location.pathname === '{path}' && document.querySelector('[data-testid=\"button-upgrade\"]')")
        assert page.eval("return location.search;") == ""
        assert page.eval("return document.querySelector('[data-testid=\"checkout-return\"]');") is None, address


def test_expired_session_returns_to_sign_in_with_a_note(page):
    # The session expires between the account check and the plan request.
    page.site.api.reset(signed_in=True)
    page.site.api.override("GET", "/api/account/me", 200, page.site.api.user())
    page.site.api.sessions.clear()
    page.open("/account")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == "Your session has ended\nSign in again to continue."


def test_signed_out_overview_redirects_to_sign_in(page):
    page.open("/account")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")


def test_sign_out(page):
    page.site.api.reset(signed_in=True)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-sign-out\"]')")
    page.click_selector("[data-testid='button-sign-out']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']").startswith("You’re signed out")
    assert api_calls(page, "/api/account/logout")[0]["body"] is None
    assert page.site.api.sessions == set()


# --- account security: sessions, password, deletion request ------------------------------------------------------


SECURITY_SECTIONS = ("sessions-section", "password-section", "deletion-section")


def open_security(page, **reset):
    page.site.api.reset(signed_in=True, security=True, **reset)
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"deletion-section\"]')")
    open_tab(page, "security")


def open_privacy(page, **reset):
    """The account's deletion request lives in Privacy & data (Phase 4C.3)."""
    open_security(page, **reset)
    open_tab(page, "privacy")


def test_security_sections_appear_only_where_the_server_offers_them(page):
    page.site.api.reset(signed_in=True)                      # The security route is not mounted.
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-sign-out\"]')")
    page.after_json_reads(3)                                 # /me, /entitlements and the 404 probe are handled.
    for section in SECURITY_SECTIONS:
        assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None
    assert [c["method"] for c in api_calls(page, "/api/account/security")] == ["GET"]
    open_security(page)
    for section in SECURITY_SECTIONS:
        assert page.eval(f"return !!document.querySelector('[data-testid=\"{section}\"]');")
    # A free account is not told to cancel a subscription it does not have.
    assert page.eval("return document.querySelector('[data-testid=\"deletion-subscription-note\"]');") is None


def test_security_settings_not_offered_are_explained_not_silently_missing(page):
    page.site.api.reset(signed_in=True)                      # The security route is not mounted (404).
    page.open("/account/security")
    page.wait_for("document.querySelector('[data-testid=\"security-capability-unavailable\"]')")
    assert page.text("[data-testid='security-capability-unavailable']") == (
        "Password and sessions\nChanging your password and signing out other sessions aren’t available here right now.")
    for section in SECURITY_SECTIONS:
        assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None
    assert page.eval("return document.querySelector('[data-testid=\"button-retry-security-capability\"]');") is None


def test_a_failed_security_read_says_so_and_can_be_tried_again(page):
    page.site.api.reset(signed_in=True, security=True)
    page.site.api.override("GET", "/api/account/security", 503, {"error": "security_unavailable"})
    page.open("/account/security")
    page.wait_for("document.querySelector('[data-testid=\"security-capability-error\"]')")
    assert page.text("[data-testid='security-capability-error']") == (
        "Your password and session settings couldn’t be loaded. They aren’t shown until they can be checked.")
    for section in SECURITY_SECTIONS:                        # Nothing is offered that the server hasn't confirmed.
        assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None
    assert "couldn’t be loaded" in page.text("[data-testid='summary-security-meta']")
    page.click_selector("[data-testid='button-retry-security-capability']")
    page.wait_for("document.querySelector('[data-testid=\"sessions-section\"]') && document.querySelector('[data-testid=\"password-section\"]')")
    assert [c["method"] for c in api_calls(page, "/api/account/security")] == ["GET", "GET"]
    assert page.eval("return document.querySelector('[data-testid=\"security-capability-error\"]');") is None


SECURITY_UNAVAILABLE_503 = (503, {"error": "security_unavailable"}, {})


def press_enter_on(page, testid):
    """A person's key press on a control: focused first, then a native Enter (Input.dispatchKeyEvent)."""
    page.eval(f"document.querySelector('[data-testid=\"{testid}\"]').focus(); return true;")
    assert page.active() == testid
    page.key("Enter", "Enter", 13, text="\r")


@pytest.mark.parametrize("where,heading,offered", [
    ("security", "acct-security-heading", ("sessions-section", "password-section")),
    ("privacy", "acct-privacy-heading", ("deletion-section",)),
])
def test_try_again_by_keyboard_keeps_focus_through_loading_and_recovery(page, where, heading, offered):
    """Codex 2026-12-05: Try again leaves with the failure it belongs to. Focus rests on the section's heading while the
    read is under way and once it succeeds (never on the page body), nothing protected is offered before the server's
    answer, and Tab continues within the section."""
    page.site.files_mark = where == "privacy"            # Privacy & data stands on its own on a files deployment.
    page.site.api.reset(signed_in=True, security=True)
    page.site.api.override("GET", "/api/account/security", 503, {"error": "security_unavailable"})
    page.open(f"/account/{where}")
    page.wait_for(f"document.querySelector('[data-testid=\"button-retry-{where}-capability\"]')?.offsetParent")
    gate = page.site.api.hold("GET", "/api/account/security")
    press_enter_on(page, f"button-retry-{where}-capability")
    assert gate.arrived.wait(10)
    page.wait_for(f"document.querySelector('[data-testid=\"{where}-capability-loading\"]')")
    page.wait_for(f"document.activeElement?.id === '{heading}'")
    for section in SECURITY_SECTIONS:                        # Nothing offered before the server's answer.
        assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None
    gate.release()
    page.wait_for(" && ".join(f"document.querySelector('[data-testid=\"{s}\"]')" for s in offered))
    assert page.active() == heading
    assert page.eval("return document.activeElement.closest('.dash-panel')?.hidden;") is False
    page.key("Tab", "Tab", 9)                                # Keyboard navigation continues inside the section.
    assert page.eval("const a = document.activeElement; return a !== document.body && a.id !== "
                     f"'{heading}' && !!a.closest('[data-testid=\"account-panel-{where}\"]');")
    assert [c["method"] for c in api_calls(page, "/api/account/security")] == ["GET", "GET"]


@pytest.mark.parametrize("where,heading", [("security", "acct-security-heading"), ("privacy", "acct-privacy-heading")])
def test_a_retry_that_fails_again_puts_focus_on_the_new_try_again(page, where, heading):
    page.site.files_mark = where == "privacy"
    page.site.api.reset(signed_in=True, security=True)
    page.site.api.override("GET", "/api/account/security", 503, {"error": "security_unavailable"})
    page.open(f"/account/{where}")
    page.wait_for(f"document.querySelector('[data-testid=\"button-retry-{where}-capability\"]')?.offsetParent")
    gate = page.site.api.hold("GET", "/api/account/security", SECURITY_UNAVAILABLE_503)
    press_enter_on(page, f"button-retry-{where}-capability")
    assert gate.arrived.wait(10)
    page.wait_for(f"document.activeElement?.id === '{heading}'")
    gate.release()
    page.wait_for(f"document.activeElement?.dataset.testid === 'button-retry-{where}-capability'")
    assert page.text(f"[data-testid='{where}-capability-error']").endswith("They aren’t shown until they can be checked.")
    for section in SECURITY_SECTIONS:
        assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None
    # A third attempt, again by keyboard, succeeds: focus returns to the heading and the section offers its settings.
    page.key("Enter", "Enter", 13, text="\r")
    page.wait_for("document.querySelector('[data-testid=\"deletion-section\"]')")
    page.wait_for(f"document.activeElement?.id === '{heading}'")
    assert [c["method"] for c in api_calls(page, "/api/account/security")] == ["GET", "GET", "GET"]


def test_a_retry_does_not_take_focus_from_where_the_person_moved_it(page):
    page.site.api.reset(signed_in=True, security=True)
    page.site.api.override("GET", "/api/account/security", 503, {"error": "security_unavailable"})
    page.open("/account/security")
    page.wait_for("document.querySelector('[data-testid=\"button-retry-security-capability\"]')?.offsetParent")
    gate = page.site.api.hold("GET", "/api/account/security")
    press_enter_on(page, "button-retry-security-capability")
    assert gate.arrived.wait(10)
    page.wait_for("document.activeElement?.id === 'acct-security-heading'")
    page.eval("document.querySelector('[data-testid=\"account-tab-overview\"]').focus(); return true;")
    gate.release()
    page.wait_for("document.querySelector('[data-testid=\"sessions-section\"]')")
    time.sleep(0.3)
    assert page.active() == "account-tab-overview"


SECURITY_OFFERED_200 = (200, {"security": {"sessions": True, "password_change": True, "deletion_request": True}}, {})
OTHER_ACCOUNT_ID = str(uuid.UUID(int=0xB0B0B0B0B0B0B0B0B0B0B0B0B0B0B0B0))
SECTION_HEADING_IDS = {"security": "acct-security-heading", "privacy": "acct-privacy-heading"}


def become_another_account(page, verified=None):
    """This browser's session now belongs to another account (B): /me names B, and the server accepts only requests
    made for B. Synthetic: no real account."""
    api = page.site.api
    with api.lock:
        for session in list(api.sessions):
            api.owners[session] = OTHER_ACCOUNT_ID
    user = {"id": OTHER_ACCOUNT_ID, "email": "other@example.test", "created_at": CREATED_AT}
    if verified is not None:
        user["email_verified"] = verified
    for _ in range(4):
        api.override("GET", "/api/account/me", 200, {"user": user})


def start_a_pending_retry(page, where, answer):
    """A failed read, then Try again pressed from the keyboard; its answer (`answer`) is held. Returns the gate once
    focus rests on the section's heading."""
    page.site.files_mark = where == "privacy"
    page.site.api.reset(signed_in=True, security=True)
    page.site.api.override("GET", "/api/account/security", 503, {"error": "security_unavailable"})
    page.open(f"/account/{where}")
    page.wait_for(f"document.querySelector('[data-testid=\"button-retry-{where}-capability\"]')?.offsetParent")
    gate = page.site.api.hold("GET", "/api/account/security", answer)
    press_enter_on(page, f"button-retry-{where}-capability")
    assert gate.arrived.wait(10)
    page.wait_for(f"document.activeElement?.id === '{SECTION_HEADING_IDS[where]}'")
    return gate


def settled(page, where, outcome):
    if outcome == "recovers":
        page.wait_for("document.querySelector('[data-testid=\"deletion-section\"]')")
    else:
        page.wait_for(f"document.querySelector('[data-testid=\"{where}-capability-error\"]')")
    time.sleep(0.4)


@pytest.mark.parametrize("outcome", ["recovers", "fails again"])
@pytest.mark.parametrize("move", ["Tab within the section", "Shift+Tab out of it"])
@pytest.mark.parametrize("where", ["security", "privacy"])
def test_focus_moved_during_a_retry_stays_where_the_person_put_it(page, where, move, outcome):
    """Codex 2026-12-05 (NEEDS CORRECTION): once focus leaves the retry's heading, inside the section or out of it, the
    retry's answer never takes it back, whether the read succeeds or fails again."""
    gate = start_a_pending_retry(page, where, SECURITY_OFFERED_200 if outcome == "recovers" else SECURITY_UNAVAILABLE_503)
    page.key("Tab", "Tab", 9, shift=move.startswith("Shift"))
    moved = page.active()
    inside = page.eval(f"return !!document.activeElement.closest('[data-testid=\"account-panel-{where}\"]');")
    assert moved != SECTION_HEADING_IDS[where] and page.eval("return document.activeElement !== document.body;")
    assert inside is (move == "Tab within the section"), (moved, inside)
    gate.release()
    settled(page, where, outcome)
    assert page.active() == moved
    if outcome == "fails again":
        for section in SECURITY_SECTIONS:
            assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None


@pytest.mark.parametrize("outcome", ["recovers", "fails again"])
def test_leaving_the_section_during_a_retry_keeps_focus_with_the_section_chosen(page, outcome):
    gate = start_a_pending_retry(page, "security", SECURITY_OFFERED_200 if outcome == "recovers" else SECURITY_UNAVAILABLE_503)
    press_enter_on(page, "account-tab-overview")             # Navigation away, by keyboard.
    page.wait_for("location.pathname === '/account' && document.activeElement?.id === 'acct-overview-heading'")
    gate.release()
    if outcome == "recovers":
        page.wait_for("document.querySelector('[data-testid=\"sessions-section\"]')")
    else:
        page.wait_for("document.querySelector('[data-testid=\"button-retry-security-capability\"]')")
    time.sleep(0.4)
    assert page.active() == "acct-overview-heading"
    assert page.eval("return location.pathname;") == "/account"


@pytest.mark.parametrize("other", [False, True], ids=["same account", "another account"])
def test_an_account_transition_during_a_retry_ends_its_hold_on_focus_and_its_answer(page, other):
    """The account is confirmed again (the page restored from the back/forward cache) while the retry's answer is on
    its way: that answer, a success, is dropped, nothing protected appears from it, and the new context's own read
    (here a failure) never pulls focus to its Try again."""
    gate = start_a_pending_retry(page, "security", SECURITY_OFFERED_200)
    if other:
        become_another_account(page)
    page.site.api.override("GET", "/api/account/security", 503, {"error": "security_unavailable"})
    page.eval(RESTORE)
    page.wait_for("document.querySelector('[data-testid=\"security-capability-error\"]') && "
                  "!document.querySelector('[data-account-pending]')")
    focus = page.active()
    gate.release()                                           # The earlier context's success arrives late.
    time.sleep(0.6)
    for section in SECURITY_SECTIONS:
        assert page.eval(f"return document.querySelector('[data-testid=\"{section}\"]');") is None
    assert page.active() == focus != "button-retry-security-capability"
    if other:
        assert page.text("[data-testid='account-email']") == "other@example.test"


def test_security_settings_say_they_are_loading_until_the_server_answers(page):
    page.site.api.reset(signed_in=True, security=True)
    gate = page.site.api.hold("GET", "/api/account/security")
    page.open("/account/security")
    assert gate.arrived.wait(10)
    page.wait_for("document.querySelector('[data-testid=\"security-capability-loading\"] [role=status]')")
    assert page.text("[data-testid='security-capability-loading']") == "Loading your password and session settings…"
    assert page.eval("return document.querySelector('[data-testid=\"sessions-section\"]');") is None
    gate.release()
    page.wait_for("document.querySelector('[data-testid=\"sessions-section\"]')")
    assert page.eval("return document.querySelector('[data-testid=\"security-capability-loading\"]');") is None


def test_sign_out_other_sessions_keeps_this_browser_signed_in(page):
    open_security(page)
    page.site.api.sessions.add("another-device")
    page.click_selector("[data-testid='button-revoke-others']")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == "Other sessions were signed out\nThis browser stays signed in."
    assert api_calls(page, "/api/account/sessions/revoke-others")[0]["body"] == {}
    assert len(page.site.api.sessions) == 1 and "another-device" not in page.site.api.sessions
    assert page.eval("return location.pathname;") == "/account/security"


def open_revoke_all_dialog(page):
    # Focused first, as a person's click or key press leaves it (a scripted click() moves no focus), so the dialog
    # has its opener to return focus to.
    page.eval("document.querySelector('[data-testid=\"button-revoke-all\"]').focus();")
    page.click_selector("[data-testid='button-revoke-all']")
    page.wait_for("document.querySelector('[data-testid=\"dialog-revoke-all\"]')?.open")


def test_sign_out_everywhere_returns_to_sign_in(page):
    open_security(page)
    open_revoke_all_dialog(page)
    assert api_calls(page, "/api/account/sessions/revoke-all") == []      # Asked first: nothing is sent yet.
    page.click_selector("[data-testid='button-confirm-revoke-all']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == "You’re signed out everywhere\nSign in again to continue."
    assert api_calls(page, "/api/account/sessions/revoke-all")[0]["body"] == {} and page.site.api.sessions == set()


def test_sign_out_everywhere_asks_first_and_cancelling_sends_nothing(page):
    """The button only opens the confirmation (2026-12-05): it says every session ends, this one included. Cancel and
    Escape close it without a request, and focus returns to the button."""
    open_security(page)
    open_revoke_all_dialog(page)
    assert page.eval("return document.querySelector('[data-testid=\"button-revoke-all\"]').getAttribute('aria-haspopup');") == "dialog"
    text = page.text("[data-testid='dialog-revoke-all']")
    assert text.startswith("Sign out everywhere?") and "including this one" in text and "sign in again" in text
    assert page.eval("return !!document.activeElement.closest('dialog[open]');")
    page.click_selector("[data-testid='button-cancel-revoke-all']")
    page.wait_for("!document.querySelector('[data-testid=\"dialog-revoke-all\"]').open")
    page.wait_for("document.activeElement?.dataset.testid === 'button-revoke-all'")
    open_revoke_all_dialog(page)
    page.key("Escape", "Escape", 27)
    page.wait_for("!document.querySelector('[data-testid=\"dialog-revoke-all\"]').open")
    page.wait_for("document.activeElement?.dataset.testid === 'button-revoke-all'")
    time.sleep(0.4)
    assert api_calls(page, "/api/account/sessions/revoke-all") == [] and page.site.api.sessions
    assert page.eval("return location.pathname;") == "/account/security"


def test_a_failed_sign_out_everywhere_is_explained_in_its_dialog(page):
    open_security(page)
    page.site.api.override("POST", "/api/account/sessions/revoke-all", 503, {"error": "security_unavailable"})
    open_revoke_all_dialog(page)
    page.click_selector("[data-testid='button-confirm-revoke-all']")
    page.wait_for("document.querySelector('[data-testid=\"dialog-revoke-all-error\"]')")
    assert page.text("[data-testid='dialog-revoke-all-error']").startswith("That couldn’t be completed right now")
    assert page.eval("return document.querySelector('[data-testid=\"dialog-revoke-all\"]').open;")
    assert page.eval("return location.pathname;") == "/account/security"
    page.click_selector("[data-testid='button-cancel-revoke-all']")
    page.wait_for("document.activeElement?.dataset.testid === 'button-revoke-all'")


def test_password_change_sends_exactly_both_passwords_and_handles_a_wrong_one(page):
    open_security(page)
    # Inline validation first: nothing is sent.
    page.click_selector("[data-testid='password-section'] button[type=submit]")
    page.wait_for("document.querySelector('#security-current-password-error').textContent")
    assert page.text("#security-current-password-error") == "Enter your current password."
    assert api_calls(page, "/api/account/password") == [] and page.active() == "security-current-password"
    # A wrong current password is reported on its own field.
    page.type_into("#security-current-password", "not the password")
    page.type_into("#security-new-password", NEW_PASSWORD)
    page.click_selector("[data-testid='password-section'] button[type=submit]")
    page.wait_for("document.querySelector('#security-current-password-error').textContent.startsWith('That')")
    assert page.text("#security-current-password-error") == "That isn’t your current password."
    # The right one changes it; both inputs are emptied and never mirrored into attributes.
    page.eval("document.querySelector('#security-current-password').value = '';")
    page.type_into("#security-current-password", PASSWORD)
    page.click_selector("[data-testid='password-section'] button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='password-section'] [data-testid='account-notice']").startswith("Your password was changed")
    sent = api_calls(page, "/api/account/password")[-1]
    assert sent["body"] == {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    assert sent["content_type"] == "application/json" and page.site.api.password == NEW_PASSWORD
    assert page.eval("return [...document.querySelectorAll('[data-testid=\"password-section\"] input')]"
                     ".map(i => i.value + '|' + (i.getAttribute('value') ?? '')).join(',');") == "|,|"
    assert page.eval("return location.pathname;") == "/account/security"


@pytest.mark.parametrize("status, code, headers, title", [
    (429, "too_many_attempts", {"Retry-After": "120"}, "Too many attempts"),
    (429, "too_many_operations", {"Retry-After": "45"}, "Too many attempts"),
    (403, "account_unavailable", {}, "This account can’t be changed right now"),
    (503, "security_unavailable", {}, "That couldn’t be completed right now"),
])
def test_password_change_failures_are_explained_without_detail(page, status, code, headers, title):
    open_security(page)
    page.site.api.override("POST", "/api/account/password", status, {"error": code}, headers)
    page.type_into("#security-current-password", PASSWORD)
    page.type_into("#security-new-password", NEW_PASSWORD)
    page.click_selector("[data-testid='password-section'] button[type=submit]")
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='password-section'] [data-testid='account-notice']").startswith(title)
    assert page.site.api.password == PASSWORD


def test_deletion_request_needs_the_password_and_signs_the_account_out(page):
    billing = {"subscription_status": "active", "cancel_at_period_end": False,
               "current_period_end": "2026-12-01T00:00:00+00:00", "portal_available": True}
    open_privacy(page, tier="paid", billing=billing)
    # The server refuses a deletion request while the subscription can still charge (409 billing_resolution_required).
    assert page.text("[data-testid='deletion-subscription-note']") == (
        "This account can’t be deleted while Kalillac Premium can still charge. Cancel it first in Plan & billing; "
        "once it’s set to end, you can request deletion.")
    # Beside the action, with the way to Plan & billing.
    assert page.eval("return document.querySelector('[data-testid=\"deletion-subscription\"] "
                     "[data-testid=\"link-deletion-billing\"]').getAttribute('href');") == "/account/billing"
    # And again in the confirmation itself, beside the final button.
    page.click_selector("[data-testid='button-open-deletion']")
    page.wait_for("document.querySelector('[data-testid=\"deletion-subscription-confirm\"]')")
    assert page.text("[data-testid='deletion-subscription-confirm']") == \
        "This request is refused while Kalillac Premium can still charge. Cancel it first in Plan & billing."
    page.click_selector("[data-testid='deletion-section'] .acct-text-button")
    # The form opens only on request, and nothing is sent without the password.
    assert page.eval("return document.querySelector('#deletion-current-password');") is None
    page.click_selector("[data-testid='button-open-deletion']")
    page.wait_for("document.activeElement?.id === 'deletion-current-password'")
    page.click_selector("[data-testid='button-request-deletion']")
    page.wait_for("document.querySelector('#deletion-current-password-error').textContent")
    assert api_calls(page, "/api/account/deletion-request") == []
    page.type_into("#deletion-current-password", "not the password")
    page.click_selector("[data-testid='button-request-deletion']")
    page.wait_for("document.querySelector('#deletion-current-password-error').textContent.startsWith('That')")
    assert not page.site.api.deletion_requested
    page.eval("document.querySelector('#deletion-current-password').value = '';")
    page.type_into("#deletion-current-password", PASSWORD)
    page.click_selector("[data-testid='button-request-deletion']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == (
        "Your deletion request was received\n"
        "This account is signed out everywhere and can no longer be used to sign in.")
    assert api_calls(page, "/api/account/deletion-request")[-1]["body"] == {"current_password": PASSWORD}
    assert page.site.api.deletion_requested and page.site.api.sessions == set()


def test_a_deletion_request_refused_for_billing_says_why_and_keeps_the_session(page):
    billing = {"subscription_status": "active", "cancel_at_period_end": False,
               "current_period_end": "2026-12-01T00:00:00+00:00", "portal_available": True}
    open_privacy(page, tier="paid", billing=billing)
    page.site.api.override("POST", "/api/account/deletion-request", 409, {"error": "billing_resolution_required"}, {})
    page.click_selector("[data-testid='button-open-deletion']")
    page.wait_for("document.activeElement?.id === 'deletion-current-password'")
    page.type_into("#deletion-current-password", PASSWORD)
    page.click_selector("[data-testid='button-request-deletion']")
    page.wait_for("document.querySelector('[data-testid=\"deletion-section\"] [data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='deletion-section'] [data-testid='account-notice']") == (
        "This account can’t be deleted yet\n"
        "Its billing can still charge, for example while Kalillac Premium is set to renew. Cancel Premium in Plan & "
        "billing; once it’s set to end, request deletion again. You’re still signed in.")
    assert page.eval("return location.pathname;") == "/account/privacy"
    assert not page.site.api.deletion_requested


def test_an_expired_session_during_a_security_action_returns_to_sign_in(page):
    open_security(page)
    page.site.api.sessions.clear()
    page.click_selector("[data-testid='button-revoke-others']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == "Your session has ended\nSign in again to continue."


# --- navigation, metadata and history ----------------------------------------------------------------------------


EXPECTED_TITLES = {
    "/account/sign-in": "Sign in — Kalillac AI", "/account/create": "Create an account — Kalillac AI",
    "/account/recovery": "Reset your password — Kalillac AI",
    "/account/recovery/confirm": "Choose a new password — Kalillac AI",
    "/account/verify": "Verify your email — Kalillac AI",
}


@pytest.mark.parametrize("path", list(EXPECTED_TITLES))
def test_direct_load_metadata_is_route_specific_and_noindex(page, path):
    fragment = "#token=" + TOKEN if path in ("/account/recovery/confirm", "/account/verify") else ""
    page.open(path + fragment)
    page.wait_for(f"document.title === {json.dumps(EXPECTED_TITLES[path])}")
    meta = page.eval("""return {
      robots: document.querySelector('meta[name=robots]').content,
      canonical: document.querySelector('link[rel=canonical]').href,
      og: document.querySelector('meta[property="og:url"]').content,
      head: document.head.outerHTML };""")
    assert meta["robots"] == "noindex, nofollow"
    assert meta["canonical"] == meta["og"] == "https://kalillac.ai" + path
    assert TOKEN not in meta["head"] and EMAIL not in meta["head"] and "#" not in meta["canonical"]


def test_in_app_navigation_back_forward_refresh_and_focus(page):
    page.open("/account/sign-in")
    page.wait_for("document.querySelector('[data-testid=\"link-create-account\"]')")
    page.eval("window.scrollTo(0, 400);")
    page.click_selector("[data-testid='link-create-account']")
    page.wait_for("location.pathname === '/account/create' && document.querySelector('#confirm-password')")
    assert page.eval("return Math.round(window.scrollY);") == 0
    assert page.active() == "acct-title"
    assert page.eval("return document.title;") == "Create an account — Kalillac AI"
    page.eval("history.back();")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#password')")
    page.eval("history.forward();")
    page.wait_for("location.pathname === '/account/create' && document.querySelector('#confirm-password')")
    page.dt.call("Page.reload", {}, page.session)
    page.wait_for("location.pathname === '/account/create' && document.querySelector('#confirm-password')")
    # Leaving for a public page restores public, indexable metadata.
    page.click_selector("[data-testid='link-footer-privacy']")
    page.wait_for("location.pathname === '/privacy' && document.querySelector('h1.doc-title')")
    assert page.eval("return document.querySelector('meta[name=robots]').content;") == "index, follow"
    assert page.eval("return document.title;") == "Privacy — Kalillac AI"


def test_keyboard_order_on_sign_in(page):
    sign_in_form(page)
    page.eval("document.querySelector('#email').focus();")
    order = [page.active()]
    for _ in range(6):
        page.key("Tab", "Tab", 9)
        order.append(page.active())
    assert order == ["email", "password", "reveal:password", "Sign in", "link-forgot-password",
                     "link-create-account", "link-continue-private"]
    page.key("Tab", "Tab", 9, shift=True)
    assert page.active() == "link-create-account"


def test_continue_without_an_account_goes_to_the_private_chat(page):
    sign_in_form(page)
    assert page.eval("return document.querySelector('[data-testid=\"link-continue-private\"]').getAttribute('href');") == "/#chat"


# --- appearance: Light, Dark or System (Phase 4C.1) ----------------------------------------------------------------
# The choice is made in the dashboard (cards) or any page's footer (compact); it applies at once, is kept in this
# browser as one word, holds across pages from their first frame, and never changes the homepage's own composition.

THEME = ("return [document.documentElement.getAttribute('data-theme'), "
         "document.documentElement.getAttribute('data-appearance'), localStorage.getItem('kalillac.appearance')];")
FIRST_FRAME = ("requestAnimationFrame(() => { window.__firstFrame = "
               "[document.documentElement.getAttribute('data-theme'), !!document.querySelector('link[rel=stylesheet]')]; });")
ACCOUNT_SHOWN = "document.querySelector('[data-testid=\"appearance-section\"]')"
# The appearance cards are in Personalization (Phase 4C.3): that section, shown.
PERSONALIZATION_SHOWN = ("document.querySelector('[data-testid=\"appearance-section\"]')?.offsetParent"
                         " && document.querySelector('[data-testid=\"account-panel-personalization\"]').hidden === false")


def device_scheme(page, value):
    page.dt.call("Emulation.setEmulatedMedia", {"features": [
        {"name": "prefers-color-scheme", "value": value},
        {"name": "prefers-reduced-motion", "value": "no-preference"}]}, page.session)


CONTRAST = """
const lum = c => { const v = c.slice(0, 3).map(x => x / 255).map(x => x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4);
  return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]; };
const parse = s => s.match(/[\\d.]+/g).map(Number);
const behind = el => { for (let e = el; e; e = e.parentElement) { const s = getComputedStyle(e), b = parse(s.backgroundColor);
    if (s.backgroundImage !== 'none') return null;                       // a gradient: not measured here
    if (b.length < 4 || b[3] > 0.99) return b; } return [255, 255, 255]; };
const out = [];
for (const selector of SELECTORS) for (const el of document.querySelectorAll(selector)) {
  if (el.offsetParent === null) continue;
  const bg = behind(el); if (!bg) continue;
  const fg = parse(getComputedStyle(el).color), a = lum(fg), b = lum(bg);
  out.push([selector, Math.round((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) * 100) / 100]);
}
return out;
"""
DASHBOARD_TEXT = [".dash-tab", ".dash-card-label", ".dash-card-value", ".dash-card-meta", ".dash-card-link",
                  ".acct-section-title", ".acct-section-text", ".appearance-label", ".appearance-hint", ".dash-group-title", ".dash-group-text",
                  ".acct-identity-email", ".acct-identity-meta", ".dash-section-title", ".dash-section-lede", ".dash-value"]


def contrasts(page, selectors):
    return page.eval(CONTRAST.replace("SELECTORS", json.dumps(selectors)))


def test_system_is_the_default_follows_the_device_and_stores_nothing(page):
    page.site.api.reset()
    device_scheme(page, "light")
    page.open("/account/sign-in", ready="document.querySelector('main form')")
    assert page.eval(THEME) == ["light", "system", None]
    assert page.eval("return document.querySelector('[data-testid=\"appearance-compact-system\"]').getAttribute('aria-checked');") == "true"
    light = page.eval("return getComputedStyle(document.querySelector('.acct-primary')).color;")
    device_scheme(page, "dark")                                   # The device changes while the page is open.
    page.wait_for("document.documentElement.getAttribute('data-theme') === 'dark'")
    assert page.eval(THEME) == ["dark", "system", None]
    assert page.eval("return getComputedStyle(document.querySelector('.acct-primary')).color;") != light
    # A page opened on a dark device is dark from its first frame, before its stylesheet could flash light.
    recorder = page.dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": FIRST_FRAME}, page.session)
    try:
        page.open("/account/create", ready="document.querySelector('main form')")
        assert page.eval("return window.__firstFrame;")[0] == "dark"
    finally:
        page.dt.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": recorder["identifier"]}, page.session)
        device_scheme(page, "light")
    assert page.eval("return localStorage.length;") == 0


def test_choosing_an_appearance_applies_at_once_and_holds_across_pages(page):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True)
    device_scheme(page, "light")
    page.open("/account/personalization", ready=PERSONALIZATION_SHOWN)
    group = page.eval("""const g = document.querySelector('[data-testid="appearance-cards"]');
      return [g.getAttribute('role'), document.getElementById(g.getAttribute('aria-labelledby')).textContent,
              [...g.querySelectorAll('[role="radio"]')].map(r => [r.dataset.appearanceChoice, r.getAttribute('aria-checked'), r.tabIndex])];""")
    assert group == ["radiogroup", "Appearance", [["light", "false", -1], ["dark", "false", -1], ["system", "true", 0]]]
    assert all(ratio >= 4.5 for _, ratio in contrasts(page, DASHBOARD_TEXT)), contrasts(page, DASHBOARD_TEXT)
    try:
        page.click_selector("[data-testid='appearance-cards-dark']")
        assert page.eval(THEME) == ["dark", "dark", "dark"]
        time.sleep(0.5)                                            # Colours settle (their own short transitions).
        # A designed dark surface, not a filter: the panel is the dark palette's raised surface, with light ink.
        assert page.eval("return [getComputedStyle(document.querySelector('.acct-body')).backgroundColor, "
                         "getComputedStyle(document.documentElement).filter, getComputedStyle(document.body).filter];") \
            == ["rgb(17, 29, 58)", "none", "none"]
        dark = contrasts(page, DASHBOARD_TEXT)
        assert len(dark) >= 12 and all(ratio >= 4.5 for _, ratio in dark), dark
        # It holds after a refresh and on other pages, from their first frame, with exactly the one word stored.
        recorder = page.dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": FIRST_FRAME}, page.session)
        try:
            for path, ready in (("/account", ACCOUNT_SHOWN), ("/privacy", "document.querySelector('.doc-title')"),
                                ("/account/premium", "document.querySelector('[data-testid=\"premium-page\"]')")):
                page.open(path, ready=ready)
                assert page.eval(THEME) == ["dark", "dark", "dark"], path
                assert page.eval("return window.__firstFrame;")[0] == "dark", path
        finally:
            page.dt.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": recorder["identifier"]}, page.session)
        assert page.eval("return [localStorage.length, Object.keys(localStorage)];") == [1, ["kalillac.appearance"]]
        # The homepage keeps its own composition whatever is chosen, and offers no control of its own.
        page.open("/", ready=HERO)
        assert page.eval("return [getComputedStyle(document.querySelector('.home-composer')).backgroundColor, "
                         "getComputedStyle(document.querySelector('.site-footer')).backgroundColor, "
                         "getComputedStyle(document.querySelector('.home-shell')).backgroundColor, "
                         "!!document.querySelector('[role=\"radiogroup\"]')];") \
            == ["rgb(255, 255, 255)", "rgb(255, 255, 255)", "rgb(244, 247, 252)", False]
        # The footer's control on any other page: a radio group moved with the arrow keys; System keeps nothing.
        page.open("/terms", ready="document.querySelector('.doc-title')")
        page.eval("document.querySelector('[data-testid=\"appearance-compact-dark\"]').focus(); return true;")
        page.key("ArrowRight", "ArrowRight", 39)
        assert page.eval(THEME) == ["light", "system", None]
        assert page.eval("return document.activeElement.dataset.testid;") == "appearance-compact-system"
        page.key("ArrowLeft", "ArrowLeft", 37)
        page.key("ArrowLeft", "ArrowLeft", 37)
        assert page.eval(THEME) == ["light", "light", "light"]
        assert page.eval("return [...document.querySelectorAll('[data-testid=\"appearance-compact\"] [role=\"radio\"]')]"
                         ".map(r => [r.getAttribute('aria-checked'), r.tabIndex]);") == [["true", 0], ["false", -1], ["false", -1]]
        # Light chosen on a dark device stays light.
        device_scheme(page, "dark")
        time.sleep(0.3)
        assert page.eval(THEME) == ["light", "light", "light"]
        page.click_selector("[data-testid='appearance-compact-system']")
        page.wait_for("document.documentElement.getAttribute('data-theme') === 'dark'")
        assert page.eval(THEME) == ["dark", "system", None]
    finally:
        device_scheme(page, "light")
        page.eval("localStorage.removeItem('kalillac.appearance'); return true;")


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_sign_in_and_premium_text_contrast_in_both_appearances(page, appearance):
    """Text on flat surfaces of the sign-in form and the Premium page: at least 4.5:1 in each appearance. (Text on the
    navy gradients is measured in the review, not here; this is a spot check, not a full audit.)"""
    page.site.files_mark = True
    page.site.api.reset()
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    device_scheme(page, appearance)
    try:
        page.open("/account/sign-in", ready="document.querySelector('main form')")
        assert page.eval("return document.documentElement.getAttribute('data-theme');") == appearance
        form = contrasts(page, [".acct-title", ".acct-lede", ".acct-field label", ".acct-link", ".acct-alternatives p",
                                ".acct-reveal", ".appearance-compact .appearance-option", ".footer-bottom span"])
        assert len(form) >= 8 and all(ratio >= 4.5 for _, ratio in form), form
        page.open("/account/premium", ready=PREMIUM_READY)
        premium = contrasts(page, [".premium-h2", ".premium-feature strong", ".premium-feature-text", ".premium-table tbody th",
                                   ".premium-table td", ".premium-footnote", ".m-sample h3", ".m-sample p", ".m-gallery-note"])
        assert len(premium) >= 20 and all(ratio >= 4.5 for _, ratio in premium), premium
        # One h1, and no heading level skipped on the way down (the sample titles sit directly under their section).
        levels = page.eval("return [...document.querySelectorAll('main h1, main h2, main h3, main h4')]"
                           ".filter(h => !h.closest('dialog')).map(h => Number(h.tagName[1]));")
        assert levels.count(1) == 1 and all(b - a <= 1 for a, b in zip(levels, levels[1:])), levels
    finally:
        device_scheme(page, "light")


# --- layout, reflow and motion -------------------------------------------------------------------------------------


LAYOUT_ROUTES = ["/account/sign-in", "/account/create", "/account/recovery", "/account"]


@pytest.mark.parametrize("size,mobile", [(DESKTOP, False), (PHONE, True), (NARROW, True), ((640, 450), False),
                                         (TABLET, True), (LANDSCAPE, True)])
def test_layout_reflows_without_horizontal_overflow(page, size, mobile):
    page.resize(size, mobile)
    for path in LAYOUT_ROUTES:
        if path == "/account":
            # The fullest overview: unverified, with billing available.
            page.site.api.reset(signed_in=True, verification=False, billing=dict(FREE_BILLING))
            ready = "document.querySelector('[data-testid=\"billing-needs-verification\"]')"
        else:
            page.site.api.reset()
            ready = "document.querySelector('main form')"
        page.open(path)
        page.wait_for(ready)
        measure = """
          const primary = document.querySelector('.acct-primary').getBoundingClientRect();
          const asideEl = document.querySelector('.acct-aside');
          const aside = asideEl ? asideEl.getBoundingClientRect() : null;
          const tabsEl = document.querySelector('.dash-tabs');
          const tabs = tabsEl ? tabsEl.getBoundingClientRect() : null;
          const panelEl = document.querySelector('.dash-panel:not([hidden])');
          const panel = panelEl ? panelEl.getBoundingClientRect() : null;
          const small = [...document.querySelectorAll('main button, main a, main input')]
            .filter(e => e.offsetParent !== null)
            .map(e => [e.dataset.testid || e.id || e.textContent.trim(), e.getBoundingClientRect().height])
            .filter(([, h]) => h < 44);
          return { scroll: document.documentElement.scrollWidth, width: window.innerWidth,
                   primary: [primary.left, primary.top, primary.right], aside: aside ? [aside.left, aside.top] : null,
                   tabs: tabs ? [tabs.left, tabs.top, tabs.right, tabs.bottom] : null,
                   panel: panel ? [panel.left, panel.top, panel.right] : null, small };"""
        geometry = page.eval(measure)
        assert geometry["scroll"] <= geometry["width"], (path, size)
        assert geometry["small"] == [], (path, size, geometry["small"])
        if path == "/account":
            # The dashboard: no side note; its navigation is a column beside the section on a desktop and a row
            # above it otherwise, and every section fits the screen with full-size controls.
            assert geometry["aside"] is None
            for name in ("overview", "personalization", "subscription", "security"):
                open_tab(page, name)
                shown = page.eval(measure)
                assert shown["scroll"] <= shown["width"], (name, size)
                assert shown["small"] == [], (name, size, shown["small"])
                if size == DESKTOP:
                    assert shown["tabs"][2] <= shown["panel"][0], (name, shown)
                else:
                    assert shown["tabs"][3] <= shown["panel"][1] and shown["tabs"][0] >= 0, (name, shown)
                    assert shown["panel"][2] <= shown["width"], (name, shown)
        elif size == DESKTOP:
            # Two columns of one surface: the note starts where the task ends
            # (no overlap) and both begin on the same line.
            assert geometry["aside"][0] >= geometry["primary"][2], path
            assert abs(geometry["aside"][1] - geometry["primary"][1]) < 2, path
        else:
            assert geometry["aside"][1] > geometry["primary"][1], path          # form first, then the aside


def test_forms_keep_their_measure_on_tablets_and_landscape_phones(page):
    # One column below 900px, but a form stretched across a tablet strands its
    # Show control far from the text; the 520px measure holds until phone width.
    for size in (TABLET, LANDSCAPE):
        page.resize(size, True)
        for path in ("/account/sign-in", "/account/create", "/account/recovery"):
            page.site.api.reset()
            page.open(path)
            page.wait_for("document.querySelector('main form input')")
            geometry = page.eval("""
              const inputs = [...document.querySelectorAll('main form input')].filter(e => e.offsetParent !== null);
              const first = inputs[0].getBoundingClientRect();
              return { widths: inputs.map(e => e.getBoundingClientRect().width),
                       firstBottom: first.bottom, height: window.innerHeight };""")
            assert max(geometry["widths"]) <= 520, (path, size, geometry["widths"])
            if size == LANDSCAPE:
                # A phone on its side shows the first field without scrolling.
                assert geometry["firstBottom"] <= geometry["height"], (path, geometry)


def test_the_navigation_stays_beside_a_long_section(page):
    open_security(page, tier="paid", verification=True, billing={
        "subscription_status": "active", "cancel_at_period_end": False,
        "current_period_end": "2026-12-01T17:00:00+00:00", "portal_available": True})
    page.resize((1280, 600), False)
    open_tab(page, "security")
    # Instant: the site scrolls smoothly by default.
    page.eval("const p = document.querySelector('.dash-panel:not([hidden])').getBoundingClientRect();"
              " window.scrollTo({ top: scrollY + p.bottom - innerHeight, behavior: 'instant' });")
    page.eval("await new Promise(r => requestAnimationFrame(() => setTimeout(r, 50)));")
    tabs = page.eval("""
      const tabs = document.querySelector('nav.dash-nav').getBoundingClientRect();
      const header = document.querySelector('.site-header').getBoundingClientRect();
      const panel = document.querySelector('.dash-panel:not([hidden])').getBoundingClientRect();
      return { top: tabs.top, bottom: tabs.bottom, right: tabs.right, headerBottom: header.bottom,
               panelLeft: panel.left, height: window.innerHeight, scrolled: window.scrollY };""")
    assert tabs["scrolled"] > 300, tabs                       # the panel really is long
    assert tabs["top"] >= tabs["headerBottom"] and tabs["bottom"] <= tabs["height"], tabs
    assert tabs["right"] <= tabs["panelLeft"], tabs
    # On a phone the navigation is an ordinary row above the section.
    page.resize(PHONE, True)
    page.eval("window.scrollTo(0, 0);")
    assert page.eval("return getComputedStyle(document.querySelector('nav.dash-nav')).position;") == "static"
    assert no_overflow(page)


def test_every_overview_action_spans_its_section_on_a_phone(page):
    page.resize(PHONE, True)
    open_security(page, verification=False, billing=dict(FREE_BILLING))
    widths = []
    for name in ("overview", "personalization", "subscription", "privacy", "security"):
        open_tab(page, name)
        widths += page.eval("""
          return [...document.querySelectorAll('main .acct-section')].flatMap(section => {
            const style = getComputedStyle(section);
            const inner = section.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
            return [...section.querySelectorAll('.acct-button')].filter(b => b.offsetParent !== null)
              .map(b => [b.dataset.testid || b.textContent.trim(), Math.round(b.getBoundingClientRect().width),
                         Math.round(inner)]);
          });""")
    labels = [label for label, _, _ in widths]
    assert {"button-request-verification", "button-sign-out", "button-edit-display-name", "button-open-deletion",
            "link-privacy-appearance"} <= set(labels), labels
    assert [w for w in widths if abs(w[1] - w[2]) > 1] == []


def test_reduced_motion_removes_transitions(page):
    page.dt.call("Emulation.setEmulatedMedia", {"features": [
        {"name": "prefers-reduced-motion", "value": "reduce"}]}, page.session)
    sign_in_form(page)
    durations = page.eval("""return ['#email', 'button[type=submit]'].map(s =>
      getComputedStyle(document.querySelector(s)).transitionDuration.split(',').map(parseFloat));""")
    assert all(value < 0.001 for group in durations for value in group)


# --- My Files (a files deployment): every stored file, managed whatever the plan (Codex F2, F6) --------------

FILES = [
    {"id": "AaAaAaAaAaAaAaAaAaAaAa", "filename": "launch-plan.pptx", "media_type": "x", "size": 186_257,
     "origin": "generated", "created_at": "2026-11-10T09:00:00+00:00", "expires_at": "2026-12-10T09:00:00+00:00",
     "parent_id": None, "available": True},
    {"id": "BbBbBbBbBbBbBbBbBbBbBb", "filename": "notes.txt", "media_type": "text/plain", "size": 912,
     "origin": "uploaded", "created_at": "2026-10-01T09:00:00+00:00", "expires_at": "2026-10-31T09:00:00+00:00",
     "parent_id": None, "available": False},
]
FILES_READY = "document.querySelector('[data-testid=\"files-list\"], [data-testid=\"files-empty\"]')"


def open_files(page, files=FILES, **reset):
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=files, **reset)
    page.open("/account")
    page.wait_for(FILES_READY)
    open_tab(page, "files")


DIALOG_OPEN = "document.querySelector('[data-testid=\"dialog-delete-file\"]').open"


def delete_dialog(page):
    return page.eval("""const d = document.querySelector('[data-testid="dialog-delete-file"]');
      return { open: d.open, tag: d.tagName, modal: d.matches(':modal'),
        title: document.getElementById(d.getAttribute('aria-labelledby')).textContent,
        text: document.getElementById(d.getAttribute('aria-describedby')).innerText.replace(/\\s+/g, ' ').trim(),
        file: d.querySelector('[data-testid="dialog-delete-file-name"]').textContent,
        buttons: [...d.querySelectorAll('button')].map(b => b.textContent.trim()),
        error: d.querySelector('[role="alert"]')?.textContent ?? null,
        focus: document.activeElement ? document.activeElement.dataset.testid || null : null };""")


def file_rows(page):
    return page.eval(r"""return [...document.querySelectorAll('[data-testid="file-row"]')].map(row => ({
        text: row.innerText.replace(/\s+/g, ' ').trim(), available: row.dataset.available,
        download: row.querySelector('[data-testid="link-download-file"]')?.getAttribute('href') ?? null}));""")


def test_the_files_section_appears_only_on_a_files_deployment(page):
    page.site.api.reset(signed_in=True, files=FILES)          # The API has files, but the page is not marked.
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"button-sign-out\"]')")
    page.after_json_reads(2)
    assert page.eval("return document.querySelector('[data-testid=\"files-section\"]');") is None
    assert api_calls(page, "/api/files") == []
    open_files(page)
    assert page.text("#acct-files-heading") == "My Files"
    assert_only_current_functionality(page)


def test_a_customer_who_left_premium_downloads_and_deletes_files_and_an_expired_one_can_only_be_deleted(page):
    open_files(page, tier="free")                              # No longer Premium: the files are still theirs.
    rows = file_rows(page)
    assert rows[0]["available"] == "true" and rows[0]["download"] == "/api/files/AaAaAaAaAaAaAaAaAaAaAa"
    assert rows[0]["text"].startswith("PPTX launch-plan.pptx PowerPoint presentation 182 KB Available until")
    assert rows[1]["available"] == "false" and rows[1]["download"] is None
    assert rows[1]["text"].startswith("TXT notes.txt Text file 912 bytes Expired, no longer downloadable")
    # Deleting asks once, then removes it from the account.
    assert not page.eval("return " + DIALOG_OPEN + ";")
    page.click_selector("[data-testid='file-row'][data-available='false'] [data-testid='button-delete-file']")
    page.wait_for(DIALOG_OPEN)
    dialog = delete_dialog(page)
    assert dialog["tag"] == "DIALOG" and dialog["modal"] and dialog["title"] == "Permanently delete this file?"
    assert dialog["file"] == "notes.txt" and "can’t be undone" in dialog["text"]
    assert dialog["buttons"] == ["Cancel", "Delete file"] and dialog["focus"] == "button-cancel-delete-file"
    assert api_calls(page, "/api/files/BbBbBbBbBbBbBbBbBbBbBb") == []      # Opening it deletes nothing.
    page.click_selector("[data-testid='button-confirm-delete-file']")
    page.wait_for("document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-notice']") == "File deleted\nnotes.txt was removed from your account."
    (call,) = api_calls(page, "/api/files/BbBbBbBbBbBbBbBbBbBbBb")
    assert call["method"] == "DELETE" and call["cookie"] is True and call["body"] is None
    assert not page.eval("return " + DIALOG_OPEN + ";")
    assert [r["text"].split(" ")[1] for r in file_rows(page)] == ["launch-plan.pptx"]
    assert [f["id"] for f in page.site.api.files] == ["AaAaAaAaAaAaAaAaAaAaAa"]
    # Cancel leaves the file alone.
    page.click_selector("[data-testid='button-delete-file']")
    page.wait_for(DIALOG_OPEN)
    assert delete_dialog(page)["file"] == "launch-plan.pptx"
    page.click_selector("[data-testid='button-cancel-delete-file']")
    page.wait_for("!" + DIALOG_OPEN)
    assert len(page.site.api.files) == 1 and api_calls(page, "/api/files/AaAaAaAaAaAaAaAaAaAaAa") == []
    assert len(file_rows(page)) == 1


def test_the_delete_dialog_is_modal_keyboard_operable_and_returns_focus(page):
    open_files(page)
    # Opened from the keyboard: focus moves into the dialog, on Cancel (the safe choice).
    page.eval("document.querySelector('[data-testid=\"button-delete-file\"]').focus();")
    page.key("Enter", "Enter", 13, text="\r")
    page.wait_for(DIALOG_OPEN)
    assert delete_dialog(page)["focus"] == "button-cancel-delete-file"
    # Tab stays inside the dialog (the page behind a modal dialog is inert).
    # From the last control Tab may leave the document for the browser's own controls (nothing in the page is
    # focused then); it never reaches the page behind the dialog.
    seen = set()
    for _ in range(6):
        page.key("Tab", "Tab", 9)
        seen.add(page.eval("const a = document.activeElement; return a.closest('[data-testid=\"dialog-delete-file\"]') ? "
                           "a.dataset.testid : a === document.body ? 'browser' : 'page behind';"))
    assert {"button-cancel-delete-file", "button-confirm-delete-file"} <= seen and "page behind" not in seen, seen
    # Escape closes it, deletes nothing and returns focus to the Delete button that opened it.
    page.key("Escape", "Escape", 27)
    page.wait_for("!" + DIALOG_OPEN)
    assert page.eval("return document.activeElement.dataset.testid;") == "button-delete-file"
    assert api_calls(page, "/api/files/AaAaAaAaAaAaAaAaAaAaAa") == [] and len(page.site.api.files) == 2
    # The confirming button is the filled destructive one; Cancel is the quiet one.
    page.click_selector("[data-testid='button-delete-file']")
    page.wait_for(DIALOG_OPEN)
    colours = page.eval("""const cs = t => getComputedStyle(document.querySelector(`[data-testid="${t}"]`));
      return [cs('button-confirm-delete-file').backgroundColor, cs('button-confirm-delete-file').color,
              cs('button-cancel-delete-file').backgroundColor];""")
    assert colours == ["rgb(180, 35, 24)", "rgb(255, 255, 255)", "rgb(255, 255, 255)"], colours
    page.click_selector("[data-testid='button-cancel-delete-file']")
    page.wait_for("!" + DIALOG_OPEN)


def test_a_deletion_that_fails_stays_in_the_dialog_and_says_so(page):
    open_files(page)
    page.site.api.override("DELETE", "/api/files/AaAaAaAaAaAaAaAaAaAaAa", 503, {"error": "service_unavailable"})
    page.click_selector("[data-testid='button-delete-file']")
    page.wait_for(DIALOG_OPEN)
    page.click_selector("[data-testid='button-confirm-delete-file']")
    page.wait_for("document.querySelector('[data-testid=\"dialog-delete-file\"] [role=\"alert\"]')")
    dialog = delete_dialog(page)
    assert dialog["open"] and dialog["error"].startswith("That couldn’t be completed right now")
    assert len(file_rows(page)) == 2 and len(page.site.api.files) == 2
    page.click_selector("[data-testid='button-cancel-delete-file']")
    page.wait_for("!" + DIALOG_OPEN)
    # Asking again starts clean: the earlier failure is not shown for another attempt.
    page.click_selector("[data-testid='button-delete-file']")
    page.wait_for(DIALOG_OPEN)
    assert delete_dialog(page)["error"] is None


# What the vocabulary test inspects after its reload (the list it reads below).
VOCABULARY_SECTIONS = ['account-email', 'billing-section', 'files-section', 'password-section', 'button-sign-out',
                       'deletion-section', 'appearance-section', 'name-section']


def test_the_account_sections_are_addresses_with_one_vocabulary(page):
    """UX-06: each section is a link to its own address, marked as the current page; a change of section moves focus
    to its heading (AX-08's destination focus); Back, Forward and reload return to the section; nothing is lost or
    asked twice in between."""
    # A Premium account: a Free one also asks /api/files once more, to learn what Premium adds (PremiumDiscovery).
    open_files(page, security=True, tier="paid", billing={
        "subscription_status": "active", "cancel_at_period_end": False,
        "current_period_end": "2026-12-01T17:00:00+00:00", "portal_available": True})
    open_tab(page, "overview")
    state = dashboard_state(page)
    assert state["list"] == ["Account sections"] and state["path"] == "/account"
    assert [tab[0] for tab in state["tabs"]] == list(ACCOUNT_TABS)
    assert [tab[3] for tab in state["tabs"]] == ["Overview", "Personalization", "My Files", "Plan & billing",
                                                 "Privacy & data", "Security"]
    assert [tab[2] for tab in state["tabs"]] == [SECTION_PATHS[name] for name in ACCOUNT_TABS]
    # Exactly one link is the current page; every link is an ordinary tab stop; each section is named by its heading.
    assert [tab[1] for tab in state["tabs"]] == ["page", None, None, None, None, None]
    assert page.eval("return [...document.querySelectorAll('.dash-nav a')].every(a => a.tabIndex === 0);")
    assert page.eval("return document.querySelectorAll('[role=\"tab\"], [role=\"tablist\"], [role=\"tabpanel\"]').length;") == 0
    assert state["panels"] == [[f"acct-panel-{name}", name != "overview", SECTION_HEADINGS[name]] for name in ACCOUNT_TABS]
    # Each link opens its section at its own address, with its own title, and reading continues at its heading.
    for name in ("files", "subscription", "privacy", "personalization", "security", "overview"):
        page.eval(f"document.querySelector('[data-testid=\"account-tab-{name}\"]').focus(); return true;")
        page.key("Enter", "Enter", 13, text="\r")
        page.wait_for(f"document.querySelector('[data-testid=\"account-panel-{name}\"]').hidden === false")
        state = dashboard_state(page)
        assert state["path"] == SECTION_PATHS[name] and state["focus"] == SECTION_HEADINGS[name], (name, state)
        assert [panel[0] for panel in state["panels"] if not panel[1]] == [f"acct-panel-{name}"], name
        assert [tab[0] for tab in state["tabs"] if tab[1] == "page"] == [name]
    assert page.eval("return document.title;") == "Your account — Kalillac AI"
    # Back and Forward walk the sections visited, and focus follows; a reload stays on the section.
    page.eval("history.back();")
    page.wait_for("location.pathname === '/account/security' && "
                  "document.querySelector('[data-testid=\"account-panel-security\"]').hidden === false")
    page.wait_for("document.activeElement?.id === 'acct-security-heading'")
    assert page.eval("return document.title;") == "Security — Your account — Kalillac AI"
    page.eval("history.back();")
    page.wait_for("location.pathname === '/account/personalization' && "
                  "document.querySelector('[data-testid=\"account-panel-personalization\"]').hidden === false")
    page.eval("history.forward();")
    page.wait_for("location.pathname === '/account/security' && document.activeElement?.id === 'acct-security-heading'")
    page.dt.call("Page.reload", {}, page.session)
    # Ready once every section inspected below is there: the password and deletion sections follow the security
    # capability read, which answers after Sign out is shown.
    page.wait_for(f"document.querySelector('[data-testid=\"button-sign-out\"]')?.offsetParent && "
                  f"{json.dumps(VOCABULARY_SECTIONS)}.every(t => document.querySelector(`[data-testid=\"${{t}}\"]`))")
    assert dashboard_state(page)["path"] == "/account/security"
    # Pressing the section already shown adds no history entry.
    length = page.eval("return history.length;")
    page.click_selector("[data-testid='account-tab-security']")
    assert page.eval("return [history.length, location.pathname, document.activeElement.id];") == [
        length, "/account/security", "acct-security-heading"]
    # What a section holds is found in its own section, and stays there when another section is opened.
    homes = page.eval("""return ['account-email', 'billing-section', 'files-section', 'password-section', 'button-sign-out',
                                 'deletion-section', 'appearance-section', 'name-section']
      .map(t => document.querySelector(`[data-testid="${t}"]`).closest('.dash-panel').id);""")
    assert homes == ["acct-panel-overview", "acct-panel-subscription", "acct-panel-files", "acct-panel-security",
                     "acct-panel-security", "acct-panel-privacy", "acct-panel-personalization", "acct-panel-personalization"]
    before = len(api_calls(page, "/api/files"))
    page.type_into("#security-new-password", "kept while looking elsewhere")
    open_tab(page, "files")
    open_tab(page, "security")
    assert page.eval("return document.querySelector('#security-new-password').value;") == "kept while looking elsewhere"
    assert len(api_calls(page, "/api/files")) == before                           # Loaded once, not per section.


@pytest.mark.parametrize("address", ["/account/files", "/account/privacy"])
def test_an_address_for_a_section_this_deployment_does_not_have_shows_the_overview(page, address):
    page.site.api.reset(signed_in=True)                       # No files mark, and no deletion request offered.
    page.open(address)
    page.wait_for("location.pathname === '/account' && "
                  "document.querySelector('[data-testid=\"account-panel-overview\"]')?.hidden === false")
    assert page.eval("return !!document.querySelector('[data-testid=\"account-tab-files\"], [data-testid=\"account-tab-privacy\"]');") is False


def test_the_overview_summarises_the_account_and_leads_to_each_section(page):
    open_files(page, tier="paid", billing={
        "subscription_status": "active", "cancel_at_period_end": False,
        "current_period_end": "2026-12-01T17:00:00+00:00", "portal_available": True})
    open_tab(page, "overview")
    cards = page.eval("""return [...document.querySelectorAll('.dash-card')].map(c => c.innerText.replace(/\\s+/g, ' ').trim());""")
    # Without the server's figures nothing is claimed: no daily figure, no storage total (never the sum of the list).
    assert cards[0] == "Today’s responses Details of your daily responses aren’t available here yet."
    assert cards[1].startswith("Plan & billing Kalillac Premium Active Renews December 1, 2026 Manage plan & billing")
    assert cards[2].startswith("My Files 2 files Download or delete them in My Files.")
    assert "183 KB" not in cards[2]
    assert cards[3].startswith("Personalization No display name yet System appearance in this browser.")
    assert cards[4].startswith("Security Your sign-in")
    for testid, name in (("summary-open-files", "files"), ("summary-open-security", "security"),
                         ("summary-open-subscription", "subscription"), ("summary-open-personalization", "personalization")):
        open_tab(page, "overview")
        page.click_selector(f"[data-testid='{testid}']")
        page.wait_for(f"document.querySelector('[data-testid=\"account-panel-{name}\"]').hidden === false")
        state = dashboard_state(page)
        assert state["focus"] == SECTION_HEADINGS[name] and state["path"] == SECTION_PATHS[name], (testid, state)
    assert_only_current_functionality_after = page.text("body").lower()
    assert "permanently delete" not in assert_only_current_functionality_after          # No dialog text on screen.


def test_no_files_a_failed_load_and_an_ended_session(page):
    open_files(page, files=[])
    assert page.text("[data-testid='files-empty']") == (
        "No files yet\nFiles you attach to a message and documents Kalillac creates for you appear here.")
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=FILES)
    page.site.api.override("GET", "/api/files", 503, {"error": "service_unavailable"})
    page.open("/account")
    page.wait_for("document.querySelector('[data-testid=\"files-section\"] [data-testid=\"files-error\"]')")
    page.click_selector("[data-testid='files-section'] .dash-problem .dash-retry")
    page.wait_for("document.querySelector('[data-testid=\"files-list\"]')")
    open_files(page)
    page.site.api.sessions.clear()                             # Signed out elsewhere.
    page.click_selector("[data-testid='button-delete-file']")
    page.wait_for(DIALOG_OPEN)
    page.click_selector("[data-testid='button-confirm-delete-file']")
    page.wait_for("location.pathname === '/account/sign-in'")
    assert len(page.site.api.files) == 2


@pytest.mark.parametrize("size", [NARROW, PHONE])
def test_the_files_list_fits_a_phone(page, size):
    page.resize(size, True)
    open_files(page, files=[{**FILES[0], "filename": "a-very-long-file-name-without-spaces-" * 3 + ".pptx"},
                            FILES[1]])
    assert page.eval("return document.documentElement.scrollWidth <= window.innerWidth;")
    assert page.eval("""return [...document.querySelectorAll('[data-testid="file-row"] button, [data-testid="file-row"] a')]
        .every(e => { const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= window.innerWidth; });""")


# --- a signed-in customer's way around (customer-session.ts) -----------------------------------------------

SPACE_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "33333333-3333-4333-8333-333333333333"
CUSTOMER_NAV = ["Chat", "My Spaces", "Account", "Billing", "Sign out"]
OVERVIEW_READY = "document.querySelector('[data-testid=\"account-email\"]')"


def header_items(page, selector=".site-nav"):
    return page.eval(f"""return [...document.querySelectorAll('{selector} a, {selector} button:not(.mobile-nav-toggle)')]
      .map(e => [e.textContent.trim(), e.getAttribute('href')]);""")


@pytest.mark.parametrize("size,mobile", [(DESKTOP, False), (PHONE, True)])
def test_a_signed_in_customer_gets_the_customer_header_instead_of_sign_in(page, size, mobile):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True)
    page.resize(size, mobile)
    page.open("/account", ready=OVERVIEW_READY)
    page.wait_for("document.querySelector('.site-header[data-customer=\"signed-in\"]')")
    assert [t for t in ENTRY_IDS if page.eval(f"return !!document.querySelector('[data-testid=\"{t}\"]');")] == []
    # Billing is a section of the account page itself: the header does not repeat it.
    expected = [["Chat", "/app/"], ["My Spaces", "/app/?spaces=open"], ["Account", "/account"], ["Sign out", None]]
    if mobile:
        page.click_selector("[data-testid='button-mobile-menu']")
        page.wait_for("document.querySelector('#mobile-site-menu')")
        # Measured after the menu's opening animation (it starts slightly scaled down).
        page.eval("await Promise.all(document.querySelector('#mobile-site-menu').getAnimations().map(a => a.finished));")
        assert header_items(page, "#mobile-site-menu") == expected
        heights = page.eval("return [...document.querySelectorAll('#mobile-site-menu a, #mobile-site-menu button')]"
                            ".map(e => e.getBoundingClientRect().height);")
        assert all(h >= 44 for h in heights), heights
    else:
        assert header_items(page) == expected
        assert all(shown(page, t) for t in ("link-chat-nav", "link-spaces-nav", "link-account-nav",
                                             "button-sign-out-nav"))
    assert no_overflow(page)
    # Learned from the session request the account page already makes: nothing more was asked for it.
    assert len(api_calls(page, "/api/account/me")) == 1


def test_the_header_sign_out_ends_the_session_and_offers_sign_in_again(page):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True)
    page.open("/account", ready=OVERVIEW_READY)
    page.wait_for("document.querySelector('[data-testid=\"button-sign-out-nav\"]')")
    page.click_selector("[data-testid='button-sign-out-nav']")
    # The sign-in page checks the session before it shows its form and the notice: wait for the notice itself.
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"link-sign-in-nav\"]')"
                  " && document.querySelector('[data-testid=\"account-notice\"]')")
    assert len(api_calls(page, "/api/account/logout")) == 1
    assert page.text("[data-testid='account-notice']").startswith("You’re signed out")
    assert page.eval("return !!document.querySelector('[data-testid=\"link-chat-nav\"]');") is False


def test_opened_from_a_space_the_account_offers_the_way_straight_back(page):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True)
    page.open(f"/account?space={SPACE_ID}&conversation={CONVERSATION_ID}", ready=OVERVIEW_READY)
    page.wait_for("document.querySelector('[data-testid=\"link-return-to-space\"]')")
    back = f"/app/?space={SPACE_ID}&conversation={CONVERSATION_ID}"
    assert page.eval("return document.querySelector('[data-testid=\"link-return-to-space\"]').getAttribute('href');") == back
    assert page.text("[data-testid='link-return-to-space']").endswith("Back to your Space and conversation")
    assert page.eval("return document.querySelector('[data-testid=\"link-chat-nav\"]').getAttribute('href');") == back
    page.wait_for("location.search === ''")            # The address is cleaned, as for every overview query.


@pytest.mark.parametrize("query", ["space=../../api/chat", f"space={SPACE_ID}&conversation=javascript:x",
                                   "space=AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", "conversation=" + CONVERSATION_ID])
def test_only_a_pair_of_ids_becomes_a_way_back(page, query):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True)
    page.open(f"/account?{query}", ready=OVERVIEW_READY)
    page.wait_for("document.querySelector('[data-testid=\"link-chat-nav\"]')")
    assert page.eval("return !!document.querySelector('[data-testid=\"link-return-to-space\"]');") is False
    assert page.eval("return document.querySelector('[data-testid=\"link-chat-nav\"]').getAttribute('href');") == "/app/"


def test_billing_opens_the_account_at_billing(page):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True, billing=dict(FREE_BILLING))
    page.resize((1280, 600), False)
    page.open("/account?show=billing", ready="document.querySelector('[data-testid=\"billing-section\"]')")
    # The account opens on Plan & billing, at its own address, with the billing actions on screen.
    page.wait_for("location.pathname === '/account/billing'")
    state = dashboard_state(page)
    assert [tab[0] for tab in state["tabs"] if tab[1] == "page"] == ["subscription"]
    assert shown(page, "billing-section") and shown(page, "billing-section")[1] < 600
    assert page.eval("return location.pathname + location.search;") == "/account/billing"
    assert page.eval("return !!document.querySelector('[data-testid=\"link-billing-nav\"]');") is False


def test_a_customer_known_to_be_signed_in_is_never_shown_registration(page):
    page.site.accounts_mark = True
    page.site.api.reset(signed_in=True)
    page.open("/account", ready=OVERVIEW_READY)
    page.wait_for("document.querySelector('[data-testid=\"link-chat-nav\"]')")
    page.eval("history.pushState(null, '', '/account/create'); dispatchEvent(new PopStateEvent('popstate'));")
    page.wait_for("location.pathname === '/account' && " + OVERVIEW_READY)
    assert page.eval("return document.querySelectorAll('main form #email').length;") == 0


# --- the footer's verified YouTube and X profiles (social-links.tsx) ----------------------------------------------------

def test_the_footer_shows_only_verified_profile_addresses(page):
    page.open("/", ready=HERO)
    assert page.eval("return document.querySelector('.footer-social');") is None        # None supplied: none shown.
    page.site.profile_marks = (b' data-kalillac-youtube="https://www.youtube.com/@verified-example"'
                               b' data-kalillac-x="https://x.com/verified_example"')
    page.open("/", ready=HERO)
    links = page.eval("""return [...document.querySelectorAll('.footer-social a')].map(a => ({href: a.getAttribute('href'),
      label: a.getAttribute('aria-label'), target: a.target, rel: a.rel, svg: !!a.querySelector('svg[aria-hidden=true]'),
      size: [a.getBoundingClientRect().width, a.getBoundingClientRect().height]}));""")
    assert [(l["href"], l["label"]) for l in links] == [
        ("https://www.youtube.com/@verified-example", "YouTube channel"),
        ("https://x.com/verified_example", "X profile")]
    assert all(l["target"] == "_blank" and l["rel"] == "noopener noreferrer" and l["svg"] for l in links)
    assert all(w >= 44 and h >= 44 for l in links for w, h in [l["size"]])


@pytest.mark.parametrize("marks", [
    b' data-kalillac-youtube="http://www.youtube.com/@x" data-kalillac-x="http://x.com/x"',
    b' data-kalillac-youtube="https://youtube.com.example.net/@x" data-kalillac-x="https://example.com/x"',
    b' data-kalillac-youtube="https://www.youtube.com/" data-kalillac-x="https://x.com"',
    b' data-kalillac-youtube="javascript:alert(1)" data-kalillac-x="https://user:pw@x.com/x"',
])
def test_the_footer_refuses_any_other_profile_address(page, marks):
    page.site.profile_marks = marks
    page.open("/", ready=HERO)
    assert page.eval("return document.querySelector('.footer-social');") is None


# --- Kalillac Premium, for a Free account (PremiumDiscovery) -----------------------------------------------

MODES_WITH_PREMIUM = {"modes": ["quick", "balanced"], "default": "balanced", "premium": ["deep"]}


def test_a_free_account_sees_what_premium_adds_only_as_this_deployment_offers_it(page):
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier="free", verification=True, billing=dict(FREE_BILLING), files=[])
    page.site.api.override("GET", "/api/chat/reasoning-modes", 200, MODES_WITH_PREMIUM)
    page.open("/account", ready="document.querySelector('[data-testid=\"premium-discovery\"]')")
    section = page.text("[data-testid='premium-discovery']")
    assert section.startswith("What Kalillac Premium adds")
    assert page.eval("return [...document.querySelectorAll('[data-testid=\"premium-discovery\"] li')]"
                     ".map(li => li.dataset.testid);") == ["premium-deep", "premium-files"]
    # Calm: no amount, no urgency, no second purchase button; the upgrade stays in Plan and billing below.
    lower = section.lower()
    for word in ("$", "€", "£", "price", "now", "today", "limited", "don’t miss", "unlimited", "best", "better",
                 "guarantee"):
        assert word not in lower, word
    # Each capability is described by what it is for.
    deep, files = (page.text(f"[data-testid='premium-{key}']") for key in ("deep", "files"))
    assert deep.startswith("Deep reasoning") and all(
        phrase in deep for phrase in ("complex programming", "mathematical reasoning", "multi-step analysis"))
    assert files.startswith("Files") and "supported documents" in files and "download" in files
    # One quiet way on: not a purchase, a link to the Premium page.
    controls = page.eval("return [...document.querySelectorAll('[data-testid=\"premium-discovery\"] button, "
                         "[data-testid=\"premium-discovery\"] a')].map(e => [e.tagName, e.getAttribute('href'), "
                         "e.innerText.trim(), e.className]);")
    assert controls == [["A", "/account/premium", "Explore Kalillac Premium",
                         "acct-button acct-button-secondary acct-button-compact"]]
    order = page.eval("return [...document.querySelectorAll('main section')].map(s => s.dataset.testid || '');")
    assert order.index("premium-discovery") < order.index("billing-section")
    # Plan & billing compares the plans on the Premium page and starts the upgrade there.
    open_tab(page, "subscription")
    assert page.text("[data-testid='button-upgrade']") == "Upgrade to Kalillac Premium"
    # Where the cost is found is said plainly, and no amount is invented anywhere on the page.
    assert page.text("[data-testid='billing-upgrade-note']") == (
        "Upgrading opens Stripe’s secure checkout, where you can review what Kalillac Premium costs before you "
        "pay. Paid access is added after Stripe confirms the payment, which can take a few minutes.")
    assert not re.search(r"[$€£]\s?\d|\d\s?(usd|eur|gbp)|per month|/month|/mo\b", page.text("main").lower())


@pytest.mark.parametrize("modes,files,expected", [
    ({"modes": ["quick", "balanced", "deep"], "default": "balanced", "premium": []}, None, None),
    (None, None, None),
    (MODES_WITH_PREMIUM, None, ["premium-deep"]),
])
def test_premium_discovery_lists_only_what_the_server_confirms(page, modes, files, expected):
    page.site.api.reset(signed_in=True, tier="free", verification=True, billing=dict(FREE_BILLING), files=files)
    if modes is not None:
        page.site.api.override("GET", "/api/chat/reasoning-modes", 200, modes)
    page.open("/account", ready="document.querySelector('[data-testid=\"billing-section\"]')")
    deadline = time.monotonic() + 10
    while not api_calls(page, "/api/chat/reasoning-modes") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert api_calls(page, "/api/chat/reasoning-modes")        # Asked once the Free plan is known,
    time.sleep(0.4)                                             # and its answer has been drawn.
    found = page.eval("return [...document.querySelectorAll('[data-testid=\"premium-discovery\"] li')]"
                      ".map(li => li.dataset.testid);")
    assert (found or None) == expected


def test_a_premium_account_sees_its_plan_and_no_discovery(page):
    page.site.api.reset(signed_in=True, tier="paid", verification=True, billing=dict(PAID_ACTIVE))
    page.site.api.override("GET", "/api/chat/reasoning-modes", 200, MODES_WITH_PREMIUM)
    page.open("/account", ready="document.querySelector('[data-testid=\"billing-section\"]')")
    assert page.text("[data-testid='account-plan']") == "Kalillac Premium"
    assert page.eval("return !!document.querySelector('[data-testid=\"account-plan\"] svg[aria-hidden=true]');") is True
    assert page.eval("return !!document.querySelector('[data-testid=\"premium-discovery\"]');") is False
    assert api_calls(page, "/api/chat/reasoning-modes") == []




# --- the Kalillac Premium page (/account/premium) ---------------------------------------------------------------------

PLAN_FACTS = {
    "daily_responses": {"anonymous": 10, "free": 20, "premium": 200},
    "reasoning": {"modes": ["quick", "balanced", "deep"], "premium_only": ["deep"]},
    "files": {"tier": "paid", "in_spaces": False, "create_formats": ["pdf", "docx", "xlsx", "pptx", "csv", "md"],
              "upload_types": ["pdf", "docx", "xlsx", "pptx", "txt", "md", "csv", "json", "png", "jpg", "jpeg",
                               "webp", "gif"],
              "upload_max_mb": 10, "storage_mb": 250, "max_stored_files": 300, "kept_days": 30},
}
PREMIUM_READY = "document.querySelector('[data-testid=\"premium-table\"]') && document.querySelector('[data-testid=\"premium-status\"]')"


def premium_rows(page):
    return page.eval("return [...document.querySelectorAll('[data-testid=\"premium-table\"] tbody tr')]"
                     ".map(r => [...r.children].map(c => c.innerText.trim()));")


def test_explore_premium_opens_the_premium_page_with_the_deployments_own_facts(page):
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier="free", verification=True, billing=dict(FREE_BILLING), files=[])
    page.site.api.override("GET", "/api/chat/reasoning-modes", 200, MODES_WITH_PREMIUM)
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open("/account", ready="document.querySelector('[data-testid=\"premium-discovery\"]')")
    page.click_selector("[data-testid='button-explore-premium']")
    page.wait_for("location.pathname === '/account/premium' && " + PREMIUM_READY)
    assert page.eval("return document.title;") == "Kalillac Premium — Kalillac AI"
    assert page.text("[data-testid='premium-status']").startswith("You’re on the Free plan.")
    assert page.eval("return document.querySelector('[data-testid=\"link-premium-upgrade\"]').getAttribute('href');") \
        == "/account/billing"
    features =page.eval("return [...document.querySelectorAll('[data-testid=\"premium-features\"] li')]"
                         ".map(li => li.dataset.testid);")
    assert features == ["premium-feature-deep", "premium-feature-create", "premium-feature-files"]
    assert "PDF, Word, Excel, PowerPoint, CSV and Markdown" in page.text("[data-testid='premium-feature-create']")
    assert "up to 10 MB each" in page.text("[data-testid='premium-feature-files']")
    assert premium_rows(page) == [
        ["Responses per day", "20", "200"],
        ["Reasoning modes", "Quick and Balanced", "Quick, Balanced and Deep"],
        ["Create downloadable files", "Not included", "PDF, Word, Excel, PowerPoint, CSV and Markdown"],
        ["Upload files", "Not included", "PDF, Word, Excel, PowerPoint, text, Markdown, CSV, JSON and images, up to 10 MB each"],
        ["File storage", "Not included", "250 MB; each file available for 30 days"],
    ]
    text = page.text("main")
    assert "Without an account: 10 responses a day" in text and "aren’t available inside Spaces yet" in text
    # No amount anywhere: the price is on Stripe's checkout, as the page says.
    assert not re.search(r"[$€£]\s?\d|\d\s?(usd|eur|gbp)|per month|/month|/mo\b", text.lower())
    assert "shows the price before you pay" in text


def test_the_premium_page_leads_a_visitor_without_an_account_to_create_one_or_sign_in(page):
    page.site.api.reset()
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open("/account/premium", ready=PREMIUM_READY)
    assert page.text("[data-testid='premium-status']").startswith("Premium is part of a Kalillac account.")
    links = page.eval("return [...document.querySelectorAll('[data-testid=\"premium-status\"] a')]"
                      ".map(a => [a.innerText.trim(), a.getAttribute('href')]);")
    assert links == [["Create an account", "/account/create"], ["Sign in", "/account/sign-in?next=%2Faccount%2Fpremium"]]


def test_a_premium_account_sees_it_has_premium_and_the_way_back_to_the_chat(page):
    page.site.api.reset(signed_in=True, tier="paid", verification=True, billing=dict(PAID_ACTIVE))
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open("/account/premium", ready=PREMIUM_READY)
    assert page.text("[data-testid='premium-status']").startswith("You have Kalillac Premium.")
    assert page.eval("return document.querySelector('[data-testid=\"link-premium-open-chat\"]').getAttribute('href');") == "/app/"


@pytest.mark.parametrize("facts", [None, {"daily_responses": {"free": "20", "premium": -1}, "reasoning": {"modes": ["deep", "turbo"],
                                                                                                      "premium_only": []},
                                          "files": {"tier": "paid"}}])
def test_the_premium_page_states_nothing_the_server_did_not_give(page, facts):
    page.site.api.reset()
    if facts is not None:
        page.site.api.override("GET", "/api/plan", 200, facts)
    page.open("/account/premium", ready="document.querySelector('[data-testid=\"premium-page\"]') && "
                                        "!document.querySelector('.acct-quiet')")
    page.wait_for("document.querySelector('[data-testid=\"premium-status\"]')")
    time.sleep(0.3)
    assert page.eval("return !!document.querySelector('[data-testid=\"premium-table\"]');") is False
    assert page.eval("return document.querySelectorAll('[data-testid=\"premium-features\"] li').length;") == 0
    if facts is None:
        assert page.text("[data-testid='premium-facts-error']").startswith("What Premium includes couldn’t be loaded")


# --- Phase 4C.1 corrections: what the Premium hero may say ----------------------------------------------------------

FILES_FACTS = PLAN_FACTS["files"]
DAILY_FACTS = PLAN_FACTS["daily_responses"]
LEDE_BOTH = "More reasoning effort for hard problems, and real files: documents Kalillac creates for you, and files you bring to it."
LEDE_FILES = "Real files in the chat: documents Kalillac creates for you, and files you bring to it."
LEDE_REASONING = "More reasoning effort for hard problems: complex programming, mathematical reasoning and multi-step analysis."
LEDE_COMPARISON = "Kalillac’s paid membership. The comparison below shows how it differs from the Free plan."
LEDE_NEUTRAL = "Kalillac’s paid membership."
DEEP_CARD, FILE_CARDS = ["Deep reasoning"], ["Create documents", "Work with your files"]
FILE_ROWS = ["Create downloadable files", "Upload files", "File storage"]

# name -> (what GET /api/plan answers, the hero's sentence, its basis, the card's list, the feature cards, the table's
# rows, whether the page says the facts could not be loaded). The server's answer is the only source of every claim.
PREMIUM_CAPABILITIES = {
    "files-and-premium-only-reasoning": (
        (200, PLAN_FACTS), LEDE_BOTH, "reasoning-and-files", DEEP_CARD + FILE_CARDS, ["deep", "create", "files"],
        ["Responses per day", "Reasoning modes"] + FILE_ROWS, False),
    "files-with-every-reasoning-mode-free": (
        (200, {"daily_responses": DAILY_FACTS, "reasoning": {"modes": ["quick", "balanced", "deep"], "premium_only": []},
               "files": FILES_FACTS}),
        LEDE_FILES, "files", FILE_CARDS, ["create", "files"], ["Responses per day"] + FILE_ROWS, False),
    "files-with-no-reasoning-facts": (
        (200, {"daily_responses": DAILY_FACTS, "files": FILES_FACTS}),
        LEDE_FILES, "files", FILE_CARDS, ["create", "files"], ["Responses per day"] + FILE_ROWS, False),
    "premium-only-reasoning-without-files": (
        (200, {"daily_responses": DAILY_FACTS, "reasoning": PLAN_FACTS["reasoning"]}),
        LEDE_REASONING, "reasoning", DEEP_CARD, ["deep"], ["Responses per day", "Reasoning modes"], False),
    "premium-only-reasoning-with-files-for-every-plan": (
        (200, {"daily_responses": DAILY_FACTS, "reasoning": PLAN_FACTS["reasoning"], "files": {**FILES_FACTS, "tier": "any"}}),
        LEDE_REASONING, "reasoning", DEEP_CARD, ["deep"], ["Responses per day", "Reasoning modes"], False),
    "premium-only-reasoning-with-malformed-files": (
        (200, {"daily_responses": DAILY_FACTS, "reasoning": PLAN_FACTS["reasoning"], "files": {"tier": "paid", "storage_mb": "lots"}}),
        LEDE_REASONING, "reasoning", DEEP_CARD, ["deep"], ["Responses per day", "Reasoning modes"], False),
    "neither-only-daily-allowances": (
        (200, {"daily_responses": DAILY_FACTS}), LEDE_COMPARISON, "comparison", [], [], ["Responses per day"], False),
    "deep-reserved-but-not-offered": (
        (200, {"daily_responses": DAILY_FACTS, "reasoning": {"modes": ["quick", "balanced"], "premium_only": ["deep"]}}),
        LEDE_COMPARISON, "comparison", [], [], ["Responses per day", "Reasoning modes"], False),
    "neither-an-empty-answer": ((200, {}), LEDE_NEUTRAL, "neutral", [], [], [], False),
    "malformed-values": (
        (200, {"daily_responses": {"free": "20", "premium": -1}, "reasoning": {"modes": ["deep", "turbo"], "premium_only": "deep"},
               "files": {"tier": "paid"}}),
        LEDE_NEUTRAL, "neutral", [], [], [], False),
    "malformed-not-an-object": ((200, ["deep", "files"]), LEDE_NEUTRAL, "neutral", [], [], [], True),
    "malformed-not-json": ((200, Raw("text/html", b"<html>deep reasoning and files</html>")), LEDE_NEUTRAL, "neutral", [], [], [], True),
    "failed-server-error": ((500, {"error": "internal_error"}), LEDE_NEUTRAL, "neutral", [], [], [], True),
    "unavailable-not-found": ((404, {"detail": "Not Found"}), LEDE_NEUTRAL, "neutral", [], [], [], True),
}


def premium_claims(page):
    """Everything on the Premium page that describes the membership, read together."""
    return page.eval("""const q = s => document.querySelector(s), all = s => [...document.querySelectorAll(s)];
      const lede = q('[data-testid="premium-lede"]');
      return { lede: lede.innerText.trim(), basis: lede.dataset.basis,
        card: all('[data-testid="premium-card"] .premium-card-list li').map(li => li.innerText.trim()),
        cardName: q('[data-testid="premium-card"] .premium-card-name').innerText.trim(),
        price: q('[data-testid="premium-price"]').innerText.replace(/\\s+/g, ' ').trim(),
        features: all('[data-testid="premium-features"] li').map(li => li.dataset.testid.replace('premium-feature-', '')),
        rows: all('[data-testid="premium-table"] tbody tr').map(r => r.children[0].innerText.trim()),
        samples: !!q('[data-testid="premium-samples"]'), error: !!q('[data-testid="premium-facts-error"]'),
        loading: /Loading what Premium includes/.test(q('main').innerText),
        description: q('meta[name="description"]').content, hero: q('.premium-hero').innerText.replace(/\\s+/g, ' ').trim() };""")


def assert_only_established_claims(claims, lede, basis, card, features, rows):
    assert (claims["lede"], claims["basis"]) == (lede, basis), claims
    assert (claims["card"], claims["features"], claims["rows"]) == (card, features, rows), claims
    assert claims["cardName"] == "Kalillac Premium"
    # The hero (sentence and card) names a capability only where its feature card stands below it.
    hero = claims["hero"].lower()
    if "deep" not in features:
        assert "reasoning" not in hero and "deep" not in hero, claims["hero"]
    if "create" not in features:
        assert "file" not in hero and "document" not in hero, claims["hero"]
    # The page's description names no capability at all, and nothing states a price or a limit of its own.
    assert claims["description"] == "What Kalillac Premium, the paid membership, includes and how it compares with the Free plan."
    assert not re.search(r"[$€£]\s?\d|\d\s?(usd|eur|gbp)|per month|/month|/mo\b|unlimited", claims["hero"].lower())
    assert claims["price"].startswith("About the price Upgrading opens Stripe’s secure checkout")


@pytest.mark.parametrize("name", sorted(PREMIUM_CAPABILITIES))
def test_the_premium_hero_says_only_what_the_plan_facts_establish(page, name):
    """Phase 4C.1 corrections. The hero used to promise reasoning effort and files whatever the server said. Its
    sentence, the membership card, the feature cards and the comparison are read together for each answer the plan
    endpoint can give: both capabilities, either one, neither, and an answer that is malformed, failed or missing."""
    (status, body), lede, basis, card, features, rows, failed = PREMIUM_CAPABILITIES[name]
    page.site.files_mark = True
    page.site.api.reset()
    page.site.api.override("GET", "/api/plan", status, body)
    page.open("/account/premium", ready="document.querySelector('[data-testid=\"premium-status\"]')")
    page.wait_for("!/Loading what Premium includes/.test(document.querySelector('main').innerText)")
    time.sleep(0.2)
    claims = premium_claims(page)
    assert_only_established_claims(claims, lede, basis, card, features, rows)
    assert claims["error"] is failed and claims["loading"] is False
    # The sample documents are offered only with the files capability.
    assert claims["samples"] is ("create" in features)
    assert len(api_calls(page, "/api/plan")) == 1


def test_the_premium_hero_claims_nothing_while_the_plan_facts_are_pending(page):
    page.site.files_mark = True
    page.site.api.reset()
    gate = page.site.api.hold("GET", "/api/plan", (200, PLAN_FACTS, {}))
    page.open("/account/premium", ready="document.querySelector('[data-testid=\"premium-status\"]')")
    assert gate.arrived.wait(10)
    time.sleep(0.3)
    pending = premium_claims(page)
    assert_only_established_claims(pending, LEDE_NEUTRAL, "neutral", [], [], [])
    assert pending["loading"] is True and pending["error"] is False and pending["samples"] is False
    gate.release()
    page.wait_for("document.querySelector('[data-testid=\"premium-table\"]')")
    assert_only_established_claims(premium_claims(page), LEDE_BOTH, "reasoning-and-files", DEEP_CARD + FILE_CARDS,
                                   ["deep", "create", "files"], ["Responses per day", "Reasoning modes"] + FILE_ROWS)


@pytest.mark.parametrize("tier", ["free", "paid"])
def test_the_premium_hero_is_the_same_for_free_and_premium_accounts(page, tier):
    """The sentence follows the plan facts, not the viewer: an account sees its own status under the same claims."""
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, tier=tier, verification=True,
                        billing=dict(PAID_ACTIVE if tier == "paid" else FREE_BILLING))
    page.site.api.override("GET", "/api/plan", 200, {"daily_responses": DAILY_FACTS, "reasoning": PLAN_FACTS["reasoning"]})
    page.open("/account/premium", ready="document.querySelector('[data-testid=\"premium-table\"]') && "
                                        "document.querySelector('[data-testid=\"premium-status\"]')")
    assert_only_established_claims(premium_claims(page), LEDE_REASONING, "reasoning", DEEP_CARD, ["deep"],
                                   ["Responses per day", "Reasoning modes"])
    assert page.text("[data-testid='premium-status']").startswith(
        "You have Kalillac Premium." if tier == "paid" else "You’re on the Free plan.")


# --- Phase 4C.1 corrections: names the browser computes --------------------------------------------------------------

def accessible(page, selector):
    """The role and name the browser itself computed for an element (its accessibility tree), not its markup."""
    page.dt.call("Accessibility.enable", {}, page.session)
    root = page.dt.call("DOM.getDocument", {"depth": 0}, page.session)["root"]["nodeId"]
    node = page.dt.call("DOM.querySelector", {"nodeId": root, "selector": selector}, page.session)["nodeId"]
    assert node, selector
    found = page.dt.call("Accessibility.getPartialAXTree", {"nodeId": node, "fetchRelatives": False}, page.session)["nodes"][0]
    return {"role": (found.get("role") or {}).get("value"), "name": (found.get("name") or {}).get("value", ""),
            "ignored": found.get("ignored", False)}


def links_and_buttons(page):
    page.dt.call("Accessibility.enable", {}, page.session)
    nodes = page.dt.call("Accessibility.getFullAXTree", {}, page.session)["nodes"]
    return [(node["role"]["value"], (node.get("name") or {}).get("value", "").strip()) for node in nodes
            if not node.get("ignored") and (node.get("role") or {}).get("value") in ("link", "button")]


FOOTER_LOGOS = """return [...document.querySelectorAll('[data-testid="link-footer-home"] img')].map(i =>
    [i.className.includes('on-dark') ? 'reversed' : 'standard', i.getAttribute('alt'), i.getAttribute('aria-hidden'),
     getComputedStyle(i).display !== 'none']);"""


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_the_footer_home_link_names_itself_in_both_appearances(page, appearance):
    """Phase 4C.1 corrections. In Dark the footer's labelled logo is hidden and the one shown was decorative, so the
    link had no name. The link now names itself, and the name asserted here is the one the browser computed: the
    alt text of a hidden image contributes nothing to it. Every other link and button on these pages is checked too."""
    page.site.accounts_mark = True
    page.site.files_mark = True
    page.site.api.reset()
    device_scheme(page, appearance)
    try:
        for path, ready in (("/privacy", "document.querySelector('.doc-title')"), ("/terms", "document.querySelector('.doc-title')"),
                            ("/account/sign-in", "document.querySelector('main form')"),
                            ("/account/create", "document.querySelector('main form')"), ("/account/premium", None)):
            if ready is None:
                page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
                ready = PREMIUM_READY
            page.open(path, ready=ready + " && document.querySelector('[data-testid=\"link-footer-home\"]')")
            assert page.eval("return document.documentElement.getAttribute('data-theme');") == appearance
            assert accessible(page, "[data-testid='link-footer-home']") == {"role": "link", "name": "Kalillac AI home", "ignored": False}, path
            # Exactly one logo is shown, the one for this appearance; neither carries the name.
            logos = page.eval(FOOTER_LOGOS)
            assert logos == [["standard", "", None, appearance == "light"], ["reversed", "", None, appearance == "dark"]], (path, logos)
            assert accessible(page, "[data-testid='link-home-brand']")["name"] == "Kalillac AI home"
            controls = links_and_buttons(page)
            assert len(controls) >= 10 and [c for c in controls if not c[1]] == [], (path, controls)
        # The homepage keeps its fixed appearance and the same name.
        page.open("/", ready="document.querySelector('[data-testid=\"link-footer-home\"]')")
        assert accessible(page, "[data-testid='link-footer-home']")["name"] == "Kalillac AI home"
        assert [c for c in links_and_buttons(page) if not c[1]] == []
    finally:
        device_scheme(page, "light")


# --- Phase 4C.1 corrections: the document preview is pressed, not selected --------------------------------------------

PREVIEW_STATE = """const d = document.querySelector('[data-testid="sample-dialog"]'), s = getSelection();
  const open = !!(d && d.open);
  const m = open ? /Page (\\d+) of (\\d+)/.exec(d.querySelector('[data-testid="sample-dialog-page"]').textContent) : null;
  const img = open ? d.querySelector('[data-testid="sample-dialog-image"]') : null;
  const alt = img ? /\\(page (\\d+) of (\\d+)/.exec(img.alt) : null;
  const thumbs = open ? [...d.querySelectorAll('.m-dialog-thumb')] : [];
  const a = document.activeElement;
  return { open, page: m ? +m[1] : null, count: m ? +m[2] : null, imagePage: alt ? +alt[1] : null,
    thumb: thumbs.findIndex(t => t.getAttribute('aria-current')) + 1,
    prevDisabled: open ? d.querySelector('.m-dialog-prev').disabled : null, nextDisabled: open ? d.querySelector('.m-dialog-next').disabled : null,
    selected: s.type === 'Range' || !s.isCollapsed, text: s.toString().trim(),
    drags: (window.__drags || []).slice(), active: a ? (a.dataset.testid || a.getAttribute('aria-label') || a.tagName) : null,
    inDialog: !!(d && a && d.contains(a)), ring: !!a && a.matches(':focus-visible') && getComputedStyle(a).outlineStyle !== 'none'
      && parseFloat(getComputedStyle(a).outlineWidth) >= 2 };"""


def preview(page):
    return page.eval(PREVIEW_STATE)


def at(page, selector, index=0, text=False):
    """The middle of an element once it is in view (with text=True, a point inside the first line of its text)."""
    page.eval(f"document.querySelectorAll({json.dumps(selector)})[{index}].scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }});")
    time.sleep(0.25)
    return page.eval(f"""const e = document.querySelectorAll({json.dumps(selector)})[{index}];
      if ({'true' if text else 'false'}) {{ const r = document.createRange(); r.selectNodeContents(e); const line = r.getClientRects()[0];
        return [line.left + Math.min(24, line.width / 2), line.top + line.height / 2]; }}
      const b = e.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2];""")


def mouse(page, kind, x, y, count=0, buttons=0):
    page.dt.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left" if kind != "mouseMoved" else "none",
                                              "buttons": buttons, "clickCount": count}, page.session)


def presses(page, point, count=1, gap=0.03):
    """`count` real presses at one point in quick succession: a single, a double or a triple click as a mouse sends it."""
    x, y = point
    mouse(page, "mouseMoved", x, y)
    for n in range(1, count + 1):
        mouse(page, "mousePressed", x, y, n, 1)
        mouse(page, "mouseReleased", x, y, n, 0)
        time.sleep(gap)
    time.sleep(0.2)


def open_preview(page, path, appearance, sample):
    page.site.accounts_mark = True
    page.site.files_mark = True
    page.site.api.reset()
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    device_scheme(page, appearance)
    page.open(path, ready="document.querySelector('[data-testid=\"sample-gallery\"]')")
    if path != "/":
        assert page.eval("return document.documentElement.getAttribute('data-theme');") == appearance
    page.eval("window.__drags = []; addEventListener('dragstart', e => window.__drags.push(e.target.tagName)); getSelection().removeAllRanges();")
    presses(page, at(page, f"[data-testid='sample-preview-{sample}']"))
    page.wait_for("document.querySelector('[data-testid=\"sample-dialog\"]').open && document.querySelector('[data-testid=\"sample-dialog-image\"]')")
    time.sleep(0.3)


@pytest.mark.parametrize("path,appearance", [("/", "light"), ("/account/premium", "light"), ("/account/premium", "dark")])
@pytest.mark.parametrize("sample", ["word", "excel", "powerpoint", "pdf"])
def test_the_document_preview_is_pressed_not_selected(page, path, appearance, sample):
    """Phase 4C.1 corrections (reported by the owner in Microsoft Edge). A second or third press on the preview's
    arrows, on an arrow that has just become disabled, on a thumbnail or on the page image is the browser's gesture
    for selecting a word or a block: it highlighted the image, the thumbnails and the text around them. Real presses
    here, single, double, triple and rapid, on the homepage and on the Premium page; afterwards the browser must hold
    no selection, the page shown must be consistent, and the keyboard, focus, Escape and the download still work."""
    try:
        open_preview(page, path, appearance, sample)
        state = preview(page)
        count = state["count"]
        assert (state["page"], state["imagePage"], state["thumb"], state["selected"]) == (1, 1, 1, False), state
        forward, back = at(page, ".m-dialog-next"), at(page, ".m-dialog-prev")

        presses(page, forward)
        state = preview(page)
        assert (state["page"], state["selected"]) == (2, False), state
        presses(page, forward, 2)
        state = preview(page)
        assert (state["page"], state["selected"], state["text"]) == (min(count, 4), False, ""), state
        presses(page, back, 3)
        state = preview(page)
        assert (state["page"], state["selected"], state["text"]) == (max(1, min(count, 4) - 3), False, ""), state
        while preview(page)["page"] > 1:
            presses(page, back)
        # Previous is now disabled: a disabled button receives nothing, so the press falls to what is behind it.
        presses(page, back, 2)
        state = preview(page)
        assert (state["page"], state["prevDisabled"], state["selected"], state["text"]) == (1, True, False, ""), state
        # Many presses, faster than the page can redraw, past the last page: one page each, then it stops.
        presses(page, forward, count + 3, gap=0.01)
        state = preview(page)
        assert (state["page"], state["imagePage"], state["thumb"], state["nextDisabled"]) == (count, count, count, True), state
        assert (state["selected"], state["text"]) == (False, ""), state
        presses(page, forward, 3)
        state = preview(page)
        assert (state["page"], state["selected"], state["text"]) == (count, False, ""), state

        presses(page, at(page, ".m-dialog-thumb", 1))
        state = preview(page)
        assert (state["page"], state["imagePage"], state["thumb"], state["selected"]) == (2, 2, 2, False), state
        presses(page, at(page, ".m-dialog-thumb", 2), 2)
        state = preview(page)
        assert (state["page"], state["imagePage"], state["thumb"], state["selected"]) == (3, 3, 3, False), state

        # The dialog's height follows the page (a spreadsheet's sheets differ), so the second press of a quick pair can
        # land on whatever moved under the pointer. Such a press, here on the download, does nothing: no selection, no
        # download, and the preview stays open on the same page.
        files = lambda: [u for u in page.requests() if "/samples/kalillac-sample" in u and "/previews/" not in u]  # noqa: E731
        assert files() == []
        thumb, download = at(page, ".m-dialog-thumb", 1), at(page, "[data-testid='sample-dialog-download']")
        mouse(page, "mouseMoved", *thumb)
        mouse(page, "mousePressed", *thumb, 1, 1)
        mouse(page, "mouseReleased", *thumb, 1, 0)
        mouse(page, "mousePressed", *download, 2, 1)
        mouse(page, "mouseReleased", *download, 2, 0)
        time.sleep(0.4)
        state = preview(page)
        assert (state["open"], state["page"], state["selected"], state["text"]) == (True, 2, False, ""), state
        assert files() == []
        # ...while one deliberate press on the download still downloads (checked below), and on the backdrop still closes.

        # The page image: a double press selects nothing, and it cannot be dragged out of the page.
        image = at(page, "[data-testid='sample-dialog-image']")
        presses(page, image, 2)
        assert preview(page)["selected"] is False
        mouse(page, "mouseMoved", image[0] - 60, image[1] - 20)
        mouse(page, "mousePressed", image[0] - 60, image[1] - 20, 1, 1)
        for move in range(1, 9):
            mouse(page, "mouseMoved", image[0] - 60 + move * 18, image[1] - 20 + move * 5, 0, 1)
            time.sleep(0.02)
        mouse(page, "mouseReleased", image[0] + 84, image[1] + 20, 1, 0)
        time.sleep(0.2)
        state = preview(page)
        assert (state["selected"], state["drags"]) == (False, []), state
        images = page.eval("""const look = i => [i.draggable, getComputedStyle(i).webkitUserDrag, getComputedStyle(i).userSelect];
          return { page: look(document.querySelector('[data-testid="sample-dialog-image"]')),
                   thumbs: [...document.querySelectorAll('.m-dialog-thumb img')].map(look),
                   covers: [...document.querySelectorAll('.m-sample-preview img')].map(look) };""")
        assert images["page"] == [False, "none", "none"], images
        assert images["thumbs"] == [[False, "none", "none"]] * count and images["covers"] == [[False, "none", "none"]] * 4, images

        # The keyboard: Left and Right turn the page; Tab stays in the dialog and every stop shows its ring.
        page.eval("document.querySelector('.m-dialog-thumb').focus();")
        shown = preview(page)["page"]
        page.key("ArrowRight", "ArrowRight", 39)
        assert preview(page)["page"] == min(count, shown + 1)
        page.key("ArrowLeft", "ArrowLeft", 37)
        assert preview(page)["page"] == max(1, min(count, shown + 1) - 1)
        stops = []
        for _ in range(count + 6):
            page.key("Tab", "Tab", 9)
            stop = preview(page)
            if stop["active"] != "BODY":             # Once per cycle focus passes through the browser's own interface.
                stops.append((stop["active"], stop["inDialog"], stop["ring"]))
        assert len(stops) >= count + 3 and all(inside and ring for _, inside, ring in stops), stops
        assert {"sample-dialog-close", "sample-dialog-download"} <= {name for name, _, _ in stops}, stops

        # The download is the published file; the dialog's own text can still be selected on purpose.
        link = page.eval("""const a = document.querySelector('[data-testid="sample-dialog-download"]');
          const reply = await fetch(a.getAttribute('href'));
          return [a.getAttribute('href'), a.hasAttribute('download'), reply.status, (await reply.arrayBuffer()).byteLength];""")
        assert link[1] is True and link[2] == 200 and link[3] == (SITE_DIST / link[0].lstrip("/")).stat().st_size, link
        page.eval("getSelection().removeAllRanges();")
        presses(page, at(page, "#m-dialog-title", text=True), 2)
        state = preview(page)
        assert state["selected"] is True and len(state["text"]) > 2, state
        page.eval("getSelection().removeAllRanges();")

        # The dialog stays inside the window, and Escape closes it and returns focus to the button that opened it.
        box = page.eval("""const d = document.querySelector('[data-testid="sample-dialog"]').getBoundingClientRect();
          const i = document.querySelector('[data-testid="sample-dialog-image"]').getBoundingClientRect();
          return [d.left >= 0 && d.top >= 0 && d.right <= innerWidth && d.bottom <= innerHeight,
                  i.left >= d.left && i.right <= d.right && i.top >= d.top && i.bottom <= d.bottom,
                  document.documentElement.scrollWidth <= innerWidth];""")
        assert box == [True, True, True], box
        page.eval("document.querySelector('.m-dialog-thumb').focus();")
        page.key("Escape", "Escape", 27)
        page.wait_for("!document.querySelector('[data-testid=\"sample-dialog\"]').open")
        assert preview(page)["active"] == f"sample-preview-{sample}"
        # Outside the preview nothing changed: a triple press still selects a paragraph of the page.
        presses(page, at(page, ".m-sample-body p", text=True), 3)
        state = preview(page)
        assert state["selected"] is True and len(state["text"]) > 20, state
    finally:
        page.eval("getSelection().removeAllRanges();")
        device_scheme(page, "light")


@pytest.mark.parametrize("path", ["/", "/account/premium"])
def test_the_document_preview_on_a_phone_turns_pages_without_selecting(page, path):
    """On a phone the arrows are not shown: the thumbnails and the keys turn the page, and the same rules hold."""
    page.resize(PHONE, True)
    try:
        open_preview(page, path, "light", "powerpoint")
        state = preview(page)
        assert state["page"] == 1 and page.eval("return getComputedStyle(document.querySelector('.m-dialog-next')).display;") == "none"
        presses(page, at(page, ".m-dialog-thumb", 2), 2)
        state = preview(page)
        assert (state["page"], state["imagePage"], state["thumb"], state["selected"], state["text"]) == (3, 3, 3, False, ""), state
        presses(page, at(page, "[data-testid='sample-dialog-image']"), 3)
        assert preview(page)["selected"] is False
        box = page.eval("""const d = document.querySelector('[data-testid="sample-dialog"]').getBoundingClientRect();
          return [d.left >= 0 && d.top >= 0 && d.right <= innerWidth && d.bottom <= innerHeight, document.documentElement.scrollWidth <= innerWidth];""")
        assert box == [True, True], box
        page.eval("document.querySelector('.m-dialog-thumb').focus();")
        page.key("Escape", "Escape", 27)
        page.wait_for("!document.querySelector('[data-testid=\"sample-dialog\"]').open")
        assert preview(page)["active"] == "sample-preview-powerpoint"
    finally:
        page.eval("getSelection().removeAllRanges();")
        page.resize(DESKTOP, False)


# --- The preview holds still while a page loads (owner report, 2026-12-04) ---------------------------------------------

VIEWER_FRAMES = """window.__frames = []; cancelAnimationFrame(window.__recording || 0);
  const box = e => { const b = e.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.top), Math.round(b.width), Math.round(b.height)]; };
  const tick = () => { const d = document.querySelector('[data-testid="sample-dialog"]');
    if (d && d.open) { const v = d.querySelector('.m-dialog-view'), i = d.querySelector('[data-testid="sample-dialog-image"]');
      window.__frames.push({ dialog: box(d), view: box(v), overflow: v.scrollHeight - v.clientHeight, image: box(i), loading: !i.complete,
        next: box(d.querySelector('.m-dialog-next')), strip: box(d.querySelector('.m-dialog-pages')),
        page: d.querySelector('[data-testid="sample-dialog-page"]').textContent }); }
    window.__recording = requestAnimationFrame(tick); }; tick();"""


def page_shown(n):
    return ("(() => { const i = document.querySelector('[data-testid=\"sample-dialog-image\"]');"
            f" return !!i && i.complete && i.naturalWidth > 0 && i.alt.includes('(page {n} of'); }})()")


def slow_fresh_images(page, on):
    """Nothing cached and every response a quarter of a second late: each new page is still loading when it is shown."""
    page.dt.call("Network.setCacheDisabled", {"cacheDisabled": on}, page.session)
    page.dt.call("Network.emulateNetworkConditions", {"offline": False, "latency": 250 if on else 0,
                                                      "downloadThroughput": -1, "uploadThroughput": -1}, page.session)


def turn(page, n, act):
    """Record every frame while `act` shows page `n` and the page finishes loading; returns the frames."""
    page.eval(VIEWER_FRAMES)
    act()
    page.wait_for(page_shown(n))
    time.sleep(0.25)
    return page.eval("cancelAnimationFrame(window.__recording); return window.__frames;")


def holds_still(frames, what):
    """The dialog, its page area, its arrows and its thumbnails never move or resize, and the area never scrolls."""
    assert frames, what
    for part in ("dialog", "view", "next", "strip"):
        assert len({tuple(f[part]) for f in frames}) == 1, (what, part, sorted({tuple(f[part]) for f in frames}))
    assert max(f["overflow"] for f in frames) <= 0, (what, "the page area scrolls")
    for f in frames:
        x, y, w, h = f["image"]
        vx, vy, vw, vh = f["view"]
        assert w > 0 and h > 0 and vx <= x and x + w <= vx + vw and vy <= y and y + h <= vy + vh, (what, f)


def fresh_gallery(page, path):
    slow_fresh_images(page, True)
    page.site.accounts_mark = True
    page.site.files_mark = True
    page.site.api.reset()
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open(path, ready="document.querySelector('[data-testid=\"sample-gallery\"]')")


@pytest.mark.parametrize("path", ["/", "/account/premium"])
@pytest.mark.parametrize("sample", ["word", "excel", "powerpoint", "pdf"])
def test_the_document_preview_holds_still_while_a_page_loads(page, path, sample):
    """The owner's report: the first press of the right arrow made the preview jump. The new page's image had no size
    until it loaded, so the dialog (sized by its content and centred) collapsed and re-centred, then grew back, and a
    spreadsheet's sheets of different shapes resized it on every page. From a fresh load with nothing cached, on both
    pages: opening, the first right, the first left and repeated turns leave the dialog, its page area, its arrows and
    its thumbnails exactly where they were, every frame, while each page is still loading."""
    try:
        fresh_gallery(page, path)
        frames = turn(page, 1, lambda: presses(page, at(page, f"[data-testid='sample-preview-{sample}']")))
        holds_still(frames, "open")
        assert preview(page)["count"] >= 3
        forward, back = at(page, ".m-dialog-next"), at(page, ".m-dialog-prev")
        for label, target, point in [("first right", 2, forward), ("first left", 1, back), ("right", 2, forward),
                                     ("right", 3, forward), ("left", 2, back), ("right", 3, forward)]:
            step = turn(page, target, lambda: presses(page, point))
            if label == "first right":
                assert any(f["loading"] for f in step), "the page was not loading when shown: the test would prove nothing"
            holds_still(step, label)
            frames += step
            state = preview(page)
            assert (state["page"], state["imagePage"], state["thumb"]) == (target, target, target), (label, state)
        holds_still(frames, "the whole visit")              # ...and in the same place from opening to the last turn.
        page.key("Escape", "Escape", 27)
        page.wait_for("!document.querySelector('[data-testid=\"sample-dialog\"]').open")
        assert preview(page)["active"] == f"sample-preview-{sample}"
    finally:
        slow_fresh_images(page, False)


@pytest.mark.parametrize("path", ["/", "/account/premium"])
@pytest.mark.parametrize("sample", ["word", "excel"])
def test_the_document_preview_on_a_phone_holds_still_while_a_page_loads(page, path, sample):
    """On a phone the thumbnails and the keys turn the page; the dialog stays where it opened while each page loads.
    A phone shows each page from the same file as its thumbnail, so a page is only still loading while the strip is:
    the first turn is made at once after opening, as a visitor who opens and swipes on does."""
    page.resize(PHONE, True)
    try:
        fresh_gallery(page, path)
        button = at(page, f"[data-testid='sample-preview-{sample}']")
        frames = turn(page, 2, lambda: (presses(page, button), page.key("ArrowRight", "ArrowRight", 39)))
        assert any(f["loading"] for f in frames), "the page was not loading when shown: the test would prove nothing"
        frames += turn(page, 3, lambda: presses(page, at(page, ".m-dialog-thumb", 2)))
        page.eval("document.querySelector('.m-dialog-thumb[aria-current]').focus();")
        frames += turn(page, 2, lambda: page.key("ArrowLeft", "ArrowLeft", 37))
        frames += turn(page, 1, lambda: page.key("ArrowLeft", "ArrowLeft", 37))
        holds_still(frames, "phone")
        state = preview(page)
        assert (state["page"], state["imagePage"], state["thumb"]) == (1, 1, 1), state
        assert page.eval("return document.documentElement.scrollWidth <= innerWidth;") is True
        page.key("Escape", "Escape", 27)
        page.wait_for("!document.querySelector('[data-testid=\"sample-dialog\"]').open")
        assert preview(page)["active"] == f"sample-preview-{sample}"
    finally:
        slow_fresh_images(page, False)
        page.resize(DESKTOP, False)


THUMBS = """const strip = document.querySelector('.m-dialog-pages'), sr = strip.getBoundingClientRect();
  const thumbs = [...strip.querySelectorAll('.m-dialog-thumb')].map(t => {
    const b = t.getBoundingClientRect(), cs = getComputedStyle(t), img = t.querySelector('img'), i = img.getBoundingClientRect();
    const inset = side => parseFloat(cs['border' + side + 'Width']) + parseFloat(cs['padding' + side]);
    return { button: [b.width, b.height], left: b.left, right: b.right,
      inner: [b.left + inset('Left'), b.top + inset('Top'), b.right - inset('Right'), b.bottom - inset('Bottom')],
      image: [i.left, i.top, i.right, i.bottom], shape: [i.width / i.height, img.naturalWidth / img.naturalHeight] }; });
  const sel = strip.querySelector('.m-dialog-thumb[aria-current]'), s = getComputedStyle(sel), sb = sel.getBoundingClientRect();
  return { thumbs, scroll: [strip.scrollWidth, strip.clientWidth, getComputedStyle(strip).overflowX],
    border: ['Top', 'Right', 'Bottom', 'Left'].map(side => [s['border' + side + 'Width'], s['border' + side + 'Color']]),
    selectedInView: sb.left >= sr.left - 1 && sb.right <= sr.right + 1 };"""


@pytest.mark.parametrize("size", [DESKTOP, PHONE, NARROW], ids=["desktop", "390", "320"])
@pytest.mark.parametrize("path", ["/", "/account/premium"])
@pytest.mark.parametrize("sample", ["word", "excel", "powerpoint", "pdf"])
def test_every_preview_thumbnail_stays_inside_its_button(page, sample, path, size):
    """Codex (2026-12-04): the Word and PDF thumbnails, portrait pages, hung 7.8 px below their 64 x 64 buttons. The
    button's grid had an implicit row that grew to the image, so the image's max-height: 100% held nothing. Every page's
    image now sits inside the button's 50 x 50 inside, in its own shape; the buttons stay 64 x 64 and apart; the chosen
    one's border shows on all four sides; and where the pages do not fit, the strip scrolls and keeps the chosen one in view."""
    page.resize(size, size != DESKTOP)
    try:
        open_preview(page, path, "light", sample)
        page.wait_for("[...document.querySelectorAll('.m-dialog-thumb img')].every(i => i.complete && i.naturalWidth > 0)")
        count = preview(page)["count"]
        for turn_ in range(count):
            state = page.eval(THUMBS)
            for k, t in enumerate(state["thumbs"]):
                left, top, right, bottom = t["inner"]
                x0, y0, x1, y1 = t["image"]
                assert t["button"] == [64, 64] and (right - left, bottom - top) == (50, 50), (k, t)
                assert left - .5 <= x0 and x1 <= right + .5 and top - .5 <= y0 and y1 <= bottom + .5, ("outside its button", k, t)
                assert abs(t["shape"][0] - t["shape"][1]) < .03, ("distorted", k, t)
                assert k == 0 or state["thumbs"][k - 1]["right"] <= t["left"], ("overlap", k)
            assert len({tuple(side) for side in state["border"]}) == 1 and state["border"][0][0] == "2px", state["border"]
            assert state["selectedInView"], (turn_, state["scroll"])
            if state["scroll"][0] > state["scroll"][1]:
                assert state["scroll"][2] == "auto", state["scroll"]
            page.eval("document.querySelector('.m-dialog-thumb[aria-current]').focus();")
            page.key("ArrowRight", "ArrowRight", 39)
            time.sleep(0.15)
        assert preview(page)["page"] == count
        page.key("Escape", "Escape", 27)
        page.wait_for("!document.querySelector('[data-testid=\"sample-dialog\"]').open")
    finally:
        page.resize(DESKTOP, False)


# --- Phase 4C.2: the greeting and Update your profile ------------------------------------------------------------

GREETING_READY = "document.querySelector('[data-testid=\"account-greeting\"]')"
PROFILE_OPEN = "document.querySelector('[data-testid=\"profile-dialog\"]').open"
PROFILE_CLOSED = "!document.querySelector('[data-testid=\"profile-dialog\"]').open"
RTL_OVERRIDE = chr(0x202E)


def account_overview(page, **reset):
    page.site.api.reset(signed_in=True, **reset)
    page.open("/account", ready=GREETING_READY)
    page.wait_for("!document.querySelector('[data-testid=\"account-plan\"]').textContent.startsWith('Loading')")


def greeting(page):
    return page.eval("""const g = document.querySelector('[data-testid="account-greeting"]');
      const who = g.querySelector('bdi');
      return { text: g.textContent, name: who ? who.textContent : null, elements: g.querySelectorAll('*').length,
               header: document.querySelector('header').textContent };""")


def profile_dialog(page):
    return page.eval("""const d = document.querySelector('[data-testid="profile-dialog"]');
      const input = d.querySelector('[data-testid="input-display-name"]');
      const error = document.getElementById(input.getAttribute('aria-describedby').split(' ')[1]);
      let modal = null; try { modal = d.matches(':modal'); } catch (e) {}
      return { open: d.open, modal, value: input.value, focused: document.activeElement === input,
               invalid: input.getAttribute('aria-invalid'), error: error.textContent,
               status: d.querySelector('[data-testid="profile-suggestion-status"]').textContent,
               alert: d.querySelector('[data-testid="profile-dialog-error"]')?.textContent ?? null,
               label: document.querySelector('label[for="' + input.id + '"]').textContent,
               title: document.getElementById(d.getAttribute('aria-labelledby')).textContent };""")


def open_profile(page):
    page.click_selector("[data-testid='button-update-profile']")
    page.wait_for(PROFILE_OPEN + " && document.activeElement === document.querySelector('[data-testid=\"input-display-name\"]')")


def replace_name(page, value):
    page.eval("const i = document.querySelector('[data-testid=\"input-display-name\"]'); i.focus(); i.select();")
    if value:
        page.dt.call("Input.insertText", {"text": value}, page.session)
    else:
        page.key("Backspace", "Backspace", 8)


def profile_puts(page):
    return api_calls(page, "/api/account/profile")


@pytest.mark.parametrize("tier", ["free", "paid"])
def test_the_account_greets_its_customer_by_name_on_free_and_premium(page, tier):
    account_overview(page, tier=tier, display_name="FoxTrout")
    state = greeting(page)
    assert (state["text"], state["name"], state["elements"]) == ("Hey there, FoxTrout!", "FoxTrout", 1)
    assert "FoxTrout" not in state["header"]                     # The header is unchanged: no name in it.
    assert page.text("[data-testid='account-email']") == EMAIL
    assert page.text("[data-testid='account-plan']") == ("Kalillac Premium" if tier == "paid" else "Free account")
    # The name appears only where the account shows it to its customer (the greeting, the Personalization card and
    # the Personalization section), each time as isolated text.
    assert page.eval("return document.body.textContent.split('FoxTrout').length - 1;") == 3
    assert page.eval("return [...document.querySelectorAll('bdi')].filter(b => b.textContent === 'FoxTrout').length;") == 3
    button = page.eval("""const b = document.querySelector('[data-testid="button-update-profile"]');
      return [b.textContent, b.tagName, b.getAttribute('aria-haspopup')];""")
    assert button == ["Update your profile", "BUTTON", "dialog"]


@pytest.mark.parametrize("name", [None, "x" * 33, 42, ""])
def test_without_a_usable_name_the_greeting_is_neutral(page, name):
    page.site.api.reset(signed_in=True)
    if name is not None:
        page.site.api.display_name = name
    page.open("/account", ready=GREETING_READY)
    state = greeting(page)
    assert (state["text"], state["name"]) == ("Welcome to your Kalillac account", None)


@pytest.mark.parametrize("name", ["<img src=x onerror=__p=1>", "Fox" + RTL_OVERRIDE + "Trout", "محمد"])
def test_a_name_is_rendered_as_isolated_text_never_markup(page, name):
    """The server refuses the first two; the page is safe even if one ever arrived."""
    account_overview(page, display_name=name)
    state = greeting(page)
    assert state["name"] == name and state["elements"] == 1         # One <bdi>, holding text only.
    assert page.eval("return [typeof window.__p, document.querySelectorAll('main img[src=\"x\"]').length];") == ["undefined", 0]
    assert page.eval("return getComputedStyle(document.querySelector('[data-testid=\"account-greeting\"] bdi')).unicodeBidi;") == "isolate"


def test_updating_the_profile_saves_only_the_name_and_greets_by_it_at_once(page):
    account_overview(page, display_name="FoxTrout")
    me_before = len(api_calls(page, "/api/account/me"))
    open_profile(page)
    state = profile_dialog(page)
    assert (state["open"], state["modal"], state["value"], state["title"], state["label"]) == \
        (True, True, "FoxTrout", "Update your profile", "Display name")
    assert page.eval("const i = document.querySelector('[data-testid=\"input-display-name\"]'); return [i.selectionStart, i.selectionEnd];") == [0, 8]
    replace_name(page, "  Ana   María ")
    page.click_selector("[data-testid='button-save-profile']")
    page.wait_for(PROFILE_CLOSED + " && document.querySelector('[data-testid=\"account-notice\"]')")
    [call] = profile_puts(page)
    assert (call["method"], call["body"], call["content_type"]) == ("PUT", {"display_name": "Ana María"}, "application/json")
    assert call["cookie"] and call["fetch_site"] == "same-origin"
    [fetched] = [f for f in page.fetches() if f["url"] == "/api/account/profile"]
    assert (fetched["credentials"], fetched["cache"], fetched["redirect"], fetched["keys"]) == ("same-origin", "no-store", "error", ["display_name"])
    assert greeting(page)["text"] == "Hey there, Ana María!"        # At once: no second account read.
    assert len(api_calls(page, "/api/account/me")) == me_before
    assert page.eval("return document.activeElement.dataset.testid;") == "account-notice"
    assert page.text("[data-testid='account-notice']") == "Profile updated\nKalillac will greet you as Ana María."
    assert page.eval("return localStorage.length + sessionStorage.length;") == 0
    page.open("/account", ready=GREETING_READY)                       # A refresh keeps it.
    assert greeting(page)["name"] == "Ana María"


def test_a_suggestion_fills_the_field_and_saves_nothing_until_save(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    page.click_selector("[data-testid='button-suggest-name']")
    page.wait_for("document.querySelector('[data-testid=\"input-display-name\"]').value === 'NovaRaven'")
    state = profile_dialog(page)
    assert state["status"] == "Suggested name: NovaRaven. It isn’t saved until you choose Save."
    assert page.eval("return document.querySelector('[data-testid=\"profile-suggestion-status\"]').getAttribute('role');") == "status"
    assert state["focused"] and profile_puts(page) == []
    assert [c["method"] for c in api_calls(page, "/api/account/profile/suggestion")] == ["GET"]
    assert greeting(page)["name"] == "FoxTrout"                        # Not replaced before confirmation.
    page.click_selector("[data-testid='button-suggest-name']")
    page.wait_for("document.querySelector('[data-testid=\"input-display-name\"]').value === 'ArcticFalcon'")
    page.click_selector("[data-testid='button-cancel-profile']")
    page.wait_for(PROFILE_CLOSED)
    assert profile_puts(page) == [] and greeting(page)["name"] == "FoxTrout"
    assert page.eval("return document.activeElement.dataset.testid;") == "button-update-profile"
    page.click_selector("[data-testid='button-update-profile']")
    page.wait_for(PROFILE_OPEN)
    assert profile_dialog(page)["value"] == "FoxTrout" and profile_dialog(page)["status"] == ""
    page.click_selector("[data-testid='button-suggest-name']")
    page.wait_for("document.querySelector('[data-testid=\"input-display-name\"]').value === 'CopperBear'")
    page.key("Enter", "Enter", 13, "\r")                               # Enter in the field saves the suggestion.
    page.wait_for(PROFILE_CLOSED)
    assert [c["body"] for c in profile_puts(page)] == [{"display_name": "CopperBear"}]
    assert greeting(page)["name"] == "CopperBear"


def test_escape_and_the_backdrop_close_without_saving_and_a_draft_is_not_kept(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    replace_name(page, "Unsaved Draft")
    page.key("Escape", "Escape", 27)
    page.wait_for(PROFILE_CLOSED)
    assert page.eval("return document.activeElement.dataset.testid;") == "button-update-profile"
    open_profile(page)
    assert profile_dialog(page)["value"] == "FoxTrout"
    replace_name(page, "Another Draft")
    page.eval("const d = document.querySelector('[data-testid=\"profile-dialog\"]');"
              "d.dispatchEvent(new MouseEvent('click', { bubbles: true }));")   # A press on the backdrop.
    page.wait_for(PROFILE_CLOSED)
    assert profile_puts(page) == [] and greeting(page)["name"] == "FoxTrout"


@pytest.mark.parametrize("value,problem", [
    ("", "Enter a display name."),
    ("   ", "Enter a display name."),
    ("A" * 33, "Use 32 characters or fewer."),
    ("Fox<b>", "Use letters, numbers and spaces. A hyphen, apostrophe, full stop or underscore can join words."),
    ("Fox🦊", "Use letters, numbers and spaces. A hyphen, apostrophe, full stop or underscore can join words."),
])
def test_an_invalid_name_is_explained_at_the_field_without_a_request(page, value, problem):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    replace_name(page, value)
    page.click_selector("[data-testid='button-save-profile']")
    page.wait_for("document.querySelector('[data-testid=\"profile-name-error\"]').textContent !== ''")
    state = profile_dialog(page)
    assert (state["error"], state["invalid"], state["focused"], state["open"]) == (problem, "true", True, True)
    assert profile_puts(page) == []
    page.dt.call("Input.insertText", {"text": "x"}, page.session)       # Typing clears the message.
    page.wait_for("document.querySelector('[data-testid=\"profile-name-error\"]').textContent === ''")
    assert profile_dialog(page)["invalid"] is None


@pytest.mark.parametrize("status,body,headers,expected", [
    (422, {"error": "display_name_characters"}, {}, ("field", "Use letters, numbers and spaces. A hyphen, apostrophe, full stop or underscore can join words.")),
    (422, {"error": "display_name_length"}, {}, ("field", "Use 32 characters or fewer.")),
    (429, {"error": "too_many_operations"}, {"Retry-After": "120"}, ("alert", "Too many changes Wait about 2 minutes, then try again.")),
    (503, {"error": "account_unavailable"}, {}, ("alert", "Your profile couldn’t be saved. Check your connection, then try again.")),
])
def test_a_refused_save_is_explained_and_changes_nothing(page, status, body, headers, expected):
    account_overview(page, display_name="FoxTrout")
    page.site.api.override("PUT", "/api/account/profile", status, body, headers)
    open_profile(page)
    replace_name(page, "Nova Raven")
    page.click_selector("[data-testid='button-save-profile']")
    where, message = expected
    if where == "field":
        page.wait_for("document.querySelector('[data-testid=\"profile-name-error\"]').textContent !== ''")
        assert (profile_dialog(page)["error"], profile_dialog(page)["focused"]) == (message, True)
    else:
        page.wait_for("document.querySelector('[data-testid=\"profile-dialog-error\"]')")
        assert profile_dialog(page)["alert"] == message
        assert page.eval("return document.querySelector('[data-testid=\"profile-dialog-error\"]').getAttribute('role');") == "alert"
    assert profile_dialog(page)["open"] and greeting(page)["name"] == "FoxTrout"


def test_a_save_after_the_session_ended_signs_in_again_and_shows_no_name(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    page.site.api.sessions.clear()                                    # Signed out elsewhere meanwhile.
    replace_name(page, "Nova Raven")
    page.click_selector("[data-testid='button-save-profile']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    assert "Your session has ended" in page.text()
    assert "FoxTrout" not in page.eval("return document.body.textContent;")


def test_signing_out_and_in_as_another_account_never_shows_the_previous_name(page):
    account_overview(page, display_name="FoxTrout")
    open_tab(page, "security")
    page.click_selector("[data-testid='button-sign-out']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    assert "FoxTrout" not in page.eval("return document.body.textContent;")
    page.site.api.display_name = "NovaRaven"                          # The next account to sign in here.
    page.open("/account/sign-in?next=%2Faccount", ready="document.querySelector('#email')")
    gate = page.site.api.hold("GET", "/api/account/me")
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    assert gate.arrived.wait(10)
    assert "FoxTrout" not in page.eval("return document.body.textContent;")     # While the account loads.
    assert page.eval("return document.querySelector('[data-testid=\"account-greeting\"]');") is None
    gate.release()
    page.wait_for("location.pathname === '/account' && " + GREETING_READY)
    assert greeting(page)["name"] == "NovaRaven"
    assert "FoxTrout" not in page.eval("return document.documentElement.outerHTML;")


def test_the_profile_dialog_is_operable_by_keyboard_in_order(page):
    account_overview(page, display_name="FoxTrout")
    page.eval("document.querySelector('[data-testid=\"button-update-profile\"]').focus();")
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for(PROFILE_OPEN)
    page.wait_for("document.activeElement === document.querySelector('[data-testid=\"input-display-name\"]')")
    order = []
    for _ in range(3):
        page.key("Tab", "Tab", 9)
        order.append(page.eval("return document.activeElement.dataset.testid;"))
    assert order == ["button-suggest-name", "button-cancel-profile", "button-save-profile"]
    page.key("Tab", "Tab", 9, shift=True)
    assert page.eval("return document.activeElement.dataset.testid;") == "button-cancel-profile"
    describedby = page.eval("return document.querySelector('[data-testid=\"input-display-name\"]').getAttribute('aria-describedby').split(' ').map(id => document.getElementById(id).textContent);")
    assert describedby == ["Up to 32 characters", ""]
    assert page.eval("return document.querySelector('[data-testid=\"profile-dialog\"]').getAttribute('aria-describedby') !== null;")
    page.key("Escape", "Escape", 27)
    page.wait_for(PROFILE_CLOSED)


LONG_NAMES = ["W" * 32, "Maximiliana Featherstonehaughs Jr", "Wwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwm"]


@pytest.mark.parametrize("size,mobile", [(DESKTOP, False), (TABLET, True), (PHONE, True), (NARROW, True)])
@pytest.mark.parametrize("tier", ["free", "paid"])
def test_a_long_name_wraps_inside_the_card_on_every_width(page, size, mobile, tier):
    page.resize(size, mobile)
    try:
        for name in LONG_NAMES:
            name = name[:32]
            account_overview(page, tier=tier, display_name=name)
            box = page.eval("""const card = document.querySelector('.acct-identity'), g = document.querySelector('[data-testid="account-greeting"]');
              const c = card.getBoundingClientRect(), r = g.getBoundingClientRect(), h = document.querySelector('header').getBoundingClientRect();
              return { inside: r.left >= c.left - 0.5 && r.right <= c.right + 0.5, cardFits: g.scrollWidth <= g.clientWidth + 1,
                       page: document.documentElement.scrollWidth <= innerWidth, header: h.width <= innerWidth };""")
            assert box == {"inside": True, "cardFits": True, "page": True, "header": True}, (size, name, box)
            assert greeting(page)["name"] == name
    finally:
        page.resize(DESKTOP, False)


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_the_greeting_and_the_profile_dialog_have_text_contrast_in_both_appearances(page, appearance):
    device_scheme(page, appearance)
    try:
        account_overview(page, display_name="FoxTrout")
        assert page.eval("return document.documentElement.getAttribute('data-theme');") == appearance
        card = contrasts(page, [".acct-greeting", ".acct-identity-email", ".acct-identity-meta", ".acct-profile-button"])
        assert len(card) >= 4 and all(ratio >= 4.5 for _, ratio in card), card
        open_profile(page)
        page.click_selector("[data-testid='button-suggest-name']")
        page.wait_for("document.querySelector('[data-testid=\"profile-suggestion-status\"]').textContent !== ''")
        dialog = contrasts(page, [".k-dialog-title", ".k-dialog-text", ".acct-profile-field label", ".acct-profile-field .acct-hint",
                                  ".acct-profile-suggest", ".acct-profile-status", ".acct-profile-dialog .acct-button"])
        assert len(dialog) >= 7 and all(ratio >= 4.5 for _, ratio in dialog), dialog
        page.key("Escape", "Escape", 27)
        page.wait_for(PROFILE_CLOSED)
    finally:
        device_scheme(page, "light")


# --- Phase 4C.2 corrections: a suggestion belongs to its own request, opening and field ---------------------

SUGGESTION = "/api/account/profile/suggestion"
LATE = (200, {"suggestion": "LateSuggestion"}, {})


def field_value(page):
    return page.eval("return document.querySelector('[data-testid=\"input-display-name\"]').value;")


def held_suggestion(page, response=LATE):
    """Presses Suggest another name with its answer held at the server; returns the gate."""
    gate = page.site.api.hold("GET", SUGGESTION, response)
    page.click_selector("[data-testid='button-suggest-name']")
    assert gate.arrived.wait(10)
    return gate


def release(page, gate):
    gate.release()
    page.eval("await new Promise(r => setTimeout(r, 400)); return true;")     # The answer is handled by then.


def cancel_profile(page):
    page.click_selector("[data-testid='button-cancel-profile']")
    page.wait_for(PROFILE_CLOSED)


def test_a_late_suggestion_never_lands_in_a_reopened_dialog(page):
    """Codex's reproduction: suggest (held), Cancel, reopen, type a name, release: the typed name stays."""
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    gate = held_suggestion(page)
    cancel_profile(page)
    open_profile(page)
    replace_name(page, "My Intended Name")
    release(page, gate)
    state = profile_dialog(page)
    assert (state["value"], state["status"], state["alert"]) == ("My Intended Name", "", None)
    assert profile_puts(page) == [] and greeting(page)["name"] == "FoxTrout"
    # The reopened dialog can ask for its own suggestion at once: the old one does not hold the button.
    page.click_selector("[data-testid='button-suggest-name']")
    page.wait_for("document.querySelector('[data-testid=\"input-display-name\"]').value === 'NovaRaven'")


def test_typing_while_a_suggestion_is_pending_keeps_what_was_typed(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    gate = held_suggestion(page)
    assert page.text("[data-testid='button-suggest-name']") == "Suggesting…"
    replace_name(page, "Typed Meanwhile")
    assert page.text("[data-testid='button-suggest-name']") == "Suggest another name"   # No longer waiting.
    release(page, gate)
    state = profile_dialog(page)
    assert (state["value"], state["status"]) == ("Typed Meanwhile", "")
    assert profile_puts(page) == []


def test_only_the_newest_suggestion_is_applied(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    first = held_suggestion(page, (200, {"suggestion": "OlderSuggestion"}, {}))
    page.click_selector("[data-testid='button-suggest-name']")      # Pending: a second press asks nothing.
    assert len(api_calls(page, SUGGESTION)) == 1
    release(page, first)
    assert field_value(page) == "OlderSuggestion"
    second = held_suggestion(page, (200, {"suggestion": "NewerSuggestion"}, {}))
    release(page, second)
    assert field_value(page) == "NewerSuggestion"
    page.key("Escape", "Escape", 27)
    page.wait_for(PROFILE_CLOSED)
    open_profile(page)
    third = held_suggestion(page, (200, {"suggestion": "ThirdSuggestion"}, {}))
    page.key("Escape", "Escape", 27)                                 # Escape, like Cancel, drops it.
    page.wait_for(PROFILE_CLOSED)
    open_profile(page)
    release(page, third)
    assert field_value(page) == "FoxTrout" and profile_dialog(page)["status"] == ""
    assert profile_puts(page) == []


def test_a_late_suggestion_or_its_failure_does_not_reach_a_later_opening(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    gate = held_suggestion(page, (503, {"error": "account_unavailable"}, {}))
    cancel_profile(page)
    open_profile(page)
    release(page, gate)
    state = profile_dialog(page)
    assert (state["value"], state["alert"], state["status"]) == ("FoxTrout", None, "")


def test_a_late_suggestion_after_saving_never_replaces_the_saved_name(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    gate = held_suggestion(page)
    replace_name(page, "Saved Name")
    page.click_selector("[data-testid='button-save-profile']")
    page.wait_for(PROFILE_CLOSED + " && document.querySelector('[data-testid=\"account-notice\"]')")
    release(page, gate)
    assert greeting(page)["name"] == "Saved Name"
    open_profile(page)
    assert field_value(page) == "Saved Name"
    assert [c["body"] for c in profile_puts(page)] == [{"display_name": "Saved Name"}]   # It never saved itself.


def test_a_late_suggestion_from_a_previous_account_never_reaches_the_next(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    gate = held_suggestion(page)
    cancel_profile(page)
    open_tab(page, "security")
    page.click_selector("[data-testid='button-sign-out']")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('#email')")
    page.site.api.display_name = "NovaRaven"                         # The next account to sign in here.
    page.open("/account/sign-in?next=%2Faccount", ready="document.querySelector('#email')")
    page.type_into("#email", EMAIL)
    page.type_into("#password", PASSWORD)
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("location.pathname === '/account' && " + GREETING_READY)
    open_profile(page)
    release(page, gate)
    assert field_value(page) == "NovaRaven" and profile_dialog(page)["status"] == ""
    assert "LateSuggestion" not in page.eval("return document.body.textContent;")


def test_the_dialog_still_opens_with_the_name_selected_and_tab_order_kept(page):
    """The earlier rapid-Tab correction, with a suggestion pending from a previous opening."""
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    gate = held_suggestion(page)
    cancel_profile(page)
    page.eval("document.querySelector('[data-testid=\"button-update-profile\"]').focus();")
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for(PROFILE_OPEN)
    page.key("Tab", "Tab", 9)                                        # At once, before anything else happens.
    assert page.eval("return document.activeElement.dataset.testid;") == "button-suggest-name"
    release(page, gate)
    assert field_value(page) == "FoxTrout"
    page.key("Escape", "Escape", 27)
    page.wait_for(PROFILE_CLOSED)


def test_the_dialog_states_the_privacy_of_the_name_accurately(page):
    account_overview(page, display_name="FoxTrout")
    open_profile(page)
    text = page.text("[data-testid='profile-dialog'] .k-dialog-text")
    assert text == "Your display name isn’t public. Kalillac uses it to greet you. It isn’t used to sign in, and a real name is optional."
    assert "Only you see it" not in page.eval("return document.body.textContent;")
    page.key("Escape", "Escape", 27)
    page.wait_for(PROFILE_CLOSED)


# --- Password change correctness (2026-12-06) -------------------------------------------------------------------------
# Codex NEEDS CORRECTION on the live ebb5c9cc8b04 (/account/security): a corrected field kept its error and its invalid
# styling until the next submission, and a late server answer could mark a field corrected meanwhile. Synthetic values.

CURRENT_FIELD, NEW_FIELD = "#security-current-password", "#security-new-password"
PASSWORD_SUBMIT = "[data-testid='password-section'] button[type=submit]"
LENGTH_PROBLEM = "Use 12–256 characters."
WRONG_CURRENT = "That isn’t your current password."
NOT_CHANGED = "Your password wasn’t changed"
ERROR_BORDERS = ("rgb(196, 49, 75)", "rgb(255, 122, 110)")     # account.css input[aria-invalid='true']: light #c4314b, dark #ff7a6e.


def password_form(page):
    """Both fields' validation state as assistive technology and the styling see it (aria-invalid drives the red
    border), the form's announcement, its notice and where focus is. Lengths in characters (code points)."""
    return page.eval("""const f = id => { const i = document.getElementById(id);
        return { invalid: i.getAttribute('aria-invalid'), error: document.getElementById(id + '-error').textContent,
                 described: (i.getAttribute('aria-describedby') || '').split(' ').filter(Boolean), type: i.type,
                 length: [...i.value].length, attr: i.getAttribute('value'), border: getComputedStyle(i).borderTopColor }; };
      const s = document.querySelector('[data-testid="password-section"]');
      const say = s.querySelector('[data-testid="password-announcement"]');
      const regions = !say ? [] : say.hasAttribute('role') ? [say] : [...say.querySelectorAll('[role]')];
      const notice = s.querySelector('[data-testid="account-notice"]');
      return { current: f('security-current-password'), next: f('security-new-password'),
               said: say ? say.textContent.replace(/\\s+/g, ' ').trim() : null,
               sayRole: regions.length && regions.every(r => r.getAttribute('role') === 'status') ? 'status' : null,
               sayLive: regions.length && regions.every(r => (r.getAttribute('aria-live') || (r.getAttribute('role') === 'status' ? 'polite' : null)) === 'polite') ? 'polite' : null,
               notice: notice ? notice.innerText.replace(/\\s+/g, ' ').trim() : null,
               active: document.activeElement.id || document.activeElement.textContent.trim() };""")


def valid_field(state):
    return state["invalid"] is None and state["error"] == ""


def type_at_end(page, selector, text):
    """Typing at the end of the field (one input event per call, as a keyboard or an IME delivers it)."""
    page.eval("const i = document.querySelector(" + json.dumps(selector) + "); i.focus();"
              " i.setSelectionRange(i.value.length, i.value.length);")
    page.dt.call("Input.insertText", {"text": text}, page.session)


def backspace(page, selector, times=1):
    page.eval("const i = document.querySelector(" + json.dumps(selector) + "); i.focus();"
              " i.setSelectionRange(i.value.length, i.value.length);")
    for _ in range(times):
        page.key("Backspace", "Backspace", 8)


def replace_value(page, selector, value, how):
    """The whole value replaced as the browser does it: a paste into the focused field (one input event of type
    insertFromPaste), or a password manager's autofill (the value set without focus, then input and change)."""
    page.eval("""const i = document.querySelector(SELECTOR), value = VALUE, how = HOW;
      if (how === 'paste') { i.focus(); i.select(); }
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, value);
      if (how === 'paste') i.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste' }));
      else { i.dispatchEvent(new Event('input', { bubbles: true })); i.dispatchEvent(new Event('change', { bubbles: true })); }"""
              .replace("SELECTOR", json.dumps(selector)).replace("VALUE", json.dumps(value)).replace("HOW", json.dumps(how)))


def enter(page, selector, value, how):
    if how == "typing":
        page.eval("document.querySelector(" + json.dumps(selector) + ").value = '';")
        type_at_end(page, selector, value)
    else:
        replace_value(page, selector, value, how)


def submit_password_change(page):
    page.click_selector(PASSWORD_SUBMIT)


def settle(page):
    """One task and one frame: whatever an input event or an answer caused has rendered."""
    page.eval("await new Promise(r => setTimeout(() => requestAnimationFrame(() => setTimeout(r, 0)), 0));")


def a_length_problem_shown(page, short="nine char"):
    """The new password refused at submission (too short): the starting point of every revalidation below. Reduced
    motion is emulated so the field's border colour is read without a transition in progress."""
    page.dt.call("Emulation.setEmulatedMedia", {"features": [
        {"name": "prefers-reduced-motion", "value": "reduce"}]}, page.session)
    open_security(page)
    type_at_end(page, CURRENT_FIELD, PASSWORD)
    type_at_end(page, NEW_FIELD, short)
    submit_password_change(page)
    page.wait_for("document.querySelector('#security-new-password-error').textContent")
    state = password_form(page)
    assert state["next"]["error"] == LENGTH_PROBLEM and state["next"]["invalid"] == "true"
    assert state["next"]["border"] in ERROR_BORDERS
    assert valid_field(state["current"]) and api_calls(page, "/api/account/password") == []
    return state


@pytest.mark.parametrize("how", ["typing", "paste", "autofill"])
def test_a_corrected_new_password_loses_its_error_and_invalid_state_at_once(page, how):
    refused = a_length_problem_shown(page)
    if how == "typing":
        type_at_end(page, NEW_FIELD, "abc")                     # 9 + 3 = 12 characters.
    else:
        replace_value(page, NEW_FIELD, NEW_PASSWORD, how)
    settle(page)
    state = password_form(page)
    assert valid_field(state["next"]), state["next"]
    # The invalid styling went with it (the border no longer has the error colour).
    assert refused["next"]["border"] in ERROR_BORDERS and state["next"]["border"] not in ERROR_BORDERS
    assert api_calls(page, "/api/account/password") == []      # Revalidating never submits.
    submit_password_change(page)
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')")
    expected = "nine charabc" if how == "typing" else NEW_PASSWORD
    assert api_calls(page, "/api/account/password")[-1]["body"] == {"current_password": PASSWORD, "new_password": expected}
    assert password_form(page)["notice"].startswith("Your password was changed")


@pytest.mark.parametrize("char", ["a", "😀"], ids=["ascii", "astral"])
@pytest.mark.parametrize("length", [11, 12, 13, 256, 257])
def test_the_new_password_is_revalidated_at_each_length_boundary_in_characters(page, length, char):
    a_length_problem_shown(page)
    value = char * length                                       # 😀 is one character and two UTF-16 units.
    replace_value(page, NEW_FIELD, value, "paste")
    settle(page)
    state = password_form(page)
    allowed = 12 <= length <= 256
    assert state["next"]["length"] == length
    if allowed:
        assert valid_field(state["next"]), state["next"]
    else:
        assert state["next"]["invalid"] == "true" and state["next"]["error"] == LENGTH_PROBLEM
    submit_password_change(page)
    if allowed:
        page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')")
        assert api_calls(page, "/api/account/password")[-1]["body"] == {"current_password": PASSWORD, "new_password": value}
        assert page.site.api.password == value
    else:
        settle(page)
        state = password_form(page)
        assert api_calls(page, "/api/account/password") == [] and page.site.api.password == PASSWORD
        assert state["next"]["error"] == LENGTH_PROBLEM and state["active"] == "security-new-password"


def test_the_new_password_is_revalidated_while_edited_in_both_directions(page):
    a_length_problem_shown(page, short="eleven char")           # 11 characters.
    type_at_end(page, NEW_FIELD, "s")                            # 12: allowed.
    settle(page)
    assert valid_field(password_form(page)["next"])
    backspace(page, NEW_FIELD)                                   # 11 again: refused again, and said.
    settle(page)
    state = password_form(page)
    assert state["next"]["invalid"] == "true" and state["next"]["error"] == LENGTH_PROBLEM
    assert state["said"] == "New password: " + LENGTH_PROBLEM
    backspace(page, NEW_FIELD, 11)                               # Empty.
    settle(page)
    state = password_form(page)
    assert state["next"]["invalid"] == "true" and state["next"]["error"] == "Enter a password."
    assert state["said"] == "New password: Enter a password."
    assert api_calls(page, "/api/account/password") == []


def test_editing_the_current_password_clears_its_error_and_only_its_own(page):
    open_security(page)
    submit_password_change(page)                                 # Both empty.
    page.wait_for("document.querySelector('#security-current-password-error').textContent")
    state = password_form(page)
    assert state["current"]["error"] == "Enter your current password." and state["current"]["invalid"] == "true"
    assert state["next"]["error"] == "Enter a password." and state["next"]["invalid"] == "true"
    type_at_end(page, CURRENT_FIELD, "n")
    settle(page)
    state = password_form(page)
    assert valid_field(state["current"]), state["current"]
    assert state["next"]["error"] == "Enter a password." and state["next"]["invalid"] == "true"   # Untouched: kept.
    # A wrong current password, reported by the server, is cleared by editing that field too.
    type_at_end(page, CURRENT_FIELD, "ot the password")
    type_at_end(page, NEW_FIELD, NEW_PASSWORD)
    submit_password_change(page)
    page.wait_for("document.querySelector('#security-current-password-error').textContent === " + json.dumps(WRONG_CURRENT))
    assert password_form(page)["current"]["invalid"] == "true"
    replace_value(page, CURRENT_FIELD, PASSWORD, "autofill")
    settle(page)
    assert valid_field(password_form(page)["current"])
    submit_password_change(page)
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')")
    assert api_calls(page, "/api/account/password")[-1]["body"] == {"current_password": PASSWORD, "new_password": NEW_PASSWORD}


def held_password_change(page, answer, current=PASSWORD + " typo", new=NEW_PASSWORD):
    open_security(page)
    gate = page.site.api.hold("POST", "/api/account/password", answer)
    type_at_end(page, CURRENT_FIELD, current)
    type_at_end(page, NEW_FIELD, new)
    submit_password_change(page)
    assert gate.arrived.wait(5)
    page.wait_for("document.querySelector(" + json.dumps(PASSWORD_SUBMIT) + ").getAttribute('aria-disabled') === 'true'")
    return gate


def release_password_change(page, gate):
    reads = page.json_reads()
    gate.release()
    page.after_json_reads(reads + 1)
    page.wait_for("document.querySelector(" + json.dumps(PASSWORD_SUBMIT) + ").getAttribute('aria-disabled') === null")
    settle(page)


WRONG_ANSWER = (403, {"error": "invalid_current_password"}, {})
LENGTH_ANSWER = (422, {"error": "password_length"}, {})


def test_a_late_wrong_password_answer_never_marks_a_current_password_corrected_meanwhile(page):
    gate = held_password_change(page, WRONG_ANSWER)
    backspace(page, CURRENT_FIELD, 5)                            # " typo" removed while the answer is pending.
    release_password_change(page, gate)
    state = password_form(page)
    assert valid_field(state["current"]), state["current"]
    # Not silently dropped: the change did not happen, and that is said without taking the field from the customer.
    assert state["notice"] and state["notice"].startswith(NOT_CHANGED), state["notice"]
    assert state["active"] == "security-current-password"
    assert state["said"] and state["said"].startswith(NOT_CHANGED)
    assert page.site.api.password == PASSWORD
    submit_password_change(page)                                 # The corrected value is the one sent next.
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')"
                  ".textContent.startsWith('Your password was changed')")
    assert api_calls(page, "/api/account/password")[-1]["body"] == {"current_password": PASSWORD, "new_password": NEW_PASSWORD}


def test_a_late_wrong_password_answer_still_marks_the_current_password_when_only_the_new_one_was_edited(page):
    gate = held_password_change(page, WRONG_ANSWER)
    type_at_end(page, NEW_FIELD, " and more")                    # An independent edit of the other field.
    release_password_change(page, gate)
    state = password_form(page)
    assert state["current"]["invalid"] == "true" and state["current"]["error"] == WRONG_CURRENT
    assert valid_field(state["next"]) and state["notice"] is None
    assert state["active"] == "security-current-password"


def test_a_late_length_answer_never_marks_a_new_password_edited_meanwhile(page):
    gate = held_password_change(page, LENGTH_ANSWER, current=PASSWORD)
    type_at_end(page, NEW_FIELD, "!")
    release_password_change(page, gate)
    state = password_form(page)
    assert valid_field(state["next"]) and valid_field(state["current"]), state
    assert state["notice"] and state["notice"].startswith(NOT_CHANGED), state["notice"]
    assert state["active"] == "security-new-password"


def test_a_late_length_answer_marks_an_unedited_new_password(page):
    gate = held_password_change(page, LENGTH_ANSWER, current=PASSWORD)
    page.eval("document.querySelector('#security-current-password').focus();")   # Focus elsewhere; nothing edited.
    release_password_change(page, gate)
    state = password_form(page)
    assert state["next"]["invalid"] == "true" and state["next"]["error"] == LENGTH_PROBLEM
    assert valid_field(state["current"]) and state["notice"] is None and state["active"] == "security-new-password"


def test_new_validation_errors_are_announced_once_where_focus_does_not_read_them(page):
    open_security(page)
    state = password_form(page)
    # One polite status region, present (and empty) before anything is said; each error stays tied to its field.
    assert state["sayRole"] == "status" and state["sayLive"] == "polite" and state["said"] == ""
    for field in ("current", "next"):
        assert state[field]["described"][-1] == "security-" + ("current" if field == "current" else "new") + "-password-error"
    # Both empty: focus goes to the first, whose error it reads; the second one's is announced.
    submit_password_change(page)
    page.wait_for("document.querySelector('#security-current-password-error').textContent")
    state = password_form(page)
    assert state["active"] == "security-current-password"
    assert state["said"] == "New password: Enter a password."
    # Submitted with Enter from the current password field, which keeps focus: the server's refusal is announced.
    type_at_end(page, CURRENT_FIELD, "not the password")
    type_at_end(page, NEW_FIELD, NEW_PASSWORD)
    page.eval("document.querySelector('#security-current-password').focus();")
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("document.querySelector('#security-current-password-error').textContent === " + json.dumps(WRONG_CURRENT))
    settle(page)
    state = password_form(page)
    assert state["active"] == "security-current-password"
    assert state["said"] == "Current password: " + WRONG_CURRENT


def test_show_and_hide_stay_independent_and_each_value_is_sent_as_its_own_field(page):
    open_security(page)
    type_at_end(page, CURRENT_FIELD, PASSWORD)
    type_at_end(page, NEW_FIELD, NEW_PASSWORD)
    reveal = "document.querySelector('[aria-controls=\"ID\"]')"
    def toggle(field_id):
        page.eval(reveal.replace("ID", field_id) + ".click();")
        settle(page)
    toggle("security-current-password")
    assert page.eval("return [document.getElementById('security-current-password').type, document.getElementById('security-new-password').type];") == ["text", "password"]
    toggle("security-new-password")
    toggle("security-current-password")
    assert page.eval("return [document.getElementById('security-current-password').type, document.getElementById('security-new-password').type];") == ["password", "text"]
    assert page.eval("return [...document.querySelectorAll('[data-testid=\"password-section\"] .acct-reveal')].map(b => b.getAttribute('aria-pressed'));") == ["false", "true"]
    state = password_form(page)
    assert state["current"]["length"] == len(PASSWORD) and state["next"]["length"] == len(NEW_PASSWORD)
    assert state["current"]["attr"] is None and state["next"]["attr"] is None
    submit_password_change(page)
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')")
    assert api_calls(page, "/api/account/password")[-1]["body"] == {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    assert page.site.api.password == NEW_PASSWORD


# --- Password acceptance corrections (2026-12-06) ---------------------------------------------------------------------
# Codex NEEDS CORRECTION on 1c5e981: focus was moved to an invalid field before React had rendered its error, so at the
# moment of focus (when assistive technology reads the field) its description held no error and aria-invalid was unset.
# These tests record each field's state AT FOCUS TIME (a capturing focusin listener), not after rendering. They verify
# the DOM that assistive technology reads; they are not a screen-reader test.

FOCUS_RECORDER = """window.__focusLog = [];
document.addEventListener('focusin', e => {
  const t = e.target;
  if (!t.id || !t.id.startsWith('security-')) return;
  const say = document.querySelector('[data-testid="password-announcement"]');
  window.__focusLog.push({ id: t.id, invalid: t.getAttribute('aria-invalid'),
    description: (t.getAttribute('aria-describedby') || '').split(' ').filter(Boolean)
      .map(i => (document.getElementById(i) || {}).textContent || '').join(' | '),
    said: say ? say.textContent.replace(/\\s+/g, ' ').trim() : null });
}, true);"""


def record_focus(page):
    page.eval(FOCUS_RECORDER)


def focused_as(page, field_id):
    """The last time `field_id` received focus: its aria-invalid and its description (hint | error) at that instant."""
    page.wait_for("window.__focusLog.some(f => f.id === " + json.dumps(field_id) + ")")
    return [f for f in page.eval("return window.__focusLog;") if f["id"] == field_id][-1]


def focus_button(page):
    page.eval("document.querySelector(" + json.dumps(PASSWORD_SUBMIT) + ").focus();")


@pytest.mark.parametrize("case", ["both-empty", "new-too-short", "server-wrong-current", "server-length"])
def test_an_invalid_field_already_describes_its_error_when_focus_reaches_it(page, case):
    open_security(page)
    if case == "server-length":
        page.site.api.override("POST", "/api/account/password", *LENGTH_ANSWER)
    if case in ("new-too-short", "server-length"):
        type_at_end(page, CURRENT_FIELD, PASSWORD)
        type_at_end(page, NEW_FIELD, "nine char" if case == "new-too-short" else NEW_PASSWORD)
    if case == "server-wrong-current":
        type_at_end(page, CURRENT_FIELD, "not the password")
        type_at_end(page, NEW_FIELD, NEW_PASSWORD)
    record_focus(page)
    if case == "server-wrong-current":
        page.eval("document.querySelector('#security-new-password').focus();")   # Enter from the other field.
        page.key("Enter", "Enter", 13, "\r")
    else:
        focus_button(page)
        page.key("Enter", "Enter", 13, "\r")
    field, message = {
        "both-empty": ("security-current-password", "Enter your current password."),
        "new-too-short": ("security-new-password", LENGTH_PROBLEM),
        "server-wrong-current": ("security-current-password", WRONG_CURRENT),
        "server-length": ("security-new-password", LENGTH_PROBLEM),
    }[case]
    at_focus = focused_as(page, field)
    assert at_focus["invalid"] == "true", at_focus
    assert message in at_focus["description"], at_focus
    settle(page)
    state = password_form(page)
    assert state["active"] == field
    # Read once: through focus, so never also in the status region.
    assert message not in (state["said"] or ""), state["said"]
    if case == "both-empty":
        assert state["said"] == "New password: Enter a password."


def test_the_status_region_drops_an_error_once_it_is_resolved(page):
    a_length_problem_shown(page)                                 # Focus stayed in the field: the region said it.
    assert password_form(page)["said"] == "New password: " + LENGTH_PROBLEM
    type_at_end(page, NEW_FIELD, "abc")                          # 12 characters: resolved.
    settle(page)
    state = password_form(page)
    assert valid_field(state["next"]) and state["said"] == "", state["said"]


# --- Password accessibility corrections (2026-12-06) ------------------------------------------------------------------
# Codex NEEDS CORRECTION on c191255: the form had one role="status" region. A status region is aria-atomic by default,
# so when one field's error changed, assistive technology was given the whole region, the other field's unchanged error
# included. These tests record what each live region would announce, from the DOM mutations a browser exposes to
# assistive technology: a region with added nodes or text announces its whole text when atomic, otherwise only what was
# added; removals alone announce nothing (aria-relevant defaults to "additions text"). This models the ARIA semantics in
# the DOM; it is not a screen-reader test.

ANNOUNCE_RECORDER = """const section = document.querySelector('[data-testid="password-section"]');
const liveOf = n => { const e = n.nodeType === 1 ? n : n.parentElement;
  const r = e && e.closest('[aria-live], [role="status"], [role="alert"], [role="log"]');
  return r && section.contains(r) ? r : null; };
const atomicOf = r => r.hasAttribute('aria-atomic') ? r.getAttribute('aria-atomic') === 'true'
  : ['status', 'alert'].includes(r.getAttribute('role'));
const politenessOf = r => r.getAttribute('aria-live') || ({ status: 'polite', alert: 'assertive', log: 'polite' })[r.getAttribute('role')] || 'off';
window.__announcements = [];
if (window.__announceObserver) window.__announceObserver.disconnect();
window.__announceObserver = new MutationObserver(records => {
  const changed = new Map();
  for (const m of records) {
    const r = liveOf(m.target);
    if (!r || politenessOf(r) === 'off') continue;
    let added = '';
    if (m.type === 'characterData') added = m.target.textContent;
    else for (const n of m.addedNodes) added += n.textContent;
    if (!added.trim()) continue;
    changed.set(r, (changed.get(r) || '') + added);
  }
  for (const [r, added] of changed) {
    window.__announcements.push({ region: r.getAttribute('data-testid'), atomic: atomicOf(r), politeness: politenessOf(r),
      text: (atomicOf(r) ? r.textContent : added).replace(/\\s+/g, ' ').trim() });
  }
});
window.__announceObserver.observe(section, { subtree: true, childList: true, characterData: true });"""

CURRENT_EMPTY = "Current password: Enter your current password."
NEXT_EMPTY = "New password: Enter a password."


def listen(page):
    page.eval(ANNOUNCE_RECORDER)


def announced(page):
    """What the live regions announced since the last call, in order: [(region, text)]."""
    settle(page)
    got = page.eval("const a = window.__announcements; window.__announcements = []; return a;")
    for a in got:
        assert a["politeness"] == "polite", a
    return [(a["region"], a["text"]) for a in got]


def live_regions(page):
    return page.eval("""return [...document.querySelectorAll('[data-testid="password-section"] [role="status"], [data-testid="password-section"] [aria-live]')]
        .filter(r => !r.closest('[data-testid="account-notice"]'))
        .map(r => ({ id: r.getAttribute('data-testid'), role: r.getAttribute('role'), live: r.getAttribute('aria-live'),
                     atomic: r.getAttribute('aria-atomic'), text: r.textContent.replace(/\\s+/g, ' ').trim() }));""")


def both_empty_from_the_current_field(page):
    open_security(page)
    page.eval("document.querySelector('#security-current-password').focus();")
    page.key("Enter", "Enter", 13, "\r")                         # Both empty; focus is already in the first field.
    page.wait_for("document.querySelector('#security-current-password-error').textContent")


def test_each_password_field_is_announced_in_its_own_live_region(page):
    open_security(page)
    regions = live_regions(page)
    assert [r["id"] for r in regions] == ["password-announcement-current", "password-announcement-next",
                                          "password-announcement-notice"], regions
    for r in regions:
        assert r["role"] == "status" and r["live"] in (None, "polite") and r["atomic"] in (None, "true"), r
        assert r["text"] == "", r                                  # Present and empty before anything is said.


def test_two_errors_said_together_are_two_separate_announcements(page):
    open_security(page)
    listen(page)
    page.eval("document.querySelector('#security-current-password').focus();")
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("document.querySelector('#security-current-password-error').textContent")
    assert announced(page) == [("password-announcement-current", CURRENT_EMPTY),
                               ("password-announcement-next", NEXT_EMPTY)]


def test_a_changed_error_is_announced_without_the_other_fields_error(page):
    both_empty_from_the_current_field(page)
    settle(page)
    listen(page)
    type_at_end(page, NEW_FIELD, "a")                            # "Enter a password." becomes the length problem.
    assert announced(page) == [("password-announcement-next", "New password: " + LENGTH_PROBLEM)]
    type_at_end(page, NEW_FIELD, "b")                            # Still too short: the same error, nothing new to say.
    assert announced(page) == []
    state = password_form(page)
    assert state["current"]["error"] == "Enter your current password." and state["current"]["invalid"] == "true"


def test_a_resolved_error_is_removed_and_not_announced(page):
    both_empty_from_the_current_field(page)
    settle(page)
    listen(page)
    type_at_end(page, CURRENT_FIELD, "n")                        # The current password's error resolves.
    assert announced(page) == []
    regions = {r["id"]: r["text"] for r in live_regions(page)}
    assert regions == {"password-announcement-current": "", "password-announcement-next": NEXT_EMPTY,
                       "password-announcement-notice": ""}, regions
    type_at_end(page, NEW_FIELD, "twelve chars")                 # 12 characters: the new password's error resolves.
    assert announced(page) == []
    assert all(r["text"] == "" for r in live_regions(page))
    state = password_form(page)
    assert valid_field(state["current"]) and valid_field(state["next"])


def test_the_same_error_said_again_after_a_submission_is_announced_again(page):
    both_empty_from_the_current_field(page)
    settle(page)
    listen(page)
    page.key("Enter", "Enter", 13, "\r")                         # Submitted again unchanged: both said once more.
    assert announced(page) == [("password-announcement-current", CURRENT_EMPTY),
                               ("password-announcement-next", NEXT_EMPTY)]


# --- An unchanged password (owner, 2026-12-06) -------------------------------------------------------------------------
# A new password identical to the current one was accepted. Synthetic values throughout.

UNCHANGED = "Your new password must be different from your current password."
UNCHANGED_SAID = "New password: " + UNCHANGED
UNCHANGED_ANSWER = (422, {"error": "password_unchanged"}, {})


def a_matching_password_shown(page, how="typing"):
    open_security(page)
    type_at_end(page, CURRENT_FIELD, PASSWORD)
    listen(page)
    enter(page, NEW_FIELD, PASSWORD, how)
    settle(page)
    state = password_form(page)
    assert state["next"]["invalid"] == "true" and state["next"]["error"] == UNCHANGED, state["next"]
    assert valid_field(state["current"]), state["current"]
    assert announced(page) == [("password-announcement-next", UNCHANGED_SAID)]
    return state


@pytest.mark.parametrize("how", ["typing", "paste", "autofill"])
def test_matching_passwords_are_refused_while_editing_and_never_submitted(page, how):
    state = a_matching_password_shown(page, how)
    assert state["next"]["described"][-1] == "security-new-password-error" and state["next"]["type"] == "password"
    assert state["next"]["attr"] is None                         # The value never becomes an attribute.
    submit_password_change(page)
    settle(page)
    state = password_form(page)
    assert state["next"]["error"] == UNCHANGED and state["active"] == "security-new-password"
    assert api_calls(page, "/api/account/password") == [] and page.site.api.password == PASSWORD


def test_no_matching_error_until_both_fields_hold_values(page):
    open_security(page)
    listen(page)
    type_at_end(page, NEW_FIELD, PASSWORD)                       # The current password is still empty.
    settle(page)
    state = password_form(page)
    assert valid_field(state["next"]) and valid_field(state["current"]) and announced(page) == []
    type_at_end(page, CURRENT_FIELD, PASSWORD)                   # Now both hold the same value.
    settle(page)
    state = password_form(page)
    assert state["next"]["error"] == UNCHANGED and valid_field(state["current"])
    assert state["active"] == "security-current-password"        # Focus stays where the customer types.
    assert announced(page) == [("password-announcement-next", UNCHANGED_SAID)]


def test_correcting_the_new_password_clears_the_matching_error_and_the_change_succeeds(page):
    a_matching_password_shown(page)
    type_at_end(page, NEW_FIELD, " but longer")
    settle(page)
    state = password_form(page)
    assert valid_field(state["next"]) and valid_field(state["current"]), state
    assert announced(page) == []                                 # A resolved error is removed, not announced.
    backspace(page, NEW_FIELD, len(" but longer"))               # Matching again: refused and said again.
    settle(page)
    assert password_form(page)["next"]["error"] == UNCHANGED
    assert announced(page) == [("password-announcement-next", UNCHANGED_SAID)]
    replace_value(page, NEW_FIELD, NEW_PASSWORD, "paste")
    settle(page)
    assert valid_field(password_form(page)["next"])
    submit_password_change(page)
    page.wait_for("document.querySelector('[data-testid=\"password-section\"] [data-testid=\"account-notice\"]')"
                  ".textContent.startsWith('Your password was changed')")
    assert api_calls(page, "/api/account/password")[-1]["body"] == {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    assert page.site.api.password == NEW_PASSWORD


def test_correcting_the_current_password_clears_the_matching_error(page):
    a_matching_password_shown(page)
    backspace(page, CURRENT_FIELD)
    settle(page)
    state = password_form(page)
    assert valid_field(state["next"]) and valid_field(state["current"]), state
    assert announced(page) == []
    type_at_end(page, CURRENT_FIELD, PASSWORD[-1])               # Matching again.
    settle(page)
    assert password_form(page)["next"]["error"] == UNCHANGED
    assert announced(page) == [("password-announcement-next", UNCHANGED_SAID)]
    assert api_calls(page, "/api/account/password") == []


def test_clearing_the_match_keeps_the_length_rule_once_it_applies(page):
    a_length_problem_shown(page)                                 # Current = PASSWORD; the length is now rechecked.
    replace_value(page, NEW_FIELD, PASSWORD, "paste")
    settle(page)
    assert password_form(page)["next"]["error"] == UNCHANGED
    replace_value(page, NEW_FIELD, "nine char", "paste")         # Different, but too short: the length rule applies.
    settle(page)
    state = password_form(page)
    assert state["next"]["error"] == LENGTH_PROBLEM and state["next"]["invalid"] == "true"
    replace_value(page, NEW_FIELD, NEW_PASSWORD, "paste")
    settle(page)
    assert valid_field(password_form(page)["next"])
    assert api_calls(page, "/api/account/password") == []


def test_the_servers_unchanged_answer_marks_the_new_password(page):
    open_security(page)
    page.site.api.override("POST", "/api/account/password", *UNCHANGED_ANSWER)
    type_at_end(page, CURRENT_FIELD, PASSWORD)
    type_at_end(page, NEW_FIELD, NEW_PASSWORD)
    page.eval("document.querySelector('#security-current-password').focus();")
    page.key("Enter", "Enter", 13, "\r")
    page.wait_for("document.querySelector('#security-new-password-error').textContent === " + json.dumps(UNCHANGED))
    settle(page)
    state = password_form(page)
    assert state["next"]["invalid"] == "true" and valid_field(state["current"]) and state["notice"] is None
    assert state["active"] == "security-new-password"            # Focus moves to the field, which reads its error.
    assert page.site.api.password == PASSWORD
    type_at_end(page, NEW_FIELD, "!")                            # Editing clears it like any other error.
    settle(page)
    assert valid_field(password_form(page)["next"])


@pytest.mark.parametrize("edited", [CURRENT_FIELD, NEW_FIELD])
def test_a_late_unchanged_answer_never_marks_a_field_edited_meanwhile(page, edited):
    gate = held_password_change(page, UNCHANGED_ANSWER, current=PASSWORD)
    type_at_end(page, edited, "!")
    release_password_change(page, gate)
    state = password_form(page)
    assert valid_field(state["next"]) and valid_field(state["current"]), state
    assert state["notice"] and state["notice"].startswith(NOT_CHANGED) and UNCHANGED in state["notice"], state["notice"]
    assert state["active"] == edited.lstrip("#")
    assert page.site.api.password == PASSWORD

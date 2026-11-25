"""Phase 4C.2 account-request ownership: the expected-account contract, in legacy (session-table) mode.

A request may name the account it expects in X-Kalillac-Account. The server compares it with the account of the
session the request presents, when it resolves that session, and refuses a different (or unreadable) expectation
with 409 {"error": "account_changed"} before doing anything. Without the header nothing changes. The header never
grants anything: the cookie still authenticates and ownership checks are unchanged.

Real routers (account, email verification, billing, files) on SQLite, with two synthetic accounts A and B, each
signed in with its own session. The V1 mode is tested on disposable PostgreSQL in test_expected_account_postgres.py.
"""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from account_test_db import make_session_factory, make_sqlite_engine
from kalillac_accounts.expected_account import (ACCOUNT_CHANGED, UNREADABLE, ExpectedAccountMiddleware,
                                                expected_account, expected_from_headers, refuse_unexpected_account)
from kalillac_accounts.auth import RequestRejected
from kalillac_billing.router import build_billing_router
from kalillac_db.models import AccountSession, Base
from kalillac_db.models.account_profile import AccountProfile
from kalillac_files.account_access import build_authenticator
from kalillac_files.router import build_files_router
from kalillac_files.store import FileStore
from test_billing import CONFIG, FakeGateway
from verification_test_support import (COOKIE, FakeVerificationEmail, SETTINGS, add_session, add_user, application)

HEADER = "X-Kalillac-Account"


# --- the header itself -----------------------------------------------------------------------------------------
def test_the_header_names_one_account_or_cannot_be_read():
    one = str(uuid.uuid4())
    assert expected_from_headers([]) is None
    assert expected_from_headers([(b"accept", b"application/json")]) is None
    assert expected_from_headers([(b"x-kalillac-account", one.encode())]) == one
    assert expected_from_headers([(b"X-Kalillac-Account", one.encode())]) == one          # Names are case-free.
    for raw in (one.upper(), one[:-1], one + " ", " " + one, "", "not-an-account", one.replace("-", "")):
        assert expected_from_headers([(b"x-kalillac-account", raw.encode())]) is UNREADABLE, raw
    twice = [(b"x-kalillac-account", one.encode()), (b"X-Kalillac-Account", one.encode())]
    assert expected_from_headers(twice) is UNREADABLE                                     # Sent twice: unreadable.


def test_the_expectation_lasts_for_its_own_request_only():
    seen = []

    async def app(scope, receive, send):
        if scope["type"] != "http":           # The test client's lifespan messages pass through untouched.
            return
        seen.append(expected_account())
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    one, other = str(uuid.uuid4()), str(uuid.uuid4())
    client = TestClient(ExpectedAccountMiddleware(app))            # No lifespan: the app answers HTTP only.
    client.get("/", headers={HEADER: one})
    client.get("/")
    client.get("/", headers={HEADER: other})
    assert seen == [one, None, other]
    assert expected_account() is None


def test_only_another_or_an_unreadable_account_is_refused():
    from kalillac_accounts import expected_account as module
    mine = uuid.uuid4()
    for expected, refused in ((None, False), (str(mine), False), (str(uuid.uuid4()), True), (UNREADABLE, True)):
        token = module._expected.set(expected)
        try:
            if refused:
                with pytest.raises(RequestRejected) as raised:
                    refuse_unexpected_account(mine)
                assert (raised.value.status, raised.value.code) == (409, ACCOUNT_CHANGED)
            else:
                refuse_unexpected_account(mine)
        finally:
            module._expected.reset(token)


# --- the routes (legacy mode) ----------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    db = make_session_factory(engine)
    email = FakeVerificationEmail()
    stripe = FakeGateway()
    store = FileStore(tmp_path / "files")
    authenticate = build_authenticator(settings=SETTINGS, session_factory=lambda: db)
    app = application(db, email, extra_routers=[
        build_billing_router(config=CONFIG, settings=SETTINGS, gateway=stripe, session_factory=lambda: db),
        build_files_router(store=store, authenticate=authenticate, call_model=lambda items: {"output": ""}),
    ])
    app.add_middleware(ExpectedAccountMiddleware)
    # A and B verified (stored files need a verified address while verification is on); C not yet verified.
    a = add_user(db, "a@example.test", verified_at=datetime.now(timezone.utc))
    b = add_user(db, "b@example.test", verified_at=datetime.now(timezone.utc))
    c = add_user(db, "c@example.test")
    w = type("World", (), {})()
    w.db, w.email, w.stripe, w.store, w.a, w.b, w.c = db, email, stripe, store, a, b, c
    w.a_cookie, w.b_cookie, w.c_cookie = add_session(db, a), add_session(db, b), add_session(db, c)
    w.a_file = store.put(str(a), b"A's synthetic file", "a-notes.txt", "text/plain", "uploaded").file_id
    with TestClient(app, base_url="https://testserver") as client:
        w.client = client
        yield w
    engine.dispose()


def call(w, method, path, cookie, expected=None, **kwargs):
    headers = {"Cookie": f"{COOKIE}={cookie}", **kwargs.pop("headers", {})}
    if expected is not None:
        headers[HEADER] = expected
    w.client.cookies.clear()
    return w.client.request(method, path, headers=headers, **kwargs)


def refused(response):
    assert (response.status_code, response.json()) == (409, {"error": ACCOUNT_CHANGED}), response.text
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers                 # The session and its cookie are left alone.


READS = [("GET", "/api/account/entitlements"), ("GET", "/api/account/billing"), ("GET", "/api/files"),
         ("GET", "/api/account/profile/suggestion")]


@pytest.mark.parametrize("method,path", READS)
def test_a_read_expecting_another_account_is_refused_and_reads_nothing(world, method, path):
    w = world
    refused(call(w, method, path, w.a_cookie, expected=str(w.b)))
    refused(call(w, method, path, w.a_cookie, expected="not-an-account"))


@pytest.mark.parametrize("method,path", READS)
def test_the_same_account_or_no_header_reads_as_before(world, method, path):
    w = world
    expected = call(w, method, path, w.a_cookie)
    same = call(w, method, path, w.a_cookie, expected=str(w.a))
    assert expected.status_code == same.status_code == 200, (expected.text, same.text)
    if path != "/api/account/profile/suggestion":               # A suggestion is generated afresh each time.
        assert same.json() == expected.json()


def test_the_files_of_the_expected_account_only(world):
    """A's file list for A's page; B's session, presented by a page that shows A, gets nothing."""
    w = world
    listed = call(w, "GET", "/api/files", w.a_cookie, expected=str(w.a)).json()["files"]
    assert [f["filename"] for f in listed] == ["a-notes.txt"]
    refused(call(w, "GET", "/api/files", w.b_cookie, expected=str(w.a)))
    assert call(w, "GET", "/api/files", w.b_cookie, expected=str(w.b)).json()["files"] == []


def test_a_deletion_expecting_another_account_deletes_nothing(world):
    w = world
    refused(call(w, "DELETE", f"/api/files/{w.a_file}", w.a_cookie, expected=str(w.b)))
    assert [r.file_id for r in w.store.list(str(w.a), True)] == [w.a_file]
    response = call(w, "DELETE", f"/api/files/{w.a_file}", w.a_cookie, expected=str(w.a))
    assert (response.status_code, response.json()) == (200, {"deleted": True})
    assert w.store.list(str(w.a), True) == []


def profile_name(w, account):
    with w.db() as session:
        return session.execute(select(AccountProfile.display_name).where(AccountProfile.user_id == account)
                               ).scalar_one_or_none()


def test_a_profile_save_expecting_another_account_saves_nothing(world):
    w = world
    before = profile_name(w, w.a)
    refused(call(w, "PUT", "/api/account/profile", w.a_cookie, expected=str(w.b), json={"display_name": "Changed"}))
    assert profile_name(w, w.a) == before and profile_name(w, w.b) is None
    saved = call(w, "PUT", "/api/account/profile", w.a_cookie, expected=str(w.a), json={"display_name": "Changed"})
    assert (saved.status_code, saved.json()) == (200, {"profile": {"display_name": "Changed"}})


def test_a_verification_request_expecting_another_account_sends_nothing(world):
    w = world
    refused(call(w, "POST", "/api/account/email-verification/request", w.c_cookie, expected=str(w.b), json={},
                 headers={"cf-connecting-ip": "192.0.2.10"}))
    assert w.email.sent == []
    sent = call(w, "POST", "/api/account/email-verification/request", w.c_cookie, expected=str(w.c), json={},
                headers={"cf-connecting-ip": "192.0.2.11"})
    assert sent.status_code == 202 and len(w.email.sent) == 1     # The account it expects gets its email.


@pytest.mark.parametrize("path", ["/api/account/billing/checkout", "/api/account/billing/portal"])
def test_billing_actions_expecting_another_account_reach_no_payment_provider(world, path):
    w = world
    before = repr(vars(w.stripe))
    refused(call(w, "POST", path, w.a_cookie, expected=str(w.b)))
    assert repr(vars(w.stripe)) == before                       # Stripe was not called.


def live_sessions(w, account):
    with w.db() as session:
        return session.execute(select(AccountSession.id).where(AccountSession.user_id == account,
                                                               AccountSession.revoked_at.is_(None))).all()


def test_signing_out_expecting_another_account_ends_nothing(world):
    """A page that shows B cannot end A's session (the browser now holds A's cookie); the page asks again instead."""
    w = world
    refused(call(w, "POST", "/api/account/logout", w.a_cookie, expected=str(w.b)))
    assert len(live_sessions(w, w.a)) == 1
    out = call(w, "POST", "/api/account/logout", w.a_cookie, expected=str(w.a))
    assert out.status_code == 200 and "Max-Age=0" in out.headers["set-cookie"]
    assert live_sessions(w, w.a) == []
    # Without the header, sign-out is exactly as before (also for a session that has already ended).
    assert call(w, "POST", "/api/account/logout", w.b_cookie).status_code == 200
    assert live_sessions(w, w.b) == []


def test_the_header_grants_nothing(world):
    """Naming an account is not authentication: no cookie, or an ended session, is still not signed in."""
    w = world
    for method, path in READS + [("DELETE", f"/api/files/{w.a_file}")]:
        w.client.cookies.clear()
        response = w.client.request(method, path, headers={HEADER: str(w.a)})
        assert response.status_code == 401, (path, response.status_code)
    assert [r.file_id for r in w.store.list(str(w.a), True)] == [w.a_file]

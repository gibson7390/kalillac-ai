"""Phase 4C.2 account-request ownership: the expected-account contract in V1 mode, on disposable PostgreSQL 16.

The fixture is test_v1_login_postgres's (the real account router in V1 mode, V1-01's authorized read as the runtime
role R, the authorities as S), with the billing and files routers added in V1 mode and the ExpectedAccountMiddleware
in front, as the application installs it. Two synthetic, verified accounts A and B, each signed in through HTTP.

Every request below presents A's session cookie. One that expects B (or names no readable account) must be refused
with 409 account_changed before anything is authorized, read or changed: the statement-level write recorder of
test_v1_account_routes_postgres shows no write at all, A's sessions, password, deletion state and display name are
unchanged, and no payment provider is called. The same request expecting A, or without the header, behaves as
before. The header grants nothing: without a session it is still 401. Every password and token is synthetic."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from kalillac_accounts.expected_account import ACCOUNT_CHANGED, ExpectedAccountMiddleware
from kalillac_accounts.router import build_account_router
from kalillac_billing.router import build_billing_router
from kalillac_files.account_access import build_authenticator
from kalillac_files.router import build_files_router
from kalillac_files.store import FileStore
from test_billing import CONFIG, FakeGateway
from test_v1_account_routes_postgres import NEW_PASSWORD, account, digest, sessions, writes  # noqa: F401
from test_v1_login_postgres import COOKIE, PASSWORD, SETTINGS, customer, signed_in, world  # noqa: F401
from test_v1_revocation_postgres import admin_sql

HEADER = "X-Kalillac-Account"


@pytest.fixture
def pair(writes, tmp_path):  # noqa: F811 (the imported fixture)
    w = writes
    w.a, a_email = customer(w)
    w.b, b_email = customer(w)
    w.a_cookie, w.b_cookie = signed_in(w, a_email), signed_in(w, b_email)
    w.stripe = FakeGateway()
    w.store = FileStore(tmp_path / "files")
    w.a_file = w.store.put(str(w.a), b"A's synthetic file", "a-notes.txt", "text/plain", "uploaded").file_id
    api = FastAPI()
    api.include_router(build_account_router(lambda: w.runtime_factory, SETTINGS, v1_security=w.security,
                                            v1_authority=w.authority))
    api.include_router(build_billing_router(config=CONFIG, settings=SETTINGS, gateway=w.stripe,
                                            session_factory=lambda: w.runtime_factory, v1_security=w.security,
                                            closure_state=api.state))
    api.include_router(build_files_router(store=w.store, call_model=lambda items: {"output": ""},
                                          authenticate=build_authenticator(settings=SETTINGS,
                                                                           v1_security=w.security)))
    api.add_middleware(ExpectedAccountMiddleware)
    with TestClient(api, base_url="https://testserver") as client:
        w.client = client
        w.clear_writes()
        yield w


def call(w, method, path, cookie, expected=None, **kwargs):
    headers = {"Cookie": f"{COOKIE}={cookie}"} if cookie else {}
    if expected is not None:
        headers[HEADER] = expected
    w.client.cookies.clear()
    return w.client.request(method, path, headers=headers, **kwargs)


def display_name(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT display_name FROM kalillac.account_profiles WHERE user_id = :u"), {"u": user})


def snapshot(w):
    """What a refused request must leave exactly as it was."""
    return {"sessions": sessions(w, w.a), "account": tuple(account(w, w.a)), "name": display_name(w, w.a),
            "files": [r.file_id for r in w.store.list(str(w.a), True)], "stripe": repr(vars(w.stripe))}


def refused(w, response, before):
    assert (response.status_code, response.json()) == (409, {"error": ACCOUNT_CHANGED}), response.text
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers                         # The cookie is not cleared.
    assert w.recorded() == []                                           # Nothing was written, by any role.
    assert snapshot(w) == before


REQUESTS = [
    ("GET", "/api/account/entitlements", None),
    ("GET", "/api/account/security", None),
    ("GET", "/api/account/profile/suggestion", None),
    ("GET", "/api/account/billing", None),
    ("GET", "/api/files", None),
    ("DELETE", "/api/files/{file}", None),
    ("PUT", "/api/account/profile", {"display_name": "Changed By A Stale Page"}),
    ("POST", "/api/account/sessions/revoke-others", {}),
    ("POST", "/api/account/sessions/revoke-all", {}),
    ("POST", "/api/account/password", {"current_password": PASSWORD, "new_password": NEW_PASSWORD}),
    ("POST", "/api/account/deletion-request", {"current_password": PASSWORD}),
    ("POST", "/api/account/billing/checkout", None),
    ("POST", "/api/account/billing/portal", None),
    ("POST", "/api/account/logout", None),
]


@pytest.mark.parametrize("method,path,body", REQUESTS, ids=[f"{m} {p}" for m, p, _ in REQUESTS])
@pytest.mark.parametrize("expected", ["the-other-account", "unreadable"])
def test_a_request_expecting_another_account_is_refused_before_anything_happens(pair, method, path, body, expected):
    w = pair
    before = snapshot(w)
    value = str(w.b) if expected == "the-other-account" else str(w.a).upper()
    kwargs = {"json": body} if body is not None else {}
    response = call(w, method, path.format(file=w.a_file), w.a_cookie, expected=value, **kwargs)
    refused(w, response, before)


READS = [("GET", "/api/account/entitlements"), ("GET", "/api/account/security"), ("GET", "/api/account/billing"),
         ("GET", "/api/files")]


@pytest.mark.parametrize("method,path", READS)
def test_the_same_account_or_no_header_answers_as_before(pair, method, path):
    w = pair
    without = call(w, method, path, w.a_cookie)
    same = call(w, method, path, w.a_cookie, expected=str(w.a))
    assert without.status_code == same.status_code == 200, (without.text, same.text)
    assert same.json() == without.json()
    assert w.recorded() == []


def test_a_stale_page_never_receives_or_deletes_the_other_accounts_files(pair):
    """The acceptance review's case: the browser now holds B's session, the page still shows A. Its file list and
    its Delete expect A: both are refused, so neither B's files nor B's deletion reach A's page."""
    w = pair
    b_file = w.store.put(str(w.b), b"B's synthetic file", "b-notes.txt", "text/plain", "uploaded").file_id
    before = snapshot(w)
    refused(w, call(w, "GET", "/api/files", w.b_cookie, expected=str(w.a)), before)
    refused(w, call(w, "DELETE", f"/api/files/{b_file}", w.b_cookie, expected=str(w.a)), before)
    assert [r.file_id for r in w.store.list(str(w.b), True)] == [b_file]
    # For the account it expects, the page's request works as before.
    listed = call(w, "GET", "/api/files", w.b_cookie, expected=str(w.b)).json()["files"]
    assert [f["filename"] for f in listed] == ["b-notes.txt"]
    deleted = call(w, "DELETE", f"/api/files/{b_file}", w.b_cookie, expected=str(w.b))
    assert (deleted.status_code, deleted.json()) == (200, {"deleted": True})


def test_the_same_account_still_changes_what_it_asks_to(pair):
    w = pair
    saved = call(w, "PUT", "/api/account/profile", w.a_cookie, expected=str(w.a), json={"display_name": "Synthetic A"})
    assert (saved.status_code, saved.json()) == (200, {"profile": {"display_name": "Synthetic A"}})
    assert display_name(w, w.a) == "Synthetic A"
    w.clear_writes()
    second = signed_in(w, account_email(w, w.a))
    revoked = call(w, "POST", "/api/account/sessions/revoke-others", w.a_cookie, expected=str(w.a), json={})
    assert revoked.status_code == 200
    assert sessions(w, w.a)[digest(second)] is True and sessions(w, w.a)[digest(w.a_cookie)] is False
    out = call(w, "POST", "/api/account/logout", w.a_cookie, expected=str(w.a))
    assert out.status_code == 200 and "Max-Age=0" in out.headers["set-cookie"]
    assert sessions(w, w.a)[digest(w.a_cookie)] is True


def account_email(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT email FROM kalillac.users WHERE id = :u"), {"u": user})


def test_the_header_grants_nothing(pair):
    """Naming an account is not authentication: without a session cookie, or with an ended one, still 401."""
    w = pair
    for method, path in READS + [("DELETE", f"/api/files/{w.a_file}")]:
        response = call(w, method, path, None, expected=str(w.a))
        assert response.status_code == 401, (path, response.status_code, response.text)
    ended = signed_in(w, account_email(w, w.a))
    assert call(w, "POST", "/api/account/logout", ended).status_code == 200
    for method, path in READS:
        assert call(w, method, path, ended, expected=str(w.a)).status_code == 401, path
    assert [r.file_id for r in w.store.list(str(w.a), True)] == [w.a_file]


def test_an_account_v1_does_not_authorize_stays_unauthorized_whatever_it_names(pair):
    """The expectation adds a refusal only. An inactive account's session is refused exactly as without the header
    (auth.authorize_original_identity: 401 not_authenticated), even when the page names that very account."""
    w = pair
    admin_sql(w, "UPDATE kalillac.users SET is_active = false WHERE id = :u", u=w.a)
    without = call(w, "GET", "/api/account/entitlements", w.a_cookie)
    named = call(w, "GET", "/api/account/entitlements", w.a_cookie, expected=str(w.a))
    assert (named.status_code, named.json()) == (without.status_code, without.json()) == (401, {"error": "not_authenticated"})

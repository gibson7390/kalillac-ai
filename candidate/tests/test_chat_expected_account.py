"""Phase 4C.2 chat account binding: the expected-account contract (X-Kalillac-Account) on the chat's routes.

The chat names the account it shows with every account-associated request (an account id), or that it shows none
("anonymous", owner-approved 2026-11-25). The server must:

* refuse another account, or a live session when none was expected, with 409 account_changed BEFORE any quota,
  usage, provider, file or Space work (nothing counted, nothing sent to a provider, nothing saved);
* never serve a request that expects an account anonymously instead (no session: 401), nor treat a mismatch as
  anonymous or free (the usage meter and paid access re-raise it);
* behave exactly as before without the header (and for "anonymous" without a session);
* never grant anything because of the header.

Legacy account mode runs on the usage-enforcement foundation (SQLite, a scripted provider); V1 mode replaces V1-01's
read by a fake that follows its order (identity, then the expectation, then the work). The real V1 read is exercised
on PostgreSQL in test_chat_expected_account_postgres.py. Every account and token is synthetic."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import asyncio
from types import SimpleNamespace
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app_fastapi_candidate as app
from kalillac_accounts.auth import RequestRejected
from kalillac_accounts.entitlements import PAID
from kalillac_accounts.expected_account import (ACCOUNT_CHANGED, ANONYMOUS, UNREADABLE, ExpectedAccountMiddleware,
                                                _expected, expected_from_headers, expects_an_account,
                                                refuse_unexpected_account)
from kalillac_accounts.paid_access import VerifiedAccount, verified_account
from kalillac_accounts.usage import UsageMeter, _v1_account_id
from kalillac_accounts.v1_security import V1SecurityUnavailable
from kalillac_db.models import AccountUsageDaily
from spaces_test_support import build_app, headers as space_headers, make_world
from test_reasoning_modes import enabled  # noqa: F401  (fixture)
from test_usage_enforcement import MESSAGE, REPLY, SETTINGS, TOKEN, foundation  # noqa: F401

HEADER = "X-Kalillac-Account"


# --- the header itself -------------------------------------------------------------------------------------------

def test_anonymous_is_its_own_exact_value():
    assert expected_from_headers([(b"x-kalillac-account", b"anonymous")]) is ANONYMOUS
    for raw in (b"Anonymous", b"anonymous ", b"none", b""):
        assert expected_from_headers([(b"x-kalillac-account", raw)]) is UNREADABLE, raw
    assert expected_from_headers([(b"x-kalillac-account", b"anonymous")] * 2) is UNREADABLE


def test_anonymous_refuses_any_live_session_and_expects_no_account():
    token = _expected.set(ANONYMOUS)
    try:
        assert expects_an_account() is False
        with pytest.raises(RequestRejected) as refused:
            refuse_unexpected_account(uuid.uuid4())
        assert (refused.value.status, refused.value.code) == (409, ACCOUNT_CHANGED)
    finally:
        _expected.reset(token)
    for value, expects in ((None, False), (str(uuid.uuid4()), True), (UNREADABLE, True)):
        token = _expected.set(value)
        try:
            assert expects_an_account() is expects, value
        finally:
            _expected.reset(token)


# --- /api/chat, legacy account mode --------------------------------------------------------------------------------

@pytest.fixture
def legacy_chat(foundation, monkeypatch):
    """The foundation's legacy accounts (quota and meter on its SQLite database) behind the expected-account
    middleware, as the application installs it."""
    import kalillac_db.engine as engine
    monkeypatch.setattr(app, "_account_settings", SETTINGS, raising=False)
    monkeypatch.setattr(app, "_v1_account_security", None)
    monkeypatch.setattr(engine, "get_session_factory", lambda: foundation["factory"])
    monkeypatch.setattr(app, "_expectation_clock", lambda: foundation["now"])
    with TestClient(ExpectedAccountMiddleware(app.api)) as client:
        yield foundation, client


def send(client, expected=None, token=TOKEN, path="/api/chat", body=None):
    headers = {"Cookie": f"{SETTINGS.cookie_name}={token}"} if token else {}
    if expected is not None:
        headers[HEADER] = expected
    return client.post(path, json=body or {"message": MESSAGE}, headers=headers)


def usage_rows(data):
    with data["factory"]() as session:
        return session.scalar(select(func.count()).select_from(AccountUsageDaily))


@pytest.mark.parametrize("expected", ["another-account", "anonymous", "unreadable"])
def test_legacy_a_mismatched_chat_is_refused_before_any_work(legacy_chat, expected):
    data, client = legacy_chat
    value = {"another-account": str(uuid.uuid4()), "anonymous": "anonymous", "unreadable": "x"}[expected]
    response = send(client, value)
    assert (response.status_code, response.json()) == (409, {"error": ACCOUNT_CHANGED})
    assert response.headers["cache-control"] == "no-store"
    assert data["calls"] == [] and usage_rows(data) == 0          # No provider call, nothing counted.
    assert "set-cookie" not in response.headers


def test_legacy_the_same_account_or_no_header_chats_as_before(legacy_chat):
    data, client = legacy_chat
    named = send(client, str(data["user_id"]))
    assert named.status_code == 200 and named.json()["reply"] == REPLY
    assert usage_rows(data) == 1


@pytest.mark.parametrize("expected", ["an-account", "unreadable"])
def test_legacy_a_request_expecting_an_account_never_runs_anonymously(legacy_chat, expected):
    data, client = legacy_chat
    response = send(client, str(data["user_id"]) if expected == "an-account" else "x", token=None)
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    assert data["calls"] == [] and usage_rows(data) == 0


def test_legacy_anonymous_without_a_session_is_anonymous_as_before(legacy_chat):
    data, client = legacy_chat
    response = send(client, "anonymous", token=None)
    assert response.status_code == 200 and response.json()["reply"] == REPLY
    assert usage_rows(data) == 0                                    # Anonymous: no account counted.


def test_legacy_the_header_grants_nothing(legacy_chat):
    data, client = legacy_chat
    response = send(client, str(data["user_id"]), token="not-a-live-session")
    assert response.status_code == 401 and data["calls"] == [] and usage_rows(data) == 0


# --- /api/chat, V1 mode (V1-01's read replaced by a fake that follows its order) ---------------------------------

class V1Read:
    """V1AccountSecurity.read_async's order: the session's identity, then the expectation, then the work."""

    def __init__(self, account_id, raises=None):
        self.account_id, self.raises, self.calls = account_id, raises, 0

    async def read_async(self, token_hash, work, with_identity=False, authorize=True):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        refuse_unexpected_account(self.account_id)
        return VerifiedAccount(self.account_id, PAID)


@pytest.fixture
def v1_chat(legacy_chat, monkeypatch):
    data, client = legacy_chat
    security = V1Read(data["user_id"])
    monkeypatch.setattr(app, "_v1_account_security", security)
    return data, client, security


@pytest.mark.parametrize("expected", ["another-account", "anonymous"])
def test_v1_a_mismatch_is_refused_not_treated_as_free_or_anonymous(v1_chat, expected):
    data, client, security = v1_chat
    response = send(client, str(uuid.uuid4()) if expected == "another-account" else "anonymous")
    assert (response.status_code, response.json()) == (409, {"error": ACCOUNT_CHANGED})
    assert security.calls == 1 and data["calls"] == [] and usage_rows(data) == 0


def test_v1_the_same_account_chats(v1_chat):
    data, client, security = v1_chat
    response = send(client, str(data["user_id"]))
    assert response.status_code == 200 and response.json()["reply"] == REPLY


@pytest.mark.parametrize("raises,status,code", [
    (RequestRejected(401, "not_authenticated"), 401, "not_authenticated"),
    (RequestRejected(403, "account_unavailable"), 403, "account_unavailable"),
    (V1SecurityUnavailable(), 503, "account_unavailable"),
])
def test_v1_a_request_expecting_an_account_is_refused_when_v1_cannot_confirm_it(v1_chat, raises, status, code):
    data, client, security = v1_chat
    security.raises = raises
    response = send(client, str(data["user_id"]))
    assert (response.status_code, response.json()) == (status, {"error": code})
    assert data["calls"] == [] and usage_rows(data) == 0


def test_v1_no_session_with_an_expected_account_reads_nothing_and_runs_nothing(v1_chat):
    data, client, security = v1_chat
    response = send(client, str(data["user_id"]), token=None)
    assert response.status_code == 401 and security.calls == 0 and data["calls"] == []


def test_v1_without_the_header_a_refusal_is_still_only_not_paid(v1_chat):
    data, client, security = v1_chat
    security.raises = RequestRejected(401, "not_authenticated")
    response = send(client)
    assert response.status_code == 200                              # As before: the legacy quota decides.


# --- /api/chat/reasoning-modes ---------------------------------------------------------------------------------

def test_reasoning_modes_refuse_a_mismatch_in_both_modes(legacy_chat, v1_chat, enabled):
    data, client, security = v1_chat
    other = {"Cookie": f"{SETTINGS.cookie_name}={TOKEN}", HEADER: str(uuid.uuid4())}
    assert client.get("/api/chat/reasoning-modes", headers=other).status_code == 409
    same = {"Cookie": f"{SETTINGS.cookie_name}={TOKEN}", HEADER: str(data["user_id"])}
    assert client.get("/api/chat/reasoning-modes", headers=same).status_code == 200
    app._v1_account_security = None                                   # Legacy (monkeypatch restores it).
    assert client.get("/api/chat/reasoning-modes", headers=other).status_code == 409
    assert client.get("/api/chat/reasoning-modes", headers=same).status_code == 200


# --- the usage meter and paid access never downgrade a mismatch ---------------------------------------------------

def run_expecting(value, coroutine_factory):
    async def run():
        token = _expected.set(value)
        try:
            return await coroutine_factory()
        finally:
            _expected.reset(token)
    return asyncio.run(run())


def test_the_meters_v1_account_raises_on_a_mismatch_and_is_anonymous_only_for_other_refusals():
    account = uuid.uuid4()

    class Read:
        def __init__(self, raises):
            self.raises = raises

        async def read_async(self, token_hash, work, **kwargs):
            if self.raises:
                raise self.raises
            return account

    with pytest.raises(RequestRejected) as refused:
        run_expecting(str(uuid.uuid4()), lambda: _v1_account_id(Read(RequestRejected(409, ACCOUNT_CHANGED)), "d"))
    assert refused.value.code == ACCOUNT_CHANGED
    assert run_expecting(None, lambda: _v1_account_id(Read(RequestRejected(401, "not_authenticated")), "d")) is None
    assert run_expecting(None, lambda: _v1_account_id(Read(None), "d")) == account


def test_the_meters_legacy_lookup_raises_on_a_mismatch(foundation):
    meter = UsageMeter(session_factory=lambda: foundation["factory"], settings=SETTINGS,
                       clock=lambda: foundation["now"])
    request = SimpleNamespace(cookies={SETTINGS.cookie_name: TOKEN})
    with pytest.raises(RequestRejected):
        run_expecting(str(uuid.uuid4()), lambda: meter.resolve_request_account(request))
    with pytest.raises(RequestRejected):
        run_expecting(ANONYMOUS, lambda: meter.resolve_request_account(request))
    assert run_expecting(str(foundation["user_id"]), lambda: meter.resolve_request_account(request)) \
        == foundation["user_id"]
    assert run_expecting(None, lambda: meter.resolve_request_account(request)) == foundation["user_id"]


def test_paid_access_raises_on_a_mismatch_and_otherwise_keeps_its_old_answers():
    account = uuid.uuid4()
    request = SimpleNamespace(cookies={SETTINGS.cookie_name: TOKEN})
    for value in (str(uuid.uuid4()), ANONYMOUS):
        with pytest.raises(RequestRejected) as refused:
            run_expecting(value, lambda: verified_account(request, V1Read(account), SETTINGS.cookie_name))
        assert refused.value.code == ACCOUNT_CHANGED
    found = run_expecting(str(account), lambda: verified_account(request, V1Read(account), SETTINGS.cookie_name))
    assert found.account_id == account
    refusing = V1Read(account, RequestRejected(401, "not_authenticated"))
    assert run_expecting(None, lambda: verified_account(request, refusing, SETTINGS.cookie_name)) is None
    assert run_expecting(ANONYMOUS, lambda: verified_account(request, refusing, SETTINGS.cookie_name)) is None
    with pytest.raises(RequestRejected):
        run_expecting(str(account), lambda: verified_account(request, refusing, SETTINGS.cookie_name))


def test_an_account_change_raised_inside_the_chat_pipeline_is_answered_409(monkeypatch):
    monkeypatch.setattr(app, "_account_settings", SETTINGS, raising=False)
    assert app._account_changed(RequestRejected(409, ACCOUNT_CHANGED)) is True
    assert app._account_changed(RequestRejected(401, "not_authenticated")) is False
    assert app._account_changed(RuntimeError()) is False


# --- Spaces, legacy account mode ------------------------------------------------------------------------------------

@pytest.fixture
def spaces(tmp_path):
    world = make_world(tmp_path)
    with TestClient(ExpectedAccountMiddleware(build_app(world)), base_url="https://testserver") as client:
        yield world, client
    world.engine.dispose()


def test_legacy_spaces_refuse_another_or_no_account_before_any_work(spaces):
    world, client = spaces
    a, b = str(world.users["a"]), str(world.users["b"])
    assert client.get("/api/spaces", headers=space_headers("a", **{HEADER: a})).status_code == 200
    assert client.get("/api/spaces", headers=space_headers("a")).status_code == 200
    for value in (b, "anonymous", "x"):
        listed = client.get("/api/spaces", headers=space_headers("a", **{HEADER: value}))
        assert (listed.status_code, listed.json()) == (409, {"error": ACCOUNT_CHANGED}), value
        made = client.post("/api/spaces", json={"name": "Not for a", "instructions": ""},
                           headers=space_headers("a", **{HEADER: value}))
        assert made.status_code == 409, value
    from kalillac_db.models import Space
    assert world.count(Space) == 0                                    # Nothing created for a refusal.
    assert client.get("/api/spaces", headers=space_headers(None, **{HEADER: a})).status_code == 401

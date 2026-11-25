"""Phase 4C.2 chat account binding on disposable PostgreSQL 16, V1 mode: the chat's own account resolution points
(the quota reservation, the usage meter's account, paid access) and the chat's file upload, with V1-01's real
authorized read and the runtime login.

A request that names another account than its session's, or "anonymous" while presenting a live session, is refused
with 409 account_changed: no slot is reserved, nothing is metered as anonymous or free, no file is stored. The same
account, or no header, behaves as before. The header grants nothing. Every account, password and token is
synthetic."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import asyncio
from types import SimpleNamespace
import uuid

import pytest
from fastapi.testclient import TestClient

from kalillac_accounts.auth import RequestRejected
from kalillac_accounts.expected_account import ACCOUNT_CHANGED, ANONYMOUS, ExpectedAccountMiddleware, _expected
from kalillac_accounts.paid_access import verified_account
from kalillac_accounts.quota import QuotaAccountRefused
from kalillac_accounts.usage import _v1_account_id
from kalillac_accounts.tokens import hash_session_token
from test_v1_billing_usage_quota_postgres import reserve, routes, slots  # noqa: F401
from test_v1_lifecycle_postgres import COOKIE, live  # noqa: F401
from test_v1_transition_postgres import world  # noqa: F401

HEADER = "X-Kalillac-Account"


def expecting(value, function):
    token = _expected.set(value)
    try:
        return function()
    finally:
        _expected.reset(token)


def run_expecting(value, coroutine_factory):
    async def run():
        token = _expected.set(value)
        try:
            return await coroutine_factory()
        finally:
            _expected.reset(token)
    return asyncio.run(run())


@pytest.mark.parametrize("expected", ["another-account", "anonymous"])
def test_the_quota_reserves_nothing_for_a_mismatch(routes, expected):
    w = routes
    value = str(uuid.uuid4()) if expected == "another-account" else ANONYMOUS
    before = slots(w)
    with pytest.raises(QuotaAccountRefused) as refused:
        expecting(value, lambda: reserve(w))
    assert (refused.value.status_code, refused.value.code) == (409, ACCOUNT_CHANGED)
    assert slots(w) == before


def test_the_quota_reserves_for_the_same_account_or_without_the_header(routes):
    w = routes
    assert expecting(str(w.user), lambda: reserve(w)).user_id == w.user
    assert expecting(None, lambda: reserve(w)).user_id == w.user
    assert slots(w) == 2


def test_the_meter_and_paid_access_raise_on_a_mismatch_instead_of_anonymous_or_free(routes):
    w = routes
    digest = hash_session_token(w.cookie)
    request = SimpleNamespace(cookies={COOKIE: w.cookie})
    for value in (str(uuid.uuid4()), ANONYMOUS):
        with pytest.raises(RequestRejected) as meter:
            run_expecting(value, lambda: _v1_account_id(w.security, digest))
        with pytest.raises(RequestRejected) as paid:
            run_expecting(value, lambda: verified_account(request, w.security, COOKIE))
        assert meter.value.code == paid.value.code == ACCOUNT_CHANGED
    assert run_expecting(str(w.user), lambda: _v1_account_id(w.security, digest)) == w.user
    assert run_expecting(str(w.user), lambda: verified_account(request, w.security, COOKIE)).account_id == w.user
    assert run_expecting(None, lambda: _v1_account_id(w.security, digest)) == w.user


def test_paid_access_with_an_expected_account_and_an_ended_session_is_refused_not_anonymous(routes):
    w = routes
    request = SimpleNamespace(cookies={COOKIE: "not-a-live-session"})
    with pytest.raises(RequestRejected) as refused:
        run_expecting(str(w.user), lambda: verified_account(request, w.security, COOKIE))
    assert refused.value.status == 401
    assert run_expecting(None, lambda: verified_account(request, w.security, COOKIE)) is None
    assert run_expecting(ANONYMOUS, lambda: verified_account(request, w.security, COOKIE)) is None


def test_the_usage_route_refuses_a_mismatch(routes):
    w = routes
    client = TestClient(ExpectedAccountMiddleware(w.client.app), base_url="https://testserver")
    try:
        for value, status in ((str(uuid.uuid4()), 409), ("anonymous", 409), (str(w.user), 200)):
            client.cookies.clear()
            response = client.get("/api/account/usage", headers={"Cookie": f"{COOKIE}={w.cookie}", HEADER: value})
            assert response.status_code == status, (value, response.text)
    finally:
        client.close()

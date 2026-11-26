"""Phase 4C.3 workstream A: the daily response allowance reported by GET /api/account/usage.

The report must be the allowance admission enforces, never a second counter that could disagree with it. So these
tests drive the real quota service (UsageQuota: reserve, complete, record_sent, release) and read the real route,
built with that same service, over a SQLite file database. The decisive property is agreement: at any moment, the
reported remaining capacity is positive exactly when admission would accept another request, and when it is zero
the refusal admission gives (daily_limit_reached or busy) matches what the report shows.

Every account, session and limit here is synthetic; no provider is called. PostgreSQL behaviour (the database
clock, concurrent requests, V1 account security) is covered by test_account_accounting_postgres.py."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import random
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from account_test_db import make_session_factory, make_sqlite_file_engine
from kalillac_accounts.expected_account import ExpectedAccountMiddleware
from kalillac_accounts.quota import UsageQuota
from kalillac_accounts.router import AccountSettings
from kalillac_accounts.tokens import hash_session_token
from kalillac_accounts.usage import build_usage_router
from kalillac_accounts.usage_limits import UsageLimits
from kalillac_db.models import AccountSession, AccountUsageSlot, Base, User
from kalillac_db.repositories.entitlements import create_default_entitlement, set_entitlement_tier
from kalillac_db.repositories.quota import QuotaBusy, QuotaDailyLimitReached, QuotaUnavailable

SETTINGS = AccountSettings(cookie_secure=True)
COOKIE = SETTINGS.cookie_name
NOW = datetime(2026, 11, 26, 15, 30, tzinfo=timezone.utc)
LIMITS = UsageLimits(free_daily_chats=3, paid_daily_chats=5)      # Synthetic test values, not the commercial ones.
TTL = timedelta(minutes=15)
HEADER = "X-Kalillac-Account"


class World:
    def __init__(self, tmp_path):
        self.engine = make_sqlite_file_engine(str(tmp_path))
        Base.metadata.create_all(self.engine)
        self.factory = make_session_factory(self.engine)
        self.now = NOW
        self.tokens = {}
        self.quota = UsageQuota(LIMITS, session_factory=lambda: self.factory, settings=SETTINGS,
                                clock=lambda: self.now, ttl=TTL)
        self.reports = 0
        quota, world = self.quota, self

        class Counted:
            """The route's quota: the real service, counting the reports it is asked for."""
            def allowance(self, session, user_id):
                world.reports += 1
                return quota.allowance(session, user_id)
        api = FastAPI()
        api.include_router(build_usage_router(session_factory=lambda: self.factory, settings=SETTINGS,
                                              clock=lambda: self.now, quota=Counted()))
        self.client = TestClient(ExpectedAccountMiddleware(api), base_url="https://testserver")

    def account(self, name):
        user_id, token = uuid.uuid4(), f"synthetic-session-{name}"
        with self.factory() as session, session.begin():
            session.add(User(id=user_id, email=f"{name}@example.test", password_hash="synthetic-hash"))
            session.flush()
            create_default_entitlement(session, user_id)
            session.add(AccountSession(user_id=user_id, token_hash=hash_session_token(token),
                                       expires_at=NOW + timedelta(days=30)))
        self.tokens[user_id] = token
        return user_id

    def tier(self, user_id, tier, expires_at=None):
        with self.factory() as session, session.begin():
            set_entitlement_tier(session, user_id, tier, source="test", expires_at=expires_at)

    def report(self, user_id, headers=None):
        self.client.cookies.clear()
        response = self.client.get("/api/account/usage",
                                   headers={"Cookie": f"{COOKIE}={self.tokens[user_id]}", **(headers or {})})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        return response.json()

    def reserve(self, user_id):
        """One admitted request (a pending lease), or the refusal admission gives."""
        state = self.quota.new_request()
        state.admission = self.quota.reserve(hash_session_token(self.tokens[user_id]), state)
        return state

    def complete(self, state):              # The response is prepared: charged, delivery not yet confirmed.
        return self.quota.complete(state.admission, state)

    def sent(self, state):                  # The response body was sent: settled.
        return self.quota.record_sent(state.admission)

    def release(self, state):               # The request failed or was cancelled before a response.
        self.quota.release(state.admission)

    def slots(self, user_id):
        with self.factory() as session:
            return sorted(row.state for row in session.scalars(
                select(AccountUsageSlot).where(AccountUsageSlot.user_id == user_id)))


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.client.close()
        w.engine.dispose()


def allowance(w, user_id):
    found = w.report(user_id)
    assert found["allowance_status"] == "active"
    return found["allowance"]


def counts(w, user_id):
    a = allowance(w, user_id)
    return a["used"], a["reserved"], a["remaining"]


# --- the contract ------------------------------------------------------------------------------------------------

def test_a_new_account_reports_its_whole_allowance_and_the_next_reset(world):
    w = world
    alice = w.account("alice")
    found = w.report(alice)
    assert found["allowance"] == {"limit": 3, "used": 0, "reserved": 0, "remaining": 3,
                                  "resets_at": "2026-11-27T00:00:00Z", "tier": "free"}
    assert found["allowance_status"] == "active"
    # The existing figures are unchanged and describe the same UTC day.
    assert found["usage"] == {"date": "2026-11-26", "successful_chats": 0, "request_chars": 0, "response_chars": 0}
    assert set(found) == {"usage", "allowance", "allowance_status"}


def test_each_stage_of_a_request_is_reported_where_admission_counts_it(world):
    """Pending: reserved (released if it fails). Prepared, delivery not confirmed: used. Sent: used (settled).
    Failed or cancelled before a response: nothing. A prepared response whose send is KNOWN to have failed is
    compensated by the application (QuotaResponse releases it): nothing, as admission then counts it."""
    w = world
    alice = w.account("alice")
    first = w.reserve(alice)
    assert counts(w, alice) == (0, 1, 2)                     # In flight: held, not used.
    w.complete(first)
    assert counts(w, alice) == (1, 0, 2)                     # Prepared, delivery unconfirmed: already used.
    second = w.reserve(alice)
    w.complete(second)
    w.sent(second)
    assert counts(w, alice) == (2, 0, 1)                     # Settled, and the first still prepared.
    found = w.report(alice)
    assert found["usage"]["successful_chats"] == 1           # The settled count alone: what the old field showed...
    assert found["allowance"]["used"] == 2                   # ...under-reports what the allowance counts.
    w.release(first)                                         # The first response's send is known to have failed.
    assert counts(w, alice) == (1, 0, 2)
    failed = w.reserve(alice)
    assert counts(w, alice) == (1, 1, 1)
    w.release(failed)                                        # Failed or cancelled before a response: free again.
    assert counts(w, alice) == (1, 0, 2)
    assert w.slots(alice) == ["completed", "released"]       # The failed request reused the released slot.


def test_a_prepared_response_whose_delivery_was_never_confirmed_stays_used(world):
    """A ready lease past its lifetime becomes "uncertain" (delivery may have happened): still used."""
    w = world
    alice = w.account("alice")
    w.complete(w.reserve(alice))
    w.now += TTL + timedelta(minutes=1)
    w.reserve(alice)                                         # Admission marks the old lease uncertain.
    assert "uncertain" in w.slots(alice)
    assert counts(w, alice) == (1, 1, 1)


def test_an_expired_in_flight_request_is_no_longer_reserved_and_admission_agrees(world):
    w = world
    alice = w.account("alice")
    for _ in range(3):
        w.reserve(alice)
    assert counts(w, alice) == (0, 3, 0)
    with pytest.raises(QuotaBusy):                           # Held by requests still in flight: busy.
        w.reserve(alice)
    w.now += TTL + timedelta(seconds=1)
    assert counts(w, alice) == (0, 0, 3)                     # Read-only: the leases are still "pending" rows...
    assert w.slots(alice) == ["pending"] * 3
    w.reserve(alice)                                         # ...and admission releases them, as reported.
    assert counts(w, alice) == (0, 1, 2)


def test_the_report_writes_nothing(world):
    w = world
    alice = w.account("alice")
    w.reserve(alice)
    w.now += TTL + timedelta(seconds=1)
    before = w.slots(alice)
    for _ in range(3):
        w.report(alice)
    assert w.slots(alice) == before == ["pending"]


@pytest.mark.parametrize("seed", range(6))
def test_the_reported_remaining_capacity_is_exactly_what_admission_allows(world, seed):
    """A random mix of requests that succeed, fail, are cancelled, stay prepared or in flight, and of time passing
    (leases expiring, a day boundary) and plan changes. After every step: remaining > 0 exactly when admission
    accepts one more request; when it is 0, admission refuses with daily_limit_reached if used has reached the
    limit, otherwise busy (requests still in flight hold the rest)."""
    w = world
    alice = w.account("alice")
    rng = random.Random(seed)
    live = []
    for _ in range(60):
        step = rng.choice(["reserve", "reserve", "complete", "send", "release", "time", "plan"])
        if step == "reserve":
            try:
                live.append(w.reserve(alice))
            except (QuotaBusy, QuotaDailyLimitReached):
                pass
        elif step in ("complete", "send", "release") and live:
            state = rng.choice(live)
            try:
                if step == "complete":
                    w.complete(state)
                elif step == "send":
                    w.complete(state)
                    w.sent(state)
                    live.remove(state)
                else:
                    w.release(state)
                    live.remove(state)
            except (QuotaUnavailable, QuotaBusy, QuotaDailyLimitReached):
                # An expired lease, or one completing on a new UTC day that is already full: the request fails and
                # the application releases it.
                w.release(state)
                live.remove(state)
        elif step == "time":
            w.now += rng.choice([timedelta(minutes=5), TTL + timedelta(seconds=1), timedelta(hours=9)])
        elif step == "plan":
            w.tier(alice, rng.choice(["free", "paid"]))
        a = allowance(w, alice)
        assert a["remaining"] == max(0, a["limit"] - a["used"] - a["reserved"]) >= 0
        try:
            probe = w.reserve(alice)
        except QuotaDailyLimitReached:
            assert a["remaining"] == 0 and a["used"] >= a["limit"], a
        except QuotaBusy:
            assert a["remaining"] == 0 and a["used"] < a["limit"], a
        else:
            assert a["remaining"] >= 1, a
            w.release(probe)                                 # The probe returns its capacity.
            assert allowance(w, alice) == a


# --- day boundary --------------------------------------------------------------------------------------------------

def test_the_allowance_resets_at_midnight_utc(world):
    w = world
    alice = w.account("alice")
    for _ in range(3):
        state = w.reserve(alice)
        w.complete(state)
        w.sent(state)
    assert counts(w, alice) == (3, 0, 0)
    with pytest.raises(QuotaDailyLimitReached):
        w.reserve(alice)
    w.now = datetime(2026, 11, 26, 23, 59, 59, tzinfo=timezone.utc)
    assert allowance(w, alice)["resets_at"] == "2026-11-27T00:00:00Z"
    w.now = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    found = w.report(alice)
    assert found["allowance"]["used"] == 0 and found["allowance"]["remaining"] == 3
    assert found["allowance"]["resets_at"] == "2026-11-28T00:00:00Z"
    assert found["usage"]["date"] == "2026-11-27" and found["usage"]["successful_chats"] == 0
    w.reserve(alice)


def test_a_request_that_completes_after_midnight_counts_on_the_completion_day(world):
    """Admission counts a response on the UTC day it is prepared. Admitted at 23:58, it holds none of the next
    day's capacity until it completes there; then it is that day's."""
    w = world
    alice = w.account("alice")
    w.now = datetime(2026, 11, 26, 23, 58, tzinfo=timezone.utc)
    late = w.reserve(alice)
    assert counts(w, alice) == (0, 1, 2)
    w.now = datetime(2026, 11, 27, 0, 1, tzinfo=timezone.utc)
    assert counts(w, alice) == (0, 0, 3)
    w.complete(late)
    assert counts(w, alice) == (1, 0, 2)
    w.sent(late)
    found = w.report(alice)
    assert found["allowance"]["used"] == 1 and found["usage"]["successful_chats"] == 1
    assert found["usage"]["date"] == "2026-11-27"


# --- Free and Premium ----------------------------------------------------------------------------------------------

def test_the_limit_follows_the_effective_entitlement(world):
    w = world
    alice = w.account("alice")
    for _ in range(3):
        w.complete(w.reserve(alice))
    assert allowance(w, alice) == {"limit": 3, "used": 3, "reserved": 0, "remaining": 0,
                                   "resets_at": "2026-11-27T00:00:00Z", "tier": "free"}
    w.tier(alice, "paid")
    assert counts(w, alice) == (3, 0, 2) and allowance(w, alice)["tier"] == "paid"
    w.complete(w.reserve(alice))
    w.complete(w.reserve(alice))
    assert counts(w, alice) == (5, 0, 0)
    # Premium ending (its expiry passed, or a downgrade): the Free limit again. Used above it is reported as it is,
    # remaining never negative, and admission refuses.
    w.tier(alice, "paid", expires_at=w.now - timedelta(seconds=1))
    assert allowance(w, alice) == {"limit": 3, "used": 5, "reserved": 0, "remaining": 0,
                                   "resets_at": "2026-11-27T00:00:00Z", "tier": "free"}
    with pytest.raises(QuotaDailyLimitReached):
        w.reserve(alice)


# --- not enforced --------------------------------------------------------------------------------------------------

def test_a_deployment_without_a_daily_allowance_says_so_instead_of_inventing_one(tmp_path):
    w = World(tmp_path)
    try:
        alice = w.account("alice")
        api = FastAPI()
        api.include_router(build_usage_router(session_factory=lambda: w.factory, settings=SETTINGS,
                                              clock=lambda: w.now))
        with TestClient(api, base_url="https://testserver") as client:
            client.cookies.clear()
            found = client.get("/api/account/usage", headers={"Cookie": f"{COOKIE}={w.tokens[alice]}"}).json()
        assert found["allowance"] is None and found["allowance_status"] == "not_enforced"
        assert found["usage"]["successful_chats"] == 0
    finally:
        w.client.close()
        w.engine.dispose()


def test_the_application_reports_with_the_quota_that_admits_its_requests():
    """With enforcement on, the mounted /api/account/usage builds its allowance from the application's own
    _usage_quota object (the one /api/chat, Spaces and the file assistant reserve through), not a copy."""
    import os
    import subprocess
    import sys
    candidate = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = ("import sys;sys.path.insert(0,'tests');"
              "from registration_startup_test_support import install_unactivated_schema;install_unactivated_schema();"
              "import app_fastapi_candidate as a;"
              "routes=[r for top in a.api.router.routes for r in getattr(getattr(top,'original_router',None),'routes',[])"
              " if getattr(r,'path','')=='/api/account/usage'];"
              "cells=dict(zip(routes[0].endpoint.__code__.co_freevars,routes[0].endpoint.__closure__));"
              "describe=cells['describe'].cell_contents;"
              "inner=dict(zip(describe.__code__.co_freevars,describe.__closure__));"
              "print(len(routes), inner['quota'].cell_contents is a._usage_quota, a._usage_quota.limits)")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KALILLAC_")}
    env.update({"GROQ_API_KEY": "test-not-real", "KALILLAC_SITE_ORIGIN": "https://kalillac.ai",
                "KALILLAC_DB_ENABLED": "true", "KALILLAC_ACCOUNTS_ENABLED": "true",
                "KALILLAC_DATABASE_URL": "postgresql+psycopg://user:pw@unreachable.invalid/kalillac",
                "KALILLAC_USAGE_METERING_ENABLED": "true", "KALILLAC_USAGE_ENFORCEMENT_ENABLED": "true",
                "KALILLAC_USAGE_LIMIT_FREE_DAILY": "7", "KALILLAC_USAGE_LIMIT_PAID_DAILY": "9"})
    result = subprocess.run([sys.executable, "-c", script], cwd=candidate, env=env, capture_output=True, text=True,
                            timeout=120)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == \
        "1 True UsageLimits(free_daily_chats=7, paid_daily_chats=9)"


# --- authentication, the expected account, isolation ---------------------------------------------------------------

def test_no_session_or_a_forged_one_is_not_authenticated(world):
    w = world
    w.account("alice")
    w.client.cookies.clear()
    assert w.client.get("/api/account/usage").json() == {"error": "not_authenticated"}
    response = w.client.get("/api/account/usage", headers={"Cookie": f"{COOKIE}=forged"})
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    # A request expecting an account but presenting no session is never answered anonymously.
    response = w.client.get("/api/account/usage", headers={HEADER: str(uuid.uuid4())})
    assert response.status_code == 401
    assert w.reports == 0


@pytest.mark.parametrize("expected", ["other", "anonymous", "malformed"])
def test_a_request_expecting_another_account_is_refused_before_anything_is_read(world, expected):
    """The legacy session lookup now honours X-Kalillac-Account as V1 does: 409 account_changed, no report."""
    w = world
    alice = w.account("alice")
    value = {"other": str(uuid.uuid4()), "anonymous": "anonymous", "malformed": "not-an-account"}[expected]
    w.client.cookies.clear()
    response = w.client.get("/api/account/usage", headers={"Cookie": f"{COOKIE}={w.tokens[alice]}", HEADER: value})
    assert (response.status_code, response.json()) == (409, {"error": "account_changed"})
    assert response.headers["cache-control"] == "no-store"
    assert w.reports == 0
    assert w.report(alice, {HEADER: str(alice)})["allowance"]["remaining"] == 3
    assert w.reports == 1


def test_an_account_sees_only_its_own_allowance(world):
    w = world
    alice, bob = w.account("alice"), w.account("bob")
    w.tier(bob, "paid")
    for _ in range(4):
        w.complete(w.reserve(bob))
    w.reserve(bob)
    assert counts(w, alice) == (0, 0, 3) and allowance(w, alice)["tier"] == "free"
    assert counts(w, bob) == (4, 1, 0) and allowance(w, bob)["tier"] == "paid"
    # Bob's cookie with Alice's id expected: refused, nothing of either is shown.
    w.client.cookies.clear()
    response = w.client.get("/api/account/usage", headers={"Cookie": f"{COOKIE}={w.tokens[bob]}", HEADER: str(alice)})
    assert response.status_code == 409 and "allowance" not in response.json()


def test_the_report_names_no_tokens_money_or_provider_figures(world):
    w = world
    alice = w.account("alice")
    found = w.report(alice)
    assert set(found["allowance"]) == {"limit", "used", "reserved", "remaining", "resets_at", "tier"}
    text = repr(found).lower()
    for word in ("token", "usd", "cost", "price", "provider", "micro"):
        assert word not in text


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_no_method_but_get_reaches_the_report(world, method):
    w = world
    alice = w.account("alice")
    w.client.cookies.clear()
    response = w.client.request(method, "/api/account/usage", headers={"Cookie": f"{COOKIE}={w.tokens[alice]}"},
                                json={"used": 0})
    assert response.status_code == 405 and w.reports == 0

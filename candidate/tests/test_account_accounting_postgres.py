"""Phase 4C.3 workstream A, on real disposable PostgreSQL 16 under V1 account security.

GET /api/account/usage's allowance and GET /api/account/storage's files-off answer, with the account authorized by
V1-01 (refusals as they are: 401, 403, 409 account_changed), the database's own clock (clock_timestamp, the clock
admission uses), and concurrent requests: the report is one statement, so while admitted requests move from in flight
to prepared to settled, every report counts each of them exactly once.

Every account, credential and limit is synthetic; nothing leaves the disposable cluster."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import random
import threading
import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from kalillac_accounts.expected_account import ExpectedAccountMiddleware
from kalillac_accounts.quota import UsageQuota
from kalillac_accounts.request_guard import UnsafeRequestGuard
from kalillac_accounts.tokens import hash_session_token
from kalillac_accounts.usage import STORAGE_NOT_OFFERED, build_storage_unavailable_router, build_usage_router
from kalillac_accounts.usage_limits import UsageLimits
from kalillac_db.repositories.quota import QuotaUnavailable
from test_v1_lifecycle_postgres import (COOKIE, EMAIL, ORIGIN, PASSWORDS, SETTINGS, account_row, live,  # noqa: F401
                                        post, sign_in)
from test_v1_revocation_postgres import admin_sql
from test_v1_transition_postgres import world  # noqa: F401

LIMITS = UsageLimits(free_daily_chats=10, paid_daily_chats=20)     # Synthetic test values.
HEADER = "X-Kalillac-Account"
CONCURRENT = 6


@pytest.fixture
def accounting(live):
    w = live
    assert post(w, "/api/account/register", {"email": EMAIL}).status_code == 202
    assert post(w, "/api/account/register/confirm", {"token": w.token(), "password": PASSWORDS[0]}).status_code == 200
    w.user = account_row(w)[0]
    w.cookie = sign_in(w, PASSWORDS[0])
    w.quota = UsageQuota(LIMITS, session_factory=lambda: w.runtime_factory, settings=SETTINGS, v1=True)
    api = FastAPI()
    api.include_router(build_usage_router(session_factory=lambda: w.runtime_factory, settings=SETTINGS,
                                          v1_security=w.security, quota=w.quota))
    api.include_router(build_storage_unavailable_router(session_factory=lambda: w.runtime_factory,
                                                        settings=SETTINGS, v1_security=w.security))
    w.client = TestClient(ExpectedAccountMiddleware(UnsafeRequestGuard(api, origin=ORIGIN)),
                          base_url="https://testserver")
    try:
        yield w
    finally:
        w.client.close()


def get(w, path, cookie=None, headers=None):
    w.client.cookies.clear()
    return w.client.get(path, headers={"Cookie": f"{COOKIE}={cookie or w.cookie}", **(headers or {})})


def allowance(w, cookie=None):
    response = get(w, "/api/account/usage", cookie)
    assert response.status_code == 200, response.text
    found = response.json()
    assert found["allowance_status"] == "active"
    return found["allowance"]


def reserve(w, cookie=None):
    state = w.quota.new_request()
    state.admission = w.quota.reserve(hash_session_token(cookie or w.cookie), state)
    return state


def database_now(w):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT clock_timestamp()"))


def test_the_allowance_follows_admission_on_postgresql_and_the_database_clock(accounting):
    w = accounting
    found = allowance(w)
    day = database_now(w).astimezone(timezone.utc).date()
    reset = (datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1))
    assert found == {"limit": 10, "used": 0, "reserved": 0, "remaining": 10,
                     "resets_at": reset.strftime("%Y-%m-%dT%H:%M:%SZ"), "tier": "free"}
    first, second, third = reserve(w), reserve(w), reserve(w)
    w.quota.complete(first.admission, first)
    w.quota.record_sent(first.admission)
    w.quota.complete(second.admission, second)                 # Prepared, delivery unconfirmed.
    assert (lambda a: (a["used"], a["reserved"], a["remaining"]))(allowance(w)) == (2, 1, 7)
    w.quota.release(third.admission)                           # Failed or cancelled: nothing.
    assert (lambda a: (a["used"], a["reserved"], a["remaining"]))(allowance(w)) == (2, 0, 8)
    usage = get(w, "/api/account/usage").json()["usage"]
    assert usage["successful_chats"] == 1 and usage["date"] == day.isoformat()
    admin_sql(w, "UPDATE kalillac.account_entitlements SET tier = 'paid' WHERE user_id = :u", u=w.user)
    assert (lambda a: (a["limit"], a["remaining"], a["tier"]))(allowance(w)) == (20, 18, "paid")


def test_every_concurrent_report_counts_each_admitted_request_exactly_once(accounting):
    """Admitted requests complete and settle on several threads while reports are read on another. Each lease is
    pending, then ready, then settled; one statement means used + reserved is the number admitted in every report,
    never a lease counted twice (pending and ready) or not at all."""
    w = accounting
    admitted = []
    for _ in range(CONCURRENT):
        admitted.append(reserve(w))
    total = len(admitted)
    assert (lambda a: (a["used"], a["reserved"]))(allowance(w)) == (0, total)
    stop, seen, failures = threading.Event(), [], []

    def read():
        client = TestClient(w.client.app, base_url="https://testserver")     # Its own client, the same app.
        try:
            while not stop.is_set():
                response = client.get("/api/account/usage", headers={"Cookie": f"{COOKIE}={w.cookie}"})
                if response.status_code == 200:
                    a = response.json()["allowance"]
                    seen.append((a["used"], a["reserved"], a["remaining"]))
                else:
                    failures.append(response.status_code)
        finally:
            client.close()
    start = threading.Barrier(CONCURRENT)
    pause = random.Random(7)
    delays = [(pause.uniform(0, 0.6), pause.uniform(0, 0.6)) for _ in admitted]

    def finish(item):
        state, (before, between) = item
        start.wait()
        try:
            time.sleep(before)                                 # Transitions spread out, so reports fall between them.
            w.quota.complete(state.admission, state)
            time.sleep(between)
            w.quota.record_sent(state.admission)
            return "settled"
        except QuotaUnavailable:                               # A 3 s lock/statement bound on a slow machine.
            return "unavailable"
    reader = threading.Thread(target=read)
    reader.start()
    try:
        with ThreadPoolExecutor(CONCURRENT) as pool:
            outcomes = list(pool.map(finish, zip(admitted, delays)))
    finally:
        stop.set()
        reader.join(60)
    # A report may be refused while V1's authorization waits on the account row (503 account_unavailable, never a
    # wrong figure); every report that was answered is checked.
    assert set(failures) <= {503} and len(seen) >= 5, (len(seen), failures)
    assert len({used for used, _reserved, _remaining in seen}) >= 2     # Reports fell between transitions.
    assert all(used + reserved == total and remaining == LIMITS.free_daily_chats - total
               for used, reserved, remaining in seen), seen
    print(f"reports checked={len(seen)} refused={len(failures)} outcomes={sorted(outcomes)}")
    final = allowance(w)
    settled = outcomes.count("settled")
    assert final["used"] + final["reserved"] == total
    assert get(w, "/api/account/usage").json()["usage"]["successful_chats"] == settled


def test_v1_refusals_and_the_expected_account_reach_neither_report(accounting):
    w = accounting
    for path in ("/api/account/usage", "/api/account/storage"):
        for value in (str(uuid.uuid4()), "anonymous", "not-an-id"):
            refused = get(w, path, headers={HEADER: value})
            assert (refused.status_code, refused.json()) == (409, {"error": "account_changed"}), (path, value)
        assert get(w, path, headers={HEADER: str(w.user)}).status_code == 200
        w.client.cookies.clear()
        assert w.client.get(path).status_code == 401
        assert get(w, path, cookie="not-a-session").status_code == 401
    assert get(w, "/api/account/storage").json() == STORAGE_NOT_OFFERED
    # Quarantined with its session left live: V1 refuses the account itself.
    admin_sql(w, "ALTER TABLE kalillac.users DISABLE TRIGGER USER",
              "UPDATE kalillac.users SET quarantined_at = clock_timestamp() WHERE id = :u",
              "ALTER TABLE kalillac.users ENABLE TRIGGER USER", u=w.user)
    for path in ("/api/account/usage", "/api/account/storage"):
        refused = get(w, path)
        assert (refused.status_code, refused.json()) == (403, {"error": "account_unavailable"}), path


def test_another_accounts_activity_never_appears_in_this_report(accounting):
    w = accounting
    other_email = "other.accounting@example.test"
    assert post(w, "/api/account/register", {"email": other_email}).status_code == 202
    assert post(w, "/api/account/register/confirm", {"token": w.token(), "password": PASSWORDS[1]}).status_code == 200
    signed_in = post(w, "/api/account/login", {"email": other_email, "password": PASSWORDS[1]})
    other = signed_in.cookies.get(COOKIE)
    for _ in range(4):
        state = reserve(w, other)
        w.quota.complete(state.admission, state)
    reserve(w, other)
    assert (lambda a: (a["used"], a["reserved"]))(allowance(w, other)) == (4, 1)
    assert (lambda a: (a["used"], a["reserved"], a["remaining"]))(allowance(w)) == (0, 0, 10)
    # The other account's session, expecting this account: refused, nothing shown.
    refused = get(w, "/api/account/usage", cookie=other, headers={HEADER: str(w.user)})
    assert refused.status_code == 409 and "allowance" not in refused.json()


def test_the_report_writes_nothing(accounting):
    w = accounting
    reserve(w)
    with w.admin_engine.connect() as c:
        before = c.execute(text("SELECT slot, state, expires_at FROM kalillac.account_usage_slots ORDER BY slot")).all()
    for _ in range(3):
        allowance(w)
    with w.admin_engine.connect() as c:
        after = c.execute(text("SELECT slot, state, expires_at FROM kalillac.account_usage_slots ORDER BY slot")).all()
    assert before == after

"""Customer support requests (kalillac_support): signed-in and signed-out submission, strict validation,
rate limits, the generic answer, the customer's own list, and the unsafe-request guard.

SQLite; the application wiring (default off) is checked in a child process like the real-application
inventory test."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from account_test_db import make_session_factory, make_sqlite_engine
from kalillac_accounts.auth import RequestRejected
from kalillac_accounts.request_guard import INVENTORY, UnsafeRequestGuard, guarded_route
from kalillac_accounts.router import AccountSettings
from kalillac_accounts.tokens import hash_session_token
from kalillac_db.models import AccountSession, Base, SupportRequest, SupportRequestNote, User
from kalillac_support.rate_limit import SupportRateLimiter
from kalillac_support.router import build_support_router, support_enabled

ORIGIN = "https://kalillac.test"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
SETTINGS = AccountSettings(cookie_secure=False)
URL = "/api/support/requests"
VALID = {"category": "billing", "subject": "Charged twice", "message": "I was charged twice this month."}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def world():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    w = type("World", (), {})()
    with factory() as session, session.begin():
        w.alice, w.bob = uuid.uuid4(), uuid.uuid4()
        session.add_all([User(id=w.alice, email="alice@example.test", password_hash="x"),
                         User(id=w.bob, email="bob@example.test", password_hash="x")])
        session.flush()
        for user, token in ((w.alice, "alice-token"), (w.bob, "bob-token")):
            session.add(AccountSession(user_id=user, token_hash=hash_session_token(token), created_at=NOW,
                                       expires_at=NOW + timedelta(days=1)))
    w.engine, w.factory, w.monotonic = engine, factory, Clock()
    w.limiter = SupportRateLimiter(clock=w.monotonic)

    def build(v1_security=None, limiter=None):
        app = FastAPI()
        app.include_router(build_support_router(settings=SETTINGS, session_factory=lambda: factory,
                                                v1_security=v1_security, limiter=limiter or w.limiter,
                                                clock=lambda: NOW))
        return TestClient(UnsafeRequestGuard(app, origin=ORIGIN), base_url="http://testserver")
    w.build = build
    w.client = build()
    yield w
    engine.dispose()


def send(w, body, cookie=None, client=None, headers=None, raw=None):
    headers = {"Origin": ORIGIN, "Content-Type": "application/json", **(headers or {})}
    if cookie:
        headers["Cookie"] = f"{SETTINGS.cookie_name}={cookie}"
    content = raw if raw is not None else json.dumps(body).encode()
    return (client or w.client).post(URL, content=content, headers=headers)


def stored(w):
    with w.factory() as session:
        return list(session.scalars(select(SupportRequest).order_by(SupportRequest.created_at)))


def test_the_route_is_in_the_unsafe_request_inventory():
    route = guarded_route("POST", URL)
    assert route is not None and route.family == "support" and route in INVENTORY
    assert guarded_route("GET", URL) is None


def test_a_signed_out_customer_needs_a_contact_email(world):
    reply = send(world, VALID)
    assert reply.status_code == 422 and reply.json() == {"error": "contact_email_required"}
    reply = send(world, {**VALID, "contact_email": "not-an-email"})
    assert reply.json() == {"error": "invalid_email"}
    reply = send(world, {**VALID, "category": "billing_after_closure", "contact_email": " Former@Example.Test "})
    assert reply.status_code == 202 and reply.json() == {"received": True}
    assert reply.headers["cache-control"] == "no-store"
    [request] = stored(world)
    assert (request.user_id, request.signed_in, request.contact_email, request.category, request.status) == (
        None, False, "former@example.test", "billing_after_closure", "open")


def test_the_answer_never_reveals_whether_an_address_has_an_account(world):
    known = send(world, {**VALID, "contact_email": "alice@example.test"})
    unknown = send(world, {**VALID, "contact_email": "nobody@example.test"})
    assert (known.status_code, known.content, dict(known.headers)) == (
        unknown.status_code, unknown.content, dict(unknown.headers))
    # A signed-out request is never linked to an account by its address.
    assert {r.user_id for r in stored(world)} == {None}


def test_a_signed_in_customer_is_linked_to_the_account(world):
    reply = send(world, {**VALID, "category": "account_closure"}, cookie="alice-token")
    assert reply.status_code == 202 and reply.json() == {"received": True}
    [request] = stored(world)
    assert (request.user_id, request.signed_in, request.contact_email) == (world.alice, True, None)
    with_contact = send(world, {**VALID, "contact_email": "Other@Example.Test"}, cookie="bob-token")
    assert with_contact.status_code == 202 and stored(world)[1].contact_email == "other@example.test"


def test_an_invalid_cookie_is_treated_as_signed_out(world):
    assert send(world, VALID, cookie="expired-token").json() == {"error": "contact_email_required"}
    reply = send(world, {**VALID, "contact_email": "me@example.test"}, cookie="expired-token")
    assert reply.status_code == 202 and stored(world)[0].user_id is None


@pytest.mark.parametrize("body,status,code", [
    ({**VALID, "category": "refund_now"}, 422, "invalid_category"),
    ({**VALID, "category": 3}, 422, "invalid_category"),
    ({**VALID, "subject": ""}, 422, "invalid_subject"),
    ({**VALID, "subject": "   "}, 422, "invalid_subject"),
    ({**VALID, "subject": "x" * 201}, 422, "invalid_subject"),
    ({**VALID, "subject": "line\nbreak"}, 422, "invalid_subject"),
    ({**VALID, "subject": "bidi‮override"}, 422, "invalid_subject"),
    ({**VALID, "message": "x" * 5001}, 422, "invalid_message"),
    ({**VALID, "message": "nul\x00byte"}, 422, "invalid_message"),
    ({**VALID, "message": ["list"]}, 422, "invalid_message"),
    ({**VALID, "message": "\ud800"}, 422, "invalid_message"),
    ({k: v for k, v in VALID.items() if k != "message"}, 400, "invalid_body"),
    ({**VALID, "user_id": "someone"}, 400, "invalid_body"),
    ({**VALID, "status": "resolved"}, 400, "invalid_body"),
    ([VALID], 400, "invalid_body"),
])
def test_bodies_are_strictly_validated(world, body, status, code):
    reply = send(world, {**body, "contact_email": "me@example.test"} if isinstance(body, dict) and
                 "user_id" not in body and "status" not in body else body, cookie="alice-token")
    assert (reply.status_code, reply.json()) == (status, {"error": code})
    assert stored(world) == []


def test_a_multiline_message_keeps_its_line_breaks(world):
    reply = send(world, {**VALID, "message": "First line\r\nSecond\tline\rThird"}, cookie="alice-token")
    assert reply.status_code == 202
    assert stored(world)[0].body == "First line\nSecond\tline\nThird"


def test_transport_rules(world):
    assert send(world, VALID, headers={"Content-Type": "text/plain"}).json() == {"error": "json_required"}
    assert send(world, None, raw=b"{").json() == {"error": "invalid_json"}
    big = json.dumps({**VALID, "message": "x" * 40000}).encode()
    assert send(world, None, raw=big).status_code == 413
    no_origin = world.client.post(URL, json=VALID)
    assert (no_origin.status_code, no_origin.json()) == (403, {"error": "origin_rejected"})
    query = world.client.post(URL + "?user_id=1", json=VALID, headers={"Origin": ORIGIN})
    assert (query.status_code, query.json()) == (400, {"error": "query_not_allowed"})
    assert stored(world) == []


def test_signed_out_requests_are_limited_per_client_and_flagged_per_email(world):
    for n in range(3):
        assert send(world, {**VALID, "contact_email": "same@example.test"}).status_code == 202
    fourth = send(world, {**VALID, "contact_email": "same@example.test"})
    assert fourth.status_code == 202 and fourth.json() == {"received": True}
    rows = stored(world)
    assert len(rows) == 4                                 # Past the email's limit: still stored, flagged.
    assert sorted(r.throttled for r in rows) == [False, False, False, True]
    assert send(world, {**VALID, "contact_email": "other@example.test"}).status_code == 202
    limited = send(world, {**VALID, "contact_email": "third@example.test"})
    assert limited.status_code == 429 and limited.json() == {"error": "too_many_requests"}
    assert int(limited.headers["retry-after"]) >= 1
    world.monotonic.now += 3601
    assert send(world, {**VALID, "contact_email": "third@example.test"}).status_code == 202
    assert len(stored(world)) == 6


def test_nobody_can_suppress_another_persons_requests_by_flooding_their_address(world):
    """Regression: the per-address limit used to drop requests silently, so anyone sending three requests an
    hour with a victim's address (from rotating clients) suppressed the victim's genuine ones."""
    from kalillac_accounts.rate_limit import LimitRule
    rotating = world.build(limiter=SupportRateLimiter(clock=world.monotonic,
                                                       client_rule=LimitRule("support_client", 100, 3600)))
    victim = {**VALID, "category": "billing_after_closure", "subject": "Refund after closure",
              "contact_email": "victim@example.test"}
    for n in range(5):
        flood = send(world, {**victim, "subject": f"spam {n}"}, client=rotating)
        assert (flood.status_code, flood.json()) == (202, {"received": True})
    genuine = send(world, victim, client=rotating)
    assert (genuine.status_code, genuine.json()) == (202, {"received": True})   # The same generic answer.
    kept = [r for r in stored(world) if r.subject == "Refund after closure"]
    assert len(kept) == 1 and kept[0].throttled and kept[0].contact_email == "victim@example.test"
    assert len(stored(world)) == 6


def test_a_throttled_flag_never_applies_to_a_signed_in_request(world):
    from sqlalchemy.exc import IntegrityError
    from kalillac_db.repositories import support_requests
    with pytest.raises(IntegrityError):
        with world.factory() as session, session.begin():
            support_requests.create(session, user_id=world.alice, contact_email=None, category="billing",
                                    subject="s", body="b", now=NOW, throttled=True)


def test_signed_in_requests_are_limited_per_account(world):
    from kalillac_accounts.rate_limit import LimitRule
    limiter = SupportRateLimiter(clock=world.monotonic, client_rule=LimitRule("support_client", 100, 3600))
    client = world.build(limiter=limiter)
    for n in range(5):
        assert send(world, VALID, cookie="alice-token", client=client).status_code == 202
    assert send(world, VALID, cookie="alice-token", client=client).status_code == 429
    assert send(world, VALID, cookie="bob-token", client=client).status_code == 202
    assert len(stored(world)) == 6


def test_the_customer_lists_only_their_own_requests_and_never_notes(world):
    send(world, {**VALID, "subject": "Alice one"}, cookie="alice-token")
    send(world, {**VALID, "subject": "Bob one"}, cookie="bob-token")
    send(world, {**VALID, "subject": "Anonymous", "contact_email": "alice@example.test"})
    with world.factory() as session, session.begin():
        first = session.scalar(select(SupportRequest).where(SupportRequest.subject == "Alice one"))
        first.status = "in_progress"
        session.add(SupportRequestNote(request_id=first.id, author="owner", note="INTERNAL NOTE"))
    reply = world.client.get(URL, headers={"Cookie": f"{SETTINGS.cookie_name}=alice-token"})
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    [item] = reply.json()["requests"]
    assert item["subject"] == "Alice one" and item["status"] == "in_progress"
    assert set(item) == {"id", "category", "status", "subject", "created_at", "updated_at"}
    assert "INTERNAL NOTE" not in reply.text and "@" not in reply.text
    assert world.client.get(URL).json() == {"error": "not_authenticated"}
    assert world.client.get(URL, headers={"Cookie": f"{SETTINGS.cookie_name}=nope"}).status_code == 401


class FakeV1:
    def __init__(self, account=None, failure=None):
        self.account, self.failure = account, failure

    async def read_async(self, token_hash, work):
        if self.failure is not None:
            raise self.failure
        return work(None, type("Account", (), {"id": self.account})())


def test_v1_mode_resolves_the_account_through_the_authority(world):
    from kalillac_accounts.v1_security import V1SecurityUnavailable
    linked = world.build(v1_security=FakeV1(world.bob))
    assert send(world, VALID, cookie="any", client=linked).status_code == 202
    assert stored(world)[0].user_id == world.bob
    signed_out = world.build(v1_security=FakeV1(failure=RequestRejected(401, "not_authenticated")))
    assert send(world, VALID, cookie="any", client=signed_out).json() == {"error": "contact_email_required"}
    changed = world.build(v1_security=FakeV1(failure=RequestRejected(409, "account_changed")))
    assert send(world, VALID, cookie="any", client=changed).json() == {"error": "account_changed"}
    down = world.build(v1_security=FakeV1(failure=V1SecurityUnavailable()))
    reply = send(world, VALID, cookie="any", client=down)
    assert (reply.status_code, reply.json()) == (503, {"error": "account_unavailable"})


def test_a_database_failure_is_a_fixed_answer(world):
    def broken():
        raise RuntimeError("postgresql://user:password@db/kalillac")
    app = FastAPI()
    app.include_router(build_support_router(settings=SETTINGS, session_factory=broken, limiter=world.limiter))
    client = TestClient(UnsafeRequestGuard(app, origin=ORIGIN))
    reply = send(world, VALID, cookie="alice-token", client=client)
    assert (reply.status_code, reply.json()) == (503, {"error": "support_unavailable"})
    assert "password" not in reply.text


def test_the_feature_flag_defaults_off():
    assert not support_enabled({}) and not support_enabled({"KALILLAC_SUPPORT_ENABLED": "no"})
    assert support_enabled({"KALILLAC_SUPPORT_ENABLED": "true"})


@pytest.mark.parametrize("enabled", [False, True])
def test_the_application_mounts_support_only_when_enabled(enabled):
    from test_unsafe_request_guard import _run_app
    env = {"KALILLAC_SITE_ORIGIN": ORIGIN, **({"KALILLAC_SUPPORT_ENABLED": "true"} if enabled else {})}
    result = _run_app(env, """
import sys
import app_fastapi_candidate as a
paths = a.api.openapi()["paths"]
print("support", "/api/support/requests" in paths, "admin", any(m.startswith("kalillac_admin") for m in sys.modules))
""")
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == f"support {enabled} admin False"

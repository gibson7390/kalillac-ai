"""A4: genuinely bounded billing work (docs/COMMERCIAL_LIFECYCLE_DESIGN.md, kalillac_billing.deadlines).

A Stripe request is capped in elapsed time, not only per socket wait: past the cap the caller stops waiting
and the request's outcome is unknown, exactly like a lost connection. Past PROVIDER_CALL_SLOTS requests in
flight a new one is never sent (a refusal). Inside a billing operation every database statement gets at most
the operation's remaining time. Billing has its own pool, so a slow provider exhausts only billing's
connections. No network, no database: threads, events and fakes only (the PostgreSQL behaviour is
tests/test_billing_isolation_postgres.py).
"""
from __future__ import annotations

import threading
import time

import pytest

import kalillac_billing.deadlines as deadlines
from kalillac_billing.gateway import BillingProviderError, BillingRequestRefused

SHORT = 0.2


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def release():
    gate = threading.Event()
    yield gate
    gate.set()                                     # Never leave a test's worker blocked.


def test_a_result_and_an_error_come_back_unchanged():
    assert deadlines.call_within(lambda: 42, SHORT) == 42

    class Refused(Exception):
        pass

    def fail():
        raise Refused()

    with pytest.raises(Refused):
        deadlines.call_within(fail, SHORT)


def test_a_request_that_outlives_its_cap_is_abandoned_within_the_cap(release):
    started = time.monotonic()
    with pytest.raises(deadlines.ProviderCallAbandoned):
        deadlines.call_within(lambda: release.wait(30), SHORT)
    assert time.monotonic() - started < SHORT + 1.0            # The caller stopped waiting at the cap.


def test_past_the_slots_nothing_is_sent_and_that_is_a_refusal(monkeypatch, release):
    monkeypatch.setattr(deadlines, "_SLOTS", threading.BoundedSemaphore(2))
    for _ in range(2):                                         # Two abandoned requests still hold slots.
        with pytest.raises(deadlines.ProviderCallsSaturated):
            deadlines.call_within(lambda: release.wait(30), 0.01)
    sent = []
    with pytest.raises(deadlines.ProviderCallsSaturated) as refused:
        deadlines.call_within(lambda: sent.append(1), SHORT)
    assert sent == []
    assert isinstance(refused.value, BillingRequestRefused) and isinstance(refused.value, BillingProviderError)
    release.set()
    for _ in range(50):                                        # The abandoned requests end and free their slots.
        try:
            assert deadlines.call_within(lambda: "sent", SHORT) == "sent"
            break
        except deadlines.ProviderCallsSaturated:
            time.sleep(0.05)
    else:
        pytest.fail("slots were never released")


def test_an_abandoned_request_is_never_a_refusal(monkeypatch, release):
    # With free slots an abandoned request is ProviderCallAbandoned, never a refusal: it may have been sent.
    monkeypatch.setattr(deadlines, "_SLOTS", threading.BoundedSemaphore(2))
    with pytest.raises(deadlines.ProviderCallAbandoned) as abandoned:
        deadlines.call_within(lambda: release.wait(30), 0.01)
    assert not isinstance(abandoned.value, BillingRequestRefused)


def test_the_stripe_client_caps_every_request_and_maps_an_abandoned_one_to_a_lost_connection(release):
    stripe = pytest.importorskip("stripe")
    from kalillac_billing import stripe_gateway

    calls = []

    class Sessions:
        def retrieve(self, session_id):
            calls.append(session_id)
            release.wait(30)

        def create(self, params=None, options=None):
            return "created"

    class Client:
        def __init__(self):
            self.v1 = type("V1", (), {})()
            self.v1.checkout = type("Checkout", (), {})()
            self.v1.checkout.sessions = Sessions()

        def construct_event(self, payload, signature, secret):
            return ("local", threading.current_thread().name)

    inner = Client()
    client = stripe_gateway._WallClockClient(inner, SHORT)
    assert client.v1.checkout.sessions.create(params={}) == "created"
    client.v1.checkout.sessions.create = lambda params=None, options=None: "replaced"
    assert inner.v1.checkout.sessions.create() == "replaced"                 # Assignments reach the client,
    assert client.v1.checkout.sessions.create(params={}) == "replaced"       # and stay capped.
    with pytest.raises(stripe.APIConnectionError):
        client.v1.checkout.sessions.retrieve("cs_1")
    assert calls == ["cs_1"]
    kind, thread = client.construct_event(b"", "", "")
    assert kind == "local" and thread == threading.current_thread().name      # Signature checks stay local.


def test_an_abandoned_read_is_a_provider_error_and_an_abandoned_change_stays_unknown(monkeypatch, release):
    pytest.importorskip("stripe")
    from kalillac_billing import stripe_gateway
    from kalillac_billing.gateway import BillingOutcomeUnknown
    from test_billing import CONFIG

    def hang(*args, **kwargs):
        release.wait(30)

    class Subscriptions:
        retrieve = update = cancel = staticmethod(hang)

    class Client:
        v1 = type("V1", (), {"subscriptions": Subscriptions()})()

    gateway = stripe_gateway.StripeGateway(CONFIG)
    gateway._client = stripe_gateway._WallClockClient(Client(), SHORT)
    with pytest.raises(BillingProviderError) as read:
        gateway.retrieve_subscription("sub_1")
    assert not isinstance(read.value, BillingRequestRefused)
    with pytest.raises(BillingOutcomeUnknown):
        gateway.cancel_subscription("sub_1", at_period_end=True, idempotency_key="k")


def test_the_gateway_wraps_the_real_client(monkeypatch):
    stripe = pytest.importorskip("stripe")
    from kalillac_billing import stripe_gateway
    from test_billing import CONFIG

    inner = object()
    monkeypatch.setattr(stripe, "StripeClient", lambda key, **kwargs: inner)
    monkeypatch.setattr(stripe, "RequestsClient", lambda **kwargs: None)
    gateway = stripe_gateway.StripeGateway(CONFIG)
    assert isinstance(gateway._client, stripe_gateway._WallClockClient) and gateway._client._target is inner
    assert gateway._client._seconds == deadlines.PROVIDER_CALL_BUDGET_SECONDS


# --- statements bounded by the operation's remaining time ---------------------------------------------------


def test_statement_limits_shrink_to_the_remaining_time_and_never_reach_zero():
    full = (30_000, 5_000)
    assert deadlines.statement_limits(None) == full
    clock = Clock()
    deadline = deadlines.BillingDeadline(60, clock=clock)
    assert deadlines.statement_limits(deadline) == full
    clock.now += 57
    assert deadlines.statement_limits(deadline) == (3_000, 3_000)
    clock.now += 10                                            # Past the deadline: cancelled at once.
    assert deadlines.statement_limits(deadline) == (1, 1)


def test_the_fixed_limits_are_parsed_from_the_set_local_values():
    assert deadlines._seconds(deadlines.BILLING_STATEMENT_TIMEOUT) == 30
    assert deadlines._seconds(deadlines.BILLING_LOCK_TIMEOUT) == 5
    with pytest.raises(ValueError):
        deadlines._seconds("5min")


def test_an_operation_runs_under_its_own_deadline_and_a_nested_one_keeps_the_earlier():
    seen = []

    @deadlines.with_deadline(60)
    def outer(*, gateway):
        seen.append(("outer", deadlines._CURRENT_DEADLINE.get() is gateway.deadline))
        inner(gateway=gateway)
        return gateway

    @deadlines.with_deadline(5)
    def inner(*, gateway):
        seen.append(("inner", deadlines._CURRENT_DEADLINE.get() is gateway.deadline))

    gateway = outer(gateway=object())
    assert isinstance(gateway, deadlines.DeadlineGateway)
    assert seen == [("outer", True), ("inner", True)]          # The inner call kept the outer deadline.
    assert deadlines._CURRENT_DEADLINE.get() is None           # Nothing leaks past the operation.


def test_a_shorter_inner_deadline_is_not_widened_by_a_later_outer_scope():
    clock = Clock()
    short = deadlines.DeadlineGateway(object(), deadlines.BillingDeadline(5, clock=clock))
    long = deadlines.DeadlineGateway(object(), deadlines.BillingDeadline(60, clock=clock))
    with deadlines.deadline_scope(short):
        with deadlines.deadline_scope(long):
            assert deadlines._CURRENT_DEADLINE.get() is short.deadline
    assert deadlines._CURRENT_DEADLINE.get() is None


def test_every_billing_operation_carries_its_deadline():
    from kalillac_billing import service
    for name in ("start_checkout", "process_webhook", "_reconcile_account", "resolve_checkout_attempt",
                 "_mutate_subscription"):
        assert hasattr(getattr(service, name), "__wrapped__"), name


def test_the_statement_listener_is_added_only_to_postgresql():
    class Engine:
        def __init__(self, name):
            self.dialect = type("D", (), {"name": name})()

    deadlines.install_statement_deadlines(Engine("sqlite"))    # Nothing to install, nothing raised.


def test_an_exhausted_billing_pool_is_a_busy_timeout():
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    assert deadlines.is_timeout(PoolTimeout())
    assert not deadlines.is_timeout(RuntimeError())


# --- billing's own pool -------------------------------------------------------------------------------------


def test_billing_gets_its_own_pool_on_postgresql_and_the_ordinary_factory_elsewhere(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import kalillac_db.engine as engine

    monkeypatch.setattr(engine, "_BILLING", None)
    monkeypatch.setattr(engine, "get_session_factory", lambda: None)
    assert engine.get_billing_session_factory() is None

    sqlite = sessionmaker(bind=create_engine("sqlite://"))
    monkeypatch.setattr(engine, "get_session_factory", lambda: sqlite)
    assert engine.get_billing_session_factory() is sqlite

    pytest.importorskip("psycopg")
    ordinary_engine = create_engine("postgresql+psycopg://user:pw@unreachable.invalid/kalillac",
                                    pool_size=2, max_overflow=2)
    ordinary = sessionmaker(bind=ordinary_engine)
    monkeypatch.setattr(engine, "get_session_factory", lambda: ordinary)
    billing = engine.get_billing_session_factory()
    try:
        assert billing is not ordinary and engine.get_billing_session_factory() is billing
        billing_engine = billing.kw["bind"]
        assert billing_engine is not ordinary_engine and billing_engine.url == ordinary_engine.url
        assert billing_engine.pool.size() == deadlines.BILLING_POOL_SIZE
        assert billing_engine.pool._max_overflow == deadlines.BILLING_POOL_OVERFLOW
        assert billing_engine.pool._timeout == deadlines.BILLING_POOL_TIMEOUT_SECONDS
    finally:
        billing.kw["bind"].dispose()
        ordinary_engine.dispose()


def test_the_application_builds_billing_on_its_own_pool():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app_fastapi_candidate.py").read_text(encoding="utf-8")
    start = source.index("build_billing_router(\n")
    assert "session_factory=get_billing_session_factory" in source[start:start + 400]

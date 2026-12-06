"""A4 on real disposable PostgreSQL 16: billing cannot starve sign-in, and no statement outlives its operation.

Billing runs on its own small pool (kalillac_db.engine.get_billing_session_factory). Operations stalled on a
slow Stripe each hold a billing connection and their own account's lock; the ordinary pool still serves other
accounts at once, another account's row can still be locked, and a further billing request finds no free
billing connection and answers "busy" within the pool timeout without sending anything. Inside a billing
operation every statement and every lock wait is limited to the operation's remaining time; outside one, and
after its transaction, nothing is changed. Every account and Stripe object is synthetic; no network.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from kalillac_billing import deadlines, service
from test_billing_closure import ALLOWED, Stripe, subscription
from test_billing_closure_postgres import set_billing, world  # noqa: F401  (fixture)
from test_v1_issuance_postgres import account

WAIT = 10


def _billing_factory(w):
    """The production billing engine's settings (kalillac_db.engine.get_billing_session_factory), on this
    world's runtime login. Nothing is registered on the engine: each billing transaction sets its own limits."""
    engine = create_engine(w.runtime_engine.url, pool_size=deadlines.BILLING_POOL_SIZE,
                           max_overflow=deadlines.BILLING_POOL_OVERFLOW,
                           pool_timeout=deadlines.BILLING_POOL_TIMEOUT_SECONDS, hide_parameters=True)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


class SlowStripe(Stripe):
    """Every subscription read stalls until released, as a provider that accepted the connection and then
    stopped answering."""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.stalled = threading.Semaphore(0)
        self.reads = []

    def retrieve_subscription(self, subscription_id):
        self.reads.append(subscription_id)
        self.stalled.release()
        assert self.release.wait(WAIT * 3)
        return super().retrieve_subscription(subscription_id)


def _subscriber(w, stripe):
    user, _ = account(w)
    sub = f"sub_{user.hex[:12]}"
    set_billing(w, user, stripe_subscription_id="sub", subscription_status="active")
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    return user, sub


def test_a_stalled_provider_exhausts_only_billing_connections(world):
    """A subscription change holds its gate transaction's billing connection while its dispatch boundary takes a
    second. As many stalled changes as billing has connections would, once Stripe answered, all wait for a second
    connection none could free (the pool timeout then refused one of them: J, hosted run 47587973905). At most
    one fewer are admitted (service.two_connection_slot), so one connection stays free and every admitted
    change completes; a further one is refused "busy" within the pool timeout, before anything is read or sent."""
    w = world
    engine, billing = _billing_factory(w)
    stripe = SlowStripe()
    capacity = deadlines.BILLING_POOL_SIZE + deadlines.BILLING_POOL_OVERFLOW - 1
    stalled = [_subscriber(w, stripe) for _ in range(capacity)]
    late, late_sub = _subscriber(w, stripe)
    other, _ = account(w)
    set_billing(w, other)
    try:
        with ThreadPoolExecutor(max_workers=len(stalled)) as pool:
            running = [pool.submit(service.cancel_subscription, user, gateway=stripe, session_factory=billing,
                                   allowed_price_ids=ALLOWED) for user, _ in stalled]
            for _ in stalled:                               # Each holds a billing connection and its lock.
                assert stripe.stalled.acquire(timeout=WAIT)
            assert engine.pool.checkedout() == capacity    # One stays free for the dispatch boundaries.

            # Sign-in's pool is untouched: another account is read, and its row locked, at once.
            started = time.monotonic()
            with w.runtime_factory() as session, session.begin():
                assert session.scalar(text("SELECT id FROM kalillac.users WHERE id = :u"), {"u": other}) == other
                session.execute(text("SET LOCAL lock_timeout = '1s'"))
                assert session.scalar(text("SELECT user_id FROM kalillac.account_billing WHERE user_id = :u"
                                           " FOR UPDATE"), {"u": other}) == other
            assert time.monotonic() - started < 2

            # A further change: not admitted while the others hold their first connection, so "busy" within the
            # pool timeout and nothing read from or sent to Stripe.
            started = time.monotonic()
            outcome = service.cancel_subscription(late, gateway=stripe, session_factory=billing,
                                                  allowed_price_ids=ALLOWED)
            assert outcome.outcome == "provider_unavailable"
            assert time.monotonic() - started < deadlines.BILLING_POOL_TIMEOUT_SECONDS + 3
            assert late_sub not in stripe.reads and stripe.changes == []

            stripe.release.set()                            # Every admitted change gets its second connection.
            assert [r.result(timeout=WAIT * 3).outcome for r in running] == ["scheduled"] * len(stalled)
            assert set(stripe.reads) == {sub for _, sub in stalled}
        assert engine.pool.checkedout() == 0
    finally:
        stripe.release.set()
        engine.dispose()


def _limits(connection):
    return (connection.exec_driver_sql("SHOW statement_timeout").scalar(),
            connection.exec_driver_sql("SHOW lock_timeout").scalar())


def _scope(seconds):
    return deadlines.deadline_scope(deadlines.DeadlineGateway(object(), deadlines.BillingDeadline(seconds)))


def test_a_statement_never_outlives_its_operation(world):
    w = world
    engine, _ = _billing_factory(w)
    try:
        with engine.connect() as connection:
            baseline = _limits(connection)
            connection.rollback()
            started = time.monotonic()
            with _scope(0.5), pytest.raises(DBAPIError) as cancelled:
                with connection.begin():
                    deadlines.apply_deadline_limits(connection)
                    connection.execute(text("SELECT pg_sleep(5)"))
            assert cancelled.value.orig.sqlstate == "57014"
            assert time.monotonic() - started < 2
            with connection.begin():                        # Transaction-local: nothing stays on the connection.
                assert _limits(connection) == baseline
            with connection.begin():                        # Outside an operation nothing is added.
                deadlines.apply_deadline_limits(connection)
                connection.execute(text("SELECT 1"))
                assert _limits(connection) == baseline
    finally:
        engine.dispose()


def test_a_lock_wait_never_outlives_its_operation(world):
    w = world
    engine, _ = _billing_factory(w)
    try:
        with w.admin_engine.connect() as holder:
            holder.execute(text("SELECT pg_advisory_lock(4242)"))
            try:
                with engine.connect() as connection:
                    started = time.monotonic()
                    with _scope(0.5), pytest.raises(DBAPIError) as waited:
                        with connection.begin():
                            deadlines.apply_deadline_limits(connection)
                            connection.execute(text("SELECT pg_advisory_xact_lock(4242)"))
                    assert waited.value.orig.sqlstate in deadlines.TIMEOUT_SQLSTATES
                    assert time.monotonic() - started < 2
            finally:
                holder.execute(text("SELECT pg_advisory_unlock(4242)"))
                holder.commit()
    finally:
        engine.dispose()


def test_a_statement_after_the_deadline_is_cancelled_at_once(world):
    w = world
    engine, _ = _billing_factory(w)
    clock = [1000.0]
    gateway = deadlines.DeadlineGateway(object(), deadlines.BillingDeadline(60, clock=lambda: clock[0]))
    try:
        with engine.connect() as connection, deadlines.deadline_scope(gateway):
            with connection.begin():
                deadlines.apply_deadline_limits(connection)
                assert _limits(connection)[0] == "30s"     # The fixed limit while time remains.
            clock[0] += 61
            with pytest.raises(DBAPIError) as cancelled, connection.begin():
                deadlines.apply_deadline_limits(connection)
                connection.execute(text("SELECT pg_sleep(0.2)"))
            assert cancelled.value.orig.sqlstate == "57014"
    finally:
        engine.dispose()


def test_a_provider_call_inside_a_transaction_shortens_its_later_statements(world):
    """A statement after a slow provider call in the same transaction gets only the time that is left."""
    w = world
    engine, _ = _billing_factory(w)
    clock = [1000.0]

    class Provider:
        def retrieve_subscription(self, subscription_id):
            clock[0] += 59.5                                # A slow answer: half a second of the minute is left.
            return subscription_id

    gateway = deadlines.DeadlineGateway(Provider(), deadlines.BillingDeadline(80, clock=lambda: clock[0]))
    try:
        with engine.connect() as connection:
            baseline = _limits(connection)
            connection.rollback()
            with deadlines.deadline_scope(gateway), pytest.raises(DBAPIError) as cancelled, connection.begin():
                deadlines.apply_deadline_limits(connection)
                assert _limits(connection) == ("30s", "5s")
                assert gateway.retrieve_subscription("sub_x") == "sub_x"
                assert _limits(connection) == ("20500ms", "5s")
                clock[0] += 20.4
                deadlines.apply_deadline_limits(connection)  # As the next transaction start would.
                started = time.monotonic()
                connection.execute(text("SELECT pg_sleep(5)"))
            assert cancelled.value.orig.sqlstate == "57014"
            assert time.monotonic() - started < 2
            with connection.begin():                         # Transaction-local: nothing stays.
                assert _limits(connection) == baseline
    finally:
        engine.dispose()

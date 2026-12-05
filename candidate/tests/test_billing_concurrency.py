"""Billing concurrency and idempotency.

Checkout: one persisted attempt per account, sent to Stripe as the
idempotency key, so concurrent requests and crash retries resolve to one
Checkout Session. Webhooks: every reconciliation locks the account row
before fetching Stripe's current subscription, so two events for one
account cannot commit snapshots out of order.

Concurrency tests use a file-backed SQLite database with real separate
connections; its BEGIN IMMEDIATE write lock serializes the transactions the
way PostgreSQL's per-account SELECT ... FOR UPDATE does. The PostgreSQL
lock statement itself is asserted from its compiled SQL.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import threading
import uuid

import pytest

os.environ.setdefault("GROQ_API_KEY", "test-not-real")

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql

import kalillac_billing.service as service
from kalillac_billing.gateway import BillingProviderError
from kalillac_billing.service import (
    CHECKOUT_RETRY_WINDOW,
    PAID_STATUSES,
    REPLACEABLE_SUBSCRIPTION_STATUSES,
    ReconciliationConflict,
    checkout_idempotency_key,
    process_webhook,
    start_checkout,
    tier_for_subscription,
)
from kalillac_db.models import (
    AccountBilling,
    AccountEntitlement,
    Base,
    StripeWebhookEvent,
    User,
)
from kalillac_db.repositories.billing import (
    account_lock_statement,
    get_or_create_billing,
)
from kalillac_db.repositories.entitlements import create_default_entitlement

from account_test_db import (
    make_session_factory,
    make_sqlite_engine,
    make_sqlite_file_engine,
)
from test_billing import (
    ALLOWED_PRICES,
    PAID_EXPIRY,
    PAID_PRICE,
    PERIOD_END,
    FakeGateway,
    _subscription,
)


URLS = dict(
    success_url="https://kalillac.ai/billing/success",
    cancel_url="https://kalillac.ai/billing/cancel",
)


# --- fixtures ----------------------------------------------------------------------


def _add_user(factory, email):
    user_id = uuid.uuid4()

    with factory() as session, session.begin():
        session.add(User(id=user_id, email=email, password_hash="h"))
        session.flush()
        create_default_entitlement(session, user_id)

    return user_id


@pytest.fixture
def file_db(tmp_path):
    engine = make_sqlite_file_engine(str(tmp_path))
    Base.metadata.create_all(engine)

    yield make_session_factory(engine)

    engine.dispose()


@pytest.fixture
def memory_db():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)

    yield make_session_factory(engine)

    engine.dispose()


@pytest.fixture
def gateway():
    return FakeGateway()


def _checkout(user_id, gateway, factory):
    return start_checkout(
        user_id,
        gateway=gateway,
        session_factory=factory,
        price_id=PAID_PRICE,
        **URLS,
    )


def _billing(factory, user_id):
    with factory() as session:
        return session.get(AccountBilling, user_id)


def _count(factory, model):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(model))


def _in_threads(*targets):
    results = [None] * len(targets)
    errors = []

    def run(index, target):
        try:
            results[index] = target()
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(index, target))
        for index, target in enumerate(targets)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    return results


# --- Checkout idempotency -------------------------------------------------------------


def test_concurrent_checkouts_share_one_attempt_and_session(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")
    # Both requests must be inside Stripe creation at the same moment.
    gateway.create_barrier = threading.Barrier(2)

    first, second = _in_threads(
        lambda: _checkout(user_id, gateway, file_db),
        lambda: _checkout(user_id, gateway, file_db),
    )

    keys = {call["idempotency_key"] for call in gateway.checkout_calls}
    billing = _billing(file_db, user_id)

    assert len(gateway.checkout_calls) == 2
    # Same persisted attempt -> same idempotency key -> one Stripe session.
    assert keys == {checkout_idempotency_key(user_id, billing.checkout_attempt_id)}
    assert len(gateway.sessions_by_key) == 1
    assert first.outcome == second.outcome == "url"
    assert first.url == second.url
    assert billing.stripe_checkout_session_id == "cs_test_1"


def test_many_concurrent_checkouts_never_create_two_sessions(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")

    results = _in_threads(*[lambda: _checkout(user_id, gateway, file_db)] * 8)

    assert len(gateway.sessions_by_key) == 1
    assert {result.url for result in results} == {
        "https://checkout.stripe.com/c/pay/cs_test_1"
    }


def test_retry_after_crash_reuses_the_same_stripe_session(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.crash_after_create = True

    with pytest.raises(RuntimeError):
        _checkout(user_id, gateway, memory_db)

    # Stripe created a session, but Kalillac never stored its id.
    assert len(gateway.sessions_by_key) == 1
    pending = _billing(memory_db, user_id)
    assert pending.checkout_attempt_id is not None
    assert pending.stripe_checkout_session_id is None

    result = _checkout(user_id, gateway, memory_db)

    first_key, retry_key = (c["idempotency_key"] for c in gateway.checkout_calls)
    assert first_key == retry_key
    assert len(gateway.sessions_by_key) == 1
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_1"
    assert _billing(memory_db, user_id).stripe_checkout_session_id == "cs_test_1"


def test_unknown_outcome_failure_keeps_the_attempt(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.fail_provider = True

    with pytest.raises(BillingProviderError):
        _checkout(user_id, gateway, memory_db)

    attempt = _billing(memory_db, user_id).checkout_attempt_id
    gateway.fail_provider = False
    _checkout(user_id, gateway, memory_db)

    keys = [call["idempotency_key"] for call in gateway.checkout_calls]
    assert keys == [checkout_idempotency_key(user_id, attempt)] * 2


def test_provider_rejection_keeps_the_attempt(memory_db, gateway):
    # Even an outright rejection does not prove that no earlier request
    # under this key succeeded, so the attempt and its key survive.
    user_id = _add_user(memory_db, "a@example.com")
    gateway.fail_provider = True

    with pytest.raises(BillingProviderError):
        _checkout(user_id, gateway, memory_db)

    attempt = _billing(memory_db, user_id).checkout_attempt_id
    assert attempt is not None

    gateway.fail_provider = False
    _checkout(user_id, gateway, memory_db)

    first_key, second_key = (c["idempotency_key"] for c in gateway.checkout_calls)
    assert first_key == second_key == checkout_idempotency_key(user_id, attempt)


def test_open_pending_checkout_is_reused(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")

    first = _checkout(user_id, gateway, memory_db)
    second = _checkout(user_id, gateway, memory_db)

    assert first.url == second.url
    assert len(gateway.checkout_calls) == 1
    assert gateway.checkout_retrievals == ["cs_test_1"]


def test_completed_pending_checkout_returns_billing_processing(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_1")

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "billing_processing"
    assert result.url is None
    assert len(gateway.checkout_calls) == 1
    assert len(gateway.sessions_by_key) == 1


def test_expired_pending_checkout_permits_a_new_attempt(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    old_attempt = _billing(memory_db, user_id).checkout_attempt_id
    gateway.set_checkout_status("cs_test_1", "expired")

    result = _checkout(user_id, gateway, memory_db)

    billing = _billing(memory_db, user_id)
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"
    assert billing.checkout_attempt_id != old_attempt
    assert billing.stripe_checkout_session_id == "cs_test_2"
    assert gateway.checkout_calls[-1]["idempotency_key"] == checkout_idempotency_key(
        user_id, billing.checkout_attempt_id
    )


def test_crash_recovered_session_that_expired_is_replaced(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.crash_after_create = True

    with pytest.raises(RuntimeError):
        _checkout(user_id, gateway, memory_db)

    # The idempotent replay returns the original session, now expired.
    gateway.set_checkout_status("cs_test_1", "expired")

    result = _checkout(user_id, gateway, memory_db)

    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"
    assert len(gateway.sessions_by_key) == 2


def test_completed_session_of_an_ended_subscription_allows_resubscribing(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_1")

    with memory_db() as session, session.begin():
        billing = session.get(AccountBilling, user_id)
        billing.stripe_subscription_id = "sub_1"
        billing.subscription_status = "canceled"

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "url"
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"


def test_different_accounts_have_independent_attempts(file_db, gateway):
    user_a = _add_user(file_db, "a@example.com")
    user_b = _add_user(file_db, "b@example.com")

    result_a, result_b = _in_threads(
        lambda: _checkout(user_a, gateway, file_db),
        lambda: _checkout(user_b, gateway, file_db),
    )

    assert result_a.url != result_b.url
    assert len(gateway.sessions_by_key) == 2
    assert (
        _billing(file_db, user_a).checkout_attempt_id
        != _billing(file_db, user_b).checkout_attempt_id
    )


def test_paid_reconciliation_clears_the_pending_attempt(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    session_id = _billing(memory_db, user_id).stripe_checkout_session_id
    gateway.set_checkout_status(session_id, "complete", subscription_id="sub_1")
    _deliver(memory_db, gateway, "evt_1", "checkout.session.completed", user=user_id, object_id=session_id)

    billing = _billing(memory_db, user_id)
    assert billing.subscription_status == "active"
    assert billing.checkout_attempt_id is None
    assert billing.stripe_checkout_session_id is None
    assert billing.checkout_session_expires_at is None

    assert _checkout(user_id, gateway, memory_db).outcome == "already_subscribed"


def test_checkout_never_grants_paid(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_1")
    _checkout(user_id, gateway, memory_db)

    with memory_db() as session:
        assert session.get(AccountEntitlement, user_id).tier == "free"


# --- webhook serialization -------------------------------------------------------------


def _deliver(factory, gateway, event_id, event_type, *, user=None,
             subscription="sub_1", customer="cus_1", object_id=None):
    payload = json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "subscription": subscription,
            "customer": customer,
            "object_id": object_id,
            "user": str(user) if user else None,
        }
    ).encode()

    return process_webhook(
        payload,
        "valid",
        gateway=gateway,
        session_factory=factory,
        allowed_price_ids=ALLOWED_PRICES,
        livemode=False,
    ).result


def test_account_lock_is_select_for_update_on_the_user_row():
    sql = " ".join(
        str(
            account_lock_statement(uuid.uuid4()).compile(
                dialect=postgresql.dialect()
            )
        ).split()
    )

    assert sql.startswith("SELECT kalillac.users.id FROM kalillac.users")
    assert "WHERE kalillac.users.id =" in sql
    assert sql.endswith("FOR UPDATE")


def test_reconciliation_takes_the_gate_before_stripe_and_the_account_row_only_at_commit(
    memory_db, gateway, monkeypatch
):
    """The billing gate orders billing transactions (taken before Stripe's truth is fetched); the account's
    user row, which customer sign-in also locks, is locked only once Stripe has answered, immediately before
    the commit, and is never held across the provider call."""
    user_id = _add_user(memory_db, "a@example.com")
    order = []
    original_gate = service.lock_billing_operations
    original_lock = service.lock_account
    original_retrieve = gateway.retrieve_subscription

    def tracking_gate(session, locked_user_id):
        order.append(("gate", locked_user_id))
        return original_gate(session, locked_user_id)

    def tracking_lock(session, locked_user_id):
        order.append(("lock", locked_user_id))
        return original_lock(session, locked_user_id)

    def tracking_retrieve(subscription_id):
        order.append(("retrieve", subscription_id))
        return original_retrieve(subscription_id)

    monkeypatch.setattr(service, "lock_billing_operations", tracking_gate)
    monkeypatch.setattr(service, "lock_account", tracking_lock)
    monkeypatch.setattr(gateway, "retrieve_subscription", tracking_retrieve)
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    assert _deliver(
        memory_db, gateway, "evt_1", "customer.subscription.created", user=user_id
    ) == "processed"
    assert order == [("gate", user_id), ("retrieve", "sub_1"), ("lock", user_id)]


def test_concurrent_events_cannot_commit_stale_stripe_state(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")
    truth = {"status": "active"}
    first_fetched = threading.Event()
    release_first = threading.Event()
    original_retrieve = gateway.retrieve_subscription

    def retrieve(subscription_id):
        state = _subscription(user_id, status=truth["status"])
        gateway.retrieve_calls.append(subscription_id)

        if not first_fetched.is_set():
            first_fetched.set()
            # Hold the older snapshot (and the account lock) while Stripe's
            # truth changes and a second event arrives.
            assert release_first.wait(timeout=20)

        return state

    gateway.retrieve_subscription = retrieve
    results = {}

    def first():
        results["first"] = _deliver(
            file_db, gateway, "evt_old", "customer.subscription.updated", user=user_id
        )

    def second():
        results["second"] = _deliver(
            file_db, gateway, "evt_new", "customer.subscription.deleted", user=user_id
        )

    thread_one = threading.Thread(target=first)
    thread_one.start()
    assert first_fetched.wait(timeout=20)

    truth["status"] = "canceled"
    thread_two = threading.Thread(target=second)
    thread_two.start()

    # The second event cannot fetch Stripe while the first holds the lock.
    thread_two.join(timeout=1.0)
    assert thread_two.is_alive()
    assert gateway.retrieve_calls == ["sub_1"]

    release_first.set()
    thread_one.join(timeout=30)
    thread_two.join(timeout=30)

    gateway.retrieve_subscription = original_retrieve

    assert results == {"first": "processed", "second": "processed"}
    # The later reconciliation fetched the newer truth and committed last.
    assert gateway.retrieve_calls == ["sub_1", "sub_1"]
    assert _billing(file_db, user_id).subscription_status == "canceled"

    with file_db() as session:
        assert session.get(AccountEntitlement, user_id).tier == "free"


def test_simultaneous_duplicate_deliveries_reconcile_once(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    results = _in_threads(
        lambda: _deliver(
            file_db, gateway, "evt_dup", "customer.subscription.created", user=user_id
        ),
        lambda: _deliver(
            file_db, gateway, "evt_dup", "customer.subscription.created", user=user_id
        ),
    )

    assert sorted(results) == ["duplicate", "processed"]
    assert gateway.retrieve_calls == ["sub_1"]
    assert _count(file_db, StripeWebhookEvent) == 1


def _stored_expiry(factory, user_id):
    with factory() as session:
        row = session.get(AccountEntitlement, user_id)
        value = row.expires_at
    # SQLite returns naive datetimes; PostgreSQL returns aware ones.
    return (row.tier, None if value is None else value.replace(tzinfo=timezone.utc))


def test_concurrent_events_converge_on_one_bounded_expiry(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    results = _in_threads(*[
        (lambda n=n: _deliver(
            file_db, gateway, f"evt_{n}", "customer.subscription.updated", user=user_id
        ))
        for n in range(6)
    ])

    assert results == ["processed"] * 6
    assert _stored_expiry(file_db, user_id) == ("paid", PAID_EXPIRY)


def test_serialized_renewal_and_stale_event_keep_the_newest_expiry(file_db, gateway):
    # The older event holds the lock with the old period while Stripe's truth
    # renews; the later reconciliation re-fetches and commits the new period.
    user_id = _add_user(file_db, "a@example.com")
    renewed = PERIOD_END + timedelta(days=30)
    truth = {"period_end": PERIOD_END}
    first_fetched = threading.Event()
    release_first = threading.Event()

    def retrieve(subscription_id):
        state = _subscription(user_id, current_period_end=truth["period_end"])
        if not first_fetched.is_set():
            first_fetched.set()
            assert release_first.wait(timeout=20)
        return state

    gateway.retrieve_subscription = retrieve
    results = {}
    one = threading.Thread(target=lambda: results.__setitem__("old", _deliver(
        file_db, gateway, "evt_old", "customer.subscription.updated", user=user_id)))
    one.start()
    assert first_fetched.wait(timeout=20)
    truth["period_end"] = renewed
    two = threading.Thread(target=lambda: results.__setitem__("new", _deliver(
        file_db, gateway, "evt_new", "customer.subscription.updated", user=user_id)))
    two.start()
    two.join(timeout=1.0)
    assert two.is_alive()  # Waiting on the account lock.
    release_first.set()
    one.join(timeout=30)
    two.join(timeout=30)

    assert results == {"old": "processed", "new": "processed"}
    assert _stored_expiry(file_db, user_id) == ("paid", renewed + service.PAID_ENTITLEMENT_GRACE)


def test_duplicate_seen_only_under_the_lock_is_clean(memory_db, gateway, monkeypatch):
    # Both deliveries saw the event as absent before locking; the second
    # must resolve as a duplicate under the lock, not as a uniqueness error.
    user_id = _add_user(memory_db, "a@example.com")
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    assert _deliver(
        memory_db, gateway, "evt_dup", "customer.subscription.created", user=user_id
    ) == "processed"

    checks = []
    original = service.webhook_event_processed

    def stale_first_check(session, event_id):
        checks.append(event_id)
        # The pre-lock check reads a stale "absent"; later checks are real.
        return False if len(checks) == 1 else original(session, event_id)

    monkeypatch.setattr(service, "webhook_event_processed", stale_first_check)

    assert _deliver(
        memory_db, gateway, "evt_dup", "customer.subscription.created", user=user_id
    ) == "duplicate"
    assert len(checks) == 2
    assert gateway.retrieve_calls == ["sub_1"]
    assert _count(memory_db, StripeWebhookEvent) == 1


def test_failed_authoritative_fetch_changes_nothing(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.subscriptions["sub_1"] = _subscription(user_id)
    gateway.fail_provider = True

    with pytest.raises(BillingProviderError):
        _deliver(memory_db, gateway, "evt_1", "customer.subscription.created",
                 user=user_id)

    assert _count(memory_db, StripeWebhookEvent) == 0
    assert _billing(memory_db, user_id) is None

    with memory_db() as session:
        assert session.get(AccountEntitlement, user_id).tier == "free"


def test_different_accounts_reconcile_independently(file_db, gateway):
    user_a = _add_user(file_db, "a@example.com")
    user_b = _add_user(file_db, "b@example.com")
    gateway.subscriptions["sub_a"] = _subscription(
        user_a, subscription_id="sub_a", customer_id="cus_a"
    )
    gateway.subscriptions["sub_b"] = _subscription(
        user_b, subscription_id="sub_b", customer_id="cus_b", status="trialing"
    )

    results = _in_threads(
        lambda: _deliver(file_db, gateway, "evt_a", "customer.subscription.created",
                         user=user_a, subscription="sub_a", customer="cus_a"),
        lambda: _deliver(file_db, gateway, "evt_b", "customer.subscription.created",
                         user=user_b, subscription="sub_b", customer="cus_b"),
    )

    assert results == ["processed", "processed"]
    assert _billing(file_db, user_a).subscription_status == "active"
    assert _billing(file_db, user_b).subscription_status == "trialing"


# --- same-key conflicts keep the attempt ------------------------------------------------


def _set_account_customer(factory, user_id, customer_id):
    with factory() as session, session.begin():
        get_or_create_billing(session, user_id).stripe_customer_id = customer_id


def _keys(gateway):
    return [call["idempotency_key"] for call in gateway.checkout_calls]


def _wait_until(predicate, timeout=20):
    import time

    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_in_progress_same_key_conflict_keeps_the_attempt(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")
    gateway.emulate_in_progress_conflicts = True
    gateway.hold_create = threading.Event()
    first_result = {}

    def first():
        first_result["value"] = _checkout(user_id, gateway, file_db)

    first_thread = threading.Thread(target=first)
    first_thread.start()
    _wait_until(lambda: gateway.in_progress)

    attempt = _billing(file_db, user_id).checkout_attempt_id

    # Stripe answers 409 while the first same-key request is in progress.
    for _ in range(2):
        with pytest.raises(BillingProviderError) as raised:
            _checkout(user_id, gateway, file_db)

        # The attempt survives; no new key is minted.
        assert _billing(file_db, user_id).checkout_attempt_id == attempt

    assert [kind for kind, _ in gateway.conflicts] == ["in_progress"] * 2

    gateway.hold_create.set()
    first_thread.join(timeout=30)

    retry = _checkout(user_id, gateway, file_db)

    assert set(_keys(gateway)) == {checkout_idempotency_key(user_id, attempt)}
    assert len(gateway.sessions_by_key) == 1
    assert retry.url == first_result["value"].url


def test_conflict_then_crash_retry_resolves_to_the_same_session(file_db, gateway):
    user_id = _add_user(file_db, "a@example.com")
    gateway.emulate_in_progress_conflicts = True
    gateway.hold_create = threading.Event()
    gateway.crash_after_create = True
    crashed = []

    def first():
        try:
            _checkout(user_id, gateway, file_db)
        except RuntimeError:
            crashed.append(True)

    first_thread = threading.Thread(target=first)
    first_thread.start()
    _wait_until(lambda: gateway.in_progress)

    with pytest.raises(BillingProviderError):
        _checkout(user_id, gateway, file_db)

    # The first request's Stripe call completes, then Kalillac crashes
    # before storing the session id.
    gateway.hold_create.set()
    first_thread.join(timeout=30)
    assert crashed == [True]
    assert _billing(file_db, user_id).stripe_checkout_session_id is None

    result = _checkout(user_id, gateway, file_db)

    assert len(set(_keys(gateway))) == 1
    assert len(gateway.sessions_by_key) == 1
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_1"
    assert _billing(file_db, user_id).stripe_checkout_session_id == "cs_test_1"


def test_no_error_ever_clears_an_unresolved_attempt(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _set_account_customer(memory_db, user_id, "cus_A")
    gateway.fail_provider = True

    for _ in range(5):
        with pytest.raises(BillingProviderError):
            _checkout(user_id, gateway, memory_db)

    billing = _billing(memory_db, user_id)
    # One key throughout, and every pinned value is still in place.
    assert len(set(_keys(gateway))) == 1
    assert billing.checkout_attempt_id is not None
    assert billing.checkout_customer_id == "cus_A"
    assert billing.checkout_attempt_created_at is not None
    assert billing.checkout_price_id == PAID_PRICE


# --- attempt-pinned customer ----------------------------------------------------------


def test_new_attempt_snapshots_the_current_customer(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _set_account_customer(memory_db, user_id, "cus_A")

    _checkout(user_id, gateway, memory_db)

    assert _billing(memory_db, user_id).checkout_customer_id == "cus_A"
    assert gateway.checkout_calls[0]["customer_id"] == "cus_A"


def test_attempt_without_customer_snapshots_none(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")

    _checkout(user_id, gateway, memory_db)

    billing = _billing(memory_db, user_id)
    assert billing.checkout_attempt_id is not None
    assert billing.checkout_customer_id is None
    assert gateway.checkout_calls[0]["customer_id"] is None


@pytest.mark.parametrize("original_customer", ["cus_A", None])
def test_crash_recovery_with_changed_customer_returns_the_original_session(
    memory_db, gateway, original_customer
):
    user_id = _add_user(memory_db, "a@example.com")
    if original_customer:
        _set_account_customer(memory_db, user_id, original_customer)
    gateway.crash_after_create = True

    with pytest.raises(RuntimeError):
        _checkout(user_id, gateway, memory_db)

    # Meanwhile another operation changes the account's Stripe customer.
    _set_account_customer(memory_db, user_id, "cus_B")

    result = _checkout(user_id, gateway, memory_db)

    first_call, retry_call = gateway.checkout_calls
    # Identical key AND identical parameters: Stripe replays the original.
    assert first_call == retry_call
    assert retry_call["customer_id"] == original_customer
    assert gateway.conflicts == []
    assert len(gateway.sessions_by_key) == 1
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_1"

    billing = _billing(memory_db, user_id)
    assert billing.checkout_customer_id == original_customer
    assert billing.stripe_customer_id == "cus_B"


def test_changed_customer_does_not_alter_a_pending_attempt(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _set_account_customer(memory_db, user_id, "cus_A")
    gateway.fail_provider = True

    with pytest.raises(BillingProviderError):
        _checkout(user_id, gateway, memory_db)

    _set_account_customer(memory_db, user_id, "cus_B")
    gateway.fail_provider = False
    _checkout(user_id, gateway, memory_db)

    assert [c["customer_id"] for c in gateway.checkout_calls] == ["cus_A", "cus_A"]
    assert len(set(_keys(gateway))) == 1


def test_parameter_mismatch_would_be_caught(memory_db, gateway):
    # Control: the fake really rejects a reused key with other parameters,
    # so the pinning tests above are meaningful.
    gateway.create_checkout_session(
        price_id=PAID_PRICE, customer_id="cus_A", kalillac_user_id="u",
        idempotency_key="k", **URLS,
    )

    with pytest.raises(BillingProviderError) as raised:
        gateway.create_checkout_session(
            price_id=PAID_PRICE, customer_id="cus_B", kalillac_user_id="u",
            idempotency_key="k", **URLS,
        )

    assert gateway.conflicts == [("parameter_mismatch", "k")]


def test_expired_attempt_is_replaced_with_a_fresh_snapshot(memory_db, gateway):
    # The attempt was created without a customer; the account has linked one since. The expired session names
    # none, so nothing is unresolved: the next attempt snapshots the account's current customer.
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    old_attempt = _billing(memory_db, user_id).checkout_attempt_id
    assert _billing(memory_db, user_id).checkout_customer_id is None

    _set_account_customer(memory_db, user_id, "cus_B")
    gateway.set_checkout_status("cs_test_1", "expired")
    _checkout(user_id, gateway, memory_db)

    billing = _billing(memory_db, user_id)
    assert billing.checkout_attempt_id != old_attempt
    assert billing.checkout_customer_id == "cus_B"
    assert gateway.checkout_calls[-1]["customer_id"] == "cus_B"
    assert gateway.conflicts == []


def test_expired_attempt_whose_snapshot_conflicts_with_the_linked_customer_is_held(memory_db, gateway):
    # B2: the attempt was created for cus_A and the account now links cus_B. The snapshot is identity evidence
    # the account no longer records anywhere else: the expired attempt is not erased or replaced, and no new
    # session is created, until the identities are reconciled.
    user_id = _add_user(memory_db, "a@example.com")
    _set_account_customer(memory_db, user_id, "cus_A")
    _checkout(user_id, gateway, memory_db)
    old_attempt = _billing(memory_db, user_id).checkout_attempt_id

    _set_account_customer(memory_db, user_id, "cus_B")
    gateway.set_checkout_status("cs_test_1", "expired")
    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "billing_processing"
    billing = _billing(memory_db, user_id)
    assert billing.checkout_attempt_id == old_attempt
    assert billing.checkout_customer_id == "cus_A"
    assert billing.stripe_checkout_session_id == "cs_test_1"
    assert billing.stripe_customer_id == "cus_B"
    assert len(gateway.checkout_calls) == 1


def test_reconciled_attempt_clears_the_snapshot(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _set_account_customer(memory_db, user_id, "cus_1")
    _checkout(user_id, gateway, memory_db)
    assert _billing(memory_db, user_id).checkout_customer_id == "cus_1"
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    session_id = _billing(memory_db, user_id).stripe_checkout_session_id
    gateway.set_checkout_status(session_id, "complete", subscription_id="sub_1")
    _deliver(memory_db, gateway, "evt_1", "checkout.session.completed", user=user_id, object_id=session_id)

    billing = _billing(memory_db, user_id)
    assert billing.checkout_attempt_id is None
    assert billing.checkout_customer_id is None
    assert billing.stripe_checkout_session_id is None


def test_accounts_snapshot_their_own_customers(file_db, gateway):
    user_a = _add_user(file_db, "a@example.com")
    user_b = _add_user(file_db, "b@example.com")
    _set_account_customer(file_db, user_a, "cus_A")

    _in_threads(
        lambda: _checkout(user_a, gateway, file_db),
        lambda: _checkout(user_b, gateway, file_db),
    )

    assert _billing(file_db, user_a).checkout_customer_id == "cus_A"
    assert _billing(file_db, user_b).checkout_customer_id is None
    calls = {c["kalillac_user_id"]: c["customer_id"] for c in gateway.checkout_calls}
    assert calls == {str(user_a): "cus_A", str(user_b): None}


# --- recovery window and pinned configuration ----------------------------------------


T0 = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)

ORIGINAL_CONFIG = dict(
    price_id=PAID_PRICE,
    success_url="https://kalillac.ai/billing/success",
    cancel_url="https://kalillac.ai/billing/cancel",
)

CHANGED_CONFIG = dict(
    price_id="price_newprice",
    success_url="https://kalillac.ai/v2/billing/success",
    cancel_url="https://kalillac.ai/v2/billing/cancel",
)


def _checkout_at(user_id, gateway, factory, at, config=ORIGINAL_CONFIG):
    return start_checkout(
        user_id,
        gateway=gateway,
        session_factory=factory,
        clock=lambda: at,
        **config,
    )


def _unknown_outcome(user_id, gateway, factory, at=T0):
    """Stripe created the session; Kalillac never learned its id."""

    gateway.crash_after_create = True

    with pytest.raises(RuntimeError):
        _checkout_at(user_id, gateway, factory, at)

    billing = _billing(factory, user_id)
    assert billing.stripe_checkout_session_id is None
    return billing.checkout_attempt_id


def test_attempt_creation_time_is_persisted_once(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.fail_provider = True

    for offset in (0, 1, 3):     # All inside the retry window (CHECKOUT_RETRY_WINDOW).
        with pytest.raises(BillingProviderError):
            _checkout_at(user_id, gateway, memory_db, T0 + timedelta(hours=offset))

    created_at = _billing(memory_db, user_id).checkout_attempt_created_at
    assert created_at.replace(tzinfo=timezone.utc) == T0


@pytest.mark.parametrize(
    "elapsed",
    [CHECKOUT_RETRY_WINDOW, CHECKOUT_RETRY_WINDOW + timedelta(seconds=1),
     timedelta(hours=48), timedelta(days=30)],
)
def test_unknown_outcome_after_window_holds_without_any_create(
    memory_db, gateway, elapsed
):
    user_id = _add_user(memory_db, "a@example.com")
    attempt = _unknown_outcome(user_id, gateway, memory_db)
    calls_before = len(gateway.checkout_calls)

    result = _checkout_at(user_id, gateway, memory_db, T0 + elapsed)

    assert result.outcome == "billing_processing"
    assert result.url is None
    # No create call, no new key, and the attempt is untouched.
    assert len(gateway.checkout_calls) == calls_before
    assert _billing(memory_db, user_id).checkout_attempt_id == attempt
    assert len(gateway.sessions_by_key) == 1


def test_failed_provider_call_after_window_also_holds(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.fail_provider = True

    with pytest.raises(BillingProviderError):
        _checkout_at(user_id, gateway, memory_db, T0)

    gateway.fail_provider = False
    result = _checkout_at(user_id, gateway, memory_db, T0 + timedelta(hours=30))

    assert result.outcome == "billing_processing"
    assert len(gateway.checkout_calls) == 1


def test_retry_within_window_sends_the_original_key_and_parameters(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    _set_account_customer(memory_db, user_id, "cus_A")
    attempt = _unknown_outcome(user_id, gateway, memory_db)

    result = _checkout_at(
        user_id,
        gateway,
        memory_db,
        T0 + CHECKOUT_RETRY_WINDOW - timedelta(seconds=1),
    )

    original, retry = gateway.checkout_calls
    assert retry == original
    assert retry["idempotency_key"] == checkout_idempotency_key(user_id, attempt)
    assert gateway.conflicts == []
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_1"


def test_configuration_change_does_not_alter_a_recovering_attempt(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    _unknown_outcome(user_id, gateway, memory_db)

    # Price and redirect URLs change before the crash-recovery retry.
    result = _checkout_at(
        user_id,
        gateway,
        memory_db,
        T0 + timedelta(hours=1),
        config=CHANGED_CONFIG,
    )

    original, retry = gateway.checkout_calls
    assert retry == original
    assert retry["price_id"] == ORIGINAL_CONFIG["price_id"]
    assert retry["success_url"] == ORIGINAL_CONFIG["success_url"]
    assert retry["cancel_url"] == ORIGINAL_CONFIG["cancel_url"]
    assert gateway.conflicts == []
    assert len(gateway.sessions_by_key) == 1
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_1"


def test_new_attempt_after_confirmed_expiry_uses_current_configuration(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout_at(user_id, gateway, memory_db, T0)
    gateway.set_checkout_status("cs_test_1", "expired")

    result = _checkout_at(
        user_id,
        gateway,
        memory_db,
        T0 + timedelta(hours=30),
        config=CHANGED_CONFIG,
    )

    billing = _billing(memory_db, user_id)
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"
    assert gateway.checkout_calls[-1]["price_id"] == CHANGED_CONFIG["price_id"]
    assert billing.checkout_price_id == CHANGED_CONFIG["price_id"]
    assert billing.checkout_attempt_created_at.replace(
        tzinfo=timezone.utc
    ) == T0 + timedelta(hours=30)


def test_known_completed_session_with_delayed_webhook_never_rechecks_out(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout_at(user_id, gateway, memory_db, T0)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_1")

    for elapsed in (timedelta(minutes=5), timedelta(hours=30), timedelta(days=7)):
        result = _checkout_at(user_id, gateway, memory_db, T0 + elapsed)
        assert result.outcome == "billing_processing"

    # Every check re-read Stripe; no second Checkout was ever created.
    assert len(gateway.checkout_calls) == 1
    assert gateway.checkout_retrievals == ["cs_test_1"] * 3


def test_confirmed_expired_session_is_replaced_safely(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout_at(user_id, gateway, memory_db, T0)
    old_attempt = _billing(memory_db, user_id).checkout_attempt_id
    gateway.set_checkout_status("cs_test_1", "expired")

    result = _checkout_at(user_id, gateway, memory_db, T0 + timedelta(hours=2))

    billing = _billing(memory_db, user_id)
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"
    assert billing.checkout_attempt_id != old_attempt
    assert billing.stripe_checkout_session_id == "cs_test_2"


def test_unrecognized_session_state_is_held_not_replaced(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout_at(user_id, gateway, memory_db, T0)
    gateway.set_checkout_status("cs_test_1", None)

    result = _checkout_at(user_id, gateway, memory_db, T0 + timedelta(hours=1))

    assert result.outcome == "billing_processing"
    assert len(gateway.checkout_calls) == 1
    assert _billing(memory_db, user_id).stripe_checkout_session_id == "cs_test_1"


def test_replayed_stale_open_response_is_rechecked_before_returning(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    _unknown_outcome(user_id, gateway, memory_db)
    # Stripe's saved response says "open", but the session has expired.
    gateway.set_checkout_status("cs_test_1", "expired")

    result = _checkout_at(user_id, gateway, memory_db, T0 + timedelta(hours=1))

    # The stale replayed URL was not returned; the confirmed-expired
    # session was replaced.
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"
    assert "cs_test_1" in gateway.checkout_retrievals


def test_errors_cannot_clear_an_unresolved_earlier_outcome(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    attempt = _unknown_outcome(user_id, gateway, memory_db)

    # Every later request fails, within and beyond the window.
    gateway.fail_provider = True
    for hours in (1, 2, 3):      # Inside the retry window (CHECKOUT_RETRY_WINDOW).
        with pytest.raises(BillingProviderError):
            _checkout_at(user_id, gateway, memory_db, T0 + timedelta(hours=hours))

    assert _checkout_at(
        user_id, gateway, memory_db, T0 + timedelta(hours=40)
    ).outcome == "billing_processing"

    billing = _billing(memory_db, user_id)
    assert billing.checkout_attempt_id == attempt
    assert billing.checkout_price_id == PAID_PRICE
    assert {c["idempotency_key"] for c in gateway.checkout_calls} == {
        checkout_idempotency_key(user_id, attempt)
    }


# --- subscription replacement vs. entitlement ------------------------------------------


PAYING = ["active", "trialing", "past_due"]
BLOCKING = ["incomplete", "unpaid", "paused", None, "some_future_status"]
TERMINAL = ["canceled", "incomplete_expired"]


def _set_subscription(factory, user_id, status, subscription_id="sub_old"):
    with factory() as session, session.begin():
        billing = get_or_create_billing(session, user_id)
        billing.stripe_subscription_id = subscription_id
        billing.subscription_status = status


def test_replacement_policy_constants():
    assert PAID_STATUSES == frozenset(PAYING)
    assert REPLACEABLE_SUBSCRIPTION_STATUSES == frozenset(TERMINAL)


@pytest.mark.parametrize("status", BLOCKING)
def test_blocked_subscription_without_session_never_creates_checkout(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    _set_subscription(memory_db, user_id, status)

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "subscription_unresolved"
    assert result.url is None
    assert gateway.checkout_calls == []
    assert _billing(memory_db, user_id).checkout_attempt_id is None


@pytest.mark.parametrize("status", BLOCKING)
def test_blocked_subscription_keeps_reusing_the_open_original_session(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    first = _checkout(user_id, gateway, memory_db)
    # The original purchase produced a subscription that is not yet paying.
    _set_subscription(memory_db, user_id, status)

    second = _checkout(user_id, gateway, memory_db)

    assert second.outcome == "url"
    assert second.url == first.url
    assert len(gateway.checkout_calls) == 1
    assert len(gateway.sessions_by_key) == 1


@pytest.mark.parametrize("status", BLOCKING)
def test_blocked_subscription_with_completed_session_holds(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_old")
    _set_subscription(memory_db, user_id, status)

    result = _checkout(user_id, gateway, memory_db)

    # Not paying is not proof the subscription ended: no replacement.
    assert result.outcome == "billing_processing"
    assert len(gateway.checkout_calls) == 1
    assert _billing(memory_db, user_id).stripe_checkout_session_id == "cs_test_1"


@pytest.mark.parametrize("status", BLOCKING)
def test_blocked_subscription_with_expired_session_does_not_create_another(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "expired")
    _set_subscription(memory_db, user_id, status)

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "subscription_unresolved"
    assert len(gateway.checkout_calls) == 1
    assert len(gateway.sessions_by_key) == 1


@pytest.mark.parametrize("status", TERMINAL)
def test_terminal_subscription_without_session_permits_new_checkout(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    _set_subscription(memory_db, user_id, status)

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "url"
    assert len(gateway.checkout_calls) == 1


@pytest.mark.parametrize("status", TERMINAL)
def test_terminal_subscription_with_completed_session_permits_replacement(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_old")
    _set_subscription(memory_db, user_id, status)

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "url"
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_2"
    assert len(gateway.sessions_by_key) == 2


@pytest.mark.parametrize("status", TERMINAL)
def test_terminal_subscription_with_open_session_reuses_it(
    memory_db, gateway, status
):
    user_id = _add_user(memory_db, "a@example.com")
    first = _checkout(user_id, gateway, memory_db)
    _set_subscription(memory_db, user_id, status)

    assert _checkout(user_id, gateway, memory_db).url == first.url
    assert len(gateway.checkout_calls) == 1


@pytest.mark.parametrize("stored_session", [False, True])
@pytest.mark.parametrize("status", PAYING)
def test_paying_subscription_is_already_subscribed(
    memory_db, gateway, status, stored_session
):
    user_id = _add_user(memory_db, "a@example.com")
    if stored_session:
        _checkout(user_id, gateway, memory_db)
    calls_before = len(gateway.checkout_calls)
    _set_subscription(memory_db, user_id, status)

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "already_subscribed"
    assert len(gateway.checkout_calls) == calls_before
    assert gateway.checkout_retrievals == []


def test_completed_session_for_a_different_terminal_subscription_holds(
    memory_db, gateway
):
    # The completed session's subscription is not the reconciled one, so its
    # outcome is still unknown locally: hold rather than replace.
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)
    gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_new")
    _set_subscription(memory_db, user_id, "canceled", subscription_id="sub_old")

    result = _checkout(user_id, gateway, memory_db)

    assert result.outcome == "billing_processing"
    assert len(gateway.checkout_calls) == 1


@pytest.mark.parametrize(
    "status, tier",
    [
        ("active", "paid"),
        ("trialing", "paid"),
        ("past_due", "paid"),
        ("incomplete", "free"),
        ("incomplete_expired", "free"),
        ("canceled", "free"),
        ("unpaid", "free"),
        ("paused", "free"),
        ("some_future_status", "free"),
        (None, "free"),
    ],
)
def test_entitlement_mapping_is_unchanged(status, tier):
    assert tier_for_subscription(_subscription(None, status=status), ALLOWED_PRICES) == tier


# --- webhook linkage: delayed and conflicting subscriptions -----------------------------


NONTERMINAL_NONPAYING = ["incomplete", "unpaid", "paused"]


def _sub(user_id, subscription_id, status):
    return _subscription(
        user_id, subscription_id=subscription_id, customer_id="cus_1", status=status
    )


def _event(factory, gateway, event_id, user_id, subscription_id,
           event_type="customer.subscription.updated"):
    return _deliver(
        factory, gateway, event_id, event_type,
        user=user_id, subscription=subscription_id, customer="cus_1",
    )


def _account_state(factory, user_id):
    """Everything a reconciliation could change, for before/after checks."""

    with factory() as session:
        billing = session.get(AccountBilling, user_id)
        entitlement = session.get(AccountEntitlement, user_id)

        return {
            "billing": None if billing is None else {
                column.name: getattr(billing, column.name)
                for column in AccountBilling.__table__.columns
            },
            "entitlement": {
                column.name: getattr(entitlement, column.name)
                for column in AccountEntitlement.__table__.columns
            },
        }


def _cancel_a_then_link_b(factory, gateway, user_id, b_status, with_checkout):
    """Subscription A ends; a later purchase links subscription B."""

    gateway.subscriptions["sub_A"] = _sub(user_id, "sub_A", "active")
    _event(factory, gateway, "evt_A_active", user_id, "sub_A",
           "customer.subscription.created")
    gateway.subscriptions["sub_A"] = _sub(user_id, "sub_A", "canceled")
    _event(factory, gateway, "evt_A_canceled", user_id, "sub_A",
           "customer.subscription.deleted")

    if with_checkout:
        # The new purchase: a Checkout attempt whose session completed into
        # subscription B, which is not paying yet.
        _checkout(user_id, gateway, factory)
        gateway.set_checkout_status("cs_test_1", "complete", subscription_id="sub_B")

    gateway.subscriptions["sub_B"] = _sub(user_id, "sub_B", b_status)
    assert _event(factory, gateway, "evt_B", user_id, "sub_B",
                  "customer.subscription.created") == "processed"


@pytest.mark.parametrize("with_checkout", [True, False])
@pytest.mark.parametrize("b_status", NONTERMINAL_NONPAYING)
def test_delayed_event_for_canceled_a_preserves_nonterminal_b(
    memory_db, gateway, b_status, with_checkout
):
    user_id = _add_user(memory_db, "a@example.com")
    _cancel_a_then_link_b(memory_db, gateway, user_id, b_status, with_checkout)

    before = _account_state(memory_db, user_id)
    assert before["billing"]["stripe_subscription_id"] == "sub_B"
    assert before["billing"]["subscription_status"] == b_status
    events_before = _count(memory_db, StripeWebhookEvent)

    # A delayed event for A arrives; Stripe's current state for A: canceled.
    result = _event(memory_db, gateway, "evt_A_late", user_id, "sub_A")

    assert result == "ignored_historical"
    assert gateway.retrieve_calls[-1] == "sub_A"
    # Linkage, entitlement, and the pending Checkout are exactly unchanged.
    assert _account_state(memory_db, user_id) == before
    # Acknowledged: recorded so Stripe stops retrying it.
    assert _count(memory_db, StripeWebhookEvent) == events_before + 1

    # And another Checkout is still blocked, with no new session.
    calls_before = len(gateway.checkout_calls)
    outcome = _checkout(user_id, gateway, memory_db).outcome

    assert outcome == (
        "billing_processing" if with_checkout else "subscription_unresolved"
    )
    assert len(gateway.checkout_calls) == calls_before
    if with_checkout:
        assert before["billing"]["checkout_attempt_id"] is not None
        assert before["billing"]["stripe_checkout_session_id"] == "cs_test_1"


@pytest.mark.parametrize("local_status", [None, "some_future_status"])
def test_missing_or_unknown_local_status_is_treated_as_nonterminal(
    memory_db, gateway, local_status
):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.subscriptions["sub_B"] = _sub(user_id, "sub_B", "incomplete")
    _event(memory_db, gateway, "evt_B", user_id, "sub_B")
    _set_subscription(memory_db, user_id, local_status, subscription_id="sub_B")
    before = _account_state(memory_db, user_id)

    # A terminal older subscription cannot displace it...
    gateway.subscriptions["sub_A"] = _sub(user_id, "sub_A", "canceled")
    assert _event(memory_db, gateway, "evt_A", user_id, "sub_A") == (
        "ignored_historical"
    )
    assert _account_state(memory_db, user_id) == before

    # ...and a nonterminal different one is a conflict, not a replacement.
    gateway.subscriptions["sub_C"] = _sub(user_id, "sub_C", "active")
    with pytest.raises(ReconciliationConflict):
        _event(memory_db, gateway, "evt_C", user_id, "sub_C")

    assert _account_state(memory_db, user_id) == before


@pytest.mark.parametrize(
    "linked_status, incoming_status",
    [
        ("incomplete", "active"),
        ("unpaid", "incomplete"),
        ("paused", "trialing"),
        ("active", "active"),
        ("past_due", "unpaid"),
        ("incomplete", None),
        ("active", "some_future_status"),
    ],
)
def test_two_different_nonterminal_subscriptions_conflict(
    memory_db, gateway, linked_status, incoming_status
):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.subscriptions["sub_B"] = _sub(user_id, "sub_B", linked_status)
    _event(memory_db, gateway, "evt_B", user_id, "sub_B")
    before = _account_state(memory_db, user_id)
    events_before = _count(memory_db, StripeWebhookEvent)

    gateway.subscriptions["sub_C"] = _sub(user_id, "sub_C", incoming_status)

    for _ in range(2):
        # Neither chosen; never marked reconciled, so redelivery conflicts again.
        with pytest.raises(ReconciliationConflict):
            _event(memory_db, gateway, "evt_C", user_id, "sub_C")

        assert _account_state(memory_db, user_id) == before
        assert _count(memory_db, StripeWebhookEvent) == events_before


def test_same_subscription_updates_normally(memory_db, gateway):
    user_id = _add_user(memory_db, "a@example.com")
    _checkout(user_id, gateway, memory_db)

    for event_id, status, tier in (
        ("evt_1", "incomplete", "free"),
        ("evt_2", "active", "paid"),
        ("evt_3", "past_due", "paid"),
        ("evt_4", "unpaid", "free"),
        ("evt_5", "canceled", "free"),
    ):
        gateway.subscriptions["sub_B"] = _sub(user_id, "sub_B", status)

        assert _event(memory_db, gateway, event_id, user_id, "sub_B") == "processed"
        assert _billing(memory_db, user_id).subscription_status == status

        with memory_db() as session:
            assert session.get(AccountEntitlement, user_id).tier == tier

    # A subscription event cannot prove that a separate Checkout completed.
    assert _billing(memory_db, user_id).checkout_attempt_id is not None
    assert _billing(memory_db, user_id).stripe_checkout_session_id is not None


@pytest.mark.parametrize("terminal", ["canceled", "incomplete_expired"])
@pytest.mark.parametrize("new_status, tier", [("active", "paid"), ("incomplete", "free")])
def test_new_subscription_replaces_a_terminal_one(
    memory_db, gateway, terminal, new_status, tier
):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.subscriptions["sub_A"] = _sub(user_id, "sub_A", terminal)
    _event(memory_db, gateway, "evt_A", user_id, "sub_A")

    gateway.subscriptions["sub_B"] = _sub(user_id, "sub_B", new_status)

    assert _event(memory_db, gateway, "evt_B", user_id, "sub_B") == "processed"

    billing = _billing(memory_db, user_id)
    assert billing.stripe_subscription_id == "sub_B"
    assert billing.subscription_status == new_status

    with memory_db() as session:
        assert session.get(AccountEntitlement, user_id).tier == tier


def test_delayed_terminal_event_does_not_downgrade_paying_subscription(
    memory_db, gateway
):
    user_id = _add_user(memory_db, "a@example.com")
    gateway.subscriptions["sub_A"] = _sub(user_id, "sub_A", "canceled")
    _event(memory_db, gateway, "evt_A", user_id, "sub_A")
    gateway.subscriptions["sub_B"] = _sub(user_id, "sub_B", "active")
    _event(memory_db, gateway, "evt_B", user_id, "sub_B")
    before = _account_state(memory_db, user_id)

    assert _event(memory_db, gateway, "evt_A_late", user_id, "sub_A") == (
        "ignored_historical"
    )
    assert _account_state(memory_db, user_id) == before
    assert before["entitlement"]["tier"] == "paid"


# --- B4: subscription changes hold no lock on the account row across Stripe ------------------------------


def _changing(memory_db, monkeypatch, *, cancel_at_period_end=False, authorized=True, entitlement=True):
    """A linked active subscription and a recording of every lock, provider call and authorization, with
    whether the authorization's own transaction is still open when Stripe is called."""
    from test_billing_closure import Stripe, subscription

    user_id = uuid.uuid4()
    with memory_db() as session, session.begin():
        session.add(User(id=user_id, email=f"{user_id.hex[:8]}@example.com", password_hash="h"))
        session.flush()
        if entitlement:
            create_default_entitlement(session, user_id)
        billing = get_or_create_billing(session, user_id)
        billing.stripe_customer_id = "cus_1"
        billing.stripe_subscription_id = "sub_1"
        billing.subscription_status = "active"
        billing.cancel_at_period_end = cancel_at_period_end
    stripe = Stripe()
    stripe.subscriptions["sub_1"] = subscription(user_id, cancel_at_period_end=cancel_at_period_end)
    order, sessions = [], []
    real_gate, real_lock = service.lock_billing_operations, service.lock_account
    real_retrieve, real_cancel, real_resume = (stripe.retrieve_subscription, stripe.cancel_subscription,
                                               stripe.resume_subscription)

    def gate(session, locked):
        order.append("gate")
        return real_gate(session, locked)

    def lock(session, locked):
        order.append("row")
        return real_lock(session, locked)

    def provider(name, call):
        def run(*args, **kwargs):
            # The admission's authorization is closed when Stripe is called. (The dispatch boundary's check is a
            # SAVEPOINT of the change transaction on SQLite; its own committed transaction on PostgreSQL is
            # asserted in test_billing_dispatch_authority_postgres.)
            order.append(name if not any(s.in_transaction() for s in sessions[:1]) else name + "-under-authorization")
            return call(*args, **kwargs)
        return run

    def authorize(session):
        sessions.append(session)
        order.append("authorize")

    monkeypatch.setattr(service, "lock_billing_operations", gate)
    monkeypatch.setattr(service, "lock_account", lock)
    stripe.retrieve_subscription = provider("retrieve", real_retrieve)
    stripe.cancel_subscription = provider("cancel", real_cancel)
    stripe.resume_subscription = provider("resume", real_resume)
    kwargs = {"authorize": authorize} if authorized else {}
    return user_id, stripe, order, kwargs


@pytest.mark.parametrize("action,authorized", [("cancel-period-end", True), ("cancel-now", True),
                                               ("resume", True), ("owner-cancel", False)])
def test_a_subscription_change_takes_the_account_row_only_after_stripe(memory_db, monkeypatch, action,
                                                                         authorized):
    """Customer cancel and resume (authorized by the V1 recheck, which locks the row itself) and the owner's
    cancel: the authorization runs and commits in its own transaction before Stripe is read, and again at the
    dispatch boundary (after the Stripe read, immediately before the change is sent), again committed before the
    change; the change transaction holds the billing gate across Stripe and locks the account row only at its end."""
    user_id, stripe, order, kwargs = _changing(memory_db, monkeypatch, cancel_at_period_end=action == "resume",
                                               authorized=authorized)
    common = dict(gateway=stripe, session_factory=memory_db, allowed_price_ids=ALLOWED_PRICES | {"price_paid"},
                  **kwargs)
    if action == "resume":
        outcome = service.resume_subscription(user_id, **common).outcome
        change = "resume"
    else:
        outcome = service.cancel_subscription(user_id, at_period_end=action != "cancel-now", **common).outcome
        change = "cancel"
    assert outcome in ("scheduled", "canceled", "resumed"), outcome
    authority = ["gate", "authorize"] if authorized else ["gate"]
    dispatch = ["authorize"] if authorized else []          # The dispatch boundary takes no gate.
    assert order == authority + ["gate", "retrieve"] + dispatch + [change, "retrieve", "row"]


def test_a_refused_authorization_sends_nothing(memory_db, monkeypatch):
    user_id, stripe, order, _ = _changing(memory_db, monkeypatch)

    def refuse(session):
        order.append("authorize")
        raise PermissionError("refused")

    with pytest.raises(PermissionError):
        service.cancel_subscription(user_id, gateway=stripe, session_factory=memory_db,
                                    allowed_price_ids=ALLOWED_PRICES, authorize=refuse)
    assert order == ["gate", "authorize"] and stripe.changes == []


def test_a_closure_committed_before_the_change_transaction_is_decided_on(memory_db, monkeypatch):
    """The resume-versus-closed decision is made on the deletion state read under the gate: a closure that
    committed after the authorization but before the change transaction refuses the resume, and nothing is
    sent."""
    from sqlalchemy import update

    user_id, stripe, order, _ = _changing(memory_db, monkeypatch, cancel_at_period_end=True)

    def authorize_then_close(session):
        order.append("authorize")
        with memory_db() as other, other.begin():
            other.execute(update(User).where(User.id == user_id)
                          .values(deletion_requested_at=datetime.now(timezone.utc)))

    outcome = service.resume_subscription(user_id, gateway=stripe, session_factory=memory_db,
                                          allowed_price_ids=ALLOWED_PRICES, authorize=authorize_then_close)
    assert outcome.outcome == "account_closed" and stripe.changes == [] and "retrieve" not in order


def test_a_deletion_state_changed_during_the_change_refuses_its_record(memory_db, monkeypatch, capsys):
    """Mutation control for the seal: if the deletion state changed after the gate was taken (which the
    deletion authorities' guard prevents for a live subscription, see _mutate_subscription), the record is
    refused and the outcome is unknown, never a recorded success. The change is made just before the seal
    locks the row, in the change transaction itself (one SQLite connection)."""
    from sqlalchemy import update

    user_id, stripe, order, _ = _changing(memory_db, monkeypatch)
    real_lock = service.lock_account

    def close_then_lock(session, locked):
        session.execute(update(User).where(User.id == locked)
                        .values(deletion_requested_at=datetime.now(timezone.utc)))
        return real_lock(session, locked)

    monkeypatch.setattr(service, "lock_account", close_then_lock)
    outcome = service.cancel_subscription(user_id, gateway=stripe, session_factory=memory_db,
                                          allowed_price_ids=ALLOWED_PRICES)
    assert outcome.outcome == "outcome_unknown" and len(stripe.changes) == 1
    assert "BILLING_ACCOUNT_CHANGED_BEFORE_COMMIT" in capsys.readouterr().out
    with memory_db() as session:
        assert session.get(AccountBilling, user_id).cancel_at_period_end is False      # Nothing recorded.
        assert session.get(User, user_id).deletion_requested_at is None                # Rolled back too.


def _entitlement_writes(monkeypatch, order):
    """Record each entitlement write of the change transaction as an insert or an update."""
    real = service.set_entitlement_tier

    def recording(session, user_id, tier, **kwargs):
        order.append("entitlement-update" if service.get_entitlement(session, user_id) is not None
                     else "entitlement-insert")
        return real(session, user_id, tier, **kwargs)

    monkeypatch.setattr(service, "set_entitlement_tier", recording)


def test_a_missing_entitlement_row_is_seated_before_stripe_is_called(memory_db, monkeypatch):
    """The first INSERT of a row referencing the account would hold KEY SHARE on its users row until the
    commit: the entitlement row is created and committed in its own transaction before the change
    transaction, which then only updates it."""
    user_id, stripe, order, _ = _changing(memory_db, monkeypatch, entitlement=False)
    real_seat = service._seat_entitlement
    monkeypatch.setattr(service, "_seat_entitlement",
                        lambda factory, user: (order.append("seat"), real_seat(factory, user))[1])
    _entitlement_writes(monkeypatch, order)
    outcome = service.cancel_subscription(user_id, gateway=stripe, session_factory=memory_db,
                                          allowed_price_ids=ALLOWED_PRICES)
    assert outcome.outcome == "scheduled"
    assert order == ["gate", "seat", "gate", "retrieve", "cancel", "retrieve", "entitlement-update", "row"]


def test_without_the_seat_the_entitlement_would_be_inserted_in_the_change(memory_db, monkeypatch):
    """Negative control: with the seat removed, the change transaction inserts the entitlement row itself
    (the KEY SHARE on the users row that blocks sign-in on PostgreSQL, held to the commit)."""
    monkeypatch.setattr(service, "_seat_entitlement", lambda factory, user: None)
    user_id, stripe, order, _ = _changing(memory_db, monkeypatch, entitlement=False)
    _entitlement_writes(monkeypatch, order)
    assert service.cancel_subscription(user_id, gateway=stripe, session_factory=memory_db,
                                       allowed_price_ids=ALLOWED_PRICES).outcome == "scheduled"
    assert "entitlement-insert" in order and "entitlement-update" not in order


def test_the_seat_never_replaces_an_existing_entitlement(memory_db):
    user_id = uuid.uuid4()
    with memory_db() as session, session.begin():
        session.add(User(id=user_id, email="paid@example.com", password_hash="h"))
        session.flush()
        session.add(AccountEntitlement(user_id=user_id, tier="paid", source="stripe",
                                       expires_at=datetime.now(timezone.utc) + timedelta(days=3)))
    service._seat_entitlement(memory_db, user_id)
    service._seat_entitlement(memory_db, uuid.uuid4())          # An unknown account: nothing created.
    with memory_db() as session:
        assert session.get(AccountEntitlement, user_id).tier == "paid"
        assert session.scalar(select(func.count()).select_from(AccountEntitlement)) == 1

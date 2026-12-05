"""Real-PostgreSQL verification of the billing service (staging only).

Drives kalillac_billing.service against an actual PostgreSQL database with
an in-process fake Stripe gateway: no Stripe credentials, no network calls
to Stripe, no app server, no pytest. Covers Checkout, webhooks, and operator
reconciliation (reconcile_account); lock waits in the operator checks are
observed in pg_stat_activity rather than inferred from elapsed time.

Destination is fixed: database kalillac_staging as runtime role
kalillac_staging_app. Arguments and environment must name exactly those,
KALILLAC_DATABASE_URL must be unset, and both are validated before any
password prompt or connection and confirmed again after connecting.

Safety:
- Never creates, alters, or drops schema objects.
- Every record it creates is tagged with a per-run id; cleanup deletes only
  those records (users cascade to their billing/entitlement rows; webhook
  events by id prefix) and then verifies nothing tagged remains.
- Every connection runs with finite lock_timeout and statement_timeout.
- After each check, every hold is released and every worker thread joined
  (bounded) before monkeypatches are restored or the next check starts. If
  a worker cannot be stopped, the run aborts without cleanup (exit 3) and
  prints the run id for manual cleanup.
- Refuses to run with Python optimization (-O), which would strip asserts.

The password is read from KALILLAC_DB_PASSWORD if set, otherwise prompted
without echo. Nothing prints the password or a URL containing it.

Usage (from the candidate/ directory of a checkout at the verified commit):
    KALILLAC_DB_HOST=127.0.0.1 KALILLAC_DB_PORT=5432 \\
    KALILLAC_DB_NAME=kalillac_staging KALILLAC_DB_USER=kalillac_staging_app \\
    python tools/verify_billing_postgres.py \\
        --expect-db kalillac_staging --expect-user kalillac_staging_app

Exit codes: 0 all passed; 1 a check failed (cleanup done); 2 refused to
start; 3 aborted with workers still active (cleanup skipped).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import URL, create_engine, delete, func, select, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import kalillac_billing.service as service  # noqa: E402
from kalillac_billing.gateway import (  # noqa: E402
    BillingProviderError,
    CheckoutSessionState,
    InvalidWebhookSignature,
    SubscriptionState,
    WebhookEvent,
)
from kalillac_billing.service import (  # noqa: E402
    PAID_ENTITLEMENT_GRACE,
    ReconciliationBusy,
    ReconciliationConflict,
    ReconciliationRefused,
    SubscriptionStateInvalid,
    checkout_idempotency_key,
    process_webhook,
    reconcile_account,
    start_checkout,
)
from kalillac_db.models import (  # noqa: E402
    AccountBilling,
    AccountEntitlement,
    StripeWebhookEvent,
    User,
)
from kalillac_db.repositories.billing import account_lock_statement, lock_billing_operations  # noqa: E402
from kalillac_db.repositories.entitlements import create_default_entitlement  # noqa: E402


# The only permitted destination. Not configurable.
REQUIRED_DATABASE = "kalillac_staging"
REQUIRED_ROLE = "kalillac_staging_app"

# Server-side bounds on every harness connection. The longest deliberate
# hold is HOLD_SECONDS, so these leave ample margin while guaranteeing that
# no statement or lock wait can hang indefinitely. Both differ from the
# operator transaction's own limits (service.OPERATOR_TIMEOUT_STATEMENTS),
# so a check can tell which settings a transaction is running under.
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "45s"

# Deliberate observation window while a lock or fake call is held.
HOLD_SECONDS = 1.5

# Upper bound on any in-worker wait for a release signal.
WAIT_TIMEOUT = 20.0

# Upper bound on joining all workers after a check.
WORKER_JOIN_TIMEOUT = 60.0

PRICE = "price_verify_paid"
SIGNATURE = "verify-signature"
URLS = dict(
    success_url="https://staging.invalid/billing/success",
    cancel_url="https://staging.invalid/billing/cancel",
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_ABORTED = 3


class WorkerStillActive(RuntimeError):
    """A worker thread could not be stopped; continuing would be unsafe."""


def wait_or_fail(event: threading.Event, what: str) -> None:
    if not event.wait(timeout=WAIT_TIMEOUT):
        raise AssertionError(f"timed out waiting for {what}")


# --- fake Stripe (in-process; never contacts Stripe) ---------------------------------


@dataclass
class FakeStripe:
    """Stripe stand-in. Checkout creation honors idempotency keys (same key
    -> same session, atomically); a hold can pause calls in flight."""

    subscriptions: dict = field(default_factory=dict)
    sessions_by_key: dict = field(default_factory=dict)
    sessions_by_id: dict = field(default_factory=dict)
    checkout_calls: list = field(default_factory=list)
    retrieve_calls: list = field(default_factory=list)
    checkout_retrieve_calls: list = field(default_factory=list)
    hold_create: threading.Event | None = None
    retrieve_hook: object = None
    fail_retrieve: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def create_checkout_session(self, **kwargs):
        with self.lock:
            self.checkout_calls.append(kwargs)

        if self.hold_create is not None:
            wait_or_fail(self.hold_create, "checkout hold release")

        key = kwargs["idempotency_key"]

        with self.lock:
            if key not in self.sessions_by_key:
                # Globally unique: the column has a unique constraint and
                # earlier checks' sessions remain stored until cleanup.
                session_id = f"cs_verify_{uuid.uuid4().hex}"
                self.sessions_by_key[key] = session_id
                self.sessions_by_id[session_id] = CheckoutSessionState(
                    session_id=session_id,
                    status="open",
                    url=f"https://checkout.invalid/{session_id}",
                    expires_at=None,
                    subscription_id=None,
                )
            return self.sessions_by_id[self.sessions_by_key[key]]

    def retrieve_checkout_session(self, session_id):
        with self.lock:
            self.checkout_retrieve_calls.append(session_id)
        return self.sessions_by_id[session_id]

    def create_portal_session(self, **kwargs):  # pragma: no cover - unused
        raise AssertionError("portal not exercised")

    def retrieve_subscription(self, subscription_id):
        with self.lock:
            self.retrieve_calls.append(subscription_id)

        if self.fail_retrieve:
            raise BillingProviderError()

        if self.retrieve_hook is not None:
            return self.retrieve_hook(subscription_id)

        return self.subscriptions[subscription_id]

    def parse_webhook(self, payload, signature):
        if signature != SIGNATURE:
            raise InvalidWebhookSignature()

        data = json.loads(payload)
        return WebhookEvent(
            event_id=data["id"],
            event_type=data["type"],
            subscription_id=data.get("subscription"),
            customer_id=data.get("customer"),
            kalillac_user_id=data.get("user"),
            livemode=data.get("livemode", False),
        )


# --- harness context ------------------------------------------------------------------


@dataclass
class Context:
    engine: object
    factory: sessionmaker
    run_id: str
    user_ids: list = field(default_factory=list)
    counter: int = 0
    worker_join_timeout: float = WORKER_JOIN_TIMEOUT
    # Per-check resources, settled by the runner after every check.
    workers: list = field(default_factory=list)
    holds: list = field(default_factory=list)
    patches: list = field(default_factory=list)

    def email(self) -> str:
        self.counter += 1
        return f"billing-verify+{self.run_id}-{self.counter}@example.invalid"

    def event_id(self, name: str) -> str:
        return f"evt_verify_{self.run_id}_{name}"

    def sub_id(self, name: str) -> str:
        return f"sub_verify_{self.run_id}_{name}"

    def customer_id(self, user_id: uuid.UUID) -> str:
        # One fake Stripe customer per test account: a customer shared
        # across accounts is (correctly) refused as belonging elsewhere.
        return f"cus_verify_{self.run_id}_{user_id.hex[:12]}"

    def hold(self) -> threading.Event:
        """A release signal the runner always sets after the check."""

        event = threading.Event()
        self.holds.append(event)
        return event

    def start(self, target):
        """Start a tracked worker; the runner joins it after the check."""

        box = {}

        def run():
            try:
                box["value"] = target()
            except BaseException as exc:  # reported via finish()
                box["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        self.workers.append(thread)
        thread.start()
        return thread, box

    def patch(self, owner, name, value) -> None:
        """Monkeypatch restored by the runner only after workers stop."""

        self.patches.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def settle(self) -> list:
        """Release every hold, join every worker (bounded), then restore
        patches. Returns workers still alive; patches are left in place
        (and the run must abort) if any remain."""

        for event in self.holds:
            event.set()

        deadline = time.monotonic() + self.worker_join_timeout

        for thread in self.workers:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

        alive = [thread for thread in self.workers if thread.is_alive()]

        if alive:
            return alive

        for owner, name, original in reversed(self.patches):
            setattr(owner, name, original)

        self.workers.clear()
        self.holds.clear()
        self.patches.clear()
        return []


def finish(thread, box, timeout=WAIT_TIMEOUT):
    thread.join(timeout=timeout)
    if thread.is_alive():
        raise AssertionError("worker did not finish in time")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def add_user(ctx: Context) -> uuid.UUID:
    user_id = uuid.uuid4()

    with ctx.factory() as session, session.begin():
        session.add(User(id=user_id, email=ctx.email(), password_hash="verify-not-a-hash"))
        session.flush()
        create_default_entitlement(session, user_id)

    ctx.user_ids.append(user_id)
    return user_id


def subscription(ctx, user_id, name, status):
    return SubscriptionState(
        subscription_id=ctx.sub_id(name),
        customer_id=ctx.customer_id(user_id),
        status=status,
        price_id=PRICE,
        cancel_at_period_end=False,
        current_period_end=datetime(2026, 12, 1, tzinfo=timezone.utc),
        kalillac_user_id=str(user_id),
    )


def deliver(ctx, stripe, user_id, event_name, sub_name,
            event_type="customer.subscription.updated", factory=None):
    payload = json.dumps(
        {
            "id": ctx.event_id(event_name),
            "type": event_type,
            "subscription": ctx.sub_id(sub_name),
            "customer": ctx.customer_id(user_id),
            "user": str(user_id),
        }
    ).encode()

    return process_webhook(
        payload,
        SIGNATURE,
        gateway=stripe,
        session_factory=factory or ctx.factory,
        allowed_price_ids=frozenset({PRICE}),
        livemode=False,
    ).result


def checkout(ctx, stripe, user_id):
    return start_checkout(
        user_id,
        gateway=stripe,
        session_factory=ctx.factory,
        price_id=PRICE,
        **URLS,
    )


def account_state(ctx, user_id):
    with ctx.factory() as session:
        billing = session.get(AccountBilling, user_id)
        entitlement = session.get(AccountEntitlement, user_id)

        return {
            "billing": None if billing is None else {
                c.name: getattr(billing, c.name) for c in AccountBilling.__table__.columns
            },
            "entitlement": {
                c.name: getattr(entitlement, c.name)
                for c in AccountEntitlement.__table__.columns
            },
        }


def event_recorded(ctx, name) -> bool:
    with ctx.factory() as session:
        return session.get(StripeWebhookEvent, ctx.event_id(name)) is not None


@contextmanager
def account_row_locked(ctx, user_id):
    """Hold the account's FOR UPDATE lock on a separate connection. The
    lock is always released when the block exits, including on failure."""

    connection = ctx.engine.connect()
    transaction = connection.begin()
    try:
        connection.execute(account_lock_statement(user_id))
        yield
    finally:
        transaction.rollback()
        connection.close()


@contextmanager
def billing_gate_held(ctx, user_id):
    """Hold the account's billing gate (lock_billing_operations) on a separate connection, released when the
    block exits, including on failure."""

    with ctx.factory() as session:
        transaction = session.begin()
        try:
            lock_billing_operations(session, user_id)
            yield
        finally:
            transaction.rollback()


# --- checks -------------------------------------------------------------------------------


def check_runtime_privileges(ctx):
    """Runtime role: DML on the two billing tables, nothing more."""

    with ctx.engine.connect() as connection:
        def privilege(sql):
            return connection.execute(text(sql)).scalar()

        for table in ("kalillac.account_billing", "kalillac.stripe_webhook_events"):
            for granted in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert privilege(
                    f"SELECT has_table_privilege(current_user, '{table}', '{granted}')"
                ), f"missing {granted} on {table}"
            for denied in ("TRUNCATE", "REFERENCES", "TRIGGER"):
                assert not privilege(
                    f"SELECT has_table_privilege(current_user, '{table}', '{denied}')"
                ), f"unexpected {denied} on {table}"

        for denied in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert not privilege(
                "SELECT has_table_privilege(current_user, "
                f"'kalillac.alembic_version', '{denied}')"
            ), f"unexpected {denied} on alembic_version"

        assert not privilege(
            "SELECT has_schema_privilege(current_user, 'kalillac', 'CREATE')"
        ), "runtime role can CREATE in schema"


def check_cascade_rolled_back(ctx):
    """Deleting a user cascades to its billing row (inside a rolled-back
    transaction, so nothing persists)."""

    user_id = uuid.uuid4()

    with ctx.factory() as session:
        transaction = session.begin()
        try:
            session.add(User(id=user_id, email=ctx.email(), password_hash="x"))
            session.flush()
            session.add(AccountBilling(user_id=user_id, stripe_customer_id=None))
            session.flush()
            session.execute(delete(User).where(User.id == user_id))
            remaining = session.scalar(
                select(func.count()).select_from(AccountBilling).where(
                    AccountBilling.user_id == user_id
                )
            )
            assert remaining == 0, "billing row survived user delete"
        finally:
            transaction.rollback()

    with ctx.factory() as session:
        assert session.get(User, user_id) is None


def check_concurrent_checkout_single_session(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe(hold_create=ctx.hold())

    workers = [ctx.start(lambda: checkout(ctx, stripe, user_id)) for _ in range(8)]
    time.sleep(HOLD_SECONDS)
    stripe.hold_create.set()
    results = [finish(thread, box) for thread, box in workers]

    with ctx.factory() as session:
        attempt = session.get(AccountBilling, user_id).checkout_attempt_id

    keys = {call["idempotency_key"] for call in stripe.checkout_calls}
    assert keys == {checkout_idempotency_key(user_id, attempt)}, keys
    assert len(stripe.sessions_by_key) == 1
    assert {r.outcome for r in results} == {"url"}
    assert len({r.url for r in results}) == 1


def check_checkout_waits_for_account_lock(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()

    with account_row_locked(ctx, user_id):
        thread, box = ctx.start(lambda: checkout(ctx, stripe, user_id))
        time.sleep(HOLD_SECONDS)
        assert thread.is_alive(), "checkout did not wait for the row lock"
        assert stripe.checkout_calls == []

    assert finish(thread, box).outcome == "url"


def check_lock_is_per_account(ctx):
    locked_user = add_user(ctx)
    other_user = add_user(ctx)
    stripe = FakeStripe()

    with account_row_locked(ctx, locked_user):
        # Bounded: the other account must complete while A stays locked.
        thread, box = ctx.start(lambda: checkout(ctx, stripe, other_user))
        thread.join(timeout=2 * HOLD_SECONDS)
        assert not thread.is_alive(), "other account blocked by A's lock"

    assert finish(thread, box).outcome == "url"


def check_duplicate_webhook_reconciles_once(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()
    stripe.subscriptions[ctx.sub_id("dup")] = subscription(ctx, user_id, "dup", "active")
    first_fetched = threading.Event()
    release = ctx.hold()

    def held_retrieve(subscription_id):
        if not first_fetched.is_set():
            first_fetched.set()
            wait_or_fail(release, "duplicate-test release")
        return stripe.subscriptions[subscription_id]

    stripe.retrieve_hook = held_retrieve

    one = ctx.start(lambda: deliver(ctx, stripe, user_id, "dup", "dup",
                                    "customer.subscription.created"))
    wait_or_fail(first_fetched, "first delivery to fetch")

    # The second delivery passes the pre-lock check (nothing committed yet)
    # and must then wait on the account row lock.
    two = ctx.start(lambda: deliver(ctx, stripe, user_id, "dup", "dup",
                                    "customer.subscription.created"))
    time.sleep(HOLD_SECONDS)
    assert two[0].is_alive(), "duplicate did not wait for the row lock"

    release.set()
    results = sorted([finish(*one), finish(*two)])

    assert results == ["duplicate", "processed"], results
    assert stripe.retrieve_calls == [ctx.sub_id("dup")]

    with ctx.factory() as session:
        count = session.scalar(
            select(func.count()).select_from(StripeWebhookEvent).where(
                StripeWebhookEvent.event_id == ctx.event_id("dup")
            )
        )
    assert count == 1

    # The paid entitlement carries its bounded expiry (TIMESTAMPTZ round trip).
    entitlement = account_state(ctx, user_id)["entitlement"]
    assert entitlement["tier"] == "paid"
    assert entitlement["expires_at"] == (
        datetime(2026, 12, 1, tzinfo=timezone.utc) + PAID_ENTITLEMENT_GRACE
    ), entitlement["expires_at"]


def check_fetch_after_lock_ordering(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()
    truth = {"status": "active"}
    first_fetched = threading.Event()
    release = ctx.hold()

    def retrieve(subscription_id):
        state = subscription(ctx, user_id, "order", truth["status"])
        if not first_fetched.is_set():
            first_fetched.set()
            wait_or_fail(release, "ordering-test release")
        return state

    stripe.retrieve_hook = retrieve

    older = ctx.start(lambda: deliver(ctx, stripe, user_id, "order_old", "order"))
    wait_or_fail(first_fetched, "older event to fetch")

    truth["status"] = "canceled"
    newer = ctx.start(lambda: deliver(ctx, stripe, user_id, "order_new", "order",
                                      "customer.subscription.deleted"))
    time.sleep(HOLD_SECONDS)

    assert newer[0].is_alive(), "second event was not serialized"
    assert len(stripe.retrieve_calls) == 1, "second event fetched before the lock"

    release.set()
    assert finish(*older) == "processed"
    assert finish(*newer) == "processed"

    state = account_state(ctx, user_id)
    assert state["billing"]["subscription_status"] == "canceled"
    assert state["entitlement"]["tier"] == "free"


def check_rollback_on_fetch_failure(ctx):
    user_id = add_user(ctx)
    before = account_state(ctx, user_id)
    stripe = FakeStripe(fail_retrieve=True)
    stripe.subscriptions[ctx.sub_id("fail")] = subscription(ctx, user_id, "fail", "active")

    try:
        deliver(ctx, stripe, user_id, "fail_fetch", "fail")
    except BillingProviderError:
        pass
    else:
        raise AssertionError("fetch failure did not propagate")

    assert not event_recorded(ctx, "fail_fetch")
    assert account_state(ctx, user_id) == before


def check_rollback_after_partial_write(ctx):
    user_id = add_user(ctx)
    before = account_state(ctx, user_id)
    stripe = FakeStripe()
    stripe.subscriptions[ctx.sub_id("partial")] = subscription(
        ctx, user_id, "partial", "active"
    )

    def failing(*args, **kwargs):
        raise RuntimeError("simulated failure after billing upsert")

    # Restored by the runner after all workers have stopped.
    ctx.patch(service, "set_entitlement_tier", failing)

    try:
        deliver(ctx, stripe, user_id, "partial", "partial")
    except RuntimeError:
        pass
    else:
        raise AssertionError("partial failure did not propagate")

    # The billing upsert in the same transaction was rolled back too.
    assert not event_recorded(ctx, "partial")
    assert account_state(ctx, user_id) == before


def check_older_subscription_protection(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()

    stripe.subscriptions[ctx.sub_id("A")] = subscription(ctx, user_id, "A", "active")
    assert deliver(ctx, stripe, user_id, "A_on", "A",
                   "customer.subscription.created") == "processed"
    stripe.subscriptions[ctx.sub_id("A")] = subscription(ctx, user_id, "A", "canceled")
    assert deliver(ctx, stripe, user_id, "A_off", "A",
                   "customer.subscription.deleted") == "processed"
    stripe.subscriptions[ctx.sub_id("B")] = subscription(ctx, user_id, "B", "incomplete")
    assert deliver(ctx, stripe, user_id, "B_on", "B",
                   "customer.subscription.created") == "processed"

    before = account_state(ctx, user_id)
    assert before["billing"]["stripe_subscription_id"] == ctx.sub_id("B")

    # Delayed event for A: Stripe's current state for A is canceled.
    assert deliver(ctx, stripe, user_id, "A_late", "A") == "ignored_historical"
    assert account_state(ctx, user_id) == before
    assert event_recorded(ctx, "A_late")

    # A different nonterminal subscription is a conflict: nothing written.
    stripe.subscriptions[ctx.sub_id("C")] = subscription(ctx, user_id, "C", "active")
    try:
        deliver(ctx, stripe, user_id, "C_on", "C", "customer.subscription.created")
    except ReconciliationConflict:
        pass
    else:
        raise AssertionError("conflict was not raised")

    assert account_state(ctx, user_id) == before
    assert not event_recorded(ctx, "C_on")

    # And Checkout stays blocked for the unresolved subscription.
    calls_before = len(stripe.checkout_calls)
    assert checkout(ctx, stripe, user_id).outcome == "subscription_unresolved"
    assert len(stripe.checkout_calls) == calls_before


# --- operator reconciliation ------------------------------------------------------------


def reconcile(ctx, stripe, user_id):
    return reconcile_account(
        user_id,
        gateway=stripe,
        session_factory=ctx.factory,
        allowed_price_ids=frozenset({PRICE}),
    ).result


def completed_checkout(ctx, stripe, user_id, sub_name, **overrides):
    """A stored Checkout Session (created through start_checkout) that
    Stripe now reports complete, whose webhook never arrived."""

    assert checkout(ctx, stripe, user_id).outcome == "url"

    with ctx.factory() as session:
        session_id = session.get(AccountBilling, user_id).stripe_checkout_session_id

    stripe.sessions_by_id[session_id] = CheckoutSessionState(
        session_id=session_id,
        status="complete",
        url=None,
        expires_at=None,
        subscription_id=ctx.sub_id(sub_name),
    )
    state = subscription(ctx, user_id, sub_name, "active")
    stripe.subscriptions[ctx.sub_id(sub_name)] = (
        dataclasses.replace(state, **overrides) if overrides else state
    )
    return session_id


def tagged_event_count(ctx) -> int:
    prefix = f"evt_verify_{ctx.run_id}_"

    with ctx.factory() as session:
        return session.scalar(
            select(func.count()).select_from(StripeWebhookEvent).where(
                func.substr(StripeWebhookEvent.event_id, 1, len(prefix)) == prefix
            )
        )


def wait_for_lock_waiter(ctx) -> None:
    """Return once another harness connection is waiting on a lock, as
    PostgreSQL itself reports it. The deadline only bounds a hung check."""

    deadline = time.monotonic() + WAIT_TIMEOUT

    with ctx.engine.connect() as connection:
        while True:
            waiting = connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE usename = current_user "
                    "AND application_name = 'kalillac-billing-verify' "
                    "AND wait_event_type = 'Lock' "
                    "AND pid <> pg_backend_pid()"
                )
            ).scalar()
            connection.rollback()

            if waiting:
                return

            if time.monotonic() > deadline:
                raise AssertionError("no connection waited for the account lock")

            time.sleep(0.05)


def check_operator_recovers_missed_webhook(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()
    completed_checkout(ctx, stripe, user_id, "recover")
    events_before = tagged_event_count(ctx)

    assert reconcile(ctx, stripe, user_id) == "checkout_recovered"

    state = account_state(ctx, user_id)
    assert state["billing"]["stripe_subscription_id"] == ctx.sub_id("recover")
    assert state["billing"]["stripe_customer_id"] == ctx.customer_id(user_id)
    assert state["billing"]["subscription_status"] == "active"
    assert state["billing"]["stripe_checkout_session_id"] is None
    assert state["billing"]["checkout_attempt_id"] is None
    assert state["entitlement"]["tier"] == "paid"
    assert state["entitlement"]["expires_at"] == (
        datetime(2026, 12, 1, tzinfo=timezone.utc) + PAID_ENTITLEMENT_GRACE
    ), state["entitlement"]["expires_at"]
    # No synthetic webhook event is recorded.
    assert tagged_event_count(ctx) == events_before

    # A rerun only refreshes the now-linked subscription.
    assert reconcile(ctx, stripe, user_id) == "subscription_reconciled"
    rerun = account_state(ctx, user_id)["entitlement"]
    assert (rerun["tier"], rerun["expires_at"]) == (
        state["entitlement"]["tier"], state["entitlement"]["expires_at"]
    )

    # Without owner metadata, nothing is linked.
    other = add_user(ctx)
    completed_checkout(ctx, stripe, other, "unowned", kalillac_user_id=None)
    before = account_state(ctx, other)

    try:
        reconcile(ctx, stripe, other)
    except ReconciliationRefused as refused:
        assert refused.code == "owner_metadata_missing"
    else:
        raise AssertionError("unowned subscription was linked")

    assert account_state(ctx, other) == before


def check_operator_waits_for_account_lock(ctx):
    """The billing gate orders the operator before any Stripe call; the account's user row (which customer
    sign-in locks) is locked only at its commit, after Stripe answered, never across the provider call."""
    user_id = add_user(ctx)
    stripe = FakeStripe()
    stripe.subscriptions[ctx.sub_id("op_wait")] = subscription(
        ctx, user_id, "op_wait", "active"
    )
    assert deliver(ctx, stripe, user_id, "op_wait", "op_wait",
                   "customer.subscription.created") == "processed"
    calls_before = len(stripe.retrieve_calls)

    with billing_gate_held(ctx, user_id):
        thread, box = ctx.start(lambda: reconcile(ctx, stripe, user_id))
        wait_for_lock_waiter(ctx)
        assert thread.is_alive()
        # Waiting on the billing gate, before any Stripe call.
        assert len(stripe.retrieve_calls) == calls_before

    assert finish(thread, box) == "subscription_reconciled"
    assert len(stripe.retrieve_calls) == calls_before + 1

    with account_row_locked(ctx, user_id):
        thread, box = ctx.start(lambda: reconcile(ctx, stripe, user_id))
        wait_for_lock_waiter(ctx)
        assert thread.is_alive()
        # Stripe was read without the row; only the commit waits for it.
        assert len(stripe.retrieve_calls) == calls_before + 2

    assert finish(thread, box) == "subscription_reconciled"


def check_webhook_and_operator_serialize(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()
    truth = {"status": "active"}
    first_fetched = threading.Event()
    release = ctx.hold()

    def retrieve(subscription_id):
        state = subscription(ctx, user_id, "serial", truth["status"])
        if not first_fetched.is_set():
            first_fetched.set()
            wait_or_fail(release, "serialize-test release")
        return state

    stripe.retrieve_hook = retrieve

    webhook = ctx.start(lambda: deliver(ctx, stripe, user_id, "serial", "serial",
                                        "customer.subscription.created"))
    wait_or_fail(first_fetched, "webhook to fetch")

    operator = ctx.start(lambda: reconcile(ctx, stripe, user_id))
    wait_for_lock_waiter(ctx)
    assert len(stripe.retrieve_calls) == 1, "operator fetched before the lock"

    # Stripe's truth changes before the webhook commits its older fetch.
    truth["status"] = "canceled"
    release.set()

    assert finish(*webhook) == "processed"
    assert finish(*operator) == "subscription_reconciled"
    assert len(stripe.retrieve_calls) == 2

    # The operator read after the webhook committed: the newer state wins.
    state = account_state(ctx, user_id)
    assert state["billing"]["subscription_status"] == "canceled"
    assert state["entitlement"]["tier"] == "free"
    assert state["entitlement"]["expires_at"] is None
    assert event_recorded(ctx, "serial")


def check_operator_rollback_on_failure(ctx):
    user_id = add_user(ctx)
    stripe = FakeStripe()
    completed_checkout(ctx, stripe, user_id, "op_fail")
    before = account_state(ctx, user_id)
    assert before["billing"]["stripe_checkout_session_id"] is not None

    stripe.fail_retrieve = True
    try:
        reconcile(ctx, stripe, user_id)
    except BillingProviderError:
        pass
    else:
        raise AssertionError("provider failure did not propagate")
    assert account_state(ctx, user_id) == before
    stripe.fail_retrieve = False

    stripe.subscriptions[ctx.sub_id("op_fail")] = dataclasses.replace(
        stripe.subscriptions[ctx.sub_id("op_fail")], current_period_end=None
    )
    try:
        reconcile(ctx, stripe, user_id)
    except SubscriptionStateInvalid:
        pass
    else:
        raise AssertionError("invalid period end did not propagate")
    assert account_state(ctx, user_id) == before

    stripe.subscriptions[ctx.sub_id("op_fail")] = subscription(
        ctx, user_id, "op_fail", "active"
    )

    def failing(*args, **kwargs):
        raise RuntimeError("simulated entitlement write failure")

    # Restored by the runner after all workers have stopped.
    ctx.patch(service, "set_entitlement_tier", failing)

    try:
        reconcile(ctx, stripe, user_id)
    except RuntimeError:
        pass
    else:
        raise AssertionError("entitlement failure did not propagate")

    # The billing link and checkout clear were rolled back with it.
    assert account_state(ctx, user_id) == before


def check_operator_lock_is_per_account(ctx):
    locked_user = add_user(ctx)
    other_user = add_user(ctx)
    stripe = FakeStripe()
    stripe.subscriptions[ctx.sub_id("op_other")] = subscription(
        ctx, other_user, "op_other", "active"
    )
    assert deliver(ctx, stripe, other_user, "op_other", "op_other",
                   "customer.subscription.created") == "processed"

    with account_row_locked(ctx, locked_user):
        # Bounded only against a hang: it must complete while A stays locked.
        thread, box = ctx.start(lambda: reconcile(ctx, stripe, other_user))
        thread.join(timeout=WAIT_TIMEOUT)
        assert not thread.is_alive(), "other account blocked by A's lock"

    assert finish(thread, box) == "subscription_reconciled"


def show_timeouts(session_or_connection):
    return (
        session_or_connection.execute(text("SHOW lock_timeout")).scalar(),
        session_or_connection.execute(text("SHOW statement_timeout")).scalar(),
    )


def check_operator_transaction_limits(ctx):
    """The timeout contract (kalillac_billing.deadlines): every billing transaction, a webhook's and the
    operator's alike, sets lock_timeout BILLING_LOCK_TIMEOUT and statement_timeout BILLING_STATEMENT_TIMEOUT at
    its start (each shortened to the operation's remaining time, never lengthened; these operations have far
    more time left), whatever the connection's own settings, and the limits end with the transaction: the same
    connection has its own settings back afterwards. (Before webhooks set the billing limits, ed3e222, this
    check expected a webhook to keep the connection's settings; that contract no longer exists.)

    Observed where the account row is locked (lock_account, at the end of the transaction), on one pinned
    connection per operation, whose own settings (this harness's LOCK_TIMEOUT, STATEMENT_TIMEOUT) differ."""

    from kalillac_billing.deadlines import BILLING_LOCK_TIMEOUT, BILLING_STATEMENT_TIMEOUT

    limits = (BILLING_LOCK_TIMEOUT, BILLING_STATEMENT_TIMEOUT)
    own = (LOCK_TIMEOUT, STATEMENT_TIMEOUT)
    assert limits != own, (limits, own)               # Otherwise this check could not tell them apart.
    user_id = add_user(ctx)
    stripe = FakeStripe()
    stripe.subscriptions[ctx.sub_id("limits")] = subscription(
        ctx, user_id, "limits", "active"
    )
    seen = []
    real_lock = service.lock_account

    def observing_lock(session, locked_user):
        # Runs where the account lock is requested, inside the transaction.
        seen.append(show_timeouts(session))
        return real_lock(session, locked_user)

    # Restored by the runner after all workers have stopped.
    ctx.patch(service, "lock_account", observing_lock)

    def pinned(operation):
        """The operation on one connection; its settings are read again once the operation's transactions
        have ended."""
        with ctx.engine.connect() as connection:
            assert show_timeouts(connection) == own
            connection.rollback()
            result = operation(sessionmaker(bind=connection, expire_on_commit=False))
            after = show_timeouts(connection)
            connection.rollback()
        return result, after

    result, after = pinned(lambda factory: deliver(ctx, stripe, user_id, "limits", "limits",
                                                   "customer.subscription.created", factory=factory))
    assert result == "processed" and seen == [limits] and after == own, (result, seen, after)

    result, after = pinned(lambda factory: reconcile_account(
        user_id, gateway=stripe, session_factory=factory, allowed_price_ids=frozenset({PRICE})).result)
    assert result == "subscription_reconciled" and seen[1] == limits and after == own, (result, seen, after)

    result, after = pinned(lambda factory: deliver(ctx, stripe, user_id, "limits_again", "limits",
                                                   factory=factory))
    assert result == "processed" and seen[2] == limits and after == own, (result, seen, after)


def check_operator_lock_timeout_is_bounded(ctx):
    """A held billing gate ends the operator wait at its own 5s lock_timeout with ReconciliationBusy before
    any Stripe call; a held account row (taken only at the commit) ends it the same way after Stripe was
    read. Nothing changes in either case."""

    user_id = add_user(ctx)
    stripe = FakeStripe()
    completed_checkout(ctx, stripe, user_id, "busy")
    before = account_state(ctx, user_id)
    checkout_calls = len(stripe.checkout_retrieve_calls)
    events_before = tagged_event_count(ctx)

    for held, read in ((billing_gate_held, False), (account_row_locked, True)):
        with held(ctx, user_id):
            started = time.monotonic()
            thread, box = ctx.start(lambda: reconcile(ctx, stripe, user_id))
            # PostgreSQL itself reports the operator waiting on the lock.
            wait_for_lock_waiter(ctx)
            thread.join(timeout=WAIT_TIMEOUT)
            assert not thread.is_alive(), "operator wait was not bounded"
            elapsed = time.monotonic() - started

        assert isinstance(box.get("error"), ReconciliationBusy), box
        # Ended by the operator's 5s limit, not the harness's own 10s.
        assert elapsed < 9.0, elapsed
        assert account_state(ctx, user_id) == before
        assert tagged_event_count(ctx) == events_before
        if not read:
            assert len(stripe.checkout_retrieve_calls) == checkout_calls
            assert stripe.retrieve_calls == []
        else:
            assert len(stripe.checkout_retrieve_calls) > checkout_calls


CHECKS = [
    check_runtime_privileges,
    check_cascade_rolled_back,
    check_concurrent_checkout_single_session,
    check_checkout_waits_for_account_lock,
    check_lock_is_per_account,
    check_duplicate_webhook_reconciles_once,
    check_fetch_after_lock_ordering,
    check_rollback_on_fetch_failure,
    check_rollback_after_partial_write,
    check_older_subscription_protection,
    check_operator_recovers_missed_webhook,
    check_operator_waits_for_account_lock,
    check_webhook_and_operator_serialize,
    check_operator_rollback_on_failure,
    check_operator_lock_is_per_account,
    check_operator_transaction_limits,
    check_operator_lock_timeout_is_bounded,
]


# --- runner ------------------------------------------------------------------------------


def run_checks(ctx, checks) -> int:
    """Run checks in order. After each one, settle every worker before
    anything else happens; abort if any cannot be stopped."""

    failures = 0

    for check in checks:
        try:
            check(ctx)
            print(f"PASS {check.__name__}")
        except BaseException:
            failures += 1
            print(f"FAIL {check.__name__}")
            traceback.print_exc(limit=3)
        finally:
            alive = ctx.settle()

        if alive:
            raise WorkerStillActive(
                f"{len(alive)} worker(s) still active after {check.__name__}"
            )

    return failures


def cleanup(ctx) -> None:
    """Delete only this run's records, then prove none remain."""

    if any(thread.is_alive() for thread in ctx.workers):
        raise WorkerStillActive("refusing cleanup while workers are active")

    email_prefix = f"billing-verify+{ctx.run_id}-"
    event_prefix = f"evt_verify_{ctx.run_id}_"

    def email_match():
        return func.substr(User.email, 1, len(email_prefix)) == email_prefix

    def event_match():
        return (
            func.substr(StripeWebhookEvent.event_id, 1, len(event_prefix))
            == event_prefix
        )

    with ctx.factory() as session, session.begin():
        session.execute(delete(StripeWebhookEvent).where(event_match()))
        # Users cascade to entitlement, billing, sessions, and usage rows.
        session.execute(delete(User).where(email_match()))

    with ctx.factory() as session:
        leftover_users = session.scalar(
            select(func.count()).select_from(User).where(email_match())
        )
        leftover_events = session.scalar(
            select(func.count()).select_from(StripeWebhookEvent).where(event_match())
        )
        leftover_billing = session.scalar(
            select(func.count()).select_from(AccountBilling).where(
                AccountBilling.user_id.in_(ctx.user_ids)
            )
        ) if ctx.user_ids else 0

    print(
        "cleanup: remaining tagged users=%d events=%d billing=%d"
        % (leftover_users, leftover_events, leftover_billing)
    )

    if leftover_users or leftover_events or leftover_billing:
        raise SystemExit("CLEANUP INCOMPLETE")


def execute(ctx, checks) -> int:
    """Run checks, then clean up only if every worker has stopped."""

    try:
        failures = run_checks(ctx, checks)
    except WorkerStillActive as exc:
        print(f"ABORT: {exc}")
        print(
            "cleanup SKIPPED while workers may still hold connections; "
            f"run the manual cleanup for run id {ctx.run_id}"
        )
        return EXIT_ABORTED

    cleanup(ctx)
    print(f"RESULT: {len(checks) - failures}/{len(checks)} checks passed")
    return EXIT_FAILED if failures else EXIT_OK


# --- startup validation, connection, main ------------------------------------------------


def refuse(message: str):
    print(f"REFUSING: {message}")
    raise SystemExit(EXIT_REFUSED)


def require_assertions() -> None:
    if sys.flags.optimize or not __debug__:
        refuse("Python optimization (-O) is enabled; assertions would be skipped.")


def validate_destination(args, environ) -> None:
    """Staging only. Checked before any password prompt or connection."""

    if args.expect_db != REQUIRED_DATABASE or args.expect_user != REQUIRED_ROLE:
        refuse(
            f"this harness only runs against {REQUIRED_DATABASE} as "
            f"{REQUIRED_ROLE}; --expect-db/--expect-user must name exactly those."
        )

    if environ.get("KALILLAC_DATABASE_URL"):
        refuse("KALILLAC_DATABASE_URL is set; unset it and use KALILLAC_DB_* settings.")

    if environ.get("KALILLAC_DB_NAME") != REQUIRED_DATABASE:
        refuse(f"KALILLAC_DB_NAME must be {REQUIRED_DATABASE}.")

    if environ.get("KALILLAC_DB_USER") != REQUIRED_ROLE:
        refuse(f"KALILLAC_DB_USER must be {REQUIRED_ROLE}.")


def build_engine(environ):
    password = environ.get("KALILLAC_DB_PASSWORD") or getpass.getpass(
        f"{REQUIRED_ROLE} password: "
    )

    url = URL.create(
        drivername="postgresql+psycopg",
        username=REQUIRED_ROLE,
        password=password,
        host=environ.get("KALILLAC_DB_HOST", "127.0.0.1"),
        port=int(environ.get("KALILLAC_DB_PORT", "5432")),
        database=REQUIRED_DATABASE,
    )

    return create_engine(
        url,
        pool_size=12,
        max_overflow=4,
        pool_timeout=10,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 5,
            "application_name": "kalillac-billing-verify",
            # Applied to every harness connection at session start.
            "options": (
                f"-c lock_timeout={LOCK_TIMEOUT} "
                f"-c statement_timeout={STATEMENT_TIMEOUT}"
            ),
        },
    )


def guard(engine) -> None:
    """Confirm the live connection is the required destination."""

    with engine.connect() as connection:
        database, user = connection.execute(
            text("SELECT current_database(), current_user")
        ).one()
        lock_timeout = connection.execute(text("SHOW lock_timeout")).scalar()
        statement_timeout = connection.execute(text("SHOW statement_timeout")).scalar()
        tables = connection.execute(
            text(
                "SELECT to_regclass('kalillac.account_billing') IS NOT NULL, "
                "to_regclass('kalillac.stripe_webhook_events') IS NOT NULL"
            )
        ).one()

    if database != REQUIRED_DATABASE or user != REQUIRED_ROLE:
        refuse(
            f"connected to database {database!r} as {user!r}; "
            f"required {REQUIRED_DATABASE!r} as {REQUIRED_ROLE!r}."
        )

    if lock_timeout != LOCK_TIMEOUT or statement_timeout != STATEMENT_TIMEOUT:
        refuse(
            f"session timeouts not applied (lock_timeout={lock_timeout}, "
            f"statement_timeout={statement_timeout})."
        )

    if not all(tables):
        refuse("migration 0004 tables are not present.")

    print(
        f"guard ok: database={database} user={user} "
        f"lock_timeout={lock_timeout} statement_timeout={statement_timeout}"
    )


def main(argv=None) -> int:
    require_assertions()

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--expect-db", required=True)
    parser.add_argument("--expect-user", required=True)
    args = parser.parse_args(argv)

    validate_destination(args, os.environ)

    engine = build_engine(os.environ)

    try:
        guard(engine)

        ctx = Context(
            engine=engine,
            factory=sessionmaker(bind=engine, expire_on_commit=False),
            run_id=uuid.uuid4().hex[:12],
        )
        print(f"run id: {ctx.run_id}")

        return execute(ctx, CHECKS)
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())

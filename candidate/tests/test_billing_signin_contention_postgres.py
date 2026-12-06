"""Customer sign-in never waits on Stripe, on real disposable PostgreSQL 16 (same account throughout).

Sign-in (the V1 issuance authority, v1_issue_session) and every V1-authorized request lock the account's users
row FOR UPDATE under a 3 s lock limit, and every row-lock mode conflicts with FOR UPDATE. A billing
transaction for the same account that is waiting on Stripe (a webhook, an operator reconciliation, a closure's
customer-wide reading) holds the account's billing gate, not that row: sign-in and authorization complete at
once. The row is locked only at the billing commit (service._AccountSeal), and a closure committed
meanwhile refuses that commit: nothing is kept and nothing was sent to Stripe on it; the redelivery then
applies the closed-account policy, its case included.

The same holds for the subscription changes (the customer's cancel and resume, authorized by the V1 recheck
in a short transaction of its own, and the owner's cancel): they hold the billing gate across Stripe, never the
row. And for a billing transaction that writes the account's first entitlement row before a later Stripe
call: the row is created and committed beforehand (service._seat_entitlement), so the transaction's write is an
UPDATE and takes no KEY SHARE lock on the users row.

Negative controls: the lock billing held before this correction (SELECT ... FOR UPDATE on the users row,
kalillac_db.repositories.billing.account_lock_statement), held across the same wait, makes sign-in time out;
so does the first entitlement INSERT inside the billing transaction (the seat removed); the billing gate
alone does not. Every account and Stripe object is synthetic; no network. Hosted CI only
(skipped without KALILLAC_REGISTRATION_TEST_POSTGRES_URL, like every *_postgres test).
"""
from __future__ import annotations

import json
import threading
import time
import uuid

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import pytest

from kalillac_accounts.auth import AccountIdentity, authorize_original_identity
from kalillac_billing import closure, service
from kalillac_billing.gateway import CheckoutSessionState
from kalillac_db.repositories.billing import BILLING_GATE, account_lock_statement, lock_billing_operations
from test_billing_closure import ALLOWED, Stripe, subscription
from test_billing_closure_postgres import (deliver, own, requested_at, set_billing, signed_in,  # noqa: F401
                                           world)
from test_v1_issuance_postgres import authorized, issue, key
from test_v1_revocation_postgres import admin_sql

SIGN_IN_LOCK_LIMIT = "3s"       # The V1 limit (kalillac_accounts.v1_security).
PROMPT = 2.0                    # Seconds: well inside the limit, far below any provider wait here.
HOLD = 30


class StalledStripe(Stripe):
    """Stripe as a provider that accepted the connection and then stopped answering: each named read waits
    until released, while its caller's billing transaction stays open."""

    def __init__(self, *stalled):
        super().__init__()
        self.stalled = set(stalled)
        self.entered, self.release = threading.Event(), threading.Event()

    def _stall(self, name):
        if name in self.stalled:
            self.entered.set()
            assert self.release.wait(HOLD)

    def retrieve_subscription(self, subscription_id):
        self._stall("subscription")
        return super().retrieve_subscription(subscription_id)

    def list_customer_subscriptions_page(self, **window):
        self._stall("listing")
        return super().list_customer_subscriptions_page(**window)

    def retrieve_checkout_session(self, session_id):
        self._stall("checkout")
        return super().retrieve_checkout_session(session_id)

    def cancel_subscription(self, subscription_id, **kwargs):
        self._stall("change")
        return super().cancel_subscription(subscription_id, **kwargs)

    def resume_subscription(self, subscription_id, **kwargs):
        self._stall("change")
        return super().resume_subscription(subscription_id, **kwargs)


def in_background(target):
    box = {}

    def run():
        try:
            box["value"] = target()
        except BaseException as error:  # Reported to the test.
            box["error"] = error
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def sign_in(w, user, stored):
    """The V1 issuance authority as S under sign-in's lock limit: (outcome or SQLSTATE, seconds)."""
    started = time.monotonic()
    try:
        outcome = issue(w, *key(), user, stored, settings=(f"SET LOCAL lock_timeout = '{SIGN_IN_LOCK_LIMIT}'",))[0]
    except DBAPIError as error:
        outcome = error.orig.sqlstate
    return outcome, time.monotonic() - started


def authorized_promptly(w, user, k):
    started = time.monotonic()
    result = authorized(w, user, k)
    return result, time.monotonic() - started


def gate_held(w, user):
    """Whether some backend holds this account's billing gate (lock_billing_operations)."""
    with w.admin_engine.connect() as c:
        return c.scalar(text(
            "SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype = 'advisory' AND granted"
            " AND classid = :gate AND objsubid = 2"
            " AND objid::bigint = (pg_catalog.hashtext(:u)::bigint & 4294967295)"),
            {"gate": BILLING_GATE, "u": str(user)}) == 1


def subscriber(w, **billing):
    user, stored, k = signed_in(w)
    sub = f"sub_{user.hex[:12]}"
    set_billing(w, user, **billing)
    return user, stored, k, sub


def _webhook(w, stripe, event_id, user, sub, event_type="customer.subscription.updated"):
    payload = json.dumps({"id": event_id, "type": event_type, "subscription": sub,
                          "customer": f"cus_{user.hex[:12]}", "user": str(user)}).encode()
    return service.process_webhook(payload, "valid", gateway=stripe, session_factory=w.runtime_factory,
                                   allowed_price_ids=ALLOWED, livemode=False).result


def _while_stalled(w, stripe, user, stored, k, operation):
    """Run a billing operation until it waits on Stripe; then sign in and authorize the same account."""
    thread, box = in_background(operation)
    try:
        assert stripe.entered.wait(HOLD), box
        assert gate_held(w, user)                       # The billing transaction is open and ordered.
        signed = sign_in(w, user, stored)
        checked = authorized_promptly(w, user, k)
    finally:
        stripe.release.set()
        thread.join(HOLD)
    assert not thread.is_alive()
    return signed, checked, box


# --- the correction ---------------------------------------------------------------------------------------


def test_sign_in_completes_while_a_webhook_for_the_same_account_waits_on_stripe(world):
    w = world
    user, stored, k, sub = subscriber(w, stripe_subscription_id="sub", subscription_status="active")
    stripe = StalledStripe("subscription")
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    (outcome, seconds), (allowed, checked), box = _while_stalled(
        w, stripe, user, stored, k, lambda: _webhook(w, stripe, "evt_contention_webhook", user, sub))
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    assert box == {"value": "processed"}


def test_sign_in_completes_while_an_operator_reconciliation_waits_on_stripe(world):
    w = world
    user, stored, k, sub = subscriber(w, stripe_subscription_id="sub", subscription_status="active")
    stripe = StalledStripe("subscription")
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    (outcome, seconds), (allowed, checked), box = _while_stalled(
        w, stripe, user, stored, k,
        lambda: service.reconcile_account(user, gateway=stripe, session_factory=w.runtime_factory,
                                          allowed_price_ids=ALLOWED).result)
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    assert box == {"value": "subscription_reconciled"}


def test_sign_in_completes_while_a_closure_reads_the_customer_from_stripe(world):
    """The closure's customer-wide reading (A3) runs under the billing gate the closure keeps until its
    deletion request; the account row is free meanwhile. The closure then completes as before."""
    w = world
    user, stored, k, _ = subscriber(w)                  # A Stripe customer, nothing owed.
    stripe = StalledStripe("listing")
    operation = uuid.uuid4()
    (outcome, seconds), (allowed, checked), box = _while_stalled(
        w, stripe, user, stored, k,
        lambda: closure.refresh_before_closure(user, operation, lambda: own(w, operation, k, stored),
                                               gateway=stripe, session_factory=w.runtime_factory,
                                               allowed_price_ids=ALLOWED))
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    code, result = box["value"]
    assert code == "nothing_to_reconcile" and result[0] == "requested"
    assert requested_at(w, user) is not None


def test_a_closure_committed_while_a_purchase_waits_on_stripe_refuses_the_purchase_commit(world, capsys):
    """Closure still serializes with billing, at the billing commit: the purchase's transaction decided on an
    open account, so its commit is refused (busy: nothing recorded, nothing sent to Stripe) and Stripe
    redelivers; the redelivery sees the closure, ends the subscription at period end and opens the owner's
    case. Before this correction the closure waited on the users row instead (and sign-in with it)."""
    w = world
    user, stored, k = signed_in(w)
    sub = f"sub_{user.hex[:12]}"
    stripe = StalledStripe("subscription")
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    thread, box = in_background(lambda: deliver(w, stripe, "evt_contention_race", user, sub))
    try:
        assert stripe.entered.wait(HOLD)
        started = time.monotonic()
        assert own(w, uuid.uuid4(), k, stored)[0] == "requested"      # Not waiting on the purchase.
        assert time.monotonic() - started < PROMPT
    finally:
        stripe.release.set()
        thread.join(HOLD)
    assert isinstance(box.get("error"), service.ReconciliationBusy)
    assert stripe.changes == []
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.stripe_webhook_events WHERE event_id = :e"),
                        {"e": "evt_contention_race"}) == 0
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_billing WHERE user_id = :u"), {"u": user}) == 0
        assert c.scalar(text("SELECT count(*) FROM kalillac.billing_cases WHERE user_id = :u"), {"u": user}) == 0

    stripe.stalled.clear()
    assert deliver(w, stripe, "evt_contention_race", user, sub) == "processed"
    ((changed, idempotency, _),) = stripe.changes
    assert changed == sub and idempotency.startswith(f"kalillac-closure-cancel-{sub}-")
    with w.admin_engine.connect() as c:
        assert c.execute(text("SELECT tier, expires_at FROM kalillac.account_entitlements WHERE user_id = :u"),
                         {"u": user}).one() == ("free", None)
        assert c.execute(text("SELECT kind, reason FROM kalillac.billing_cases WHERE user_id = :u"),
                         {"u": user}).all() == [("closed_account", "cancellation_scheduled")]
    assert "BILLING_ACCOUNT_CHANGED_BEFORE_COMMIT" in capsys.readouterr().out


def _changing(w, *stalled, cancel_at_period_end=False):
    user, stored, k, sub = subscriber(w, stripe_subscription_id="sub", subscription_status="active",
                                      cancel_at_period_end=cancel_at_period_end)
    stripe = StalledStripe(*stalled)
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}",
                                             cancel_at_period_end=cancel_at_period_end)
    return user, stored, k, sub, stripe


def v1_recheck(w, user, k):
    """The customer route's authorization (kalillac_billing.router.v1_recheck): V1-01 on the same original
    session, which locks the account row FOR UPDATE in the transaction it is given."""
    return lambda session: authorize_original_identity(session, AccountIdentity(user, k[0], k[1]))


@pytest.mark.parametrize("stalled", ["subscription", "change"])
def test_sign_in_completes_while_a_customer_cancel_waits_on_stripe(world, stalled):
    w = world
    user, stored, k, sub, stripe = _changing(w, stalled)
    (outcome, seconds), (allowed, checked), box = _while_stalled(
        w, stripe, user, stored, k,
        lambda: service.cancel_subscription(user, gateway=stripe, session_factory=w.runtime_factory,
                                            allowed_price_ids=ALLOWED, authorize=v1_recheck(w, user, k),
                                            operation_id=uuid.uuid4()).outcome)
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    assert box == {"value": "scheduled"} and len(stripe.changes) == 1


@pytest.mark.parametrize("stalled", ["subscription", "change"])
def test_sign_in_completes_while_a_customer_resume_waits_on_stripe(world, stalled):
    w = world
    user, stored, k, sub, stripe = _changing(w, stalled, cancel_at_period_end=True)
    (outcome, seconds), (allowed, checked), box = _while_stalled(
        w, stripe, user, stored, k,
        lambda: service.resume_subscription(user, gateway=stripe, session_factory=w.runtime_factory,
                                            allowed_price_ids=ALLOWED, authorize=v1_recheck(w, user, k),
                                            operation_id=uuid.uuid4()).outcome)
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    assert box == {"value": "resumed"} and len(stripe.changes) == 1


@pytest.mark.parametrize("stalled", ["subscription", "change"])
def test_sign_in_completes_while_an_owner_cancel_waits_on_stripe(world, stalled):
    """The owner's cancel (kalillac_admin: no customer authorization, bound to the linked subscription)."""
    w = world
    user, stored, k, sub, stripe = _changing(w, stalled)
    (outcome, seconds), (allowed, checked), box = _while_stalled(
        w, stripe, user, stored, k,
        lambda: service.cancel_subscription(user, gateway=stripe, session_factory=w.runtime_factory,
                                            allowed_price_ids=ALLOWED, at_period_end=False,
                                            operation_id=uuid.uuid4(), expected_subscription_id=sub).outcome)
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    assert box == {"value": "canceled"} and len(stripe.changes) == 1


def _first_entitlement(w):
    """A linked live subscription with a Checkout Session still stored beside it and NO entitlement row: the
    operator reconciliation writes the entitlement, then reads the stored session from Stripe (stalled)."""
    user, stored, k, sub = subscriber(w, stripe_subscription_id="sub", subscription_status="active",
                                      stripe_checkout_session_id=f"cs_{uuid.uuid4().hex[:12]}")
    with w.admin_engine.connect() as c:
        session_id = c.scalar(text("SELECT stripe_checkout_session_id FROM kalillac.account_billing"
                                   " WHERE user_id = :u"), {"u": user})
    admin_sql(w, "DELETE FROM kalillac.account_entitlements WHERE user_id = :user_id", user_id=user)
    stripe = StalledStripe("checkout")
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    stripe.sessions[session_id] = CheckoutSessionState(session_id=session_id, status="complete", url=None,
                                                       expires_at=None, subscription_id=sub)
    return user, stored, k, stripe


def _entitlements(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT count(*) FROM kalillac.account_entitlements WHERE user_id = :u"),
                        {"u": user})


def test_sign_in_completes_while_a_billing_transaction_that_wrote_the_first_entitlement_waits_on_stripe(world):
    w = world
    user, stored, k, stripe = _first_entitlement(w)
    assert _entitlements(w, user) == 0
    thread, box = in_background(lambda: service.reconcile_account(
        user, gateway=stripe, session_factory=w.runtime_factory, allowed_price_ids=ALLOWED).result)
    try:
        assert stripe.entered.wait(HOLD), box
        assert gate_held(w, user)
        assert _entitlements(w, user) == 1                 # Seated and committed before the transaction.
        outcome, seconds = sign_in(w, user, stored)
        allowed, checked = authorized_promptly(w, user, k)
    finally:
        stripe.release.set()
        thread.join(HOLD)
    assert outcome == "issued" and seconds < PROMPT
    assert allowed is True and checked < PROMPT
    assert box == {"value": "subscription_reconciled"}


# --- negative controls ------------------------------------------------------------------------------------


def test_the_first_entitlement_insert_inside_the_billing_transaction_makes_sign_in_time_out(world, monkeypatch):
    """Without the seat, the billing transaction inserts the entitlement row itself: its KEY SHARE lock on the
    users row, held across the stalled Stripe read, conflicts with sign-in's FOR UPDATE."""
    w = world
    monkeypatch.setattr(service, "_seat_entitlement", lambda factory, user: None)
    user, stored, k, stripe = _first_entitlement(w)
    thread, box = in_background(lambda: service.reconcile_account(
        user, gateway=stripe, session_factory=w.runtime_factory, allowed_price_ids=ALLOWED).result)
    try:
        assert stripe.entered.wait(HOLD), box
        assert _entitlements(w, user) == 0                 # Not committed: inserted inside the transaction.
        outcome, seconds = sign_in(w, user, stored)
    finally:
        stripe.release.set()
        thread.join(HOLD)
    assert outcome == "55P03" and seconds >= 2.5
    assert box == {"value": "subscription_reconciled"}


def test_the_lock_billing_held_before_makes_sign_in_time_out(world):
    """The users-row lock billing took at the start of every transaction (and so across its Stripe calls):
    held for longer than sign-in's limit, sign-in fails with lock_not_available and issues nothing."""
    w = world
    user, stored, _k, _ = subscriber(w, stripe_subscription_id="sub", subscription_status="active")
    with w.runtime_factory() as session, session.begin():
        assert session.execute(account_lock_statement(user)).first() is not None
        outcome, seconds = sign_in(w, user, stored)
    assert outcome == "55P03" and seconds >= 2.5
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_sessions WHERE user_id = :u"), {"u": user}) == 1


def test_the_billing_gate_alone_never_delays_sign_in(world):
    w = world
    user, stored, _k, _ = subscriber(w, stripe_subscription_id="sub", subscription_status="active")
    with w.runtime_factory() as session, session.begin():
        assert lock_billing_operations(session, user) is not None
        assert gate_held(w, user)
        outcome, seconds = sign_in(w, user, stored)
    assert outcome == "issued" and seconds < PROMPT


def test_a_billing_commit_waits_for_a_sign_in_holding_the_row_and_then_succeeds(world):
    """The other direction: the billing transaction's commit-time row lock waits (bounded) for a sign-in or
    an authorization holding the row, then commits; it is never a deadlock with it.

    The account's entitlement is seated first, as every registered account's is: unseated, the webhook's own seat
    (an INSERT, whose KEY SHARE waits for the held row) waits before Stripe is read, which is the other negative
    control's case, not this one (J: the lock wait seen was the seat's, hosted run 47587973905)."""
    w = world
    user, stored, k, sub = subscriber(w, stripe_subscription_id="sub", subscription_status="active")
    service._seat_entitlement(w.runtime_factory, user)
    assert _entitlements(w, user) == 1
    stripe = Stripe()
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    thread = None
    try:
        with w.runtime_factory() as holder, holder.begin():
            holder.execute(account_lock_statement(user))             # As sign-in's issuance holds it.
            thread, box = in_background(lambda: _webhook(w, stripe, "evt_contention_commit", user, sub))
            deadline = time.monotonic() + 10
            waiting = 0
            while time.monotonic() < deadline:
                if stripe.retrievals == [sub]:                         # Stripe was read, and then the commit
                    with w.admin_engine.connect() as c:                # waits for the row.
                        waiting = c.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type"
                                                " = 'Lock' AND datname = current_database()"))
                    if waiting:
                        break
                time.sleep(0.05)
            assert "value" not in box and stripe.retrievals == [sub] and waiting >= 1, (box, stripe.retrievals)
    finally:
        if thread is not None:   # On every path, the operation ends and returns its connection before teardown.
            thread.join(HOLD)
    assert not thread.is_alive()
    assert box == {"value": "processed"}
    assert authorized(w, user, k) is True

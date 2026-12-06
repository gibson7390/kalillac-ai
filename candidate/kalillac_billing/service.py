"""Checkout orchestration and verified webhook reconciliation.

Every billing transaction for an account first takes the account's billing
gate (lock_billing_operations, a transaction-scoped advisory lock). Checkout
attempts, webhook reconciliations and operator recovery for the same account
therefore serialize; different accounts never block each other. The account's
user row is locked FOR UPDATE as well (lock_account), which serializes billing
with the account's closure; customer sign-in and every V1-authorized request
lock that same row (a 3 s lock limit), so a transaction that calls Stripe
locks it only at its commit (_AccountSeal), never across a provider
call. Short transactions without a provider call (_locked) lock it at once.

Checkout (start_checkout):
1. Under the lock:
   - a paying subscription (active, trialing, past_due) -> already_subscribed;
   - a stored Checkout Session -> re-read it from Stripe (below);
   - a known subscription not explicitly terminal (incomplete, unpaid,
     paused, or a missing/unknown status) -> subscription_unresolved; only
     canceled or incomplete_expired may be replaced by a new purchase;
   - a pending attempt -> retried only within CHECKOUT_RETRY_WINDOW of its
     persisted creation time, otherwise held as billing_processing;
   - otherwise persist a new server-generated checkout_attempt_id with its
     UTC creation time and every attempt-specific Checkout parameter
     (customer, Price, success and cancel URLs). Commit.
2. Create the Stripe Checkout Session with idempotency key
   "kalillac-checkout-<user_id>-<checkout_attempt_id>" and the attempt's
   pinned parameters. Concurrent requests sharing the attempt, and retries
   after a crash between creation and step 3, send the identical key and
   parameters and get the same Stripe session back.
3. Under the lock: store the session id/expiry on that same attempt. A
   retried create's response is Stripe's saved original, so its session is
   re-read before any URL is returned.
A stored session is re-read from Stripe: open -> reuse its URL; complete ->
billing_processing unless already reconciled into an explicitly terminal
subscription; expired -> replaced through the guarded path; anything else
-> held. No provider error ever discards an attempt: a failure does not
prove an earlier request under the key produced no session, so the next
request retries the same key with the same parameters.

Webhook (process_webhook):
1. Verify the Stripe signature (failure -> 400 upstream); refuse an event
   whose livemode is not the configured Stripe mode (WebhookModeMismatch,
   nothing read or written, never recorded); ignore irrelevant types; skip
   ids already recorded.
2. Locate the Kalillac account from the signed event and local links.
3. One transaction: lock the account row; re-check the event id; fetch the
   CURRENT subscription from Stripe while holding the lock; update billing
   and entitlement from that object; record the event id last; commit.
   Event arrival order is never trusted, and two events for one account
   cannot commit snapshots out of order. Any failure rolls everything back
   and leaves the event unrecorded so Stripe retries.
4. Linkage: the same subscription updates normally, and a new subscription
   replaces the linked one only once the linked one is explicitly terminal.
   A different, terminal subscription arriving while a nonterminal one is
   linked is a delayed historical event: recorded, nothing changed. Two
   different nonterminal subscriptions are a conflict: rolled back, left
   unrecorded, and surfaced as non-2xx. Entitlement never decides linkage.

Operator recovery (reconcile_account) repairs one account from the ids it
has stored locally (a linked subscription, or a stored Checkout Session),
under the same account lock and through the same policy as webhooks
(_reconcile_subscription). It records no webhook event, and only links a
subscription that Stripe's own metadata assigns to that account. Its
transaction alone carries fixed lock and statement timeouts (SET LOCAL);
a timeout rolls back and raises ReconciliationBusy.

Access policy: paid while Stripe reports active, trialing, or past_due
(dunning) for a Price in the configured allowed set (all of which grant the
same paid entitlement); free for every other status, including unknown
future ones, and for any Price outside the set. cancel_at_period_end stays
paid while the status is still paying; the eventual cancellation makes it
free. An account whose deletion was requested is always free.

Closed accounts (kalillac_billing.closure): the database refuses a deletion
request while billing is unresolved. If a webhook or reconciliation still
finds a nonterminal subscription not set to end on a deletion-requested
account (a race the guard could not see, or a subscription created later),
_closure_cancellation schedules its cancellation at period end in Stripe
(deterministic idempotency key) under the same account lock and opens a
'closed_account' billing case, so the owner decides any refund. No session
is restored.

Customer cancellation (cancel_subscription, resume_subscription): the linked
subscription is changed in Stripe outside the lock, then Stripe's returned
state is reconciled under the lock through _reconcile_subscription. A
refused request reports provider_unavailable; a request that may have taken
effect is confirmed by reading Stripe, and anything not confirmed, including
a failure of the local commit after Stripe changed, reports outcome_unknown,
never success. Retrying is safe: both calls are idempotent in effect, and
webhooks or reconcile_account repair the local state.

A paid entitlement always expires: at the subscription's current period end
plus PAID_ENTITLEMENT_GRACE. Each reconciliation (renewal included) rewrites
it from Stripe's current state, so a lost or delayed cancellation webhook
cannot leave access open beyond that. A paid-looking subscription without a
valid period end is refused (SubscriptionStateInvalid): the transaction rolls
back, the event stays unrecorded so Stripe retries, and the stored state is
left as it was.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable
import re
import threading
import uuid
import weakref

from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session, object_session, sessionmaker

from kalillac_db.models import AccountBilling, User
from kalillac_db.models.account_entitlement import TIER_FREE, TIER_PAID
from kalillac_db.repositories.billing import (
    clear_pending_checkout,
    get_billing,
    get_billing_by_customer,
    get_billing_by_subscription,
    get_or_create_billing,
    lock_account,
    lock_billing_operations,
    record_webhook_event,
    upsert_billing_case,
    upsert_billing_state,
    webhook_event_processed,
)
from kalillac_db.repositories.entitlements import (
    create_default_entitlement,
    get_entitlement,
    set_entitlement_tier,
)

from .deadlines import (
    BILLING_POOL_TIMEOUT_SECONDS,
    BILLING_TIMEOUT_STATEMENTS,
    CHECKOUT_DEADLINE_SECONDS,
    RECONCILE_DEADLINE_SECONDS,
    SUBSCRIPTION_CHANGE_DEADLINE_SECONDS,
    TIMEOUT_SQLSTATES,
    WEBHOOK_DEADLINE_SECONDS,
    BillingDeadlineExceeded,
    DeadlineGateway,
    apply_deadline_limits,
    bounded,
    checkpoint,
    is_timeout,
    with_deadline,
)
from .gateway import (
    BillingGateway,
    BillingProviderError,
    BillingRequestRefused,
    CheckoutSessionState,
    SubscriptionState,
    WebhookEvent,
)


SUBSCRIPTION_EVENT_TYPES = frozenset(
    {
        "checkout.session.completed",
        "checkout.session.expired",
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "customer.subscription.paused",
        "customer.subscription.resumed",
        # Renewals and failed payments: the invoice names its subscription (either API shape, see
        # stripe_gateway.invoice_subscription), which is then re-read and reconciled like any other
        # subscription event. Nothing is taken from the invoice itself.
        "invoice.paid",
        "invoice.payment_succeeded",
        "invoice.payment_failed",
    }
)

# Refunds and disputes. Each is recorded as a billing case for an operator to review; Kalillac issues
# no refund and changes no entitlement because of one (access keeps following the subscription).
CASE_EVENT_TYPES = frozenset(
    {
        "charge.refunded",
        "charge.dispute.created",
        "charge.dispute.updated",
        "charge.dispute.closed",
        "charge.dispute.funds_withdrawn",
        "charge.dispute.funds_reinstated",
    }
)

RELEVANT_EVENT_TYPES = SUBSCRIPTION_EVENT_TYPES | CASE_EVENT_TYPES

PAID_STATUSES = frozenset({"active", "trialing", "past_due"})

# Checkout replacement is a separate question from entitlement. A known
# subscription may be replaced by a new Checkout only once Stripe reports it
# explicitly terminal. Every other non-paying state (incomplete, unpaid,
# paused) and any missing or unknown status can still become, or already
# is, a live subscription, so it blocks a second one. Not being paid is
# never treated as proof that a subscription ended.
REPLACEABLE_SUBSCRIPTION_STATUSES = frozenset({"canceled", "incomplete_expired"})

ENTITLEMENT_SOURCE = "stripe"

# How long paid access outlives the subscription's recorded period end. The
# one place this policy is defined.
PAID_ENTITLEMENT_GRACE = timedelta(days=7)


def tier_for_subscription(
    state: SubscriptionState,
    allowed_price_ids: frozenset[str],
) -> str:
    """Kalillac access for a Stripe subscription state."""

    if isinstance(allowed_price_ids, str):
        # A single string would make "in" a substring test.
        raise TypeError("allowed_price_ids must be a set of Price ids.")

    if state.status in PAID_STATUSES and state.price_id in allowed_price_ids:
        return TIER_PAID

    return TIER_FREE


class SubscriptionStateInvalid(Exception):
    """A paid-looking subscription has no valid current_period_end.

    Raised inside the reconciliation transaction before anything is
    written, so the stored state is kept and the event stays unrecorded
    (Stripe retries). Carries no details.
    """


def paid_entitlement_expiry(state: SubscriptionState) -> datetime:
    """End of paid access for a paying subscription: its period end plus
    PAID_ENTITLEMENT_GRACE. Raises SubscriptionStateInvalid without a
    timezone-aware period end, so paid access is never open-ended."""

    period_end = state.current_period_end

    if not isinstance(period_end, datetime) or period_end.utcoffset() is None:
        raise SubscriptionStateInvalid()

    expiry = period_end.astimezone(timezone.utc)
    if state.cancel_at_period_end and state.status in ("active", "trialing"):
        return expiry
    return expiry + PAID_ENTITLEMENT_GRACE


def is_paying_status(status: str | None) -> bool:
    return status in PAID_STATUSES


def _parse_user_id(value: str | None) -> uuid.UUID | None:
    if not value:
        return None

    try:
        return uuid.UUID(value)
    except ValueError:
        return None


# --- Checkout ----------------------------------------------------------------------


@dataclass(frozen=True)
class CheckoutResult:
    """url | already_subscribed | billing_processing | subscription_unresolved"""

    outcome: str
    url: str | None = None


# The Checkout dispatch fence (docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A1). Every attempt pins
# checkout_session_deadline D = persisted + CHECKOUT_SESSION_LIFETIME before its first create, and every
# create sends expires_at = D. Stripe refuses a session whose expires_at is less than
# STRIPE_MIN_SESSION_LIFETIME after its creation, so whatever a suspended worker does later, every session
# of the attempt is created no later than D - 30 min and can never be completed after D. Local checks are
# never the fence; they only avoid sending requests Stripe would refuse.
CHECKOUT_SESSION_LIFETIME = timedelta(hours=4)
STRIPE_MIN_SESSION_LIFETIME = timedelta(minutes=30)
# Room for clock difference and request latency before Stripe's own minimum.
CHECKOUT_DISPATCH_MARGIN = timedelta(minutes=10)
# Automatic create retries of an attempt are sent only this long after it was persisted (while
# now < D - STRIPE_MIN_SESSION_LIFETIME - CHECKOUT_DISPATCH_MARGIN): far inside Stripe's minimum
# idempotency-key retention (24 hours), so a retry reaches the original key's saved result. Afterwards
# the attempt is held, never retried, and settled only from Stripe's records once D has passed.
CHECKOUT_RETRY_WINDOW = CHECKOUT_SESSION_LIFETIME - STRIPE_MIN_SESSION_LIFETIME - CHECKOUT_DISPATCH_MARGIN


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes; PostgreSQL returns aware ones.
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class CheckoutParams:
    """Every attempt-specific value sent to Checkout creation. Pinned when
    the attempt is persisted and sent unchanged on every retry."""

    price_id: str
    customer_id: str | None
    success_url: str
    cancel_url: str


@dataclass(frozen=True)
class _CheckoutPlan:
    """subscribed | existing (reuse session_id) | unresolved | blocked | create"""

    action: str
    session_id: str | None = None
    attempt_id: uuid.UUID | None = None
    attempt_created_at: datetime | None = None
    params: CheckoutParams | None = None
    new_attempt: bool = False
    reference: str | None = None
    deadline: datetime | None = None


def checkout_idempotency_key(user_id: uuid.UUID, attempt_id: uuid.UUID) -> str:
    """Stripe idempotency key: Kalillac user id + persisted attempt id only."""

    return f"kalillac-checkout-{user_id}-{attempt_id}"


def _locked(session_factory: sessionmaker[Session], user_id: uuid.UUID, work, authorize=None):
    with session_factory() as session, session.begin():
        # Bounded lock waits and statements (kalillac_billing.deadlines), set before the first lock.
        apply_billing_limits(session)
        lock_billing_operations(session, user_id)
        # authorize(session), when given, runs first on a clean transaction and raises to refuse; it may
        # lock the account row FOR UPDATE itself (the same lock taken next).
        if authorize is not None:
            authorize(session)
        if not lock_account(session, user_id):
            raise LookupError("account no longer exists")

        checkpoint()   # the gate and account-lock waits are over: limits from the time left
        return work(get_or_create_billing(session, user_id))


# session.info key: {user_id: deletion_requested_at} as read when a deferred-lock transaction began.
_DELETION_AT_BEGIN = "kalillac_billing_deletion_at_begin"


class _AccountSeal:
    """The account-row lock of a transaction that calls Stripe, taken at its end instead of its start.

    Customer sign-in (the V1 issuance authority) and every V1-authorized request lock the account's user row
    FOR UPDATE under a 3 s lock limit, and every row-lock mode conflicts with FOR UPDATE: a billing
    transaction holding the row across a Stripe call would refuse them for as long as Stripe takes.

    Ordering among billing transactions does not need the row: each holds the account's billing gate from
    before its first read to its commit (the closure refresh: its gate transaction holds it). The row
    serializes billing with the account's closure, whose V1 deletion authority locks it, and that is kept at
    the commit: immediately before committing, the row is locked FOR UPDATE (lock_account, so the lock and
    its limits are the ones every other billing transaction takes) and the commit is refused
    (ReconciliationBusy: everything rolls back, the caller or Stripe retries) unless the account still exists
    with exactly the deletion state it had when this transaction began.

    This is an explicit operation of the transaction, never an event listener (the governed driver boundary
    forbids those here): the seal is the LAST item of the transaction's own `with` statement,

        with session_factory() as session, session.begin(), _AccountSeal(session) as seal:
            ...
            if not seal.defer(user_id): ...

    so it leaves first, on every normal exit (a `return` included) and still inside the transaction, and
    `session.begin()` commits only after it. An exception skips it and the transaction rolls back. Every decision of the transaction is
    made on that same state (deletion_requested answers it, never a newer one), so nothing is sent to Stripe
    on a closure the commit will then refuse to record. A closure that committed meanwhile is therefore never
    missed (the retry sees it and applies the closed-account policy, its case included), and one that starts
    after the lock waits for this commit and its guard sees what was written, as before.

    defer(user_id) returns False, deferring nothing, when the account does not exist; a seal never deferred
    does nothing at its exit."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._user_id: uuid.UUID | None = None
        self._began: datetime | None = None

    def __enter__(self) -> "_AccountSeal":
        return self

    @property
    def deletion_at(self) -> datetime | None:
        """The account's deletion state as read by defer() (the state every decision of the transaction is made on)."""
        return self._began

    def defer(self, user_id: uuid.UUID) -> bool:
        """Read the account's deletion state now (after the billing gate) and defer its row lock to the end."""
        if self._user_id is not None:
            raise RuntimeError("one account per billing transaction")
        row = self._session.execute(select(User.deletion_requested_at).where(User.id == user_id)).first()
        if row is None:
            return False
        self._user_id, self._began = user_id, row[0]
        self._session.info.setdefault(_DELETION_AT_BEGIN, {})[user_id] = self._began
        return True

    def __exit__(self, exc_type, exc, traceback) -> bool:
        user_id, self._user_id = self._user_id, None
        if user_id is None:
            return False
        began = self._session.info.get(_DELETION_AT_BEGIN, {}).pop(user_id, None)
        if exc_type is not None:
            return False                      # the transaction rolls back; nothing to seal
        if not lock_account(self._session, user_id):
            print("WARN: BILLING_ACCOUNT_CHANGED_BEFORE_COMMIT")
            raise ReconciliationBusy()
        now = self._session.execute(select(User.deletion_requested_at).where(User.id == user_id)).scalar_one()
        if now != began:
            print("WARN: BILLING_ACCOUNT_CHANGED_BEFORE_COMMIT")
            raise ReconciliationBusy()
        return False


def _seat_entitlement(session_factory: sessionmaker[Session], user_id: uuid.UUID) -> None:
    """Before a billing transaction that calls Stripe: the account's entitlement row exists, created (if it is
    missing) and committed in this short transaction of its own.

    An INSERT of a row that references kalillac.users takes a KEY SHARE lock on the account's users row until
    its transaction ends, and KEY SHARE conflicts with the FOR UPDATE that sign-in and every V1-authorized
    request take; an UPDATE that leaves the reference unchanged takes none. The reconciliation policy writes
    the entitlement (set_entitlement_tier) and then may still read Stripe (a stored session, the Checkout
    attempt, the closure's customer listing): seated here, that write is an UPDATE, so the billing transaction
    holds no lock on the users row until its seal.

    The row created is the free entitlement every account starts with (create_default_entitlement), which is
    what a missing row already means, so no decision changes. No billing gate is taken (the caller may hold
    it already, as a closure refresh does): a concurrent insert of the same row loses on the primary key
    (IntegrityError), and so does an insert for an account removed meanwhile; either way there is nothing
    left to seat, and the billing transaction itself then decides (its seal refuses a removed account)."""
    try:
        with session_factory() as session, session.begin():
            apply_billing_limits(session)
            if get_entitlement(session, user_id) is not None:
                return
            if session.scalar(select(User.id).where(User.id == user_id)) is None:
                return
            create_default_entitlement(session, user_id)
    except IntegrityError:
        return


def _subscription_replaceable(billing: AccountBilling) -> bool:
    """True when no known subscription exists, or Stripe has reported the
    known one explicitly terminal. Missing or unknown status blocks."""

    if billing.stripe_subscription_id is None:
        return True

    return billing.subscription_status in REPLACEABLE_SUBSCRIPTION_STATUSES


def _retry_window_open(deadline: datetime | None, now: datetime) -> bool:
    """A create may still be sent for an attempt with this pinned deadline. An attempt without one (from
    before the fence) is never sent again: its sessions carry no expires_at."""
    return deadline is not None and _as_utc(now) < (
        _as_utc(deadline) - STRIPE_MIN_SESSION_LIFETIME - CHECKOUT_DISPATCH_MARGIN)


def _plan_checkout(
    price_id: str,
    success_url: str,
    cancel_url: str,
    now: datetime,
):
    def work(billing: AccountBilling) -> _CheckoutPlan:
        if is_paying_status(billing.subscription_status):
            return _CheckoutPlan("subscribed")

        # A stored session is always re-read first, so an open session that
        # completes the original purchase keeps being reused.
        if billing.stripe_checkout_session_id:
            return _CheckoutPlan(
                "existing",
                session_id=billing.stripe_checkout_session_id,
            )

        # A known subscription that Stripe has not reported as explicitly
        # terminal blocks any new subscription Checkout.
        if not _subscription_replaceable(billing):
            return _CheckoutPlan("blocked")

        new_attempt = billing.checkout_attempt_id is None

        if new_attempt:
            # Pin everything the Stripe request depends on, once.
            billing.checkout_attempt_id = uuid.uuid4()
            billing.checkout_reference = billing.checkout_attempt_id
            billing.checkout_attempt_created_at = now
            billing.checkout_customer_id = billing.stripe_customer_id
            billing.checkout_price_id = price_id
            billing.checkout_success_url = success_url
            billing.checkout_cancel_url = cancel_url
            billing.checkout_session_deadline = now + CHECKOUT_SESSION_LIFETIME
            billing.checkout_escalation = None
        elif not _retry_window_open(billing.checkout_session_deadline, now):
            # The outcome of the earlier create is unknown and its key may
            # be pruned: neither retry nor replace until reconciled.
            return _CheckoutPlan("unresolved")

        return _CheckoutPlan(
            "create",
            attempt_id=billing.checkout_attempt_id,
            attempt_created_at=billing.checkout_attempt_created_at,
            params=CheckoutParams(
                price_id=billing.checkout_price_id,
                customer_id=billing.checkout_customer_id,
                success_url=billing.checkout_success_url,
                cancel_url=billing.checkout_cancel_url,
            ),
            new_attempt=new_attempt,
            reference=str(billing.checkout_reference) if billing.checkout_reference else None,
            deadline=(_as_utc(billing.checkout_session_deadline)
                      if billing.checkout_session_deadline is not None else None),
        )

    return work


def _keep_checkout_customer(billing: AccountBilling, state: CheckoutSessionState) -> None:
    """Before a Checkout Session or attempt is cleared from the account: the Stripe customer the session names, as
    Stripe reports it, is provider evidence and is kept. Stripe can create a customer for a session that then
    expires (a payment attempted and failed): for an account without a stripe_customer_id that session is the only
    record of the relationship, and clearing it would leave no footprint, so a closure would read no customer
    (A3) and the 0039 guard would see nothing to confirm. The customer becomes the account's stripe_customer_id:
    the closure must then read that customer whole, and its outstanding obligations refuse it.

    The attempt's own customer snapshot (checkout_customer_id: the customer the session was created for) is the
    same kind of evidence and is never erased with the attempt: Stripe's report of an expired session may carry no
    customer, and that absence proves nothing. The snapshot and the reported customer must agree; a session that
    names another customer than the one it was created for is an unresolved identity.

    Raises ReconciliationRefused(ownership_mismatch), with nothing cleared, when the customer is not this account's
    to keep: the session's customer and the attempt's snapshot differ, another customer is linked here, or the
    customer is linked to another account (identity unresolved). The session and attempt then stay stored, so a
    closure keeps refusing (a pending Checkout) until the identities are reconciled."""
    reported = state.customer_id or None
    snapshot = billing.checkout_customer_id or None
    if reported and snapshot and reported != snapshot:
        print("WARN: BILLING_CHECKOUT_CUSTOMER_MISMATCH")
        raise ReconciliationRefused("ownership_mismatch")
    customer = reported or snapshot
    if not customer or customer == billing.stripe_customer_id:
        return
    if billing.stripe_customer_id is not None:
        print("WARN: BILLING_CHECKOUT_CUSTOMER_MISMATCH")
        raise ReconciliationRefused("ownership_mismatch")
    session = object_session(billing)
    other = get_billing_by_customer(session, customer) if session is not None else None
    if session is None or (other is not None and other.user_id != billing.user_id):
        print("WARN: BILLING_CHECKOUT_CUSTOMER_MISMATCH")
        raise ReconciliationRefused("ownership_mismatch")
    billing.stripe_customer_id = customer
    print("WARN: BILLING_CHECKOUT_CUSTOMER_KEPT")


def _discard_session(session_id: str, state: CheckoutSessionState):
    """Clear a stored session that can no longer be used (only if it is
    still the stored one; a concurrent request may already have moved on).
    state: the session as Stripe reported it; its customer is kept first
    (_keep_checkout_customer)."""

    def work(billing: AccountBilling) -> None:
        if billing.stripe_checkout_session_id == session_id:
            _keep_checkout_customer(billing, state)
            clear_pending_checkout(billing)

    return work


def _store_session(attempt_id: uuid.UUID, state: CheckoutSessionState):
    """Record the session on its attempt. True if this session is now the
    account's stored one."""

    def work(billing: AccountBilling) -> bool:
        if billing.checkout_attempt_id != attempt_id:
            return False

        if billing.stripe_checkout_session_id not in (None, state.session_id):
            return False

        billing.stripe_checkout_session_id = state.session_id
        billing.checkout_session_expires_at = state.expires_at
        billing.checkout_escalation = None
        return True

    return work


def _retire_undelivered(session_factory, user_id: uuid.UUID, gateway, state: CheckoutSessionState) -> None:
    """I6: a session Stripe created for an attempt that is no longer the account's current one (a worker
    resumed after its attempt was settled or replaced). Its URL is never returned (I1). If it is still open
    and is not the account's stored session, Stripe is asked to expire it, so it can never be completed;
    failing that it expires at its pinned deadline anyway. Best effort; writes nothing."""
    print("WARN: BILLING_CHECKOUT_LATE_SESSION")
    expire = getattr(gateway, "expire_checkout_session", None)
    if expire is None or state.status != "open":
        return
    try:
        stored = _locked(session_factory, user_id, lambda billing: billing.stripe_checkout_session_id)
    except LookupError:
        stored = None
    if stored == state.session_id:
        return
    try:
        expire(state.session_id)
    except BillingProviderError:
        print("WARN: BILLING_CHECKOUT_LATE_SESSION_NOT_EXPIRED")


# --- Checkout attempts whose session was never recorded -----------------------------------------------
#
# Invariants I1-I6 and their proofs: docs/COMMERCIAL_LIFECYCLE_DESIGN.md (A1). In short:
#
# An attempt is persisted (with its fence deadline D) before its create request is sent, and its session is
# recorded only after Stripe answers. A lost answer, an interrupted or suspended worker, or a refused retry
# leaves an attempt with no session, whose outcome is unknown. Inside CHECKOUT_RETRY_WINDOW the next request
# retries the same idempotency key and recovers it. Afterwards the attempt is settled only from Stripe's own
# records, and only through the fence: no create sent at any later time can produce a session that is
# created after D - 30 min or completed after D.
#
# - Stripe lists Checkout Sessions by creation time (and by customer, when the attempt pinned one). Every
#   session Kalillac creates carries the attempt id as metadata kalillac_checkout_attempt and the account as
#   client_reference_id, so the attempt's sessions are matched exactly; Stripe has no metadata filter, so the
#   listing is paged in full over [created - margin, D].
# - Before D + margin (pending): exactly one match is recorded (it is this attempt's session, so it is then
#   served or handled by the stored-session paths); otherwise nothing is concluded.
# - From D + margin: every match is re-read on its own and must name this attempt and this account, with its
#   creation time inside the window (and the pinned customer, if any). No match, or every match expired:
#   the attempt produced nothing that can be paid, and is cleared (BILLING_CHECKOUT_ATTEMPT_ABSENT). Exactly
#   one completed match: recorded and reconciled. An open match (Stripe contradicting the fence), two
#   completed matches, or a match naming another account: escalated.
# - Escalated (checkout_escalation, CHECKOUT_ESCALATIONS): automation stopped; the attempt and its holds
#   stay. An attempt without D (from before the fence) or without a reference is always escalated: a late
#   create for it can never be ruled out. Only verified Stripe evidence moves an escalated attempt
#   (resolve_checkout_attempt); an operator statement never does.

# Stripe's clock and ours differ, and its listing may lag a creation: the window is widened by this margin
# before the attempt, and settling waits this long after D.
CHECKOUT_ATTEMPT_SETTLE_MARGIN = timedelta(hours=1)
# A listing longer than this many pages (100 sessions each) is not completed: the attempt is escalated.
CHECKOUT_SEARCH_MAX_PAGES = 10
# Results after which start_checkout plans again (the attempt was recorded, cleared or replaced).
CHECKOUT_ATTEMPT_SETTLED = frozenset({
    "checkout_attempt_absent", "checkout_attempt_stored", "checkout_attempt_changed",
    "checkout_open", "checkout_expired", "checkout_recovered",
})
# Results that keep the attempt and every hold it carries (no new Checkout, no closure).
CHECKOUT_ATTEMPT_HELD = frozenset({
    "checkout_attempt_pending", "checkout_attempt_unresolved", "checkout_attempt_escalated",
})
# Why automation stopped for an attempt (account_billing.checkout_escalation; migration 0034 checks the set).
CHECKOUT_ESCALATIONS = frozenset({
    "unfenced_attempt", "unreferenced_attempt", "listing_incomplete", "identity_conflict",
    "multiple_completed", "fence_contradicted",
})


def checkout_attempt_search_window(created_at: datetime, deadline: datetime) -> tuple[datetime, datetime]:
    """The creation-time window that contains every Stripe session of a fenced attempt."""
    return _as_utc(created_at) - CHECKOUT_ATTEMPT_SETTLE_MARGIN, _as_utc(deadline)


def checkout_attempt_settles_at(deadline: datetime) -> datetime:
    """From this instant no session of the attempt can be created, completed or missing from a listing
    (within the margin's allowance for Stripe's listing)."""
    return _as_utc(deadline) + CHECKOUT_ATTEMPT_SETTLE_MARGIN


@dataclass(frozen=True)
class _AttemptSnapshot:
    attempt_id: uuid.UUID
    reference: str | None
    customer_id: str | None
    created_at: datetime | None
    deadline: datetime | None = None


@dataclass(frozen=True)
class _AttemptFinding:
    """found (session_id) | absent | pending | unresolved (no listing, nothing concluded) | escalate (reason)
    matches: every session that names this attempt, as last read (after D + margin: each re-read alone)."""

    kind: str
    session_id: str | None = None
    reason: str | None = None
    matches: tuple[CheckoutSessionState, ...] = ()


def _snapshot_attempt(billing: AccountBilling | None) -> _AttemptSnapshot | None:
    """The account's attempt that has no recorded session, or None."""
    if billing is None or billing.checkout_attempt_id is None or billing.stripe_checkout_session_id:
        return None
    return _AttemptSnapshot(
        attempt_id=billing.checkout_attempt_id,
        reference=str(billing.checkout_reference) if billing.checkout_reference else None,
        customer_id=billing.checkout_customer_id,
        created_at=billing.checkout_attempt_created_at,
        deadline=billing.checkout_session_deadline,
    )


def _session_identity(state: CheckoutSessionState, user_id: uuid.UUID, attempt: _AttemptSnapshot,
                      session_id: str | None = None) -> bool:
    """The session is this attempt's, proven by Stripe's own fields: the requested id (when re-read), the
    attempt's reference, this account, the pinned customer (when one was pinned), and a creation time that
    is present and inside the attempt's window. Missing creation evidence is never accepted."""
    if session_id is not None and state.session_id != session_id:
        return False
    if attempt.reference is None or state.attempt_reference != attempt.reference:
        return False
    if state.kalillac_user_id != str(user_id):
        return False
    if attempt.customer_id and state.customer_id not in (None, attempt.customer_id):
        return False
    if state.created_at is None or attempt.created_at is None or attempt.deadline is None:
        return False
    start, end = checkout_attempt_search_window(attempt.created_at, attempt.deadline)
    return start <= _as_utc(state.created_at) <= end


def _search_attempt(user_id: uuid.UUID, attempt: _AttemptSnapshot, gateway, now: datetime) -> _AttemptFinding:
    """What Stripe's records say about the attempt. Makes only read calls; writes nothing. A provider error
    propagates (nothing concluded)."""
    if attempt.reference is None:
        return _AttemptFinding("escalate", reason="unreferenced_attempt")
    if attempt.deadline is None or attempt.created_at is None:
        return _AttemptFinding("escalate", reason="unfenced_attempt")
    list_page = getattr(gateway, "list_checkout_sessions_page", None)
    if list_page is None:
        return _AttemptFinding("unresolved")
    start, end = checkout_attempt_search_window(attempt.created_at, attempt.deadline)
    matches: dict[str, CheckoutSessionState] = {}
    cursor = None
    for _ in range(CHECKOUT_SEARCH_MAX_PAGES):
        page = list_page(created_from=start, created_to=end, customer_id=attempt.customer_id,
                         starting_after=cursor)
        for state in page.sessions:
            if state.attempt_reference != attempt.reference:
                continue
            if not _session_identity(state, user_id, attempt):
                return _AttemptFinding("escalate", reason="identity_conflict")
            matches.setdefault(state.session_id, state)
        if not page.has_more:
            break
        if not page.last_id or page.last_id == cursor:
            return _AttemptFinding("escalate", reason="listing_incomplete")
        cursor = page.last_id
    else:
        print("WARN: BILLING_CHECKOUT_ATTEMPT_SEARCH_INCOMPLETE")
        return _AttemptFinding("escalate", reason="listing_incomplete")

    if _as_utc(now) < checkout_attempt_settles_at(attempt.deadline):
        # Sessions of this attempt may still be created or completed: record a single match, conclude nothing
        # else.
        if len(matches) == 1:
            (session_id,) = matches
            return _AttemptFinding("found", session_id, matches=tuple(matches.values()))
        return _AttemptFinding("pending", matches=tuple(matches.values()))

    # Settled by the fence: every match is accounted for from its own current state.
    current = []
    for session_id in matches:
        state = gateway.retrieve_checkout_session(session_id)
        if not _session_identity(state, user_id, attempt, session_id):
            return _AttemptFinding("escalate", reason="identity_conflict")
        current.append(state)
    found = tuple(current)
    if any(state.status not in ("expired", "complete") for state in found):
        return _AttemptFinding("escalate", reason="fence_contradicted", matches=found)
    completed = [state for state in found if state.status == "complete"]
    if not completed:
        return _AttemptFinding("absent", matches=found)
    if len(completed) == 1:
        return _AttemptFinding("found", completed[0].session_id, matches=found)
    return _AttemptFinding("escalate", reason="multiple_completed", matches=found)


def _escalate(billing: AccountBilling, reason: str) -> "ReconcileOutcome":
    if billing.checkout_escalation != reason:
        billing.checkout_escalation = reason
        print(f"WARN: BILLING_CHECKOUT_ATTEMPT_ESCALATED {reason}")
    return ReconcileOutcome("checkout_attempt_escalated")


def _apply_attempt_finding(session, user_id, billing, attempt, finding, gateway, *, recover,
                           allowed_price_ids=frozenset(), found=None) -> "ReconcileOutcome":
    """Act on a finding under the billing gate. The attempt must still be the one searched for, without a
    recorded session; otherwise nothing is written (checkout_attempt_changed). found: the found session as
    Stripe reported it, read by the caller before its transaction (start_checkout's resolution), so no
    provider call is made while the account row is locked."""
    if (billing is None or billing.checkout_attempt_id != attempt.attempt_id
            or billing.stripe_checkout_session_id is not None):
        return ReconcileOutcome("checkout_attempt_changed")
    if finding.kind == "pending":
        return ReconcileOutcome("checkout_attempt_pending")
    if finding.kind == "escalate":
        return _escalate(billing, finding.reason)
    if finding.kind == "absent":
        # Every session of the attempt ended unpaid; a customer Stripe created for any of them is kept first.
        try:
            for state in finding.matches:
                _keep_checkout_customer(billing, state)
        except ReconciliationRefused:
            return _escalate(billing, "identity_conflict")
        clear_pending_checkout(billing)
        print("WARN: BILLING_CHECKOUT_ATTEMPT_ABSENT")
        return ReconcileOutcome("checkout_attempt_absent")
    if finding.kind != "found":
        return ReconcileOutcome("checkout_attempt_unresolved")
    # The listing only located it: the session's own current state decides.
    checkout = found if found is not None else gateway.retrieve_checkout_session(finding.session_id)
    if not _session_identity(checkout, user_id, attempt, finding.session_id):
        return _escalate(billing, "identity_conflict")
    _store_session(attempt.attempt_id, checkout)(billing)
    print("WARN: BILLING_CHECKOUT_ATTEMPT_RECOVERED")
    if recover:
        return _recover_from_checkout(session, user_id, billing, gateway, allowed_price_ids, checkout)
    if checkout.status == "expired":
        _discard_session(checkout.session_id, checkout)(billing)
        return ReconcileOutcome("checkout_expired")
    return ReconcileOutcome("checkout_attempt_stored")


def _settle_unstored_attempt(user_id, *, gateway, session_factory, clock, authorize=None) -> str:
    """start_checkout's resolution: the Stripe listing and the re-read of a found session run without any
    lock held; only the final re-check and write run under the account lock. Recording a found session is
    all it does; a completed one is reconciled by its webhook or an operator."""
    attempt = _locked(session_factory, user_id, _snapshot_attempt, authorize)
    if attempt is None:
        return "checkout_attempt_changed"
    finding = _search_attempt(user_id, attempt, gateway, clock())
    if finding.kind in ("pending", "unresolved"):
        return f"checkout_attempt_{finding.kind}"
    found = gateway.retrieve_checkout_session(finding.session_id) if finding.kind == "found" else None
    return _locked(session_factory, user_id, lambda billing: _apply_attempt_finding(
        None, user_id, billing, attempt, finding, gateway, recover=False, found=found), authorize).result


@with_deadline(CHECKOUT_DEADLINE_SECONDS)
def start_checkout(
    user_id: uuid.UUID,
    *,
    gateway: BillingGateway,
    session_factory: sessionmaker[Session],
    price_id: str,
    success_url: str,
    cancel_url: str,
    clock: Callable[[], datetime] = _utc_now,
    authorize: Callable[[Session], None] | None = None,
) -> CheckoutResult:
    """Return one usable Checkout URL for the account, never a second
    subscription path. Raises BillingProviderError if Stripe fails; the
    attempt is always kept, so the next request retries the same key.

    authorize(session), when given (V1 account security), runs at the start
    of every planning transaction, so each pass that can reach Stripe was
    authorized under the account lock, and again at the dispatch boundary
    (_authorize_dispatch: immediately before a Checkout Session is created or
    an open one's URL is handed out, in a short transaction of its own); a
    closing account is refused there too (LookupError). Whatever authorize
    raises propagates."""

    gateway = bounded(gateway, CHECKOUT_DEADLINE_SECONDS)
    try:
        return _start_checkout(user_id, gateway=gateway, session_factory=session_factory, price_id=price_id,
                               success_url=success_url, cancel_url=cancel_url, clock=clock,
                               authorize=authorize)
    except (DBAPIError, PoolTimeout) as exc:
        # A lock or statement timeout rolled its transaction back (or no billing connection was free): nothing was written, and the attempt
        # (if any) is kept, so this is the same "retry later" as a provider failure.
        if is_timeout(exc):
            print("WARN: BILLING_CHECKOUT_BUSY")
            raise BillingProviderError() from None
        raise


def _start_checkout(user_id, *, gateway, session_factory, price_id, success_url, cancel_url, clock,
                    authorize) -> CheckoutResult:
    resolution_tried = False
    # Several passes cover a concurrent request replacing the attempt, and a
    # retried create whose session must then be re-read for its real state.
    for _ in range(4):
        plan = _locked(
            session_factory,
            user_id,
            _plan_checkout(price_id, success_url, cancel_url, clock()),
            authorize,
        )

        if plan.action == "subscribed":
            return CheckoutResult("already_subscribed")

        if plan.action == "unresolved":
            # The attempt's create outcome is unknown and its key may be pruned. Once per request, try to
            # settle it from Stripe's own records (_resolve_unstored_attempt): a found session is stored
            # and then served by the guarded "existing" path below; a proven absence clears the attempt.
            # Anything short of proof keeps the hold. No URL is ever returned from here.
            if not resolution_tried and getattr(gateway, "list_checkout_sessions_page", None) is not None:
                resolution_tried = True
                try:
                    settled = _settle_unstored_attempt(user_id, gateway=gateway,
                                                       session_factory=session_factory, clock=clock,
                                                       authorize=authorize)
                except (BillingProviderError, ReconciliationRefused):
                    settled = None
                if settled in CHECKOUT_ATTEMPT_SETTLED:
                    continue
            return CheckoutResult("billing_processing")

        if plan.action == "blocked":
            return CheckoutResult("subscription_unresolved")

        if plan.action == "existing":
            # A known session: act on its actual Stripe state.
            current = gateway.retrieve_checkout_session(plan.session_id)

            if current.status == "open" and current.url:
                # A payable URL is handed out only on the authority decided after that read.
                _authorize_dispatch(session_factory, user_id, authorize, refuse_closing=True)
                return CheckoutResult("url", current.url)

            if current.status == "complete":
                def reconciled(billing: AccountBilling) -> bool:
                    # Already reconciled into a subscription that Stripe has
                    # reported explicitly terminal: the old session is spent,
                    # start fresh. Any other state (paying, incomplete,
                    # unpaid, paused, missing, unknown) keeps the hold.
                    done = bool(
                        current.subscription_id
                        and billing.stripe_subscription_id
                        == current.subscription_id
                        and billing.subscription_status
                        in REPLACEABLE_SUBSCRIPTION_STATUSES
                    )
                    if done:
                        _discard_session(plan.session_id, current)(billing)
                    return done

                try:
                    if _locked(session_factory, user_id, reconciled):
                        continue
                except ReconciliationRefused:
                    # The session names a customer this account cannot keep: held for reconciliation.
                    return CheckoutResult("billing_processing")

                # Paid, but the webhook has not reconciled yet.
                return CheckoutResult("billing_processing")

            if current.status == "expired":
                # Confirmed expired: replace through the guarded path (its customer is kept, or it is held).
                try:
                    _locked(session_factory, user_id, _discard_session(plan.session_id, current))
                except ReconciliationRefused:
                    return CheckoutResult("billing_processing")
                continue

            # Any other state is not proven usable or dead: hold.
            return CheckoutResult("billing_processing")

        # Checked immediately before the provider call, only to avoid sending a request Stripe would refuse.
        # It is not the fence: a worker can stop after this check and send much later. The fence is the
        # pinned expires_at itself (I2), which Stripe enforces at creation time.
        if not _retry_window_open(plan.deadline, clock()):
            return CheckoutResult("billing_processing")

        # The dispatch boundary: the planning pass above was authorized and committed; the authority is decided
        # again now, in its own short transaction, so a sign-out, revocation, quarantine or deletion request that
        # committed since sends nothing (the attempt is kept, pinned, for the next authorized request).
        _authorize_dispatch(session_factory, user_id, authorize, refuse_closing=True)

        # No provider error clears the attempt: an earlier request under this
        # key may have succeeded, so the next request retries the same key
        # with the same pinned parameters.
        created = gateway.create_checkout_session(
            price_id=plan.params.price_id,
            customer_id=plan.params.customer_id,
            kalillac_user_id=str(user_id),
            success_url=plan.params.success_url,
            cancel_url=plan.params.cancel_url,
            idempotency_key=checkout_idempotency_key(user_id, plan.attempt_id),
            expires_at=plan.deadline,
            **({"attempt_reference": plan.reference} if plan.reference else {}),
        )

        stored = _locked(session_factory, user_id, _store_session(plan.attempt_id, created))

        if not stored:
            # The attempt was replaced or settled while this request was away (I6): its session is never
            # served, and is expired if still open. Re-plan.
            _retire_undelivered(session_factory, user_id, gateway, created)
            continue

        if plan.new_attempt and created.status == "open" and created.url:
            # The release boundary: Stripe ran between the dispatch decision and now, so a sign-out, revocation,
            # quarantine or deletion request committed meanwhile refuses the payable URL. The session is already
            # stored with its attempt, so it stays a reconciliation obligation (checkout_pending) and is served
            # again only on a later authorized request's own read of its state.
            _authorize_dispatch(session_factory, user_id, authorize, refuse_closing=True)
            return CheckoutResult("url", created.url)

        # A retried key returns Stripe's saved original response, whose
        # status may be stale: the next pass re-reads the stored session's
        # actual state before any URL is returned.

    raise BillingProviderError()


# --- webhook reconciliation -----------------------------------------------------


@dataclass(frozen=True)
class WebhookOutcome:
    """ignored | duplicate | processed | unmatched | ignored_historical | case_recorded"""

    result: str


def _locate_user(session: Session, event: WebhookEvent) -> uuid.UUID | None:
    """The account a signed event refers to, from the event itself and
    existing billing links. No Stripe call is needed to decide what to lock."""

    candidates = [_parse_user_id(event.kalillac_user_id)]

    for stripe_id, lookup in (
        (event.subscription_id, get_billing_by_subscription),
        (event.customer_id, get_billing_by_customer),
    ):
        if stripe_id:
            billing = lookup(session, stripe_id)
            candidates.append(billing.user_id if billing else None)

    for user_id in candidates:
        if user_id is not None and session.scalar(select(User.id).where(User.id == user_id)) is not None:
            return user_id

    return None


def _belongs_elsewhere(
    session: Session,
    user_id: uuid.UUID,
    state: SubscriptionState,
) -> bool:
    metadata_user = _parse_user_id(state.kalillac_user_id)

    if metadata_user is not None and metadata_user != user_id:
        return True

    for stripe_id, lookup in (
        (state.customer_id, get_billing_by_customer),
        (state.subscription_id, get_billing_by_subscription),
    ):
        if stripe_id:
            billing = lookup(session, stripe_id)

            if billing is not None and billing.user_id != user_id:
                return True

    existing = get_billing(session, user_id)

    return bool(
        existing is not None
        and existing.stripe_customer_id
        and state.customer_id
        and existing.stripe_customer_id != state.customer_id
    )


class ReconciliationConflict(Exception):
    """Two different nonterminal subscriptions claim one account.

    Raised inside the reconciliation transaction so nothing is written and
    the event stays unrecorded: the conflict is surfaced (non-2xx, Stripe
    keeps retrying) rather than silently resolved. Carries no details.
    """


class WebhookModeMismatch(Exception):
    """A verified event's livemode is not the configured Stripe mode.

    Raised before any database access: nothing is read, written, or
    recorded, so the event is never marked processed. Carries no details.
    """


def _is_terminal(status: str | None) -> bool:
    return status in REPLACEABLE_SUBSCRIPTION_STATUSES


def _linkage_decision(existing, state: SubscriptionState) -> str:
    """How a reconciled subscription relates to the account's linked one.

    - "apply": nothing linked yet, the same subscription (ordinary update),
      or the linked one is explicitly terminal (legitimate replacement);
    - "ignore": a different subscription that is itself explicitly terminal
      while the linked one is not: a delayed historical event that must not
      disturb the current subscription;
    - "conflict": a different subscription that is not explicitly terminal
      while the linked one is not either. Neither is chosen.

    Only canceled/incomplete_expired count as terminal; paying, incomplete,
    unpaid, paused, and missing or unknown statuses are all nonterminal.
    Entitlement (free vs paid) plays no part in this decision.
    """

    if existing is None or existing.stripe_subscription_id in (
        None,
        state.subscription_id,
    ):
        return "apply"

    if _is_terminal(existing.subscription_status):
        return "apply"

    if _is_terminal(state.status):
        return "ignore"

    return "conflict"


def _reconcile_subscription(
    session: Session,
    user_id: uuid.UUID,
    state: SubscriptionState,
    *,
    allowed_price_ids: frozenset[str],
    checkout_completed: bool = False,
) -> str:
    """The one reconciliation policy, shared by verified webhooks and
    operator recovery. Runs inside the caller's transaction, under the
    account's billing gate and with its row locked now (lock_account) or at
    the commit (_AccountSeal), with Stripe's current subscription state.

    Returns "belongs_elsewhere" (nothing written), "ignored_historical"
    (nothing written), or "applied" (billing and entitlement updated).
    Raises ReconciliationConflict or SubscriptionStateInvalid before any
    write. checkout_completed: the state came from the account's own
    completed Checkout Session, so its pending attempt is cleared whatever
    the tier; otherwise only a paid subscription clears it.
    """

    if _belongs_elsewhere(session, user_id, state):
        return "belongs_elsewhere"

    decision = _linkage_decision(get_billing(session, user_id), state)

    if decision == "conflict":
        raise ReconciliationConflict()

    if decision == "ignore":
        return "ignored_historical"

    # A deletion-requested account is never granted paid access, whatever
    # Stripe reports (its live subscription is handled by
    # _closure_cancellation).
    tier = (TIER_FREE if deletion_requested(session, user_id)
            else tier_for_subscription(state, allowed_price_ids))

    # Validated before any write: an invalid paid state raises here and the
    # transaction leaves everything as it was.
    expires_at = paid_entitlement_expiry(state) if tier == TIER_PAID else None

    billing = upsert_billing_state(
        session,
        user_id,
        stripe_customer_id=state.customer_id,
        stripe_subscription_id=state.subscription_id,
        stripe_price_id=state.price_id,
        subscription_status=state.status,
        cancel_at_period_end=state.cancel_at_period_end,
        current_period_end=state.current_period_end,
    )

    if checkout_completed:
        # The Checkout attempt has done its job.
        clear_pending_checkout(billing)

    # Paid always carries its bounded expiry; free has none.
    set_entitlement_tier(
        session,
        user_id,
        tier,
        source=ENTITLEMENT_SOURCE,
        expires_at=expires_at,
    )

    return "applied"


def deletion_requested(session: Session, user_id: uuid.UUID) -> bool:
    """Whether the account's deletion has been requested (read inside the
    caller's transaction, after lock_account; under _AccountSeal, the
    state the transaction began with, whose commit is refused if it changed)."""

    began = session.info.get(_DELETION_AT_BEGIN, {})
    if user_id in began:
        return began[user_id] is not None
    return session.scalar(
        select(User.deletion_requested_at).where(User.id == user_id)
    ) is not None


CLOSED_ACCOUNT_CASE = "closed_account"
# The marker recorded as a case's last event when reconciliation, not a
# webhook, opened or updated it.
RECONCILIATION_MARKER = "kalillac-reconciliation"


def closure_cancel_idempotency_key(
    subscription_id: str, attempt_id: uuid.UUID | None = None
) -> str:
    """One key per attempt, never per subscription: Stripe replays a key's
    first response (a 5xx included) for 24 hours, so a shared key would turn
    every retry into a no-op and could replay a stale success after the
    subscription was changed again. Setting cancel_at_period_end is itself
    idempotent, so a fresh key per attempt is safe."""

    return f"kalillac-closure-cancel-{subscription_id}-{attempt_id or uuid.uuid4()}"


def _needs_closure_cancellation(state: SubscriptionState) -> bool:
    return not _is_terminal(state.status) and not state.cancel_at_period_end


def _closure_cancellation(
    session: Session,
    user_id: uuid.UUID,
    state: SubscriptionState,
    *,
    gateway: BillingGateway,
    allowed_price_ids: frozenset[str],
    event_id: str,
    link: bool = True,
) -> str | None:
    """The closed-account safety net. Runs inside the caller's locked
    transaction after `state` was applied. On a deletion-requested account
    with a nonterminal subscription not already set to end, schedule its
    cancellation at period end in Stripe, reconcile what Stripe returns, and
    open (or update) a 'closed_account' case for the owner. Returns the
    case's reason, or None when nothing was needed. A Stripe failure is
    recorded in the case, never raised: the case is the owner's prompt, and
    reconciliation (billing_reconcile_all) retries.

    link=False (A3, _closed_account_unlinked): a subscription the account does
    not link and must not link; Stripe's answer is not applied to the
    account, only to the case."""

    if not deletion_requested(session, user_id) or not _needs_closure_cancellation(state):
        return None

    status = state.status
    key = closure_cancel_idempotency_key(state.subscription_id)
    # A refusal changed nothing; any other failure is read back from Stripe,
    # and only a state showing the cancellation counts.
    changed = _change_subscription(
        gateway,
        state.subscription_id,
        lambda: gateway.cancel_subscription(
            state.subscription_id, at_period_end=True, idempotency_key=key
        ),
        lambda after: after.cancel_at_period_end or _is_terminal(after.status),
    )

    if changed == "provider_unavailable":
        reason = "cancellation_refused"
    elif isinstance(changed, str):
        reason = "cancellation_unconfirmed"
    else:
        after, confirmed = changed
        status = after.status
        applied = (_reconcile_subscription(
            session, user_id, after, allowed_price_ids=allowed_price_ids
        ) if link else "applied")
        reason = (
            "cancellation_scheduled"
            if confirmed and applied == "applied"
            else "cancellation_unconfirmed"
        )

    upsert_billing_case(
        session,
        user_id=user_id,
        kind=CLOSED_ACCOUNT_CASE,
        provider_object_id=state.subscription_id,
        charge_id=None,
        customer_id=state.customer_id,
        provider_status=(status if isinstance(status, str) and status else "unknown")[:40],
        reason=reason,
        event_id=event_id,
    )
    # Kind and reason only: never an id, an email or an amount.
    print(f"WARN: STRIPE_BILLING_CASE {CLOSED_ACCOUNT_CASE} {reason}")
    return reason


def _closed_account_unlinked(
    session: Session,
    user_id: uuid.UUID,
    state: SubscriptionState,
    *,
    gateway: BillingGateway,
    allowed_price_ids: frozenset[str],
    event_id: str,
) -> bool:
    """A3: a subscription reported for a deletion-requested account that the account cannot link (it conflicts
    with the linked one, or it was bought as a new Stripe customer), typically a Checkout completed after the
    closure. It is never linked and never grants anything, but it is not left unaccounted either: the
    closed-account safety net schedules its cancellation and opens the owner's 'closed_account' case for it.
    Only when the subscription is this account's: its metadata names this account, or it is the account's
    own customer, and no other account links its customer or the subscription. True when handled."""

    if not deletion_requested(session, user_id):
        return False
    owner = _parse_user_id(state.kalillac_user_id)
    if owner is not None and owner != user_id:
        return False
    for stripe_id, lookup in (
        (state.customer_id, get_billing_by_customer),
        (state.subscription_id, get_billing_by_subscription),
    ):
        if stripe_id:
            other = lookup(session, stripe_id)
            if other is not None and other.user_id != user_id:
                return False
    existing = get_billing(session, user_id)
    own_customer = bool(existing is not None and existing.stripe_customer_id
                        and existing.stripe_customer_id == state.customer_id)
    if owner is None and not own_customer:
        return False
    print("WARN: BILLING_CLOSED_ACCOUNT_UNLINKED_SUBSCRIPTION")
    _closure_cancellation(session, user_id, state, gateway=gateway, allowed_price_ids=allowed_price_ids,
                          event_id=event_id, link=False)
    return True


def _unmatched(session: Session, event: WebhookEvent) -> WebhookOutcome:
    record_webhook_event(session, event.event_id, event.event_type)
    print(f"WARN: STRIPE_WEBHOOK_UNMATCHED {event.event_type}")
    return WebhookOutcome("unmatched")


@with_deadline(WEBHOOK_DEADLINE_SECONDS)
def process_webhook(
    payload: bytes,
    signature: str,
    *,
    gateway: BillingGateway,
    session_factory: sessionmaker[Session],
    allowed_price_ids: frozenset[str],
    livemode: bool,
) -> WebhookOutcome:
    """Verify and reconcile one delivery. Raises InvalidWebhookSignature for
    a bad signature and WebhookModeMismatch for an event of the other
    Stripe mode; any other exception means "not processed, retry"."""

    gateway = bounded(gateway, WEBHOOK_DEADLINE_SECONDS)
    event = gateway.parse_webhook(payload, signature)

    # Before anything else, irrelevant types included: an event from the
    # other mode is never acknowledged, read against, or recorded.
    if not isinstance(livemode, bool) or event.livemode is not livemode:
        raise WebhookModeMismatch()

    if event.event_type not in RELEVANT_EVENT_TYPES:
        return WebhookOutcome("ignored")

    if event.event_type in CASE_EVENT_TYPES:
        return _process_case(event, gateway=gateway, session_factory=session_factory)

    with session_factory() as session:
        apply_billing_limits(session)
        if webhook_event_processed(session, event.event_id):
            return WebhookOutcome("duplicate")

        user_id = _locate_user(session, event)

    try:
        if user_id is not None:
            _seat_entitlement(session_factory, user_id)
        with session_factory() as session, session.begin(), _AccountSeal(session) as seal:
            apply_billing_limits(session)
            if user_id is not None:
                lock_billing_operations(session, user_id)
            # The account row is locked at the commit, never across the Stripe reads below.
            if user_id is None or not seal.defer(user_id):
                if webhook_event_processed(session, event.event_id):
                    return WebhookOutcome("duplicate")
                return _unmatched(session, event)

            checkpoint()   # the gate wait is over: limits from the time left
            # Under the billing gate: a concurrent delivery of this same
            # event that committed first is seen here.
            if webhook_event_processed(session, event.event_id):
                return WebhookOutcome("duplicate")

            if event.event_type in ("checkout.session.completed", "checkout.session.expired"):
                billing = get_billing(session, user_id)
                if billing is not None and event.object_id and (
                    billing.stripe_checkout_session_id == event.object_id
                    or (billing.stripe_checkout_session_id is None and billing.checkout_reference is not None
                        and str(billing.checkout_reference) == event.checkout_reference)
                ):
                    checkout = gateway.retrieve_checkout_session(event.object_id)
                    if checkout.session_id != event.object_id:
                        raise ReconciliationRefused("checkout_state_unrecognized")
                    if billing.stripe_checkout_session_id is None:
                        if checkout.attempt_reference != event.checkout_reference:
                            raise ReconciliationRefused("checkout_state_unrecognized")
                        if billing.checkout_session_deadline is None and checkout.status == "expired":
                            # An unfenced attempt (I5) is never cleared by one expired session: another of
                            # its sessions cannot be ruled out. It stays for the escalation path.
                            record_webhook_event(session, event.event_id, event.event_type)
                            return WebhookOutcome("processed")
                        _store_session(billing.checkout_attempt_id, checkout)(billing)
                    if checkout.status == "expired":
                        _discard_session(checkout.session_id, checkout)(billing)
                    elif checkout.status == "complete":
                        _recover_from_checkout(session, user_id, billing, gateway, allowed_price_ids, checkout)
                    else:
                        raise ReconciliationRefused("checkout_state_unrecognized")
                    record_webhook_event(session, event.event_id, event.event_type)
                    return WebhookOutcome("processed")

            if event.subscription_id is None:
                # e.g. a non-subscription Checkout: nothing to reconcile.
                record_webhook_event(session, event.event_id, event.event_type)
                return WebhookOutcome("processed")

            # Authoritative state, fetched while holding the billing gate.
            state = gateway.retrieve_subscription(event.subscription_id)
            if state.subscription_id != event.subscription_id:
                raise ReconciliationRefused("subscription_state_unrecognized")

            # Raises ReconciliationConflict (roll back, event left
            # unrecorded) or SubscriptionStateInvalid before any write.
            try:
                result = _reconcile_subscription(
                    session,
                    user_id,
                    state,
                    allowed_price_ids=allowed_price_ids,
                )
            except ReconciliationConflict:
                # Raised before any write. On a closed account the second
                # subscription is accounted for instead (A3).
                if not _closed_account_unlinked(session, user_id, state, gateway=gateway,
                                                allowed_price_ids=allowed_price_ids, event_id=event.event_id):
                    raise
                record_webhook_event(session, event.event_id, event.event_type)
                return WebhookOutcome("processed")

            if result == "belongs_elsewhere":
                if _closed_account_unlinked(session, user_id, state, gateway=gateway,
                                            allowed_price_ids=allowed_price_ids, event_id=event.event_id):
                    record_webhook_event(session, event.event_id, event.event_type)
                    return WebhookOutcome("processed")
                return _unmatched(session, event)

            if result == "ignored_historical":
                # A delayed terminal event for an older subscription: keep
                # the current linkage, entitlement, and pending Checkout.
                record_webhook_event(session, event.event_id, event.event_type)
                return WebhookOutcome("ignored_historical")

            _closure_cancellation(
                session,
                user_id,
                state,
                gateway=gateway,
                allowed_price_ids=allowed_price_ids,
                event_id=event.event_id,
            )

            # Recorded only after reconciliation, in the same transaction.
            record_webhook_event(session, event.event_id, event.event_type)
            return WebhookOutcome("processed")
    except IntegrityError:
        # Two deliveries of an event with no lockable account both inserted;
        # the unique event id rejected the second.
        with session_factory() as session:
            apply_billing_limits(session)
            if webhook_event_processed(session, event.event_id):
                return WebhookOutcome("duplicate")

        raise


# --- refunds and disputes ---------------------------------------------------------------


class CaseStateInvalid(Exception):
    """Stripe reported a refund or dispute that is not usable (a different object than requested, a
    negative or missing amount, an unknown currency). Raised before any write, so the event stays
    unrecorded and Stripe retries. Carries no details."""


_CURRENCY = re.compile(r"[a-z]{3}")


def _case_facts(kind: str, object_id: str, state) -> dict:
    """The validated facts of a case, or CaseStateInvalid. Amounts and currency are checked here but
    never stored: Stripe is billing truth for them."""
    if kind == "refund":
        if (state.charge_id != object_id or state.amount < 0 or state.amount_refunded < 0
                or state.amount_refunded > state.amount or not _CURRENCY.fullmatch(state.currency)):
            raise CaseStateInvalid()
        return dict(charge_id=state.charge_id, customer_id=state.customer_id,
                    provider_status="refunded" if state.refunded else "partially_refunded", reason=None)
    if (state.dispute_id != object_id or state.amount < 0 or not _CURRENCY.fullmatch(state.currency)
            or not state.status or len(state.status) > 40):
        raise CaseStateInvalid()
    reason = state.reason if state.reason and len(state.reason) <= 60 else None
    return dict(charge_id=state.charge_id, customer_id=state.customer_id, provider_status=state.status,
                reason=reason)


def _process_case(event: WebhookEvent, *, gateway: BillingGateway,
                  session_factory: sessionmaker[Session]) -> WebhookOutcome:
    """Record a refund or dispute as a billing case. Its facts come from Stripe, fetched once to find
    the account and again under that account's billing gate (its row is locked only at the commit); the
    case and the event record commit together."""
    kind = "refund" if event.event_type == "charge.refunded" else "dispute"
    fetch = gateway.retrieve_charge if kind == "refund" else gateway.retrieve_dispute

    with session_factory() as session:
        apply_billing_limits(session)
        if webhook_event_processed(session, event.event_id):
            return WebhookOutcome("duplicate")

    if event.object_id is None:
        with session_factory() as session, session.begin():
            apply_billing_limits(session)
            if webhook_event_processed(session, event.event_id):
                return WebhookOutcome("duplicate")
            return _unmatched(session, event)

    facts = _case_facts(kind, event.object_id, fetch(event.object_id))
    with session_factory() as session:
        apply_billing_limits(session)
        located = _locate_user(session, WebhookEvent(
            event_id=event.event_id, event_type=event.event_type, subscription_id=None,
            customer_id=facts["customer_id"] or event.customer_id, kalillac_user_id=None, livemode=event.livemode))

    try:
        with session_factory() as session, session.begin(), _AccountSeal(session) as seal:
            apply_billing_limits(session)
            if located is not None:
                lock_billing_operations(session, located)
            user_id = located if located is not None and seal.defer(located) else None
            if webhook_event_processed(session, event.event_id):
                return WebhookOutcome("duplicate")
            if user_id is not None:
                # Authoritative facts, fetched again while holding the billing gate.
                facts = _case_facts(kind, event.object_id, fetch(event.object_id))
            _case, changed = upsert_billing_case(session, user_id=user_id, kind=kind,
                                                 provider_object_id=event.object_id, event_id=event.event_id,
                                                 **facts)
            record_webhook_event(session, event.event_id, event.event_type)
            if changed:
                # Kind and status only: never an amount, an id, an email or a reason.
                print(f"WARN: STRIPE_BILLING_CASE {kind} {facts['provider_status']}"
                      f"{'' if user_id is not None else ' unmatched'}")
            return WebhookOutcome("case_recorded")
    except IntegrityError:
        # A concurrent delivery of this event, or of another event for the same object, won the insert.
        with session_factory() as session:
            apply_billing_limits(session)
            if webhook_event_processed(session, event.event_id):
                return WebhookOutcome("duplicate")
        raise


# --- operator recovery ---------------------------------------------------------------


@dataclass(frozen=True)
class ReconcileOutcome:
    """subscription_reconciled | checkout_recovered | checkout_open |
    checkout_expired | checkout_attempt_absent | nothing_to_reconcile |
    account_not_found; refusals that keep the hold: checkout_attempt_pending |
    checkout_attempt_unresolved (and, for a closure refresh,
    billing_resolution_required)

    closure: the closed-account safety net's case reason when it acted
    (cancellation_scheduled | cancellation_unconfirmed |
    cancellation_refused), else None."""

    result: str
    closure: str | None = None


class ReconciliationRefused(Exception):
    """Operator recovery found provider evidence it must not act on.

    Raised inside the reconciliation transaction, so nothing is written.
    code is one stable value and the only detail carried:
    - ownership_mismatch: the subscription or its customer belongs to
      another account, or the account is linked to a different customer;
    - owner_metadata_missing / owner_metadata_mismatch: a subscription
      recovered through Checkout does not name exactly this account;
    - checkout_state_unrecognized / subscription_state_unrecognized: Stripe
      returned a state that is not proven usable (an unknown Checkout
      status, a completed Checkout without a subscription, or an object
      other than the one requested).
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ReconciliationBusy(Exception):
    """Operator reconciliation hit its lock or statement timeout (for
    example, a webhook held the account lock longer than the limit). The
    transaction rolled back; carries no details."""


# Fixed bounds for every billing transaction (kalillac_billing.deadlines); not configurable, so an
# operator cannot disable or widen them. SET LOCAL ends with the transaction, so a pooled connection
# never keeps them. The operator names are kept for the reconciliation tools and their tests.
OPERATOR_TIMEOUT_STATEMENTS = BILLING_TIMEOUT_STATEMENTS
_OPERATOR_TIMEOUT_SQLSTATES = TIMEOUT_SQLSTATES


def apply_billing_limits(session: Session) -> None:
    """The limits of one billing transaction, set explicitly at its start: the fixed lock, statement and idle
    limits, then (inside a billing operation) the statement and lock limits shortened to the operation's
    remaining time, set again after each provider call (kalillac_billing.deadlines.apply_deadline_limits)."""
    dialect = session.get_bind().dialect.name

    if dialect == "postgresql":
        for statement in BILLING_TIMEOUT_STATEMENTS:
            session.execute(text(statement))
        apply_deadline_limits(session)
        return

    if dialect == "sqlite":
        # Test databases only: SQLite has no such settings, and its own
        # busy timeout bounds waiting.
        return

    # Never run unbounded against an unrecognized database.
    raise RuntimeError("Billing requires PostgreSQL.")


# --- the customer-wide reconciliation before a closure (docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A3) ----------
#
# The guard judges only the linked subscription. An account with a Stripe customer is closed only after a
# complete, authoritative reading of everything that customer can still be charged for, made by this closure
# under the account's billing gate (every writer of account_billing, Checkout included, takes it):
# 1. Checkout: every open Checkout Session of the customer (Stripe's listing filtered to open) is expired
#    first, and must then read back expired. One that completed meanwhile refuses the closure (its
#    subscription is reconciled by its webhook; the customer retries). No new session can start meanwhile:
#    Kalillac creates sessions only under the gate this closure holds.
# 2. Subscriptions: Stripe's listing of the customer's subscriptions; any other than the linked one that is
#    not canceled or incomplete_expired refuses the closure (an unknown status included).
# 3. Invoices: any draft, open or uncollectible invoice with an amount still owed, or one in a status this
#    code does not know, refuses the closure.
# 4. PaymentIntents: any not succeeded or canceled (processing, every requires_* status, an unknown one)
#    refuses the closure.
# Only complete evidence counts. A listing that fails, is malformed, names any other (or no) customer, or
# does not end within CUSTOMER_LISTING_PAGES pages, a session whose expiry cannot be read back, or a gateway
# without one of the listings, raises ClosureEvidenceIncomplete with its own code: nothing is confirmed, the
# account stays open, and the customer keeps billing access, cancellation and support. An obligation found
# returns its own code: the closure is refused and routed to billing resolution; no refund or dispute
# policy is applied here.

CUSTOMER_LISTING_PAGES = 5
CUSTOMER_SUBSCRIPTION_PAGES = CUSTOMER_LISTING_PAGES
INVOICE_SETTLED_STATUSES = frozenset({"paid", "void"})
INVOICE_OWING_STATUSES = frozenset({"draft", "open", "uncollectible"})
PAYMENT_INTENT_FINAL_STATUSES = frozenset({"succeeded", "canceled"})

# The closure was refused because an obligation exists: the customer resolves it (409).
CLOSURE_RESOLUTION_CODES = frozenset({
    "customer_subscription_live",
    "customer_invoice_outstanding",
    "customer_payment_pending",
    "customer_checkout_completed",
})
# The closure was refused because the evidence is incomplete: nothing is known to be owed, retry (503).
CLOSURE_EVIDENCE_CODES = frozenset({
    "customer_identity_missing",
    "customer_listing_unsupported",
    "customer_listing_unavailable",
    "customer_listing_incomplete",
    "customer_identity_mismatch",
    "customer_checkout_unrecognized",
    "customer_checkout_expiry_unconfirmed",
})


class ClosureEvidenceIncomplete(Exception):
    """The customer-wide reconciliation before a closure could not be completed. Carries only its stable
    code (CLOSURE_EVIDENCE_CODES); never a provider message or an id."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _customer_listing(listing, customer: str, items_of, **window):
    """Every item of one complete customer listing, each checked to be the customer's own."""
    if listing is None:
        raise ClosureEvidenceIncomplete("customer_listing_unsupported")
    after = None
    for _ in range(CUSTOMER_LISTING_PAGES):
        try:
            page = listing(customer_id=customer, starting_after=after, **window)
        except BillingProviderError:
            raise ClosureEvidenceIncomplete("customer_listing_unavailable") from None
        items = items_of(page)
        if not isinstance(items, tuple) or not isinstance(page.has_more, bool):
            raise ClosureEvidenceIncomplete("customer_listing_unavailable")
        for item in items:
            if item.customer_id != customer:
                raise ClosureEvidenceIncomplete("customer_identity_mismatch")
        yield from items
        if not page.has_more:
            return
        after = page.last_id
        if not after:
            raise ClosureEvidenceIncomplete("customer_listing_incomplete")
    print("WARN: BILLING_CLOSURE_LISTING_INCOMPLETE")
    raise ClosureEvidenceIncomplete("customer_listing_incomplete")


def _expire_for_closure(gateway, session_id: str) -> CheckoutSessionState:
    """Expire one Checkout Session for a closure and return its state as Stripe reports it afterwards. A
    refused or unanswered expiry is read back (the session may have completed or expired meanwhile); a
    session that cannot be read back is not evidence of anything."""
    expire = getattr(gateway, "expire_checkout_session", None)
    if expire is None:
        raise ClosureEvidenceIncomplete("customer_listing_unsupported")
    try:
        state = expire(session_id)
    except BillingProviderError:
        state = None
    if state is None or state.session_id != session_id or state.status != "expired":
        try:
            state = gateway.retrieve_checkout_session(session_id)
        except BillingProviderError:
            raise ClosureEvidenceIncomplete("customer_checkout_expiry_unconfirmed") from None
    if state.session_id != session_id:
        raise ClosureEvidenceIncomplete("customer_identity_mismatch")
    return state


def _customer_closure_blocker(gateway, billing: AccountBilling) -> str | None:
    """The first obligation (a CLOSURE_RESOLUTION_CODES code) of the account's Stripe customer that refuses the
    closure, or None when the complete reading found none. Raises ClosureEvidenceIncomplete when the reading
    is not complete. An account without a Stripe customer has nothing to read."""
    customer = billing.stripe_customer_id
    if not customer:
        return None

    # 1. Nothing can be completed after the closure: every open session is expired first.
    still_open = []
    for state in _customer_listing(getattr(gateway, "list_customer_open_checkout_sessions_page", None),
                                   customer, lambda page: page.sessions):
        if state.status != "open":
            raise ClosureEvidenceIncomplete("customer_checkout_unrecognized")
        still_open.append(state.session_id)
    completed = False
    for session_id in still_open:
        after = _expire_for_closure(gateway, session_id)
        if after.status == "complete":
            completed = True
        elif after.status != "expired":
            raise ClosureEvidenceIncomplete("customer_checkout_expiry_unconfirmed")

    # 2-4. Read after the expiries, so a session that completed meanwhile shows its subscription here.
    found = []
    for state in _customer_listing(getattr(gateway, "list_customer_subscriptions_page", None), customer,
                                   lambda page: page.subscriptions):
        if state.subscription_id != billing.stripe_subscription_id and not _is_terminal(state.status):
            found.append("customer_subscription_live")
    if completed:
        found.append("customer_checkout_completed")
    for invoice in _customer_listing(getattr(gateway, "list_customer_invoices_page", None), customer,
                                     lambda page: page.invoices):
        if invoice.status in INVOICE_SETTLED_STATUSES:
            continue
        if invoice.status in INVOICE_OWING_STATUSES:
            remaining = invoice.amount_remaining
            if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
                raise ClosureEvidenceIncomplete("customer_listing_unavailable")
            if remaining == 0:
                continue
        found.append("customer_invoice_outstanding")
    for intent in _customer_listing(getattr(gateway, "list_customer_payment_intents_page", None), customer,
                                    lambda page: page.payment_intents):
        if intent.status not in PAYMENT_INTENT_FINAL_STATUSES:
            found.append("customer_payment_pending")
    if found:
        print(f"WARN: BILLING_CLOSURE_OBLIGATION {found[0]}")
        return found[0]
    return None


def _expire_stored_session_for_closure(billing: AccountBilling, gateway) -> None:
    """The account's own stored Checkout Session, still open at a closure: expire it, so the closure need not
    wait for it to lapse and it can never be completed afterwards. Expired -> cleared like any expired
    session; complete (it was paid meanwhile) -> kept, so the guard refuses the closure until its
    subscription is reconciled."""
    session_id = billing.stripe_checkout_session_id
    if not session_id or getattr(gateway, "expire_checkout_session", None) is None:
        return
    state = _expire_for_closure(gateway, session_id)
    if state.status == "expired":
        try:
            _discard_session(session_id, state)(billing)
        except ReconciliationRefused:
            # Its customer is not this account's to keep: the identity is unresolved, nothing is confirmed.
            raise ClosureEvidenceIncomplete("customer_identity_mismatch") from None


def _apply_operator_limits(session: Session) -> None:
    apply_billing_limits(session)


def _is_operator_timeout(exc: DBAPIError) -> bool:
    return is_timeout(exc)


def _require_requested_subscription(
    state: SubscriptionState,
    subscription_id: str,
) -> None:
    """Stripe must return the subscription asked for, with a status. An
    unknown status string still follows the shared policy (free,
    nonterminal); a missing one is malformed and is not applied."""

    if state.subscription_id != subscription_id or not (
        isinstance(state.status, str) and state.status
    ):
        raise ReconciliationRefused("subscription_state_unrecognized")


def _refresh_linked_subscription(
    session: Session,
    user_id: uuid.UUID,
    billing: AccountBilling,
    gateway: BillingGateway,
    allowed_price_ids: frozenset[str],
) -> ReconcileOutcome:
    subscription_id = billing.stripe_subscription_id
    state = gateway.retrieve_subscription(subscription_id)
    _require_requested_subscription(state, subscription_id)

    result = _reconcile_subscription(
        session,
        user_id,
        state,
        allowed_price_ids=allowed_price_ids,
    )

    if result == "belongs_elsewhere":
        raise ReconciliationRefused("ownership_mismatch")

    if result != "applied":
        # The linked subscription itself is never historical; anything else
        # is not proven and is not reported as success.
        raise ReconciliationRefused("subscription_state_unrecognized")

    _settle_stored_session(billing, gateway)

    closure = _closure_cancellation(
        session, user_id, state, gateway=gateway,
        allowed_price_ids=allowed_price_ids, event_id=RECONCILIATION_MARKER,
    )
    return ReconcileOutcome("subscription_reconciled", closure)


def _settle_stored_session(billing: AccountBilling, gateway: BillingGateway) -> None:
    """A Checkout Session still stored beside a refreshed, linked, live
    subscription (one not paid yet keeps it). It blocks closure while stored,
    so resolve it from Stripe: expired, or complete for this same
    subscription -> cleared; open, or complete for another subscription ->
    kept (still pending, still blocking)."""

    session_id = billing.stripe_checkout_session_id

    if not session_id:
        return

    checkout = gateway.retrieve_checkout_session(session_id)

    if checkout.session_id != session_id:
        raise ReconciliationRefused("checkout_state_unrecognized")

    if checkout.status == "expired" or (
        checkout.status == "complete"
        and checkout.subscription_id == billing.stripe_subscription_id
    ):
        _discard_session(session_id, checkout)(billing)


def _recover_from_checkout(
    session: Session,
    user_id: uuid.UUID,
    billing: AccountBilling,
    gateway: BillingGateway,
    allowed_price_ids: frozenset[str],
    checkout: CheckoutSessionState | None = None,
) -> ReconcileOutcome:
    session_id = billing.stripe_checkout_session_id
    if checkout is None:
        checkout = gateway.retrieve_checkout_session(session_id)

    if checkout.session_id != session_id:
        raise ReconciliationRefused("checkout_state_unrecognized")

    if checkout.status == "open":
        # Still payable: nothing to repair and nothing written.
        return ReconcileOutcome("checkout_open")

    if checkout.status == "expired":
        # Confirmed dead: clear only this stored attempt, so a later
        # Checkout can begin through the guarded path.
        _discard_session(session_id, checkout)(billing)
        return ReconcileOutcome("checkout_expired")

    if checkout.status != "complete" or not checkout.subscription_id:
        raise ReconciliationRefused("checkout_state_unrecognized")

    state = gateway.retrieve_subscription(checkout.subscription_id)
    _require_requested_subscription(state, checkout.subscription_id)

    # A subscription not yet linked here is linked only when Stripe's own
    # metadata names exactly this account.
    if not state.kalillac_user_id:
        raise ReconciliationRefused("owner_metadata_missing")

    if _parse_user_id(state.kalillac_user_id) != user_id:
        raise ReconciliationRefused("owner_metadata_mismatch")

    result = _reconcile_subscription(
        session,
        user_id,
        state,
        allowed_price_ids=allowed_price_ids,
        checkout_completed=True,
    )

    if result == "belongs_elsewhere":
        raise ReconciliationRefused("ownership_mismatch")

    if result != "applied":
        raise ReconciliationRefused("subscription_state_unrecognized")

    closure = _closure_cancellation(
        session, user_id, state, gateway=gateway,
        allowed_price_ids=allowed_price_ids, event_id=RECONCILIATION_MARKER,
    )
    return ReconcileOutcome("checkout_recovered", closure)


def reconcile_account(
    user_id: uuid.UUID, *, gateway: BillingGateway, session_factory: sessionmaker[Session],
    allowed_price_ids: frozenset[str], clock: Callable[[], datetime] = _utc_now,
) -> ReconcileOutcome:
    """Reconcile the provider state linked to this account."""
    return _reconcile_account(user_id, gateway=gateway, session_factory=session_factory,
                              allowed_price_ids=allowed_price_ids, clock=clock)


@with_deadline(RECONCILE_DEADLINE_SECONDS)
def _reconcile_account(
    user_id: uuid.UUID,
    *,
    gateway: BillingGateway,
    session_factory: sessionmaker[Session],
    allowed_price_ids: frozenset[str],
    closure_confirmation: tuple[uuid.UUID, int | None, uuid.UUID] | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> ReconcileOutcome:
    """Repair one account's billing and entitlement from its own stored
    Stripe evidence, for an operator (never an HTTP route).

    One transaction, under the same billing gate as Checkout and webhooks (the account row is locked at
    its commit, _AccountSeal):
    1. take the gate, then read the billing row;
    2. a linked subscription -> re-fetch exactly that subscription and apply
       it through the shared webhook policy (_reconcile_subscription);
    3. otherwise a stored Checkout Session -> re-fetch exactly that session:
       open -> checkout_open, nothing written; expired -> clear that pending
       attempt, checkout_expired; complete -> fetch its subscription, which
       must name this account in its metadata, apply it, and clear the
       attempt, checkout_recovered;
    4. nothing stored -> nothing_to_reconcile, without any Stripe call;
    5. a Checkout attempt with no recorded session -> resolved from Stripe's
       records (_search_attempt, see "Checkout attempts whose session was
       never recorded"): recorded and handled as in step 3, cleared
       (checkout_attempt_absent), or kept (checkout_attempt_pending,
       checkout_attempt_unresolved, returned before any closure
       confirmation is written).
    A linked subscription Stripe has ended (canceled, incomplete_expired)
    alongside a stored Checkout Session is the re-subscribe case: step 3
    runs, and the shared linkage rule replaces the ended subscription.

    Only the account's locally stored ids are used; no caller can supply a
    subscription or session id. No webhook event is recorded.

    The transaction first sets the fixed operator limits
    (OPERATOR_TIMEOUT_STATEMENTS), so waiting for the account lock or any
    statement is bounded; a timeout raises ReconciliationBusy. Raises
    BillingProviderError, SubscriptionStateInvalid, ReconciliationConflict,
    ReconciliationRefused, or ReconciliationBusy, each after rolling
    everything back.
    """

    if not isinstance(user_id, uuid.UUID):
        raise TypeError("user_id must be a UUID.")
    # A closure refresh passes the gateway already bounded by its own, outer deadline.
    gateway = bounded(gateway, RECONCILE_DEADLINE_SECONDS)

    try:
        _seat_entitlement(session_factory, user_id)
        with session_factory() as session, session.begin(), _AccountSeal(session) as seal:
            # Before the lock: nothing has been read, fetched, or written.
            _apply_operator_limits(session)
            if closure_confirmation is None:
                lock_billing_operations(session, user_id)

            if not seal.defer(user_id):
                return ReconcileOutcome("account_not_found")

            checkpoint()   # the gate wait is over: limits from the time left
            # A fresh session, read after the gate: nothing cached predates it.
            billing = get_billing(session, user_id)

            if billing is None:
                return ReconcileOutcome("nothing_to_reconcile")

            linked = billing.stripe_subscription_id
            if billing.stripe_checkout_session_id and linked and _is_terminal(billing.subscription_status):
                result = _recover_from_checkout(session, user_id, billing, gateway, allowed_price_ids)
                if result.result == "checkout_expired" and closure_confirmation is not None:
                    result = _refresh_linked_subscription(session, user_id, billing, gateway, allowed_price_ids)
            elif linked:
                result = _refresh_linked_subscription(session, user_id, billing, gateway, allowed_price_ids)
                # A refreshed terminal subscription may coexist with a newer Checkout.
                if billing.stripe_checkout_session_id and _is_terminal(billing.subscription_status):
                    result = _recover_from_checkout(session, user_id, billing, gateway, allowed_price_ids)
            elif billing.stripe_checkout_session_id:
                result = _recover_from_checkout(session, user_id, billing, gateway, allowed_price_ids)
            else:
                result = ReconcileOutcome("nothing_to_reconcile")

            attempt = _snapshot_attempt(billing)
            if attempt is not None:
                finding = _search_attempt(user_id, attempt, gateway, clock())
                settled = _apply_attempt_finding(session, user_id, billing, attempt, finding, gateway,
                                                 recover=True, allowed_price_ids=allowed_price_ids)
                if settled.result in CHECKOUT_ATTEMPT_HELD:
                    return settled
                result = ReconcileOutcome(settled.result, settled.closure or result.closure)
            if closure_confirmation is not None:
                from .closure import billing_evidence, closure_blockers
                if billing_evidence(billing) and not billing.stripe_customer_id:
                    # Stripe may know this account, but not as a customer Kalillac can read whole: the
                    # customer-wide reconciliation is impossible, so nothing is confirmed (0039 refuses too).
                    raise ClosureEvidenceIncomplete("customer_identity_missing")
                _expire_stored_session_for_closure(billing, gateway)
                if closure_blockers(billing):
                    return ReconcileOutcome("billing_resolution_required")
                # A3: the whole customer, not only the linked subscription. Raises ClosureEvidenceIncomplete
                # (rolled back, nothing confirmed) when the reading is not complete.
                blocker = _customer_closure_blocker(gateway, billing)
                if blocker is not None:
                    # Returned, so the expiries above stay recorded; no confirmation is written.
                    return ReconcileOutcome(blocker)
                operation, backend, proof = closure_confirmation
                billing.closure_operation_id = operation
                billing.closure_backend_pid = backend
                billing.closure_proof_id = proof
            return result
    except (DBAPIError, PoolTimeout) as exc:
        # The transaction has already rolled back. Neither the driver's
        # message nor its SQL is carried on.
        if _is_operator_timeout(exc):
            raise ReconciliationBusy() from None
        raise


# --- operator resolution of an unrecorded Checkout attempt ------------------------------------------------
#
# docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A2. An operator's statement never establishes anything: there is no
# "no session" attestation. The only evidence an operator can bring is a Checkout Session id, and it is
# accepted only as Stripe itself reports that session, bound to the exact attempt the operator reviewed,
# and only where every other session of the attempt is accounted for. Absence is established only by the
# automatic, fenced search. What evidence cannot settle stays escalated, never overridden.


@dataclass(frozen=True)
class AttemptEvidence:
    """A Checkout Session an operator identified in Stripe as an attempt's, for the attempt with exactly
    this id (the request is refused if the account's attempt has changed since the operator looked).

    kind is always "provider_session"; any other kind is refused (evidence_insufficient)."""

    kind: str
    session_id: str | None = None
    attempt_id: uuid.UUID | None = None


RESOLUTION_OUTCOMES = frozenset({
    "checkout_recovered", "checkout_open", "checkout_expired", "checkout_attempt_absent",
    "no_unrecorded_attempt",
    # Refused or held, nothing settled (an escalation may be recorded):
    "checkout_attempt_changed", "checkout_attempt_pending", "checkout_attempt_escalated",
    "checkout_attempt_unresolved", "evidence_mismatch", "evidence_insufficient", "account_not_found",
})

# Escalations a verified session can move: the evidence is recorded only as what Stripe says it is. An
# attempt without a fence or with an incomplete listing can never be cleared, but a session of its own that
# is open or complete can be recorded (an open one is then served or expired through the stored-session
# paths; a complete one is reconciled, so a payment is never left unlinked).
_RECORDABLE_UNDER = frozenset({"unfenced_attempt", "listing_incomplete"})


def _other_completions_ended(gateway, finding: _AttemptFinding, chosen: str) -> bool:
    """multiple_completed: the named session may be recorded only when every other completed session of the
    attempt produced a subscription Stripe reports ended (canceled or incomplete_expired)."""
    for state in finding.matches:
        if state.session_id == chosen or state.status != "complete":
            continue
        if not state.subscription_id:
            return False
        subscription = gateway.retrieve_subscription(state.subscription_id)
        if (subscription.subscription_id != state.subscription_id
                or subscription.status not in REPLACEABLE_SUBSCRIPTION_STATUSES):
            return False
    return True


@with_deadline(RECONCILE_DEADLINE_SECONDS)
def resolve_checkout_attempt(
    user_id: uuid.UUID,
    evidence: AttemptEvidence,
    *,
    gateway: BillingGateway,
    session_factory: sessionmaker[Session],
    allowed_price_ids: frozenset[str],
    clock: Callable[[], datetime] = _utc_now,
) -> ReconcileOutcome:
    """Settle an unrecorded Checkout attempt with an operator's evidence, for kalillac_admin only.

    1. The evidence must name the account's current attempt (else checkout_attempt_changed; an operation
       already applied therefore changes nothing when repeated) and a session id.
    2. The automatic search runs first, and Stripe's own records decide: a session it found must be the
       named one; a proven absence is applied only if the named session is one of the (expired) sessions it
       accounted for; a window still open is never overridden (checkout_attempt_pending).
    3. Only an escalated attempt whose escalation verified evidence can move (unfenced_attempt,
       listing_incomplete: an open or complete session is recorded, never an expired one; multiple_completed:
       one complete session, once every other completion's subscription has ended) records the named
       session, re-read from Stripe and proven to be this attempt's (_session_identity). Everything else is
       refused and the attempt stays escalated.
    One transaction under the operator limits and the billing gate (the account row is locked at its commit,
    _AccountSeal); raises like _reconcile_account."""

    if not isinstance(user_id, uuid.UUID):
        raise TypeError("user_id must be a UUID.")
    if evidence.kind != "provider_session" or not evidence.session_id or evidence.attempt_id is None:
        return ReconcileOutcome("evidence_insufficient")
    gateway = bounded(gateway, RECONCILE_DEADLINE_SECONDS)
    try:
        _seat_entitlement(session_factory, user_id)
        with session_factory() as session, session.begin(), _AccountSeal(session) as seal:
            _apply_operator_limits(session)
            lock_billing_operations(session, user_id)
            if not seal.defer(user_id):
                return ReconcileOutcome("account_not_found")
            checkpoint()   # the gate wait is over: limits from the time left
            billing = get_billing(session, user_id)
            attempt = _snapshot_attempt(billing)
            if attempt is None:
                return ReconcileOutcome("no_unrecorded_attempt")
            if attempt.attempt_id != evidence.attempt_id:
                return ReconcileOutcome("checkout_attempt_changed")

            finding = _search_attempt(user_id, attempt, gateway, _as_utc(clock()))
            if finding.kind == "pending":
                return ReconcileOutcome("checkout_attempt_pending")
            if finding.kind == "found":
                if evidence.session_id != finding.session_id:
                    return ReconcileOutcome("evidence_mismatch")
                return _apply_attempt_finding(session, user_id, billing, attempt, finding, gateway, recover=True,
                                              allowed_price_ids=allowed_price_ids)
            if finding.kind == "absent":
                if evidence.session_id not in {state.session_id for state in finding.matches}:
                    return ReconcileOutcome("evidence_mismatch")
                return _apply_attempt_finding(session, user_id, billing, attempt, finding, gateway, recover=True,
                                              allowed_price_ids=allowed_price_ids)
            if finding.kind != "escalate":
                return ReconcileOutcome("evidence_insufficient")

            reason = finding.reason
            checkout = gateway.retrieve_checkout_session(evidence.session_id)
            # An attempt without a fence has no upper bound but now on its sessions' creation.
            bound = attempt if attempt.deadline is not None else replace(attempt, deadline=_as_utc(clock()))
            if not _session_identity(checkout, user_id, bound, evidence.session_id):
                _escalate(billing, reason)
                return ReconcileOutcome("evidence_mismatch")
            if reason in _RECORDABLE_UNDER:
                accepted = checkout.status in ("open", "complete")
            elif reason == "multiple_completed":
                accepted = (checkout.status == "complete"
                            and evidence.session_id in {state.session_id for state in finding.matches}
                            and _other_completions_ended(gateway, finding, evidence.session_id))
            else:
                accepted = False
            if not accepted:
                _escalate(billing, reason)
                return ReconcileOutcome("evidence_insufficient")
            _store_session(attempt.attempt_id, checkout)(billing)
            print("WARN: BILLING_CHECKOUT_ATTEMPT_EVIDENCE_RECORDED")
            return _recover_from_checkout(session, user_id, billing, gateway, allowed_price_ids, checkout)
    except (DBAPIError, PoolTimeout) as exc:
        if _is_operator_timeout(exc):
            raise ReconciliationBusy() from None
        raise


# --- customer cancellation --------------------------------------------------------------


CANCELLATION_OUTCOMES = frozenset(
    {
        "scheduled",            # ends at period end; no further charge, access until then
        "canceled",             # ended now
        "already_canceled",     # Stripe had already reported it explicitly terminal
        "no_subscription",      # nothing linked to cancel
        "provider_unavailable", # Stripe refused, or was not reached: nothing changed
        "outcome_unknown",      # may have changed in Stripe; not confirmed here
        "target_changed",       # bound to another subscription than the one linked now: nothing sent
    }
)
RESUME_OUTCOMES = frozenset(
    {
        "target_changed",
        "resumed",              # renews again at period end
        "not_scheduled",        # no cancellation was scheduled; nothing changed
        "already_canceled",
        "no_subscription",
        "account_closed",       # deletion requested: never resumed
        "provider_unavailable",
        "outcome_unknown",
    }
)


@dataclass(frozen=True)
class CancellationOutcome:
    """outcome: one of CANCELLATION_OUTCOMES (or RESUME_OUTCOMES for a
    resume). access_until: when paid access ends for a scheduled
    cancellation (the current period end), else None."""

    outcome: str
    access_until: datetime | None = None


def cancellation_idempotency_key(
    user_id: uuid.UUID, operation_id: uuid.UUID, action: str
) -> str:
    return f"kalillac-{action}-{user_id}-{operation_id}"


def _change_subscription(gateway, subscription_id, change, achieved):
    """Run a subscription change. Returns (state, confirmed) or a final
    outcome string. A refusal changed nothing; any other failure may have,
    so Stripe is read back and only a state showing the change counts.

    Under an operation deadline the change is sent only while the deadline
    still covers both the change and its read-back: a change without its
    read-back could only end as outcome_unknown."""

    if isinstance(gateway, DeadlineGateway):
        try:
            gateway.deadline.require_call(calls=2)
        except BillingDeadlineExceeded:
            return "provider_unavailable"
    try:
        change()
    except BillingRequestRefused:
        return "provider_unavailable"
    except BillingProviderError:
        pass
    # An idempotency replay can return the original, now outdated response.
    # Use a fresh read even when the mutation returned successfully.
    try:
        state = gateway.retrieve_subscription(subscription_id)
    except BillingProviderError:
        return "outcome_unknown"
    if state.subscription_id != subscription_id or not state.status:
        return "outcome_unknown"
    return state, achieved(state)


def _authorize_change(session_factory: sessionmaker[Session], user_id: uuid.UUID, authorize) -> None:
    """The operation's authority, decided in its own short transaction before anything is read for or sent
    to Stripe: under the account's billing gate, authorize(session) (the V1 recheck of the same original
    session, which locks the account row FOR UPDATE itself and raises to refuse) or, for the owner's
    operation (authorize None, authorized by the administration API), the account's existence. The
    transaction commits at once, so the row lock it took is not held across any provider call.

    Raises LookupError if the account is gone, and whatever authorize raises."""
    with session_factory() as session, session.begin():
        apply_billing_limits(session)
        lock_billing_operations(session, user_id)
        if authorize is not None:
            authorize(session)
        elif session.scalar(select(User.id).where(User.id == user_id)) is None:
            raise LookupError("account no longer exists")
    checkpoint()


# Operations that hold one billing connection while they take another: a subscription change (its gate
# transaction, then the dispatch boundary on a connection of its own) and a closure refresh (its gate, then the
# reconciliation's own transactions). Billing's pool is small and bounded (deadlines.BILLING_POOL_SIZE, no
# overflow): as many of them as there are connections, each holding one across a Stripe wait, would all wait for
# a second that none can free, until the pool timeout refused them ("busy", nothing sent). At most one fewer
# hold a first connection at once, per engine: one is always held by an operation that needs no other, or free,
# so a second connection is always released within a bounded time. Past that limit an operation is refused
# within the pool timeout, before it takes anything (ReconciliationBusy: "busy, retry later", nothing sent).
_TWO_CONNECTION_SLOTS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_TWO_CONNECTION_SLOTS_LOCK = threading.Lock()


def _two_connection_slots(session_factory: sessionmaker[Session]) -> threading.BoundedSemaphore | None:
    bind = (getattr(session_factory, "kw", None) or {}).get("bind")
    if not isinstance(bind, Engine) or bind.dialect.name == "sqlite":
        return None   # SQLite runs the second check inside the caller's transaction (_authorize_dispatch)
    size, overflow = getattr(bind.pool, "size", None), getattr(bind.pool, "_max_overflow", None)
    if not callable(size) or not isinstance(overflow, int) or overflow < 0:
        return None   # not a bounded pool: a second connection never waits on the first
    with _TWO_CONNECTION_SLOTS_LOCK:
        slots = _TWO_CONNECTION_SLOTS.get(bind)
        if slots is None:
            slots = _TWO_CONNECTION_SLOTS[bind] = threading.BoundedSemaphore(max(1, size() + overflow - 1))
        return slots


@contextmanager
def two_connection_slot(session_factory: sessionmaker[Session]):
    """Admission for an operation that holds a billing connection while it takes a second (see above)."""
    slots = _two_connection_slots(session_factory)
    if slots is None:
        yield
        return
    if not slots.acquire(timeout=BILLING_POOL_TIMEOUT_SECONDS):
        print("WARN: BILLING_TWO_CONNECTION_OPERATIONS_BUSY")
        raise ReconciliationBusy()
    try:
        yield
    finally:
        slots.release()


# _authorize_dispatch: the deletion state is not compared (a Checkout passes refuse_closing instead).
_ANY_DELETION_STATE = object()


def _authorize_dispatch(session_factory: sessionmaker[Session], user_id: uuid.UUID, authorize, *,
                        refuse_closing: bool = False, deletion_at=_ANY_DELETION_STATE,
                        within: Session | None = None) -> None:
    """The authorized dispatch boundary: decided again immediately before a payment request leaves for Stripe (a
    Checkout Session created, an open Checkout URL handed out, a subscription change sent), after every Stripe read
    and wait that came before it. An operation admitted earlier is never dispatched on that admission alone: a
    sign-out, a session revocation, a credential change, a quarantine or a deletion request that committed in
    between refuses it here, and nothing is sent.

    One short transaction of its own, committed before the provider call, so the account's users row (which
    authorize(session) locks FOR UPDATE: the V1 recheck of the same original session, refusing a revoked, expired or
    superseded session, an inactive or quarantined account and an unverified email) is never held across Stripe. It
    never takes the billing gate: a subscription change calls it while its own transaction holds that gate, on
    another connection. The account's deletion state is read in the same transaction: refuse_closing (a Checkout)
    refuses a closing account (LookupError); deletion_at (a subscription change) must still be the state its
    transaction decided on, else ReconciliationBusy (nothing sent). A deletion request also revokes every session,
    so the V1 recheck refuses it too. Raises LookupError for a missing account, and whatever authorize raises.

    within: the caller's open transaction, used only on SQLite (development and tests): SQLite serializes
    transactions database-wide (one shared connection in memory, a database write lock on file), so a second
    transaction cannot open while the caller's is open, and none can commit in between either; the check then runs
    in a SAVEPOINT of it. PostgreSQL (the only production database) always gets its own transaction."""
    def decide(session: Session) -> None:
        apply_billing_limits(session)
        if authorize is not None:
            authorize(session)
        current = session.execute(select(User.deletion_requested_at).where(User.id == user_id)).first()
        if current is None:
            raise LookupError("account no longer exists")
        if refuse_closing and current[0] is not None:
            print("WARN: BILLING_DISPATCH_REFUSED account_closing")
            raise LookupError("account closing")
        if deletion_at is not _ANY_DELETION_STATE and current[0] != deletion_at:
            print("WARN: BILLING_ACCOUNT_CHANGED_BEFORE_DISPATCH")
            raise ReconciliationBusy()

    if within is not None and within.get_bind().dialect.name == "sqlite":
        with within.begin_nested():
            decide(within)
    else:
        with session_factory() as session, session.begin():
            decide(session)
    checkpoint()


@with_deadline(SUBSCRIPTION_CHANGE_DEADLINE_SECONDS)
def _mutate_subscription(user_id, *, gateway, session_factory, allowed_price_ids,
                         action, authorize, operation_id, expected_subscription_id=None):
    """expected_subscription_id binds an operation to the subscription it was first issued for (an
    administration retry, A5): when given, the linked subscription must still be exactly that one ("" means
    none was linked), checked under the billing gate before anything is sent; otherwise target_changed and
    nothing is sent. None: unbound (the customer's own request acts on whatever is linked now).

    No lock on the account's users row is held across a Stripe call (sign-in and every V1-authorized
    request lock that row FOR UPDATE under a 3 s limit):

    1. _authorize_change: the authority (the V1 recheck, or the account's existence), in its own short
       transaction; then _seat_entitlement, so the change's own entitlement write is an UPDATE (an INSERT
       would hold KEY SHARE on the users row until the commit).
    2. The change: one transaction holding the account's billing gate from before its first read to its
       commit, sealed (_AccountSeal): every decision, the resume-versus-closed one included, is made on the
       deletion state read when the gate was taken, and the row is locked only at the end, where the commit
       is refused (nothing kept) unless that state is unchanged.

    Why a refused commit never follows a change sent to Stripe: a change is sent only for a linked
    subscription Stripe reports not terminal, and the stored row (written only under this gate) then names a
    subscription that is not terminal either, since Stripe never leaves a terminal state. The deletion
    authorities' billing guard (KLB01/KLB02) admits the closure of such an account only with this
    operation-bound confirmation: a closure refresh whose backend holds this same billing gate until its
    deletion request commits. While this transaction holds the gate, no closure of the account can commit,
    so the state the decision was made on is the state at the commit; the seal re-checks it all the same.

    3. The dispatch boundary (_authorize_dispatch): immediately before the change is sent, after the Stripe read,
       the authority is decided again in its own short transaction (the V1 recheck of the same original session,
       or the account's existence) and the deletion state must still be the one decided on. A sign-out, a session
       revocation, a credential change or a quarantine that committed after step 1 therefore refuses the change
       and nothing is sent; once sent, the outcome follows the uncertainty rules below (outcome_unknown)."""
    if not isinstance(user_id, uuid.UUID):
        raise TypeError("user_id must be a UUID.")

    gateway = bounded(gateway, SUBSCRIPTION_CHANGE_DEADLINE_SECONDS)
    attempted = False
    try:
        _authorize_change(session_factory, user_id, authorize)
        _seat_entitlement(session_factory, user_id)
        # two_connection_slot: this transaction's connection is held while the dispatch boundary takes another.
        with two_connection_slot(session_factory), session_factory() as session, session.begin(), \
                _AccountSeal(session) as seal:
            apply_billing_limits(session)
            lock_billing_operations(session, user_id)
            if not seal.defer(user_id):
                raise LookupError("account no longer exists")
            checkpoint()   # the gate wait is over: limits from the time left
            closed = deletion_requested(session, user_id)
            if action == "resume" and closed:
                return CancellationOutcome("account_closed")
            billing = get_billing(session, user_id)
            linked = billing.stripe_subscription_id if billing is not None else None
            if expected_subscription_id is not None and (linked or "") != expected_subscription_id:
                print("WARN: BILLING_SUBSCRIPTION_CHANGE_TARGET_CHANGED")
                return CancellationOutcome("target_changed")
            if linked is None:
                return CancellationOutcome("no_subscription")
            subscription_id = linked
            try:
                current = gateway.retrieve_subscription(subscription_id)
                _require_requested_subscription(current, subscription_id)
                if _belongs_elsewhere(session, user_id, current):
                    return CancellationOutcome("outcome_unknown")
            except BillingProviderError:
                return CancellationOutcome("provider_unavailable")
            except ReconciliationRefused:
                return CancellationOutcome("outcome_unknown")

            def apply(state):
                if _reconcile_subscription(session, user_id, state, allowed_price_ids=allowed_price_ids) != "applied":
                    raise ReconciliationRefused("subscription_state_unrecognized")

            if _is_terminal(current.status):
                apply(current)
                return CancellationOutcome("already_canceled")
            if action == "resume" and not current.cancel_at_period_end:
                apply(current)
                return CancellationOutcome("not_scheduled")
            # 3. The dispatch boundary: the authority decided again after the Stripe read above, on a connection of
            # its own (this transaction keeps the gate, never the row); a refusal sends nothing.
            _authorize_dispatch(session_factory, user_id, authorize, deletion_at=seal.deletion_at, within=session)
            key = cancellation_idempotency_key(user_id, operation_id or uuid.uuid4(), action)
            attempted = True
            if action == "resume":
                changed = _change_subscription(
                    gateway, subscription_id,
                    lambda: gateway.resume_subscription(subscription_id, idempotency_key=key),
                    lambda state: not _is_terminal(state.status) and not state.cancel_at_period_end,
                )
            else:
                at_period_end = action == "cancel-period-end"
                changed = _change_subscription(
                    gateway, subscription_id,
                    lambda: gateway.cancel_subscription(subscription_id, at_period_end=at_period_end,
                                                         idempotency_key=key),
                    lambda state: _is_terminal(state.status) or (at_period_end and state.cancel_at_period_end),
                )
            if isinstance(changed, str):
                return CancellationOutcome(changed)
            state, confirmed = changed
            apply(state)
            if deletion_requested(session, user_id):
                _closure_cancellation(session, user_id, state, gateway=gateway,
                                      allowed_price_ids=allowed_price_ids, event_id=RECONCILIATION_MARKER)
                if action == "resume":
                    return CancellationOutcome("account_closed")
            if _is_terminal(state.status):
                return CancellationOutcome("already_canceled" if action == "resume" else "canceled")
            if not confirmed:
                return CancellationOutcome("outcome_unknown")
            if action == "resume":
                return CancellationOutcome("resumed")
            access_until = (paid_entitlement_expiry(state)
                            if tier_for_subscription(state, allowed_price_ids) == TIER_PAID else None)
            return CancellationOutcome("scheduled", access_until)
    except (DBAPIError, PoolTimeout, ReconciliationBusy):
        if not attempted:
            # Rolled back before any change was sent (a lock or statement timeout, a lost
            # connection, no free billing connection, the seal's refusal): nothing changed anywhere.
            print("WARN: BILLING_SUBSCRIPTION_CHANGE_NOT_SENT")
            return CancellationOutcome("provider_unavailable")
        print("WARN: BILLING_SUBSCRIPTION_CHANGE_UNCONFIRMED")
        return CancellationOutcome("outcome_unknown")
    except (ReconciliationRefused, ReconciliationConflict, SubscriptionStateInvalid):
        print("WARN: BILLING_SUBSCRIPTION_CHANGE_UNCONFIRMED")
        return CancellationOutcome("outcome_unknown")
    except Exception:
        if not attempted:
            raise
        print("WARN: BILLING_SUBSCRIPTION_CHANGE_UNCONFIRMED")
        return CancellationOutcome("outcome_unknown")


def cancel_subscription(
    user_id: uuid.UUID,
    *,
    gateway: BillingGateway,
    session_factory: sessionmaker[Session],
    allowed_price_ids: frozenset[str],
    at_period_end: bool = True,
    authorize: Callable[[Session], None] | None = None,
    operation_id: uuid.UUID | None = None,
    expected_subscription_id: str | None = None,
) -> CancellationOutcome:
    """Cancel the account's linked subscription: at its period end (default;
    paid access continues until then and nothing more is charged) or now.

    Only the account's own linked subscription is ever touched. The Stripe
    call carries an idempotency key from the account and operation id
    (generated when not given; pass the same one to retry one operation).
    Raises LookupError if the account is gone, and whatever authorize
    raises; every other result is a CancellationOutcome."""

    return _mutate_subscription(
        user_id, gateway=gateway, session_factory=session_factory, allowed_price_ids=allowed_price_ids,
        action="cancel-period-end" if at_period_end else "cancel-now", authorize=authorize,
        operation_id=operation_id, expected_subscription_id=expected_subscription_id,
    )


def resume_subscription(
    user_id: uuid.UUID,
    *,
    gateway: BillingGateway,
    session_factory: sessionmaker[Session],
    allowed_price_ids: frozenset[str],
    authorize: Callable[[Session], None] | None = None,
    operation_id: uuid.UUID | None = None,
    expected_subscription_id: str | None = None,
) -> CancellationOutcome:
    """Undo a scheduled cancellation of the linked subscription. Refused
    for an account whose deletion was requested (account_closed). Same
    error contract as cancel_subscription."""

    return _mutate_subscription(
        user_id, gateway=gateway, session_factory=session_factory, allowed_price_ids=allowed_price_ids,
        action="resume", authorize=authorize, operation_id=operation_id,
        expected_subscription_id=expected_subscription_id,
    )

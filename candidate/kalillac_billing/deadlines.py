"""Bounded billing work: provider request budgets, operation deadlines and database limits.

One provider call. The Stripe client (stripe_gateway.StripeGateway) waits at most
STRIPE_CONNECT_TIMEOUT_SECONDS to connect and STRIPE_READ_TIMEOUT_SECONDS for the response, and makes no
automatic network retry (STRIPE_MAX_NETWORK_RETRIES = 0). stripe-python's own retries sleep between
attempts and honour a provider Retry-After of up to a minute, which no caller here could bound; a retry is
the caller's decision instead (a customer resubmits, Stripe redelivers a webhook, an operator reruns a
reconciliation), and every retried request reuses its idempotency key. So one call costs at most
PROVIDER_CALL_BUDGET_SECONDS.

One billing operation (a Checkout request, one webhook delivery, a cancel or resume, one reconciliation, one
closure refresh) has an overall deadline. A provider call is started only while the remaining budget still
covers that call's worst case (BillingDeadline.require_call), so the operation, and every database lock it
holds while it talks to Stripe, ends within its deadline plus nothing. A call that was not started changed
nothing: BillingDeadlineExceeded is a BillingRequestRefused, which callers already treat as "nothing changed,
retry". A call that was started and then failed keeps its own meaning (refused, or outcome unknown); the
deadline never turns an unknown outcome into a known one and never writes a provider answer that did not
arrive.

Database. Every billing transaction that takes the per-account billing gate or the account row first sets
BILLING_TIMEOUT_STATEMENTS (kalillac_billing.service.apply_billing_limits) (SET LOCAL, so they end with the transaction and never leak into a pooled
connection): waiting for a lock fails after BILLING_LOCK_TIMEOUT, any one statement after
BILLING_STATEMENT_TIMEOUT, and a transaction left idle (for example a worker that stopped while holding the
gate) is ended by PostgreSQL after BILLING_IDLE_TIMEOUT, which is longer than any operation deadline. A
timeout rolls the transaction back; nothing partial is written.
"""
from __future__ import annotations

import time
from typing import Callable

from .gateway import BillingRequestRefused

STRIPE_CONNECT_TIMEOUT_SECONDS = 5.0
STRIPE_READ_TIMEOUT_SECONDS = 15.0
STRIPE_MAX_NETWORK_RETRIES = 0
PROVIDER_CALL_BUDGET_SECONDS = STRIPE_CONNECT_TIMEOUT_SECONDS + STRIPE_READ_TIMEOUT_SECONDS

# Overall deadlines. Each allows the operation's usual provider calls with room for one slow one; a call
# that would not fit is not started.
# Worst cases at PROVIDER_CALL_BUDGET_SECONDS each: a Checkout request makes 1-3 calls (re-read, create,
# re-read) plus a paged search for an unrecorded attempt; a webhook 2 (the object, then its subscription)
# plus 2 for the closed-account safety net; a cancel or resume 3 (read, change, read back); a reconciliation
# or closure refresh several, plus a paged search. Typical calls take well under a second, so these bound
# only the pathological case.
CHECKOUT_DEADLINE_SECONDS = 60.0
WEBHOOK_DEADLINE_SECONDS = 90.0
SUBSCRIPTION_CHANGE_DEADLINE_SECONDS = 75.0
RECONCILE_DEADLINE_SECONDS = 120.0
CLOSURE_DEADLINE_SECONDS = 120.0

BILLING_LOCK_TIMEOUT = "5s"
BILLING_STATEMENT_TIMEOUT = "30s"
# A transaction is idle while it waits for Stripe; the closure gate transaction stays idle for a whole
# refresh (CLOSURE_DEADLINE_SECONDS) and the account closure that follows. Longer than that, so it never
# ends a healthy operation; it ends a transaction whose worker stopped, releasing its locks.
BILLING_IDLE_TIMEOUT = "180s"
BILLING_TIMEOUT_STATEMENTS = (
    f"SET LOCAL lock_timeout = '{BILLING_LOCK_TIMEOUT}'",
    f"SET LOCAL statement_timeout = '{BILLING_STATEMENT_TIMEOUT}'",
    f"SET LOCAL idle_in_transaction_session_timeout = '{BILLING_IDLE_TIMEOUT}'",
)
# PostgreSQL SQLSTATEs for lock_not_available (lock_timeout) and query_canceled (statement_timeout).
TIMEOUT_SQLSTATES = frozenset({"55P03", "57014"})


class BillingDeadlineExceeded(BillingRequestRefused):
    """The operation's deadline does not leave room for another provider call, so it was not sent and
    changed nothing. Carries no details."""


class BillingDeadline:
    """The remaining time of one billing operation. clock is monotonic seconds (injectable for tests)."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic,
                 call_budget: float = PROVIDER_CALL_BUDGET_SECONDS) -> None:
        if seconds < 0 or call_budget <= 0:
            raise ValueError("deadline and call budget must be positive")
        self._clock = clock
        self._ends = clock() + seconds
        self._call_budget = call_budget

    def remaining(self) -> float:
        return self._ends - self._clock()

    def require_call(self, calls: int = 1) -> None:
        """Raise BillingDeadlineExceeded unless `calls` more provider calls fit in the remaining time."""
        if self.remaining() < self._call_budget * calls:
            print("WARN: BILLING_DEADLINE_EXCEEDED")
            raise BillingDeadlineExceeded()


# Gateway methods that never reach the provider: verifying a webhook signature is local.
_LOCAL_METHODS = frozenset({"parse_webhook"})


class DeadlineGateway:
    """A BillingGateway whose provider calls each first check the operation's deadline. Attributes that are
    not methods (test fakes keep state on the gateway) and local methods pass straight through."""

    def __init__(self, gateway, deadline: BillingDeadline) -> None:
        self._gateway = gateway
        self.deadline = deadline

    def __getattr__(self, name):
        attribute = getattr(self._gateway, name)
        if name.startswith("_") or name in _LOCAL_METHODS or not callable(attribute):
            return attribute

        def bounded(*args, **kwargs):
            self.deadline.require_call()
            return attribute(*args, **kwargs)

        return bounded

    def __repr__(self) -> str:
        return "DeadlineGateway()"


def bounded(gateway, seconds: float):
    """The gateway bounded by a deadline of `seconds`, or the gateway itself when it is already bounded (a
    nested operation keeps the outer, earlier deadline)."""
    if gateway is None or isinstance(gateway, DeadlineGateway):
        return gateway
    return DeadlineGateway(gateway, BillingDeadline(seconds))


def is_timeout(error) -> bool:
    """True for a database error raised by lock_timeout or statement_timeout."""
    original = getattr(error, "orig", None)
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return sqlstate in TIMEOUT_SQLSTATES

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

import contextvars
from contextlib import contextmanager
import functools
import threading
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

# Genuine elapsed bounds (docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A4). The client's connect and read timeouts
# bound each socket wait, not a whole request (a response that trickles in can outlast them), so every Stripe
# request also runs under a wall-clock cap: past PROVIDER_CALL_BUDGET_SECONDS the caller stops waiting and the
# request's outcome is unknown (exactly as for a lost connection), whatever the abandoned request later does.
# At most PROVIDER_CALL_SLOTS requests (running or abandoned) exist at once; past that a new request is not
# sent at all (a refusal: nothing changed).
PROVIDER_CALL_SLOTS = 16
# Billing's own connection pool (kalillac_db.engine.get_billing_session_factory): a billing operation waiting on
# Stripe holds one of these, never one of the connections authentication uses.
BILLING_POOL_SIZE = 3
BILLING_POOL_OVERFLOW = 0
BILLING_POOL_TIMEOUT_SECONDS = 2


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


class ProviderCallAbandoned(Exception):
    """A provider request outlived its wall-clock cap; the caller stopped waiting. Its outcome is unknown."""


class ProviderCallsSaturated(BillingRequestRefused):
    """PROVIDER_CALL_SLOTS requests are already in flight; this one was not sent, so it changed nothing (a
    refusal, like BillingDeadlineExceeded)."""


_SLOTS = threading.BoundedSemaphore(PROVIDER_CALL_SLOTS)


def call_within(fn: Callable, seconds: float = PROVIDER_CALL_BUDGET_SECONDS):
    """fn() on its own daemon thread, waited for at most `seconds` (wall clock). Raises ProviderCallsSaturated
    (nothing started) or ProviderCallAbandoned (started, outcome unknown); otherwise fn's result or error."""
    if not _SLOTS.acquire(blocking=False):
        print("WARN: BILLING_PROVIDER_CALLS_SATURATED")
        raise ProviderCallsSaturated()
    box: dict = {}
    done = threading.Event()

    def run():
        try:
            box["value"] = fn()
        except BaseException as error:        # Carried to the caller unchanged.
            box["error"] = error
        finally:
            _SLOTS.release()
            done.set()

    threading.Thread(target=run, name="kalillac-provider-call", daemon=True).start()
    if not done.wait(seconds):
        print("WARN: BILLING_PROVIDER_CALL_ABANDONED")
        raise ProviderCallAbandoned()
    if "error" in box:
        raise box["error"]
    return box["value"]


# The deadline of the billing operation running in this context (a request's thread, a tool's process), read
# by the billing engine before every statement (install_statement_deadlines).
_CURRENT_DEADLINE: contextvars.ContextVar = contextvars.ContextVar("kalillac_billing_deadline", default=None)
# A statement never gets less than this (PostgreSQL treats 0 as "no limit"): past the deadline every statement
# is cancelled at once.
_MINIMUM_STATEMENT_MS = 1


@contextmanager
def deadline_scope(gateway):
    """Run billing database work under the deadline of `gateway` (a DeadlineGateway), unless an outer scope
    already set an earlier one."""
    deadline = getattr(gateway, "deadline", None)
    outer = _CURRENT_DEADLINE.get()
    if deadline is None or (outer is not None and outer.remaining() <= deadline.remaining()):
        yield
        return
    token = _CURRENT_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _CURRENT_DEADLINE.reset(token)


def with_deadline(seconds: float):
    """Decorate a billing operation that takes a keyword `gateway`: it receives the gateway bounded by a
    deadline of `seconds` (or the caller's, earlier one) and every database statement it runs is limited to that
    deadline's remaining time."""

    def decorate(fn):
        @functools.wraps(fn)
        def run(*args, **kwargs):
            gateway = bounded(kwargs.get("gateway"), seconds)
            if gateway is not None:
                kwargs["gateway"] = gateway
            with deadline_scope(gateway):
                return fn(*args, **kwargs)

        return run

    return decorate


def statement_limits(deadline) -> tuple[int, int]:
    """(statement_timeout ms, lock_timeout ms) for the next statement: the fixed limits, shortened to the
    operation's remaining time."""
    statement = int(_seconds(BILLING_STATEMENT_TIMEOUT) * 1000)
    lock = int(_seconds(BILLING_LOCK_TIMEOUT) * 1000)
    if deadline is not None:
        left = max(_MINIMUM_STATEMENT_MS, int(deadline.remaining() * 1000))
        statement, lock = min(statement, left), min(lock, left)
    return statement, lock


def _seconds(value: str) -> float:
    if not value.endswith("s"):
        raise ValueError(value)
    return float(value[:-1])


def install_statement_deadlines(engine) -> None:
    """On a PostgreSQL billing engine: before every statement run inside a deadline_scope, set this
    transaction's statement_timeout and lock_timeout to what the operation has left, so no statement (and no
    lock wait) can run past the operation's deadline. Outside a scope nothing is added."""
    from sqlalchemy import event

    if engine.dialect.name != "postgresql":
        return

    @event.listens_for(engine, "before_cursor_execute")
    def _bound(conn, cursor, statement, parameters, context, executemany):
        deadline = _CURRENT_DEADLINE.get()
        if deadline is None or conn.in_transaction() is False:
            return
        statement_ms, lock_ms = statement_limits(deadline)
        cursor.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true),"
                       " pg_catalog.set_config('lock_timeout', %s, true)",
                       (f"{statement_ms}ms", f"{lock_ms}ms"))


def is_timeout(error) -> bool:
    """True for a database error raised by lock_timeout or statement_timeout, and for billing's pool having no
    free connection within BILLING_POOL_TIMEOUT_SECONDS (nothing ran: the same "busy, retry later")."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    if isinstance(error, PoolTimeout):
        return True
    original = getattr(error, "orig", None)
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return sqlstate in TIMEOUT_SQLSTATES

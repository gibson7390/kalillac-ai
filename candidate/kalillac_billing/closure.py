"""Shared billing-closure policy and operation-bound Stripe confirmation."""

from __future__ import annotations

from datetime import datetime
import hashlib
from typing import Callable
import uuid

GUARD_FUNCTION = "commercial_billing_closure_guard"
GUARD_SIGNATURE = "kalillac.commercial_billing_closure_guard()"
GUARD_TRIGGER = "trg_account_closure_billing_guard"
# Implementation-defined SQLSTATE class 'K' (first character I-Z): never raised by PostgreSQL itself.
BLOCKED_SQLSTATE = "KLB01"

TERMINAL_STATUSES = frozenset({"canceled", "incomplete_expired"})
ENDING_STATUSES = frozenset({"active", "trialing"})       # Resolved when cancel_at_period_end is set.
CONFIRMATION_SQLSTATE = "KLB02"

# The V1 classifier checks the exact trigger and pinned source digest.
#
# 0039 (this body): an account Stripe may know (any provider footprint: a Stripe customer, a subscription, a
# Checkout Session, a Checkout attempt or its customer snapshot; billing_evidence) is closed only on the
# operation-bound confirmation (KLB02) that only refresh_before_closure's complete customer-wide
# reconciliation writes: this very operation's id, written by a backend that still holds the account's
# billing gate and the operation's proof lock. Missing, stale (another operation's, or one whose backend
# released its locks) and mismatched proof are all KLB02. Before that, closure is refused (KLB01) while any
# Checkout is pending, while the footprint has no Stripe customer (the customer-wide reading is impossible),
# or while a linked subscription can still charge (anything but explicitly terminal, or active/trialing set
# to end at period end). An account with no footprint (no row, or a row naming nothing) closes unconfirmed.
#
# 0033's body (digest 041170306e71d9a01cc031b6ac66d0361d2054408e7f83ef19a3fd2a58b6f0e2) required nothing for
# an account whose subscription Stripe had ended, or that had only a customer: closing it directly through
# either V1 deletion authority skipped the customer-wide reading. 0039 closes that path in the database.
GUARD_BODY = """
DECLARE
 v_billing kalillac.account_billing%ROWTYPE;
BEGIN
 IF NEW.event_type IS DISTINCT FROM 'account_deletion_request' THEN
  RETURN NEW;
 END IF;
 SELECT b.* INTO v_billing FROM kalillac.account_billing b WHERE b.user_id = NEW.user_id;
 IF NOT FOUND THEN
  RETURN NEW;
 END IF;
 IF v_billing.stripe_customer_id IS NULL AND v_billing.stripe_subscription_id IS NULL
    AND v_billing.stripe_checkout_session_id IS NULL AND v_billing.checkout_attempt_id IS NULL
    AND v_billing.checkout_customer_id IS NULL THEN
  RETURN NEW;
 END IF;
 IF v_billing.stripe_checkout_session_id IS NOT NULL OR v_billing.checkout_attempt_id IS NOT NULL
    OR v_billing.stripe_customer_id IS NULL THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
 END IF;
 IF v_billing.stripe_subscription_id IS NOT NULL
    AND NOT COALESCE(v_billing.subscription_status IN ('canceled', 'incomplete_expired'), false)
    AND NOT COALESCE(v_billing.subscription_status IN ('active', 'trialing') AND v_billing.cancel_at_period_end, false) THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
 END IF;
 IF v_billing.closure_operation_id IS NULL OR v_billing.closure_backend_pid IS NULL
    OR v_billing.closure_proof_id IS NULL
    OR v_billing.closure_operation_id IS DISTINCT FROM NEW.operation_id
    OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_locks l
                   WHERE l.locktype = 'advisory' AND l.pid = v_billing.closure_backend_pid
                    AND l.database = (SELECT d.oid FROM pg_catalog.pg_database d
                                      WHERE d.datname = pg_catalog.current_database())
                    AND l.classid = 1263295538 AND l.objsubid = 2
                    AND l.objid::bigint = (pg_catalog.hashtext(NEW.user_id::text)::bigint & 4294967295)
                    AND l.mode = 'ExclusiveLock' AND l.granted)
    OR NOT EXISTS (
         SELECT 1 FROM pg_catalog.pg_locks l
         CROSS JOIN LATERAL (SELECT pg_catalog.hashtextextended(v_billing.closure_proof_id::text, 1263295538) AS key) k
         WHERE l.locktype = 'advisory' AND l.pid = v_billing.closure_backend_pid
           AND l.database = (SELECT d.oid FROM pg_catalog.pg_database d
                             WHERE d.datname = pg_catalog.current_database())
           AND l.objsubid = 1
           AND l.classid::bigint = ((k.key >> 32) & 4294967295)
           AND l.objid::bigint = (k.key & 4294967295)
           AND l.mode = 'ExclusiveLock' AND l.granted) THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB02', MESSAGE = 'BILLING_CONFIRMATION_REQUIRED';
 END IF;
 RETURN NEW;
END
"""
# Installed by migration 0039 (0033 installed the previous body; 0030 the one before it, digest
# 724e13751ead7bc0e44f9a020d2517b0c8565c7ea5a33b7f476716170922b998).
GUARD_SOURCE_SHA256 = "d2b4373b55f58d5f371eab49386b50aa0cadd690f8bb5db4520df5895b0c651d"
GUARD_CONFIG = ["search_path=pg_catalog, pg_temp"]


def body_sha256(body: str = GUARD_BODY) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def guard_verified(session) -> bool:
    """True only when exactly the reviewed guard is installed (function, owner, ACL, configuration, body
    digest, and its single enabled trigger with the reviewed rendering); False on any other database. The
    catalog comparison lives with the V1 classifier (kalillac_accounts.v1_schema.billing_guard_verified),
    the one runtime module that may name the V1 security tables the trigger fires on."""
    from kalillac_accounts.v1_schema import billing_guard_verified
    return billing_guard_verified(session)


# --- the same policy, read from Python (operator tools, reports and tests) --------------------------------

def subscription_resolved(status: str | None, cancel_at_period_end: bool | None) -> bool:
    """A linked subscription no longer blocks closure: explicitly terminal, or active/trialing and set to
    end at its period end."""
    return status in TERMINAL_STATUSES or (status in ENDING_STATUSES and cancel_at_period_end is True)


def confirmation_required(billing) -> bool:
    """Whether the guard requires the operation-bound Stripe confirmation (KLB02) for this row: any provider
    footprint (billing_evidence). Mirrors the trigger body."""
    return billing_evidence(billing)


def closure_blockers(billing, now: datetime | None = None) -> tuple[str, ...]:
    """Why closure is refused for this account_billing row (empty when it is not): the stable codes
    'customer_unknown' (a footprint without a Stripe customer, other than a pending Checkout, which is
    reported as such), 'subscription_unresolved' and 'checkout_pending'. Refuses exactly where the trigger
    raises KLB01."""
    if billing is None:
        return ()
    found = []
    pending = billing.stripe_checkout_session_id is not None or billing.checkout_attempt_id is not None
    if billing_evidence(billing) and not billing.stripe_customer_id and not pending:
        found.append("customer_unknown")
    if billing.stripe_subscription_id is not None and not subscription_resolved(
            billing.subscription_status, billing.cancel_at_period_end):
        found.append("subscription_unresolved")
    if billing.stripe_checkout_session_id is not None or billing.checkout_attempt_id is not None:
        found.append("checkout_pending")
    return tuple(found)


def billing_evidence(billing) -> bool:
    """Whether Stripe may know this account: an account_billing row naming a Stripe customer, a
    subscription, a Checkout Session or a Checkout attempt (with its customer). Such an account is closed
    only after refresh_before_closure's complete customer-wide reconciliation, never on the guard alone."""
    return billing is not None and any((
        billing.stripe_customer_id, billing.stripe_subscription_id, billing.stripe_checkout_session_id,
        billing.checkout_attempt_id, billing.checkout_customer_id,
    ))


# Refresh codes that mean an obligation the customer resolves (409); the customer-wide ones are
# service.CLOSURE_RESOLUTION_CODES.
RESOLUTION_REFRESH_CODES = frozenset({
    "billing_resolution_required", "checkout_attempt_unresolved", "checkout_attempt_pending",
    "checkout_attempt_escalated",
})


def closure_refusal(code: str) -> str:
    """The closure outcome of a refresh code whose closure was not attempted (result None), the same for
    the customer route, the owner API and the support tool: billing_resolution_required (an obligation:
    nothing changed, resolve billing and retry), outcome_unknown (sent, commit not confirmed), otherwise
    billing_unavailable (nothing known to be settled, nothing closed)."""
    from .service import CLOSURE_RESOLUTION_CODES
    if code in RESOLUTION_REFRESH_CODES or code in CLOSURE_RESOLUTION_CODES:
        return "billing_resolution_required"
    if code == "outcome_unknown":
        return "outcome_unknown"
    return "billing_unavailable"


def close_without_provider(user_id: uuid.UUID, close: Callable, *, session_factory) -> tuple[str, object]:
    """The closure path of a process without billing configured (no Stripe adapter): the owner API, the
    support tool or the customer route with billing off. Billing may still be live elsewhere (the
    application, another process) or have been live before, so the stored state is read under the
    account's billing gate, held until close() returns, exactly as refresh_before_closure holds it:
    - an account with any billing evidence (billing_evidence) is refused, billing_unavailable, and nothing
      is closed: its closure needs the customer-wide reconciliation only a configured Stripe adapter makes;
    - an account Stripe cannot know (no billing row, or one naming nothing) is closed:
      ("no_billing_evidence", close()). No Checkout can begin meanwhile: Kalillac creates a Checkout
      attempt only under the gate this transaction holds, and the database guard still applies.
    A failure before close() is "failed" (nothing closed); after it, "outcome_unknown"."""
    from kalillac_db.repositories.billing import get_billing, lock_billing_operations
    from .service import apply_billing_limits
    sent = False
    try:
        with session_factory() as gate, gate.begin():
            apply_billing_limits(gate)
            lock_billing_operations(gate, user_id)
            if billing_evidence(get_billing(gate, user_id)):
                print("WARN: BILLING_CLOSURE_WITHOUT_PROVIDER billing_unavailable")
                return "billing_unavailable", None
            sent = True
            return "no_billing_evidence", close()
    except Exception:
        code = "outcome_unknown" if sent else "failed"
    print(f"WARN: BILLING_CLOSURE_WITHOUT_PROVIDER {code}")
    return code, None


# --- refreshing billing before a closure attempt ---------------------------------------------------------

def refresh_before_closure(user_id: uuid.UUID, operation_id: uuid.UUID, close: Callable, *,
                           gateway, session_factory, allowed_price_ids, reconcile=None) -> tuple[str, object]:
    """Hold the account's provider gate until the separate V1 authority finishes.

    Only a successful refresh can create the operation-specific confirmation.
    The database independently checks that the confirming backend still owns
    the gate. Neither a failed refresh nor an abandoned confirmation can close
    an account whose subscription can still charge.

    An account with a Stripe customer (A3) is closed only after the refresh's complete customer-wide
    reconciliation (service._customer_closure_blocker) found nothing the customer can still be charged for and
    wrote this operation's confirmation; never on the linked subscription alone. An obligation refuses with
    its own code (service.CLOSURE_RESOLUTION_CODES), incomplete evidence with its own code
    (service.CLOSURE_EVIDENCE_CODES); the result is then None and nothing was closed.

    When Stripe cannot be reached (or the refresh's deadline runs out), the
    closure is still attempted, unconfirmed, while the gate is held, but only
    for an account Stripe cannot know (no provider footprint: billing_evidence
    false). The code is then
    provider_unavailable, with close()'s result beside it; for every other
    account the result is None.

    A4: the whole closure runs under one deadline (CLOSURE_DEADLINE_SECONDS): the gate transaction and the
    refresh get statement and lock limits from its remaining time, every provider call starts only while it
    fits, and close() itself is started only while CLOSURE_ADMISSION_SECONDS remain (else deadline_exceeded,
    nothing closed).
    """
    from sqlalchemy import select, text
    from kalillac_db.models import AccountBilling
    from kalillac_db.repositories.billing import BILLING_GATE, get_billing, lock_billing_operations
    from .deadlines import CLOSURE_ADMISSION_SECONDS, CLOSURE_DEADLINE_SECONDS, bounded, checkpoint, deadline_scope
    from .gateway import BillingProviderError
    from .service import (CLOSURE_RESOLUTION_CODES, ClosureEvidenceIncomplete, ReconciliationBusy,
                          ReconciliationConflict, ReconciliationRefused, SubscriptionStateInvalid,
                          _apply_operator_limits, _reconcile_account, two_connection_slot)
    gateway = bounded(gateway, CLOSURE_DEADLINE_SECONDS)
    sent = False

    def admitted() -> bool:
        deadline = getattr(gateway, "deadline", None)
        if deadline is not None and deadline.remaining() < CLOSURE_ADMISSION_SECONDS:
            print("WARN: BILLING_CLOSURE_NOT_ADMITTED")
            return False
        checkpoint()
        return True

    try:
        # two_connection_slot: the gate's connection is held while the reconciliation takes its own.
        with deadline_scope(gateway), two_connection_slot(session_factory), session_factory() as gate, \
                gate.begin():
            _apply_operator_limits(gate)
            pid = lock_billing_operations(gate, user_id)
            checkpoint()
            proof_id = uuid.uuid4()
            if pid is not None:
                # A pool can reuse a backend PID for another operation on
                # this account. The old proof must still expire with its lock.
                gate.execute(text("SELECT pg_catalog.pg_advisory_xact_lock("
                                  "pg_catalog.hashtextextended(:proof, :namespace))"),
                             {"proof": str(proof_id), "namespace": BILLING_GATE})
            try:
                outcome = (reconcile or _reconcile_account)(
                    user_id, gateway=gateway, session_factory=session_factory,
                    allowed_price_ids=allowed_price_ids, closure_confirmation=(operation_id, pid, proof_id),
                )
            except ClosureEvidenceIncomplete as incomplete:
                # Nothing was confirmed (the refresh rolled back) and nothing is known to be settled.
                print(f"WARN: BILLING_PRE_CLOSURE_REFRESH {incomplete.code}")
                return incomplete.code, None
            except BillingProviderError:
                # Nothing was confirmed (the refresh rolled back). Every writer of account_billing takes
                # the gate this transaction holds, so the stored state read here stays current until
                # close() commits. Only an account Stripe knows nothing about (no customer, no
                # subscription, nothing pending) is closed; any other is refused (billing_unavailable),
                # and the guard re-checks the subscription rule itself.
                print("WARN: BILLING_PRE_CLOSURE_REFRESH provider_unavailable")
                billing = get_billing(gate, user_id)
                if billing_evidence(billing):
                    return "provider_unavailable", None
                if not admitted():
                    return "deadline_exceeded", None
                sent = True
                return "provider_unavailable", close()
            if outcome.result in ("checkout_attempt_unresolved", "checkout_attempt_pending",
                                  "checkout_attempt_escalated", "billing_resolution_required") \
                    or outcome.result in CLOSURE_RESOLUTION_CODES:
                return outcome.result, None
            # The refresh committed. An account with a Stripe customer closes only on this operation's own
            # confirmation, which only a complete customer-wide reconciliation writes (A3).
            billing = gate.execute(select(AccountBilling).where(AccountBilling.user_id == user_id)
                                   .execution_options(populate_existing=True)).scalar_one_or_none()
            if billing_evidence(billing) and billing.closure_operation_id != operation_id:
                print("WARN: BILLING_PRE_CLOSURE_REFRESH customer_closure_unconfirmed")
                return "customer_closure_unconfirmed", None
            if not admitted():
                return "deadline_exceeded", None
            sent = True
            return outcome.result, close()
    except BillingProviderError:
        code = "provider_unavailable"
    except ReconciliationBusy:
        code = "busy"
    except (ReconciliationConflict, ReconciliationRefused, SubscriptionStateInvalid):
        code = "refused"
    except Exception:
        code = "outcome_unknown" if sent else "failed"
    print(f"WARN: BILLING_PRE_CLOSURE_REFRESH {code}")
    return code, None

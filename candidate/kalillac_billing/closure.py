"""Billing must be resolved before an account can close (migration 0030).

The defect this closes: a deletion request revokes every session, so a customer whose paid subscription
was still live lost the Customer Portal while Stripe kept renewing. Closure is therefore refused, in the
database, while the account's billing is unresolved.

Policy (one definition, enforced by the trigger body below and mirrored by closure_blockers()):

* a linked subscription blocks unless Stripe has reported it explicitly terminal (canceled,
  incomplete_expired), or it is active/trialing with cancel_at_period_end set: no further charge, and
  paid access simply continues until the period ends;
* so past_due, unpaid, incomplete, paused, and a NULL or unknown status with a subscription id all block;
* a pending Checkout blocks, since it could still create a subscription: any stored session, whatever its
  recorded expiry (it may have been completed before it expired, with the completion webhook delayed), until
  reconciliation clears it (Stripe reports it expired, or its subscription is linked); or an attempt that
  never stored a session and is younger than CHECKOUT_ATTEMPT_MAX_AGE (no session created for it can still
  be completed after that). The pre-closure refresh runs that reconciliation, so a dead session never
  blocks for good.

Mechanism: a BEFORE INSERT trigger on V1's security event table (v1_schema.BILLING_GUARD_TABLE) refuses the
'account_deletion_request' event with BLOCKED_SQLSTATE. Both closure paths, the customer's
v1_request_own_deletion and the operator's v1_request_deletion, set users.deletion_requested_at and
insert that event in one transaction after locking the account's users row FOR UPDATE, so the refusal
rolls the whole request back (sessions stay live). The trigger is on the event table rather than on users
because registration startup pins the exact trigger inventory of kalillac.users.

The function is SECURITY DEFINER, owned by the schema owner (the owner of account_billing), with a fixed
search_path and no EXECUTE grant: it runs with the owner's rights whatever the calling authority's owner
(E) can read, and nobody can call it directly. guard_verified() compares all of that, and the body's
SHA-256, from the catalog.

Serialization: every billing write (Checkout, webhooks, reconciliation, cancellation) first takes the
same users-row lock (kalillac_db.repositories.billing.lock_account), so a racing Checkout completion and
a closure serialize; the trigger's query runs after the closure holds that lock and sees every billing
transaction that committed before it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
# Stripe Checkout Sessions live at most 24 hours, and a create is retried at most 23 hours after its
# attempt was persisted (service.CHECKOUT_RETRY_WINDOW); 48 hours covers both with a margin.
CHECKOUT_ATTEMPT_MAX_AGE = timedelta(hours=48)

# The reviewed trigger body, installed by migration 0030. Its SHA-256 is pinned below and compared with
# the catalog's prosrc; tests check the migration installs exactly this text.
GUARD_BODY = """
DECLARE
 v_subscription text;
 v_status text;
 v_cancel boolean;
 v_attempt uuid;
 v_attempt_at timestamptz;
 v_session text;
BEGIN
 IF NEW.event_type IS DISTINCT FROM 'account_deletion_request' THEN
  RETURN NEW;
 END IF;
 SELECT b.stripe_subscription_id, b.subscription_status, b.cancel_at_period_end, b.checkout_attempt_id,
        b.checkout_attempt_created_at, b.stripe_checkout_session_id
  INTO v_subscription, v_status, v_cancel, v_attempt, v_attempt_at, v_session
  FROM kalillac.account_billing b WHERE b.user_id = NEW.user_id;
 IF NOT FOUND THEN
  RETURN NEW;
 END IF;
 IF v_subscription IS NOT NULL
    AND COALESCE(v_status NOT IN ('canceled', 'incomplete_expired'), true)
    AND NOT COALESCE(v_status IN ('active', 'trialing') AND v_cancel, false) THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
 END IF;
 IF v_session IS NOT NULL
    OR (v_attempt IS NOT NULL
        AND (v_attempt_at IS NULL OR v_attempt_at > pg_catalog.clock_timestamp() - interval '48 hours')) THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
 END IF;
 RETURN NEW;
END
"""
GUARD_SOURCE_SHA256 = "1bf8361a1611265f62dff4f3219cfbc84eddf51c86602dde0465b795f604c977"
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

def _aware(value: datetime | None) -> datetime | None:
    # SQLite returns naive datetimes; PostgreSQL returns aware ones.
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def subscription_resolved(status: str | None, cancel_at_period_end: bool | None) -> bool:
    """A linked subscription no longer blocks closure: explicitly terminal, or active/trialing and set to
    end at its period end."""
    return status in TERMINAL_STATUSES or (status in ENDING_STATUSES and cancel_at_period_end is True)


def closure_blockers(billing, now: datetime | None = None) -> tuple[str, ...]:
    """Why closure is refused for this account_billing row (empty when it is not): the stable codes
    'subscription_unresolved' and 'checkout_pending'. Mirrors the trigger body exactly."""
    if billing is None:
        return ()
    now = now or datetime.now(timezone.utc)
    found = []
    if billing.stripe_subscription_id is not None and not subscription_resolved(
            billing.subscription_status, billing.cancel_at_period_end):
        found.append("subscription_unresolved")
    attempted = _aware(billing.checkout_attempt_created_at)
    if billing.stripe_checkout_session_id is not None or (
            billing.checkout_attempt_id is not None
            and (attempted is None or attempted > now - CHECKOUT_ATTEMPT_MAX_AGE)):
        found.append("checkout_pending")
    return tuple(found)


# --- refreshing billing before a closure attempt ---------------------------------------------------------

PreClosureRefresh = Callable[[uuid.UUID], str]
_refresh: PreClosureRefresh | None = None


def set_pre_closure_refresh(refresh: PreClosureRefresh | None) -> None:
    """Registered by build_billing_router when billing is enabled (None clears it, e.g. in tests). The
    customer's deletion route calls it after the password proof and before the authority."""
    global _refresh
    _refresh = refresh


def pre_closure_refresh() -> PreClosureRefresh | None:
    return _refresh


def refresh_before_closure(user_id: uuid.UUID, *, gateway, session_factory, allowed_price_ids) -> str:
    """Re-read the account's own subscription or pending Checkout from Stripe (service.reconcile_account:
    the account lock, fixed lock and statement limits) so stale local state cannot let a live subscription
    through. Never raises: a failure leaves the stored state, and the guard then judges that state, so a
    stale nonterminal subscription still blocks. Returns a stable code for logs and tests."""
    from .gateway import BillingProviderError
    from .service import (ReconciliationBusy, ReconciliationConflict, ReconciliationRefused,
                          SubscriptionStateInvalid, reconcile_account)
    try:
        return reconcile_account(user_id, gateway=gateway, session_factory=session_factory,
                                 allowed_price_ids=allowed_price_ids).result
    except BillingProviderError:
        code = "provider_unavailable"
    except ReconciliationBusy:
        code = "busy"
    except (ReconciliationConflict, ReconciliationRefused, SubscriptionStateInvalid):
        code = "refused"
    except Exception:
        code = "failed"
    print(f"WARN: BILLING_PRE_CLOSURE_REFRESH {code}")
    return code

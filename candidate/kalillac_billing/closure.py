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
 IF v_billing.stripe_checkout_session_id IS NOT NULL OR v_billing.checkout_attempt_id IS NOT NULL THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
 END IF;
 IF v_billing.stripe_subscription_id IS NOT NULL THEN
  IF NOT COALESCE(v_billing.subscription_status IN ('canceled', 'incomplete_expired')
          OR (v_billing.subscription_status IN ('active', 'trialing') AND v_billing.cancel_at_period_end), false) THEN
   RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
  END IF;
  IF v_billing.closure_operation_id IS DISTINCT FROM NEW.operation_id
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
 END IF;
 RETURN NEW;
END
"""
GUARD_SOURCE_SHA256 = "724e13751ead7bc0e44f9a020d2517b0c8565c7ea5a33b7f476716170922b998"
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


def closure_blockers(billing, now: datetime | None = None) -> tuple[str, ...]:
    """Why closure is refused for this account_billing row (empty when it is not): the stable codes
    'subscription_unresolved' and 'checkout_pending'. Mirrors the trigger body exactly."""
    if billing is None:
        return ()
    found = []
    if billing.stripe_subscription_id is not None and not subscription_resolved(
            billing.subscription_status, billing.cancel_at_period_end):
        found.append("subscription_unresolved")
    if billing.stripe_checkout_session_id is not None or billing.checkout_attempt_id is not None:
        found.append("checkout_pending")
    return tuple(found)


# --- refreshing billing before a closure attempt ---------------------------------------------------------

ClosureRunner = Callable[[uuid.UUID, uuid.UUID, Callable], tuple[str, object]]
_refresh: ClosureRunner | None = None


def set_pre_closure_refresh(refresh: ClosureRunner | None) -> None:
    global _refresh
    _refresh = refresh


def pre_closure_refresh() -> ClosureRunner | None:
    return _refresh


def refresh_before_closure(user_id: uuid.UUID, operation_id: uuid.UUID, close: Callable, *,
                           gateway, session_factory, allowed_price_ids, reconcile=None) -> tuple[str, object]:
    """Hold the account's provider gate until the separate V1 authority finishes.

    Only a successful refresh can create the operation-specific confirmation.
    The database independently checks that the confirming backend still owns
    the gate. Neither a failed refresh nor an abandoned confirmation can close
    a billed account.
    """
    from sqlalchemy import text
    from kalillac_db.repositories.billing import BILLING_GATE, lock_billing_operations
    from .gateway import BillingProviderError
    from .service import (ReconciliationBusy, ReconciliationConflict, ReconciliationRefused,
                          SubscriptionStateInvalid, _apply_operator_limits, _reconcile_account)
    sent = False
    try:
        with session_factory() as gate, gate.begin():
            _apply_operator_limits(gate)
            pid = lock_billing_operations(gate, user_id)
            proof_id = uuid.uuid4()
            if pid is not None:
                # A pool can reuse a backend PID for another operation on
                # this account. The old proof must still expire with its lock.
                gate.execute(text("SELECT pg_catalog.pg_advisory_xact_lock("
                                  "pg_catalog.hashtextextended(:proof, :namespace))"),
                             {"proof": str(proof_id), "namespace": BILLING_GATE})
            outcome = (reconcile or _reconcile_account)(
                user_id, gateway=gateway, session_factory=session_factory,
                allowed_price_ids=allowed_price_ids, closure_confirmation=(operation_id, pid, proof_id),
            )
            if outcome.result in ("checkout_attempt_unresolved", "billing_resolution_required"):
                return outcome.result, None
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

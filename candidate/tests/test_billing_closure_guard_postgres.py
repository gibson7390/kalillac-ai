"""Migration 0039, the complete closure guard, on real disposable PostgreSQL 16.

0039 replaces only the closure guard's body after requiring exactly 0033's installed guard. Through BOTH V1 deletion
authorities (the customer's v1_request_own_deletion as S, the operator's v1_request_deletion as P), an account with
any provider footprint closes only on this operation's own confirmation: written for this operation id by a backend
that still holds the account's billing gate and the operation's proof lock. Missing, stale and mismatched proof are
refused (KLB02); a footprint without a Stripe customer, a pending Checkout and a subscription that can still charge
are refused even with valid proof (KLB01); an account with no footprint closes as before. The application's
fallback without Stripe no longer closes an account Stripe may know. The downgrade restores 0033's body.
Synthetic data only; no network.
"""
from __future__ import annotations

from contextlib import contextmanager
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from kalillac_billing import closure
from test_billing_closure_postgres import (  # noqa: F401  (world is a fixture)
    HEAD, ALLOWED, Unreachable, guard_ok, installed_guard_digest, operate, own, requested_at, set_billing,
    signed_in, world,
)
from test_billing_closure_terminal_postgres import _shape, _terminal_digest
from test_v1_revocation_postgres import admin_sql
from test_v1_schema_postgres import migrate, version

FENCE = "0034_commercial_checkout_fence"
AUTHORITIES = ("customer", "operator")


def close(w, authority, operation, user, k, stored):
    """The account's deletion request through one V1 authority; its first column ('requested' when closed)."""
    if authority == "customer":
        return own(w, operation, k, stored)[0]
    return operate(w, operation, user)[0]


def refused(call) -> str:
    with pytest.raises(DBAPIError) as raised:
        call()
    return raised.value.orig.sqlstate


@contextmanager
def proof(w, user, operation):
    """A confirmation exactly as refresh_before_closure writes it: this backend holds the account's billing gate and
    the proof lock for as long as the block runs, and the row names the operation, the backend and the proof."""
    from kalillac_db.repositories.billing import BILLING_GATE, lock_billing_operations
    proof_id = uuid.uuid4()
    with w.runtime_factory() as gate, gate.begin():
        pid = lock_billing_operations(gate, user)
        assert pid is not None
        gate.execute(text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:proof, :namespace))"),
                     {"proof": str(proof_id), "namespace": BILLING_GATE})
        admin_sql(w, "UPDATE kalillac.account_billing SET closure_operation_id = :o, closure_backend_pid = :p,"
                     " closure_proof_id = :f WHERE user_id = :u", o=operation, p=pid, f=proof_id, u=user)
        yield pid


FOOTPRINTS = {
    "customer_only": dict(),
    "ended_subscription": dict(stripe_subscription_id="sub", subscription_status="canceled"),
    "expired_subscription": dict(stripe_subscription_id="sub", subscription_status="incomplete_expired"),
    "ending_subscription": dict(stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=True),
}


# --- the migration --------------------------------------------------------------------------------------------

def test_0039_replaces_only_the_body_and_its_downgrade_restores_0033s(world):
    w = world
    assert version(w) == HEAD and installed_guard_digest(w) == closure.GUARD_SOURCE_SHA256
    assert guard_ok(w.owner_factory) and guard_ok(w.runtime_factory)
    shape = _shape(w)
    migrate(w, FENCE, down=True)
    assert version(w) == FENCE and installed_guard_digest(w) == _terminal_digest() and _shape(w) == shape
    assert not guard_ok(w.owner_factory)                 # The V1 classifier pins 0039's body: 0033's is refused.
    migrate(w, HEAD)
    assert installed_guard_digest(w) == closure.GUARD_SOURCE_SHA256 and _shape(w) == shape
    assert guard_ok(w.owner_factory) and guard_ok(w.runtime_factory)


@pytest.mark.parametrize("tamper", [
    "CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS trigger LANGUAGE plpgsql"
    " SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$BEGIN RETURN NEW; END$$",
    "GRANT EXECUTE ON FUNCTION kalillac.commercial_billing_closure_guard() TO PUBLIC",
    "ALTER TABLE kalillac.account_security_events DISABLE TRIGGER trg_account_closure_billing_guard",
])
def test_the_upgrade_requires_exactly_0033s_installed_guard(world, tamper):
    w = world
    migrate(w, FENCE, down=True)
    admin_sql(w, tamper)
    with pytest.raises(DBAPIError, match="COMMERCIAL_CLOSURE_TERMINAL_POSTCONDITION_INVALID"):
        migrate(w, HEAD)
    assert version(w) == FENCE


# --- no footprint: unchanged ------------------------------------------------------------------------------------

@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("row", ["none", "empty"])
def test_an_account_stripe_cannot_know_closes_without_a_confirmation(world, authority, row):
    w = world
    user, stored, k = signed_in(w)
    if row == "empty":
        set_billing(w, user, stripe_customer_id=None)
    assert close(w, authority, uuid.uuid4(), user, k, stored) == "requested"
    assert requested_at(w, user) is not None


# --- a footprint: this operation's live proof, and nothing else ---------------------------------------------------

@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("footprint", sorted(FOOTPRINTS))
def test_a_footprint_without_proof_is_refused(world, authority, footprint):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user, **FOOTPRINTS[footprint])
    assert refused(lambda: close(w, authority, uuid.uuid4(), user, k, stored)) == closure.CONFIRMATION_SQLSTATE
    assert requested_at(w, user) is None


@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("footprint", sorted(FOOTPRINTS))
def test_a_footprint_with_this_operations_live_proof_closes(world, authority, footprint):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user, **FOOTPRINTS[footprint])
    operation = uuid.uuid4()
    with proof(w, user, operation):
        assert close(w, authority, operation, user, k, stored) == "requested"
    assert requested_at(w, user) is not None


@pytest.mark.parametrize("authority", AUTHORITIES)
def test_a_stale_proof_is_refused(world, authority):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user, **FOOTPRINTS["ended_subscription"])
    operation = uuid.uuid4()
    with proof(w, user, operation):
        pass                                             # The confirming backend has released both locks.
    assert refused(lambda: close(w, authority, operation, user, k, stored)) == closure.CONFIRMATION_SQLSTATE
    assert requested_at(w, user) is None


@pytest.mark.parametrize("authority", AUTHORITIES)
def test_a_proof_for_another_operation_is_refused(world, authority):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user)
    with proof(w, user, uuid.uuid4()):                   # Live locks, but another operation's confirmation.
        assert refused(lambda: close(w, authority, uuid.uuid4(), user, k, stored)) == closure.CONFIRMATION_SQLSTATE
    assert requested_at(w, user) is None


@pytest.mark.parametrize("authority", AUTHORITIES)
def test_a_proof_whose_proof_lock_is_not_held_is_refused(world, authority):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user)
    operation = uuid.uuid4()
    with proof(w, user, operation):
        admin_sql(w, "UPDATE kalillac.account_billing SET closure_proof_id = :f WHERE user_id = :u",
                  f=uuid.uuid4(), u=user)                # The gate is held; no lock for this proof id.
        assert refused(lambda: close(w, authority, operation, user, k, stored)) == closure.CONFIRMATION_SQLSTATE
    assert requested_at(w, user) is None


# --- refused even with a live proof ---------------------------------------------------------------------------------

@pytest.mark.parametrize("authority", AUTHORITIES)
@pytest.mark.parametrize("values", [
    dict(stripe_customer_id=None, stripe_subscription_id="sub", subscription_status="canceled"),
    dict(stripe_customer_id=None, checkout_customer_id="cus_snapshot"),
    dict(checkout_attempt_id="attempt"),
    dict(stripe_checkout_session_id="cs"),
    dict(stripe_subscription_id="sub", subscription_status="active"),
    dict(stripe_subscription_id="sub", subscription_status="past_due", cancel_at_period_end=True),
], ids=["no_customer_ended", "no_customer_snapshot", "attempt", "session", "live", "past_due"])
def test_missing_identity_and_unresolved_obligations_refuse_even_with_proof(world, authority, values):
    w = world
    user, stored, k = signed_in(w)
    resolved = dict(values)
    if resolved.get("checkout_attempt_id") == "attempt":
        resolved["checkout_attempt_id"] = uuid.uuid4()
    if resolved.get("stripe_checkout_session_id") == "cs":
        resolved["stripe_checkout_session_id"] = f"cs_{user.hex[:12]}"
    set_billing(w, user, **resolved)
    operation = uuid.uuid4()
    with proof(w, user, operation):
        assert refused(lambda: close(w, authority, operation, user, k, stored)) == closure.BLOCKED_SQLSTATE
    assert requested_at(w, user) is None


# --- the application fallback without Stripe --------------------------------------------------------------------

@pytest.mark.parametrize("footprint", sorted(FOOTPRINTS))
def test_stripe_unreachable_never_closes_an_account_stripe_may_know(world, footprint):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user, **FOOTPRINTS[footprint])
    calls = []
    operation = uuid.uuid4()
    code, result = closure.refresh_before_closure(
        user, operation, lambda: calls.append(1) or operate(w, operation, user), gateway=Unreachable(),
        session_factory=w.runtime_factory, allowed_price_ids=ALLOWED)
    # Refused, and never closed or even attempted: close() not called, no result, no request recorded. Since A3
    # (eb1cb09) a customer with no subscription first reaches the customer-wide listing, which refuses with its
    # own evidence code; a subscription's refresh fails first, as provider_unavailable.
    refusal = "customer_listing_unavailable" if footprint == "customer_only" else "provider_unavailable"
    assert (code, result, calls) == (refusal, None, [])
    assert requested_at(w, user) is None

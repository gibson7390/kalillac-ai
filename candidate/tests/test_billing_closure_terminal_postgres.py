"""Migration 0033, the terminal-subscription closure rule, on real disposable PostgreSQL 16 (0039 replaces its body
at the head; the 0033 rule itself is exercised at 0034, the last revision that carries it).

0033 replaces only the closure guard's body (CREATE OR REPLACE keeps its owner, ACL, configuration and single
trigger) after requiring exactly 0030's reviewed guard, and admits the checkout_attempt_resolve audit action.
A subscription Stripe already ended closes with no live Stripe confirmation, through both deletion paths;
everything else keeps 0030's refusals. The downgrade restores 0030's body and is refused while resolution
history exists. Synthetic data only; no network.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from kalillac_billing import closure
from test_billing_closure_postgres import (  # noqa: F401  (world is a fixture)
    HEAD, ALLOWED, Unreachable, blocked, closure_0030, guard_ok, installed_guard_digest, operate, own,
    requested_at, set_billing, signed_in, world,
)
from test_v1_revocation_postgres import admin_sql
from test_v1_schema_postgres import migrate, version

SUPPORT = "0032_commercial_support_admin"
FENCE = "0034_commercial_checkout_fence"           # The last revision that carries 0033's guard body.


def _shape(w):
    """Everything about the guard except its body: owner, definer, configuration, ACL, trigger rendering. tgenabled
    is a "char": cast to text, since PostgreSQL 16 finds `text || "char"` ambiguous (hosted run 47587973905)."""
    with w.admin_engine.connect() as c:
        return c.execute(text(
            "SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, p.proacl::text, p.provolatile,"
            "       p.proparallel, (SELECT array_agg(pg_get_triggerdef(t.oid, false) || ':' || t.tgenabled::text)"
            "                         FROM pg_trigger t WHERE t.tgfoid = p.oid)"
            "  FROM pg_proc p WHERE p.oid = to_regprocedure(:f)"), {"f": closure.GUARD_SIGNATURE}).one()


def _terminal_digest():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0033_commercial_closure_terminal.py"
    spec = importlib.util.spec_from_file_location("migration_0033_for_terminal_tests", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BODY_SHA256


def _resolution_row(w):
    admin_sql(w, "INSERT INTO kalillac.admin_audit_events (id, operation_id, attempt, phase, actor, action,"
                 " target_kind, target_id) VALUES (gen_random_uuid(), gen_random_uuid(), 1, 'intent', 'owner',"
                 " 'checkout_attempt_resolve', 'account', 'x')")


def test_0033_replaces_only_the_body_and_its_downgrade_restores_0030s(world):
    w = world
    assert version(w) == HEAD and guard_ok(w.owner_factory)
    assert installed_guard_digest(w) == closure.GUARD_SOURCE_SHA256
    shape = _shape(w)
    migrate(w, SUPPORT, down=True)
    assert version(w) == SUPPORT and installed_guard_digest(w) == closure_0030().BODY_SHA256
    assert _shape(w) == shape and not guard_ok(w.owner_factory)
    with pytest.raises(DBAPIError):
        _resolution_row(w)                                         # 0032's audit actions again.
    migrate(w, HEAD)
    assert installed_guard_digest(w) == closure.GUARD_SOURCE_SHA256 and _shape(w) == shape
    assert guard_ok(w.owner_factory) and guard_ok(w.runtime_factory)
    _resolution_row(w)


def test_the_downgrade_is_refused_while_resolution_history_exists(world):
    w = world
    _resolution_row(w)
    with pytest.raises(DBAPIError, match="COMMERCIAL_CLOSURE_TERMINAL_DOWNGRADE_REFUSED"):
        migrate(w, SUPPORT, down=True)
    assert version(w) == HEAD and guard_ok(w.owner_factory)
    admin_sql(w, "DELETE FROM kalillac.admin_audit_events WHERE action = 'checkout_attempt_resolve'")
    migrate(w, SUPPORT, down=True)
    assert version(w) == SUPPORT


@pytest.mark.parametrize("tamper", [
    "CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS trigger LANGUAGE plpgsql"
    " SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$BEGIN RETURN NEW; END$$",
    "GRANT EXECUTE ON FUNCTION kalillac.commercial_billing_closure_guard() TO PUBLIC",
    "ALTER TABLE kalillac.account_security_events DISABLE TRIGGER trg_account_closure_billing_guard",
])
def test_the_upgrade_requires_exactly_0030s_reviewed_guard(world, tamper):
    w = world
    migrate(w, SUPPORT, down=True)
    admin_sql(w, tamper)
    with pytest.raises(DBAPIError, match="COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID"):
        migrate(w, HEAD)
    assert version(w) == SUPPORT


@pytest.mark.parametrize("status", sorted(closure.TERMINAL_STATUSES))
def test_an_ended_subscription_closes_through_both_paths_without_stripe(world, status):
    # 0033's rule, on 0033's body (0034 keeps it). 0039 refuses exactly this without the operation's
    # confirmation: test_billing_closure_guard_postgres.
    w = world
    migrate(w, FENCE, down=True)
    assert installed_guard_digest(w) == _terminal_digest()
    user, stored, k = signed_in(w)
    set_billing(w, user, stripe_subscription_id="sub", subscription_status=status)
    assert own(w, uuid.uuid4(), k, stored) == ("requested", None, False)
    other, _other_stored, _ = signed_in(w)
    set_billing(w, other, stripe_subscription_id="sub", subscription_status=status)
    assert operate(w, uuid.uuid4(), other) == ("requested", False)


@pytest.mark.parametrize("values", [
    dict(stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=True),
    dict(stripe_subscription_id="sub", subscription_status="trialing", cancel_at_period_end=True),
])
def test_an_ending_subscription_still_needs_this_closures_confirmation(world, values):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user, **values)
    with pytest.raises(DBAPIError) as unconfirmed:
        operate(w, uuid.uuid4(), user)
    assert unconfirmed.value.orig.sqlstate == closure.CONFIRMATION_SQLSTATE
    operation = uuid.uuid4()
    calls = []
    code, result = closure.refresh_before_closure(
        user, operation, lambda: calls.append(1) or operate(w, operation, user), gateway=Unreachable(),
        session_factory=w.runtime_factory, allowed_price_ids=ALLOWED)
    assert (code, result, calls) == ("provider_unavailable", None, [])
    assert requested_at(w, user) is None


@pytest.mark.parametrize("values", [
    dict(stripe_subscription_id="sub", subscription_status="canceled", checkout_attempt_id="attempt"),
    dict(stripe_subscription_id="sub", subscription_status="incomplete_expired", stripe_checkout_session_id="cs"),
    dict(stripe_subscription_id="sub", subscription_status=None),
    dict(stripe_subscription_id="sub", subscription_status="Canceled"),
])
def test_a_pending_checkout_or_an_unproven_status_still_blocks(world, values):
    w = world
    user, stored, k = signed_in(w)
    resolved = dict(values)
    if resolved.get("checkout_attempt_id") == "attempt":
        resolved["checkout_attempt_id"] = uuid.uuid4()
    if resolved.get("stripe_checkout_session_id") == "cs":
        resolved["stripe_checkout_session_id"] = f"cs_{user.hex[:12]}"
    set_billing(w, user, **resolved)
    assert blocked(lambda: operate(w, uuid.uuid4(), user))
    code, result = closure.refresh_before_closure(
        user, uuid.uuid4(), lambda: operate(w, uuid.uuid4(), user), gateway=Unreachable(),
        session_factory=w.runtime_factory, allowed_price_ids=ALLOWED)
    assert (code, result) == ("provider_unavailable", None) and requested_at(w, user) is None

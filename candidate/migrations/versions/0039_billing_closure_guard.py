"""An account Stripe may know closes only after the complete customer-wide reconciliation.

Revision ID: 0039_billing_closure_guard
Revises: 0034_commercial_checkout_fence

0033's closure guard required the operation-bound confirmation (KLB02) only for a linked subscription that was
not explicitly terminal. An account whose subscription Stripe had ended, or that had only a Stripe customer,
could therefore be closed by calling either V1 deletion authority (v1_request_deletion,
v1_request_own_deletion) directly in SQL, without the customer-wide reconciliation the application performs
(invoices, payments, other subscriptions and open sessions of the customer). This revision replaces only the
guard function's body (kalillac_billing.closure.GUARD_BODY, frozen below):

* no provider footprint (no account_billing row, or one naming no Stripe customer, subscription, Checkout
  Session, Checkout attempt or customer snapshot): the closure proceeds, as before;
* any footprint: a pending Checkout (session or attempt), a footprint without a Stripe customer (the
  customer-wide reading is impossible) and a subscription that can still charge refuse (KLB01); otherwise the
  closure needs this operation's own confirmation (KLB02): closure_operation_id equal to the deletion
  request's operation id, written by a backend that still holds the account's billing gate and the proof lock
  of closure_proof_id. Missing, stale and mismatched proof are refused alike.

Both deletion authorities write the same account_deletion_request event, on which the guard's single trigger
fires, so both are covered by this one body. The function keeps its name, owner, ACL, configuration and
trigger (CREATE OR REPLACE): the upgrade first requires exactly 0033's installed function and trigger (0033's
own postcondition), and afterwards the same shape with this body. The downgrade restores 0033's body and
verifies it with 0033's postcondition. Nothing else changes: no table, column, row, grant or other routine.

Lineage. 0039 follows 0034 directly. The revisions 0035-0038 (MFA, S4 keys) are reserved on their own
branches and also descend from 0034; they are neither imported nor activated here. Before either reaches a
release with this revision, the Alembic lineage must be reconciled by a reviewed change that re-parents 0035
onto 0039 and makes its precondition require 0039's guard instead of 0033's. A merge revision of the two heads
cannot work: 0035 verifies 0033's exact guard body, which 0039 replaced. Never edit 0034 or 0039 for this.
test_account_migration pins a single head, so two heads fail before any release is built. See
docs/LAUNCH_INTEGRATION.md, §0b.
"""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

from alembic import op

revision = "0039_billing_closure_guard"
down_revision = "0034_commercial_checkout_fence"
branch_labels = depends_on = None

# Frozen here; kalillac_billing.closure pins its SHA-256 and tests compare the two.
BODY = """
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
BODY_SHA256 = hashlib.sha256(BODY.encode()).hexdigest()


def _terminal_0033():
    """0033's frozen definitions (body, function DDL, postcondition), loaded from its own file so the two
    revisions can never disagree about what 0033 installed."""
    path = Path(__file__).with_name("0033_commercial_closure_terminal.py")
    spec = importlib.util.spec_from_file_location("kalillac_migration_0033_closure_terminal", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def postcondition(previous=None):
    """0033's postcondition (owner, SECURITY DEFINER, configuration, ACL, single enabled trigger with the
    reviewed rendering) with this revision's body digest and its own failure message."""
    previous = previous or _terminal_0033()
    check = previous.postcondition()
    assert check.count(previous.BODY_SHA256) == 1
    return (check.replace(previous.BODY_SHA256, BODY_SHA256)
            .replace("COMMERCIAL_CLOSURE_TERMINAL_POSTCONDITION_INVALID",
                     "BILLING_CLOSURE_GUARD_POSTCONDITION_INVALID")
            .replace("$closure_terminal_postcondition$", "$billing_closure_guard_postcondition$"))


def upgrade_statements():
    previous = _terminal_0033()
    return [previous.postcondition(), previous._function(BODY), postcondition(previous)]


def downgrade_statements():
    previous = _terminal_0033()
    return [postcondition(previous), previous._function(previous.BODY), previous.postcondition()]


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        for statement in upgrade_statements():
            op.execute(statement)


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError("BILLING_CLOSURE_GUARD_OFFLINE_DOWNGRADE_UNSUPPORTED")
    if op.get_context().dialect.name == "postgresql":
        for statement in downgrade_statements():
            op.execute(statement)

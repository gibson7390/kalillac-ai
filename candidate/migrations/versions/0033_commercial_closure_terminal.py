"""Closing an account whose subscription Stripe already ended no longer needs Stripe.

Revision ID: 0033_commercial_closure_terminal
Revises: 0032_commercial_support_admin

0030's closure guard required a live, operation-bound Stripe confirmation (KLB02) for every linked
subscription, a terminal one included, so an account whose subscription had already ended could not close
while Stripe was unreachable. This revision replaces only the guard function's body: a subscription Stripe
reported canceled or incomplete_expired (states Stripe never leaves) needs no confirmation. Every other
rule is unchanged: a pending Checkout (session or attempt) and any subscription that can still charge
refuse (KLB01), and an ending subscription still needs the confirmation (KLB02). See
kalillac_billing.closure for the policy and docs/COMMERCIAL_BILLING.md for why this is an additive
revision rather than an edit of 0030.

It also admits the administration audit action checkout_attempt_resolve (the operator's evidence-based
resolution of a Checkout attempt whose session was never recorded).

The function keeps its name, owner, ACL, configuration and single trigger (CREATE OR REPLACE): the upgrade
first requires exactly 0030's reviewed function and trigger (0030's own postcondition), and afterwards
requires the same shape with this body. The downgrade restores 0030's body and verifies it with 0030's
postcondition; it is refused while any checkout_attempt_resolve audit row exists. Nothing else in 0030 is
touched; in particular 0030's entitlement cap is not revisited here (see docs/COMMERCIAL_BILLING.md).
"""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

from alembic import op
import sqlalchemy as sa

revision = "0033_commercial_closure_terminal"
down_revision = "0032_commercial_support_admin"
branch_labels = depends_on = None

SCHEMA = "kalillac"
SIGNATURE = "kalillac.commercial_billing_closure_guard()"
ACTIONS_BEFORE = ("support_status", "support_note", "billing_case_acknowledge", "billing_case_close",
                  "account_reconcile", "subscription_cancel", "account_closure_request", "spending_pause",
                  "spending_resume")
ACTIONS = ACTIONS_BEFORE + ("checkout_attempt_resolve",)
ACTION_CHECK = "ck_admin_audit_events_action"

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
 IF v_billing.stripe_checkout_session_id IS NOT NULL OR v_billing.checkout_attempt_id IS NOT NULL THEN
  RAISE EXCEPTION USING ERRCODE = 'KLB01', MESSAGE = 'BILLING_CLOSURE_BLOCKED';
 END IF;
 IF v_billing.stripe_subscription_id IS NOT NULL
    AND NOT COALESCE(v_billing.subscription_status IN ('canceled', 'incomplete_expired'), false) THEN
  IF NOT COALESCE(v_billing.subscription_status IN ('active', 'trialing') AND v_billing.cancel_at_period_end, false) THEN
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
BODY_SHA256 = hashlib.sha256(BODY.encode()).hexdigest()


def _closure_0030():
    """0030's frozen definitions (body, function DDL, postcondition), loaded from its own file so the two
    revisions can never disagree about what 0030 installed."""
    path = Path(__file__).with_name("0030_commercial_billing_closure.py")
    spec = importlib.util.spec_from_file_location("kalillac_migration_0030_closure", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _function(body):
    return ("CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS trigger"
            " LANGUAGE plpgsql VOLATILE SECURITY DEFINER PARALLEL UNSAFE SET search_path = pg_catalog, pg_temp"
            " AS $closure_guard$" + body + "$closure_guard$")


def postcondition(previous=None):
    """0030's postcondition (owner, SECURITY DEFINER, configuration, ACL, single enabled trigger with the
    reviewed rendering) with this revision's body digest and its own failure message."""
    previous = previous or _closure_0030()
    check = previous.POSTCONDITION
    assert check.count(previous.BODY_SHA256) == 1
    return (check.replace(previous.BODY_SHA256, BODY_SHA256)
            .replace("COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID",
                     "COMMERCIAL_CLOSURE_TERMINAL_POSTCONDITION_INVALID")
            .replace("$closure_guard_postcondition$", "$closure_terminal_postcondition$"))


NO_RESOLUTIONS = """DO $closure_terminal_history$
BEGIN
 IF EXISTS (SELECT 1 FROM kalillac.admin_audit_events WHERE action = 'checkout_attempt_resolve') THEN
  RAISE EXCEPTION USING MESSAGE = 'COMMERCIAL_CLOSURE_TERMINAL_DOWNGRADE_REFUSED';
 END IF;
END $closure_terminal_history$"""


def upgrade_statements():
    previous = _closure_0030()
    return [previous.POSTCONDITION, _function(BODY), postcondition(previous)]


def downgrade_statements():
    previous = _closure_0030()
    return [postcondition(previous), _function(previous.BODY), previous.POSTCONDITION]


def _among(values):
    return "action IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def _actions(values):
    if op.get_context().dialect.name != "sqlite":
        op.drop_constraint(op.f(ACTION_CHECK), "admin_audit_events", schema=SCHEMA, type_="check")
        op.create_check_constraint(op.f(ACTION_CHECK), "admin_audit_events", _among(values), schema=SCHEMA)
        return
    # SQLite (test databases): the table is recreated with its reflected constraints, the action check
    # replaced.
    with op.batch_alter_table("admin_audit_events", schema=SCHEMA, recreate="always") as batch:
        batch.drop_constraint(op.f(ACTION_CHECK), type_="check")
        batch.create_check_constraint(op.f(ACTION_CHECK), _among(values))


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        for statement in upgrade_statements():
            op.execute(statement)
    _actions(ACTIONS)


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError("COMMERCIAL_CLOSURE_TERMINAL_OFFLINE_DOWNGRADE_UNSUPPORTED")
    if op.get_context().dialect.name == "postgresql":
        op.execute(NO_RESOLUTIONS)
        for statement in downgrade_statements():
            op.execute(statement)
    elif op.get_bind().execute(sa.text(
            "SELECT 1 FROM kalillac.admin_audit_events WHERE action = 'checkout_attempt_resolve'")).first():
        raise RuntimeError("COMMERCIAL_CLOSURE_TERMINAL_DOWNGRADE_REFUSED")
    _actions(ACTIONS_BEFORE)

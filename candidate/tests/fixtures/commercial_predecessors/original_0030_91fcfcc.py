"""Billing must be resolved before an account can close.

Revision ID: 0030_commercial_billing_closure
Revises: 0029_account_preferences

A deletion request revokes every session; with a paid subscription still live the customer then lost the
Customer Portal while Stripe kept renewing. From this revision the database refuses the request while the
account's billing is unresolved (policy: kalillac_billing/closure.py):

* PostgreSQL only: one trigger function, kalillac.commercial_billing_closure_guard(), SECURITY DEFINER,
  owned by the schema owner (who owns account_billing), fixed search_path, EXECUTE revoked from PUBLIC
  and granted to nobody; and one BEFORE INSERT trigger on kalillac.account_security_events that refuses
  the 'account_deletion_request' event with SQLSTATE KLB01 while a linked subscription is not resolved or
  a Checkout is pending. Both deletion authorities (0023) insert that event in the same transaction that
  marks the account, after locking its users row, so the refusal rolls the whole request back. No grant,
  role, table, column or data changes; the 0023 functions are unchanged. The V1 classifier, the
  application's S and P boundaries and startup (with billing enabled) compare the function and trigger
  exactly (closure.guard_verified).
* Every dialect: billing_cases.kind gains 'closed_account', the case opened when a subscription is found
  still live on an account whose deletion was requested (Kalillac schedules its cancellation at period
  end; the owner decides any refund).

Downgrade removes both, and is refused while any 'closed_account' case exists (billing history is never
deleted to step down).
"""
from __future__ import annotations

import hashlib

from alembic import op

revision = "0030_commercial_billing_closure"
down_revision = "0029_account_preferences"
branch_labels = depends_on = None

SCHEMA = "kalillac"
SIGNATURE = "kalillac.commercial_billing_closure_guard()"
TRIGGER = "trg_account_closure_billing_guard"
KINDS_BEFORE = ("refund", "dispute")
KINDS = KINDS_BEFORE + ("closed_account",)

# Frozen here; kalillac_billing.closure pins its SHA-256 and tests compare the two.
BODY = """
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
BODY_SHA256 = hashlib.sha256(BODY.encode()).hexdigest()

FUNCTION = ("CREATE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS trigger LANGUAGE plpgsql"
            " VOLATILE SECURITY DEFINER PARALLEL UNSAFE SET search_path = pg_catalog, pg_temp"
            " AS $closure_guard$" + BODY + "$closure_guard$")
CREATE_TRIGGER = (f"CREATE TRIGGER {TRIGGER} BEFORE INSERT ON kalillac.account_security_events"
                  f" FOR EACH ROW EXECUTE FUNCTION {SIGNATURE}")
TRIGGER_DEFINITION = CREATE_TRIGGER

ABSENT = """DO $closure_guard_absent$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'kalillac' AND p.proname = 'commercial_billing_closure_guard')
    OR EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t WHERE t.tgname = '""" + TRIGGER + """') THEN
  RAISE EXCEPTION USING MESSAGE = '%(message)s';
 END IF;
END $closure_guard_absent$"""

# The deletion authorities the guard protects, and the tables it reads and fires on, must exist.
PREREQUISITE = """DO $closure_guard_prerequisite$
BEGIN
 IF pg_catalog.to_regprocedure('kalillac.v1_request_deletion(uuid,uuid)') IS NULL
    OR pg_catalog.to_regprocedure('kalillac.v1_request_own_deletion(uuid,uuid,text,text)') IS NULL
    OR pg_catalog.to_regclass('kalillac.account_billing') IS NULL
    OR pg_catalog.to_regclass('kalillac.account_security_events') IS NULL THEN
  RAISE EXCEPTION USING MESSAGE = 'COMMERCIAL_BILLING_CLOSURE_PREREQUISITE_INVALID';
 END IF;
END $closure_guard_prerequisite$"""

POSTCONDITION = """DO $closure_guard_postcondition$
DECLARE
 keeper oid := (SELECT c.relowner FROM pg_catalog.pg_class c WHERE c.oid = 'kalillac.account_billing'::pg_catalog.regclass);
 fn oid := pg_catalog.to_regprocedure('""" + SIGNATURE + """');
BEGIN
 IF fn IS NULL
  OR keeper IS DISTINCT FROM (SELECT c.relowner FROM pg_catalog.pg_class c WHERE c.oid = 'kalillac.users'::pg_catalog.regclass)
  OR keeper IS DISTINCT FROM (SELECT c.relowner FROM pg_catalog.pg_class c
                              WHERE c.oid = 'kalillac.account_security_events'::pg_catalog.regclass)
  OR (SELECT p.proowner FROM pg_catalog.pg_proc p WHERE p.oid = fn) IS DISTINCT FROM keeper
  OR NOT (SELECT p.prosecdef FROM pg_catalog.pg_proc p WHERE p.oid = fn)
  OR (SELECT p.proconfig FROM pg_catalog.pg_proc p WHERE p.oid = fn) IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']
  OR (SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex')
      FROM pg_catalog.pg_proc p WHERE p.oid = fn) IS DISTINCT FROM '""" + BODY_SHA256 + """'
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x
             WHERE p.oid = fn AND x.grantee <> keeper)
  OR (SELECT p.proacl FROM pg_catalog.pg_proc p WHERE p.oid = fn) IS NULL
  OR (SELECT pg_catalog.count(*) FROM pg_catalog.pg_trigger t WHERE t.tgfoid = fn) <> 1
  OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t
                 WHERE t.tgname = '""" + TRIGGER + """' AND t.tgfoid = fn AND t.tgenabled = 'O'
                 AND t.tgrelid = 'kalillac.account_security_events'::pg_catalog.regclass
                 AND pg_catalog.pg_get_triggerdef(t.oid, false) = '""" + TRIGGER_DEFINITION + """')
 THEN RAISE EXCEPTION USING MESSAGE = 'COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID';
 END IF;
END $closure_guard_postcondition$"""

NO_CLOSED_ACCOUNT_CASES = """DO $closure_guard_history$
BEGIN
 IF EXISTS (SELECT 1 FROM kalillac.billing_cases WHERE kind = 'closed_account') THEN
  RAISE EXCEPTION USING MESSAGE = 'COMMERCIAL_BILLING_CLOSURE_DOWNGRADE_REFUSED';
 END IF;
END $closure_guard_history$"""


def _kinds(values):
    return "kind IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade_statements():
    return [ABSENT % {"message": "COMMERCIAL_BILLING_CLOSURE_PREREQUISITE_INVALID"}, PREREQUISITE, FUNCTION,
            f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC", CREATE_TRIGGER, POSTCONDITION]


def downgrade_statements():
    return [POSTCONDITION, f"DROP TRIGGER {TRIGGER} ON kalillac.account_security_events",
            f"DROP FUNCTION {SIGNATURE}", ABSENT % {"message": "COMMERCIAL_BILLING_CLOSURE_DOWNGRADE_INVALID"}]


# 0017 named its kind check "ck_billing_cases_kind" without op.f, so the naming convention
# (ck_%(table_name)s_%(constraint_name)s) prefixed it: this is its name in the database.
KIND_CHECK_NAME = "ck_billing_cases_ck_billing_cases_kind"


def _case_kinds(values):
    if op.get_context().dialect.name != "sqlite":
        op.drop_constraint(op.f(KIND_CHECK_NAME), "billing_cases", schema=SCHEMA, type_="check")
        op.create_check_constraint(op.f(KIND_CHECK_NAME), "billing_cases", _kinds(values), schema=SCHEMA)
        return
    # SQLite (test databases): the table is recreated with its reflected constraints, the kind check
    # replaced.
    with op.batch_alter_table("billing_cases", schema=SCHEMA, recreate="always") as batch:
        batch.drop_constraint(op.f(KIND_CHECK_NAME), type_="check")
        batch.create_check_constraint(op.f(KIND_CHECK_NAME), _kinds(values))


def upgrade():
    postgresql = op.get_context().dialect.name == "postgresql"
    if postgresql:
        for statement in upgrade_statements():
            op.execute(statement)
    _case_kinds(KINDS)


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError("COMMERCIAL_BILLING_CLOSURE_OFFLINE_DOWNGRADE_UNSUPPORTED")
    if op.get_context().dialect.name == "postgresql":
        op.execute(NO_CLOSED_ACCOUNT_CASES)
        for statement in downgrade_statements():
            op.execute(statement)
    else:
        from sqlalchemy import text
        if op.get_bind().execute(text("SELECT 1 FROM kalillac.billing_cases WHERE kind = 'closed_account'")).first():
            raise RuntimeError("COMMERCIAL_BILLING_CLOSURE_DOWNGRADE_REFUSED")
    _case_kinds(KINDS_BEFORE)

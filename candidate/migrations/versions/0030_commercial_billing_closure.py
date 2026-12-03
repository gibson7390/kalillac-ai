"""Billing must be resolved before an account can close.

Revision ID: 0030_commercial_billing_closure
Revises: 0029_account_preferences

The V1 deletion authorities share a trigger that refuses unresolved billing and
requires an operation-specific Stripe confirmation for linked subscriptions.
The migration also caps existing scheduled-cancellation entitlements at the
period end. It preserves customer and billing history.
"""
from __future__ import annotations

import hashlib

from alembic import op
import sqlalchemy as sa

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
    op.add_column("account_billing", sa.Column("checkout_reference", sa.Uuid()), schema=SCHEMA)
    op.add_column("account_billing", sa.Column("closure_operation_id", sa.Uuid()), schema=SCHEMA)
    op.add_column("account_billing", sa.Column("closure_backend_pid", sa.Integer()), schema=SCHEMA)
    op.add_column("account_billing", sa.Column("closure_proof_id", sa.Uuid()), schema=SCHEMA)
    op.execute("""
        UPDATE kalillac.account_entitlements AS e
        SET expires_at = (
            SELECT b.current_period_end FROM kalillac.account_billing b WHERE b.user_id = e.user_id
        )
        WHERE e.tier = 'paid' AND e.source = 'stripe' AND e.expires_at IS NOT NULL
          AND EXISTS (
            SELECT 1 FROM kalillac.account_billing b
            WHERE b.user_id = e.user_id AND b.cancel_at_period_end
              AND b.subscription_status IN ('active', 'trialing')
              AND b.current_period_end < e.expires_at
          )
    """)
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
    op.drop_column("account_billing", "checkout_reference", schema=SCHEMA)
    op.drop_column("account_billing", "closure_proof_id", schema=SCHEMA)
    op.drop_column("account_billing", "closure_backend_pid", schema=SCHEMA)
    op.drop_column("account_billing", "closure_operation_id", schema=SCHEMA)

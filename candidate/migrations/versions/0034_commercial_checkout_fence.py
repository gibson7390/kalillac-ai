"""The Checkout dispatch fence and the escalation state of a Checkout attempt.

Revision ID: 0034_commercial_checkout_fence
Revises: 0033_commercial_closure_terminal

Two nullable columns on kalillac.account_billing (policy: kalillac_billing.service, "Checkout attempts whose
session was never recorded", and docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A1/A2):

* checkout_session_deadline: the deadline D pinned when an attempt is persisted and sent to Stripe as the
  session's expires_at on every create of the attempt. Stripe refuses a session expiring less than 30
  minutes after its creation, so no session of the attempt can be created after D - 30 min or completed
  after D, however late a suspended worker sends its request. Attempts that exist before this revision
  carry NULL: their creates sent no expires_at, so they are never treated as fenced (they are escalated,
  never cleared automatically).
* checkout_escalation: why automation stopped for the current attempt (a fixed set, checked here); NULL
  when none. The attempt and every hold it carries stay; only verified Stripe evidence moves it.

No row is rewritten and no existing column, constraint, trigger, function or grant changes. On PostgreSQL
the administration role (the one holding EXECUTE on 0032's spending-hold routine, if any) also gets UPDATE
on exactly these two columns (kalillac_db.admin_privileges.ADMIN_COLUMN_GRANTS_0034), since its operator
reconciliation and resolution write them. The downgrade is refused while any attempt is fenced or escalated
(dropping either would turn a fenced or escalated attempt into an unfenced, silent one); otherwise it drops
both columns, which also removes their column grants.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0034_commercial_checkout_fence"
down_revision = "0033_commercial_closure_terminal"
branch_labels = depends_on = None

SCHEMA = "kalillac"
DEADLINE = "checkout_session_deadline"
ESCALATION = "checkout_escalation"
# The same set as kalillac_billing.service.CHECKOUT_ESCALATIONS, frozen here; a test compares the two.
ESCALATIONS = ("unfenced_attempt", "unreferenced_attempt", "listing_incomplete", "identity_conflict",
               "multiple_completed", "fence_contradicted")
ESCALATION_CHECK = "ck_account_billing_checkout_escalation"
HOLD_FUNCTION = "kalillac.commercial_change_spending_hold(boolean,bigint,timestamptz)"

ADMIN_ROLES = """
    SELECT r.rolname
    FROM pg_catalog.pg_proc p
    CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) acl
    JOIN pg_catalog.pg_roles r ON r.oid = acl.grantee
    WHERE p.oid = pg_catalog.to_regprocedure(:signature) AND acl.grantee <> p.proowner
"""
IN_USE = (f"SELECT 1 FROM {SCHEMA}.account_billing WHERE {DEADLINE} IS NOT NULL OR {ESCALATION} IS NOT NULL"
          " LIMIT 1")


def _escalation_check() -> str:
    return f"{ESCALATION} IS NULL OR {ESCALATION} IN (" + ", ".join(f"'{v}'" for v in ESCALATIONS) + ")"


def upgrade() -> None:
    op.add_column("account_billing", sa.Column(DEADLINE, sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.add_column("account_billing", sa.Column(ESCALATION, sa.String(40), nullable=True), schema=SCHEMA)
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("account_billing", schema=SCHEMA, recreate="always") as batch:
            batch.create_check_constraint(op.f(ESCALATION_CHECK), _escalation_check())
        return
    op.create_check_constraint(op.f(ESCALATION_CHECK), "account_billing", _escalation_check(), schema=SCHEMA)
    if op.get_context().dialect.name == "postgresql" and not op.get_context().as_sql:
        from kalillac_db.admin_privileges import ADMIN_COLUMN_GRANTS_0034
        from kalillac_db.migration_roles import validate_role_name

        roles = op.get_bind().execute(sa.text(ADMIN_ROLES), {"signature": HOLD_FUNCTION}).scalars().all()
        if len(roles) > 1:
            raise RuntimeError("COMMERCIAL_CHECKOUT_FENCE_ADMIN_ROLE_AMBIGUOUS")
        for role in roles:
            validate_role_name(role, "KALILLAC_ADMIN_ROLE")
            for table, privileges in ADMIN_COLUMN_GRANTS_0034.items():
                op.execute(f"GRANT {privileges} ON TABLE {SCHEMA}.{table} TO {role}")


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("COMMERCIAL_CHECKOUT_FENCE_OFFLINE_DOWNGRADE_UNSUPPORTED")
    if op.get_bind().execute(sa.text(IN_USE)).first():
        raise RuntimeError("COMMERCIAL_CHECKOUT_FENCE_DOWNGRADE_REFUSED")
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("account_billing", schema=SCHEMA, recreate="always") as batch:
            batch.drop_constraint(op.f(ESCALATION_CHECK), type_="check")
            batch.drop_column(ESCALATION)
            batch.drop_column(DEADLINE)
        return
    op.drop_constraint(op.f(ESCALATION_CHECK), "account_billing", schema=SCHEMA, type_="check")
    op.drop_column("account_billing", ESCALATION, schema=SCHEMA)
    op.drop_column("account_billing", DEADLINE, schema=SCHEMA)

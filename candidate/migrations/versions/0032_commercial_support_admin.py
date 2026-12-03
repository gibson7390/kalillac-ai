"""Commercial support requests and the owner administration audit.

Revision ID: 0032_commercial_support_admin
Revises: 0031_finance_spending_controls

support_requests: what a customer wrote to support (category, status, a bounded subject and message),
linked to the account when signed in or carrying a contact email when not. support_request_notes: the
operator's internal notes, in their own table so no customer route reads them. admin_audit_events: the
append-only record of every mutating action of the private owner administration API (kalillac_admin).

Grants. The public runtime role (migration_app_role) gets only what the customer support routes use:
SELECT and INSERT on support_requests. It gets nothing on the notes or the audit, so a compromised public
application cannot read internal notes or forge owner audit and idempotency rows. The administration
privileges go to a dedicated NOLOGIN role named by KALILLAC_ADMIN_ROLE (operator-provisioned, like the V1
roles; it must exist before this migration runs, must not be a login role, and must differ from the runtime
and owner roles): SELECT and UPDATE (status, updated_at) on support_requests, SELECT and INSERT on the notes
and the audit. The administration login is a member of both the runtime role (for the account and billing
reads) and that role (docs/OWNER_ADMIN_API.md). When KALILLAC_ADMIN_ROLE is unset, no role receives the
administration privileges and the administration server refuses to start (it checks its login's grants);
admin_grant_statements(role) are then the statements to run as the owner once the role exists. Nothing here
may be DELETEd by any application role, and notes and audit events are append-only. Deleting an account
clears a request's link (ON DELETE SET NULL), not the request.

No trigger, function, view or rule is added, so the V1 catalog checks (kalillac_accounts/v1_schema.py) see
exactly the objects they review; no V1 table is referenced. Downgrade drops the three tables.
"""
from __future__ import annotations

import os

from alembic import op
import sqlalchemy as sa

from kalillac_db.migration_roles import InvalidRoleName, migration_app_role, migration_owner_role, validate_role_name

revision = "0032_commercial_support_admin"
down_revision = "0031_finance_spending_controls"
branch_labels = depends_on = None

SCHEMA = "kalillac"
CATEGORIES = ("billing", "billing_after_closure", "account_closure", "technical", "other")
STATUSES = ("open", "in_progress", "waiting_on_customer", "resolved", "closed")
ACTIONS = ("support_status", "support_note", "billing_case_acknowledge", "billing_case_close", "account_reconcile",
           "subscription_cancel", "account_closure_request", "spending_pause", "spending_resume")
TARGET_KINDS = ("support_request", "billing_case", "account", "spending_hold")
ADMIN_ROLE_ENV = "KALILLAC_ADMIN_ROLE"
RUNTIME_GRANTS = (
    ("support_requests", "SELECT, INSERT"),
)
from kalillac_db.admin_privileges import ADMIN_TABLE_GRANTS, HOLD_FUNCTION

HOLD_FUNCTION_BODY = """
CREATE FUNCTION kalillac.commercial_change_spending_hold(p_paused boolean, p_revision bigint, p_now timestamptz)
RETURNS text LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $spending_hold$
DECLARE
    previous_id bigint;
    previous_paused boolean;
BEGIN
    IF p_paused IS NULL OR p_revision IS NULL OR p_revision < 0 OR p_now IS NULL
       OR pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING MESSAGE = 'INVALID_COMMERCIAL_HOLD_CHANGE';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(5422699316726941697);
    SELECT id, paused INTO previous_id, previous_paused
      FROM kalillac.finance_spending_holds ORDER BY id DESC LIMIT 1;
    IF COALESCE(previous_id, 0) <> p_revision THEN
        RETURN 'hold_revision_changed';
    END IF;
    INSERT INTO kalillac.finance_spending_holds (paused, occurred_at) VALUES (p_paused, p_now);
    IF COALESCE(previous_paused, false) = p_paused THEN
        RETURN 'unchanged';
    END IF;
    RETURN CASE WHEN p_paused THEN 'paused' ELSE 'resumed' END;
END
$spending_hold$
"""



def admin_role() -> str | None:
    """The configured administration role, or None when KALILLAC_ADMIN_ROLE is unset or blank."""
    value = os.getenv(ADMIN_ROLE_ENV, "").strip()
    if not value:
        return None
    role = validate_role_name(value, ADMIN_ROLE_ENV)
    if role.startswith("pg_") or role in (migration_app_role(), migration_owner_role()):
        raise InvalidRoleName(f"{ADMIN_ROLE_ENV} must name its own role, not the runtime or owner role.")
    return role


def runtime_grant_statements(role: str) -> list[str]:
    return [f"GRANT {privileges} ON TABLE {SCHEMA}.{table} TO {role}" for table, privileges in RUNTIME_GRANTS]


def admin_grant_statements(role: str) -> list[str]:
    """The administration role's grants (run as the owner; also what an operator runs to provision the
    role after this migration)."""
    validate_role_name(role, ADMIN_ROLE_ENV)
    return [
        f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}",
        *(f"GRANT {privileges} ON TABLE {SCHEMA}.{table} TO {role}"
          for table, privileges in ADMIN_TABLE_GRANTS.items()),
        f"GRANT EXECUTE ON FUNCTION {HOLD_FUNCTION} TO {role}",
    ]


def _among(column, values):
    return f"{column} IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    op.create_table(
        "support_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("signed_in", sa.Boolean(), nullable=False),
        sa.Column("contact_email", sa.String(length=320), nullable=True),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="open"),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("throttled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["user_id"], [f"{SCHEMA}.users.id"], name="fk_support_requests_user_id_users",
                                ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name="pk_support_requests"),
        sa.CheckConstraint(_among("category", CATEGORIES), name=op.f("ck_support_requests_category")),
        sa.CheckConstraint(_among("status", STATUSES), name=op.f("ck_support_requests_status")),
        sa.CheckConstraint("length(subject) BETWEEN 1 AND 200", name=op.f("ck_support_requests_subject_length")),
        sa.CheckConstraint("length(body) BETWEEN 1 AND 5000", name=op.f("ck_support_requests_body_length")),
        sa.CheckConstraint("contact_email IS NULL OR length(contact_email) BETWEEN 3 AND 320",
                           name=op.f("ck_support_requests_contact_email_length")),
        sa.CheckConstraint("user_id IS NULL OR signed_in", name=op.f("ck_support_requests_link")),
        sa.CheckConstraint("signed_in OR contact_email IS NOT NULL", name=op.f("ck_support_requests_contact")),
        sa.CheckConstraint("NOT (throttled AND signed_in)", name=op.f("ck_support_requests_throttled_signed_out")),
        schema=SCHEMA,
    )
    op.create_index("ix_support_requests_status_created", "support_requests", ["status", "created_at"], schema=SCHEMA)
    op.create_index("ix_support_requests_user_id", "support_requests", ["user_id"], schema=SCHEMA)
    op.create_index("ix_support_requests_category_created", "support_requests", ["category", "created_at"],
                    schema=SCHEMA)

    op.create_table(
        "support_request_notes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("author", sa.String(length=64), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["request_id"], [f"{SCHEMA}.support_requests.id"],
                                name="fk_support_request_notes_request_id_support_requests", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_support_request_notes"),
        sa.CheckConstraint("length(note) BETWEEN 1 AND 2000", name=op.f("ck_support_request_notes_note_length")),
        sa.CheckConstraint("length(author) BETWEEN 1 AND 64", name=op.f("ck_support_request_notes_author_length")),
        schema=SCHEMA,
    )
    op.create_index("ix_support_request_notes_request_id", "support_request_notes", ["request_id"], schema=SCHEMA)

    op.create_table(
        "admin_audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("phase", sa.String(length=8), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("target_kind", sa.String(length=24), nullable=False),
        sa.Column("target_id", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.String(length=48), nullable=True),
        sa.Column("outcome", sa.String(length=48), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name="pk_admin_audit_events"),
        sa.UniqueConstraint("operation_id", "attempt", "phase", name="uq_admin_audit_events_operation_attempt_phase"),
        sa.CheckConstraint("phase IN ('intent', 'outcome')", name=op.f("ck_admin_audit_events_phase")),
        sa.CheckConstraint(_among("action", ACTIONS), name=op.f("ck_admin_audit_events_action")),
        sa.CheckConstraint(_among("target_kind", TARGET_KINDS), name=op.f("ck_admin_audit_events_target_kind")),
        sa.CheckConstraint("(phase = 'intent') = (outcome IS NULL)", name=op.f("ck_admin_audit_events_outcome_phase")),
        sa.CheckConstraint("length(actor) BETWEEN 1 AND 64", name=op.f("ck_admin_audit_events_actor_length")),
        sa.CheckConstraint("attempt BETWEEN 1 AND 10", name=op.f("ck_admin_audit_events_attempt_range")),
        schema=SCHEMA,
    )
    op.create_index("ix_admin_audit_events_occurred_at", "admin_audit_events", ["occurred_at"], schema=SCHEMA)
    op.create_index("ix_admin_audit_events_target", "admin_audit_events", ["target_kind", "target_id"], schema=SCHEMA)

    # Roles exist only on PostgreSQL; SQLite test databases have none.
    if op.get_context().dialect.name == "postgresql":
        op.execute(HOLD_FUNCTION_BODY)
        op.execute(f"REVOKE ALL ON FUNCTION {HOLD_FUNCTION} FROM PUBLIC")
        statements = runtime_grant_statements(migration_app_role())
        role = admin_role()
        if role is not None:
            isolated = op.get_bind().execute(sa.text("""
                SELECT NOT (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
                  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members WHERE member = r.oid)
                FROM pg_catalog.pg_roles r WHERE rolname = :r
            """), {"r": role}).scalar()
            if isolated is not True:
                raise InvalidRoleName(f"{ADMIN_ROLE_ENV} must name an existing NOLOGIN role.")
            statements += admin_grant_statements(role)
        for statement in statements:
            op.execute(statement)


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        # Discover the installed grant role even when the upgrade environment
        # is unavailable. Dropping the new tables alone would leave its grants
        # active on tables that existed before this revision.
        roles = op.get_bind().execute(sa.text("""
            SELECT r.rolname
            FROM pg_catalog.pg_proc p
            CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) acl
            JOIN pg_catalog.pg_roles r ON r.oid = acl.grantee
            WHERE p.oid = pg_catalog.to_regprocedure(:signature) AND acl.grantee <> p.proowner
        """), {"signature": HOLD_FUNCTION}).scalars().all()
        for role in roles:
            validate_role_name(role, ADMIN_ROLE_ENV)
            for table, privileges in ADMIN_TABLE_GRANTS.items():
                op.execute(f"REVOKE {privileges} ON TABLE {SCHEMA}.{table} FROM {role}")
            op.execute(f"REVOKE USAGE ON SCHEMA {SCHEMA} FROM {role}")
        op.execute(f"DROP FUNCTION {HOLD_FUNCTION}")
    op.drop_index("ix_admin_audit_events_target", table_name="admin_audit_events", schema=SCHEMA)
    op.drop_index("ix_admin_audit_events_occurred_at", table_name="admin_audit_events", schema=SCHEMA)
    op.drop_table("admin_audit_events", schema=SCHEMA)
    op.drop_index("ix_support_request_notes_request_id", table_name="support_request_notes", schema=SCHEMA)
    op.drop_table("support_request_notes", schema=SCHEMA)
    op.drop_index("ix_support_requests_category_created", table_name="support_requests", schema=SCHEMA)
    op.drop_index("ix_support_requests_user_id", table_name="support_requests", schema=SCHEMA)
    op.drop_index("ix_support_requests_status_created", table_name="support_requests", schema=SCHEMA)
    op.drop_table("support_requests", schema=SCHEMA)

"""The monitoring database login and its verification (deploy/ops/monitor-role.sql.template).

Monitoring never uses the runtime role, the owner, the migration login or the administration login. It has
its own login with exactly the reads below, nothing more:

    SELECT on kalillac.alembic_version                    schema compatibility (the runtime is denied it)
    SELECT on the finance tables without an account key   kalillac_ops.finance_view.anomalies, reduced to counts
    SELECT on every column of finance_reservations and finance_account_buckets EXCEPT account_id (finding F-3):
                                                          the login can never read which account spent what
    SELECT (action, phase, outcome, occurred_at) on kalillac.admin_audit_events
                                                          counts of recent administrative actions;
                                                          never the actor, target, detail or operation id

`verify(session)` runs as that login (ops_check runs it before every collection, and refuses to collect if
it fails) and returns the problems it finds: any write privilege anywhere in the schema, any read beyond
the allowlist, a forbidden audit column, a role attribute (superuser, createrole, createdb, replication,
bypassrls), membership in an owner, runtime, migration or administration role, CREATE on the schema,
EXECUTE on a SECURITY DEFINER function, a table-level read or an `account_id` read on an account-keyed finance
table, or a missing column grant there. It is a check, not a grant: provisioning stays with the owner.
"""
from __future__ import annotations

from typing import Iterable

SCHEMA = "kalillac"
FINANCE_TABLES = ("finance_ledger_buckets", "finance_provider_buckets", "finance_unsafe_latches",
                  "finance_spending_holds")
READ_TABLES = ("alembic_version",) + FINANCE_TABLES
# Column-level reads only (kalillac_ops.finance_view.ACCOUNT_KEYED): never account_id, never the whole table.
COLUMN_TABLES = {"finance_reservations": ("id", "provider", "scope", "day", "month", "reserved_microusd", "state",
                                          "charged_microusd", "overrun_microusd", "bound_exceeded", "basis",
                                          "created_at", "resolved_at"),
                 "finance_account_buckets": ("period_kind", "period_start", "scope", "reserved_microusd",
                                             "settled_microusd", "overrun_microusd")}
AUDIT_TABLE = "admin_audit_events"
AUDIT_COLUMNS = ("action", "phase", "outcome", "occurred_at")
WRITE_PRIVILEGES = ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
ROLE_ATTRIBUTES = ("rolsuper", "rolcreaterole", "rolcreatedb", "rolreplication", "rolbypassrls")
# Role settings naming roles the monitoring login must never belong to (with their documented defaults).
FORBIDDEN_ROLE_SETTINGS = (("KALILLAC_MIGRATION_OWNER_ROLE", "kalillac_owner"),
                           ("KALILLAC_MIGRATION_APP_ROLE", "kalillac_app"),
                           ("KALILLAC_V1_SECURITY_SERVICE_ROLE", None),
                           ("KALILLAC_V1_SECURITY_EXECUTOR_ROLE", None),
                           ("KALILLAC_V1_SECURITY_OPERATOR_ROLE", None))
# Further roles (the administration login, the backup login, ...), comma-separated.
EXTRA_FORBIDDEN_SETTING = "KALILLAC_OPS_FORBIDDEN_ROLES"


def forbidden_roles(environ) -> tuple:
    names = []
    for setting, default in FORBIDDEN_ROLE_SETTINGS:
        value = (environ.get(setting, "") or "").strip() or default
        if value:
            names.append(value)
    names += [item.strip() for item in (environ.get(EXTRA_FORBIDDEN_SETTING, "") or "").split(",") if item.strip()]
    return tuple(dict.fromkeys(names))


def verify(session, forbidden: Iterable[str] = ()) -> list:
    """Problem codes (empty when the login is exactly as specified). Read-only catalog queries only."""
    from sqlalchemy import text
    problems = []
    attributes = session.execute(text(
        "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
        "FROM pg_roles WHERE rolname = current_user")).one()
    problems += [f"role_attribute_{name[3:]}" for name, value in zip(ROLE_ATTRIBUTES, attributes) if value]
    for role in forbidden:
        member = session.execute(text(
            "SELECT to_regrole(:role) IS NOT NULL AND pg_has_role(current_user, to_regrole(:role), 'MEMBER')"),
            {"role": role}).scalar()
        if member:
            problems.append("member_of_forbidden_role")
    if session.execute(text("SELECT has_schema_privilege(current_user, :s, 'CREATE')"), {"s": SCHEMA}).scalar():
        problems.append("schema_create")
    tables = session.execute(text(
        "SELECT c.relname, "
        "  has_table_privilege(current_user, c.oid, 'SELECT'), "
        "  has_table_privilege(current_user, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :s AND c.relkind IN ('r', 'p', 'v', 'm', 'f')"), {"s": SCHEMA}).all()
    present = {name for name, _, _ in tables}
    for name, can_read, can_write in tables:
        if can_write:
            problems.append("write_privilege")
        if can_read and name not in READ_TABLES:
            problems.append("read_beyond_allowlist")
    for name in (*READ_TABLES, *COLUMN_TABLES):
        if name not in present:
            problems.append("allowlisted_table_missing")
    for name, allowed in COLUMN_TABLES.items():
        if name not in present:
            continue
        readable = {column for column, can_read in session.execute(text(
            "SELECT a.attname, has_column_privilege(current_user, a.attrelid, a.attnum, 'SELECT') "
            "FROM pg_attribute a WHERE a.attrelid = to_regclass(:t) AND a.attnum > 0 AND NOT a.attisdropped"),
            {"t": f"{SCHEMA}.{name}"}).all() if can_read}
        if "account_id" in readable:
            problems.append("account_identifier_readable")
        if readable - set(allowed) - {"account_id"}:
            problems.append("finance_column_beyond_allowlist")
        if set(allowed) - readable:
            problems.append("allowlisted_column_missing")
    if AUDIT_TABLE in present:
        columns = session.execute(text(
            "SELECT a.attname, has_column_privilege(current_user, a.attrelid, a.attnum, 'SELECT') "
            "FROM pg_attribute a WHERE a.attrelid = to_regclass(:t) AND a.attnum > 0 AND NOT a.attisdropped"),
            {"t": f"{SCHEMA}.{AUDIT_TABLE}"}).all()
        for column, can_read in columns:
            if can_read and column not in AUDIT_COLUMNS:
                problems.append("audit_column_beyond_allowlist")
    definers = session.execute(text(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = :s AND p.prosecdef AND has_function_privilege(current_user, p.oid, 'EXECUTE')"),
        {"s": SCHEMA}).scalar()
    if definers:
        problems.append("security_definer_execute")
    return sorted(set(problems))


def admin_activity(session, since) -> dict:
    """{action: {outcome code: count}} for administrative actions recorded since `since`. Reads only the
    four allowlisted columns; actions and outcome codes are fixed codes, never identifiers."""
    from sqlalchemy import text
    from . import model
    rows = session.execute(text(
        f"SELECT action, outcome, count(*) FROM {SCHEMA}.{AUDIT_TABLE} "
        "WHERE phase = 'outcome' AND occurred_at >= :since GROUP BY action, outcome"), {"since": since}).all()
    found: dict = {}
    for action, outcome, count in rows:
        action = str(action) if model.CODE.fullmatch(str(action)) else "other"
        outcome = str(outcome) if outcome and model.CODE.fullmatch(str(outcome)) else "other"
        bucket = found.setdefault(action, {})
        bucket[outcome] = bucket.get(outcome, 0) + int(count)
    return found

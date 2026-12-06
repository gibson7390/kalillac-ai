"""Read-only fingerprint of the commercial catalog that migrations 0030 to 0034 and 0039 install.

Revisions 0030 and 0032 were redefined under the same ids (0031 was a placeholder at first), so the
revision a database records does not say what it holds (docs/COMMERCIAL_MIGRATION_RECOVERY.md).
fingerprint() reads pg_catalog only (never table data; the caller supplies the alembic revisions), so a
minimal read-only login can run it, and judges each component against every reviewed definition, exactly:

  0030 guard, closure columns, case kinds: absent | original (91fcfcc) | corrected | terminal (0033's body)
                                           | complete (0039's body)
  0031 finance tables and grants:          absent | present
  0032 support tables, hold routine:       absent | original (eef5026) | corrected
  0032/0033 audit action check:            absent | 0032 | 0033
  0034 Checkout fence columns and check:   absent | present
  administration role's grants:            none | original | early (incomplete reviewed) | corrected

Anything else is 'unknown'. classify() combines the states with the revision into one fixed classification;
only HEAD is a release head. Reasons are fixed, non-secret codes; details name every mismatch found, from a
fixed vocabulary of the expectation's own names (diagnostic() renders both, and nothing read from the database).
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import importlib.util
from pathlib import Path
import re

from kalillac_db.admin_privileges import (ADMIN_COLUMN_GRANTS_0034, ADMIN_TABLE_GRANTS, HOLD_NAME,
                                          HOLD_SOURCE_SHA256)

SCHEMA = "kalillac"
VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"

BEFORE_REVISION = "0029_account_preferences"
COMMERCIAL_REVISIONS = ("0030_commercial_billing_closure", "0031_finance_spending_controls",
                        "0032_commercial_support_admin")
# Revisions from 0033 on, in order. Each leaves the 0030-0033 objects exactly as 0033 installed them, except
# the guard body, which 0039 replaces (GUARD_REVISION: from it on the guard must be COMPLETE, before it
# TERMINAL); a later revision that changes none of them is appended here (with its own component when it adds
# objects, as 0034 does). The last is this release's head.
FENCE_REVISION = "0034_commercial_checkout_fence"
GUARD_REVISION = "0039_billing_closure_guard"
TERMINAL_REVISIONS = ("0033_commercial_closure_terminal", FENCE_REVISION, GUARD_REVISION)
HEAD_REVISION = TERMINAL_REVISIONS[-1]

# sha256 of the guard body 0030 installed at 91fcfcc (vendored in tests/fixtures/commercial_predecessors).
ORIGINAL_GUARD_SHA256 = "1bf8361a1611265f62dff4f3219cfbc84eddf51c86602dde0465b795f604c977"
GUARD = "commercial_billing_closure_guard"
GUARD_TRIGGER = "trg_account_closure_billing_guard"
GUARD_CONFIG = ["search_path=pg_catalog, pg_temp"]
CLOSURE_COLUMNS = (("checkout_reference", "uuid"), ("closure_operation_id", "uuid"),
                   ("closure_backend_pid", "integer"), ("closure_proof_id", "uuid"))
KIND_CHECK = "ck_billing_cases_ck_billing_cases_kind"
ACTION_CHECK = "ck_admin_audit_events_action"

# The administration role's grants as 0032 defined them at eef5026 (its ADMIN_GRANTS), and the tables
# fb18c32 added to kalillac_db.admin_privileges after 1d0e118 had already granted the rest.
ORIGINAL_ADMIN_TABLE_GRANTS = {"support_requests": "SELECT, UPDATE (status, updated_at)",
                               "support_request_notes": "SELECT, INSERT",
                               "admin_audit_events": "SELECT, INSERT"}
EARLY_ADMIN_MISSING_TABLES = ("account_usage_daily", "anonymous_usage_days")

ABSENT, ORIGINAL, CORRECTED, TERMINAL, PRESENT, UNKNOWN = (
    "absent", "original", "corrected", "terminal", "present", "unknown")
COMPLETE = "complete"                            # 0039's guard body.
NONE, EARLY = "none", "early"
ACTIONS_0032, ACTIONS_0033 = "0032", "0033"

# Classifications.
HEAD = "head"                                    # This release's head, exactly.
TERMINAL_PREDECESSOR = "terminal_predecessor"    # An earlier TERMINAL_REVISIONS entry; alembic upgrades it.
CORRECTED_0032 = "corrected_0032"                # Reviewed 0030-0032 at 0032; alembic upgrades it.
CORRECTED_PARTIAL = "corrected_partial"          # Reviewed 0030 (and 0031) at that revision; alembic upgrades.
BEFORE_COMMERCIAL = "before_commercial"          # No commercial object, revision outside 0030-0033.
ORIGINAL_0032 = "original_0032"                  # Every component installed at 0032, one or more original.
ORIGINAL_PARTIAL = "original_partial"            # Original 0030 (with 0031), 0032 absent (placeholder era).
EARLY_ADMIN_GRANTS = "early_admin_grants"        # Reviewed objects; the admin role lacks some reviewed grants.
STUB_ONLY = "stub_only"                          # Revision in 0030-0032, no commercial object (dfc28b5).
UNSUPPORTED_MIXED = "unsupported_mixed"          # Every component known, the combination is no reviewed history.
UNKNOWN_STATE = "unknown"                        # A component matches no reviewed definition, or no revision.

NO_REPAIR = frozenset({HEAD, TERMINAL_PREDECESSOR, CORRECTED_0032, CORRECTED_PARTIAL, BEFORE_COMMERCIAL})
REPAIRABLE = frozenset({ORIGINAL_0032, ORIGINAL_PARTIAL, EARLY_ADMIN_GRANTS, STUB_ONLY})

FINANCE_TABLES = ("finance_spending_holds", "finance_account_buckets")
SUPPORT_TABLES = ("support_requests", "support_request_notes", "admin_audit_events")
BASE_TABLES = ("users", "account_billing", "account_security_events", "billing_cases", "finance_reservations")
RESERVATION_FK = "fk_finance_reservations_account_id_users"
RESERVATION_INDEX = "ix_finance_reservations_account_id"
TIMESTAMPTZ = "timestamp with time zone"

# (type, NOT NULL, has default, identity) of every column, as 0031 and 0032 (both definitions) create them.
COLUMNS = {
    "finance_spending_holds": {"id": ("bigint", True, False, "d"), "paused": ("boolean", True, False, ""),
                               "occurred_at": (TIMESTAMPTZ, True, False, "")},
    "finance_account_buckets": {"account_id": ("uuid", True, False, ""),
                                "period_kind": ("character varying(5)", True, False, ""),
                                "period_start": ("date", True, False, ""),
                                "scope": ("character varying(4)", True, False, ""),
                                "reserved_microusd": ("bigint", True, False, ""),
                                "settled_microusd": ("bigint", True, False, ""),
                                "overrun_microusd": ("bigint", True, False, "")},
    "support_requests": {"id": ("uuid", True, False, ""), "user_id": ("uuid", False, False, ""),
                         "signed_in": ("boolean", True, False, ""),
                         "contact_email": ("character varying(320)", False, False, ""),
                         "category": ("character varying(32)", True, False, ""),
                         "status": ("character varying(24)", True, True, ""),
                         "subject": ("character varying(200)", True, False, ""), "body": ("text", True, False, ""),
                         "throttled": ("boolean", True, True, ""), "created_at": (TIMESTAMPTZ, True, True, ""),
                         "updated_at": (TIMESTAMPTZ, True, True, "")},
    "support_request_notes": {"id": ("uuid", True, False, ""), "request_id": ("uuid", True, False, ""),
                              "author": ("character varying(64)", True, False, ""), "note": ("text", True, False, ""),
                              "created_at": (TIMESTAMPTZ, True, True, "")},
    "admin_audit_events": {"id": ("uuid", True, False, ""), "operation_id": ("uuid", True, False, ""),
                           "attempt": ("smallint", True, True, ""), "phase": ("character varying(8)", True, False, ""),
                           "actor": ("character varying(64)", True, False, ""),
                           "action": ("character varying(32)", True, False, ""),
                           "target_kind": ("character varying(24)", True, False, ""),
                           "target_id": ("character varying(64)", False, False, ""),
                           "detail": ("character varying(48)", False, False, ""),
                           "outcome": ("character varying(48)", False, False, ""),
                           "occurred_at": (TIMESTAMPTZ, True, True, "")},
}
CONSTRAINTS = {
    "finance_spending_holds": {"pk_finance_spending_holds": "p"},
    "finance_account_buckets": {"pk_finance_account_buckets": "p", "fk_finance_account_buckets_account_id_users": "f",
                                "ck_finance_account_buckets_period_kind_valid": "c",
                                "ck_finance_account_buckets_scope_valid": "c",
                                "ck_finance_account_buckets_amounts_valid": "c",
                                # op.create_check_constraint("month_start_valid"): the naming convention's name.
                                "ck_finance_account_buckets_month_start_valid": "c"},
    "support_requests": {"pk_support_requests": "p", "fk_support_requests_user_id_users": "f",
                         **{f"ck_support_requests_{name}": "c" for name in (
                             "category", "status", "subject_length", "body_length", "contact_email_length", "link",
                             "contact", "throttled_signed_out")}},
    "support_request_notes": {"pk_support_request_notes": "p",
                              "fk_support_request_notes_request_id_support_requests": "f",
                              "ck_support_request_notes_note_length": "c",
                              "ck_support_request_notes_author_length": "c"},
    "admin_audit_events": {"pk_admin_audit_events": "p", "uq_admin_audit_events_operation_attempt_phase": "u",
                           **{f"ck_admin_audit_events_{name}": "c" for name in (
                               "phase", "action", "target_kind", "outcome_phase", "actor_length", "attempt_range")}},
}
INDEXES = {
    "finance_spending_holds": {"pk_finance_spending_holds"},
    "finance_account_buckets": {"pk_finance_account_buckets"},
    "support_requests": {"pk_support_requests", "ix_support_requests_status_created", "ix_support_requests_user_id",
                         "ix_support_requests_category_created"},
    "support_request_notes": {"pk_support_request_notes", "ix_support_request_notes_request_id"},
    "admin_audit_events": {"pk_admin_audit_events", "uq_admin_audit_events_operation_attempt_phase",
                           "ix_admin_audit_events_occurred_at", "ix_admin_audit_events_target"},
}


@dataclass(frozen=True)
class Fingerprint:
    revision: str | None
    c0030: str
    c0031: str
    c0032: str
    audit_actions: str
    c0034: str
    admin_grants: str
    admin_role: str | None          # The role holding the administration grants (a role name, not a secret).
    admin_isolated: bool | None
    runtime_role: str | None
    classification: str
    installed: str | None           # The revision whose objects are installed (None when unknown).
    reasons: tuple[str, ...]
    # Every mismatch found, as fixed identifiers from vocabulary() (empty for a reviewed state); see diagnostic().
    details: tuple[str, ...] = ()


# --- the reviewed definitions, from the migrations themselves --------------------------------------------

def load_migration(name: str):
    """A fresh copy of a migration module, loaded from its own file (as 0033 loads 0030)."""
    path = VERSIONS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"kalillac_commercial_catalog_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=None)
def migration(name: str):
    """A shared, read-only copy of a migration module (never mutate it; see load_migration)."""
    return load_migration(name)


def parse_grants(grants) -> frozenset:
    """('table', table, privilege) and ('column', table, column, privilege) entries of a grants mapping, or
    of (table, privileges) pairs, written as kalillac_db.admin_privileges.ADMIN_TABLE_GRANTS is."""
    held = set()
    for table, spec in (grants.items() if isinstance(grants, dict) else grants):
        for privilege, names in re.findall(r"([A-Z]+)(?: [(]([^)]*)[)])?", spec):
            if names:
                held.update(("column", table, name.strip(), privilege) for name in names.split(","))
            else:
                held.add(("table", table, privilege))
    return frozenset(held)


def corrected_admin_grants(fenced: bool = False) -> frozenset:
    """What the administration role holds after the corrected 0032 (and 0034, when `fenced`)."""
    grants = parse_grants(ADMIN_TABLE_GRANTS) | {("schema", SCHEMA, "USAGE"), ("function", HOLD_NAME, "EXECUTE")}
    return grants | parse_grants(ADMIN_COLUMN_GRANTS_0034) if fenced else grants


def incomplete_admin_grants(fenced: bool = False) -> frozenset:
    """The reviewed grant sets short of corrected_admin_grants(fenced) that a real history leaves: 1d0e118's
    0032 (without fb18c32's two tables), and, beside 0034, either 0032 set without 0034's columns (the role
    provisioned after 0034 with 0032's admin_grant_statements)."""
    base = corrected_admin_grants()
    early = frozenset(entry for entry in base if entry[1] not in EARLY_ADMIN_MISSING_TABLES)
    sets = {early, base}
    if fenced:
        sets |= {early | parse_grants(ADMIN_COLUMN_GRANTS_0034)}
    return frozenset(sets - {corrected_admin_grants(fenced)})


def original_admin_grants() -> frozenset:
    return parse_grants(ORIGINAL_ADMIN_TABLE_GRANTS)


def any_check(column: str, values) -> str:
    """PostgreSQL's rendering of `column IN (...)` on a character varying column, as the migration adds it."""
    items = ", ".join(f"'{value}'::character varying" for value in values)
    return f"CHECK ((({column})::text = ANY ((ARRAY[{items}])::text[])))"


def any_check_restored(column: str, values) -> str:
    """The same check after pg_dump and pg_restore: pg_dump writes any_check's text, and parsing it again PostgreSQL
    applies the explicit `::text[]` of an ARRAY[...] to each element instead (the V1 classifier's _among_restored,
    hosted run 47585051942). The identical restriction: the same column compared as text with the same values, in
    the same order. Reviewed as equivalent; no other rendering is."""
    items = ", ".join(f"('{value}'::character varying)::text" for value in values)
    return f"CHECK ((({column})::text = ANY (ARRAY[{items}])))"


def any_checks(column: str, values) -> tuple:
    """Each reviewed rendering of `column IN (...)`: as built, as restored."""
    return any_check(column, values), any_check_restored(column, values)


def guard_digests() -> dict:
    return {ORIGINAL: ORIGINAL_GUARD_SHA256,
            CORRECTED: migration("0030_commercial_billing_closure").BODY_SHA256,
            TERMINAL: migration("0033_commercial_closure_terminal").BODY_SHA256,
            COMPLETE: migration(GUARD_REVISION).BODY_SHA256}


# --- catalog reads --------------------------------------------------------------------------------------

def _names(values) -> str:
    values = list(values)
    for value in values:
        if not re.fullmatch(r"[a-z0-9_]+", value):
            raise ValueError("catalog names are fixed identifiers")
    return ", ".join(f"'{value}'" for value in values)


def _runner(db):
    """rows(sql) for a SQLAlchemy Session or Connection, or a psycopg connection. No SQL here has parameters."""
    if hasattr(db, "get_bind") or hasattr(db, "exec_driver_sql"):
        from sqlalchemy import text
        dialect = (db.get_bind() if hasattr(db, "get_bind") else db).dialect.name
        if dialect != "postgresql":
            return None

        def rows(sql):
            result = db.execute(text(sql))
            return [tuple(row) for row in result.all()] if result.returns_rows else []
        return rows

    def fetch(sql):
        cursor = db.execute(sql)
        return [tuple(row) for row in cursor.fetchall()] if cursor.description is not None else []
    return fetch


def read_revisions(db) -> list:
    """The recorded alembic revisions (the only table read; the version login's SELECT)."""
    rows = _runner(db)
    if rows is None:
        return []
    return [row[0] for row in rows("SELECT version_num FROM kalillac.alembic_version")]


_NS = "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'kalillac'"
# The hold routine takes exactly (boolean, bigint, timestamptz): 0032's CREATE FUNCTION and HOLD_FUNCTION. proargtypes
# is an oidvector, subscripted from 0, and casting it to oid[] keeps that lower bound, while PostgreSQL's array
# equality also compares lower bounds: it never equals an ARRAY[...] (subscripted from 1), whatever the types. So the
# count and each position are compared instead.
HOLD_ARGUMENT_TYPES = ("boolean", "bigint", "timestamp with time zone")
HOLD_ARGUMENTS = (f"(p.pronargs = {len(HOLD_ARGUMENT_TYPES)} AND " + " AND ".join(
    f"p.proargtypes[{position}] = '{name}'::pg_catalog.regtype::pg_catalog.oid"
    for position, name in enumerate(HOLD_ARGUMENT_TYPES)) + ")")
_ALL = FINANCE_TABLES + SUPPORT_TABLES


def _facts(rows) -> dict:
    rows("SET LOCAL search_path = pg_catalog, pg_temp")
    m34 = migration(FENCE_REVISION)
    billing = [name for name, _ in CLOSURE_COLUMNS] + [m34.DEADLINE, m34.ESCALATION]
    facts = {"relations": {r[0]: (r[1], r[2]) for r in rows(f"""
        SELECT c.relname, c.relkind::text, pg_catalog.pg_get_userbyid(c.relowner)
          FROM pg_catalog.pg_class c {_NS}
         WHERE c.relname IN ({_names(BASE_TABLES + _ALL)})""")}}
    facts["schema_owner"] = next(iter(rows("""
        SELECT pg_catalog.pg_get_userbyid(n.nspowner) FROM pg_catalog.pg_namespace n
         WHERE n.nspname = 'kalillac'""")), (None,))[0]
    facts["columns"] = {(r[0], r[1]): (r[2], r[3], r[4], r[5], r[6]) for r in rows(f"""
        SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull, a.atthasdef,
               a.attidentity::text, a.attgenerated::text
          FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid {_NS}
         WHERE a.attnum > 0 AND NOT a.attisdropped
           AND (c.relname IN ({_names(_ALL)})
                OR (c.relname = 'account_billing' AND a.attname IN ({_names(billing)}))
                OR (c.relname = 'finance_reservations' AND a.attname = 'account_id'))""")}
    constraints = {}
    for table, name, kind, definition in rows(f"""
        SELECT c.relname, k.conname, k.contype::text, pg_catalog.pg_get_constraintdef(k.oid)
          FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid = k.conrelid {_NS}
         WHERE k.contype IN ('c', 'f', 'p', 'u', 'x')
           AND (c.relname IN ({_names(_ALL)})
                OR (c.relname = 'billing_cases' AND k.conname = '{KIND_CHECK}')
                OR (c.relname = 'account_billing' AND k.conname = '{m34.ESCALATION_CHECK}')
                OR (c.relname = 'finance_reservations' AND k.conname = '{RESERVATION_FK}'))"""):
        constraints.setdefault(table, {})[name] = (kind, definition)
    facts["constraints"] = constraints
    indexes = {}
    for table, name in rows(f"""
        SELECT c.relname, i.relname
          FROM pg_catalog.pg_index x JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid
          JOIN pg_catalog.pg_class c ON c.oid = x.indrelid {_NS}
         WHERE c.relname IN ({_names(_ALL)})
            OR (c.relname = 'finance_reservations' AND i.relname = '{RESERVATION_INDEX}')"""):
        indexes.setdefault(table, set()).add(name)
    facts["indexes"] = indexes
    functions = {}
    for row in rows(f"""
        SELECT p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid),
               pg_catalog.pg_get_function_result(p.oid), l.lanname, p.provolatile::text, p.proisstrict,
               p.proleakproof, p.proparallel::text, p.prokind::text, p.prosecdef, p.proconfig, p.prosrc,
               pg_catalog.pg_get_userbyid(p.proowner), p.proacl IS NULL,
               {HOLD_ARGUMENTS}
          FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
          JOIN pg_catalog.pg_language l ON l.oid = p.prolang
         WHERE n.nspname = 'kalillac' AND p.proname IN ({_names((GUARD, HOLD_NAME))})"""):
        functions.setdefault(row[0], []).append(dict(zip(
            ("name", "arguments", "result", "language", "volatility", "strict", "leakproof", "parallel", "kind",
             "definer", "config", "digest", "owner", "acl_null", "hold_arguments"),
            (*row[:11], hashlib.sha256(row[11].encode()).hexdigest(), *row[12:]))))
    facts["functions"] = functions
    grantee = "CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee) END"
    facts["function_acl"] = rows(f"""
        SELECT p.proname, {grantee}, pg_catalog.pg_get_userbyid(x.grantor), x.privilege_type, x.is_grantable,
               pg_catalog.pg_get_userbyid(p.proowner)
          FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
         CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) x
         WHERE n.nspname = 'kalillac'""")
    facts["relation_acl"] = rows(f"""
        SELECT c.relname, '', {grantee}, pg_catalog.pg_get_userbyid(x.grantor), x.privilege_type, x.is_grantable,
               pg_catalog.pg_get_userbyid(c.relowner)
          FROM pg_catalog.pg_class c {_NS} CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) x
        UNION ALL
        SELECT c.relname, a.attname, {grantee}, pg_catalog.pg_get_userbyid(x.grantor), x.privilege_type,
               x.is_grantable, pg_catalog.pg_get_userbyid(c.relowner)
          FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid {_NS}
         CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) x
         WHERE a.attnum > 0 AND NOT a.attisdropped""")
    facts["schema_acl"] = rows(f"""
        SELECT {grantee}, pg_catalog.pg_get_userbyid(x.grantor), x.privilege_type, x.is_grantable
          FROM pg_catalog.pg_namespace n CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) x
         WHERE n.nspname = 'kalillac'""")
    facts["triggers"] = rows(f"""
        SELECT t.tgname, tn.nspname, c.relname, t.tgenabled::text, pg_catalog.pg_get_triggerdef(t.oid, false),
               COALESCE(p.proname = '{GUARD}' AND pn.nspname = 'kalillac', false)
          FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
          JOIN pg_catalog.pg_namespace tn ON tn.oid = c.relnamespace
          LEFT JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
          LEFT JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace
         WHERE NOT t.tgisinternal
           AND (t.tgname = '{GUARD_TRIGGER}' OR (p.proname = '{GUARD}' AND pn.nspname = 'kalillac'))""")
    # Isolation of every role named in the audit table's or the hold routine's ACL (the administration
    # candidates): no login or elevated attribute and no membership in any role, as 0032 requires.
    facts["roles"] = {r[0]: r[1] for r in rows(f"""
        SELECT r.rolname,
               NOT (r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
                    OR r.rolbypassrls)
               AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member = r.oid)
          FROM pg_catalog.pg_roles r
         WHERE r.oid IN (SELECT x.grantee FROM pg_catalog.pg_class c {_NS}
                          CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) x
                          WHERE c.relname = 'admin_audit_events'
                         UNION
                         SELECT x.grantee FROM pg_catalog.pg_proc p
                           JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                          CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) x
                          WHERE n.nspname = 'kalillac' AND p.proname = '{HOLD_NAME}')""")}
    return facts


# --- diagnostics ------------------------------------------------------------------------------------------
# Every mismatch the judges find is recorded as a detail: dot-separated tokens drawn only from vocabulary() (the
# expectation's own reviewed names and the fixed aspect words below), never a name or value read from the database.
# A judge reports every mismatch it can see, not only the first; the states, and so the classification, are
# exactly what they were without the details: they only say why a component is not what it must be.

ASPECTS = frozenset({
    # components and subjects
    "base", "c0030", "c0031", "c0032", "c0034", "audit_actions", "admin", "runtime", "column", "constraint", "index",
    "table", "schema", "function",
    # aspects of a relation, column, constraint, index or routine
    "missing", "unexpected", "relkind", "owner", "type", "not_null", "default", "identity", "generated",
    "column_unexpected", "constraint_unexpected", "index_unexpected", "kind", "definition", "count", "result",
    "language", "volatility", "strict", "leakproof", "parallel", "definer", "config", "acl_default", "arguments",
    "acl_entries", "body", "name", "enabled", "with_original_admin_grants",
    # grants and roles
    "public", "column_grant", "grant_option", "grantor", "no_grantee", "grantees", "privileges", "unexpected_grantee",
    "grant_missing", "grant_unexpected", "role_not_isolated", "grantee_differs", "not_app_role",
    "select", "insert", "update", "delete", "usage", "execute", "truncate", "references", "trigger",
})
# The fixed reason codes (Fingerprint.reasons).
REASONS = frozenset({
    "unsupported_database", "base_schema_unrecognized", "case_kinds_unrecognized", "guard_function_unrecognized",
    "guard_trigger_unrecognized", "guard_body_unrecognized", "closure_columns_unrecognized",
    "finance_controls_unrecognized", "support_tables_unrecognized", "hold_function_unrecognized",
    "checkout_fence_unrecognized", "audit_actions_unrecognized", "admin_grants_unrecognized",
    "admin_role_not_isolated", "runtime_grants_unrecognized", "revision_unreadable", "audit_table_inconsistent",
    "terminal_objects_out_of_place", "revision_ahead_of_objects", "commercial_objects_not_in_order",
    "objects_ahead_of_revision", "corrected_0030_with_original_0032",
    *(f"{name}_unknown" for name in ("c0030", "c0031", "c0032", "audit_actions", "c0034", "admin_grants")),
})
STATES = frozenset({ABSENT, ORIGINAL, CORRECTED, TERMINAL, PRESENT, UNKNOWN, COMPLETE, NONE, EARLY, ACTIONS_0032,
                    ACTIONS_0033})
CLASSIFICATIONS = frozenset({HEAD, TERMINAL_PREDECESSOR, CORRECTED_0032, CORRECTED_PARTIAL, BEFORE_COMMERCIAL,
                             ORIGINAL_0032, ORIGINAL_PARTIAL, EARLY_ADMIN_GRANTS, STUB_ONLY, UNSUPPORTED_MIXED,
                             UNKNOWN_STATE})
COMPONENTS = ("c0030", "c0031", "c0032", "audit_actions", "c0034", "admin_grants")
DETAIL_LIMIT = 200          # At most this many details in one diagnostic line; the rest are counted.
UNLISTED = "unlisted"


@lru_cache(maxsize=None)
def vocabulary() -> frozenset:
    """Every token a detail may contain: the aspect words and the names the expectation itself reviews."""
    m34 = migration(FENCE_REVISION)
    names = set(ASPECTS) | set(BASE_TABLES) | set(FINANCE_TABLES) | set(SUPPORT_TABLES)
    names |= {SCHEMA, GUARD, GUARD_TRIGGER, HOLD_NAME, KIND_CHECK, ACTION_CHECK, RESERVATION_FK, RESERVATION_INDEX,
              m34.DEADLINE, m34.ESCALATION, m34.ESCALATION_CHECK, "finance_reservations", "account_id"}
    names |= {name for name, _kind in CLOSURE_COLUMNS}
    for table in COLUMNS:
        names |= set(COLUMNS[table]) | set(CONSTRAINTS[table]) | set(INDEXES[table])
    for entry in corrected_admin_grants(True) | original_admin_grants():
        names |= {part.lower() for part in entry}
    return frozenset(names)


def listed(detail: str) -> bool:
    """Whether a detail consists only of vocabulary tokens."""
    return isinstance(detail, str) and all(token in vocabulary() for token in detail.split("."))


class _Notes:
    """The reasons and details one judgement collects (in order, each once)."""

    def __init__(self):
        self.reasons: list[str] = []
        self.details: list[str] = []

    def reason(self, code: str) -> None:
        self.reasons.append(code)

    def detail(self, *parts: str) -> None:
        self.details.append(".".join(part if part in vocabulary() else UNLISTED for part in parts))


def diagnostic(found: Fingerprint, limit: int = DETAIL_LIMIT) -> str:
    """One line describing a fingerprint from the fixed vocabularies alone: the classification, the recorded
    revision when it is one of this release's, every component's state, every reason and up to `limit` details.
    Anything outside the vocabularies is printed as `unlisted`: no role, constraint or column name read from the
    database, no row, URL or credential can appear."""
    def word(value, allowed):
        return value if isinstance(value, str) and value in allowed else UNLISTED
    revisions = {path.stem for path in VERSIONS.glob("[0-9]*.py")}
    revision = "none" if found.revision is None else word(found.revision, revisions)
    states = ",".join(f"{name}:{word(getattr(found, name), STATES)}" for name in COMPONENTS)
    reasons = ",".join(dict.fromkeys(word(code, REASONS) for code in found.reasons)) or "none"
    details = list(dict.fromkeys(code if listed(code) else UNLISTED for code in found.details))
    line = (f"classification={word(found.classification, CLASSIFICATIONS)} revision={revision} states={states}"
            f" reasons={reasons} details={','.join(details[:limit]) or 'none'}")
    return line + (f" details_omitted={len(details) - limit}" if len(details) > limit else "")


# --- judging the components -------------------------------------------------------------------------------

COLUMN_ASPECTS = ("type", "not_null", "default", "identity", "generated")


def _function_mismatches(fn, keeper, *, trigger) -> list:
    """The aspects in which a routine differs from the reviewed shape (empty: exactly the shape)."""
    expected = (("result", "trigger" if trigger else "text"), ("language", "plpgsql"), ("volatility", "v"),
                ("strict", False), ("leakproof", False), ("parallel", "u"), ("kind", "f"), ("definer", True),
                ("owner", keeper), ("acl_null", False))
    wrong = [("acl_default" if name == "acl_null" else name) for name, value in expected
             if (fn[name] is not value if isinstance(value, bool) else fn[name] != value)]
    if list(fn["config"] or []) != GUARD_CONFIG:
        wrong.append("config")
    if not (fn["arguments"] == "" if trigger else fn["hold_arguments"] is True):
        wrong.append("arguments")
    return wrong


def _function_shape(fn, keeper, *, trigger) -> bool:
    return not _function_mismatches(fn, keeper, trigger=trigger)


def _acl_entries(facts, proname):
    """(grantee, grantor, privilege, grantable) of a kalillac routine's ACL."""
    return [row[1:5] for row in facts["function_acl"] if row[0] == proname]


def _column_exact(actual, expected) -> bool:
    return actual is not None and actual == (*expected, "")


def _column_details(notes, component, table, name, actual, expected) -> None:
    """Details of a column that is not exactly `expected` (a full catalog tuple, or None for absent)."""
    if actual is None:
        notes.detail(component, table, "column", name, "missing")
    elif expected is None:
        notes.detail(component, table, "column", name, "unexpected")
    else:
        for aspect, got, want in zip(COLUMN_ASPECTS, actual, expected):
            if got != want:
                notes.detail(component, table, "column", name, aspect)


def _constraint_details(notes, component, table, name, actual, expected, *reviewed) -> bool:
    """Whether a constraint is exactly (kind, definition) `expected`, or one of its other `reviewed` renderings;
    its details when not."""
    if actual == expected or actual in reviewed:
        return True
    aspect = "missing" if actual is None else "kind" if actual[0] != expected[0] else "definition"
    notes.detail(component, table, "constraint", name, aspect)
    return False


def _tables_exact(facts, tables, keeper, notes, component) -> bool:
    exact = True
    for table in tables:
        relation = facts["relations"].get(table)
        if relation != ("r", keeper):
            exact = False
            notes.detail(component, table, "missing" if relation is None
                         else "relkind" if relation[0] != "r" else "owner")
            if relation is None:
                continue
        columns = {name: value for (owner, name), value in facts["columns"].items() if owner == table}
        expected = COLUMNS[table]
        for name, shape in expected.items():
            if not _column_exact(columns.get(name), shape):
                exact = False
                _column_details(notes, component, table, name, columns.get(name), (*shape, ""))
        if set(columns) - set(expected):
            exact = False
            notes.detail(component, table, "column_unexpected")
        constraints = {name: kind for name, (kind, _definition) in facts["constraints"].get(table, {}).items()}
        for name, kind in CONSTRAINTS[table].items():
            if constraints.get(name) != kind:
                exact = False
                notes.detail(component, table, "constraint", name, "missing" if name not in constraints else "kind")
        if set(constraints) - set(CONSTRAINTS[table]):
            exact = False
            notes.detail(component, table, "constraint_unexpected")
        indexes = facts["indexes"].get(table, set())
        for name in sorted(INDEXES[table] - indexes):
            notes.detail(component, table, "index", name, "missing")
        if indexes - INDEXES[table]:
            notes.detail(component, table, "index_unexpected")
        exact &= indexes == INDEXES[table]
    return exact


def _runtime(facts, expected, keeper, admin, notes, component):
    """(ok, role): the one non-owner, non-administration grantee of these tables holds exactly `expected`
    ({table: {privilege}}), table-level, granted by the owner without grant option; no PUBLIC entry."""
    held, proper = {}, True
    for table, column, grantee, grantor, privilege, grantable, owner in facts["relation_acl"]:
        if table not in expected or grantee in (keeper, admin):
            continue
        wrong = [aspect for aspect, bad in (("public", grantee == "PUBLIC"), ("column_grant", bool(column)),
                                            ("grant_option", bool(grantable)), ("grantor", grantor != owner)) if bad]
        for aspect in wrong:
            notes.detail(component, "runtime", table, aspect)
        if wrong:
            proper = False            # refused below; the privilege still counts, so only what is wrong is named
            if grantee == "PUBLIC":
                continue
        held.setdefault(grantee, {}).setdefault(table, set()).add(privilege)
    wanted = {table: set(privileges) for table, privileges in expected.items() if privileges}
    if not wanted:
        if held:
            notes.detail(component, "runtime", "unexpected_grantee")
        return proper and not held, None
    if len(held) != 1:
        notes.detail(component, "runtime", "no_grantee" if not held else "grantees")
        return False, None
    role, privileges = next(iter(held.items()))
    for table in sorted(set(wanted) | set(privileges)):
        if privileges.get(table, set()) != wanted.get(table, set()):
            notes.detail(component, "runtime", table, "privileges")
    if privileges != wanted or not proper:
        return False, None
    return True, role


def _privileges(spec: str) -> set:
    return {part.strip() for part in spec.split(",")}


def _admin(facts, keeper, fenced, notes):
    """(state, role, isolated) of the administration role: the one non-owner grantee of the audit table or
    the hold routine, and everything it holds in schema kalillac (judged with 0034's columns when `fenced`)."""
    candidates = {row[2] for row in facts["relation_acl"] if row[0] == "admin_audit_events" and row[2] != keeper}
    candidates |= {grantee for grantee, *_ in _acl_entries(facts, HOLD_NAME) if grantee != keeper}
    if not candidates:
        return NONE, None, None
    if len(candidates) != 1 or "PUBLIC" in candidates:
        notes.reason("admin_grants_unrecognized")
        notes.detail("admin", "public" if "PUBLIC" in candidates else "grantees")
        return UNKNOWN, None, None
    role = next(iter(candidates))
    held, grantors, options = set(), True, False

    def entry(grantor, owner, grantable):
        nonlocal grantors, options
        grantors &= grantor == owner
        options |= bool(grantable)
    for table, column, grantee, grantor, privilege, grantable, owner in facts["relation_acl"]:
        if grantee == role:
            entry(grantor, owner, grantable)
            held.add(("column", table, column, privilege) if column else ("table", table, privilege))
    for grantee, grantor, privilege, grantable in facts["schema_acl"]:
        if grantee == role:
            entry(grantor, facts["schema_owner"], grantable)
            held.add(("schema", SCHEMA, privilege))
    for proname, grantee, grantor, privilege, grantable, owner in facts["function_acl"]:
        if grantee == role:
            entry(grantor, owner, grantable)
            held.add(("function", proname, privilege))
    valid = grantors and not options
    if not grantors:
        notes.detail("admin", "grantor")
    if options:
        notes.detail("admin", "grant_option")
    isolated = facts["roles"].get(role)
    held, state = frozenset(held), UNKNOWN
    if valid:
        if held == original_admin_grants():
            state = ORIGINAL
        elif held == corrected_admin_grants(fenced):
            state = CORRECTED
        elif held in incomplete_admin_grants(fenced):
            state = EARLY
    if state in (EARLY, CORRECTED) and isolated is not True:
        notes.reason("admin_role_not_isolated")
        notes.detail("admin", "role_not_isolated")
        state = UNKNOWN
    elif state == UNKNOWN:
        notes.reason("admin_grants_unrecognized")
        if isolated is not True:
            notes.detail("admin", "role_not_isolated")
        reviewed = corrected_admin_grants(fenced)
        for missing in sorted(reviewed - held):
            notes.detail("admin", "grant_missing", *(part.lower() for part in missing))
        if held - reviewed:
            notes.detail("admin", "grant_unexpected")
    return state, role, isolated


def _c0030(facts, keeper, notes) -> str:
    m30 = migration("0030_commercial_billing_closure")
    functions = facts["functions"].get(GUARD, [])
    columns = [facts["columns"].get(("account_billing", name)) for name, _ in CLOSURE_COLUMNS]
    kinds = facts["constraints"].get("billing_cases", {}).get(KIND_CHECK)
    if not functions and not facts["triggers"] and columns == [None] * len(columns) \
            and kinds in [("c", check) for check in any_checks("kind", m30.KINDS_BEFORE)]:
        return ABSENT
    known = True
    if not _constraint_details(notes, "c0030", "billing_cases", KIND_CHECK, kinds,
                               *(("c", check) for check in any_checks("kind", m30.KINDS))):
        notes.reason("case_kinds_unrecognized")
        known = False
    shape = ["missing"] if not functions else ["count"] if len(functions) != 1 else _function_mismatches(
        functions[0], keeper, trigger=True)
    if not all(grantee == keeper and grantor == keeper and not grantable
               for grantee, grantor, _privilege, grantable in _acl_entries(facts, GUARD)):
        shape.append("acl_entries")
    if shape:
        notes.reason("guard_function_unrecognized")
        for aspect in shape:
            notes.detail("c0030", "function", GUARD, aspect)
        known = False
    reviewed = (GUARD_TRIGGER, SCHEMA, "account_security_events", "O", m30.TRIGGER_DEFINITION, True)
    triggers = [tuple(t) for t in facts["triggers"]]
    if triggers != [reviewed]:
        notes.reason("guard_trigger_unrecognized")
        if len(triggers) != 1:
            notes.detail("c0030", "trigger", GUARD_TRIGGER, "missing" if not triggers else "count")
        else:
            for aspect, got, want in zip(("name", "schema", "table", "enabled", "definition", "function"),
                                         triggers[0], reviewed):
                if got != want:
                    notes.detail("c0030", "trigger", GUARD_TRIGGER, aspect)
        known = False
    state = None
    if len(functions) == 1:
        state = {digest: name for name, digest in guard_digests().items()}.get(functions[0]["digest"])
        if state is None:
            notes.reason("guard_body_unrecognized")
            notes.detail("c0030", "function", GUARD, "body")
            known = False
    absent = [None] * len(columns)
    present = [(kind, False, False, "", "") for _name, kind in CLOSURE_COLUMNS]
    acceptable = (absent, present) if state is None else (absent,) if state == ORIGINAL else (present,)
    if columns not in acceptable:
        notes.reason("closure_columns_unrecognized")
        for (name, _kind), got, want in zip(CLOSURE_COLUMNS, columns, acceptable[-1]):
            if got != want:
                _column_details(notes, "c0030", "account_billing", name, got, want)
        known = False
    return state if known else UNKNOWN


def _c0031(facts, keeper, admin_role, notes):
    m31 = migration("0031_finance_spending_controls")
    parts = [table in facts["relations"] for table in FINANCE_TABLES]
    parts += [("finance_reservations", "account_id") in facts["columns"],
              RESERVATION_FK in facts["constraints"].get("finance_reservations", {}),
              RESERVATION_INDEX in facts["indexes"].get("finance_reservations", set())]
    if not any(parts):
        return ABSENT, None
    expected = {table: _privileges(spec) for table, spec in m31.GRANTS.items()}
    ok, role = _runtime(facts, expected, keeper, admin_role, notes, "c0031")
    exact = _tables_exact(facts, FINANCE_TABLES, keeper, notes, "c0031")
    column = facts["columns"].get(("finance_reservations", "account_id"))
    if column != ("uuid", False, False, "", ""):
        _column_details(notes, "c0031", "finance_reservations", "account_id", column, ("uuid", False, False, "", ""))
        exact = False
    fk = facts["constraints"].get("finance_reservations", {}).get(RESERVATION_FK)
    if fk is None or fk[0] != "f":
        notes.detail("c0031", "finance_reservations", "constraint", RESERVATION_FK, "missing" if fk is None else "kind")
        exact = False
    if RESERVATION_INDEX not in facts["indexes"].get("finance_reservations", set()):
        notes.detail("c0031", "finance_reservations", "index", RESERVATION_INDEX, "missing")
        exact = False
    if exact and ok:
        return PRESENT, role
    notes.reason("finance_controls_unrecognized")
    return UNKNOWN, None


def _c0032(facts, keeper, admin, notes):
    hold = facts["functions"].get(HOLD_NAME, [])
    if not any(table in facts["relations"] for table in SUPPORT_TABLES) and not hold:
        return ABSENT, None
    m32 = migration("0032_commercial_support_admin")
    expected = {table: set() for table in SUPPORT_TABLES}
    expected.update({table: _privileges(spec) for table, spec in m32.RUNTIME_GRANTS})
    ok, role = _runtime(facts, expected, keeper, admin[1], notes, "c0032")
    tables = _tables_exact(facts, SUPPORT_TABLES, keeper, notes, "c0032") and ok
    if not tables:
        notes.reason("support_tables_unrecognized")
    shape = []
    if hold:
        shape = ["count"] if len(hold) != 1 else _function_mismatches(hold[0], keeper, trigger=False)
        if len(hold) == 1 and hold[0]["digest"] != HOLD_SOURCE_SHA256:
            shape.append("body")
        if not all(grantee in (keeper, admin[1]) and grantor == keeper and privilege == "EXECUTE" and not grantable
                   for grantee, grantor, privilege, grantable in _acl_entries(facts, HOLD_NAME)):
            shape.append("acl_entries")
        if shape:
            notes.reason("hold_function_unrecognized")
            for aspect in shape:
                notes.detail("c0032", "function", HOLD_NAME, aspect)
    if not tables:
        return UNKNOWN, None
    if not hold:
        if admin[0] not in (NONE, ORIGINAL):
            notes.detail("c0032", "function", HOLD_NAME, "missing")
            return UNKNOWN, role
        return ORIGINAL, role
    if shape:
        return UNKNOWN, None
    if admin[0] == ORIGINAL:
        notes.detail("c0032", "function", HOLD_NAME, "with_original_admin_grants")
    return (CORRECTED if admin[0] in (NONE, EARLY, CORRECTED) else UNKNOWN), role


def fence_check(render=any_check) -> str:
    """PostgreSQL's rendering of 0034's escalation check (`x IS NULL OR x IN (...)`), its IN-list rendered by
    `render` (any_check: as the migration adds it)."""
    m34 = migration(FENCE_REVISION)
    inner = render(m34.ESCALATION, m34.ESCALATIONS)[len("CHECK ("):-1]
    return f"CHECK ((({m34.ESCALATION} IS NULL) OR {inner}))"


def fence_checks() -> tuple:
    """Each reviewed rendering of 0034's escalation check: as built, as restored."""
    return fence_check(any_check), fence_check(any_check_restored)


def _c0034(facts, notes) -> str:
    m34 = migration(FENCE_REVISION)
    columns = [facts["columns"].get(("account_billing", name)) for name in (m34.DEADLINE, m34.ESCALATION)]
    check = facts["constraints"].get("account_billing", {}).get(m34.ESCALATION_CHECK)
    if columns == [None, None] and check is None:
        return ABSENT
    present = True
    for name, got, want in zip((m34.DEADLINE, m34.ESCALATION), columns,
                               ((TIMESTAMPTZ, False, False, "", ""), ("character varying(40)", False, False, "", ""))):
        if got != want:
            _column_details(notes, "c0034", "account_billing", name, got, want)
            present = False
    present &= _constraint_details(notes, "c0034", "account_billing", m34.ESCALATION_CHECK, check,
                                   *(("c", reviewed) for reviewed in fence_checks()))
    if present:
        return PRESENT
    notes.reason("checkout_fence_unrecognized")
    return UNKNOWN


def _actions(facts, notes) -> str:
    if "admin_audit_events" not in facts["relations"]:
        return ABSENT
    check = facts["constraints"].get("admin_audit_events", {}).get(ACTION_CHECK)
    for state, name in ((ACTIONS_0032, "0032_commercial_support_admin"),
                        (ACTIONS_0033, "0033_commercial_closure_terminal")):
        if check in [("c", reviewed) for reviewed in any_checks("action", migration(name).ACTIONS)]:
            return state
    notes.reason("audit_actions_unrecognized")
    _constraint_details(notes, "audit_actions", "admin_audit_events", ACTION_CHECK, check,
                        *(("c", reviewed) for reviewed in any_checks(
                            "action", migration("0033_commercial_closure_terminal").ACTIONS)))
    return UNKNOWN


# --- combining them ---------------------------------------------------------------------------------------

def classify(revisions, c0030, c0031, c0032, audit_actions, admin_grants, c0034=ABSENT):
    """(classification, reasons, installed revision) for component states and the recorded revisions."""
    if len(revisions) != 1:
        return UNKNOWN_STATE, ("revision_unreadable",), None
    revision = revisions[0]
    states = {"c0030": c0030, "c0031": c0031, "c0032": c0032, "audit_actions": audit_actions,
              "c0034": c0034, "admin_grants": admin_grants}
    unknown = tuple(f"{name}_unknown" for name, state in states.items() if state == UNKNOWN)
    if unknown:
        return UNKNOWN_STATE, unknown, None
    if (c0032 == ABSENT) != (audit_actions == ABSENT):
        return UNSUPPORTED_MIXED, ("audit_table_inconsistent",), None
    if c0030 in (TERMINAL, COMPLETE) or audit_actions == ACTIONS_0033 or c0034 != ABSENT:
        def at_least(target):
            return (revision in TERMINAL_REVISIONS
                    and TERMINAL_REVISIONS.index(revision) >= TERMINAL_REVISIONS.index(target))
        fenced = at_least(FENCE_REVISION)
        guard = COMPLETE if at_least(GUARD_REVISION) else TERMINAL
        if (c0030, c0031, c0032, audit_actions) == (guard, PRESENT, CORRECTED, ACTIONS_0033) \
                and revision in TERMINAL_REVISIONS and (c0034 == PRESENT) == fenced:
            if admin_grants == EARLY:
                return EARLY_ADMIN_GRANTS, (), revision
            return (HEAD if revision == HEAD_REVISION else TERMINAL_PREDECESSOR), (), revision
        return UNSUPPORTED_MIXED, ("terminal_objects_out_of_place",), None
    if revision in TERMINAL_REVISIONS:
        return UNSUPPORTED_MIXED, ("revision_ahead_of_objects",), None
    prefixes = {(False, False, False): BEFORE_REVISION, (True, False, False): COMMERCIAL_REVISIONS[0],
                (True, True, False): COMMERCIAL_REVISIONS[1], (True, True, True): COMMERCIAL_REVISIONS[2]}
    installed = prefixes.get((c0030 != ABSENT, c0031 != ABSENT, c0032 != ABSENT))
    if installed is None:
        return UNSUPPORTED_MIXED, ("commercial_objects_not_in_order",), None
    order = (BEFORE_REVISION,) + COMMERCIAL_REVISIONS
    if revision not in COMMERCIAL_REVISIONS:
        if installed == BEFORE_REVISION:
            return BEFORE_COMMERCIAL, (), revision
        return UNSUPPORTED_MIXED, ("objects_ahead_of_revision",), None
    if order.index(revision) < order.index(installed):
        return UNSUPPORTED_MIXED, ("objects_ahead_of_revision",), None
    if installed == BEFORE_REVISION:
        return STUB_ONLY, (), installed
    if c0030 == ORIGINAL or c0032 == ORIGINAL:
        if c0030 == CORRECTED:
            # The corrected 0030 never shipped beside the original 0032.
            return UNSUPPORTED_MIXED, ("corrected_0030_with_original_0032",), None
        return (ORIGINAL_0032 if installed == revision == COMMERCIAL_REVISIONS[2] else ORIGINAL_PARTIAL), (), installed
    if revision != installed:
        # The corrected definitions never shipped beside the placeholder revisions.
        return UNSUPPORTED_MIXED, ("revision_ahead_of_objects",), None
    if installed == COMMERCIAL_REVISIONS[2]:
        return (EARLY_ADMIN_GRANTS if admin_grants == EARLY else CORRECTED_0032), (), installed
    return CORRECTED_PARTIAL, (), installed


def fingerprint(db, revisions, app_role: str | None = None) -> Fingerprint:
    """Judge the installed commercial catalog in the caller's transaction (catalog reads only; sets a local
    search_path of pg_catalog, pg_temp for the rest of that transaction). `revisions` are the recorded
    alembic revisions; `app_role`, when given, must be the runtime grantee."""
    revisions = list(revisions)
    rows = _runner(db)
    if rows is None:
        return _unknown(revisions[0] if len(revisions) == 1 else None, "unsupported_database")
    return judge(_facts(rows), revisions, app_role)


def judge(facts, revisions, app_role: str | None = None) -> Fingerprint:
    """The fingerprint of catalog facts as _facts() reads them (no database: the judgement alone)."""
    revisions = list(revisions)
    revision = revisions[0] if len(revisions) == 1 else None
    notes = _Notes()
    keeper = facts["relations"].get("users", (None, None))[1]
    if keeper is None or any(facts["relations"].get(t, (None, None))[1] != keeper for t in BASE_TABLES):
        for table in BASE_TABLES:
            relation = facts["relations"].get(table)
            if relation is None:
                notes.detail("base", table, "missing")
            elif keeper is not None and relation[1] != keeper:
                notes.detail("base", table, "owner")
        return _unknown(revision, "base_schema_unrecognized", notes.details)
    c0030 = _c0030(facts, keeper, notes)
    c0034 = _c0034(facts, notes)
    admin = _admin(facts, keeper, c0034 == PRESENT, notes)
    c0031, runtime31 = _c0031(facts, keeper, admin[1], notes)
    c0032, runtime32 = _c0032(facts, keeper, admin, notes)
    actions = _actions(facts, notes)
    runtime = runtime31 or runtime32
    if runtime31 and runtime32 and runtime31 != runtime32:
        notes.reason("runtime_grants_unrecognized")
        notes.detail("runtime", "grantee_differs")
        c0032 = UNKNOWN
    if app_role and runtime and runtime != app_role:
        notes.reason("runtime_grants_unrecognized")
        notes.detail("runtime", "not_app_role")
        c0032 = UNKNOWN
    classification, combined, installed = classify(revisions, c0030, c0031, c0032, actions, admin[0], c0034)
    return Fingerprint(revision, c0030, c0031, c0032, actions, c0034, admin[0], admin[1], admin[2], runtime,
                       classification, installed, tuple(dict.fromkeys(notes.reasons + list(combined))),
                       tuple(dict.fromkeys(notes.details)))


def _unknown(revision, reason, details=()) -> Fingerprint:
    return Fingerprint(revision, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, None, None, None,
                       UNKNOWN_STATE, None, (reason,), tuple(dict.fromkeys(details)))

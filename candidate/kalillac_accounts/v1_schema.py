"""V1 account-security schema states and the application-startup authority gate.

Read-only. Three states are distinguished on PostgreSQL:

- legacy: no 0012 object exists; the 0011 catalog remains authoritative;
- prepared: every 0012 object matches the exact PostgreSQL definitions below
  (permanent tables, columns, constraints and indexes, not merely names), the
  0011 guards and triggers match their trusted definitions, no other writer
  and no view or rule bridge into protected state exists in any schema,
  neither the runtime role R nor the registration role A can reach
  owner authority or any V1 write, and the latch reads 'prepared';
- active: the same exact objects with the latch reading 'active'.

Anything partial, altered or more privileged is refused, never repaired.

Three prepared catalogs are accepted, each exactly:

- 0012 alone, with 0011's identity guard (v1);
- 0012 with 0013's private session-revocation authority (V1-02B): revocation
  v1 owned by the NOLOGIN executor role E and executable only by the NOLOGIN
  service role S, E's 0013 grants, schema USAGE for both, the operator's
  single owner->E SET edge and identity guard v1;
- that with 0014 (V1-02C): private session issuance, revocation v2 (revoke-all
  advances the epoch), E's 0014 grants and identity guard v2 (the forward
  epoch transition).

Revocation, issuance, grants and guard versions are paired; anything mixed
or partial is refused. S and E are named by mandatory settings; before 0013
they may be absent, or present with nothing but that edge.

Qualifying an active latch also requires the complete private-authority
catalog (recovery and the application's exposure), which later reviewed
slices define, so application startup with V1 enabled refuses in every
state. Nothing here grants, migrates, writes or activates.
"""
from __future__ import annotations

LEGACY, PREPARED, ACTIVE = "legacy", "prepared", "active"

TABLES = ("account_outbox", "account_security_activation", "account_security_admission",
          "account_security_admission_aggregate", "account_security_events")

_TS, _TS_RING = "timestamp with time zone", "timestamp with time zone[]"
# (format_type, NOT NULL); no V1 table column has a default.
COLUMNS = {
    "account_outbox": {"operation_id": ("uuid", True), "task_type": ("character varying(32)", True),
                       "user_id": ("uuid", True), "created_at": (_TS, True)},
    "account_security_activation": {
        "singleton_id": ("smallint", True), "schema_version": ("smallint", True),
        "database_instance_id": ("uuid", True), "state": ("character varying(16)", True),
        "prepared_at": (_TS, True), "authority_version": ("smallint", False), "activation_id": ("uuid", False),
        "deployment_id": ("character varying(64)", False), "release_sha": ("character varying(40)", False),
        "activated_at": (_TS, False)},
    "account_security_admission": {"entry_slot": ("smallint", True), "user_id": ("uuid", True),
                                   "manual_charges": (_TS_RING, True), "recovery_charges": (_TS_RING, True),
                                   "last_seen_at": (_TS, True)},
    "account_security_admission_aggregate": {"admission_class": ("character varying(16)", True),
                                             "charges": (_TS_RING, True), "last_seen_at": (_TS, True)},
    "account_security_events": {"operation_id": ("uuid", True), "user_id": ("uuid", True),
                                "event_type": ("character varying(32)", True), "occurred_at": (_TS, True)},
}
# users additions: (format_type, NOT NULL, default expression)
USER_COLUMNS = {"deletion_requested_at": (_TS, False, None), "password_reset_required": ("boolean", True, "false")}


def _ring(column, bound):
    return (f"\nCASE\n    WHEN (cardinality({column}) = 0) THEN true\n"
            f"    WHEN ((array_ndims({column}) = 1) AND (array_lower({column}, 1) = 1) AND (cardinality({column}) <= {bound}))"
            f" THEN (array_position({column}, NULL::timestamp with time zone) IS NULL)\n    ELSE false\nEND")


def _among(column, values):
    """`column IN (values)` on a character varying column, as the migration that adds it renders."""
    return (f"CHECK ((({column})::text = ANY ((ARRAY["
            + ", ".join(f"'{v}'::character varying" for v in values) + "])::text[])))")


def _among_restored(column, values):
    """The same check after pg_dump and pg_restore (hosted run 47585051942). pg_dump writes _among's text; parsing
    it again, PostgreSQL applies the explicit `::text[]` of an ARRAY[...] to each element instead, so the identical
    restriction (the same column compared as text with the same values, in the same order) renders this way.
    Reviewed as equivalent; no other rendering is."""
    return (f"CHECK ((({column})::text = ANY (ARRAY["
            + ", ".join(f"('{v}'::character varying)::text" for v in values) + "])))")


def _in_list(column, values):
    """An IN-list check's spec: its kind, then each reviewed rendering (as built, as restored)."""
    return "c", _among(column, values), _among_restored(column, values)


# PostgreSQL 16 renderings, as pinned for the registration catalog.
CONSTRAINTS = {
    "account_outbox": {
        "ck_account_outbox_task_type": _in_list("task_type", ("notification", "reconciliation")),
        "fk_account_outbox_operation_account": ("f", "FOREIGN KEY (operation_id, user_id) REFERENCES"
                                                     " kalillac.account_security_events(operation_id, user_id)"),
        "pk_account_outbox": ("p", "PRIMARY KEY (operation_id, task_type)")},
    "account_security_activation": {
        "ck_account_security_activation_singleton": ("c", "CHECK (((singleton_id = 1) AND (schema_version = 1)))"),
        "ck_account_security_activation_state": ("c",
            "CHECK (((((state)::text = 'prepared'::text) AND (authority_version IS NULL) AND (activation_id IS NULL)"
            " AND (deployment_id IS NULL) AND (release_sha IS NULL) AND (activated_at IS NULL)) OR"
            " (((state)::text = 'active'::text) AND (authority_version IS NOT NULL) AND (authority_version >= 1)"
            " AND (activation_id IS NOT NULL) AND (deployment_id IS NOT NULL)"
            " AND ((deployment_id)::text ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'::text)"
            " AND (release_sha IS NOT NULL) AND ((release_sha)::text ~ '^[0-9a-f]{40}$'::text)"
            " AND (activated_at IS NOT NULL) AND (activated_at >= prepared_at))))"),
        "fk_account_security_activation_database_instance": ("f", "FOREIGN KEY (database_instance_id) REFERENCES"
            " kalillac.account_registration_activation(database_instance_id)"),
        "pk_account_security_activation": ("p", "PRIMARY KEY (singleton_id)"),
        "uq_account_security_activation_activation_id": ("u", "UNIQUE (activation_id)"),
        "uq_account_security_activation_database_instance_id": ("u", "UNIQUE (database_instance_id)")},
    "account_security_admission": {
        "ck_account_security_admission_rings": ("c", "CHECK ((" + _ring("manual_charges", 6) + " AND"
                                                     + _ring("recovery_charges", 6) + "))"),
        "ck_account_security_admission_slot": ("c", "CHECK (((entry_slot >= 0) AND (entry_slot <= 4095)))"),
        "fk_account_security_admission_user": ("f", "FOREIGN KEY (user_id) REFERENCES kalillac.users(id)"),
        "pk_account_security_admission": ("p", "PRIMARY KEY (entry_slot)"),
        "uq_account_security_admission_user": ("u", "UNIQUE (user_id)")},
    "account_security_admission_aggregate": {
        "ck_account_security_admission_aggregate_class": _in_list("admission_class", ("manual", "recovery")),
        "ck_account_security_admission_aggregate_ring": ("c", "CHECK (" + _ring("charges", 60) + ")"),
        "pk_account_security_admission_aggregate": ("p", "PRIMARY KEY (admission_class)")},
    "account_security_events": {
        "ck_account_security_events_type": _in_list("event_type", ("session_revoke_others", "session_revoke_all",
                                                                    "password_reset")),
        "fk_account_security_events_user": ("f", "FOREIGN KEY (user_id) REFERENCES kalillac.users(id)"),
        "pk_account_security_events": ("p", "PRIMARY KEY (operation_id)"),
        "uq_account_security_events_operation_account": ("u", "UNIQUE (operation_id, user_id)")},
}
# The index a foreign key resolves through; key constraints use their own.
REFERENCED = {"fk_account_outbox_operation_account": "uq_account_security_events_operation_account",
              "fk_account_security_activation_database_instance":
                  "uq_account_registration_activation_database_instance_id",
              "fk_account_security_admission_user": "pk_users", "fk_account_security_events_user": "pk_users"}
# (table, unique, primary, key columns in order). Every index is a permanent,
# valid, ready, immediate btree with default operator classes and ordering and
# no expression, predicate, INCLUDE column or exclusion semantics.
INDEXES = {
    "pk_account_outbox": ("account_outbox", True, True, ("operation_id", "task_type")),
    "pk_account_security_activation": ("account_security_activation", True, True, ("singleton_id",)),
    "uq_account_security_activation_activation_id": ("account_security_activation", True, False, ("activation_id",)),
    "uq_account_security_activation_database_instance_id": ("account_security_activation", True, False,
                                                            ("database_instance_id",)),
    "pk_account_security_admission": ("account_security_admission", True, True, ("entry_slot",)),
    "uq_account_security_admission_user": ("account_security_admission", True, False, ("user_id",)),
    "pk_account_security_admission_aggregate": ("account_security_admission_aggregate", True, True,
                                                ("admission_class",)),
    "ix_account_security_events_user": ("account_security_events", False, False, ("user_id",)),
    "pk_account_security_events": ("account_security_events", True, True, ("operation_id",)),
    "uq_account_security_events_operation_account": ("account_security_events", True, False,
                                                     ("operation_id", "user_id")),
}
# Table and column rights that would let a principal read or write V1 state.
TABLE_RIGHTS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_RIGHTS = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
# Rights that change V1 state (TRIGGER can attach code that does).
WRITE_RIGHTS = ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER")

# The 0011 inventory stays exact: 0012 adds no function, trigger or rule.
FUNCTIONS = {"registration_control_lock", "registration_intent_lifecycle_guard",
             "registration_user_insert_guard", "registration_user_identity_guard"}
TRIGGERS = {"trg_registration_intent_lifecycle", "trg_users_registration_provenance",
            "trg_users_registration_identity"}
# The reviewed SECURITY DEFINER guards, by exact signature.
REVIEWED_GUARDS = ("kalillac.registration_control_lock(boolean)", "kalillac.registration_intent_lifecycle_guard()",
                   "kalillac.registration_user_insert_guard()", "kalillac.registration_user_identity_guard()")

# 0013: the private session-revocation authority, PostgreSQL 16 renderings.
REVOCATION_FUNCTION = "v1_revoke_sessions"
REVOCATION_SIGNATURE = "kalillac.v1_revoke_sessions(uuid,uuid,text,text)"
# (identity arguments, result, language, volatility, SECURITY DEFINER,
# LEAKPROOF, STRICT, parallel, kind, configuration, cost, rows)
REVOCATION_DEFINITION = ("p_operation_id uuid, p_session_id uuid, p_token_hash text, p_scope text",
                         "TABLE(outcome text, retry_after_seconds integer, replayed boolean)", "plpgsql", "v",
                         True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
# SHA-256 of the exact body (prosrc) installed by 0013.
REVOCATION_SOURCE_SHA256 = "3dfe00d672e179ca8cf4fbfdb91e4ac29dbc24009f96da94fbea3063771fabb6"
EXECUTOR_TABLE_GRANTS = {"account_security_events": ("SELECT", "INSERT"),
                         "account_security_admission": ("SELECT", "INSERT", "UPDATE"),
                         "account_security_admission_aggregate": ("SELECT", "INSERT", "UPDATE")}
EXECUTOR_COLUMN_GRANTS = {("users", "SELECT"): ("id", "is_active", "quarantined_at", "deletion_requested_at",
                                                "sessions_valid_after"),
                          ("users", "UPDATE"): ("updated_at",),
                          ("account_sessions", "SELECT"): ("id", "user_id", "token_hash", "created_at", "expires_at",
                                                           "revoked_at"),
                          ("account_sessions", "UPDATE"): ("revoked_at",)}

# 0014: private session issuance and the session epoch (V1-02C).
ISSUANCE_FUNCTION = "v1_issue_session"
ISSUANCE_SIGNATURE = "kalillac.v1_issue_session(uuid,text,uuid,text,integer)"
ISSUANCE_DEFINITION = ("p_session_id uuid, p_token_hash text, p_user_id uuid, p_verified_password_hash text,"
                       " p_lifetime_days integer",
                       "TABLE(outcome text, issued_at timestamp with time zone, valid_until timestamp with time zone,"
                       " replayed boolean)", "plpgsql", "v", True, False, False, "u", "f",
                       ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
# SHA-256 of the exact bodies 0014 installs: issuance, and revocation v2.
ISSUANCE_SOURCE_SHA256 = "cca6306a02017d127e70f04d00950a4b2183ebc39c5d18a391ce8c3f94068422"
REVOCATION_SOURCE_SHA256_V2 = "ab212c400fc29b5a5236d4535ce1afee2aa0281db1e3d9891eb75e75309121e8"
# E's column grants after 0014; its table grants are unchanged.
EXECUTOR_COLUMN_GRANTS_V2 = {("users", "SELECT"): ("id", "password_hash", "is_active", "email_verified_at",
                                                   "quarantined_at", "deletion_requested_at", "password_reset_required",
                                                   "sessions_valid_after"),
                             ("users", "UPDATE"): ("updated_at", "sessions_valid_after"),
                             ("account_sessions", "SELECT"): ("id", "user_id", "token_hash", "created_at",
                                                              "expires_at", "revoked_at"),
                             ("account_sessions", "INSERT"): ("id", "user_id", "token_hash", "created_at",
                                                              "expires_at"),
                             ("account_sessions", "UPDATE"): ("revoked_at",)}

# 0018: the private sign-out authority (V1-02D). E's grants are unchanged.
END_SESSION_FUNCTION = "v1_end_session"
END_SESSION_SIGNATURE = "kalillac.v1_end_session(uuid,text)"
END_SESSION_DEFINITION = ("p_session_id uuid, p_token_hash text", "TABLE(outcome text)", "plpgsql", "v",
                          True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
END_SESSION_SOURCE_SHA256 = "aebef4fe34fc886c5119c2b0461aab49bd21921a53adb8472da5b80054008d8a"

# 0019: the private password-reset authority (V1-02D). E gains UPDATE on the two users columns a
# reset writes, and the reset-token columns it reads and consumes.
RESET_PASSWORD_FUNCTION = "v1_reset_password"
RESET_PASSWORD_SIGNATURE = "kalillac.v1_reset_password(uuid,text,text)"
RESET_PASSWORD_DEFINITION = ("p_operation_id uuid, p_token_hash text, p_new_password_hash text",
                             "TABLE(outcome text, retry_after_seconds integer, replayed boolean)", "plpgsql", "v",
                             True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
RESET_PASSWORD_SOURCE_SHA256 = "c4a4fa77b346d0015f51d35a6e39e5e3799adcede9fd7a232ca12e7358ab0dac"
EXECUTOR_COLUMN_GRANTS_V3 = {**EXECUTOR_COLUMN_GRANTS_V2,
                             ("users", "UPDATE"): ("updated_at", "sessions_valid_after", "password_hash",
                                                   "password_reset_required"),
                             ("account_recovery_tokens", "SELECT"): ("id", "user_id", "purpose", "token_hash",
                                                                     "expires_at", "consumed_at"),
                             ("account_recovery_tokens", "UPDATE"): ("consumed_at",)}

# 0020: the private password-change authority (V1-02D). E's grants are unchanged; the audit event
# types gain 'password_change', so the event-type constraint is compared against this list once the
# function is installed.
CHANGE_PASSWORD_FUNCTION = "v1_change_password"
CHANGE_PASSWORD_SIGNATURE = "kalillac.v1_change_password(uuid,uuid,text,text,text)"
CHANGE_PASSWORD_DEFINITION = ("p_operation_id uuid, p_session_id uuid, p_token_hash text, p_verified_password_hash text,"
                              " p_new_password_hash text",
                              "TABLE(outcome text, retry_after_seconds integer, replayed boolean)", "plpgsql", "v",
                              True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
CHANGE_PASSWORD_SOURCE_SHA256 = "c5ba098f557793c78cadeddcef450665261cdcbc0bdadc1fd84f38e287ad1fd6"
EVENT_TYPES = ("session_revoke_others", "session_revoke_all", "password_reset")

# 0021: the registration activation guard. Not SECURITY DEFINER; owned by the schema owner and
# executable by nobody else; compared exactly when present (above 0020 only).
ACTIVATION_GUARD_FUNCTION = "registration_activation_guard"
ACTIVATION_GUARD_TRIGGER = "trg_registration_activation_zero_legacy"
# PostgreSQL's rendering of the trigger from its timing on (the name is compared separately).
ACTIVATION_GUARD_TRIGGER_DEFINITION = "BEFORE UPDATE ON kalillac.account_registration_activation FOR EACH ROW EXECUTE FUNCTION kalillac.registration_activation_guard()"
ACTIVATION_GUARD_SOURCE_SHA256 = "615353e86bb5b3ade30de5a9f1f488e3ada398ea832ead0a50cb54f3d4903fd4"
EVENT_TYPES_V2 = EVENT_TYPES + ("password_change",)

# 0030: the billing closure guard (policy and reviewed body: kalillac_billing.closure). Its trigger fires on
# the V1 event table, so its catalog comparison lives here, with the other V1 table names.
BILLING_GUARD_TABLE = "account_security_events"
# PostgreSQL's rendering of the trigger from its timing on (the name is compared separately).
BILLING_GUARD_TRIGGER_DEFINITION = ("BEFORE INSERT ON kalillac.account_security_events FOR EACH ROW EXECUTE FUNCTION"
                                    " kalillac.commercial_billing_closure_guard()")

# 0022: quarantine and reinstatement, executable only by the operator role P (never S). Identity guard v3.
QUARANTINE_FUNCTION, REINSTATE_FUNCTION = "v1_quarantine", "v1_reinstate"
QUARANTINE_SIGNATURE, REINSTATE_SIGNATURE = "kalillac.v1_quarantine(uuid,uuid)", "kalillac.v1_reinstate(uuid,uuid)"
OPERATOR_DEFINITION = ("p_operation_id uuid, p_user_id uuid", "TABLE(outcome text, replayed boolean)", "plpgsql", "v",
                       True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
QUARANTINE_SOURCE_SHA256 = "a92c5ddc56ba4893ea22f3e0d1bb7aef5985a6b40885c47b333b6cebfb71d81d"
REINSTATE_SOURCE_SHA256 = "eec4fcb3b4e8bd80389662365efbfbf02c522559cf1a8fc265388aed28a001bf"
EVENT_TYPES_V3 = EVENT_TYPES_V2 + ("account_quarantine", "account_reinstate")
EXECUTOR_COLUMN_GRANTS_V4 = {**EXECUTOR_COLUMN_GRANTS_V3,
                             ("users", "UPDATE"): EXECUTOR_COLUMN_GRANTS_V3[("users", "UPDATE")] + ("quarantined_at",)}

# 0023: deletion requests. The operator's, for any account, executable only by P; the customer's own,
# proven by the exact original session and a just-verified password, executable only by S. Both share
# one audit event type; E gains UPDATE on users.deletion_requested_at. Identity guard v3 is unchanged.
DELETION_REQUEST_FUNCTION, OWN_DELETION_FUNCTION = "v1_request_deletion", "v1_request_own_deletion"
DELETION_REQUEST_SIGNATURE = "kalillac.v1_request_deletion(uuid,uuid)"
OWN_DELETION_SIGNATURE = "kalillac.v1_request_own_deletion(uuid,uuid,text,text)"
OWN_DELETION_DEFINITION = ("p_operation_id uuid, p_session_id uuid, p_token_hash text, p_verified_password_hash text",
                           "TABLE(outcome text, retry_after_seconds integer, replayed boolean)", "plpgsql", "v",
                           True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
DELETION_REQUEST_SOURCE_SHA256 = "4035c4ea49ba5616a57a4dfed1f8757c2e5e1c7fead9033183ae49b93b4991cd"
OWN_DELETION_SOURCE_SHA256 = "f8eb94330fe3a7c560cd906bdf5515e84d3a15c6a1ff7795b2ec001d481ad403"
EVENT_TYPES_V4 = EVENT_TYPES_V3 + ("account_deletion_request",)
EXECUTOR_COLUMN_GRANTS_V5 = {**EXECUTOR_COLUMN_GRANTS_V4,
                             ("users", "UPDATE"): EXECUTOR_COLUMN_GRANTS_V4[("users", "UPDATE")]
                             + ("deletion_requested_at",)}

# 0024: reset-token issuance and the credential read path, both executable only by S. E gains SELECT
# (email) on users and INSERT on the reset token's own columns. No event type; guard v3 unchanged.
ISSUE_RESET_FUNCTION, CREDENTIAL_FUNCTION = "v1_issue_reset_token", "v1_credential"
ISSUE_RESET_SIGNATURE = "kalillac.v1_issue_reset_token(uuid,text,text)"
CREDENTIAL_SIGNATURE = "kalillac.v1_credential(text)"
ISSUE_RESET_DEFINITION = ("p_token_id uuid, p_email text, p_token_hash text", "TABLE(outcome text)", "plpgsql", "v",
                          True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
CREDENTIAL_DEFINITION = ("p_email text", "TABLE(account_id uuid, stored_hash text)", "plpgsql", "v",
                         True, False, False, "u", "f", ["search_path=pg_catalog, pg_temp"], 100.0, 1000.0)
ISSUE_RESET_SOURCE_SHA256 = "84b5a4cf6d85753fec67036e68ea64a3514754edb5ed385a483dd57e55e1702a"
CREDENTIAL_SOURCE_SHA256 = "1e0ad2fe3451984e162e6a6f0205c6b2aca6fc0434ffaf72cd12ba7dbb45575a"
RESET_TOKEN_INSERT_COLUMNS = ("id", "user_id", "purpose", "token_hash", "created_at", "expires_at")
EXECUTOR_COLUMN_GRANTS_V6 = {**EXECUTOR_COLUMN_GRANTS_V5,
                             ("users", "SELECT"): EXECUTOR_COLUMN_GRANTS_V5[("users", "SELECT")] + ("email",),
                             ("account_recovery_tokens", "INSERT"): RESET_TOKEN_INSERT_COLUMNS}


# 0025: the inert row-lock anchor (E1 prerequisite); no grant. E1a later gives R UPDATE on it alone.
ROW_LOCK_ANCHOR_CONSTRAINT = "ck_users_row_lock_anchor_null"


class V1SchemaRefused(RuntimeError):
    """A fixed, non-secret refusal reason. With inconsistent_schema, details names every unmet requirement found,
    as fixed identifiers from the classifier's own vocabulary (mismatches() renders them): never a name or a value
    the database holds."""

    def __init__(self, reason: str, details=()):
        super().__init__(reason)
        self.reason = reason
        self.details = tuple(details)


def _rows(session, sql, **params):
    from sqlalchemy import text
    return session.execute(text(sql), params).all()


# ---- diagnostics -------------------------------------------------------------------------------------------------
# classify() judges every requirement even after one is unmet, so a refusal names all of them together. It decides
# nothing differently: any unmet requirement is inconsistent_schema, as before, and a refusal for another reason
# keeps that reason only when every requirement judged before it was met (as when the first unmet one stopped
# everything). The reads after the first unmet requirement follow a savepoint that is rolled back before the
# refusal, so one that errors on an inconsistent catalog leaves the caller's transaction as a fail-fast refusal did.
_NOTES = __import__("contextvars").ContextVar("kalillac_v1_schema_notes", default=None)
_SAVEPOINT = "kalillac_v1_diagnosis"
DETAIL_LIMIT = 60
ROLE_KINDS = ("service", "executor", "operator")
ROLE_ATTRIBUTES = ("inherit", "superuser", "createdb", "createrole", "replication", "bypassrls")
CATALOGS = ("pg_namespace", "pg_proc", "pg_class", "pg_database", "pg_type", "pg_default_acl", "pg_auth_members",
            "pg_tablespace", "pg_largeobject_metadata", "pg_foreign_server", "pg_foreign_data_wrapper",
            "pg_parameter_acl", "pg_subscription", "pg_event_trigger", "pg_policy")
DEPENDENCY_TYPES = {"o": "owner", "a": "acl", "r": "policy", "i": "initial_acl", "t": "tablespace"}
# registration_startup.effective_privileges: the boundary check that refused (RegistrationUnavailable.check).
REGISTRATION_CHECKS = (
    "roles_missing", "registration_attributes", "runtime_attributes", "registration_not_login",
    "registration_inherits", "owner_login", "memberships", "schema_create", "definer_functions", "table_rights",
    "column_rights", "guards_count", "guard_definition", "guard_execute", "table_read_delete",
    "registration_table_rights", "runtime_users_select", "foreign_servers", "credential_catalogs",
    "server_file_functions", "function_grant_option", "table_grant_option", "security_definitions")
WORDS = frozenset({
    "aborted", "schema", "tables", "user_columns", "authorities", "order", "pairs", "latch", "rows",
    "active_before_head", "anchor", "before_head", "column", "check", "identity_guard", "count", "version",
    "runtime_grants", "invalid", "tables_disagree", "latch_pairing", "catalog", "relations", "owners", "kind",
    "columns", "constraints", "index", "index_unexpected", "spending_hold", "billing_guard", "activation_guard",
    "triggers", "functions", "missing", "unexpected", "rules", "event_triggers", "attributes", "owner", "acl",
    "signature", "body", "trigger", "bridges", "definers", "settings", "runtime_role", "table_grants", "authority",
    "receipt", "owner_setting", "roles_distinct", "registration_boundary", "error", "reach", "rights",
    "sequences", "owned_objects", "owned_database", "default_privileges", "principals", "distinct", "early",
    "login", "membership", "dependencies", "function", "definition", "dependency_missing",
    "dependency_unexpected", "this_database", "other_database", "grant_missing", "grant_unexpected", "table",
    "users", "account_sessions", "account_recovery_tokens", *ROLE_KINDS, *ROLE_ATTRIBUTES, *CATALOGS, *DEPENDENCY_TYPES.values(), *REGISTRATION_CHECKS})


@__import__("functools").lru_cache(maxsize=1)
def vocabulary():
    """Every part a detail may have: the fixed words and the expectation's own table, column, index, function and
    trigger names (lower-case identifiers all)."""
    from kalillac_billing.closure import GUARD_FUNCTION, GUARD_TRIGGER
    from kalillac_db.admin_privileges import HOLD_NAME
    return frozenset(WORDS | set(TABLES) | set(USER_COLUMNS) | set(INDEXES) | set(FUNCTIONS) | set(TRIGGERS) | {
        REVOCATION_FUNCTION, ISSUANCE_FUNCTION, END_SESSION_FUNCTION, RESET_PASSWORD_FUNCTION,
        CHANGE_PASSWORD_FUNCTION, QUARANTINE_FUNCTION, REINSTATE_FUNCTION, DELETION_REQUEST_FUNCTION,
        OWN_DELETION_FUNCTION, ISSUE_RESET_FUNCTION, CREDENTIAL_FUNCTION, ACTIVATION_GUARD_FUNCTION,
        ACTIVATION_GUARD_TRIGGER, GUARD_FUNCTION, GUARD_TRIGGER, HOLD_NAME})


def _detail(*parts):
    words = vocabulary()
    return ".".join(part if isinstance(part, str) and part in words else "unlisted" for part in parts)


def listed(detail):
    """Whether a detail is made of the vocabulary's parts alone."""
    words = vocabulary()
    return isinstance(detail, str) and all(part in words for part in detail.split("."))


def mismatches(refused, limit=DETAIL_LIMIT):
    """A refusal's details for an operator: every unmet requirement, comma-separated, at most limit of them, each
    part a vocabulary word (anything else is shown as `unlisted`); `none` when it names none."""
    words = vocabulary()
    details = list(dict.fromkeys(
        ".".join(part if part in words else "unlisted" for part in detail.split(".")) if isinstance(detail, str)
        else "unlisted" for detail in getattr(refused, "details", ())))
    shown = ",".join(details[:limit]) or "none"
    return shown + (f" (+{len(details) - limit} more)" if len(details) > limit else "")


class _Notes:
    """The unmet requirements of one classify() run, in order."""

    def __init__(self, session):
        self.session, self.failed, self.savepoint = session, [], False

    def fail(self, detail):
        if detail in self.failed:
            return
        self.failed.append(detail)
        if len(self.failed) == 1:
            from sqlalchemy import text
            try:
                self.session.execute(text("SAVEPOINT " + _SAVEPOINT))
            except Exception:
                raise V1SchemaRefused("inconsistent_schema", self.failed) from None   # judged no further
            self.savepoint = True

    def close(self):
        if self.savepoint:
            from sqlalchemy import text
            try:
                self.session.execute(text("ROLLBACK TO SAVEPOINT " + _SAVEPOINT))
                self.session.execute(text("RELEASE SAVEPOINT " + _SAVEPOINT))
            except Exception:
                pass


def _require(condition, *detail):
    """An exact requirement, named by detail (vocabulary parts). Unmet: recorded while classify() runs, which goes on
    judging; refused at once otherwise."""
    if condition:
        return
    notes = _NOTES.get()
    if notes is None:
        raise V1SchemaRefused("inconsistent_schema", (_detail(*detail),))
    notes.fail(_detail(*detail))


def _refusal(*detail):
    """An unmet requirement after which nothing further can be read: the refusal, with everything found so far."""
    notes = _NOTES.get()
    return V1SchemaRefused("inconsistent_schema", dict.fromkeys((*(notes.failed if notes else ()), _detail(*detail))))


def _expected_constraint(name, kind, *definitions):
    """Every reviewed form of one constraint: one per reviewed rendering, all else identical."""
    index = name if kind in "pu" else REFERENCED.get(name)
    return tuple((kind, definition, (True, False, False, kind != "c"), index, "kalillac" if index else None)
                 for definition in definitions)


def _judge_constraints(constraints, expected):
    """Every constraint on, or referencing, a V1 table ({table: {name: (kind, definition, flags, index, schema)}})
    is one reviewed form of its expected spec, and no other constraint exists: one requirement per table."""
    wanted_constraints = {table: {name: _expected_constraint(name, *spec) for name, spec in specs.items()}
                          for table, specs in expected.items()}
    for table in sorted(set(constraints) | set(wanted_constraints)):
        found, wanted = constraints.get(table, {}), wanted_constraints.get(table, {})
        _require(set(found) == set(wanted) and all(found[name] in wanted[name] for name in wanted),
                 "catalog", table, "constraints")


def _expected_index(table, unique, primary, keys):
    return (table, unique, primary, "btree", list(keys), len(keys), len(keys), True, True,
            True, True, True, True, False, False, "p", f"ON kalillac.{table} USING btree ({', '.join(keys)})")


def classify(session) -> str:
    """Classify a fresh transaction's database; raises V1SchemaRefused. Every requirement is judged, and a refusal
    for unmet ones names them all (V1SchemaRefused.details); what is accepted or refused is exactly as before."""
    notes = _Notes(session)
    token = _NOTES.set(notes)
    try:
        state = _classify(session)
        if notes.failed:
            raise V1SchemaRefused("inconsistent_schema", notes.failed)
        return state
    except V1SchemaRefused as refused:
        if not notes.failed or refused.details == tuple(notes.failed):
            raise
        raise V1SchemaRefused("inconsistent_schema", dict.fromkeys((*notes.failed, *refused.details))) from None
    except Exception:
        if not notes.failed:
            raise
        raise V1SchemaRefused("inconsistent_schema", (*notes.failed, "aborted")) from None
    finally:
        _NOTES.reset(token)
        notes.close()


def _classify(session) -> str:
    from sqlalchemy import text
    if session.get_bind().dialect.name != "postgresql":
        raise V1SchemaRefused("unsupported_database")
    session.execute(text("SET LOCAL search_path=pg_catalog,pg_temp"))
    tables = {r[0] for r in _rows(session, """SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='kalillac' AND c.relname=ANY(:t)""", t=list(TABLES))}
    added = {r[0]: tuple(r[1:]) for r in _rows(session, """SELECT a.attname,format_type(a.atttypid,a.atttypmod),
        a.attnotnull,pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a LEFT JOIN pg_attrdef d
        ON d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE a.attrelid='kalillac.users'::regclass
        AND a.attnum>0 AND NOT a.attisdropped AND a.attname=ANY(:c)""", c=list(USER_COLUMNS))}
    if not tables and not added:
        return LEGACY
    _require(tables == set(TABLES), "schema", "tables")
    _require(added == USER_COLUMNS, "schema", "user_columns")
    if tables != set(TABLES):
        raise _refusal("schema", "tables")          # nothing further can be read
    roles = _security_roles()
    installed = {r[0] for r in _rows(session, """SELECT p.proname FROM pg_proc p JOIN pg_namespace n
        ON n.oid=p.pronamespace WHERE n.nspname='kalillac' AND p.proname=ANY(:f)""",
        f=[REVOCATION_FUNCTION, ISSUANCE_FUNCTION, END_SESSION_FUNCTION, RESET_PASSWORD_FUNCTION,
           CHANGE_PASSWORD_FUNCTION, QUARANTINE_FUNCTION, REINSTATE_FUNCTION, DELETION_REQUEST_FUNCTION,
           OWN_DELETION_FUNCTION, ISSUE_RESET_FUNCTION, CREDENTIAL_FUNCTION])}
    revocation, issuance = REVOCATION_FUNCTION in installed, ISSUANCE_FUNCTION in installed
    ending, resetting = END_SESSION_FUNCTION in installed, RESET_PASSWORD_FUNCTION in installed
    changing = CHANGE_PASSWORD_FUNCTION in installed
    quarantining = QUARANTINE_FUNCTION in installed
    deleting = DELETION_REQUEST_FUNCTION in installed
    crediting = ISSUE_RESET_FUNCTION in installed
    _require((revocation or not issuance) and (issuance or not ending) and (ending or not resetting)
             and (resetting or not changing) and (changing or not quarantining) and (quarantining or not deleting)
             and (deleting or not crediting), "authorities", "order")
    _require((CREDENTIAL_FUNCTION in installed) == crediting and (REINSTATE_FUNCTION in installed) == quarantining
             and (OWN_DELETION_FUNCTION in installed) == deleting, "authorities", "pairs")
    owner = _catalog(session, roles, revocation, issuance, ending, resetting, changing, quarantining, deleting,
                     crediting)
    *principals, runtime_state = _authority(session, owner)
    # The latch, when this role may read it. The runtime login can only once E1a granted it (an active
    # latch); a role that cannot read it is checked against the prepared shape and, exactly as before,
    # refused as unreadable only after every catalog check below has passed.
    readable = _rows(session, "SELECT has_table_privilege('kalillac.account_security_activation','SELECT')")[0][0]
    latch = _rows(session, "SELECT state FROM kalillac.account_security_activation") if readable else None
    if latch is not None and (len(latch) != 1 or latch[0][0] not in (PREPARED, ACTIVE)):
        raise _refusal("latch", "rows")
    active = latch is not None and latch[0][0] == ACTIVE
    # Only the transition (E2) activates, and only at this release's head.
    _require(not active or crediting, "latch", "active_before_head")
    _security_principals(session, owner, roles, principals, revocation, issuance, ending, resetting, changing,
                         quarantining, deleting, crediting, active=active)
    anchored = _row_lock_anchor(session)
    _require(crediting or not anchored, "anchor", "before_head")
    # _authority accepted the identity guard as exactly v1 or v2; v2 belongs to 0014 alone.
    from .registration_schema import EPOCH_ADVANCE, QUARANTINE
    guard = _rows(session, """SELECT p.prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='kalillac' AND p.proname='registration_user_identity_guard'""")
    _require(len(guard) == 1, "identity_guard", "count")
    _require(len(guard) != 1 or ((EPOCH_ADVANCE in guard[0][0]) == issuance
                                 and (QUARANTINE in guard[0][0]) == quarantining), "identity_guard", "version")
    if not readable:
        raise V1SchemaRefused("authority_state_unreadable")
    # The runtime login's account grants pair with the latch: prepared with the legacy grants, active
    # only with E1a's final grants, which need the row-lock anchor (0025).
    from . import v1_final_grants as grants
    try:
        tables_state = grants.runtime_account_state(session, principals[0])
    except grants.GrantStateInvalid:
        raise _refusal("runtime_grants", "invalid") from None
    if runtime_state is not None:       # None only once the registration boundary was found unmet
        _require(tables_state == runtime_state, "runtime_grants", "tables_disagree")
        _require(runtime_state == (grants.FINAL if latch[0][0] == ACTIVE else grants.LEGACY),
                 "runtime_grants", "latch_pairing")
        _require(anchored or runtime_state == grants.LEGACY, "runtime_grants", "anchor")
    return latch[0][0]


def _row_lock_anchor(session) -> bool:
    """0025's inert column, exactly, when present: nullable smallint, no default, generation, identity or
    collation, held NULL by exactly one validated immediate CHECK. Grants on it are checked with R's state."""
    found = _rows(session, """SELECT pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull, a.atthasdef,
        a.attidentity::text, a.attgenerated::text, a.attcollation
        FROM pg_attribute a WHERE a.attrelid = 'kalillac.users'::regclass AND a.attname = 'row_lock_anchor'
        AND a.attnum > 0 AND NOT a.attisdropped""")
    if not found:
        return False
    checks = _rows(session, """SELECT c.conname, c.contype::text, c.convalidated, c.condeferrable,
        pg_get_constraintdef(c.oid, false) FROM pg_constraint c
        WHERE c.conrelid = 'kalillac.users'::regclass AND c.conkey @> ARRAY[(SELECT a.attnum FROM pg_attribute a
              WHERE a.attrelid = 'kalillac.users'::regclass AND a.attname = 'row_lock_anchor')]::smallint[]""")
    _require(tuple(found[0]) == ("smallint", False, False, "", "", 0), "anchor", "column")
    _require([tuple(c) for c in checks] == [(ROW_LOCK_ANCHOR_CONSTRAINT, "c", True, False,
                                             "CHECK ((row_lock_anchor IS NULL))")], "anchor", "check")
    return True


def _operator_role():
    """P from its mandatory setting, needed once the operator functions exist."""
    from kalillac_db.migration_roles import v1_security_operator_role
    try:
        return v1_security_operator_role()
    except ValueError:
        raise V1SchemaRefused("authority_roles_unconfigured") from None


def _security_roles():
    """(S, E) from their mandatory settings; there is no default name."""
    from kalillac_db.migration_roles import v1_security_executor_role, v1_security_service_role
    try:
        return v1_security_service_role(), v1_security_executor_role()
    except ValueError:
        raise V1SchemaRefused("authority_roles_unconfigured") from None


def _catalog(session, roles, revocation, issuance, ending=False, resetting=False, changing=False,
             quarantining=False, deleting=False, crediting=False) -> str:
    """Exact definitions of every 0012 object, not names; returns their owner."""
    executor = roles[1]
    # Permanent ordinary tables (never UNLOGGED, temporary, partitioned, typed or
    # inherited), all owned by the users table's owner.
    relations = [tuple(r) for r in _rows(session, """SELECT c.relname,c.relkind::text,c.relpersistence::text,
        c.relispartition,c.reloftype<>0 OR EXISTS(SELECT 1 FROM pg_inherits i WHERE c.oid IN (i.inhrelid,i.inhparent)),
        pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='kalillac' AND c.relname=ANY(:t)""", t=[*TABLES, "users"])]
    owners = {r[5] for r in relations}
    _require(len(relations) == len(TABLES) + 1, "catalog", "relations")
    _require(len(owners) == 1, "catalog", "owners")
    for relation in relations:
        _require(relation[1:5] == ("r", "p", False, False), "catalog", relation[0], "kind")
    # Columns in exact order with no dropped slot, type, nullability, default,
    # identity/generation, collation and no column-level grant.
    columns = {}
    for table, *column in _rows(session, """SELECT c.relname,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod),
        a.attnotnull,pg_get_expr(d.adbin,d.adrelid),a.attidentity::text,a.attgenerated::text,
        CASE WHEN a.attcollation<>0 THEN a.attcollation::regcollation::text END,a.attacl IS NOT NULL
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE n.nspname='kalillac' AND c.relname=ANY(:t) AND a.attnum>0 ORDER BY 1,2""", t=list(TABLES)):
        columns.setdefault(table, []).append(tuple(column))
    wanted_columns = {table: [(number, name, kind, not_null, None, "", "",
                               '"default"' if kind.startswith("character varying") else None, False)
                              for number, (name, (kind, not_null)) in enumerate(spec.items(), 1)]
                      for table, spec in COLUMNS.items()}
    for table in sorted(set(columns) | set(wanted_columns)):
        _require(columns.get(table) == wanted_columns.get(table), "catalog", table, "columns")
    users = {r[0]: tuple(r[1:]) for r in _rows(session, """SELECT a.attname,format_type(a.atttypid,a.atttypmod),
        a.attnotnull,pg_get_expr(d.adbin,d.adrelid),a.attidentity::text,a.attgenerated::text,a.attcollation<>0,
        a.attacl IS NOT NULL FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE a.attrelid='kalillac.users'::regclass AND a.attnum>0 AND NOT a.attisdropped AND a.attname=ANY(:c)""",
        c=list(USER_COLUMNS))}
    # 0013 grants E SELECT on deletion_requested_at, 0014 also on
    # password_reset_required (compared exactly later).
    wanted_users = {name: (*spec, "", "", False, revocation and name == "deletion_requested_at"
                           or issuance and name == "password_reset_required")
                    for name, spec in USER_COLUMNS.items()}
    for name in sorted(set(users) | set(wanted_users)):
        _require(users.get(name) == wanted_users.get(name), "catalog", "users", name)
    # Every primary, unique, foreign and check constraint on, or referencing, a
    # V1 table: exact definition, validated, immediate, and its backing index. An
    # IN-list check has two reviewed renderings (as built, as restored: _in_list).
    constraints = {}
    for table, name, kind, definition, flags, index, index_schema in _rows(session, """SELECT t.relname,c.conname,
        c.contype::text,pg_get_constraintdef(c.oid,false),
        ARRAY[c.convalidated,c.condeferrable,c.condeferred,c.connoinherit],i.relname,ins.nspname
        FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace
        LEFT JOIN pg_class f ON f.oid=c.confrelid LEFT JOIN pg_namespace fn ON fn.oid=f.relnamespace
        LEFT JOIN pg_class i ON i.oid=c.conindid LEFT JOIN pg_namespace ins ON ins.oid=i.relnamespace
        WHERE c.contype<>'n' AND ((n.nspname='kalillac' AND t.relname=ANY(:t))
        OR (fn.nspname='kalillac' AND f.relname=ANY(:t)))""", t=list(TABLES)):
        constraints.setdefault(table, {})[name] = (kind, definition, tuple(flags), index, index_schema)
    expected_constraints = {table: dict(specs) for table, specs in CONSTRAINTS.items()}
    if changing:                      # 0020 widened the audit event types, and 0022 and 0023 again.
        expected_constraints["account_security_events"]["ck_account_security_events_type"] = _in_list(
            "event_type", EVENT_TYPES_V4 if deleting else EVENT_TYPES_V3 if quarantining else EVENT_TYPES_V2)
    _judge_constraints(constraints, expected_constraints)
    # Every index: method, key columns and order, no expression or predicate,
    # validity and readiness, and PostgreSQL's own rendering of the remainder.
    indexes = {}
    for name, *index in _rows(session, """SELECT i.relname,t.relname,x.indisunique,x.indisprimary,a.amname,
        ARRAY(SELECT k.attname::text FROM unnest(x.indkey::int2[]) WITH ORDINALITY u(n,o)
              JOIN pg_attribute k ON k.attrelid=x.indrelid AND k.attnum=u.n ORDER BY u.o),
        x.indnatts,x.indnkeyatts,x.indexprs IS NULL,x.indpred IS NULL,x.indisvalid,x.indisready,x.indislive,
        x.indimmediate,x.indisexclusion,x.indnullsnotdistinct,i.relpersistence::text,
        substr(pg_get_indexdef(i.oid),strpos(pg_get_indexdef(i.oid),' ON ')+1)
        FROM pg_index x JOIN pg_class i ON i.oid=x.indexrelid JOIN pg_class t ON t.oid=x.indrelid
        JOIN pg_am a ON a.oid=i.relam JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE n.nspname='kalillac' AND t.relname=ANY(:t)""", t=list(TABLES)):
        indexes[name] = tuple(index)
    wanted_indexes = {name: _expected_index(*spec) for name, spec in INDEXES.items()}
    for name in sorted(wanted_indexes):
        _require(indexes.get(name) == wanted_indexes[name], "catalog", "index", name)
    _require(set(indexes) <= set(wanted_indexes), "catalog", "index_unexpected")
    # No writer: the trigger/function inventory is exactly 0011's (the trusted
    # definitions are compared in _authority), no rule and no event trigger.
    triggers = {r[0] for r in _rows(session, """SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='kalillac' AND NOT t.tgisinternal""")}
    functions = {r[0] for r in _rows(session, """SELECT p.proname FROM pg_proc p JOIN pg_namespace n
        ON n.oid=p.pronamespace WHERE n.nspname='kalillac'""")}
    rules = _rows(session, """SELECT r.rulename FROM pg_rewrite r JOIN pg_class c ON c.oid=r.ev_class
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='kalillac' AND r.rulename<>'_RETURN'""")
    events = _rows(session, "SELECT evtname FROM pg_event_trigger WHERE evtenabled<>'D'")
    activation_guard = ACTIVATION_GUARD_FUNCTION in functions
    # 0030: the billing closure guard, a reviewed SECURITY DEFINER trigger function owned by the owner and its
    # one trigger on the event table. Present only with the deletion authorities it guards, and then compared
    # exactly (definition, body digest, owner, ACL, trigger rendering); no other trigger or function is added.
    from kalillac_billing.closure import GUARD_FUNCTION, GUARD_SIGNATURE, GUARD_TRIGGER
    from kalillac_db.admin_privileges import HOLD_FUNCTION, HOLD_NAME, hold_function_verified
    billing_guard = GUARD_FUNCTION in functions
    spending_hold = HOLD_NAME in functions
    _require(not spending_hold or hold_function_verified(session), "catalog", "spending_hold")
    _require(not billing_guard or deleting, "catalog", "billing_guard", "order")
    _require(not billing_guard or billing_guard_verified(session), "catalog", "billing_guard")
    _require(changing or not activation_guard, "catalog", "activation_guard", "order")
    wanted_triggers = (TRIGGERS | ({ACTIVATION_GUARD_TRIGGER} if activation_guard else set())
                       | ({GUARD_TRIGGER} if billing_guard else set()))
    wanted_functions = (FUNCTIONS | ({REVOCATION_FUNCTION} if revocation else set())
                        | ({ISSUANCE_FUNCTION} if issuance else set()) | ({END_SESSION_FUNCTION} if ending else set())
                        | ({RESET_PASSWORD_FUNCTION} if resetting else set())
                        | ({CHANGE_PASSWORD_FUNCTION} if changing else set())
                        | ({ACTIVATION_GUARD_FUNCTION} if activation_guard else set())
                        | ({QUARANTINE_FUNCTION, REINSTATE_FUNCTION} if quarantining else set())
                        | ({DELETION_REQUEST_FUNCTION, OWN_DELETION_FUNCTION} if deleting else set())
                        | ({ISSUE_RESET_FUNCTION, CREDENTIAL_FUNCTION} if crediting else set())
                        | ({GUARD_FUNCTION} if billing_guard else set())
                        | ({HOLD_NAME} if spending_hold else set()))
    _require(triggers <= wanted_triggers, "catalog", "triggers", "unexpected")
    _require(wanted_triggers <= triggers, "catalog", "triggers", "missing")
    _require(functions <= wanted_functions, "catalog", "functions", "unexpected")
    _require(wanted_functions <= functions, "catalog", "functions", "missing")
    _require(not rules, "catalog", "rules")
    _require(not events, "catalog", "event_triggers")
    if activation_guard:
        import hashlib
        guard = _rows(session, """SELECT p.prosecdef,p.proconfig,p.prosrc,p.proowner=c.relowner,
            NOT EXISTS (SELECT 1 FROM aclexplode(p.proacl) x WHERE x.grantee<>c.relowner) AND p.proacl IS NOT NULL,
            pg_get_function_identity_arguments(p.oid),pg_get_function_result(p.oid)
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace,
            pg_class c WHERE n.nspname='kalillac' AND p.proname=:f
            AND c.oid='kalillac.account_registration_activation'::regclass""", f=ACTIVATION_GUARD_FUNCTION)
        _require(len(guard) == 1, "catalog", "activation_guard", "count")
        if len(guard) == 1:
            definer, config, source, owned, private, arguments, result = guard[0]
            _require(definer is False and list(config or []) == ["search_path=pg_catalog, pg_temp"],
                     "catalog", "activation_guard", "attributes")
            _require(owned, "catalog", "activation_guard", "owner")
            _require(private, "catalog", "activation_guard", "acl")
            _require(arguments == "" and result == "trigger", "catalog", "activation_guard", "signature")
            _require(hashlib.sha256(source.encode()).hexdigest() == ACTIVATION_GUARD_SOURCE_SHA256,
                     "catalog", "activation_guard", "body")
        bound = _rows(session, """SELECT substr(pg_get_triggerdef(t.oid,false),strpos(pg_get_triggerdef(t.oid,false),' BEFORE ')+1),
            t.tgenabled::text,p.proname,t.tgname
            FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
            WHERE t.tgrelid='kalillac.account_registration_activation'::regclass AND NOT t.tgisinternal""")
        _require([tuple(r) for r in bound] == [(ACTIVATION_GUARD_TRIGGER_DEFINITION, "O", ACTIVATION_GUARD_FUNCTION,
                                                 ACTIVATION_GUARD_TRIGGER)], "catalog", "activation_guard", "trigger")
    # No bridge, in any schema. A view runs with its owner's rights and a rule
    # action with its table owner's, so a view or rule over protected state
    # can hand it to R, A or PUBLIC whatever the tables' own grants say. None is
    # reviewed for V1, so every rewrite (view, materialized view or rule) that
    # depends on a V1 table, on a new users column, or (for rules) on users at
    # all is refused, and so is every rewrite built on such a relation in
    # turn, to any depth. Resolved by OID through pg_depend; no name is
    # interpolated.
    bridges = _rows(session, """SELECT EXISTS (WITH RECURSIVE protected AS (
        SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='kalillac' AND c.relname=ANY(:t)),
      rewrites AS (SELECT r.ev_class,r.rulename,d.refobjid,d.refobjsubid FROM pg_depend d
        JOIN pg_rewrite r ON r.oid=d.objid
        WHERE d.classid='pg_rewrite'::regclass AND d.refclassid='pg_class'::regclass),
      reach(relid) AS (
        SELECT w.ev_class FROM rewrites w WHERE w.refobjid IN (SELECT oid FROM protected)
        OR (w.refobjid='kalillac.users'::regclass AND (w.rulename<>'_RETURN' OR w.refobjsubid IN (
            SELECT a.attnum FROM pg_attribute a WHERE a.attrelid='kalillac.users'::regclass AND a.attname=ANY(:c))))
        UNION SELECT w.ev_class FROM rewrites w JOIN reach ON w.refobjid=reach.relid WHERE w.ev_class<>reach.relid)
      SELECT 1 FROM reach)""", t=list(TABLES), c=list(USER_COLUMNS))[0][0]
    # Nor, in any schema, an unreviewed SECURITY DEFINER function whose owner
    # holds protected authority. It runs with its owner's rights wherever it
    # is called from, and a trigger on any table needs no EXECUTE grant at
    # all, so revoking PUBLIC EXECUTE does not make it safe. Protected
    # authority, all evaluated by PostgreSQL itself (no recursion here; role
    # membership cannot be cyclic):
    # - superuser;
    # - any membership in the owner or pg_write_all_data, direct or multi-hop,
    #   inherited or SET-only. A definer function cannot SET ROLE, so SET-only
    #   is refused conservatively; the migration login's SET membership in the
    #   owner is unaffected because it owns no such function;
    # - an effective (direct, PUBLIC or inherited) write right on a V1 table,
    #   or on a new users column.
    # The four reviewed guards, and the revocation and issuance functions, are
    # excluded by exact signature; their definitions are compared separately
    # (validate_security_definitions, _security_principals).
    definers = _rows(session, """SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        JOIN pg_roles o ON o.oid=p.proowner
        WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema')
        AND p.oid<>ALL(array_remove(ARRAY(SELECT to_regprocedure(g) FROM unnest(CAST(:g AS text[])) g)::oid[],NULL))
        AND (o.rolsuper OR pg_has_role(o.oid,(SELECT relowner FROM pg_class WHERE oid='kalillac.users'::regclass),
                                       'MEMBER')
          OR pg_has_role(o.oid,'pg_write_all_data','MEMBER')
          OR EXISTS (SELECT 1 FROM unnest(CAST(:t AS text[])) t CROSS JOIN unnest(CAST(:w AS text[])) r
                     WHERE has_table_privilege(o.oid,'kalillac.'||t,r)
                     OR (r IN ('INSERT','UPDATE') AND has_any_column_privilege(o.oid,'kalillac.'||t,r)))
          OR EXISTS (SELECT 1 FROM unnest(CAST(:c AS text[])) c CROSS JOIN unnest(ARRAY['INSERT','UPDATE']) r
                     WHERE has_column_privilege(o.oid,'kalillac.users',c,r)))""",
        g=[*REVIEWED_GUARDS, *([GUARD_SIGNATURE] if billing_guard else []),
           *([HOLD_FUNCTION] if spending_hold else []),
           *([REVOCATION_SIGNATURE] if revocation else []),
           *([ISSUANCE_SIGNATURE] if issuance else []), *([END_SESSION_SIGNATURE] if ending else []),
           *([RESET_PASSWORD_SIGNATURE] if resetting else []),
           *([CHANGE_PASSWORD_SIGNATURE] if changing else []),
           *([QUARANTINE_SIGNATURE, REINSTATE_SIGNATURE] if quarantining else []),
           *([DELETION_REQUEST_SIGNATURE, OWN_DELETION_SIGNATURE] if deleting else []),
           *([ISSUE_RESET_SIGNATURE, CREDENTIAL_SIGNATURE] if crediting else [])],
        t=list(TABLES),
        w=list(WRITE_RIGHTS), c=list(USER_COLUMNS))
    _require(not bridges, "catalog", "bridges")
    _require(not definers, "catalog", "definers")
    # Owner-only: no grantee but the owner (and, after 0013, E's exact grants)
    # on any V1 table, and nobody but the owner may insert/update users at
    # table level.
    owner = owners.pop()
    exposed = {tuple(r) for r in _rows(session, """SELECT c.relname,pg_get_userbyid(a.grantee),a.privilege_type,
        a.is_grantable,pg_get_userbyid(a.grantor) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a
        WHERE n.nspname='kalillac' AND (c.relname=ANY(:t) OR (c.relname='users' AND a.privilege_type IN ('INSERT','UPDATE')))
        AND a.grantee<>c.relowner""", t=list(TABLES))}
    expected = ({(table, executor, right, False, owner) for table, rights in EXECUTOR_TABLE_GRANTS.items()
                 for right in rights} if revocation else set())
    # E1a's one read for R (the startup gate reads the latch as R); present exactly while the latch is
    # active, which classify() checks with the runtime login's other grants.
    from kalillac_db.migration_roles import migration_app_role
    try:
        latch_reader = {("account_security_activation", migration_app_role(), "SELECT", False, owner)}
    except ValueError:
        raise _refusal("settings", "runtime_role") from None
    _require(expected <= exposed, "catalog", "table_grants", "missing")
    _require(exposed <= expected | latch_reader, "catalog", "table_grants", "unexpected")
    return owner


def _authority(session, owner) -> None:
    """R, A and PUBLIC hold no owner authority and no V1 right by any route.

    The roles come from the same configuration registration bootstrap uses; A is
    the role 0011 recorded. effective_privileges is the trusted 0011 boundary:
    no superuser, BYPASSRLS, CREATEDB/CREATEROLE or replication attribute, no
    role membership of any kind (direct, multi-hop, inherited or SET-only,
    which includes predefined backup/server-file/program roles), no executable
    SECURITY DEFINER bridge but the reviewed lock, no server-file function, no
    schema CREATE, exact column grants and the canonical guard and trigger
    definitions. The V1 rights below are effective (has_*_privilege), so they
    include PUBLIC and every inherited grant.
    """
    import json
    from kalillac_db.migration_roles import migration_app_role, migration_owner_role, validate_role_name
    from .registration_crypto import RegistrationUnavailable
    from .registration_startup import effective_privileges
    try:
        receipt = json.loads(_rows(session, "SELECT obj_description("
                                            "'kalillac.account_registration_activation'::regclass,'pg_class')")[0][0])
        registration = validate_role_name(receipt["registration_role"], "registration role")
        runtime = migration_app_role()
        configured_owner = migration_owner_role()
    except (ValueError, TypeError, KeyError):
        raise _refusal("authority", "receipt") from None
    _require(configured_owner == owner, "authority", "owner_setting")
    _require(len({registration, runtime, owner}) == 3, "authority", "roles_distinct")
    check = None
    try:
        runtime_state = effective_privileges(session, registration, runtime, owner)
    except (RegistrationUnavailable, ValueError, TypeError, KeyError) as refused:
        # The 0011 boundary stops at its first unmet check, which it names (registration_startup._unavailable).
        check = (getattr(refused, "check", None) or "security_definitions") if isinstance(
            refused, RegistrationUnavailable) else "error"
        runtime_state = None
    _require(check is None, "authority", "registration_boundary", check)
    principals = [runtime, registration, "public"]
    reach = _rows(session, """SELECT 1 FROM unnest(CAST(:p AS text[])) p WHERE pg_has_role(p::name,:o,'MEMBER')
        OR pg_has_role(p::name,:o,'USAGE') OR pg_has_role(p::name,:o,'SET')""", p=principals[:2], o=owner)
    rights = _rows(session, """SELECT 1 FROM unnest(CAST(:p AS text[])) p CROSS JOIN unnest(CAST(:t AS text[])) t
        CROSS JOIN unnest(CAST(:r AS text[])) r WHERE (has_table_privilege(p::name,'kalillac.'||t,r)
        OR (r=ANY(CAST(:c AS text[])) AND has_any_column_privilege(p::name,'kalillac.'||t,r)))
        AND NOT (p=:runtime AND t='account_security_activation' AND r='SELECT')""",
        p=principals, t=list(TABLES), r=list(TABLE_RIGHTS), c=list(COLUMN_RIGHTS), runtime=runtime)
    user_columns = _rows(session, """SELECT 1 FROM unnest(CAST(:p AS text[])) p CROSS JOIN unnest(CAST(:c AS text[])) c
        CROSS JOIN unnest(ARRAY['INSERT','UPDATE','REFERENCES']) r
        WHERE has_column_privilege(p::name,'kalillac.users',c,r)""", p=principals, c=list(USER_COLUMNS))
    sequences = _rows(session, """SELECT 1 FROM pg_class s JOIN pg_namespace n ON n.oid=s.relnamespace
        CROSS JOIN unnest(CAST(:p AS text[])) p WHERE n.nspname='kalillac' AND s.relkind='S'
        AND (has_sequence_privilege(p::name,s.oid,'USAGE') OR has_sequence_privilege(p::name,s.oid,'UPDATE'))""",
        p=principals)
    schema = _rows(session, """SELECT 1 FROM pg_namespace WHERE nspname='kalillac' AND (pg_get_userbyid(nspowner)<>:o
        OR has_schema_privilege('public',oid,'CREATE'))""", o=owner)
    # R or A owning anything in the schema, or the database, would be owner authority.
    owned = _rows(session, """SELECT 1 FROM (SELECT relowner,relnamespace FROM pg_class
        UNION ALL SELECT proowner,pronamespace FROM pg_proc UNION ALL SELECT typowner,typnamespace FROM pg_type) x(o,s)
        JOIN pg_namespace n ON n.oid=x.s WHERE n.nspname='kalillac' AND pg_get_userbyid(x.o)=ANY(:p)""",
        p=principals[:2])
    owned_database = _rows(session, """SELECT 1 FROM pg_database WHERE datname=current_database()
        AND pg_get_userbyid(datdba)=ANY(:p)""", p=principals[:2])
    # Owner default privileges would hand later objects to someone else.
    defaults = _rows(session, """SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a
        WHERE pg_get_userbyid(d.defaclrole)=:o AND a.grantee<>d.defaclrole""", o=owner)
    for name, found in (("reach", reach), ("rights", rights), ("user_columns", user_columns),
                        ("sequences", sequences), ("schema", schema), ("owned_objects", owned),
                        ("owned_database", owned_database), ("default_privileges", defaults)):
        _require(not found, "authority", name)
    return runtime, registration, runtime_state


def _security_principals(session, owner, roles, principals, revocation, issuance, ending=False,
                         resetting=False, changing=False, quarantining=False, deleting=False,
                         crediting=False, active=False) -> None:
    """S and E: exact NOLOGIN attributes, the operator's single owner->E SET
    edge, and no ownership, grant or default privilege but 0013's, or 0014's,
    exact set.

    Before 0013 they may be absent, or present holding nothing but the edge.
    R and A hold no membership at all (_authority), so neither they nor S can
    reach E; only principals that can already SET ROLE to the owner can.
    Ownership and grants are read from pg_shdepend for this database and
    shared objects, then compared exactly per object.
    """
    import hashlib
    service, executor = roles
    operator = _operator_role() if quarantining else None
    roles_checked = [service, executor] + ([operator] if operator else [])
    _require(len({*roles_checked, owner, *principals}) == len(roles_checked) + 3, "principals", "distinct")
    kinds = {service: "service", executor: "executor", **({operator: "operator"} if operator else {})}
    present = {r[0]: tuple(r[1:]) for r in _rows(session, """SELECT rolname,rolcanlogin,rolinherit,rolsuper,
        rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=ANY(:r)""",
        r=roles_checked)}
    if revocation:
        for role in roles_checked:
            _require(role in present, "principals", kinds.get(role), "missing")
    else:
        _require(set(present) <= {service, executor}, "principals", "operator", "early")
    # E is never a login. S and P are NOLOGIN until the transition (E2) gives them their logins, and logins
    # exactly while the latch is active; no other attribute, ever.
    for name, flags in present.items():
        _require(flags[0] == (active and name != executor), "principals", kinds.get(name), "login")
        for attribute, value in zip(ROLE_ATTRIBUTES, flags[1:]):
            _require(value == False, "principals", kinds.get(name), attribute)   # noqa: E712 (exactly false)
    edges = {tuple(r) for r in _rows(session, """SELECT pg_get_userbyid(m.roleid),pg_get_userbyid(m.member),
        m.admin_option,m.inherit_option,m.set_option FROM pg_auth_members m
        WHERE pg_get_userbyid(m.roleid)=ANY(:r) OR pg_get_userbyid(m.member)=ANY(:r)""", r=roles_checked)}
    edge = (executor, owner, False, False, True)
    _require(edge in edges or not revocation, "principals", "executor", "membership", "missing")
    for found in sorted(edges - ({edge} if revocation or executor in present else set()), key=str):
        _require(False, "principals", kinds.get(found[0]) or kinds.get(found[1]), "membership", "unexpected")
    defaults = _rows(session, """SELECT 1 FROM pg_default_acl d WHERE pg_get_userbyid(d.defaclrole)=ANY(:r)
        OR EXISTS (SELECT 1 FROM aclexplode(d.defaclacl) a WHERE pg_get_userbyid(a.grantee)=ANY(:r))""",
        r=roles_checked)
    dependencies = {tuple(r) for r in _rows(session, """SELECT pg_get_userbyid(d.refobjid),d.classid::regclass::text,
        d.objid,d.deptype::text FROM pg_shdepend d WHERE d.refclassid='pg_authid'::regclass
        AND pg_get_userbyid(d.refobjid)=ANY(:r)
        AND d.dbid IN (0,(SELECT oid FROM pg_database WHERE datname=current_database()))""", r=roles_checked)}
    _require(not defaults, "principals", "default_privileges")
    if not revocation:
        for found in sorted(dependencies, key=str):
            _require(False, *_dependency(found, kinds, None, "dependency_unexpected"))
        return
    # The exact functions: definition, body digest, owner E, ACL E and S only.
    expected = {REVOCATION_FUNCTION: (REVOCATION_DEFINITION,
                                      REVOCATION_SOURCE_SHA256_V2 if issuance else REVOCATION_SOURCE_SHA256)}
    if issuance:
        expected[ISSUANCE_FUNCTION] = (ISSUANCE_DEFINITION, ISSUANCE_SOURCE_SHA256)
    if ending:
        expected[END_SESSION_FUNCTION] = (END_SESSION_DEFINITION, END_SESSION_SOURCE_SHA256)
    if resetting:
        expected[RESET_PASSWORD_FUNCTION] = (RESET_PASSWORD_DEFINITION, RESET_PASSWORD_SOURCE_SHA256)
    if changing:
        expected[CHANGE_PASSWORD_FUNCTION] = (CHANGE_PASSWORD_DEFINITION, CHANGE_PASSWORD_SOURCE_SHA256)
    callers = {name: service for name in expected}   # Who may execute each: S, or P for the operator's.
    if quarantining:
        expected[QUARANTINE_FUNCTION] = (OPERATOR_DEFINITION, QUARANTINE_SOURCE_SHA256)
        expected[REINSTATE_FUNCTION] = (OPERATOR_DEFINITION, REINSTATE_SOURCE_SHA256)
        callers.update({QUARANTINE_FUNCTION: operator, REINSTATE_FUNCTION: operator})
    if deleting:
        expected[DELETION_REQUEST_FUNCTION] = (OPERATOR_DEFINITION, DELETION_REQUEST_SOURCE_SHA256)
        expected[OWN_DELETION_FUNCTION] = (OWN_DELETION_DEFINITION, OWN_DELETION_SOURCE_SHA256)
        callers.update({DELETION_REQUEST_FUNCTION: operator, OWN_DELETION_FUNCTION: service})
    if crediting:
        expected[ISSUE_RESET_FUNCTION] = (ISSUE_RESET_DEFINITION, ISSUE_RESET_SOURCE_SHA256)
        expected[CREDENTIAL_FUNCTION] = (CREDENTIAL_DEFINITION, CREDENTIAL_SOURCE_SHA256)
        callers.update({ISSUE_RESET_FUNCTION: service, CREDENTIAL_FUNCTION: service})
    functions = []
    for name, (declared, digest) in expected.items():
        definition = _rows(session, """SELECT p.oid,pg_get_function_identity_arguments(p.oid),
            pg_get_function_result(p.oid),l.lanname,p.provolatile::text,p.prosecdef,p.proleakproof,p.proisstrict,
            p.proparallel::text,p.prokind::text,p.proconfig,p.procost::float8,p.prorows::float8,p.prosrc,
            pg_get_userbyid(p.proowner),
            ARRAY(SELECT ARRAY[pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable::text,
                               pg_get_userbyid(a.grantor)] FROM aclexplode(p.proacl) a ORDER BY 1)
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace JOIN pg_language l ON l.oid=p.prolang
            WHERE n.nspname='kalillac' AND p.proname=:f""", f=name)
        _require(len(definition) == 1, "principals", "function", name, "count")
        if len(definition) != 1:
            continue
        function, *attributes, source, function_owner, acl = definition[0]
        _require(tuple(attributes) == declared, "principals", "function", name, "definition")
        _require(function_owner == executor, "principals", "function", name, "owner")
        _require(hashlib.sha256(source.encode()).hexdigest() == digest, "principals", "function", name, "body")
        _require(sorted(acl) == sorted([[executor, "EXECUTE", "false", executor],
                                        [callers[name], "EXECUTE", "false", executor]]),
                 "principals", "function", name, "acl")
        functions.append((function, callers[name]))
    relations = {r[0]: r[1] for r in _rows(session, """SELECT c.relname,c.oid FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='kalillac' AND c.relname=ANY(:t)""",
        t=["users", "account_sessions", *(["account_recovery_tokens"] if resetting else []),
           *EXECUTOR_TABLE_GRANTS])}
    schema = _rows(session, "SELECT oid FROM pg_namespace WHERE nspname='kalillac'")[0][0]
    expected_dependencies = {(executor, "pg_namespace", schema, "a"), (service, "pg_namespace", schema, "a"),
                             *((executor, "pg_proc", function, "o") for function, _caller in functions),
                             *((caller, "pg_proc", function, "a") for function, caller in functions),
                             *((executor, "pg_class", oid, "a") for oid in relations.values()),
                             *([(operator, "pg_namespace", schema, "a")] if operator else [])}
    # Active only: a CONNECT grant on this database for S and P, when the transition had to make one.
    here = _rows(session, "SELECT oid FROM pg_database WHERE datname=current_database()")[0][0]
    optional = {(role, "pg_database", here, "a") for role in (service, operator) if role and active}
    for found in sorted(expected_dependencies - dependencies, key=str):
        _require(False, *_dependency(found, kinds, here, "dependency_missing"))
    for found in sorted(dependencies - expected_dependencies - optional, key=str):
        _require(False, *_dependency(found, kinds, here, "dependency_unexpected"))
    # Exact grants on those objects: schema USAGE (never CREATE) for both,
    # E's table and column privileges, nothing for S.
    granted = {tuple(r) for r in _rows(session, """SELECT 'schema',NULL::text,pg_get_userbyid(a.grantee),
        a.privilege_type,a.is_grantable,pg_get_userbyid(a.grantor) FROM pg_namespace n
        CROSS JOIN LATERAL aclexplode(n.nspacl) a WHERE n.nspname='kalillac' AND pg_get_userbyid(a.grantee)=ANY(:r)
        UNION ALL SELECT c.relname,NULL,pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable,
        pg_get_userbyid(a.grantor) FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid=ANY(CAST(:o AS oid[])) AND pg_get_userbyid(a.grantee)=ANY(:r)
        UNION ALL SELECT c.relname,t.attname,pg_get_userbyid(a.grantee),a.privilege_type,a.is_grantable,
        pg_get_userbyid(a.grantor) FROM pg_attribute t JOIN pg_class c ON c.oid=t.attrelid
        CROSS JOIN LATERAL aclexplode(t.attacl) a WHERE c.oid=ANY(CAST(:o AS oid[])) AND pg_get_userbyid(a.grantee)=ANY(:r)""",
        r=roles_checked, o=list(relations.values()))}
    columns_granted = (EXECUTOR_COLUMN_GRANTS_V6 if crediting
                       else EXECUTOR_COLUMN_GRANTS_V5 if deleting else EXECUTOR_COLUMN_GRANTS_V4 if quarantining
                       else EXECUTOR_COLUMN_GRANTS_V3 if resetting
                       else EXECUTOR_COLUMN_GRANTS_V2 if issuance else EXECUTOR_COLUMN_GRANTS)
    wanted = {("schema", None, executor, "USAGE", False, owner), ("schema", None, service, "USAGE", False, owner),
              *([("schema", None, operator, "USAGE", False, owner)] if operator else []),
              *((table, None, executor, right, False, owner)
                for table, rights in EXECUTOR_TABLE_GRANTS.items() for right in rights),
              *((table, column, executor, right, False, owner)
                for (table, right), columns in columns_granted.items() for column in columns)}
    for found in sorted(wanted - granted, key=str):
        _require(False, *_grant(found, kinds, "grant_missing"))
    for found in sorted(granted - wanted, key=str):
        _require(False, *_grant(found, kinds, "grant_unexpected"))


def _dependency(found, kinds, here, what):
    """The parts naming one pg_shdepend row of S, E or P: whose, on what kind of object (for a database, this one or
    another one) and how (owner, ACL, ...). Never the object's name or oid."""
    role, catalog, objid, deptype = found
    where = (catalog,) if catalog != "pg_database" or here is None else (
        catalog, "this_database" if objid == here else "other_database")
    return ("principals", kinds.get(role), what, *where, DEPENDENCY_TYPES.get(deptype))


def _grant(found, kinds, what):
    """The parts naming one grant to S, E or P: whose, and on what (the schema, or a table, or a column of it)."""
    relation, column, grantee = found[:3]
    return ("principals", kinds.get(grantee), what,
            *(("schema",) if relation == "schema" else (relation, "column" if column else "table")))


AUTHORITY_VERSION = 1           # The authority catalog this release qualifies: 0013 to 0025 with E1a.
_RELEASE_SHA = __import__("re").compile(r"[0-9a-f]{40}")


def require_qualified_authority(session_factory, environ=None) -> None:
    """Application-startup gate for V1: refuses unless the latch is active and qualified for exactly this
    release. Qualified means the classifier accepted the active catalog (this release's head: every
    authority, guard v3, the row-lock anchor, E1a's final runtime grants, S and P logins) and the latch's
    binding is this database instance (checked by the classifier's foreign key and receipt), this
    deployment (KALILLAC_DEPLOYMENT_ID), this release (KALILLAC_RELEASE_SHA, 40 hex) and this authority
    version. Only the operator transition (E2) activates; startup never changes anything."""
    import os
    from sqlalchemy import text
    env = os.environ if environ is None else environ
    try:
        factory = session_factory()
        if factory is None:
            raise V1SchemaRefused("database_disabled")
        with factory() as session, session.begin():
            if session.get_bind().dialect.name != "postgresql":
                raise V1SchemaRefused("unsupported_database")
            session.execute(text("SET TRANSACTION READ ONLY"))
            session.execute(text("SET LOCAL lock_timeout = '3s'"))
            session.execute(text("SET LOCAL statement_timeout = '3s'"))
            state = classify(session)
            if env.get("KALILLAC_BILLING_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
                if not billing_guard_verified(session):
                    raise V1SchemaRefused("billing_closure_unqualified")
            binding = None
            if state == ACTIVE:
                binding = session.execute(text(
                    "SELECT authority_version, deployment_id, release_sha FROM kalillac.account_security_activation"
                    " WHERE singleton_id = 1")).one()
    except V1SchemaRefused:
        raise
    except Exception:
        raise V1SchemaRefused("state_unreadable") from None
    if state == LEGACY:
        raise V1SchemaRefused("schema_not_prepared")
    if state == PREPARED:
        raise V1SchemaRefused("prepared_inactive")
    release = env.get("KALILLAC_RELEASE_SHA", "")
    deployment = env.get("KALILLAC_DEPLOYMENT_ID", "")
    if (binding is None or binding[0] != AUTHORITY_VERSION or not deployment or binding[1] != deployment
            or not _RELEASE_SHA.fullmatch(release) or binding[2] != release):
        raise V1SchemaRefused("authority_binding_mismatch")


def billing_guard_verified(session) -> bool:
    """True only when exactly the reviewed guard is installed: one function of this name in the kalillac
    schema, a trigger function with no arguments, plpgsql, VOLATILE, not STRICT or LEAKPROOF, PARALLEL
    UNSAFE, SECURITY DEFINER with exactly the fixed search_path, owned by the owner of account_billing,
    users and the event table, an ACL naming nobody but that owner, and the reviewed body; and exactly one
    trigger using it, enabled, with the reviewed rendering on the event table. Catalog reads only, so any
    role (S, P, the runtime login, the owner) can run it inside its own transaction."""
    import hashlib
    from sqlalchemy import text
    from kalillac_billing.closure import GUARD_CONFIG, GUARD_FUNCTION, GUARD_SOURCE_SHA256, GUARD_TRIGGER
    if session.get_bind().dialect.name != "postgresql":
        return False
    functions = session.execute(text("""
        SELECT p.oid, pg_catalog.pg_get_function_identity_arguments(p.oid), pg_catalog.pg_get_function_result(p.oid),
               l.lanname, p.provolatile::text, p.proisstrict, p.proleakproof, p.proparallel::text, p.prokind::text,
               p.prosecdef, p.proconfig, p.prosrc,
               (SELECT pg_catalog.count(*) FROM pg_catalog.pg_class c
                  JOIN pg_catalog.pg_namespace cn ON cn.oid = c.relnamespace
                 WHERE cn.nspname = 'kalillac' AND c.relkind = 'r' AND c.relname IN ('account_billing', 'users', :table)
                   AND c.relowner = p.proowner),
               p.proacl IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM pg_catalog.aclexplode(p.proacl) x WHERE x.grantee <> p.proowner)
          FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
          JOIN pg_catalog.pg_language l ON l.oid = p.prolang
         WHERE n.nspname = 'kalillac' AND p.proname = :name"""), {"name": GUARD_FUNCTION, "table": BILLING_GUARD_TABLE}).all()
    if len(functions) != 1:
        return False
    oid, arguments, result, language, volatility, strict, leakproof, parallel, kind, definer, config, source, \
        owned, private = functions[0]
    if (arguments != "" or result != "trigger" or language != "plpgsql" or volatility != "v" or strict
            or leakproof or parallel != "u" or kind != "f" or definer is not True
            or list(config or []) != GUARD_CONFIG or owned != 3 or private is not True
            or hashlib.sha256(source.encode()).hexdigest() != GUARD_SOURCE_SHA256):
        return False
    triggers = session.execute(text("""
        SELECT t.tgname, n.nspname, c.relname, t.tgenabled::text,
               pg_catalog.substr(pg_catalog.pg_get_triggerdef(t.oid, false),
                                 pg_catalog.strpos(pg_catalog.pg_get_triggerdef(t.oid, false), ' BEFORE ') + 1),
               t.tgfoid = :oid
          FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE NOT t.tgisinternal AND (t.tgfoid = :oid OR t.tgname = :trigger)"""),
        {"oid": oid, "trigger": GUARD_TRIGGER}).all()
    return [tuple(row) for row in triggers] == [(GUARD_TRIGGER, "kalillac", BILLING_GUARD_TABLE, "O",
                                                 BILLING_GUARD_TRIGGER_DEFINITION, True)]

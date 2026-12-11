"""Qualify a RESTORED Kalillac database before any service may use it (schemas 0015, 0034 and 0039). Read-only.

The disaster-recovery tool (deploy/recovery) restores a matched database and FileStore into a fresh, isolated
cluster and stops there: its receipt says `restored_isolated_review_required`. A restore is data recovery only. It
may serve only when this check prints RESTORE_QUALIFIED, and this check changes nothing: it reads the catalog and
counts rows (never prints a row), verifies the operator's signed reconciliation evidence, and either qualifies or
lists every check that keeps the restore fenced.

Supported schemas: 0015_finance_ledger (the production source today), 0034_commercial_checkout_fence and
0039_billing_closure_guard (the launch release; 0039 changes only the closure guard body, no relation), including ACTIVATED commercial states (accounts, sessions, subscriptions, billing cases, closures and
finance ledger rows present). Relations are never named in SQL before they are known to exist: the check first reads
the revision and the list of tables in the schema, requires exactly the tables that revision has (`schema_tables`),
and only then issues the queries that name them. (PostgreSQL resolves every relation of a statement before any
CASE or WHERE is evaluated, so a guarded `CASE WHEN to_regclass(..) THEN (SELECT .. FROM t)` still fails where t
does not exist.) A check whose tables the revision does not have is reported `n/a`, never queried.

What must hold, every check required:

1. Schema: `revision` (alembic_version equals --revision, one of the two above), `schema_tables` (every table that
   revision has is present), `prepared_transactions` (none).
2. No service runs before qualification: every --fenced-role exists (`fenced_roles_present`); none of them, and no
   non-superuser login role that is a member of one, can log in (`fenced_roles_that_can_log_in`); no non-superuser
   login role can execute any V1 account-security authority, itself or through any role it is a member of, SET
   ROLE-only memberships included (`v1_authority_logins`: kalillac.v1_* functions, so the V1 service S and operator
   P are NOLOGIN, and reachable from no login, whatever --fenced-role names); no session of any non-superuser role is
   open in the database (`application_sessions_open`).
3. Revived authentication material is invalid: no session that the application would accept (`usable_sessions`:
   unrevoked, unexpired, and created after its account's session epoch `users.sessions_valid_after`); no unconsumed,
   unexpired password-reset (`live_password_reset_tokens`) or email-verification token
   (`live_email_verification_tokens`); no open registration intent (`open_registration_intents`); the V1
   account-security latch `prepared` or `active` (`v1_latch`). An ACTIVE latch (an activated C1/C2 database) is still
   bound to the deployment and release it was taken from, and with S and P NOLOGIN (`v1_authority_logins`) the V1
   classifier refuses it, so neither startup nor any transition command accepts it while fenced. Only the audited
   `tools/v1_security_transition.py rebind` leaves that state: after the release window has rotated the runtime
   logins and before the service starts, with the recovery deployment's own S and P credential files (never the
   restored ones; refused if a restored verifier accepts them), it gives S and P new logins and binds the latch to
   the recovery deployment and release, verified by the classifier in the same transaction. Invalidation reuses the application's own mechanisms (account_sessions.revoked_at, the tokens'
   consumed_at); on refusal the statements are printed, never run.
4. Credential and account-security changes after the point are reconciled or the affected accounts restricted
   (`accounts_unrestricted`, `closed_accounts_active`). The restored database cannot know what changed in the live
   system after the point was taken, so this comes from the reconciliation evidence (below). With
   `post_backup_security: complete` the evidence lists every account whose credentials or security state changed
   after the point and every account closed after it:
   * a CLOSED account must be absent or inactive (users.is_active false), which nothing reverses: no reinstatement
     (v1_reinstate refuses an account that is not quarantined) and no reset (only an active account gets a token);
   * from 0022, a SECURITY-CHANGED account may instead be held RECOVERABLE: quarantined (identity guard v3's
     quarantine transition: the epoch moves forward, so no restored session is accepted), with the restore gate
     `password_reset_required` set and its stored password hash replaced by RESET_MARKER (not a hash: no password
     verifies against it, on the V1 path or the legacy one). Its owner gets the account back only through the
     restricted, audited path: the operator's `tools/v1_account_support.py reinstate` (role P, v1_reinstate,
     event `account_reinstate`; sessions stay ended), then a password reset by email (v1_reset_password, the only
     place that clears the gate, with a NEW credential). The restored credential is never accepted again;
   * before 0022 (no quarantine), a security-changed account must be inactive.
   With `unavailable`, or without verified evidence, EVERY account must be inactive: which accounts were closed
   after the point is unknown, so none is made recoverable (restrictions are retained, never guessed away).
5. Account closures are preserved: no account with a pending deletion request is active (`closing_accounts_active`).
6. Subscription and financial obligations are reconciled (`billing_obligations`): the restored counts of linked
   live subscriptions, pending Checkouts, unsettled finance reservations, open billing cases (0017+) and closures in
   progress (0030+) are either all zero, or the evidence says they were reconciled against the provider
   (`reconciled: true`) and states exactly the same counts (evidence for another restore or state does not match).
7. The required recovery evidence is independently verified (`recovery_evidence`): the reconciliation file is signed
   by the recovery operator (`ssh-keygen -Y sign -n kalillac-restore-reconciliation`, principal
   kalillac-recovery-operator, verified against --operator-signers with the system's ssh-keygen), names this --point
   and this --database (a new restore has a new database name, so evidence of an earlier restore never applies), and
   was prepared no more than 72 hours ago and not in the future.
8. Optionally, named tables are empty (--empty-table, for the dormant N1 state); a table the revision does not have
   is `n/a`.
9. The restore target is named (`target_identity`: the cluster's system identifier and the database's oid,
   `<system identifier>:<oid>`), so a qualification binds to exactly this cluster and database: another cluster, or
   the same name restored again, is another target (deploy/release/restore-handoff.sh rechecks it before every
   step that changes the restore).

--fence (read-only, no evidence): only the target identity, the revision and the catalog fence of 2 (with or
without --fenced-role), for a step that is about to change a qualified restore: one line per check, the outcome
line `{"identity": ..., "revision": ..., "status": "fence_holds" | "fence_broken", "target": ...}`, then
FENCE_HOLDS or FENCE_BROKEN <checks>. Exit codes: 0 holds; 2 broken or refused; 1 the check itself failed.

The reconciliation evidence (JSON, at most 4 MiB):

    {"format": "kalillac-restore-reconciliation v1", "point": "<32 hex>", "database": "kalillac_dr_<16 hex>",
     "prepared_at": "<UTC %Y-%m-%dT%H:%M:%SZ>",
     "post_backup_security": "complete" | "unavailable",
     "security_changed_accounts": ["<uuid>", ...], "closed_accounts": ["<uuid>", ...],
     "billing": {"reconciled": true | false, "linked_subscriptions": n, "pending_checkouts": n,
                 "unsettled_reservations": n, "open_billing_cases": n | null, "closures_in_progress": n | null}}

Usage (as root; peer authentication, no password):
    python3 -I -B restorecheck.py --db-os-user postgres --database kalillac_dr_<id> \
        --revision 0039_billing_closure_guard --fenced-role kalillac_app [--fenced-role ...] \
        --point <32 hex> --reconciliation R.json --operator-signers O [--empty-table finance_ledger_buckets ...]
or, in a rehearsal as the cluster's OS user, against a private socket:
    python3 -I -B restorecheck.py --socket /path/socket --port 55482 --database ... (same checks)
or both (restore-handoff.sh: the registered recovery target's socket directory and port, as its OS user's peer):
    python3 -I -B restorecheck.py --db-os-user U --socket /target/socket --port 55501 --database ... (same checks)
--obligations (restore-handoff.sh, billing-disabled recovery such as C2R): only the live financial obligations of
exactly this database (the billing_obligations counts, at --revision), read-only; prints
`OBLIGATIONS_NONE <target identity>` and exits 0 only when every count is 0, else `OBLIGATIONS_OUTSTANDING ...` or
`OBLIGATIONS_UNVERIFIED` (exit 2). No reconciliation evidence can stand in for zero.
With --socket, psql is given -h and -p explicitly (never libpq's defaults or an inherited PG* variable: the
environment is replaced) and the server must report exactly that socket directory and port before any check.

Prints one JSON line per check (counts only), then one outcome line `{"point": ..., "target": <the restored
database>, "revision": ..., "status": "restore_qualified" | "restore_refused"}` (the line monitoring records with
`tools/ops_record_recovery.py qualify`: only a recorded, attested qualification of exactly that point into exactly
that restore target counts as a successful recovery rehearsal, never a match by time; an isolated restore alone
never does), then RESTORE_QUALIFIED or RESTORE_REFUSED <checks>. Exit codes: 0 qualified; 2 refused; 1 the check itself
failed. On RESTORE_QUALIFIED it prints the statements that lift the fence
(ALTER ROLE ... LOGIN); it never runs them.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
REVISION = re.compile(r"[A-Za-z0-9_.-]{1,32}")
POINT = re.compile(r"[0-9a-f]{32}")
IDENTITY = re.compile(r"[0-9]{1,20}:[0-9]{1,10}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
INSTANT = "%Y-%m-%dT%H:%M:%SZ"
SCHEMA = "kalillac"
FORMAT = "kalillac-restore-reconciliation v1"
NAMESPACE, PRINCIPAL = "kalillac-restore-reconciliation", "kalillac-recovery-operator"
MAX_EVIDENCE = 4 * 1024 * 1024
MAX_ACCOUNTS = 50000
MAX_EVIDENCE_AGE = timedelta(hours=72)
CLOCK_SKEW = timedelta(minutes=5)
TOOL_PATH = os.defpath           # ssh-keygen from the system default path, never the caller's PATH

# The schemas this check qualifies, by the migration number of their head.
REVISIONS = {"0015_finance_ledger": 15, "0034_commercial_checkout_fence": 34, "0039_billing_closure_guard": 39}
# The tables the checks read, by the migration that creates them. A revision must have every one at or below it.
TABLES_SINCE = {
    "alembic_version": 1, "users": 1, "account_sessions": 1, "account_billing": 4, "stripe_webhook_events": 4,
    "account_recovery_tokens": 8, "account_email_verification_tokens": 9, "account_registration_intents": 11,
    "account_security_activation": 12, "finance_ledger_buckets": 15, "finance_reservations": 15,
    "finance_unsafe_latches": 15, "finance_provider_buckets": 16, "finance_operator_actions": 16,
    "billing_cases": 17, "finance_spending_holds": 31, "finance_account_buckets": 31, "support_requests": 32,
    "support_request_notes": 32, "admin_audit_events": 32,
}
# account_billing.closure_operation_id arrives with 0030, after its table.
CLOSURE_COLUMNS_SINCE = 30
# The V1 latch states a restore may carry: never activated, or activated (then fenced by v1_authority_logins).
LATCH_STATES = ("prepared", "active")
# users.quarantined_at with its guarded transitions (identity guard v3, v1_reinstate) arrive with 0022.
QUARANTINE_SINCE = 22
# What a restored account's password hash becomes while it is held recoverable: not an Argon2 hash, so no password
# ever verifies against it (kalillac_accounts.passwords.verify_password answers False on an invalid hash).
RESET_MARKER = "!kalillac-restore-reset-required"
RECOVERABLE = (f"quarantined_at IS NOT NULL AND password_reset_required AND password_hash = '{RESET_MARKER}'")

REVISION_SQL = f"SELECT coalesce(string_agg(version_num, ','), '') FROM {SCHEMA}.alembic_version"
TABLES_SQL = ("SELECT coalesce(string_agg(c.relname, ',' ORDER BY c.relname), '') FROM pg_catalog.pg_class c"
              f" JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = '{SCHEMA}'"
              " AND c.relkind IN ('r', 'p')")
NOW = "pg_catalog.now()"

# Live authentication material: (check, tables, count of rows the application would accept).
AUTH_MATERIAL = (
    ("usable_sessions", ("account_sessions", "users"),
     f"SELECT count(*) FROM {SCHEMA}.account_sessions s JOIN {SCHEMA}.users u ON u.id = s.user_id"
     f" WHERE s.revoked_at IS NULL AND s.expires_at > {NOW}"
     " AND (u.sessions_valid_after IS NULL OR s.created_at > u.sessions_valid_after)"),
    ("live_password_reset_tokens", ("account_recovery_tokens",),
     f"SELECT count(*) FROM {SCHEMA}.account_recovery_tokens WHERE consumed_at IS NULL AND expires_at > {NOW}"),
    ("live_email_verification_tokens", ("account_email_verification_tokens",),
     f"SELECT count(*) FROM {SCHEMA}.account_email_verification_tokens"
     f" WHERE consumed_at IS NULL AND expires_at > {NOW}"),
    ("open_registration_intents", ("account_registration_intents",),
     f"SELECT count(*) FROM {SCHEMA}.account_registration_intents WHERE consumed_at IS NULL"
     f" AND superseded_at IS NULL AND expired_at IS NULL AND expires_at > {NOW}"),
)
# The statements that invalidate it with the application's own columns (printed on refusal, never run).
INVALIDATE = {
    "usable_sessions": f"UPDATE {SCHEMA}.account_sessions SET revoked_at = {NOW} WHERE revoked_at IS NULL;",
    "live_password_reset_tokens":
        f"UPDATE {SCHEMA}.account_recovery_tokens SET consumed_at = {NOW} WHERE consumed_at IS NULL;",
    "live_email_verification_tokens":
        f"UPDATE {SCHEMA}.account_email_verification_tokens SET consumed_at = {NOW} WHERE consumed_at IS NULL;",
}
# Obligations the restored state may carry: (key, since, count). Compared with the evidence when any is non-zero.
BILLING = (
    ("linked_subscriptions", 4, f"SELECT count(*) FROM {SCHEMA}.account_billing WHERE stripe_subscription_id IS NOT"
                                " NULL AND coalesce(subscription_status, '') NOT IN ('canceled', 'incomplete_expired')"),
    ("pending_checkouts", 4, f"SELECT count(*) FROM {SCHEMA}.account_billing"
                             " WHERE stripe_checkout_session_id IS NOT NULL OR checkout_attempt_id IS NOT NULL"),
    ("unsettled_reservations", 15, f"SELECT count(*) FROM {SCHEMA}.finance_reservations WHERE state = 'reserved'"),
    ("open_billing_cases", 17, f"SELECT count(*) FROM {SCHEMA}.billing_cases WHERE review_status <> 'closed'"),
    ("closures_in_progress", CLOSURE_COLUMNS_SINCE,
     f"SELECT count(*) FROM {SCHEMA}.account_billing WHERE closure_operation_id IS NOT NULL"),
)
BILLING_KEYS = tuple(key for key, _, _ in BILLING)


class Refused(Exception):
    pass


def name(value, what):
    if not NAME.fullmatch(value or "") or value.startswith("pg_"):
        raise Refused(f"{what}: not a lowercase identifier")
    return value


def array(names):
    return "ARRAY[" + ",".join(f"'{n}'" for n in names) + "]::name[]" if names else "ARRAY[]::name[]"


def uuid_array(values):
    return "ARRAY[" + ",".join(f"'{v}'" for v in values) + "]::uuid[]" if values else "ARRAY[]::uuid[]"


IDENTITY_SQL = ("SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text"
                " FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()")


def catalog_checks(args):
    """(check, sql, expectation): catalog only, valid at every revision."""
    fenced = array(args.fenced_role)
    yield ("target_identity", IDENTITY_SQL, lambda v: bool(IDENTITY.fullmatch(v)))
    yield ("prepared_transactions", "SELECT count(*) FROM pg_catalog.pg_prepared_xacts"
                                    " WHERE database = pg_catalog.current_database()", lambda v: v == "0")
    yield ("fenced_roles_present", f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = ANY ({fenced})",
           lambda v: v == str(len(args.fenced_role)))
    yield ("fenced_roles_that_can_log_in",
           "SELECT count(*) FROM pg_catalog.pg_roles r WHERE r.rolcanlogin AND NOT r.rolsuper AND"
           f" (r.rolname = ANY ({fenced}) OR EXISTS (SELECT 1 FROM pg_catalog.pg_roles g WHERE g.rolname = ANY ({fenced})"
           " AND pg_catalog.pg_has_role(r.oid, g.oid, 'MEMBER')))", lambda v: v == "0")
    # Through ANY role the login reaches: a grantee of EXECUTE (PUBLIC included) that is the login itself, inherited,
    # or only reachable by SET ROLE (a membership WITH INHERIT FALSE, SET TRUE: has_function_privilege on the login
    # alone misses it); or the functions' owner (the V1 executor), unless reached as a member of the schema's owner
    # (the administrative migration login, which can redefine the schema anyway, like a superuser).
    yield ("v1_authority_logins",
           "SELECT count(*) FROM pg_catalog.pg_roles r WHERE r.rolcanlogin AND NOT r.rolsuper AND EXISTS ("
           "SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace"
           " CROSS JOIN LATERAL pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) a"
           f" WHERE n.nspname = '{SCHEMA}' AND p.proname LIKE 'v1\\_%' AND a.privilege_type = 'EXECUTE' AND ("
           "(a.grantee <> p.proowner AND (a.grantee = 0 OR pg_catalog.pg_has_role(r.oid, a.grantee, 'MEMBER')))"
           " OR (pg_catalog.pg_has_role(r.oid, p.proowner, 'MEMBER')"
           " AND NOT pg_catalog.pg_has_role(r.oid, n.nspowner, 'MEMBER'))))", lambda v: v == "0")
    yield ("application_sessions_open",
           "SELECT count(*) FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_roles r ON r.oid = a.usesysid"
           " WHERE a.datname = pg_catalog.current_database() AND a.pid <> pg_catalog.pg_backend_pid()"
           " AND NOT r.rolsuper", lambda v: v == "0")


def relation_checks(args, level, evidence):
    """(check, tables, sql, expectation); sql None where the revision lacks a column. Tables are named only here."""
    def zero(value):
        return value == "0"
    yield ("v1_latch", ("account_security_activation",),
           f"SELECT coalesce(string_agg(state, ','), 'absent') FROM {SCHEMA}.account_security_activation",
           lambda value: value in LATCH_STATES)
    for check, tables, sql in AUTH_MATERIAL:
        yield (check, tables, sql, zero)
    complete = evidence is not None and evidence["post_backup_security"] == "complete"
    if complete and level >= QUARANTINE_SINCE:
        # Security-changed accounts: inactive, or held recoverable. Closed accounts: inactive (never recoverable).
        changed = uuid_array(sorted(set(evidence["security_changed_accounts"])))
        yield ("accounts_unrestricted", ("users",),
               f"SELECT count(*) FROM {SCHEMA}.users WHERE is_active AND NOT ({RECOVERABLE}) AND id = ANY ({changed})", zero)
        yield ("closed_accounts_active", ("users",), f"SELECT count(*) FROM {SCHEMA}.users WHERE id = ANY"
               f" ({uuid_array(sorted(set(evidence['closed_accounts'])))}) AND is_active", zero)
    else:
        if complete:
            affected = sorted(set(evidence["security_changed_accounts"]) | set(evidence["closed_accounts"]))
            where = f"is_active AND id = ANY ({uuid_array(affected)})"
        else:
            where = "is_active"        # nothing reliable is known after the point: every account stays inactive
        yield ("accounts_unrestricted", ("users",), f"SELECT count(*) FROM {SCHEMA}.users WHERE {where}", zero)
        yield ("closed_accounts_active", ("users",), None, zero)
    yield ("closing_accounts_active", ("users",),
           f"SELECT count(*) FROM {SCHEMA}.users WHERE is_active AND deletion_requested_at IS NOT NULL"
           if level >= 12 else None, zero)
    for table in args.empty_table:
        yield (f"empty:{table}", (table,), f"SELECT count(*) FROM {SCHEMA}.{table}", zero)


def billing_queries(level):
    return [(key, sql) for key, since, sql in BILLING if since <= level]


def ssh_verify(data, signature, signers):
    tool = shutil.which("ssh-keygen", path=TOOL_PATH)
    if not tool:
        raise Refused("ssh-keygen is not available")
    try:
        done = subprocess.run([tool, "-Y", "verify", "-f", str(signers), "-I", PRINCIPAL, "-n", NAMESPACE,
                               "-s", str(signature)], input=data, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        raise Refused("ssh-keygen could not run") from None
    return done.returncode == 0


def _count(value, key):
    if value is None or (type(value) is int and value >= 0):
        return value
    raise Refused(f"billing.{key} must be a non-negative integer or null")


def _accounts(values, key):
    if type(values) is not list or len(values) > MAX_ACCOUNTS:
        raise Refused(f"{key} must be a list of at most {MAX_ACCOUNTS} account ids")
    for value in values:
        if type(value) is not str or not UUID.fullmatch(value):
            raise Refused(f"{key} holds a value that is not a lowercase account id")
    return values


def load_evidence(args, *, verify=ssh_verify, now=None):
    """The verified reconciliation evidence for this point and database, or Refused with the reason."""
    if not (args.point and args.reconciliation and args.operator_signers):
        raise Refused("missing: --point, --reconciliation and --operator-signers are required")
    path = Path(args.reconciliation)
    signature = Path(args.reconciliation_signature or args.reconciliation + ".sig")
    try:
        if path.stat().st_size > MAX_EVIDENCE:
            raise Refused("too large")
        data = path.read_bytes()
    except OSError:
        raise Refused("unreadable") from None
    if not signature.is_file() or not Path(args.operator_signers).is_file():
        raise Refused("signature or operator signers missing")
    if not verify(data, signature, args.operator_signers):
        raise Refused("signature not valid for the recovery operator")
    try:
        evidence = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("not JSON") from None
    keys = {"format", "point", "database", "prepared_at", "post_backup_security", "security_changed_accounts",
            "closed_accounts", "billing"}
    if type(evidence) is not dict or set(evidence) != keys or evidence["format"] != FORMAT:
        raise Refused("not a " + FORMAT + " document")
    if evidence["point"] != args.point:
        raise Refused("for another recovery point")
    if evidence["database"] != args.database:
        raise Refused("for another restored database")
    try:
        prepared = datetime.strptime(evidence["prepared_at"], INSTANT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise Refused("prepared_at is not a UTC time") from None
    now = now or datetime.now(timezone.utc)
    if prepared > now + CLOCK_SKEW or now - prepared > MAX_EVIDENCE_AGE:
        raise Refused("stale or future-dated")
    if evidence["post_backup_security"] not in ("complete", "unavailable"):
        raise Refused("post_backup_security must be complete or unavailable")
    _accounts(evidence["security_changed_accounts"], "security_changed_accounts")
    _accounts(evidence["closed_accounts"], "closed_accounts")
    billing = evidence["billing"]
    if (type(billing) is not dict or set(billing) != {"reconciled", *BILLING_KEYS}
            or type(billing["reconciled"]) is not bool):
        raise Refused("billing must state reconciled and every obligation count")
    for key in BILLING_KEYS:
        _count(billing[key], key)
    return evidence


def billing_verdict(counts, evidence):
    """(value, ok) for billing_obligations: none, reconciled, or why not."""
    if all(value == "0" for value in counts.values()):
        return "none", True
    if evidence is None or not evidence["billing"]["reconciled"]:
        return "unreconciled", False
    billing = evidence["billing"]
    if any(billing[key] is None or str(billing[key]) != value for key, value in counts.items()):
        return "evidence_mismatch", False
    return "reconciled", True


def obligations(args, psql):
    """(identity, counts) of exactly this database at --revision; any doubt refuses."""
    if psql.value(REVISION_SQL) != args.revision:
        raise Refused("the database is not at --revision: its obligations are not judged")
    counts = {key: psql.value(sql) for key, sql in billing_queries(REVISIONS[args.revision])}
    if not counts or any(not re.fullmatch(r"[0-9]{1,18}", value) for value in counts.values()):
        raise Refused("an obligation count is not a plain number")
    identity = psql.value(IDENTITY_SQL)
    if not IDENTITY.fullmatch(identity):
        raise Refused("the target identity cannot be read")
    return identity, counts


class Psql:
    def __init__(self, args):
        psql = shutil.which("psql", path="/usr/lib/postgresql/16/bin:/usr/bin:/bin")
        if not psql:
            raise Refused("psql is required")
        self.argv = [psql, "-X", "-A", "-t", "-q", "-v", "ON_ERROR_STOP=1", "-d", args.database]
        if args.socket:
            self.argv += ["-h", args.socket, "-p", str(args.port)]
        if args.db_os_user:
            runuser = shutil.which("runuser", path="/usr/sbin:/usr/bin:/sbin:/bin")
            if not runuser:
                raise Refused("runuser is required")
            self.argv = [runuser, "-u", args.db_os_user, "--"] + self.argv
        if args.socket:
            route = self.value("SELECT current_setting('unix_socket_directories') || ' ' || current_setting('port')")
            if route != f"{args.socket} {args.port}":
                raise Refused("the server reached is not the one at --socket and --port")

    def value(self, sql):
        result = subprocess.run(self.argv + ["-c", "BEGIN TRANSACTION READ ONLY", "-c", sql, "-c", "ROLLBACK"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=60, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        if result.returncode != 0:
            raise RuntimeError("psql failed: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
        return result.stdout.decode("utf-8").strip()


def qualify(args, psql, evidence, evidence_problem):
    results, refused = [], []

    def record(check, value, passed, **extra):
        results.append({"check": check, "value": value, "ok": passed, **extra})
        if not passed:
            refused.append(check)

    level = REVISIONS[args.revision]
    revision = psql.value(REVISION_SQL)
    record("revision", revision, revision == args.revision)
    present = set(filter(None, psql.value(TABLES_SQL).split(",")))
    missing = sorted(table for table, since in TABLES_SINCE.items() if since <= level and table not in present)
    record("schema_tables", "missing:" + ",".join(missing) if missing else "complete", not missing)
    for check, sql, ok in catalog_checks(args):
        value = psql.value(sql)
        record(check, value, ok(value))
    # Relation queries only for the schema this revision is, and only once every table they name is present.
    schema_known = revision == args.revision and not missing
    for check, tables, sql, ok in relation_checks(args, level, evidence):
        if sql is None or any(TABLES_SINCE[table] > level for table in tables):
            record(check, "n/a", True)                 # not part of this schema
        elif not schema_known:
            record(check, "not_checked", False)        # never guessed: the schema is not the one expected
        else:
            value = psql.value(sql)
            record(check, value, ok(value))
    if schema_known:
        counts = {key: psql.value(sql) for key, sql in billing_queries(level)}
        value, ok = billing_verdict(counts, evidence)
        record("billing_obligations", value, ok, counts=counts)
    else:
        record("billing_obligations", "not_checked", False)
    record("recovery_evidence", "verified" if evidence is not None else evidence_problem, evidence is not None)
    return results, refused


def fence(args, psql):
    """--fence: the target identity, the revision and the catalog fence only. Returns (results, refused)."""
    results, refused = [], []
    revision = psql.value(REVISION_SQL)
    for check, value, passed in [("revision", revision, revision == args.revision)] + [
            (check, value, ok(value)) for check, sql, ok in catalog_checks(args) for value in [psql.value(sql)]]:
        results.append({"check": check, "value": value, "ok": passed})
        if not passed:
            refused.append(check)
    return results, refused


def main(argv=None, psql_factory=Psql, verify=ssh_verify, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fence", action="store_true")
    parser.add_argument("--obligations", action="store_true")
    parser.add_argument("--database", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--fenced-role", action="append", default=[])
    parser.add_argument("--empty-table", action="append", default=[])
    parser.add_argument("--point")
    parser.add_argument("--reconciliation")
    parser.add_argument("--reconciliation-signature")
    parser.add_argument("--operator-signers")
    parser.add_argument("--db-os-user")
    parser.add_argument("--socket")
    parser.add_argument("--port", type=int, default=5432)
    args = parser.parse_args(argv)
    try:
        name(args.database, "--database")
        if args.db_os_user is None and args.socket is None:
            raise Refused("name --db-os-user, --socket, or both")
        if args.db_os_user is not None:
            name(args.db_os_user, "--db-os-user")
        if args.socket is not None and not args.socket.startswith("/"):
            raise Refused("--socket must be an absolute path")
        if not REVISION.fullmatch(args.revision):
            raise Refused("--revision: invalid")
        if args.revision not in REVISIONS:
            raise Refused("--revision: not a schema this check qualifies (" + ", ".join(REVISIONS) + ")")
        if args.point is not None and not POINT.fullmatch(args.point):
            raise Refused("--point: 32 lowercase hex characters")
        if args.fence and (args.point or args.reconciliation or args.reconciliation_signature or args.empty_table):
            raise Refused("--fence reads the catalog fence only: no evidence and no --empty-table")
        if args.obligations and (args.fence or args.point or args.reconciliation or args.reconciliation_signature
                                 or args.empty_table or args.fenced_role):
            raise Refused("--obligations reads the live obligations only: no evidence, fence or role")
        if args.obligations:
            try:
                identity, counts = obligations(args, psql_factory(args))
            except RuntimeError:
                raise Refused("the obligations could not be read") from None
            outstanding = sorted(key for key, value in counts.items() if value != "0")
            print(json.dumps({"check": "billing_obligations_live", "identity": identity, "counts": counts,
                              "status": "obligations_outstanding" if outstanding else "obligations_none"},
                             sort_keys=True))
            print(("OBLIGATIONS_OUTSTANDING " + " ".join(outstanding)) if outstanding
                  else f"OBLIGATIONS_NONE {identity}")
            return 2 if outstanding else 0
        if not args.fenced_role and not args.fence:
            raise Refused("name the application's login roles with --fenced-role")
        for role in args.fenced_role:
            name(role, "--fenced-role")
        for table in args.empty_table:
            name(table, "--empty-table")
            if table not in TABLES_SINCE or table == "alembic_version":
                raise Refused(f"--empty-table {table}: not a table this check knows")
        if args.fence:
            results, refused = fence(args, psql_factory(args))
        else:
            try:
                evidence, problem = load_evidence(args, verify=verify, now=now), None
            except Refused as error:
                evidence, problem = None, "refused: " + str(error)
            results, refused = qualify(args, psql_factory(args), evidence, problem)
    except Refused as error:
        print(json.dumps({"status": "refused", "reason": str(error)}))
        print("OBLIGATIONS_UNVERIFIED" if args.obligations else "FENCE_BROKEN" if args.fence else "RESTORE_REFUSED")
        return 2
    if args.fence:
        for result in results:
            print(json.dumps(result, sort_keys=True))
        identity = next(r["value"] for r in results if r["check"] == "target_identity")
        print(json.dumps({"status": "fence_broken" if refused else "fence_holds", "identity": identity,
                          "target": args.database, "revision": args.revision}, sort_keys=True))
        print("FENCE_BROKEN " + " ".join(refused) if refused else "FENCE_HOLDS")
        return 2 if refused else 0
    for result in results:
        print(json.dumps(result, sort_keys=True))
    # The outcome line monitoring records (tools/ops_record_recovery.py qualify): the last JSON line, naming the
    # point so the recorder can bind it to the point's signed evidence and the operator's attestation.
    print(json.dumps({"status": "restore_refused" if refused else "restore_qualified", "point": args.point,
                      "target": args.database, "revision": args.revision}, sort_keys=True))
    if refused:
        statements = [INVALIDATE[check] for check in refused if check in INVALIDATE]
        complete = evidence is not None and evidence["post_backup_security"] == "complete"
        if "accounts_unrestricted" in refused and complete and REVISIONS[args.revision] >= QUARANTINE_SINCE:
            # Held recoverable: quarantine (epoch forward), the restore gate, and no usable stored credential.
            changed = " AND id = ANY (<the evidence's security-changed accounts>)"
            statements.append(
                f"UPDATE {SCHEMA}.users SET quarantined_at = {NOW}, sessions_valid_after ="
                f" greatest(coalesce(sessions_valid_after, {NOW}), {NOW}) + interval '1 microsecond'"
                f" WHERE is_active AND quarantined_at IS NULL{changed};"
                f" UPDATE {SCHEMA}.users SET password_reset_required = true, password_hash = '{RESET_MARKER}'"
                f" WHERE is_active{changed};")
        elif "accounts_unrestricted" in refused:
            statements.append(f"UPDATE {SCHEMA}.users SET is_active = false WHERE is_active"
                              + (" AND id = ANY (<the evidence's accounts>);" if complete else ";"))
        if "closed_accounts_active" in refused:
            statements.append(f"UPDATE {SCHEMA}.users SET is_active = false"
                              " WHERE is_active AND id = ANY (<the evidence's closed accounts>);")
        if statements:
            print("Invalidation in this isolated restore (not run here): " + " ".join(statements))
        print("RESTORE_REFUSED " + " ".join(refused))
        return 2
    print("RESTORE_QUALIFIED")
    print("To lift the fence (not run here): " + " ".join(f"ALTER ROLE {r} LOGIN;" for r in args.fenced_role))
    if next((r["value"] for r in results if r["check"] == "v1_latch"), "n/a") == "active":
        identity = next((r["value"] for r in results if r["check"] == "target_identity"), "<target identity>")
        print("The V1 latch was active, so S and P stay NOLOGIN: after the release window has rotated the runtime logins"
              " and before the service starts (traffic fenced, no application session), bind it to the recovery"
              " deployment with its NEW S and P credential files, on this restore target only (not run here):"
              f" python tools/v1_security_transition.py rebind --release-sha <release> --expect-target {identity}"
              " --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())

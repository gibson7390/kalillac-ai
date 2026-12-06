"""In-place, transactional repair of a database left by a superseded commercial migration definition.

0030 and 0032 were redefined under the same revision ids, and 0033 requires the corrected 0030 (it runs that
postcondition first), so on a database migrated with an original definition `alembic upgrade head` fails
closed. Rewriting the revision graph again was rejected (docs/COMMERCIAL_MIGRATION_RECOVERY.md); this
operator repair brings exactly the reviewed predecessors to the corrected definitions instead, then leaves the
revision at the one whose objects are installed, so the ordinary upgrade continues:

  original_0032 / original_partial  the corrected 0030 in place (the four closure columns, 0030's
                                    entitlement cap, the corrected guard body by CREATE OR REPLACE, 0030's own
                                    postcondition); the corrected 0032's hold routine; the reviewed
                                    administration grants; for a placeholder-era database the revision of the
                                    objects actually installed.
  early_admin_grants                the reviewed administration grants only.
  stub_only                         the revision only (to 0029: no commercial object was ever installed).

Every definition comes from the migrations themselves (loaded from their files, as 0033 loads 0030); none is
copied here. Everything runs in the caller's single transaction, as the owner role (SET LOCAL ROLE, as
migrations assume it), after locking alembic_version, and is judged again before the caller commits: the
result must be the expected corrected classification or the whole transaction is refused. Any other state
(unsupported_mixed, unknown) is refused untouched.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace

from kalillac_db import commercial_catalog as catalog

ADD_CLOSURE_COLUMNS = "add_closure_columns"
CAP_ENTITLEMENTS = "cap_scheduled_cancellation_entitlements"
REPLACE_GUARD_BODY = "replace_closure_guard_body"
CREATE_HOLD_FUNCTION = "create_spending_hold_function"
GRANT_ADMIN_PRIVILEGES = "grant_reviewed_admin_privileges"
RESTAMP_REVISION = "restamp_revision"
VERIFY = "verify_reviewed_catalog"

LOCK_TIMEOUT = "5s"
STATEMENT_TIMEOUT = "120s"


class RepairRefused(RuntimeError):
    """A fixed, non-secret refusal code; nothing was changed (the caller rolls back)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Plan:
    steps: list
    target_revision: str | None     # The revision to record, when it must change.
    expected: str                   # The classification the repair must produce.


@dataclass
class Outcome:
    before: catalog.Fingerprint
    plan: Plan
    applied: bool = False
    after: catalog.Fingerprint | None = None
    # Accounts closed under the original (weaker) guard that billing reconciliation must still review.
    closed_with_live_subscription: int | None = None
    closed_with_pending_checkout: int | None = None
    # (user_id, previous expires_at, capped expires_at) of each entitlement 0030's cap changed: for the
    # operator's report file only, never for output.
    caps: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def plan(fp: catalog.Fingerprint) -> Plan:
    """The repair for a fingerprint, or RepairRefused('unsupported_state')."""
    if fp.classification in catalog.NO_REPAIR:
        return Plan([], None, fp.classification)
    if fp.classification not in catalog.REPAIRABLE:
        raise RepairRefused("unsupported_state")
    steps = []
    if fp.c0030 == catalog.ORIGINAL:
        steps += [ADD_CLOSURE_COLUMNS, CAP_ENTITLEMENTS, REPLACE_GUARD_BODY]
    if fp.c0032 == catalog.ORIGINAL:
        steps.append(CREATE_HOLD_FUNCTION)
    if fp.admin_grants in (catalog.ORIGINAL, catalog.EARLY):
        steps.append(GRANT_ADMIN_PRIVILEGES)
    target = fp.installed if fp.installed != fp.revision else None
    if target is not None:
        steps.append(RESTAMP_REVISION)
    revision = target or fp.revision
    if revision in catalog.TERMINAL_REVISIONS:
        expected = catalog.HEAD if revision == catalog.HEAD_REVISION else catalog.TERMINAL_PREDECESSOR
    elif revision == catalog.BEFORE_REVISION:
        expected = catalog.BEFORE_COMMERCIAL
    elif revision == catalog.COMMERCIAL_REVISIONS[-1]:
        expected = catalog.CORRECTED_0032
    else:
        expected = catalog.CORRECTED_PARTIAL
    return Plan(steps + [VERIFY], target, expected)


def release_predecessors() -> frozenset:
    """This release's revisions from 0029 down to the base."""
    from alembic.script import ScriptDirectory
    script = ScriptDirectory(str(catalog.VERSIONS.parent))
    return frozenset(revision.revision for revision in script.iterate_revisions(catalog.BEFORE_REVISION, "base"))


def _sql(session, statement, params=None):
    from sqlalchemy import text
    return session.execute(text(statement), params or {})


# exec_driver_sql would otherwise hand the driver an empty parameter set, and psycopg then parses the statement
# for placeholders: the corrected guard body's `account_billing%ROWTYPE` raised ProgrammingError on every
# original-0030 repair (I, hosted run 47587973905). Alembic's op.execute escapes `%` itself; this does not need to.
NO_PARAMETERS = {"no_parameters": True}


def _ddl(session, statement):
    """A reviewed statement from a migration module, sent as written (no bind-parameter parsing)."""
    session.connection().exec_driver_sql(statement, execution_options=NO_PARAMETERS)


@contextmanager
def _step(name):
    """Name the operation an unexpected failure happened in (a fixed step identifier, never statement text), for
    the operator's sanitized diagnostic (tools/commercial_schema_repair.py: step= and sqlstate=)."""
    try:
        yield
    except Exception as error:
        if getattr(error, "repair_step", None) is None:
            try:
                error.repair_step = name
            except AttributeError:
                pass
        raise


def begin(session, *, read_only: bool) -> None:
    """The transaction's first statements: fixed limits and the owner role; when applying, the version lock."""
    from kalillac_db.migration_roles import migration_owner_role
    if session.get_bind().dialect.name != "postgresql":
        raise RepairRefused("unsupported_database")
    if read_only:
        _sql(session, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    _sql(session, f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    _sql(session, f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
    _sql(session, f"SET LOCAL ROLE {migration_owner_role()}")
    if not read_only:
        # Serializes with any alembic run (which updates this row) for the rest of the transaction.
        _sql(session, "LOCK TABLE kalillac.alembic_version IN ACCESS EXCLUSIVE MODE")


def _fingerprint(session):
    from kalillac_db.migration_roles import migration_app_role
    return catalog.fingerprint(session, catalog.read_revisions(session), app_role=migration_app_role())


def _configured_admin_role():
    """KALILLAC_ADMIN_ROLE as 0032 validates it, or None when unset."""
    from kalillac_db.migration_roles import InvalidRoleName
    try:
        return catalog.migration("0032_commercial_support_admin").admin_role()
    except InvalidRoleName:
        raise RepairRefused("admin_role_invalid") from None


def _admin_role(fp, configured):
    """The administration role to grant, checked against KALILLAC_ADMIN_ROLE and 0032's isolation rule."""
    from kalillac_db.migration_roles import InvalidRoleName, validate_role_name
    try:
        validate_role_name(fp.admin_role or "", "KALILLAC_ADMIN_ROLE")
    except InvalidRoleName:
        raise RepairRefused("admin_role_invalid") from None
    if configured is not None and configured != fp.admin_role:
        raise RepairRefused("admin_role_mismatch")
    if fp.admin_isolated is not True:
        raise RepairRefused("admin_role_not_isolated")
    return fp.admin_role


def _closure_counts(session):
    """Accounts whose deletion was requested while billing the corrected guard refuses was still open."""
    from kalillac_billing.closure import TERMINAL_STATUSES
    terminal = ", ".join(f"'{status}'" for status in sorted(TERMINAL_STATUSES))
    return tuple(_sql(session, f"""
        SELECT count(*) FILTER (WHERE b.stripe_subscription_id IS NOT NULL
                                  AND (b.subscription_status IS NULL OR b.subscription_status NOT IN ({terminal}))),
               count(*) FILTER (WHERE b.checkout_attempt_id IS NOT NULL OR b.stripe_checkout_session_id IS NOT NULL)
          FROM kalillac.users u JOIN kalillac.account_billing b ON b.user_id = u.id
         WHERE u.deletion_requested_at IS NOT NULL""").one())


class _Recorder:
    """Stands in for alembic's `op` while a fresh copy of the corrected 0030's upgrade() runs, so its column
    definitions and entitlement cap are taken from the migration itself rather than copied."""

    def __init__(self):
        self.calls = []

    def get_context(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), as_sql=False)

    def f(self, name):
        return name

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


def corrected_0030_upgrade():
    """(columns, entitlement cap statement) of the corrected 0030's upgrade(), recorded from its own file."""
    from sqlalchemy.dialects import postgresql
    module = catalog.load_migration("0030_commercial_billing_closure")
    recorder = _Recorder()
    module.op = recorder
    module.upgrade()
    columns = tuple((args[1].name, args[1].type.compile(dialect=postgresql.dialect()).lower())
                    for name, args, kwargs in recorder.calls
                    if name == "add_column" and args[0] == "account_billing" and kwargs.get("schema") == "kalillac")
    caps = [args[0] for name, args, _ in recorder.calls
            if name == "execute" and "kalillac.account_entitlements" in str(args[0])]
    if columns != catalog.CLOSURE_COLUMNS or len(caps) != 1 or not caps[0].strip().startswith("UPDATE"):
        raise RepairRefused("corrected_0030_definition_changed")
    return columns, caps[0]


def _guard_statements(m30):
    """The corrected 0030's guard statements for an installed original guard: its prerequisite, its function
    as CREATE OR REPLACE (keeping owner, ACL and the trigger, as 0033 does), its revoke and its postcondition.
    Its ABSENT check and CREATE TRIGGER are the ones that do not apply (the original installed both)."""
    prefix = "CREATE FUNCTION "
    if not m30.FUNCTION.startswith(prefix):
        raise RepairRefused("corrected_0030_definition_changed")
    return [m30.PREREQUISITE, "CREATE OR REPLACE FUNCTION " + m30.FUNCTION[len(prefix):],
            f"REVOKE ALL ON FUNCTION {m30.SIGNATURE} FROM PUBLIC", m30.POSTCONDITION]


def _cap_entitlements(session, statement):
    """0030's cap, with each changed row's previous and new expiry captured for the report."""
    before = dict(_sql(session, "SELECT user_id, expires_at FROM kalillac.account_entitlements"
                                " WHERE expires_at IS NOT NULL FOR UPDATE").all())
    changed = _sql(session, statement.rstrip() + " RETURNING e.user_id, e.expires_at").all()
    return [(user, before.get(user), expires) for user, expires in changed]


def _verify(session, fp, expected_revision):
    from kalillac_db.admin_privileges import hold_function_verified
    if fp.c0030 in (catalog.ORIGINAL, catalog.CORRECTED):
        _ddl(session, catalog.migration("0030_commercial_billing_closure").POSTCONDITION)
    elif fp.c0030 == catalog.TERMINAL:
        _ddl(session, catalog.migration("0033_commercial_closure_terminal").postcondition())
    elif fp.c0030 == catalog.COMPLETE:
        _ddl(session, catalog.migration(catalog.GUARD_REVISION).postcondition())
    if fp.c0032 != catalog.ABSENT and not hold_function_verified(session):
        raise RepairRefused("postcondition_failed")
    after = _fingerprint(session)
    if after.revision != expected_revision:
        raise RepairRefused("postcondition_failed")
    return after


def run(session, *, apply: bool, reporting: bool = True) -> Outcome:
    """Fingerprint, plan and (with `apply`) repair inside the caller's transaction; begin() must have run.
    The caller commits only after this returns, and rolls back on any exception. Without `reporting` (no
    place for the entitlement-cap report) a repair that caps entitlements is refused before any change."""
    with _step("fingerprint"):
        fp = _fingerprint(session)
    if fp.classification == catalog.BEFORE_COMMERCIAL and fp.revision not in release_predecessors():
        # A revision this release's graph does not have below 0030 (for example the unfinished S4 branch's
        # 0030_service_gate_key_state): alembic cannot upgrade it, and neither can this repair.
        raise RepairRefused("revision_unrecognized")
    outcome = Outcome(before=fp, plan=plan(fp))
    steps = outcome.plan.steps
    if apply and CAP_ENTITLEMENTS in steps and not reporting:
        raise RepairRefused("report_required")
    configured = _configured_admin_role() if steps else None
    role = _admin_role(fp, configured) if GRANT_ADMIN_PRIVILEGES in steps else None
    if steps and configured is not None and fp.admin_grants == catalog.NONE:
        # Never invented: the operator provisions it as docs/OWNER_ADMIN_API.md describes.
        outcome.notes.append("admin_role_not_provisioned")
    if fp.c0030 == catalog.ORIGINAL:
        with _step("closure_counts"):
            outcome.closed_with_live_subscription, outcome.closed_with_pending_checkout = _closure_counts(session)
    if not apply or not steps:
        return outcome
    m30 = catalog.migration("0030_commercial_billing_closure")
    m32 = catalog.migration("0032_commercial_support_admin")
    if ADD_CLOSURE_COLUMNS in steps:
        columns, cap = corrected_0030_upgrade()
        with _step(ADD_CLOSURE_COLUMNS):
            for name, kind in columns:
                _ddl(session, f"ALTER TABLE kalillac.account_billing ADD COLUMN {name} {kind}")
        with _step(CAP_ENTITLEMENTS):
            outcome.caps = _cap_entitlements(session, cap)
        with _step(REPLACE_GUARD_BODY):
            for statement in _guard_statements(m30):
                _ddl(session, statement)
    if CREATE_HOLD_FUNCTION in steps:
        with _step(CREATE_HOLD_FUNCTION):
            _ddl(session, m32.HOLD_FUNCTION_BODY)
            _ddl(session, f"REVOKE ALL ON FUNCTION {m32.HOLD_FUNCTION} FROM PUBLIC")
    if role is not None:
        from kalillac_db.admin_privileges import ADMIN_COLUMN_GRANTS_0034
        statements = list(m32.admin_grant_statements(role))
        if fp.c0034 == catalog.PRESENT:
            statements += [f"GRANT {privileges} ON TABLE kalillac.{table} TO {role}"
                           for table, privileges in ADMIN_COLUMN_GRANTS_0034.items()]
        with _step(GRANT_ADMIN_PRIVILEGES):
            for statement in statements:
                _ddl(session, statement)
    if outcome.plan.target_revision is not None:
        with _step(RESTAMP_REVISION):
            updated = _sql(session, "UPDATE kalillac.alembic_version SET version_num = :target"
                                    " WHERE version_num = :current",
                           {"target": outcome.plan.target_revision, "current": fp.revision}).rowcount
        if updated != 1:
            raise RepairRefused("postcondition_failed")
    with _step(VERIFY):
        outcome.after = _verify(session, fp, outcome.plan.target_revision or fp.revision)
    if outcome.after.classification != outcome.plan.expected:
        raise RepairRefused("postcondition_failed")
    outcome.applied = True
    return outcome

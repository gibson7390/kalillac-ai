"""The V1 classifier's refusal names every unmet requirement (kalillac_accounts.v1_schema diagnostics), without
PostgreSQL. What is accepted or refused is exactly as before: any unmet requirement is inconsistent_schema. Judging
goes on after one is unmet, behind a savepoint rolled back before the refusal. The details are fixed identifiers of
the classifier's own vocabulary, never a name or a value the database holds. The real requirements are driven here
with scripted catalog rows (_rows); test_v1_schema_postgres.py runs them against PostgreSQL."""
from __future__ import annotations

import hashlib
import inspect
import re
import sys
from pathlib import Path

import pytest

from kalillac_accounts import registration_startup, v1_schema
from kalillac_accounts.registration_crypto import RegistrationUnavailable
from kalillac_accounts.v1_schema import ACTIVE, V1SchemaRefused

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import v1_security_transition as transition  # noqa: E402

CANDIDATE = Path(__file__).resolve().parents[1]
S, E, P, O = "kalillac_v1_service", "kalillac_v1_executor", "kalillac_v1_operator", "kalillac_owner"
R, A = "kalillac_app", "kalillac_registration"
SECRETS = ("hunter2", "customer@example.com", "postgresql://kalillac_app:hunter2@db.internal/kalillac",
           "sk_live_secretvalue")
SAVEPOINT = ["SAVEPOINT kalillac_v1_diagnosis", "ROLLBACK TO SAVEPOINT kalillac_v1_diagnosis",
             "RELEASE SAVEPOINT kalillac_v1_diagnosis"]


class Session:
    """The statements classify() issues itself (its savepoint); refuse=True rejects them."""

    def __init__(self, refuse=False):
        self.sql, self.refuse = [], refuse

    def execute(self, statement, params=None):
        self.sql.append(str(statement))
        if self.refuse:
            raise RuntimeError("not supported")


def classified(monkeypatch, body, session=None):
    """classify() around body (in place of _classify): (session, the state or the refusal)."""
    session = session or Session()
    monkeypatch.setattr(v1_schema, "_classify", lambda _session: body())
    try:
        return session, v1_schema.classify(session)
    except V1SchemaRefused as refused:
        return session, refused


# ---------------------------------------------------------------- the outcome is exactly as before
def test_a_catalog_meeting_every_requirement_is_classified_as_before_and_nothing_is_issued(monkeypatch):
    def body():
        v1_schema._require(True, "catalog", "rules")
        return ACTIVE
    session, state = classified(monkeypatch, body)
    assert (state, session.sql) == (ACTIVE, [])


def test_every_unmet_requirement_is_named_once_and_the_savepoint_is_rolled_back(monkeypatch):
    def body():
        v1_schema._require(False, "catalog", "rules")
        v1_schema._require(True, "catalog", "bridges")
        v1_schema._require(False, "principals", "service", "login")
        v1_schema._require(False, "catalog", "rules")
        return ACTIVE
    session, refused = classified(monkeypatch, body)
    assert isinstance(refused, V1SchemaRefused) and (refused.reason, str(refused)) == (
        "inconsistent_schema", "inconsistent_schema")
    assert refused.details == ("catalog.rules", "principals.service.login")
    assert session.sql == SAVEPOINT


def test_another_refusal_keeps_its_reason_only_when_nothing_was_unmet_before(monkeypatch):
    def unreadable():
        raise V1SchemaRefused("authority_state_unreadable")
    session, refused = classified(monkeypatch, unreadable)
    assert (refused.reason, refused.details, session.sql) == ("authority_state_unreadable", (), [])

    def unmet_then_unreadable():
        v1_schema._require(False, "latch", "active_before_head")
        unreadable()
    session, refused = classified(monkeypatch, unmet_then_unreadable)
    assert (refused.reason, refused.details) == ("inconsistent_schema", ("latch.active_before_head",))
    assert session.sql == SAVEPOINT


def test_an_error_after_an_unmet_requirement_is_still_its_refusal(monkeypatch):
    def failing():
        raise RuntimeError(SECRETS[2])
    monkeypatch.setattr(v1_schema, "_classify", lambda _session: failing())
    with pytest.raises(RuntimeError):            # nothing unmet: the error is the caller's, as before
        v1_schema.classify(Session())

    def unmet_then_failing():
        v1_schema._require(False, "anchor", "column")
        failing()
    session, refused = classified(monkeypatch, unmet_then_failing)
    assert (refused.reason, refused.details) == ("inconsistent_schema", ("anchor.column", "aborted"))
    assert refused.__cause__ is None and refused.__suppress_context__ and session.sql == SAVEPOINT


def test_a_requirement_after_which_nothing_can_be_read_stops_with_everything_found(monkeypatch):
    def body():
        v1_schema._require(False, "schema", "user_columns")
        v1_schema._require(False, "schema", "tables")
        raise v1_schema._refusal("schema", "tables")
    session, refused = classified(monkeypatch, body)
    assert refused.details == ("schema.user_columns", "schema.tables") and session.sql == SAVEPOINT


def test_without_a_savepoint_the_first_unmet_requirement_refuses_at_once(monkeypatch):
    reached = []

    def body():
        v1_schema._require(False, "catalog", "rules")
        reached.append(True)
        return ACTIVE
    session, refused = classified(monkeypatch, body, Session(refuse=True))
    assert (refused.reason, refused.details, reached) == ("inconsistent_schema", ("catalog.rules",), [])


def test_outside_classify_a_requirement_refuses_at_once():
    v1_schema._require(True, "anchor", "column")
    with pytest.raises(V1SchemaRefused, match="^inconsistent_schema$") as refused:
        v1_schema._require(False, "anchor", "column")
    assert refused.value.details == ("anchor.column",)


# ---------------------------------------------------------------- S, E and P judged in full (restore and rebind)
ROWS = {"revoke": 101, "quarantine": 102, "reinstate": 103, "schema": 300, "here": 400, "other": 401}
RELATIONS = {"users": 201, "account_sessions": 202, "account_security_events": 203,
             "account_security_admission": 204, "account_security_admission_aggregate": 205}
BODY = "reviewed body"


def _granted():
    columns = v1_schema.EXECUTOR_COLUMN_GRANTS_V4
    return {("schema", None, E, "USAGE", False, O), ("schema", None, S, "USAGE", False, O),
            ("schema", None, P, "USAGE", False, O),
            *((table, None, E, right, False, O) for table, rights in v1_schema.EXECUTOR_TABLE_GRANTS.items()
              for right in rights),
            *((table, column, E, right, False, O) for (table, right), names in columns.items() for column in names)}


def _dependencies():
    functions = {ROWS["revoke"]: S, ROWS["quarantine"]: P, ROWS["reinstate"]: P}
    return {(E, "pg_namespace", ROWS["schema"], "a"), (S, "pg_namespace", ROWS["schema"], "a"),
            (P, "pg_namespace", ROWS["schema"], "a"),
            *((E, "pg_proc", oid, "o") for oid in functions), *((caller, "pg_proc", oid, "a")
                                                               for oid, caller in functions.items()),
            *((E, "pg_class", oid, "a") for oid in RELATIONS.values())}


def principals(monkeypatch, *, login, active=True, dependencies=(), granted=None, edges=None, flags=None,
               missing=()):
    """_security_principals at the head (revocation and the operator functions), on scripted catalog rows: the
    restored state (S and P NOLOGIN) or the rebound one (S and P LOGIN, with CONNECT on this database)."""
    digest = hashlib.sha256(BODY.encode()).hexdigest()
    for name in ("REVOCATION_SOURCE_SHA256", "QUARANTINE_SOURCE_SHA256", "REINSTATE_SOURCE_SHA256"):
        monkeypatch.setattr(v1_schema, name, digest)
    monkeypatch.setattr(v1_schema, "_operator_role", lambda: P)
    definitions = {v1_schema.REVOCATION_FUNCTION: (ROWS["revoke"], v1_schema.REVOCATION_DEFINITION, S),
                   v1_schema.QUARANTINE_FUNCTION: (ROWS["quarantine"], v1_schema.OPERATOR_DEFINITION, P),
                   v1_schema.REINSTATE_FUNCTION: (ROWS["reinstate"], v1_schema.OPERATOR_DEFINITION, P)}
    present = {S: (login,) + (False,) * 6, E: (False,) * 7, P: (login,) + (False,) * 6, **(flags or {})}

    def rows(_session, sql, **params):
        if "FROM pg_roles WHERE rolname=ANY" in sql:
            return [(name, *values) for name, values in present.items()]
        if "pg_auth_members" in sql:
            return list(edges if edges is not None else [(E, O, False, False, True)])
        if "pg_default_acl" in sql:
            return []
        if "pg_shdepend" in sql:
            return list(_dependencies() | set(dependencies))
        if "pg_get_function_identity_arguments" in sql:
            if params["f"] in missing:
                return []
            oid, declared, caller = definitions[params["f"]]
            return [(oid, *declared, BODY, E, [[E, "EXECUTE", "false", E], [caller, "EXECUTE", "false", E]])]
        if "SELECT c.relname,c.oid FROM pg_class" in sql:
            return list(RELATIONS.items())
        if sql.startswith("SELECT oid FROM pg_namespace"):
            return [(ROWS["schema"],)]
        if sql.startswith("SELECT oid FROM pg_database"):
            return [(ROWS["here"],)]
        if "aclexplode(n.nspacl)" in sql:
            return list(_granted() if granted is None else granted)
        raise AssertionError(sql)
    monkeypatch.setattr(v1_schema, "_rows", rows)

    def body():
        v1_schema._security_principals(Session(), O, (S, E), [R, A], True, False, quarantining=True,
                                       active=active)
        return ACTIVE
    return classified(monkeypatch, body)[1]


def test_the_restored_state_names_only_the_fence_and_the_rebound_state_is_accepted(monkeypatch):
    # Restored with the latch active: S and P are NOLOGIN (the restore fence), which the classifier refuses by
    # design, and nothing else. Rebound: S and P LOGIN, a CONNECT grant on this database for each: accepted.
    restored = principals(monkeypatch, login=False)
    assert restored.details == ("principals.service.login", "principals.operator.login")
    connect = {(S, "pg_database", ROWS["here"], "a"), (P, "pg_database", ROWS["here"], "a")}
    assert principals(monkeypatch, login=True, dependencies=connect) == ACTIVE


def test_database_level_grants_are_named_by_whose_and_which_database(monkeypatch):
    found = principals(monkeypatch, login=True, dependencies={
        (S, "pg_database", ROWS["here"], "a"), (S, "pg_database", ROWS["other"], "a"),
        (E, "pg_database", ROWS["here"], "a"), (P, "pg_database", ROWS["here"], "o")})
    assert set(found.details) == {"principals.service.dependency_unexpected.pg_database.other_database.acl",
                                  "principals.executor.dependency_unexpected.pg_database.this_database.acl",
                                  "principals.operator.dependency_unexpected.pg_database.this_database.owner"}


def test_independent_departures_of_s_e_and_p_are_named_together(monkeypatch):
    granted = _granted() - {("schema", None, P, "USAGE", False, O)} | {
        ("account_sessions", None, S, "SELECT", False, O)}
    found = principals(
        monkeypatch, login=False, granted=granted,
        edges=[(E, O, False, False, True), (P, "kalillac_rehearsal_set_role", False, False, True)],
        flags={E: (False, True) + (False,) * 5},
        dependencies={(S, "pg_class", RELATIONS["account_sessions"], "a")})
    assert set(found.details) == {
        "principals.service.login", "principals.operator.login", "principals.executor.inherit",
        "principals.operator.membership.unexpected",
        "principals.service.dependency_unexpected.pg_class.acl",
        "principals.operator.grant_missing.schema", "principals.service.grant_unexpected.account_sessions.table"}


def test_a_missing_executor_function_is_named_and_judging_goes_on(monkeypatch):
    # Its dependencies, still recorded, are then unexpected: judged after it, and named too.
    connect = {(S, "pg_database", ROWS["here"], "a"), (P, "pg_database", ROWS["here"], "a")}
    found = principals(monkeypatch, login=True, dependencies=connect, missing={v1_schema.REINSTATE_FUNCTION})
    assert found.details == ("principals.function.v1_reinstate.count",
                             "principals.executor.dependency_unexpected.pg_proc.owner",
                             "principals.operator.dependency_unexpected.pg_proc.acl")


# ---------------------------------------------------------------- the 0011 boundary and R and A
def test_the_registration_boundary_names_the_check_that_refused(monkeypatch):
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

    class Boundary:
        def execute(self, statement, params=None):
            return Result([(A, False, False, False, False, False, False, False),
                           (R, False, False, False, False, False, True, False),
                           (O, False, False, False, False, False, False, False)])
    with pytest.raises(RegistrationUnavailable) as refused:      # A fenced NOLOGIN: refused, exactly as before
        registration_startup.effective_privileges(Boundary(), A, R, O)
    assert (refused.value.check, refused.value.retry, str(refused.value)) == (
        "registration_not_login", False, "registration_unavailable")


def test_the_authority_checks_are_named_together(monkeypatch):
    monkeypatch.setenv("KALILLAC_MIGRATION_APP_ROLE", R)
    monkeypatch.setenv("KALILLAC_MIGRATION_OWNER_ROLE", O)

    def boundary(session, role, runtime, owner):
        raise registration_startup._unavailable("registration_not_login")
    monkeypatch.setattr(registration_startup, "effective_privileges", boundary)

    def rows(_session, sql, **params):
        if "obj_description" in sql:
            return [('{"registration_role": "%s"}' % A,)]
        if "FROM pg_database WHERE datname=current_database()" in sql:
            return [(1,)]                        # the restored database owned by R or A
        return []
    monkeypatch.setattr(v1_schema, "_rows", rows)
    found = classified(monkeypatch, lambda: (v1_schema._authority(Session(), O), ACTIVE)[1])[1]
    assert found.details == ("authority.registration_boundary.registration_not_login", "authority.owned_database")


def test_every_check_of_the_boundary_is_named_from_the_vocabulary():
    source = (CANDIDATE / "kalillac_accounts" / "registration_startup.py").read_text(encoding="utf-8")
    body = source[source.index("def effective_privileges("):source.index("def _validate_aes_gcm(")]
    named = set(re.findall(r'_unavailable\("([a-z_]+)"\)', body))
    assert "RegistrationUnavailable()" not in body and len(re.findall(r"raise _unavailable\(", body)) == 24
    assert named <= set(v1_schema.REGISTRATION_CHECKS) and set(v1_schema.REGISTRATION_CHECKS) - named == {
        "security_definitions"}


# ---------------------------------------------------------------- nothing the database holds, and bounded
def test_the_details_name_nothing_the_database_holds(monkeypatch):
    found = principals(monkeypatch, login=True, dependencies={
        (S, "pg_database", ROWS["here"], "a"), (P, "pg_database", ROWS["here"], "a"),
        (SECRETS[0], "pg_secret_" + SECRETS[0], 7, "a"), (S, SECRETS[1], 8, "z")},
        granted=_granted() | {(SECRETS[1], None, E, "SELECT", False, O), (SECRETS[3], "c", S, "SELECT", False, O)})
    line = v1_schema.mismatches(found)
    assert "principals.unlisted.dependency_unexpected.unlisted.acl" in line
    assert "principals.executor.grant_unexpected.unlisted.table" in line
    assert "principals.service.grant_unexpected.unlisted.column" in line
    for secret in SECRETS + ("@", "://", "pg_secret", "kalillac_app", "kalillac_v1"):
        assert secret not in line
    forged = V1SchemaRefused("inconsistent_schema", (f"principals.{SECRETS[0]}.login", SECRETS[2], 7,
                                                     "catalog.rules"))
    assert v1_schema.mismatches(forged) == "principals.unlisted.login,unlisted.unlisted,unlisted,catalog.rules"
    assert v1_schema.mismatches(V1SchemaRefused("authority_roles_unconfigured")) == "none"


def test_the_vocabulary_is_fixed_identifiers_only():
    for word in v1_schema.vocabulary():
        assert re.fullmatch(r"[a-z][a-z0-9_]*", word), word
    assert v1_schema.listed("principals.service.dependency_unexpected.pg_database.other_database.acl")
    assert not v1_schema.listed("principals.kalillac_v1_service.login")


def test_the_details_are_bounded():
    refused = V1SchemaRefused("inconsistent_schema", [f"catalog.{table}.columns" for table in v1_schema.TABLES])
    line = v1_schema.mismatches(refused, limit=2)
    assert line.endswith(f" (+{len(v1_schema.TABLES) - 2} more)") and line.count(",") == 1


# ---------------------------------------------------------------- the transition's refusals
class Connection:
    def __init__(self, fail=False):
        self.sql, self.fail = [], fail

    def exec_driver_sql(self, sql):
        self.sql.append(sql)
        if self.fail:
            raise RuntimeError(SECRETS[2])


def test_a_refused_rebind_classifies_the_restored_state_it_started_from(monkeypatch):
    roles = {"owner": O}

    def fenced(_session):
        raise V1SchemaRefused("inconsistent_schema", ("principals.service.login", "principals.operator.login"))
    monkeypatch.setattr(v1_schema, "classify", fenced)
    connection = Connection()
    assert transition._restored(connection, object(), roles) == (
        "inconsistent_schema:principals.service.login,principals.operator.login")
    assert connection.sql == ["ROLLBACK TO SAVEPOINT kalillac_v1_rebind", "SET LOCAL ROLE kalillac_owner"]
    monkeypatch.setattr(v1_schema, "classify", lambda _session: ACTIVE)
    assert transition._restored(Connection(), object(), roles) == "accepted"
    assert transition._restored(Connection(fail=True), object(), roles) == "unreadable"


def test_the_rebind_savepoint_precedes_every_change():
    source = inspect.getsource(transition.rebind)
    savepoint = source.index('connection.exec_driver_sql("SAVEPOINT " + REBIND_SAVEPOINT)')
    assert savepoint < source.index("ALTER ROLE {role} LOGIN PASSWORD") < source.index(
        "UPDATE kalillac.account_security_activation")
    assert source.count('exec_driver_sql("SAVEPOINT') == 1 and "restored={_restored(connection, session, roles)}" in source


def test_the_transition_names_the_unmet_requirements():
    assert transition._named(V1SchemaRefused("authority_roles_unconfigured")) == ""
    assert transition._named(V1SchemaRefused("inconsistent_schema", ("catalog.rules", SECRETS[0]))) == (
        " mismatches=catalog.rules,unlisted")

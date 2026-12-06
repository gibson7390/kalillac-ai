"""The commercial catalog fingerprint and repair, without PostgreSQL: the vendored predecessor definitions,
the reviewed digests and grant sets, the classification table, the judgement of catalog facts and its diagnostics
(every departure named, from the fixed vocabulary alone), the repair plans and the operator command's
argument and report-path refusals. The catalog itself is exercised on PostgreSQL by
test_commercial_migration_repair_postgres.py."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import itertools
from pathlib import Path
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import commercial_catalog_support as support
from kalillac_billing import closure
from kalillac_db import commercial_catalog as catalog
from kalillac_db import commercial_repair as repair
from kalillac_db.commercial_catalog import (ABSENT, COMPLETE, CORRECTED, EARLY, NONE, ORIGINAL, PRESENT, TERMINAL,
                                             UNKNOWN,
                                            ACTIONS_0032 as A32, ACTIONS_0033 as A33)

CANDIDATE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "commercial_predecessors"
# `git ls-tree <commit> candidate/migrations/versions/` at the commits that defined them.
BLOBS = {"original_0030_91fcfcc.py": "e00c59ba0a2b2709c7dbf673bd9765a21c718ba1",
         "original_0032_eef5026.py": "f3ee5ff9455388fb5c43e6ab8a33526726b5f1e5"}

_spec = importlib.util.spec_from_file_location("commercial_schema_repair",
                                               CANDIDATE / "tools" / "commercial_schema_repair.py")
tool = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = tool
_spec.loader.exec_module(tool)

R29, R30, R31, R32 = catalog.BEFORE_REVISION, *catalog.COMMERCIAL_REVISIONS
R33, R34, R39 = catalog.TERMINAL_REVISIONS


def fixture(name):
    spec = importlib.util.spec_from_file_location(f"commercial_predecessor_{name[:-3]}", FIXTURES / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the vendored predecessors and the reviewed definitions ----------------------------------------------

@pytest.mark.parametrize("name", sorted(BLOBS))
def test_the_vendored_predecessors_are_the_historical_blobs(name):
    data = (FIXTURES / name).read_bytes()
    assert b"\r" not in data
    assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == BLOBS[name]


def test_the_original_guard_digest_is_the_vendored_body():
    original = fixture("original_0030_91fcfcc.py")
    assert original.BODY_SHA256 == catalog.ORIGINAL_GUARD_SHA256
    assert original.revision == R30 and original.TRIGGER_DEFINITION == catalog.migration(R30).TRIGGER_DEFINITION


def test_the_reviewed_guard_digests_come_from_the_migrations():
    digests = catalog.guard_digests()
    assert digests[COMPLETE] == closure.GUARD_SOURCE_SHA256 == closure.body_sha256()
    assert digests[TERMINAL] == "041170306e71d9a01cc031b6ac66d0361d2054408e7f83ef19a3fd2a58b6f0e2"   # 0033's body
    assert digests[CORRECTED] == "724e13751ead7bc0e44f9a020d2517b0c8565c7ea5a33b7f476716170922b998"
    assert len(set(digests.values())) == 4


def test_the_original_admin_grants_are_eef5026s():
    original = fixture("original_0032_eef5026.py")
    assert catalog.parse_grants(list(original.ADMIN_GRANTS)) == catalog.original_admin_grants()
    assert catalog.original_admin_grants() <= catalog.corrected_admin_grants()


def test_the_admin_grant_sets():
    base, fenced = catalog.corrected_admin_grants(), catalog.corrected_admin_grants(fenced=True)
    assert ("schema", "kalillac", "USAGE") in base
    assert ("function", "commercial_change_spending_hold", "EXECUTE") in base
    assert ("column", "account_billing", "checkout_escalation", "UPDATE") in fenced - base
    assert base not in catalog.incomplete_admin_grants() and fenced not in catalog.incomplete_admin_grants(True)
    assert base in catalog.incomplete_admin_grants(True)
    assert all(entry[1] not in catalog.EARLY_ADMIN_MISSING_TABLES
               for entry in min(catalog.incomplete_admin_grants(), key=len))


def test_the_check_renderings_match_postgresql():
    # As test_billing_closure_postgres reads it from PostgreSQL 16.
    assert catalog.any_check("kind", catalog.migration(R30).KINDS) == (
        "CHECK (((kind)::text = ANY ((ARRAY['refund'::character varying, 'dispute'::character varying,"
        " 'closed_account'::character varying])::text[])))")
    assert catalog.fence_check().startswith("CHECK (((checkout_escalation IS NULL) OR ((checkout_escalation)::text")


def test_the_corrected_0030_upgrade_is_recorded_from_its_own_file():
    columns, cap = repair.corrected_0030_upgrade()
    assert columns == catalog.CLOSURE_COLUMNS
    assert cap.strip().startswith("UPDATE kalillac.account_entitlements AS e")
    from alembic import op
    assert catalog.migration(R30).op is op            # The shared copy is never patched.


def test_the_guard_repair_statements_replace_only_the_body():
    m30 = catalog.migration(R30)
    statements = repair._guard_statements(m30)
    assert statements[1].startswith("CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard()")
    assert m30.BODY in statements[1] and statements[-1] == m30.POSTCONDITION
    # Nothing creates a trigger: the original's trigger is kept. The postcondition names the reviewed definition
    # only as the value pg_get_triggerdef must return.
    assert not any("CREATE TRIGGER" in statement for statement in statements[:-1])
    postcondition = statements[-1]
    assert postcondition.count("CREATE TRIGGER") == postcondition.count("pg_get_triggerdef(t.oid, false) = 'CREATE TRIGGER") == 1


# --- the classification table ----------------------------------------------------------------------------

HEAD_STATES = (COMPLETE, PRESENT, CORRECTED, A33)      # 0039: the complete closure guard
FENCE_STATES = (TERMINAL, PRESENT, CORRECTED, A33)     # 0033 and 0034: 0033's guard body

CASES = [
    ([R39], *HEAD_STATES, CORRECTED, PRESENT, catalog.HEAD),
    ([R39], *HEAD_STATES, NONE, PRESENT, catalog.HEAD),
    ([R39], *HEAD_STATES, EARLY, PRESENT, catalog.EARLY_ADMIN_GRANTS),
    ([R34], *FENCE_STATES, NONE, PRESENT, catalog.TERMINAL_PREDECESSOR),
    ([R33], *FENCE_STATES, NONE, ABSENT, catalog.TERMINAL_PREDECESSOR),
    ([R33], *FENCE_STATES, NONE, PRESENT, catalog.UNSUPPORTED_MIXED),
    ([R34], *FENCE_STATES, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R39], *HEAD_STATES, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R39], *FENCE_STATES, NONE, PRESENT, catalog.UNSUPPORTED_MIXED),    # recorded 0039, 0033's guard body
    ([R34], *HEAD_STATES, NONE, PRESENT, catalog.UNSUPPORTED_MIXED),     # 0039's body below 0039
    ([R33], *HEAD_STATES, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], CORRECTED, PRESENT, CORRECTED, A32, NONE, ABSENT, catalog.CORRECTED_0032),
    ([R32], CORRECTED, PRESENT, CORRECTED, A32, CORRECTED, ABSENT, catalog.CORRECTED_0032),
    ([R32], CORRECTED, PRESENT, CORRECTED, A32, EARLY, ABSENT, catalog.EARLY_ADMIN_GRANTS),
    ([R31], CORRECTED, PRESENT, ABSENT, ABSENT, NONE, ABSENT, catalog.CORRECTED_PARTIAL),
    ([R30], CORRECTED, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.CORRECTED_PARTIAL),
    ([R32], ORIGINAL, PRESENT, ORIGINAL, A32, ORIGINAL, ABSENT, catalog.ORIGINAL_0032),         # eef5026
    ([R32], ORIGINAL, PRESENT, ORIGINAL, A32, NONE, ABSENT, catalog.ORIGINAL_0032),
    ([R32], ORIGINAL, PRESENT, CORRECTED, A32, NONE, ABSENT, catalog.ORIGINAL_0032),       # 0031 then 1d0e118
    ([R32], ORIGINAL, PRESENT, ABSENT, ABSENT, NONE, ABSENT, catalog.ORIGINAL_PARTIAL),     # d96edf8
    ([R32], ORIGINAL, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.ORIGINAL_PARTIAL),      # 91fcfcc
    ([R30], ORIGINAL, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.ORIGINAL_PARTIAL),
    ([R31], ORIGINAL, PRESENT, ABSENT, ABSENT, NONE, ABSENT, catalog.ORIGINAL_PARTIAL),
    ([R30], ABSENT, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.STUB_ONLY),               # dfc28b5
    ([R32], ABSENT, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.STUB_ONLY),
    ([R29], ABSENT, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.BEFORE_COMMERCIAL),
    (["0028_account_profiles"], ABSENT, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.BEFORE_COMMERCIAL),
    ([R32], CORRECTED, PRESENT, ORIGINAL, A32, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], ABSENT, PRESENT, ABSENT, ABSENT, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], ABSENT, ABSENT, ORIGINAL, A32, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], CORRECTED, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R30], ORIGINAL, PRESENT, ABSENT, ABSENT, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R29], CORRECTED, ABSENT, ABSENT, ABSENT, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R33], ORIGINAL, PRESENT, ORIGINAL, A32, ORIGINAL, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], *HEAD_STATES, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], CORRECTED, PRESENT, CORRECTED, ABSENT, NONE, ABSENT, catalog.UNSUPPORTED_MIXED),
    ([R32], UNKNOWN, PRESENT, CORRECTED, A32, NONE, ABSENT, catalog.UNKNOWN_STATE),
    ([R39], *HEAD_STATES, UNKNOWN, PRESENT, catalog.UNKNOWN_STATE),
    ([R39], COMPLETE, PRESENT, CORRECTED, A33, NONE, UNKNOWN, catalog.UNKNOWN_STATE),
    ([], *HEAD_STATES, NONE, PRESENT, catalog.UNKNOWN_STATE),
    ([R39, R34], *HEAD_STATES, NONE, PRESENT, catalog.UNKNOWN_STATE),
]


@pytest.mark.parametrize("revisions, c0030, c0031, c0032, actions, admin, c0034, expected", CASES)
def test_the_classification_table(revisions, c0030, c0031, c0032, actions, admin, c0034, expected):
    classification, reasons, installed = catalog.classify(revisions, c0030, c0031, c0032, actions, admin, c0034)
    assert classification == expected
    assert (installed is None) == (classification in (catalog.UNSUPPORTED_MIXED, catalog.UNKNOWN_STATE))
    assert bool(reasons) == (classification in (catalog.UNSUPPORTED_MIXED, catalog.UNKNOWN_STATE))
    assert all(reason.replace("_", "").isalnum() for reason in reasons)


def test_the_head_is_the_last_terminal_revision():
    assert catalog.HEAD_REVISION == R39 == catalog.GUARD_REVISION
    preflight = importlib.util.spec_from_file_location("preflight_head",
                                                       CANDIDATE.parent / "deploy" / "commercial" / "preflight.py")
    module = importlib.util.module_from_spec(preflight)
    preflight.loader.exec_module(module)
    assert module.HEAD == catalog.HEAD_REVISION


# --- repair plans ------------------------------------------------------------------------------------------

def fp(revisions, c0030, c0031, c0032, actions, admin, c0034=ABSENT, role=None):
    classification, reasons, installed = catalog.classify(revisions, c0030, c0031, c0032, actions, admin, c0034)
    return catalog.Fingerprint(revisions[0] if len(revisions) == 1 else None, c0030, c0031, c0032, actions, c0034,
                               admin, role, True if role else None, None, classification, installed, reasons)


def test_the_plan_for_the_original_0032():
    plan = repair.plan(fp([R32], ORIGINAL, PRESENT, ORIGINAL, A32, ORIGINAL, role="kalillac_admin"))
    assert plan.steps == [repair.ADD_CLOSURE_COLUMNS, repair.CAP_ENTITLEMENTS, repair.REPLACE_GUARD_BODY,
                          repair.CREATE_HOLD_FUNCTION, repair.GRANT_ADMIN_PRIVILEGES, repair.VERIFY]
    assert plan.target_revision is None and plan.expected == catalog.CORRECTED_0032


@pytest.mark.parametrize("finance, installed", [(False, R30), (True, R31)])
def test_the_plan_for_a_placeholder_era_original_0030(finance, installed):
    plan = repair.plan(fp([R32], ORIGINAL, PRESENT if finance else ABSENT, ABSENT, ABSENT, NONE))
    assert plan.steps == [repair.ADD_CLOSURE_COLUMNS, repair.CAP_ENTITLEMENTS, repair.REPLACE_GUARD_BODY,
                          repair.RESTAMP_REVISION, repair.VERIFY]
    assert plan.target_revision == installed and plan.expected == catalog.CORRECTED_PARTIAL


@pytest.mark.parametrize("revision", catalog.COMMERCIAL_REVISIONS)
def test_the_plan_for_placeholders_only_restamps(revision):
    plan = repair.plan(fp([revision], ABSENT, ABSENT, ABSENT, ABSENT, NONE))
    assert (plan.steps, plan.target_revision, plan.expected) == (
        [repair.RESTAMP_REVISION, repair.VERIFY], R29, catalog.BEFORE_COMMERCIAL)


def test_the_plan_for_incomplete_admin_grants_at_the_head():
    plan = repair.plan(fp([R39], *HEAD_STATES, EARLY, PRESENT, role="kalillac_admin"))
    assert (plan.steps, plan.target_revision, plan.expected) == (
        [repair.GRANT_ADMIN_PRIVILEGES, repair.VERIFY], None, catalog.HEAD)


@pytest.mark.parametrize("state", [
    ([R39], *HEAD_STATES, NONE, PRESENT), ([R34], *FENCE_STATES, NONE, PRESENT),
    ([R32], CORRECTED, PRESENT, CORRECTED, A32, NONE),
    ([R31], CORRECTED, PRESENT, ABSENT, ABSENT, NONE), ([R29], ABSENT, ABSENT, ABSENT, ABSENT, NONE)])
def test_a_reviewed_state_needs_no_repair(state):
    found = fp(*state)
    assert repair.plan(found) == repair.Plan([], None, found.classification)


@pytest.mark.parametrize("state", [
    ([R32], CORRECTED, PRESENT, ORIGINAL, A32, NONE), ([R32], UNKNOWN, PRESENT, CORRECTED, A32, NONE),
    ([R33], ORIGINAL, PRESENT, ORIGINAL, A32, ORIGINAL), ([], *HEAD_STATES, NONE, PRESENT)])
def test_unsupported_and_unknown_states_are_refused(state):
    with pytest.raises(repair.RepairRefused) as refused:
        repair.plan(fp(*state))
    assert refused.value.code == "unsupported_state"


def test_only_this_releases_revisions_below_0030_count_as_before_commercial():
    predecessors = repair.release_predecessors()
    assert R29 in predecessors
    assert not predecessors & set(catalog.COMMERCIAL_REVISIONS + catalog.TERMINAL_REVISIONS)
    # The unfinished S4 branch's colliding revisions (docs/COMMERCIAL_MIGRATION_RECOVERY.md).
    assert not predecessors & {"0030_service_gate_key_state", "0031_v1_service_gate"}


def test_the_administration_role_must_match_the_setting_and_be_isolated():
    found = fp([R32], ORIGINAL, PRESENT, ORIGINAL, A32, ORIGINAL, role="kalillac_admin")
    assert repair._admin_role(found, None) == repair._admin_role(found, "kalillac_admin") == "kalillac_admin"
    with pytest.raises(repair.RepairRefused, match="admin_role_mismatch"):
        repair._admin_role(found, "kalillac_other")
    with pytest.raises(repair.RepairRefused, match="admin_role_not_isolated"):
        repair._admin_role(catalog.Fingerprint(**{**found.__dict__, "admin_isolated": False}), None)
    with pytest.raises(repair.RepairRefused, match="admin_role_invalid"):
        repair._admin_role(catalog.Fingerprint(**{**found.__dict__, "admin_role": "Bad-Name"}), None)


def test_sqlite_is_never_judged_or_repaired():
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        found = catalog.fingerprint(connection, [R32])
    assert found.classification == catalog.UNKNOWN_STATE and found.reasons == ("unsupported_database",)
    with Session(engine) as session, pytest.raises(repair.RepairRefused, match="unsupported_database"):
        repair.begin(session, read_only=True)
    engine.dispose()


# --- I: every reviewed statement reaches PostgreSQL as written (hosted run 47587973905) ----------------------

def _repair_statements():
    """Every statement the repair sends through _ddl, from the migrations themselves."""
    m30 = catalog.migration("0030_commercial_billing_closure")
    m32 = catalog.migration("0032_commercial_support_admin")
    columns, _cap = repair.corrected_0030_upgrade()
    return {
        "add_closure_columns": [f"ALTER TABLE kalillac.account_billing ADD COLUMN {n} {k}" for n, k in columns],
        "replace_closure_guard_body": repair._guard_statements(m30),
        "create_spending_hold_function": [m32.HOLD_FUNCTION_BODY],
        "grant_reviewed_admin_privileges": list(m32.admin_grant_statements("kalillac_admin")),
        "verify_reviewed_catalog": [m30.POSTCONDITION, catalog.migration("0033_commercial_closure_terminal")
                                    .postcondition(), catalog.migration(catalog.GUARD_REVISION).postcondition()],
    }


def test_the_repair_sends_its_statements_without_parameter_parsing():
    """The cause of I: exec_driver_sql gives the driver an empty parameter set unless told otherwise, and psycopg
    then parses `%` (the corrected guard body's `account_billing%ROWTYPE`) as a placeholder: ProgrammingError on
    every original-0030 repair, before PostgreSQL saw the statement (no SQLSTATE)."""
    from psycopg import ProgrammingError, _queries, adapt
    statements = _repair_statements()
    guard = statements["replace_closure_guard_body"][1]
    assert "%ROWTYPE" in guard
    with pytest.raises(ProgrammingError, match="placeholders"):
        _queries.PostgresQuery(adapt.Transformer()).convert(guard, {})     # what the repair sent before
    for step, sent in statements.items():
        for statement in sent:
            _queries.PostgresQuery(adapt.Transformer()).convert(statement, None)   # sent as written: accepted

    class Connection:
        def __init__(self):
            self.calls = []

        def exec_driver_sql(self, statement, parameters=None, execution_options=None):
            self.calls.append((statement, parameters, execution_options))

    class FakeSession:
        def __init__(self):
            self.bound = Connection()

        def connection(self):
            return self.bound

    session = FakeSession()
    repair._ddl(session, guard)
    assert session.bound.calls == [(guard, None, {"no_parameters": True})]


def test_an_unexpected_failure_names_its_step_and_sqlstate_never_its_text(monkeypatch):
    """Sanitized diagnostics: the error class, the fixed step and the SQLSTATE (or `none` when the driver refused
    before the server answered); never the exception's message, which can carry SQL or connection details."""
    from types import SimpleNamespace
    from kalillac_db import commercial_repair

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def begin(self):
            return self

    secret = "postgresql://kalillac_migrate:hunter2@db/kalillac account 7d0c0de0"
    for sqlstate, shown in ((None, "none"), ("42P01", "42P01"), ("bad state; DROP", "none")):
        def run(session, *, apply, reporting):
            with commercial_repair._step(commercial_repair.REPLACE_GUARD_BODY):
                error = RuntimeError(secret)
                error.orig = SimpleNamespace(sqlstate=sqlstate)
                raise error
        monkeypatch.setattr(commercial_repair, "begin", lambda session, read_only: None)
        monkeypatch.setattr(commercial_repair, "run", run)
        out = io.StringIO()
        code = tool.run(["--apply"], factory=Session, out=out)
        assert (code, out.getvalue()) == (tool.EXIT_FAILED, "unexpected_error RuntimeError"
                                          f" step=replace_closure_guard_body sqlstate={shown} rolled_back\n")
    # The innermost step is the one named.
    with pytest.raises(RuntimeError) as raised:
        with commercial_repair._step("verify_reviewed_catalog"):
            with commercial_repair._step("fingerprint"):
                raise RuntimeError("x")
    assert raised.value.repair_step == "fingerprint"


# --- the operator command ----------------------------------------------------------------------------------

class NoDatabase:
    def __call__(self):
        raise AssertionError("the command must refuse before opening the database")


def command(*argv):
    out = io.StringIO()
    return tool.run(list(argv), factory=NoDatabase(), out=out), out.getvalue()


def test_the_command_is_a_dry_run_by_default():
    args = tool.parse([])
    assert args.apply is False and args.report is None
    assert tool.parse(["--apply"]).apply is True


def test_the_command_refuses_bad_arguments_before_the_database(tmp_path):
    assert command("--apply", "--unknown") == (tool.EXIT_REFUSED, "refused invalid_arguments\n")
    assert command("--report", str(tmp_path / "r.json")) == (tool.EXIT_REFUSED, "refused report_requires_apply\n")
    existing = tmp_path / "existing.json"
    existing.write_text("{}", encoding="utf-8")
    assert command("--apply", "--report", str(existing)) == (tool.EXIT_REFUSED, "refused report_exists\n")
    assert existing.read_text(encoding="utf-8") == "{}"
    missing = tmp_path / "missing" / "r.json"
    assert command("--apply", "--report", str(missing)) == (tool.EXIT_REFUSED, "refused report_directory_missing\n")
    assert not missing.parent.exists()


def test_the_report_is_created_exclusively(tmp_path):
    found = fp([R32], ORIGINAL, PRESENT, ORIGINAL, A32, NONE)
    outcome = repair.Outcome(before=found, plan=repair.plan(found), after=found, closed_with_live_subscription=0,
                             closed_with_pending_checkout=0)
    path = tmp_path / "report.json"
    tool.write_report(path, outcome)
    assert path.read_bytes().endswith(b"}\n") and b"\r" not in path.read_bytes()
    with pytest.raises(FileExistsError):
        tool.write_report(path, outcome)


# --- the judgement and its diagnostics, without PostgreSQL ------------------------------------------------
# commercial_catalog_support.head_facts() is the head as the reviewed expectation describes it; each MUTATIONS
# entry is one independent departure. The gate accepts only the classification `head`; the details name every
# departure, from the fixed vocabulary alone (commercialcheck.py prints them in its refusal).

# Two departures of the same fact (one column's catalog tuple) overwrite each other; every other pair is independent.
SAME_FACT = {frozenset({"identity_default", "identity_missing"})}


def judged(*names, revision=R39):
    return catalog.judge(support.mutated(names), [revision])


def test_the_reviewed_head_catalog_is_accepted_with_nothing_to_report():
    found = judged()
    assert (found.classification, found.reasons, found.details) == (catalog.HEAD, (), ())
    assert (found.c0030, found.c0031, found.c0032, found.audit_actions, found.c0034, found.admin_grants) == (
        COMPLETE, PRESENT, CORRECTED, A33, PRESENT, CORRECTED)
    assert catalog.diagnostic(found) == (
        "classification=head revision=0039_billing_closure_guard states=c0030:complete,c0031:present,"
        "c0032:corrected,audit_actions:0033,c0034:present,admin_grants:corrected reasons=none details=none")


@pytest.mark.parametrize("name", sorted(support.MUTATIONS))
def test_each_departure_is_refused_and_named(name):
    found = judged(name)
    assert found.classification != catalog.HEAD and found.reasons
    assert set(support.MUTATIONS[name][1]) <= set(found.details), found.details
    assert all(catalog.listed(detail) for detail in found.details)
    assert set(found.reasons) <= catalog.REASONS
    line = catalog.diagnostic(found)
    assert all(detail in line for detail in support.MUTATIONS[name][1]) and "unlisted" not in line


def test_independent_departures_are_reported_together():
    names = ("hold_arguments", "month_start_name", "identity_default", "kind_rendering", "action_rendering",
             "second_runtime_grantee", "trigger_disabled", "admin_grant_missing", "index_missing")
    found = judged(*names)
    assert found.classification == catalog.UNKNOWN_STATE
    wanted = [detail for name in names for detail in support.MUTATIONS[name][1]]
    assert set(wanted) <= set(found.details)
    for reason in ("hold_function_unrecognized", "finance_controls_unrecognized", "case_kinds_unrecognized",
                   "audit_actions_unrecognized", "support_tables_unrecognized", "guard_trigger_unrecognized",
                   "admin_grants_unrecognized"):
        assert reason in found.reasons
    line = catalog.diagnostic(found)
    assert all(detail in line for detail in wanted) and "details_omitted" not in line


@pytest.mark.parametrize("first,second", [pair for pair in itertools.combinations(sorted(support.MUTATIONS), 2)
                                          if frozenset(pair) not in SAME_FACT])
def test_any_two_departures_are_both_refused_and_both_named(first, second):
    found = judged(first, second)
    assert found.classification != catalog.HEAD
    assert set(support.MUTATIONS[first][1] + support.MUTATIONS[second][1]) <= set(found.details)


@pytest.mark.parametrize("revision", catalog.TERMINAL_REVISIONS[:-1] + catalog.COMMERCIAL_REVISIONS)
def test_the_head_catalog_at_another_revision_is_refused(revision):
    found = judged(revision=revision)
    assert found.classification != catalog.HEAD and found.reasons


def test_a_base_table_that_is_missing_or_owned_by_another_role_is_named():
    facts = support.head_facts()
    del facts["relations"]["billing_cases"]
    facts["relations"]["finance_reservations"] = ("r", "kalillac_app")
    found = catalog.judge(facts, [R39])
    assert found.classification == catalog.UNKNOWN_STATE and found.reasons == ("base_schema_unrecognized",)
    assert found.details == ("base.billing_cases.missing", "base.finance_reservations.owner")


def test_the_diagnostic_names_nothing_the_database_holds():
    found = catalog.judge(support.hostile(support.mutated(("hold_arguments", "month_start_name"))), [R39])
    line = catalog.diagnostic(found)
    assert found.classification != catalog.HEAD
    assert "c0032.function.commercial_change_spending_hold.arguments" in line
    assert "c0032.support_requests.constraint_unexpected" in line and "c0032.support_requests.index_unexpected" in line
    for secret in support.SECRETS + ("@", "://", "CHECK", "kalillac_app", "kalillac_admin"):
        assert secret not in line
    # A Fingerprint carrying anything else (a role, a revision, a reason or a detail that is not a fixed identifier)
    # is shown as `unlisted`.
    forged = catalog.Fingerprint(support.SECRETS[2], support.SECRETS[0], PRESENT, "hunter2", A33, PRESENT, CORRECTED,
                                 support.SECRETS[1], True, support.SECRETS[1], "hunter2", None,
                                 (support.SECRETS[3], "c0032_unknown"),
                                 (f"c0032.{support.SECRETS[1]}.missing", "admin.role_not_isolated"))
    line = catalog.diagnostic(forged)
    assert all(secret not in line for secret in support.SECRETS)
    assert line == ("classification=unlisted revision=unlisted states=c0030:unlisted,c0031:present,c0032:unlisted,"
                    "audit_actions:0033,c0034:present,admin_grants:corrected reasons=unlisted,c0032_unknown"
                    " details=unlisted,admin.role_not_isolated")


def test_the_vocabulary_is_fixed_identifiers_only():
    for token in catalog.vocabulary() | catalog.REASONS | catalog.STATES | catalog.CLASSIFICATIONS:
        assert token.replace("_", "").isalnum() and token == token.lower(), token
    assert not catalog.listed("c0032.unknown_table.missing") and catalog.listed("admin.role_not_isolated")


def test_the_diagnostic_line_is_bounded():
    details = tuple(f"c0032.support_requests.column.{name}.type" for name in catalog.COLUMNS["support_requests"])
    found = catalog.Fingerprint(R39, UNKNOWN, PRESENT, UNKNOWN, A33, PRESENT, CORRECTED, None, None, None,
                                catalog.UNKNOWN_STATE, None, ("c0032_unknown",), details)
    line = catalog.diagnostic(found, limit=3)
    assert line.endswith(f" details_omitted={len(details) - 3}") and details[2] in line and details[3] not in line


def test_the_hold_routine_arguments_are_compared_by_position():
    # The fingerprint compared `proargtypes::oid[]` with ARRAY[...]::oid[]. proargtypes is an oidvector, subscripted
    # from 0; the cast keeps that lower bound and array equality compares lower bounds, so the reviewed routine
    # (whose exact signature the preflight resolves with to_regprocedure) was never recognized. The count and each
    # position are compared now: still exactly (boolean, bigint, timestamptz), and nothing else.
    seen = []

    def rows(sql):
        seen.append(sql)
        return []
    catalog._facts(rows)
    query = next(sql for sql in seen if "pg_get_function_identity_arguments" in sql)
    assert "::pg_catalog.oid[]" not in query and "p.pronargs = 3 AND " in query
    for position, name in enumerate(("boolean", "bigint", "timestamp with time zone")):
        assert f"p.proargtypes[{position}] = '{name}'::pg_catalog.regtype::pg_catalog.oid" in query
    assert catalog.migration(R32).HOLD_FUNCTION_BODY.lstrip().startswith(
        "CREATE FUNCTION kalillac.commercial_change_spending_hold(p_paused boolean, p_revision bigint,"
        " p_now timestamptz)")
    assert catalog.HOLD_NAME + "(boolean,bigint,timestamptz)" in catalog.migration(R34).HOLD_FUNCTION


# ---- restored IN-list checks (hosted run 47585051942) ----------------------------------------------------------
# pg_restore renders an IN-list check on a character varying column otherwise than the migration did (the V1
# classifier's case). Each of the three checks compared exactly accepts that one reviewed rendering too; anything
# else is refused and named as before.

KIND_RESTORED = ("CHECK (((kind)::text = ANY (ARRAY[('refund'::character varying)::text,"
                 " ('dispute'::character varying)::text, ('closed_account'::character varying)::text])))")


def _checks():
    m30, m33, m34 = catalog.migration(R30), catalog.migration(R33), catalog.migration(R34)
    return {"kind": ("billing_cases", catalog.KIND_CHECK, "kind", m30.KINDS, "c0030"),
            "escalation": ("account_billing", m34.ESCALATION_CHECK, m34.ESCALATION, m34.ESCALATIONS, "c0034"),
            "action": ("admin_audit_events", catalog.ACTION_CHECK, "action", m33.ACTIONS, "audit_actions")}


def _restored_facts(*which):
    facts = support.head_facts()
    for key in which:
        table, name, column, values, _component = _checks()[key]
        rendering = catalog.fence_checks()[1] if key == "escalation" else catalog.any_check_restored(column, values)
        facts["constraints"][table][name] = ("c", rendering)
    return facts


def test_the_restored_renderings_are_pinned():
    assert catalog.any_checks("kind", catalog.migration(R30).KINDS) == (
        catalog.any_check("kind", catalog.migration(R30).KINDS), KIND_RESTORED)
    m34 = catalog.migration(R34)
    assert catalog.fence_checks()[0] == catalog.fence_check()
    assert catalog.fence_checks()[1] == ("CHECK (((checkout_escalation IS NULL) OR ((checkout_escalation)::text = ANY"
                                         " (ARRAY[" + ", ".join(f"('{v}'::character varying)::text"
                                                                 for v in m34.ESCALATIONS) + "]))))")


@pytest.mark.parametrize("which", [("kind", "escalation", "action"), ("kind",), ("escalation",), ("action",)])
def test_a_restored_head_is_the_head(which):
    found = catalog.judge(_restored_facts(*which), [R39])
    assert (found.classification, found.reasons, found.details) == (catalog.HEAD, (), ())
    assert (found.c0030, found.c0034, found.audit_actions) == (COMPLETE, PRESENT, A33)


def test_a_restored_database_before_0030_is_still_recognized_as_without_it():
    facts = {"functions": {}, "triggers": [], "columns": {}, "constraints": {"billing_cases": {
        catalog.KIND_CHECK: ("c", catalog.any_check_restored("kind", catalog.migration(R30).KINDS_BEFORE))}}}
    assert catalog._c0030(facts, support.KEEPER, catalog._Notes()) == ABSENT


def _departures(key):
    table, name, column, values, component = _checks()[key]
    render = (lambda vs: catalog.fence_check(lambda c, _v: catalog.any_check_restored(c, vs))) \
        if key == "escalation" else (lambda vs: catalog.any_check_restored(column, vs))
    restored = render(values)
    return {
        "added": render((*values, "other")),
        "altered": render((values[0] + "_altered", *values[1:])),
        "removed": render(values[1:]),
        "reordered": render(tuple(reversed(values))),
        "unreviewed": restored.replace("('", "'").replace("'::character varying)::text", "'::text"),
        "not_valid": restored + " NOT VALID",
        "dropped": None,
    }


@pytest.mark.parametrize("key", ["kind", "escalation", "action"])
@pytest.mark.parametrize("departure", ["added", "altered", "removed", "reordered", "unreviewed", "not_valid",
                                       "dropped"])
def test_any_other_definition_of_a_restored_check_is_refused_and_named(key, departure):
    table, name, _column, _values, component = _checks()[key]
    facts = _restored_facts("kind", "escalation", "action")
    definition = _departures(key)[departure]
    if definition is None:
        del facts["constraints"][table][name]
    else:
        facts["constraints"][table][name] = ("c", definition)
    found = catalog.judge(facts, [R39])
    assert found.classification != catalog.HEAD and found.reasons
    aspect = "missing" if departure == "dropped" else "definition"
    assert f"{component}.{table}.constraint.{name}.{aspect}" in found.details, found.details
    assert all(catalog.listed(detail) for detail in found.details)

"""Unit tests for the migration window's and recovery helpers: recoverycheck.py, provision_roles.py and
restorecheck.py.

    python -m pytest deploy/release/tests/test_window_helpers.py -v

The window itself (window.sh: fence, recovery point, migration, activation) and a real restore need systemd
and PostgreSQL; they are exercised by hosted rehearsals, never here.
"""
import importlib.util
import io
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location("kdt_" + name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recoverycheck = load("recoverycheck")
provision_roles = load("provision_roles")

POINT = "0123456789abcdef0123456789abcdef"
SHA = "54e38ecf36a4a25db20946019dd298311a632c1d"
FENCED = "2026-12-20T03:00:00Z"


def inspection(**overrides):
    result = {"status": "contents_verified", "point": POINT, "created_at": "2026-12-20T03:05:00Z",
              "source_sha": SHA, "revision": "0015_finance_ledger", "configuration": ["KALILLAC_DB_NAME"],
              "key_versions": [], "postgres_major": 16, "file_entries": 12}
    result.update(overrides)
    return "progress line\n" + json.dumps(result) + "\n"


def verify(text, **kwargs):
    arguments = {"point": POINT, "source_sha": SHA, "revision": "0015_finance_ledger", "not_before": FENCED}
    arguments.update(kwargs)
    return recoverycheck.check(text, **arguments)


# ---------------------------------------------------------------- recoverycheck
def test_a_point_verified_with_the_identity_after_the_fence_is_accepted():
    assert verify(inspection())["point"] == POINT


def test_a_point_created_in_the_same_second_as_the_fence_is_accepted():
    verify(inspection(created_at=FENCED))


@pytest.mark.parametrize("overrides, reason", [
    ({"status": "ciphertext_verified"}, "not contents_verified"),
    ({"point": "f" * 32}, "another point"),
    ({"source_sha": "f" * 40}, "previous release"),
    ({"revision": "0034_commercial_checkout_fence"}, "revision the migration starts from"),
    ({"postgres_major": 15}, "PostgreSQL 16"),
    ({"postgres_major": "16"}, "PostgreSQL 16"),
    ({"created_at": "2026-12-20T02:59:59Z"}, "before the database was fenced"),
    ({"created_at": "2026-12-20 03:05:00"}, "not a timestamp"),
    ({"file_entries": None}, "incomplete"),
])
def test_an_inspection_that_does_not_prove_this_window_is_refused(overrides, reason):
    with pytest.raises(recoverycheck.Refused, match=reason):
        verify(inspection(**overrides))


@pytest.mark.parametrize("text", ["", "\n\n", "not json\n", "[1, 2]\n"])
def test_output_without_a_result_object_is_refused(text):
    with pytest.raises(recoverycheck.Refused):
        verify(text)


def test_only_the_last_line_counts():
    good = json.loads(inspection().splitlines()[-1])
    text = json.dumps(good) + "\n" + json.dumps({"status": "incomplete_backup", "point": POINT}) + "\n"
    with pytest.raises(recoverycheck.Refused, match="not contents_verified"):
        verify(text)


@pytest.mark.parametrize("kwargs", [{"point": "ABC"}, {"source_sha": "54e38ecf"}, {"revision": "bad revision"},
                                    {"not_before": "yesterday"}])
def test_malformed_arguments_are_refused(kwargs):
    with pytest.raises(recoverycheck.Refused):
        verify(inspection(), **kwargs)


def test_main_prints_one_verdict_and_its_exit_status(capsys):
    argv = ["--point", POINT, "--source-sha", SHA, "--revision", "0015_finance_ledger", "--not-before", FENCED]
    assert recoverycheck.main(argv, stdin=io.StringIO(inspection())) == 0
    assert capsys.readouterr().out == f"RECOVERY_POINT_VERIFIED {POINT}\n"
    assert recoverycheck.main(argv, stdin=io.StringIO(inspection(status="ciphertext_verified"))) == 2
    assert capsys.readouterr().out.startswith("REFUSED: ")


# ---------------------------------------------------------------- provision_roles
def row(name, **overrides):
    value = {"name": name, "exists": True, "login": False, "inherit": False, "attributes": False,
             "member_of": 0, "members": 0, "dependencies": 0}
    value.update(overrides)
    return value


class FakePsql:
    """Answers the state query from a catalog it keeps; the create statement adds the role."""

    def __init__(self, catalog, fail_create=False):
        self.catalog = catalog
        self.fail_create = fail_create
        self.calls = []

    def run(self, sql, *, read_only):
        self.calls.append((read_only, sql))
        if read_only:
            assert "json_agg" in sql
            names = [part.split("'")[1] for part in sql.split("VALUES ", 1)[1].split(")")[0:-1] if "'" in part]
            return json.dumps([self.catalog.get(n, {"name": n, "exists": False, "login": False, "inherit": False,
                                                    "attributes": False, "member_of": 0, "members": 0,
                                                    "dependencies": 0}) for n in sorted(names)])
        if self.fail_create:
            raise RuntimeError("psql failed")
        for statement in sql.split("; DO "):
            name = statement.split("rolname = '")[1].split("'")[0]
            assert f"CREATE ROLE {name} {provision_roles.ATTRIBUTES}" in statement
            self.catalog.setdefault(name, row(name))
        return ""


def run(action, wanted, psql):
    return provision_roles.run(action, wanted, psql)


def test_plan_reports_absent_roles_and_changes_nothing():
    psql = FakePsql({})
    report, status = run("plan", [("kalillac_operator", "operator")], psql)
    assert status == 0 and report == [{"role": "operator", "name": "kalillac_operator", "state": "absent"}]
    assert all(read_only for read_only, _ in psql.calls)


def test_apply_creates_only_absent_roles_with_the_required_shape_and_checks_again():
    psql = FakePsql({"kalillac_admin": row("kalillac_admin")})
    report, status = run("apply", [("kalillac_operator", "operator"), ("kalillac_admin", "admin")], psql)
    assert status == 0 and {e["state"] for e in report} == {"ready"}
    writes = [sql for read_only, sql in psql.calls if not read_only]
    assert len(writes) == 1 and "kalillac_operator" in writes[0] and "kalillac_admin" not in writes[0]
    assert "NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS" in writes[0]
    assert psql.calls[-1][0] is True


def test_apply_with_every_role_ready_writes_nothing():
    psql = FakePsql({"kalillac_operator": row("kalillac_operator")})
    assert run("apply", [("kalillac_operator", "operator")], psql)[1] == 0
    assert all(read_only for read_only, _ in psql.calls)


@pytest.mark.parametrize("overrides, reason", [
    ({"login": True}, "can log in"),
    ({"attributes": True}, "has a role attribute"),
    ({"member_of": 1}, "is a member of another role"),
    ({"inherit": True}, "inherits"),
    ({"members": 1}, "has members"),
    ({"dependencies": 3}, "owns or is granted something"),
])
def test_an_existing_operator_role_of_the_wrong_shape_is_refused_and_never_altered(overrides, reason):
    psql = FakePsql({"p": row("p", **overrides)})
    report, status = run("apply", [("p", "operator"), ("d", "admin")], psql)
    assert status == 2 and report[0]["state"] == "WRONG" and reason in report[0]["reasons"]
    assert all(read_only for read_only, _ in psql.calls)


def test_the_admin_role_follows_0032_rules_only():
    # 0032 checks login, attributes and memberships of the role itself; inheritance and members are allowed
    # (the administration login is a member of it).
    psql = FakePsql({"d": row("d", inherit=True, members=1)})
    assert run("plan", [("d", "admin")], psql)[1] == 0
    psql = FakePsql({"d": row("d", login=True)})
    assert run("plan", [("d", "admin")], psql)[1] == 2


def test_a_create_that_does_not_produce_a_ready_role_fails():
    psql = FakePsql({}, fail_create=True)
    with pytest.raises(RuntimeError):
        run("apply", [("p", "operator")], psql)


@pytest.mark.parametrize("argv", [
    ["plan", "--db-os-user", "postgres", "--database", "kalillac", "--operator-role", "Bad"],
    ["plan", "--db-os-user", "postgres", "--database", "kalillac", "--operator-role", "pg_signal"],
    ["plan", "--db-os-user", "postgres", "--database", "kalillac", "--operator-role", "x;drop"],
    ["plan", "--db-os-user", "postgres", "--database", "kalillac", "--operator-role", "same", "--admin-role", "same"],
])
def test_unsafe_or_conflicting_names_are_refused_before_any_connection(argv, capsys):
    def no_psql(*_):
        raise AssertionError("connected")
    assert provision_roles.main(argv, psql_factory=no_psql) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


def test_the_state_query_names_only_validated_roles():
    sql = provision_roles.state_query(["kalillac_operator", "kalillac_admin"])
    assert "('kalillac_operator'), ('kalillac_admin')" in sql
    assert "pg_shdepend" in sql and "pg_auth_members" in sql


# ---------------------------------------------------------------- restorecheck
restorecheck = load("restorecheck")
QUALIFY = ["--socket", "/run/dr/socket", "--port", "55482", "--database", "kalillac_dr_0123456789abcdef",
           "--revision", "0034_commercial_checkout_fence", "--fenced-role", "kalillac_app",
           "--empty-table", "finance_reservations"]


class FakeCatalog:
    """Answers each qualification query with a value chosen by the check it belongs to."""

    def __init__(self, **values):
        self.values = {"revision": "0034_commercial_checkout_fence", "fenced_roles_present": "1"}
        self.values.update(values)
        self.sql = []

    def __call__(self, args):
        self.checks = {sql: check for check, sql, _ in restorecheck.queries(args)}
        return self

    def value(self, sql):
        self.sql.append(sql)
        return self.values.get(self.checks[sql], "0")


def test_a_clean_restore_with_the_fence_in_place_is_qualified(capsys):
    catalog = FakeCatalog()
    assert restorecheck.main(QUALIFY, psql_factory=catalog) == 0
    out = capsys.readouterr().out
    assert "RESTORE_QUALIFIED" in out and "ALTER ROLE kalillac_app LOGIN;" in out
    assert len(catalog.sql) == 11


@pytest.mark.parametrize("check, value", [
    ("revision", "0033_commercial_closure_terminal"),
    ("prepared_transactions", "1"),
    ("fenced_roles_present", "0"),
    ("fenced_roles_that_can_log_in", "1"),
    ("application_sessions_open", "2"),
    ("v1_latch_not_active", "1"),
    ("live_sessions", "3"),
    ("live_password_reset_tokens", "1"),
    ("live_email_verification_tokens", "1"),
    ("open_registration_intents", "1"),
    ("empty:finance_reservations", "4"),
    ("empty:finance_reservations", "absent"),
])
def test_any_unqualified_fact_refuses_and_prints_no_fence_lift(check, value, capsys):
    assert restorecheck.main(QUALIFY, psql_factory=FakeCatalog(**{check: value})) == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "RESTORE_REFUSED " + check and "ALTER ROLE" not in out


def test_every_query_is_read_only_and_names_only_validated_identifiers():
    catalog = FakeCatalog()
    restorecheck.main(QUALIFY, psql_factory=catalog)
    for sql in catalog.sql:
        assert sql.lstrip().upper().startswith("SELECT")
        assert not any(word in sql.upper() for word in ("INSERT ", "UPDATE ", "DELETE ", "ALTER ", "DROP "))


@pytest.mark.parametrize("change", [
    lambda a: a[:a.index("--fenced-role")] + a[a.index("--fenced-role") + 2:],
    lambda a: [x if x != "kalillac_app" else "Kalillac" for x in a],
    lambda a: [x if x != "kalillac_app" else "pg_monitor" for x in a],
    lambda a: [x if x != "finance_reservations" else "x; drop" for x in a],
    lambda a: [x if x != "/run/dr/socket" else "relative/socket" for x in a],
    lambda a: [x if x != "0034_commercial_checkout_fence" else "bad revision" for x in a],
])
def test_unsafe_arguments_are_refused_before_any_query(change, capsys):
    def no_psql(_):
        raise AssertionError("connected")
    assert restorecheck.main(change(list(QUALIFY)), psql_factory=no_psql) == 2
    assert capsys.readouterr().out.splitlines()[-1] == "RESTORE_REFUSED"

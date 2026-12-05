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
OBSERVED = "2026-12-20T03:06:00Z"
SYSTEM_ID = "7312345678901234567"
MAINTENANCE = "89abcdef0123456789abcdef01234567"


def inspection(**overrides):
    result = {"status": "contents_verified", "point": POINT, "created_at": "2026-12-20T03:05:00Z",
              "source_sha": SHA, "revision": "0015_finance_ledger", "configuration": ["KALILLAC_DB_NAME"],
              "key_versions": [], "postgres_major": 16, "file_entries": 12, "source_system_id": SYSTEM_ID,
              "source_database": "kalillac", "deployment": "production", "maintenance_id": MAINTENANCE,
              "activation": None}
    result.update(overrides)
    return "progress line\n" + json.dumps(result) + "\n"


def verify(text, **kwargs):
    arguments = {"point": POINT, "source_sha": SHA, "revision": "0015_finance_ledger", "system_id": SYSTEM_ID,
                 "database": "kalillac", "maintenance_id": MAINTENANCE, "not_before": FENCED, "not_after": OBSERVED}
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
    # Substituted evidence: a point of another cluster or database, an older point or one taken by hand outside
    # this window's fence, all with the right revision and a plausible time, are refused.
    ({"source_system_id": "7312345678901234568"}, "another PostgreSQL cluster"),
    ({"source_system_id": None}, "another PostgreSQL cluster"),
    ({"source_database": "kalillac_staging"}, "another database"),
    ({"maintenance_id": "f" * 32}, "not taken under this window's fence"),
    ({"maintenance_id": None}, "not taken under this window's fence"),
    ({"created_at": "2026-12-20T03:06:01Z"}, "after the window observed its creation"),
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
                                    {"not_before": "yesterday"}, {"system_id": "0"}, {"database": "Bad-Name"},
                                    {"maintenance_id": "XYZ"}, {"not_after": None}])
def test_malformed_arguments_are_refused(kwargs):
    with pytest.raises(recoverycheck.Refused):
        verify(inspection(), **kwargs)


def test_a_point_checked_for_identity_only_needs_no_fence_binding():
    # The rehearsal's point (window.sh preflight): this cluster and database, any earlier window.
    assert verify(inspection(maintenance_id="f" * 32), maintenance_id=None, not_before=None,
                  not_after=None)["point"] == POINT
    with pytest.raises(recoverycheck.Refused, match="another PostgreSQL cluster"):
        verify(inspection(source_system_id="1"), maintenance_id=None, not_before=None, not_after=None)


def test_main_prints_one_verdict_and_its_exit_status(capsys):
    argv = ["--point", POINT, "--source-sha", SHA, "--revision", "0015_finance_ledger", "--not-before", FENCED,
            "--not-after", OBSERVED, "--system-id", SYSTEM_ID, "--database", "kalillac", "--maintenance-id",
            MAINTENANCE]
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
import re as _re
import shutil as _shutil
import subprocess as _subprocess
from datetime import datetime as _datetime, timezone as _timezone

restorecheck = load("restorecheck")
R0034, R0015 = "0034_commercial_checkout_fence", "0015_finance_ledger"
DATABASE = "kalillac_dr_0123456789abcdef"
NOW = _datetime(2026, 12, 20, 12, 0, tzinfo=_timezone.utc)
ACCOUNT = "11111111-2222-4333-8444-555555555555"


def qualify_args(revision=R0034, evidence=True):
    argv = ["--socket", "/run/dr/socket", "--port", "55482", "--database", DATABASE, "--revision", revision,
            "--fenced-role", "kalillac_app", "--empty-table", "finance_reservations"]
    if evidence:
        argv += ["--point", POINT, "--reconciliation", str(evidence), "--operator-signers", str(evidence)]
    return argv


def evidence_document(**changes):
    document = {"format": "kalillac-restore-reconciliation v1", "point": POINT, "database": DATABASE,
                "prepared_at": "2026-12-20T10:00:00Z", "post_backup_security": "unavailable",
                "security_changed_accounts": [], "closed_accounts": [],
                "billing": {"reconciled": False, "linked_subscriptions": 0, "pending_checkouts": 0,
                            "unsettled_reservations": 0, "open_billing_cases": 0, "closures_in_progress": 0}}
    for key, value in changes.items():
        if key in document["billing"]:
            document["billing"][key] = value
        else:
            document[key] = value
    return document


def write_evidence(tmp_path, **changes):
    path = tmp_path / "reconciliation.json"
    path.write_text(json.dumps(evidence_document(**changes)))
    (tmp_path / "reconciliation.json.sig").write_text("signature")
    return path


def trusted(data, signature, signers):
    return True


IDENTITY = "7311234567890123456:16384"      # <cluster system identifier>:<database oid>


class FakeCatalog:
    """Answers each qualification query by the check it belongs to; refuses SQL naming a table the schema lacks."""

    def __init__(self, tables=None, **values):
        self.values, self.tables, self.sql = values, tables, []

    def __call__(self, args):
        self.args, self.level = args, restorecheck.REVISIONS[args.revision]
        self.present = self.tables if self.tables is not None else {
            t for t, since in restorecheck.TABLES_SINCE.items() if since <= self.level}
        self.checks = {sql: check for check, sql, _ in restorecheck.catalog_checks(args)}
        for check, _, sql, _ in restorecheck.relation_checks(args, self.level, None):
            self.checks[sql] = check
        for key, sql in restorecheck.billing_queries(self.level):
            self.checks[sql] = key
        return self

    def value(self, sql):
        self.sql.append(sql)
        for table in _re.findall(r"kalillac\.([a-z_]+)", sql):
            assert table in self.present, f"relation kalillac.{table} does not exist"   # PostgreSQL's parse error
        if sql == restorecheck.REVISION_SQL:
            return self.values.get("revision", self.args.revision)
        if sql == restorecheck.TABLES_SQL:
            return ",".join(sorted(self.present))
        check = self.checks.get(sql)
        if check is None and "users WHERE is_active" in sql and "id = ANY" in sql:
            check = "accounts_unrestricted"            # evidence-specific forms of the same check
        elif check is None and "users WHERE id = ANY" in sql and sql.endswith("AND is_active"):
            check = "closed_accounts_active"
        assert check, sql
        if check == "fenced_roles_present":
            return self.values.get(check, str(len(self.args.fenced_role)))
        if check == "v1_latch":
            return self.values.get(check, "prepared")
        if check == "target_identity":
            return self.values.get(check, IDENTITY)
        return self.values.get(check, "0")


def qualify_with(argv, catalog, now=NOW, verify=trusted):
    return restorecheck.main(argv, psql_factory=catalog, verify=verify, now=now)


@pytest.mark.parametrize("revision", [R0034, R0015])
def test_a_clean_restore_with_the_fence_and_verified_evidence_is_qualified(revision, tmp_path, capsys):
    catalog = FakeCatalog()
    assert qualify_with(qualify_args(revision, write_evidence(tmp_path)), catalog) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-2] == "RESTORE_QUALIFIED" and "ALTER ROLE kalillac_app LOGIN;" in out


def test_at_0015_no_query_names_a_relation_that_only_later_revisions_create(tmp_path, capsys):
    argv = qualify_args(R0015, write_evidence(tmp_path)) + ["--empty-table", "billing_cases",
                                                            "--empty-table", "finance_spending_holds"]
    catalog = FakeCatalog()           # raises, like PostgreSQL, on any SQL naming a table absent at 0015
    assert qualify_with(argv, catalog) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    by_check = {line["check"]: line for line in lines if "check" in line}      # not the outcome line
    assert by_check["empty:billing_cases"]["value"] == "n/a" and by_check["empty:finance_spending_holds"]["value"] == "n/a"
    assert set(by_check["billing_obligations"]["counts"]) == {"linked_subscriptions", "pending_checkouts",
                                                             "unsettled_reservations"}
    assert not any("billing_cases" in sql or "closure_operation_id" in sql for sql in catalog.sql)


def test_a_schema_missing_a_table_of_its_revision_is_refused_without_naming_it(tmp_path, capsys):
    tables = {t for t, since in restorecheck.TABLES_SINCE.items() if since <= 34} - {"billing_cases"}
    catalog = FakeCatalog(tables=tables)
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)) + ["--empty-table", "billing_cases"], catalog) == 2
    out = capsys.readouterr().out
    assert '"value": "missing:billing_cases"' in out and "RESTORE_QUALIFIED" not in out
    assert out.splitlines()[-1].startswith("RESTORE_REFUSED schema_tables")
    assert "not_checked" in out and not any("billing_cases" in sql for sql in catalog.sql[2:])


@pytest.mark.parametrize("check, value", [
    ("revision", "0033_commercial_closure_terminal"),
    ("prepared_transactions", "1"),
    ("fenced_roles_present", "0"),
    ("fenced_roles_that_can_log_in", "1"),
    ("application_sessions_open", "2"),
    ("v1_latch", "absent"),
    ("v1_latch", "prepared,active"),
    ("v1_latch", "legacy"),
    ("v1_authority_logins", "1"),
    ("usable_sessions", "3"),
    ("live_password_reset_tokens", "1"),
    ("live_email_verification_tokens", "1"),
    ("open_registration_intents", "1"),
    ("accounts_unrestricted", "5"),
    ("closing_accounts_active", "1"),
    ("empty:finance_reservations", "4"),
])
def test_any_unqualified_fact_refuses_and_prints_no_fence_lift(check, value, tmp_path, capsys):
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), FakeCatalog(**{check: value})) == 2
    out = capsys.readouterr().out
    refused = out.splitlines()[-1].split()
    assert refused[0] == "RESTORE_REFUSED" and check in refused[1:] and "ALTER ROLE" not in out
    if check == "revision":           # a different schema: nothing that names its tables is guessed
        assert "not_checked" in out


@pytest.mark.parametrize("latch", ["prepared", "active"])
def test_an_activated_restore_qualifies_only_fenced_and_names_the_audited_rebind_first(latch, tmp_path, capsys):
    # B3: an ACTIVE latch (an activated C1/C2 database) qualifies under the fence; nothing but the audited rebind,
    # with the recovery deployment's new S and P credentials, binds it again, and it is printed before any LOGIN.
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), FakeCatalog(v1_latch=latch)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-3 if latch == "active" else -2] == "RESTORE_QUALIFIED"
    rebind = [i for i, line in enumerate(out) if "v1_security_transition.py rebind" in line]
    lift = [i for i, line in enumerate(out) if line.startswith("To lift the fence")]
    assert len(lift) == 1 and (rebind == [lift[0] + 1] if latch == "active" else rebind == [])
    if latch == "active":
        assert "NEW S and P credential files" in out[rebind[0]] and "before the service starts" in out[rebind[0]]


def test_an_activated_restore_with_a_v1_login_open_is_refused_whatever_the_fenced_roles_name(tmp_path, capsys):
    # S or P able to log in is refused even when --fenced-role names neither (v1_authority_logins).
    catalog = FakeCatalog(v1_latch="active", v1_authority_logins="1")
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), catalog) == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-1].split()[1:] == ["v1_authority_logins"] and "rebind" not in out


def test_the_v1_login_check_counts_any_non_superuser_login_that_can_execute_an_authority():
    args = type("A", (), {"fenced_role": ["kalillac_app"]})()
    sql = dict((c, s) for c, s, _ in restorecheck.catalog_checks(args))["v1_authority_logins"]
    assert "r.rolcanlogin AND NOT r.rolsuper" in sql and r"p.proname LIKE 'v1\_%'" in sql
    assert "kalillac_app" not in sql
    # Every role the login reaches by membership (SET ROLE-only included), not only inherited privileges: an
    # EXECUTE grantee other than the owner (PUBLIC included), or the owner outside the schema owner's membership.
    assert "has_function_privilege(r.oid" not in sql
    assert "aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner)))" in sql
    assert "a.grantee = 0 OR pg_catalog.pg_has_role(r.oid, a.grantee, 'MEMBER')" in sql
    assert ("pg_catalog.pg_has_role(r.oid, p.proowner, 'MEMBER')"
            " AND NOT pg_catalog.pg_has_role(r.oid, n.nspowner, 'MEMBER')") in sql
    assert "kalillac." not in sql                       # catalog only: valid at every revision, 0015 included


def test_revived_sessions_are_refused_with_the_invalidation_statements_printed_not_run(tmp_path, capsys):
    catalog = FakeCatalog(usable_sessions="7", live_password_reset_tokens="1")
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), catalog) == 2
    out = capsys.readouterr().out
    assert "UPDATE kalillac.account_sessions SET revoked_at = pg_catalog.now() WHERE revoked_at IS NULL;" in out
    assert "UPDATE kalillac.account_recovery_tokens SET consumed_at" in out
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in catalog.sql)


def test_a_session_older_than_its_accounts_epoch_is_not_counted_as_usable():
    sql = dict((c, s) for c, _, s in restorecheck.AUTH_MATERIAL)["usable_sessions"]
    assert "s.revoked_at IS NULL AND s.expires_at > pg_catalog.now()" in sql
    assert "u.sessions_valid_after IS NULL OR s.created_at > u.sessions_valid_after" in sql


def test_without_reliable_post_backup_security_every_account_stays_restricted(tmp_path, capsys):
    plan = {c: s for c, _, s, _ in restorecheck.relation_checks(
        type("A", (), {"empty_table": []})(), 34, evidence_document(post_backup_security="unavailable"))}
    assert plan["accounts_unrestricted"] == "SELECT count(*) FROM kalillac.users WHERE is_active"
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), FakeCatalog(accounts_unrestricted="12")) == 2
    out = capsys.readouterr().out
    assert "UPDATE kalillac.users SET is_active = false WHERE is_active;" in out


CLOSED = ACCOUNT.replace("1", "9")


def test_with_complete_post_backup_security_only_the_affected_accounts_must_be_restricted(tmp_path, capsys):
    # From 0022: a security-changed account is inactive or held RECOVERABLE (quarantined, the restore gate set, no
    # usable stored credential); an account closed after the point must be inactive, which nothing reverses.
    document = evidence_document(post_backup_security="complete", security_changed_accounts=[ACCOUNT],
                                 closed_accounts=[CLOSED])
    plan = {c: s for c, _, s, _ in restorecheck.relation_checks(type("A", (), {"empty_table": []})(), 34, document)}
    assert plan["accounts_unrestricted"] == (
        "SELECT count(*) FROM kalillac.users WHERE is_active AND NOT (quarantined_at IS NOT NULL AND"
        " password_reset_required AND password_hash = '!kalillac-restore-reset-required')"
        f" AND id = ANY (ARRAY['{ACCOUNT}']::uuid[])")
    assert plan["closed_accounts_active"] == (
        f"SELECT count(*) FROM kalillac.users WHERE id = ANY (ARRAY['{CLOSED}']::uuid[]) AND is_active")
    path = write_evidence(tmp_path, post_backup_security="complete", security_changed_accounts=[ACCOUNT],
                          closed_accounts=[CLOSED])
    assert qualify_with(qualify_args(R0034, path), FakeCatalog()) == 0
    capsys.readouterr()
    assert qualify_with(qualify_args(R0034, path), FakeCatalog(accounts_unrestricted="1")) == 2
    out = capsys.readouterr().out
    assert ("UPDATE kalillac.users SET quarantined_at = pg_catalog.now(), sessions_valid_after = greatest("
            "coalesce(sessions_valid_after, pg_catalog.now()), pg_catalog.now()) + interval '1 microsecond'"
            " WHERE is_active AND quarantined_at IS NULL AND id = ANY (<the evidence's security-changed accounts>);") in out
    assert ("UPDATE kalillac.users SET password_reset_required = true, password_hash = '!kalillac-restore-reset-required'"
            " WHERE is_active AND id = ANY (<the evidence's security-changed accounts>);") in out
    assert "SET is_active = false" not in out


def test_an_account_closed_after_the_point_is_never_held_recoverable(tmp_path, capsys):
    # Negative control: quarantine is reversible by reinstatement, so a closed account that is merely quarantined
    # (active) still refuses the restore; only is_active false qualifies it.
    path = write_evidence(tmp_path, post_backup_security="complete", security_changed_accounts=[ACCOUNT],
                          closed_accounts=[CLOSED])
    assert qualify_with(qualify_args(R0034, path), FakeCatalog(closed_accounts_active="1")) == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "RESTORE_REFUSED closed_accounts_active"
    assert ("UPDATE kalillac.users SET is_active = false WHERE is_active AND id = ANY"
            " (<the evidence's closed accounts>);") in out
    assert "quarantined_at = " not in out


def test_before_quarantine_exists_affected_accounts_must_be_inactive(tmp_path, capsys):
    document = evidence_document(post_backup_security="complete", security_changed_accounts=[ACCOUNT],
                                 closed_accounts=[CLOSED])
    plan = {c: s for c, _, s, _ in restorecheck.relation_checks(type("A", (), {"empty_table": []})(), 15, document)}
    assert plan["accounts_unrestricted"].startswith("SELECT count(*) FROM kalillac.users WHERE is_active AND id = ANY")
    assert ACCOUNT in plan["accounts_unrestricted"] and CLOSED in plan["accounts_unrestricted"]
    assert plan["closed_accounts_active"] is None and "quarantined_at" not in plan["accounts_unrestricted"]
    path = write_evidence(tmp_path, post_backup_security="complete", security_changed_accounts=[ACCOUNT])
    assert qualify_with(qualify_args(R0015, path), FakeCatalog(accounts_unrestricted="1")) == 2
    assert "UPDATE kalillac.users SET is_active = false WHERE is_active AND id = ANY (<the evidence's accounts>);" \
        in capsys.readouterr().out


def test_without_complete_evidence_no_account_is_made_recoverable(tmp_path, capsys):
    # Which accounts were closed after the point is unknown: none may be held reversibly.
    plan = {c: s for c, _, s, _ in restorecheck.relation_checks(
        type("A", (), {"empty_table": []})(), 34, evidence_document(post_backup_security="unavailable"))}
    assert plan["accounts_unrestricted"] == "SELECT count(*) FROM kalillac.users WHERE is_active"
    assert "quarantined_at" not in plan["accounts_unrestricted"]


ACTIVATED = {"linked_subscriptions": "3", "pending_checkouts": "1", "unsettled_reservations": "2",
             "open_billing_cases": "1", "closures_in_progress": "1"}


def test_an_activated_commercial_state_qualifies_only_against_matching_reconciled_evidence(tmp_path, capsys):
    counts = {key: int(value) for key, value in ACTIVATED.items()}
    matching = write_evidence(tmp_path, reconciled=True, **counts)
    assert qualify_with(qualify_args(R0034, matching), FakeCatalog(**ACTIVATED)) == 0
    assert '"value": "reconciled"' in capsys.readouterr().out


@pytest.mark.parametrize("changes, verdict", [
    ({"reconciled": False}, "unreconciled"),
    ({"reconciled": True, "linked_subscriptions": 2}, "evidence_mismatch"),
    ({"reconciled": True, "open_billing_cases": None}, "evidence_mismatch"),
])
def test_unreconciled_or_mismatched_billing_obligations_refuse(changes, verdict, tmp_path, capsys):
    counts = {key: int(value) for key, value in ACTIVATED.items()}
    counts.update(changes)
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path, **counts)), FakeCatalog(**ACTIVATED)) == 2
    out = capsys.readouterr().out
    assert f'"value": "{verdict}"' in out and "billing_obligations" in out.splitlines()[-1]


def test_without_evidence_the_restore_stays_fenced_even_when_every_count_is_clean(capsys):
    assert qualify_with(qualify_args(R0034, evidence=False), FakeCatalog()) == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "RESTORE_REFUSED recovery_evidence" and "ALTER ROLE" not in out
    assert qualify_with(qualify_args(R0034, evidence=False), FakeCatalog(**ACTIVATED)) == 2
    assert '"value": "unreconciled"' in capsys.readouterr().out


@pytest.mark.parametrize("changes, now, verify", [
    ({"point": "f" * 32}, NOW, trusted),
    ({"database": "kalillac_dr_ffffffffffffffff"}, NOW, trusted),
    ({}, _datetime(2026, 12, 24, 12, 0, tzinfo=_timezone.utc), trusted),          # older than 72 hours
    ({"prepared_at": "2026-12-20T13:00:00Z"}, NOW, trusted),                     # future-dated
    ({}, NOW, lambda *a: False),                                                 # signature not valid
    ({"format": "kalillac-restore-reconciliation v2"}, NOW, trusted),
    ({"post_backup_security": "probably"}, NOW, trusted),
    ({"security_changed_accounts": ["Robert'); DROP"]}, NOW, trusted),
    ({"linked_subscriptions": -1}, NOW, trusted),
    ({"reconciled": "yes"}, NOW, trusted),
])
def test_mismatched_stale_or_substituted_evidence_keeps_the_fence(changes, now, verify, tmp_path, capsys):
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path, **changes)), FakeCatalog(), now=now, verify=verify) == 2
    out = capsys.readouterr().out
    assert '"check": "recovery_evidence"' in out and out.splitlines()[-1] == "RESTORE_REFUSED recovery_evidence"


def test_evidence_with_extra_or_missing_fields_is_refused(tmp_path, capsys):
    document = evidence_document()
    document["extra"] = 1
    path = tmp_path / "r.json"
    path.write_text(json.dumps(document))
    (tmp_path / "r.json.sig").write_text("s")
    assert qualify_with(qualify_args(R0034, path), FakeCatalog()) == 2
    assert "not a kalillac-restore-reconciliation v1 document" in capsys.readouterr().out


SSH_KEYGEN = _shutil.which("ssh-keygen")


@pytest.mark.skipif(SSH_KEYGEN is None, reason="ssh-keygen")
def test_real_operator_signature_is_verified_and_another_namespace_is_not(tmp_path, capsys, monkeypatch):
    import os
    monkeypatch.setattr(restorecheck, "TOOL_PATH", os.environ.get("PATH", os.defpath))
    key = tmp_path / "operator"
    _subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "op", "-f", str(key)], check=True)
    public = (tmp_path / "operator.pub").read_text().split()
    signers = tmp_path / "signers"
    signers.write_text(f'kalillac-recovery-operator namespaces="kalillac-restore-reconciliation" {public[0]} {public[1]}\n')
    evidence = tmp_path / "reconciliation.json"
    evidence.write_text(json.dumps(evidence_document()))
    argv = qualify_args(R0034, evidence)
    argv[argv.index("--operator-signers") + 1] = str(signers)
    for namespace, expected in (("kalillac-restore-rehearsal", 2), ("kalillac-restore-reconciliation", 0)):
        sig = tmp_path / "reconciliation.json.sig"
        if sig.exists():
            sig.unlink()
        _subprocess.run([SSH_KEYGEN, "-q", "-Y", "sign", "-n", namespace, "-f", str(key), str(evidence)],
                        check=True, capture_output=True)
        assert restorecheck.main(argv, psql_factory=FakeCatalog(), now=NOW) == expected, namespace
        capsys.readouterr()


@pytest.mark.parametrize("change", [
    lambda a: a[:a.index("--fenced-role")] + a[a.index("--fenced-role") + 2:],
    lambda a: [x if x != "kalillac_app" else "Kalillac" for x in a],
    lambda a: [x if x != "kalillac_app" else "pg_monitor" for x in a],
    lambda a: [x if x != "finance_reservations" else "x; drop" for x in a],
    lambda a: [x if x != "finance_reservations" else "users_backup" for x in a],
    lambda a: [x if x != "/run/dr/socket" else "relative/socket" for x in a],
    lambda a: [x if x != R0034 else "bad revision" for x in a],
    lambda a: [x if x != R0034 else "0033_commercial_closure_terminal" for x in a],
    lambda a: [x if x != POINT else "not-a-point" for x in a],
])
def test_unsafe_arguments_are_refused_before_any_query(change, tmp_path, capsys):
    def no_psql(_):
        raise AssertionError("connected")
    assert restorecheck.main(change(qualify_args(R0034, write_evidence(tmp_path))), psql_factory=no_psql,
                             verify=trusted, now=NOW) == 2
    assert capsys.readouterr().out.splitlines()[-1] == "RESTORE_REFUSED"


def test_every_query_is_read_only_and_names_only_validated_identifiers(tmp_path, capsys):
    catalog = FakeCatalog(**ACTIVATED)
    qualify_with(qualify_args(R0034, write_evidence(tmp_path)), catalog)
    for sql in catalog.sql:
        assert sql.lstrip().upper().startswith("SELECT")
        assert not any(word in sql.upper() for word in ("INSERT ", "UPDATE ", "DELETE ", "ALTER ", "DROP "))


def test_the_last_json_line_is_the_point_bound_outcome_monitoring_records(tmp_path, capsys):
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), FakeCatalog()) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert json.loads(lines[-1]) == {"status": "restore_qualified", "point": POINT, "target": DATABASE,
                                     "revision": R0034}
    assert qualify_with(qualify_args(R0034, write_evidence(tmp_path)), FakeCatalog(usable_sessions="1")) == 2
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert json.loads(lines[-1])["status"] == "restore_refused"


# --- B3: restore recovery authority (restorecheck.py target_identity and --fence; restore_binding.py) ------------

restore_binding = load("restore_binding")


def qualification_output(tmp_path, capsys, revision=R0034, **values):
    catalog = FakeCatalog(**{"v1_latch": "active", **values})
    code = qualify_with(qualify_args(revision, write_evidence(tmp_path)), catalog)
    return code, capsys.readouterr().out


def judge_qualified(text, point=POINT, database=DATABASE, revision=R0034):
    return restore_binding.qualified(text, point=point, database=database, revision=revision)


def test_a_live_qualification_binds_its_target_identity(tmp_path, capsys):
    code, out = qualification_output(tmp_path, capsys)
    assert code == 0 and '"check": "target_identity"' in out
    assert judge_qualified(out) == IDENTITY


def test_the_handoff_relies_only_on_checks_restorecheck_reports():
    args = restorecheck.argparse.Namespace(fenced_role=["kalillac_app"], empty_table=[])
    reported = {"revision", "schema_tables", "billing_obligations", "recovery_evidence"}
    reported |= {check for check, _, _ in restorecheck.catalog_checks(args)}
    reported |= {check for check, *_ in restorecheck.relation_checks(args, restorecheck.REVISIONS[R0034], None)}
    assert set(restore_binding.QUALIFICATION_CHECKS) <= reported
    assert set(restore_binding.FENCE_CHECKS) <= reported


@pytest.mark.parametrize("case", [
    "success_line_alone", "another_point", "another_database", "another_revision", "a_check_failed",
    "a_check_missing", "a_check_reported_twice", "two_outcomes", "refused_line_too", "latch_not_active",
    "evidence_not_verified", "billing_unreconciled", "no_identity", "malformed_identity",
])
def test_a_qualification_is_judged_whole_never_by_one_line(case, tmp_path, capsys):
    code, out = qualification_output(tmp_path, capsys)
    assert code == 0
    lines = out.splitlines()

    def replace_check(name, **fields):
        return [json.dumps({**json.loads(l), **fields}, sort_keys=True) if f'"check": "{name}"' in l else l
                for l in lines]
    kwargs = {}
    if case == "success_line_alone":
        lines = ["RESTORE_QUALIFIED"]
    elif case == "another_point":
        kwargs = {"point": "f" * 32}
    elif case == "another_database":
        kwargs = {"database": "kalillac_dr_ffffffffffffffff"}
    elif case == "another_revision":
        kwargs = {"revision": R0015}
    elif case == "a_check_failed":
        lines = replace_check("usable_sessions", ok=False, value="3")
    elif case == "a_check_missing":
        lines = [l for l in lines if '"check": "application_sessions_open"' not in l]
    elif case == "a_check_reported_twice":
        lines = [l for l in lines if '"check": "revision"' in l] + lines
    elif case == "two_outcomes":
        lines = lines + [l for l in lines if '"status": "restore_qualified"' in l]
    elif case == "refused_line_too":
        lines = lines + ["RESTORE_REFUSED usable_sessions"]
    elif case == "latch_not_active":
        lines = replace_check("v1_latch", value="prepared")
    elif case == "evidence_not_verified":
        lines = replace_check("recovery_evidence", value="refused: stale or future-dated")
    elif case == "billing_unreconciled":
        lines = replace_check("billing_obligations", value="unreconciled")
    elif case == "no_identity":
        lines = [l for l in lines if '"check": "target_identity"' not in l]
    elif case == "malformed_identity":
        lines = replace_check("target_identity", value="0")
    with pytest.raises(restore_binding.Refused):
        judge_qualified("\n".join(lines) + "\n", **kwargs)


def test_restorecheck_fence_reads_only_the_catalog_fence_and_names_the_target(capsys):
    catalog = FakeCatalog()
    argv = ["--socket", "/run/dr/socket", "--database", DATABASE, "--revision", R0034, "--fence"]
    assert restorecheck.main(argv + ["--fenced-role", "kalillac_app"], psql_factory=catalog) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "FENCE_HOLDS"
    assert not any("kalillac.users" in sql or "account_sessions" in sql for sql in catalog.sql)   # catalog only
    restore_binding.fence(out, database=DATABASE, revision=R0034, identity=IDENTITY)
    assert restorecheck.main(argv, psql_factory=FakeCatalog()) == 0            # S and P only: no runtime role named
    restore_binding.fence(capsys.readouterr().out, database=DATABASE, revision=R0034, identity=IDENTITY)
    # Evidence does not belong to a fence read.
    assert restorecheck.main(argv + ["--point", POINT], psql_factory=FakeCatalog()) == 2
    assert capsys.readouterr().out.splitlines()[-1] == "FENCE_BROKEN"


@pytest.mark.parametrize("values, broken", [
    ({"fenced_roles_that_can_log_in": "1"}, "fenced_roles_that_can_log_in"),
    ({"v1_authority_logins": "1"}, "v1_authority_logins"),
    ({"application_sessions_open": "2"}, "application_sessions_open"),
    ({"prepared_transactions": "1"}, "prepared_transactions"),
    ({"revision": R0015}, "revision"),
])
def test_a_broken_fence_is_never_taken_for_a_holding_one(values, broken, capsys):
    argv = ["--socket", "/run/dr/socket", "--database", DATABASE, "--revision", R0034, "--fence",
            "--fenced-role", "kalillac_app"]
    assert restorecheck.main(argv, psql_factory=FakeCatalog(**values)) == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-1].startswith("FENCE_BROKEN") and broken in out.splitlines()[-1]
    with pytest.raises(restore_binding.Refused):
        restore_binding.fence(out, database=DATABASE, revision=R0034, identity=IDENTITY)


@pytest.mark.parametrize("change", ["another_cluster_or_database", "another_database_name", "another_revision"])
def test_a_fence_of_another_target_is_refused(change, capsys):
    argv = ["--socket", "/run/dr/socket", "--database", DATABASE, "--revision", R0034, "--fence"]
    assert restorecheck.main(argv, psql_factory=FakeCatalog(
        **({"target_identity": "7311234567890123456:16999"} if change == "another_cluster_or_database" else {}))) == 0
    out = capsys.readouterr().out
    expected = {"database": "kalillac_dr_ffffffffffffffff" if change == "another_database_name" else DATABASE,
                "revision": R0015 if change == "another_revision" else R0034}
    with pytest.raises(restore_binding.Refused):
        restore_binding.fence(out, identity=IDENTITY, **expected)


A1, A2 = "11111111-2222-4333-8444-555555555555", "22222222-3333-4444-8555-666666666666"
ENUMERATED = f"enumeration: complete scanned=5 total=5 pages=1 target={IDENTITY}\n"
DRY = (f"{A1} checkout_pending\n{A2} active\n{ENUMERATED}"
       "dry run: 2 accounts need attention; add --apply --expect-stripe-mode <mode> to reconcile\n")
APPLIED = (f"WARN: STRIPE_BILLING_CASE x\n{A1} reconciled (checkout_pending)\n{A2} unchanged (active)\n{ENUMERATED}"
           "summary: reconciled 1, unchanged 1\n")


def test_a_reconciliation_is_accepted_only_per_account():
    assert restore_binding.reconciled(DRY, APPLIED, identity=IDENTITY) == (2, 5)


@pytest.mark.parametrize("applied", [
    f"{A1} pending (checkout_pending)\n{A2} unchanged (active)\n{ENUMERATED}summary: pending 1, unchanged 1\n",
    f"{A1} escalated (checkout_pending)\n{A2} unchanged (active)\n{ENUMERATED}summary: escalated 1, unchanged 1\n",
    f"{A1} outcome_unknown (checkout_pending)\n{A2} unchanged (active)\n{ENUMERATED}summary: outcome_unknown 1, unchanged 1\n",
    f"{A1} reconciled (checkout_pending)\n{A2} unchanged (active)\n{ENUMERATED}",            # no summary: interrupted
    f"{A1} reconciled (checkout_pending)\n{ENUMERATED}summary: reconciled 1\n",              # an account missing
    f"{A1} reconciled (checkout_pending)\n{A1} reconciled (checkout_pending)\n{A2} unchanged (active)\n{ENUMERATED}summary: x\n",
    f"{ENUMERATED}summary: nothing to do\n",
    "",
])
def test_a_held_or_incomplete_reconciliation_is_never_accepted(applied):
    with pytest.raises(restore_binding.Refused):
        restore_binding.reconciled(DRY, applied, identity=IDENTITY)


def _population(size):
    accounts = [f"{n:08x}-0000-4000-8000-{n:012x}" for n in range(size)]
    enumerated = f"enumeration: complete scanned={size + 300} total={size + 300} pages={-(-(size + 300) // 500)} target={IDENTITY}"
    dry = "".join(f"{a} subscription_unresolved\n" for a in accounts) + enumerated + (
        f"\ndry run: {size} accounts need attention; add --apply --expect-stripe-mode <mode> to reconcile\n")
    applied = "".join(f"{a} reconciled (subscription_unresolved)\n" for a in accounts) + enumerated + (
        f"\nsummary: reconciled {size}\n")
    return dry, applied


def test_a_reconciliation_of_a_population_over_1000_is_judged_whole():
    dry, applied = _population(1500)
    assert restore_binding.reconciled(dry, applied, identity=IDENTITY) == (1500, 1800)
    # One account of the 1,500 left unreconciled, or missing, still refuses.
    with pytest.raises(restore_binding.Refused, match="not reconciled: pending"):
        restore_binding.reconciled(dry, applied.replace(" reconciled (", " pending (", 1), identity=IDENTITY)
    with pytest.raises(restore_binding.Refused, match="not exactly the listed ones"):
        restore_binding.reconciled(dry, applied.split("\n", 1)[1], identity=IDENTITY)


@pytest.mark.parametrize("case", ["dry_incomplete", "applied_incomplete", "dry_scanned_short", "applied_scanned_short",
                                  "dry_missing", "applied_missing", "dry_other_target", "applied_other_target",
                                  "no_target", "dry_twice", "applied_twice", "account_after_enumeration",
                                  "unreadable"])
def test_a_reconciliation_that_did_not_examine_every_account_of_the_qualified_target_is_refused(case):
    other = "7311234567890123456:16999"
    dry, applied = DRY, APPLIED
    incomplete = ENUMERATED.replace("complete", "incomplete")
    short = ENUMERATED.replace("scanned=5", "scanned=4")
    if case == "dry_incomplete":
        dry = dry.replace(ENUMERATED, incomplete)
    elif case == "applied_incomplete":
        applied = applied.replace(ENUMERATED, incomplete)
    elif case == "dry_scanned_short":
        dry = dry.replace(ENUMERATED, short)
    elif case == "applied_scanned_short":
        applied = applied.replace(ENUMERATED, short)
    elif case == "dry_missing":
        dry = dry.replace(ENUMERATED, "")
    elif case == "applied_missing":
        applied = applied.replace(ENUMERATED, "")
    elif case == "dry_other_target":
        dry = dry.replace(IDENTITY, other)
    elif case == "applied_other_target":
        applied = applied.replace(IDENTITY, other)
    elif case == "no_target":
        dry, applied = (text.replace(f" target={IDENTITY}", "") for text in (dry, applied))
    elif case == "dry_twice":
        dry = dry.replace(ENUMERATED, ENUMERATED * 2)
    elif case == "applied_twice":
        applied = applied.replace(ENUMERATED, ENUMERATED * 2)
    elif case == "account_after_enumeration":
        dry = dry.replace(f"{A2} active\n{ENUMERATED}", f"{ENUMERATED}{A2} active\n")
    elif case == "unreadable":
        dry = dry.replace("pages=1", "pages=one")
    with pytest.raises(restore_binding.Refused):
        restore_binding.reconciled(dry, applied, identity=IDENTITY)


def test_the_judge_never_reads_a_reconciliation_in_part(tmp_path, capsys, monkeypatch):
    dry, applied = tmp_path / "dry.txt", tmp_path / "applied.txt"
    dry.write_text(DRY)
    applied.write_text(APPLIED)
    argv = ["reconciled", str(dry), str(applied), "--identity", IDENTITY]
    assert restore_binding.main(argv) == 0 and capsys.readouterr().out == "reconciled=2 examined=5\n"
    monkeypatch.setattr(restore_binding, "READ_LIMIT", len(DRY) - 1)
    assert restore_binding.main(argv) == 2 and "never judged in part" in capsys.readouterr().out
    assert restore_binding.main(argv[:3]) == 2                                   # --identity is required


def test_the_judge_command_line_never_accepts_unreadable_or_mismatched_input(tmp_path, capsys):
    out = tmp_path / "q.txt"
    out.write_text("RESTORE_QUALIFIED\n")
    assert restore_binding.main(["qualified", str(out), "--point", POINT, "--database", DATABASE,
                                 "--revision", R0034]) == 2
    assert capsys.readouterr().out.startswith("refused: ")
    assert restore_binding.main(["fence", str(tmp_path / "missing"), "--database", DATABASE, "--revision", R0034,
                                 "--identity", IDENTITY]) == 1

"""The production commercial preflight (commercialcheck.py): its result line and that it fails closed.

    python -m pytest deploy/release/tests/test_commercialcheck.py -v

No database is reached: the catalog mode is shown to refuse when the release's modules or settings are absent, and
the application mode to refuse a process environment that is not bound to the release and deployment. The real
catalog child also runs against a scripted connection: it accepts the reviewed head and, otherwise, names every
failed check and every catalog departure in one line, from fixed identifiers only. The checks
against a real database run in the hosted schema rehearsal and on staging.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parents[1]
TOOL = HERE / "commercialcheck.py"
RELEASE = "b" * 40


def run(*args, cwd=None, env=None):
    done = subprocess.run([sys.executable, "-I", "-B", str(TOOL), *args], capture_output=True, text=True,
                          timeout=120, cwd=cwd, env=env)
    lines = done.stdout.strip().splitlines()
    return done.returncode, (lines[-1] if lines else "")


@pytest.mark.parametrize("args", [[], ["nonsense"], ["imports", sys.executable], ["catalog", sys.executable],
                                  ["app", "1", sys.executable, "."]])
def test_a_wrong_invocation_is_a_usage_failure(args):
    assert run(*args) == (2, "COMMERCIAL_CHECK_FAILED usage")


def test_present_runtime_modules_pass_and_a_missing_one_names_itself(tmp_path):
    assert run("imports", sys.executable, str(tmp_path), "json", "hashlib") == (0, "COMMERCIAL_CHECK_OK imports json hashlib")
    code, line = run("imports", sys.executable, str(tmp_path), "json", "kalillac_no_such_module")
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED imports missing: kalillac_no_such_module"


# D1 (M1, 2026-12-09): the imports child ran isolated (-I) without the release directory on sys.path, so every
# kalillac_* name of every profile failed (COMMERCIAL_CHECK_FAILED imports missing: kalillac_accounts.v1_authority
# kalillac_finance.config kalillac_db.commercial_catalog) and reconfigure.sh refused C1, C2, C3 and F1.
def _profile_imports(name):
    text = (HERE / "profiles" / name).read_text(encoding="utf-8")
    return next(line.split("=", 1)[1].split() for line in text.splitlines() if line.startswith("PROFILE_IMPORTS="))


RELEASE_DIR = HERE.parents[1] / "candidate"


def test_a_release_local_module_imports_from_the_verified_release_directory():
    assert run("imports", sys.executable, str(RELEASE_DIR), "kalillac_finance.config") \
        == (0, "COMMERCIAL_CHECK_OK imports kalillac_finance.config")


@pytest.mark.parametrize("profile", ["C1-commercial.env.template", "C2-recovery.env.template",
                                     "F1-files.env.template"])
def test_every_module_a_profile_names_imports_from_the_release(profile):
    # C3 also names stripe (requirements-billing.txt), which this suite does not install; its release-local names
    # are those of C1 and C2 plus kalillac_billing, covered by the same child.
    names = _profile_imports(profile)
    if os.name != "posix":
        # The child's environment is PATH only (by design). On Windows, Winsock needs SYSTEMROOT, so psycopg and
        # sqlalchemy cannot load there (WinError 10106); on Linux, where production and the hosted run are, they
        # do. Locally on Windows the release-local names, the subject of D1, are checked.
        names = [name for name in names if name.startswith("kalillac_")]
    assert run("imports", sys.executable, str(RELEASE_DIR), *names) == (0, "COMMERCIAL_CHECK_OK imports " + " ".join(names))


def test_the_release_directory_is_the_only_addition_and_isolation_stays(tmp_path):
    # Outside a release the same release-local name does not import: it came from the directory the child runs in.
    code, line = run("imports", sys.executable, str(tmp_path), "kalillac_finance.config")
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED imports missing: kalillac_finance.config"
    # PYTHONPATH (or any PYTHON* variable) of the caller never reaches the isolated child.
    env = dict(os.environ, PYTHONPATH=str(RELEASE_DIR))
    code, line = run("imports", sys.executable, str(tmp_path), "kalillac_finance.config", env=env)
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED imports missing: kalillac_finance.config"
    # The child still runs with -I and an environment of PATH alone.
    source = TOOL.read_text(encoding="utf-8")
    assert '[python, "-I", "-c", child, *args]' in source
    assert 'run(argv[1], argv[2], IMPORTS, argv[3:], {"PATH": os.defpath})' in source


def test_the_catalog_check_fails_closed_without_the_release(tmp_path):
    code, line = run("catalog", sys.executable, str(tmp_path))
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED catalog import: ModuleNotFoundError"


def test_no_value_or_exception_text_is_printed(tmp_path):
    secret = "postgresql://user:hunter2@db/kalillac"
    env = dict(os.environ, KALILLAC_DATABASE_URL=secret)
    code, line = run("catalog", sys.executable, str(tmp_path), env=env)
    assert code == 1 and "hunter2" not in line


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_the_application_check_refuses_a_process_not_bound_to_this_release(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                               env={"KALILLAC_RELEASE_SHA": "c" * 40, "KALILLAC_DEPLOYMENT_ID": "prod-1"})
    try:
        code, line = run("app", str(process.pid), sys.executable, str(tmp_path), RELEASE, "prod-1")
        assert code == 1 and line == "COMMERCIAL_CHECK_FAILED app KALILLAC_RELEASE_SHA is not this release"
    finally:
        process.kill()
        process.wait()


# ---------------------------------------------------------------- the migration login and the owner role
# The schema belongs to the NOLOGIN owner role; the migration login reads it only by SET LOCAL ROLE through its
# explicit membership. The hosted schema rehearsal runs both programs against PostgreSQL (positive: the migration
# login acting as the owner; refused: a direct read, a non-member login, a superuser login, another owner setting).
CANDIDATE = HERE.parents[1] / "candidate"
MIGRATIONCHECK = HERE / "migrationcheck.py"
WINDOW = HERE / "window.sh"
RECONFIGURE = HERE / "reconfigure.sh"


def _no_database_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("KALILLAC_")}
    env.update(KALILLAC_DB_ENABLED="1", KALILLAC_DATABASE_URL="postgresql+psycopg://m:p@127.0.0.1:9/none", **extra)
    return env


@pytest.mark.parametrize("owner", ["kalillac_owner;", "Kalillac_Owner", "owner role"])
def test_an_invalid_owner_setting_fails_both_programs_before_any_connection(owner):
    pytest.importorskip("sqlalchemy")
    env = _no_database_env(KALILLAC_MIGRATION_OWNER_ROLE=owner)
    code, line = run("catalog", sys.executable, str(CANDIDATE), env=env)
    assert code == 1 and line == "COMMERCIAL_CHECK_FAILED catalog settings: InvalidRoleName"
    done = subprocess.run([sys.executable, "-I", "-B", str(MIGRATIONCHECK), str(CANDIDATE)], capture_output=True,
                          text=True, timeout=120, env=env)
    assert done.returncode == 1 and done.stdout.strip().splitlines()[-1] == '{"error": "InvalidRoleName"}'


def test_the_catalog_check_assumes_the_owner_before_reading_the_schema_and_checks_both_roles():
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("commercialcheck_under_test", TOOL)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    child = module.CATALOG
    role = child.index('db.execute("SET LOCAL ROLE " + owner)')
    assert child.index("if superuser or login == owner") < role
    assert role < child.index("!= (login, owner)") < child.index("kalillac.alembic_version") < child.index("fingerprint(")
    assert "default_transaction_read_only=on" in child and "GRANT" not in child
    assert 'session_user=" + login + " effective_role=" + owner' in child


def _window_predicate():
    text = WINDOW.read_text(encoding="utf-8")
    body = text[text.index("verify_migration_login() {"):]
    start = body.index("\"$SYSTEM_PYTHON\" -I -B -c '") + len("\"$SYSTEM_PYTHON\" -I -B -c '")
    return body[start:body.index("' \"$MIGRATION_DB_ROLE\" \"$MIGRATION_OWNER_ROLE\"")]


GOOD = {"session_user": "kalillac_migrate", "login_superuser": False, "current_user": "kalillac_owner",
        "database": "kalillac", "database_oid": "16384", "nonce": "a" * 32, "revision": "0015_finance_ledger"}


def _judge(result, role="kalillac_migrate", owner="kalillac_owner"):
    import json
    done = subprocess.run([sys.executable, "-I", "-B", "-c", _window_predicate(), role, owner, "kalillac", "16384",
                           "a" * 32, "0015_finance_ledger"], input=json.dumps(result) + "\n", capture_output=True,
                          text=True, timeout=60)
    return done.returncode


@pytest.mark.parametrize("change", [
    {"current_user": "kalillac_migrate"},          # the login read the schema as itself (never the owner)
    {"session_user": "kalillac_owner"},            # a session that is not the migration login
    {"login_superuser": True},                     # a superuser login
    {"current_user": "kalillac_v1_executor"},      # another role the login can reach
    {"nonce": "b" * 32}, {"database_oid": "1"}, {"revision": "0034_commercial_checkout_fence"},
    {"error": "InsufficientPrivilege"},
])
def test_the_window_accepts_only_the_migration_login_acting_as_the_owner(change):
    assert _judge(GOOD) == 0
    assert _judge(dict(GOOD, **change)) == 1
    without = dict(GOOD); without.pop("login_superuser")
    assert _judge(without) == 1                    # an older migrationcheck that does not report it
    assert _judge(GOOD, role="kalillac_owner", owner="kalillac_owner") == 1


def test_window_and_reconfigure_bind_the_owner_role_from_configuration():
    window = WINDOW.read_text(encoding="utf-8")
    reconfigure = RECONFIGURE.read_text(encoding="utf-8")
    for text in (window, reconfigure):
        assert "MIGRATION_OWNER_ROLE=${MIGRATION_OWNER_ROLE:-kalillac_owner}" in text
        assert '$MIGRATION_OWNER_ROLE != "$MIGRATION_DB_ROLE"' in text
    assert '*" session_user=$MIGRATION_DB_ROLE effective_role=$MIGRATION_OWNER_ROLE"' in reconfigure
    assert "?MIGRATION_OWNER_ROLE" in (HERE / "lib.sh").read_text(encoding="utf-8")
    assert "\nMIGRATION_OWNER_ROLE=\n" in (HERE / "production.env").read_text(encoding="utf-8")


# ---------------------------------------------------------------- the catalog refusal names every failed check
# The REAL catalog child, run as commercialcheck.run() runs it, with only its database driver replaced (the prelude
# below: sqlalchemy.create_engine returns a scripted connection, and the fingerprint judges catalog facts from
# candidate/tests/commercial_catalog_support.py with the real commercial_catalog.judge). The hosted rehearsal runs
# the same child against PostgreSQL.
PRELUDE = r'''
import hashlib, json, os, sys
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.getcwd(), "tests"))
import sqlalchemy
from kalillac_billing import closure
from kalillac_db import admin_privileges, commercial_catalog
import commercial_catalog_support as support
plan = json.loads(os.environ["KD_PLAN"])
closure.GUARD_SOURCE_SHA256 = hashlib.sha256(b"reviewed guard").hexdigest()
admin_privileges.HOLD_SOURCE_SHA256 = hashlib.sha256(b"reviewed hold").hexdigest()
sources = {closure.GUARD_SIGNATURE: plan["guard"], admin_privileges.HOLD_FUNCTION: plan["hold"]}
class Result:
    def __init__(self, rows):
        self.rows = rows
    def fetchone(self):
        return self.rows[0] if self.rows else None
    def fetchall(self):
        return self.rows
class Database:
    def execute(self, sql, params=None):
        if "rolsuper" in sql:
            return Result([("kalillac_migrate", False)])
        if sql.startswith("SET "):
            return Result([])
        if "current_user::text" in sql:
            return Result([("kalillac_migrate", "kalillac_owner")])
        if "pg_postmaster_start_time" in sql:
            return Result([("kalillac", "16384", "5432", "1700000000")])
        if "alembic_version" in sql:
            return Result([(revision,) for revision in plan["revisions"]])
        if "to_regprocedure" in sql:
            source = sources[params[0]]
            return Result([] if source is None else [(source,)])
        raise AssertionError("an unexpected query")
    def rollback(self):
        pass
class Raw:
    driver_connection = Database()
    def close(self):
        pass
class Engine:
    def raw_connection(self):
        return Raw()
    def dispose(self):
        pass
sqlalchemy.create_engine = lambda *args, **kwargs: Engine()
def fingerprint(db, revisions):
    if plan.get("raise"):
        raise RuntimeError(support.SECRETS[0])
    facts = support.mutated(plan["mutations"])
    return commercial_catalog.judge(support.hostile(facts) if plan.get("hostile") else facts, revisions)
commercial_catalog.fingerprint = fingerprint
'''
HEAD = "0039_billing_closure_guard"
SECRET_URL = "postgresql+psycopg://kalillac_migrate:hunter2@db.internal:5432/kalillac"


def _catalog(revisions=(HEAD,), guard="reviewed guard", hold="reviewed hold", mutations=(), **flags):
    pytest.importorskip("sqlalchemy")
    import json
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("commercialcheck_catalog_under_test", TOOL)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    plan = {"revisions": list(revisions), "guard": guard, "hold": hold, "mutations": list(mutations), **flags}
    env = dict(_no_database_env(KALILLAC_MIGRATION_OWNER_ROLE="kalillac_owner", KD_PLAN=json.dumps(plan)),
               KALILLAC_DATABASE_URL=SECRET_URL)
    return module.run(sys.executable, str(CANDIDATE), PRELUDE + module.CATALOG, [], env)


def test_the_catalog_check_accepts_the_reviewed_head():
    assert _catalog() == (0, "COMMERCIAL_CHECK_OK catalog identity=kalillac:16384:5432:1700000000"
                             " head=0039_billing_closure_guard commercial_catalog=head routines=reviewed"
                             " session_user=kalillac_migrate effective_role=kalillac_owner")


def test_one_departure_is_refused_and_named():
    code, line = _catalog(mutations=["hold_arguments"])
    assert code == 1
    assert line == ("COMMERCIAL_CHECK_FAILED catalog the commercial catalog is not exactly this release's head"
                    " failed=fingerprint routines=reviewed classification=unknown revision=0039_billing_closure_guard"
                    " states=c0030:complete,c0031:present,c0032:unknown,audit_actions:0033,c0034:present,"
                    "admin_grants:corrected reasons=hold_function_unrecognized,c0032_unknown"
                    " details=c0032.function.commercial_change_spending_hold.arguments")


def test_every_failed_check_and_every_departure_is_reported_in_one_line():
    code, line = _catalog(revisions=["0034_commercial_checkout_fence"], guard="another guard", hold=None,
                          mutations=["hold_arguments", "month_start_name", "identity_default", "escalation_rendering",
                                     "second_runtime_grantee"])
    assert code == 1
    assert line.startswith("COMMERCIAL_CHECK_FAILED catalog the database is not at this release's head"
                           " failed=revision,routines,fingerprint routines=closure_guard.body,spending_hold.missing"
                           " classification=unknown revision=0034_commercial_checkout_fence ")
    for detail in ("c0032.function.commercial_change_spending_hold.arguments",
                   "c0031.finance_account_buckets.constraint.ck_finance_account_buckets_month_start_valid.missing",
                   "c0031.finance_spending_holds.column.id.default",
                   "c0034.account_billing.constraint.ck_account_billing_checkout_escalation.definition",
                   "c0032.runtime.grantees"):
        assert detail in line


@pytest.mark.parametrize("revisions,guard,hold,mutations,failed", [
    pytest.param([], "reviewed guard", "reviewed hold", [], "revision,fingerprint", id="no-revision"),
    pytest.param([HEAD], None, "reviewed hold", [], "routines", id="guard-missing"),
    pytest.param([HEAD], "reviewed guard", "reviewed hold", ["guard_body_terminal"], "fingerprint",
                 id="terminal-guard-at-head"),
])
def test_each_check_still_refuses_on_its_own(revisions, guard, hold, mutations, failed):
    code, line = _catalog(revisions=revisions, guard=guard, hold=hold, mutations=mutations)
    assert code == 1 and line.startswith("COMMERCIAL_CHECK_FAILED catalog ") and f" failed={failed} " in line


def test_the_refusal_names_no_credential_or_customer_value():
    code, line = _catalog(mutations=["hold_arguments"], hostile=True)
    assert code == 1 and "c0032.function.commercial_change_spending_hold.arguments" in line
    for secret in ("hunter2", "db.internal", "customer@example.com", "sk_live_secretvalue", "@", "://"):
        assert secret not in line
    code, line = _catalog(revisions=["0034_commercial_checkout_fence"], hostile=True, **{"raise": True})
    assert (code, line) == (1, "COMMERCIAL_CHECK_FAILED catalog fingerprint: RuntimeError failed=revision")

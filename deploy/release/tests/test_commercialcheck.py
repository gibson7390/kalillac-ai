"""The production commercial preflight (commercialcheck.py): its result line and that it fails closed.

    python -m pytest deploy/release/tests/test_commercialcheck.py -v

No database is reached: the catalog mode is shown to refuse when the release's modules or settings are absent, and
the application mode to refuse a process environment that is not bound to the release and deployment. The checks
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

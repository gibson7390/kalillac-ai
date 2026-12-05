"""Provider ceilings on real PostgreSQL (disposable GitHub Actions job only).

Runs only in .github/workflows/provider-ceilings-postgres.yml, against the
job's throwaway PostgreSQL 16 service container. Run decision (made at
import, see authorization_decision):
  - outside GitHub Actions without the marker: the PostgreSQL tests skip;
  - GitHub Actions with the exact marker, a GitHub-hosted Linux runner and
    this workflow: they run;
  - anything else (GitHub Actions without or with a wrong marker, a marker
    outside the expected environment): collection FAILS, so a CI run can
    never pass by skipping.

Every connection (admin, migration, application, worker) is built with
explicit host=hostaddr=127.0.0.1, port 5432, database, user, password,
bounded timeouts, sslmode/gssencmode disabled and passfile=/dev/null; any
inherited libpq environment variable (PG*) fails the run before the first
connection. After connecting, the client-side address/port and the
server-side port, database, session/current user and a per-run database
comment are verified before any database work.

It drives the committed code: the Alembic chain (as a NOINHERIT migration
login assuming the owner role), the models, the provider_usage repository
and ProviderControls with protect -> reserve -> dispatch -> release, wrapped
as the application wraps them, and the anonymous daily allowance's
AnonymousQuota service and anonymous_usage repository. Provider terminals
are content-free local mocks; nothing leaves the runner and no application
server starts.
Concurrency uses separate spawned processes, each with its own engine and
connection; every worker group is owned by a try/finally from before its
first child exists, and every child is terminated, killed if needed and
reaped with bounded waits.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import importlib.util
import io
import multiprocessing
import os
import socket
import re
from pathlib import Path
import queue
import secrets
import signal
import time

import pytest

MARKER = "github-actions-service-container"
NAMESPACE_MARKER = "commercial-disposable-network-namespace"
WORKFLOW_FILE = ".github/workflows/provider-ceilings-postgres.yml"
# The only workflows that may set the disposable-PostgreSQL marker: each starts its own throwaway PostgreSQL 16
# on a GitHub-hosted Linux runner with random per-run passwords.
WORKFLOW_FILES = (WORKFLOW_FILE, ".github/workflows/commercial-backend-verification.yml")
CANDIDATE_DIR = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
PORT = 5432
HEAD = "0039_billing_closure_guard"
CHAIN = (
    "0039_billing_closure_guard",
    "0034_commercial_checkout_fence",
    "0033_commercial_closure_terminal",
    "0032_commercial_support_admin",
    "0031_finance_spending_controls",
    "0030_commercial_billing_closure",
    "0029_account_preferences",
    "0028_account_profiles",
    "0027_space_files",
    "0026_account_provider_attempts",
    "0025_v1_row_lock_anchor",
    "0024_v1_recovery_credential",
    "0023_v1_deletion_request",
    "0022_v1_quarantine",
    "0021_registration_activation",
    "0020_v1_password_change",
    "0019_v1_password_reset",
    "0018_v1_session_end",
    "0017_billing_cases",
    "0016_finance_provider_budgets",
    "0015_finance_ledger",
    "0014_v1_session_issuance",
    "0013_v1_session_revocation",
    "0012_v1_account_security",
    "0011_registration_intents",
    "0010_spaces",
    "0009_account_email_verification",
    "0008_account_recovery_tokens",
    "0007_anonymous_usage",
    "0006_provider_usage_pools",
    "0005_account_usage_slots",
    "0004_account_billing",
    "0003_account_usage_daily",
    "0002_account_entitlements",
    "0001_account_tables",
)
DATABASE = "ceiling_verify"
OWNER, MIGRATE, APP = "ceiling_owner", "ceiling_migrate", "ceiling_app"
REGISTRATION = "ceiling_registration"
# NOLOGIN V1 security service/executor roles required by migration 0013.
SERVICE, EXECUTOR = "ceiling_v1_security_service", "ceiling_v1_security_executor"
OPERATOR = "ceiling_v1_security_operator"
ANONYMOUS_TABLES = ("anonymous_usage_days", "anonymous_usage_slots")
PROVIDERS = ("openai", "brave", "tavily")
PERIOD = 2_000_000_000  # One accounting period for the whole job: no rollover.
RACERS = 8
CHILD_SECONDS = 60
INSUFFICIENT_PRIVILEGE = "42501"
SETTINGS = ("CEILING_PG_HOST", "CEILING_PG_PORT", "CEILING_PG_ADMIN_USER",
            "CEILING_PG_ADMIN_PASSWORD", "CEILING_PG_MIGRATE_PASSWORD", "CEILING_PG_APP_PASSWORD")
STATE = {"nonce": None}  # Per-run database comment; workers receive it in their spec.
ANONYMOUS_LIMIT = 10  # The approved KALILLAC_ANONYMOUS_DAILY_LIMIT.
ANONYMOUS_RACERS = 16
ANONYMOUS_BARRIER_SECONDS = 50  # Anonymous races only; provider workers keep 30.
# One fixed UTC instant, far from midnight, for both anonymous races: the
# parent's seeding, every worker and the row assertions share one usage date.
RACE_NOW = datetime(2030, 6, 15, 12, tzinfo=timezone.utc)
VISITOR = bytes(range(1, 33))  # Synthetic 32-byte visitor token; never a real browser's.


# --- run decision (finding 2) --------------------------------------------------------------

def authorization_decision(environ):
    """("run" | "skip" | "fail", reason). Pure, unit-tested below."""
    in_actions = environ.get("GITHUB_ACTIONS") == "true"
    marker = environ.get("CEILING_PG_DISPOSABLE")
    if not in_actions:
        if marker == NAMESPACE_MARKER:
            parent = environ.get("CEILING_PG_PARENT_NETNS", "")
            directory = environ.get("CEILING_PG_DATA_ROOT", "")
            if parent.isdecimal() and re.fullmatch(r"/tmp/kalillac-commercial-provider[.][A-Za-z0-9]+/data", directory):
                return "local", "disposable commercial PostgreSQL network namespace"
            return "fail", "the local PostgreSQL namespace and data root are missing or invalid"
        if marker is not None:
            return "fail", "the disposable-PostgreSQL marker is set outside GitHub Actions"
        return "skip", "runs only in the disposable GitHub Actions PostgreSQL job"
    if marker != MARKER:
        return "fail", "GitHub Actions without the exact disposable-PostgreSQL marker"
    if environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or environ.get("RUNNER_OS") != "Linux":
        return "fail", "the marker is set outside a GitHub-hosted Linux runner"
    if not any(f"/{workflow}@" in environ.get("GITHUB_WORKFLOW_REF", "") for workflow in WORKFLOW_FILES):
        return "fail", "the marker is set outside " + " or ".join(WORKFLOW_FILES)
    return "run", "disposable GitHub Actions PostgreSQL job"


DECISION, DECISION_REASON = authorization_decision(os.environ)
if DECISION == "local":
    # Verify that the local suite's hard-coded 5432 is isolated from the host.
    netns = Path("/proc/self/ns/net")
    if (not netns.exists() or str(netns.stat().st_ino) == os.environ["CEILING_PG_PARENT_NETNS"]
            or {name for _index, name in socket.if_nameindex()} != {"lo"}):
        DECISION, DECISION_REASON = "fail", "the local database is not in a separate loopback-only namespace"
    else:
        DECISION = "run"
if DECISION == "fail":
    pytest.fail("provider-ceiling PostgreSQL verification refused: " + DECISION_REASON, pytrace=False)


def test_authorization_decision_logic():
    good = {"GITHUB_ACTIONS": "true", "CEILING_PG_DISPOSABLE": MARKER, "RUNNER_ENVIRONMENT": "github-hosted",
            "RUNNER_OS": "Linux", "GITHUB_WORKFLOW_REF": f"owner/repo/{WORKFLOW_FILE}@refs/heads/x"}
    assert authorization_decision(good)[0] == "run"
    assert authorization_decision(dict(good, GITHUB_WORKFLOW_REF=(
        "owner/repo/.github/workflows/commercial-backend-verification.yml@refs/heads/x")))[0] == "run"
    assert authorization_decision({})[0] == "skip"
    local = {"CEILING_PG_DISPOSABLE": NAMESPACE_MARKER, "CEILING_PG_PARENT_NETNS": "1234",
             "CEILING_PG_DATA_ROOT": "/tmp/kalillac-commercial-provider.AbCD1234/data"}
    assert authorization_decision(local)[0] == "local"
    assert authorization_decision({**local, "CEILING_PG_DATA_ROOT": "/var/lib/postgresql/data"})[0] == "fail"
    for environ in (
            {"CEILING_PG_DISPOSABLE": MARKER},                       # Marker outside GitHub Actions.
            {"CEILING_PG_DISPOSABLE": "anything"},
            {"GITHUB_ACTIONS": "true"},                              # CI without the marker.
            dict(good, CEILING_PG_DISPOSABLE="wrong"),
            dict(good, RUNNER_ENVIRONMENT="self-hosted"),
            dict(good, RUNNER_OS="Windows"),
            dict(good, GITHUB_WORKFLOW_REF="owner/repo/.github/workflows/other.yml@refs/heads/x"),
            dict(good, GITHUB_WORKFLOW_REF="owner/repo/.github/workflows/commercial-backend-verification.yml.x@r"),
    ):
        assert authorization_decision(environ)[0] == "fail", environ


# --- libpq constraint (finding 1) ----------------------------------------------------------

def libpq_environment_overrides(environ):
    """Every libpq environment variable starts with PG (PGHOST, PGHOSTADDR,
    PGPORT, PGDATABASE, PGUSER, PGPASSWORD, PGPASSFILE, PGSERVICE,
    PGSERVICEFILE, PGSYSCONFDIR, PGOPTIONS, PGSSL*, PGREQUIRESSL, PGGSS*,
    PGTARGETSESSIONATTRS, ...); any of them is refused."""
    return sorted(name for name in environ if name.upper().startswith("PG"))


def test_libpq_environment_overrides_are_detected():
    assert libpq_environment_overrides({"PATH": "/usr/bin", "CEILING_PG_HOST": HOST}) == []
    found = libpq_environment_overrides({n: "x" for n in (
        "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGPASSFILE", "PGPORT", "PGDATABASE", "PGUSER",
        "PGOPTIONS", "PGSSLMODE", "PGSYSCONFDIR", "pghost")})
    assert len(found) == 11


def _settings():
    missing = [name for name in SETTINGS if not os.environ.get(name)]
    if missing:
        pytest.fail("disposable PostgreSQL settings missing: " + ", ".join(missing))
    if os.environ["CEILING_PG_HOST"] != HOST or os.environ["CEILING_PG_PORT"] != str(PORT):
        pytest.fail("the disposable service container must be reached on 127.0.0.1:5432")
    overrides = libpq_environment_overrides(os.environ)
    if overrides:
        pytest.fail("inherited libpq settings refused: " + ", ".join(overrides))
    return {name: os.environ[name] for name in SETTINGS}


def _password(role):
    return {MIGRATE: os.environ["CEILING_PG_MIGRATE_PASSWORD"],
            APP: os.environ["CEILING_PG_APP_PASSWORD"]}.get(role, os.environ["CEILING_PG_ADMIN_PASSWORD"])


def _verify_connection(conn, user, dbname, current=None):
    """Client- and server-side identity before any database work. (Behind the
    service container's port mapping the server sees its own container
    address, so the address is checked on the client side; the server must
    report a TCP connection on port 5432.)"""
    info = conn.info
    assert (info.host, info.hostaddr, info.port, info.dbname, info.user) == (HOST, HOST, PORT, dbname, user), \
        "connection is not exactly 127.0.0.1:5432/" + dbname
    row = conn.execute(
        "SELECT inet_server_addr() IS NOT NULL, inet_server_port(), current_database()::text, "
        "session_user::text, current_user::text, current_setting('server_version_num')::int, "
        "(SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database())"
    ).fetchone()
    assert row[:5] == (True, PORT, dbname, user, current or user), row[:5]
    assert row[5] >= 160000, "PostgreSQL 16 is required"
    if os.environ.get("CEILING_PG_DISPOSABLE") == NAMESPACE_MARKER and user == os.environ["CEILING_PG_ADMIN_USER"]:
        discovered = conn.execute("SELECT current_setting('data_directory')").fetchone()[0]
        assert discovered == os.environ["CEILING_PG_DATA_ROOT"], "database is not this disposable cluster"
    if dbname == DATABASE:
        assert STATE["nonce"] and row[6] == "ceiling-verify " + STATE["nonce"], "database is not this run's"


def _connect(user, dbname=DATABASE, *, autocommit=True, application="ceiling-verify"):
    """The only way any connection is made (psycopg, SQLAlchemy, workers)."""
    import psycopg
    if libpq_environment_overrides(os.environ):
        raise AssertionError("inherited libpq settings refused")
    conn = psycopg.connect(host=HOST, hostaddr=HOST, port=PORT, dbname=dbname, user=user,
                           password=_password(user), connect_timeout=5, sslmode="disable",
                           gssencmode="disable", passfile=os.devnull, target_session_attrs="any",
                           application_name=application, autocommit=autocommit,
                           options="-c statement_timeout=10000 -c lock_timeout=8000")
    try:
        _verify_connection(conn, user, dbname)
        if not autocommit:
            conn.rollback()
    except BaseException:
        conn.close()
        raise
    return conn


def _engine(user, application="ceiling-verify", **pool):
    """SQLAlchemy engine whose every physical connection comes from _connect()."""
    from sqlalchemy import create_engine
    return create_engine("postgresql+psycopg://", hide_parameters=True,
                         creator=lambda: _connect(user, autocommit=False, application=application), **pool)


def _identity(conn):
    return tuple(conn.execute("SELECT session_user::text, current_user::text").fetchone())


def _expect_sqlstate(conn, statement, sqlstate=INSUFFICIENT_PRIVILEGE):
    try:
        with conn.transaction(force_rollback=True):
            conn.execute(statement)
    except Exception as error:
        assert getattr(error, "sqlstate", None) == sqlstate, (statement, error)
        return
    pytest.fail("unexpectedly succeeded: " + statement)


def _alembic_config(**attributes):
    from alembic.config import Config
    config = Config(str(CANDIDATE_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(CANDIDATE_DIR / "migrations"))
    config.attributes.update(attributes)
    return config


# --- provisioning and exact migration ------------------------------------------------------

@pytest.fixture(scope="module")
def database():
    """Fresh roles and database in the throwaway server, then the real
    migration chain applied by the migration login assuming the owner."""
    if DECISION != "run":
        pytest.skip(DECISION_REASON)
    from psycopg import sql
    from sqlalchemy import pool
    from alembic import command
    from kalillac_db import migration_roles

    admin = _settings()["CEILING_PG_ADMIN_USER"]
    STATE["nonce"] = secrets.token_hex(16)
    ident, literal = sql.Identifier, sql.Literal
    with _connect(admin, "postgres") as conn:
        assert conn.execute("SELECT count(*) FROM pg_database WHERE datname = %s", [DATABASE]).fetchone() == (0,), \
            "expected a fresh disposable server"
        assert conn.execute("SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)",
                            [[OWNER, MIGRATE, APP, REGISTRATION, SERVICE, EXECUTOR, OPERATOR]]).fetchone() == (0,), \
            "expected a fresh disposable server"
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(ident(OWNER)))
        for role in (SERVICE, EXECUTOR, OPERATOR):
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
                                 " NOBYPASSRLS").format(ident(role)))
        # The operator's prerequisite for 0013: owner->executor, SET only.
        conn.execute(sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(ident(EXECUTOR), ident(OWNER)))
        for role in (MIGRATE, APP):
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(ident(role), literal(_password(role))))
        # Separate disposable authority principal required by migration 0011.
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
            ident(REGISTRATION), literal(secrets.token_urlsafe(32))))
        conn.execute(sql.SQL("GRANT {} TO {}").format(ident(OWNER), ident(MIGRATE)))
        conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(ident(DATABASE), ident(OWNER)))
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(ident(DATABASE)))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(ident(DATABASE), ident(MIGRATE), ident(APP)))
        conn.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(
            ident(DATABASE), literal("ceiling-verify " + STATE["nonce"])))
    with _connect(admin) as conn:
        conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        conn.execute(sql.SQL("CREATE SCHEMA kalillac AUTHORIZATION {}").format(ident(OWNER)))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA kalillac TO {}").format(ident(APP)))

    saved = {name: os.environ.get(name) for name in (
        migration_roles.OWNER_ROLE_ENV, migration_roles.APP_ROLE_ENV, "KALILLAC_MIGRATION_REGISTRATION_ROLE",
        migration_roles.V1_SECURITY_SERVICE_ROLE_ENV, migration_roles.V1_SECURITY_EXECUTOR_ROLE_ENV,
        migration_roles.V1_SECURITY_OPERATOR_ROLE_ENV)}
    os.environ[migration_roles.OWNER_ROLE_ENV] = OWNER
    os.environ[migration_roles.APP_ROLE_ENV] = APP
    os.environ["KALILLAC_MIGRATION_REGISTRATION_ROLE"] = REGISTRATION
    os.environ[migration_roles.V1_SECURITY_SERVICE_ROLE_ENV] = SERVICE
    os.environ[migration_roles.V1_SECURITY_EXECUTOR_ROLE_ENV] = EXECUTOR
    os.environ[migration_roles.V1_SECURITY_OPERATOR_ROLE_ENV] = OPERATOR
    migrator = _engine(MIGRATE, poolclass=pool.NullPool)  # Fresh physical connection, discarded after.
    try:
        with migrator.begin() as conn:
            raw = conn.connection.dbapi_connection
            assert _identity(raw) == (MIGRATE, MIGRATE)
            command.upgrade(_alembic_config(connection=conn), HEAD)
            assert _identity(raw) == (MIGRATE, OWNER)  # env.py assumed the owner role.
    finally:
        migrator.dispose()
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    yield admin


@pytest.fixture(scope="module")
def app_engine(database):
    engine = _engine(APP, pool_size=4, max_overflow=0)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def empty_pools(request):
    if "app_engine" in request.fixturenames:
        engine = request.getfixturevalue("app_engine")
        with engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM kalillac.provider_usage_pools")
            # Slots before their visitor-days.
            conn.exec_driver_sql("DELETE FROM kalillac.anonymous_usage_slots")
            conn.exec_driver_sql("DELETE FROM kalillac.anonymous_usage_days")
    yield


# --- committed code under test, with content-free local provider mocks --------------------

class LocalReject(Exception):
    """A confirmed local rejection after admission, before dispatch."""


class ProviderFailure(Exception):
    """A provider failure after dispatch."""


def make_service(factory, total, anonymous, period=PERIOD):
    from kalillac_routing.provider_controls import ProviderControls
    from kalillac_routing.provider_limits import ControlConfig, ProviderLimit
    config = ControlConfig({p: ProviderLimit(total, anonymous, period) for p in PROVIDERS})
    return ProviderControls(config, session_factory=lambda: factory)


def mock_provider(behavior, ledger, on_event=None):
    """A content-free terminal; counts entry and dispatch only."""
    from kalillac_routing import provider_usage

    def provider(*_args, **_kwargs):
        ledger["entered"] += 1
        if on_event:
            on_event("entered")
        if behavior == "reject_before_dispatch":
            raise LocalReject()
        if behavior == "hang_before_dispatch":
            while True:
                time.sleep(1)
        provider_usage.dispatched()  # The real seam: provider_controls.dispatch().
        ledger["dispatched"] += 1
        if on_event:
            on_event("dispatched")
        if behavior == "hang_after_dispatch":
            while True:
                time.sleep(1)
        if behavior == "fail_after_dispatch":
            raise ProviderFailure()
        return {"status": "completed"}
    return provider


def _tavily_terminal(mock):
    """The committed terminal stack (app_fastapi_candidate.py L326-387):
    protect(observe_tavily(...), "tavily"); its body admits exactly one
    search attempt (L340) before the transport, here the local mock."""
    from kalillac_routing import provider_controls, provider_usage

    def terminal(budget, operation, arguments):
        budget.admit_search_attempt()
        if operation not in ("search", "extract"):
            raise ValueError("unsupported search operation")
        return mock(budget, operation, arguments)
    return provider_controls.protect(provider_usage.observe_tavily(terminal), "tavily")


def _single_search(protected_tavily):
    """The committed outer single-search stack (L441-474):
    protect(observe_single_search(...)) with provider=None. For "tavily" under
    a request budget, protect bypasses its own reservation, observe passes
    through, and the body (L444-447) delegates to the protected terminal."""
    from kalillac_routing import provider_controls, provider_usage
    from kalillac_routing.request_budget import current_budget

    def single_attempt(provider, arguments):
        budget = current_budget()
        budget.ensure_open()
        assert provider == "tavily"
        response = protected_tavily(budget, "search", arguments)
        budget.ensure_open()
        return response
    return provider_controls.protect(provider_usage.observe_single_search(single_attempt))


def attempt_detail(service, provider, anonymous, mock):
    """One request through the application's wrapper stacks:
    (outcome, search admissions, model admissions)."""
    from kalillac_routing import provider_controls, provider_usage
    from kalillac_routing.request_budget import RequestBudget, budget_scope
    previous = provider_controls.SERVICE
    provider_controls.SERVICE = service
    state, token = provider_controls.begin_request()
    budget = RequestBudget(duration_seconds=30, max_model_attempts=8, max_search_attempts=8)
    try:
        provider_controls.account_status(not anonymous)
        with budget_scope(budget):
            if provider == "openai":
                provider_controls.protect(provider_usage.observe_model(mock), "openai")({})
            elif provider == "brave":
                provider_controls.protect(provider_usage.observe_single_search(mock))("brave", {})
            elif provider == "tavily":
                _tavily_terminal(mock)(budget, "search", {})
            elif provider == "tavily-extract":
                _tavily_terminal(mock)(budget, "extract", {})
            elif provider == "tavily-delegated":
                _single_search(_tavily_terminal(mock))("tavily", {})
            else:
                raise ValueError(provider)
        outcome = "ok"
    except provider_controls.CeilingBusy:
        outcome = "busy"
    except provider_controls.CeilingUnavailable:
        outcome = "unavailable"
    except LocalReject:
        outcome = "local_reject"
    except ProviderFailure:
        outcome = "provider_failure"
    finally:
        provider_controls.end_request(state, token)
        provider_controls.SERVICE = previous
    return outcome, budget.search_attempts, budget.model_attempts


def attempt(service, provider, anonymous, mock):
    return attempt_detail(service, provider, anonymous, mock)[0]


def counts(engine, provider="openai"):
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT total_attempts, anonymous_attempts FROM kalillac.provider_usage_pools WHERE provider = %(p)s",
            {"p": provider}).first()
    return tuple(row) if row else (0, 0)


def pool_rows(engine):
    with engine.connect() as conn:
        return {r[0]: tuple(r[1:]) for r in conn.exec_driver_sql(
            "SELECT provider, period_start, period_seconds, total_limit, anonymous_limit, "
            "total_attempts, anonymous_attempts FROM kalillac.provider_usage_pools").all()}


def run_sequence(service, plan):
    """plan: (provider, anonymous, behavior, expected outcome)."""
    ledger = {"entered": 0, "dispatched": 0}
    for provider, anonymous, behavior, expected in plan:
        got = attempt(service, provider, anonymous, mock_provider(behavior, ledger))
        assert got == expected, (provider, anonymous, behavior, got)
    return ledger


def _factory(engine):
    from sqlalchemy.orm import sessionmaker
    return sessionmaker(bind=engine, expire_on_commit=False)


# --- separate worker processes (findings 3 and 5) -----------------------------------------

def _worker(spec, barrier, results):
    """Child process: its own engine and connection, released by the barrier."""
    engine = None
    index = spec["index"]
    try:
        STATE["nonce"] = spec["nonce"]
        engine = _engine(APP, application=f"ceiling-worker-{index}", pool_size=1, max_overflow=0)
        service = make_service(_factory(engine), *spec["limits"])
        with engine.connect():
            pass  # The verified physical connection exists before the race starts.
        ledger = {"entered": 0, "dispatched": 0}
        on_event = (lambda name: results.put((index, "event", name))) if spec["events"] else None
        mock = mock_provider(spec["behavior"], ledger, on_event)
        barrier.wait(timeout=30)
        outcome = attempt(service, spec["provider"], spec["anonymous"], mock)
        results.put((index, "result", dict(ledger, outcome=outcome)))
    except BaseException as error:  # Reported to the parent, never swallowed.
        results.put((index, "error", f"{type(error).__name__}: {error}"))
        raise
    finally:
        if engine is not None:
            engine.dispose()


def _recheck_worker_environment():
    """A spawned worker repeats the parent's refusals against the environment
    it inherited: the disposable GitHub Actions decision, the disposable
    settings and the libpq override refusal (also enforced by _connect)."""
    decision, reason = DECISION, DECISION_REASON
    if decision != "run":
        raise AssertionError("worker refused: " + reason)
    _settings()


def _anonymous_worker(spec, barrier, results):
    """Child process: one anonymous reservation through the committed
    AnonymousQuota, on its own engine and connection, released by the barrier."""
    engine = None
    index = spec["index"]
    try:
        STATE["nonce"] = spec["nonce"]
        _recheck_worker_environment()
        from kalillac_accounts.anonymous_quota import AnonymousQuota
        from kalillac_db.repositories.anonymous_usage import AnonymousLimitReached
        engine = _engine(APP, application=f"anonymous-worker-{index}", pool_size=1, max_overflow=0)
        factory = _factory(engine)
        now = spec["now"]
        request = AnonymousQuota(spec["limit"], session_factory=lambda: factory,
                                 clock=lambda: now).new_request(spec["token"])
        with engine.connect():
            pass  # The verified physical connection exists before the race starts.
        barrier.wait(timeout=ANONYMOUS_BARRIER_SECONDS)
        try:
            request.reserve_now()
            outcome = {"outcome": "reserved", "slot": request.lease.slot}
        except AnonymousLimitReached as refused:
            outcome = {"outcome": refused.code, "status": refused.status_code}
        results.put((index, "result", outcome))
    except BaseException as error:  # Reported to the parent, never swallowed.
        results.put((index, "error", f"{type(error).__name__}: {error}"))
        raise
    finally:
        if engine is not None:
            engine.dispose()


def _anonymous_spec(index):
    return {"index": index, "token": VISITOR, "limit": ANONYMOUS_LIMIT, "now": RACE_NOW, "nonce": STATE["nonce"]}


def _spec(index, behavior="ok", limits=(RACERS, RACERS), anonymous=False, provider="openai",
          period=PERIOD, events=False):
    return {"index": index, "behavior": behavior, "limits": (limits[0], limits[1], period),
            "anonymous": anonymous, "provider": provider, "events": events, "nonce": STATE["nonce"]}


class Workers:
    """A group of spawned children. Each child is appended BEFORE it is
    started, so close() owns every child that can exist."""

    def __init__(self):
        self.context = multiprocessing.get_context("spawn")
        self.results = self.context.Queue()
        self.barrier = None
        self.processes = []

    def start(self, specs, target=_worker):
        assert [s["index"] for s in specs] == list(range(len(specs)))
        # Owned by the group until close(): Process.start() drops its own
        # reference to args (bpo-30775), and a collected Barrier unlinks its
        # named semaphores before spawned children can unpickle them
        # (FileNotFoundError in SemLock._rebuild).
        self.barrier = self.context.Barrier(len(specs))
        for spec in specs:
            process = self.context.Process(target=target, args=(spec, self.barrier, self.results), daemon=True)
            self.processes.append(process)
            process.start()
        self.assert_sync_objects_owned()

    def assert_sync_objects_owned(self):
        """Structural guard: while any child may still unpickle or use them,
        the Barrier and the result Queue are held by this group."""
        assert self.barrier is not None and self.barrier.parties == len(self.processes), \
            "the worker barrier is not owned for the group lifetime"
        assert self.results is not None, "the worker result queue is not owned for the group lifetime"

    def next_message(self, deadline):
        self.assert_sync_objects_owned()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail("missing worker messages: time bound exceeded")
        try:
            message = self.results.get(timeout=remaining)
        except queue.Empty:
            pytest.fail("missing worker messages: time bound exceeded")
        if type(message) is not tuple or len(message) != 3:
            pytest.fail(f"malformed worker message: {message!r}")
        index, kind, payload = message
        if type(index) is not int or not 0 <= index < len(self.processes):
            pytest.fail(f"worker message with an unknown index: {message!r}")
        if kind == "error":
            pytest.fail(f"worker {index} failed: {payload}")
        if kind not in ("event", "result"):
            pytest.fail(f"unknown worker message type: {message!r}")
        return index, kind, payload

    def no_trailing_messages(self):
        try:
            message = self.results.get(timeout=0.5)
        except queue.Empty:
            return
        pytest.fail(f"trailing worker message: {message!r}")

    def results_all(self):
        """Exactly one result per worker, no events, no duplicates, no
        trailing messages, and every exit code zero."""
        deadline = time.monotonic() + CHILD_SECONDS
        collected = {}
        while len(collected) < len(self.processes):
            index, kind, payload = self.next_message(deadline)
            if kind != "result":
                pytest.fail(f"unexpected {kind} from worker {index}")
            if index in collected:
                pytest.fail(f"duplicate result from worker {index}")
            collected[index] = payload
        for process in self.processes:
            process.join(timeout=15)
            if process.exitcode != 0:
                pytest.fail(f"worker exited with {process.exitcode}")
        self.no_trailing_messages()
        return [collected[i] for i in range(len(self.processes))]

    def close(self):
        """Bounded terminate/kill/wait/reap for EVERY child, even if one step
        fails; failures are reported only after all children are handled."""
        failures = []
        for number, process in enumerate(self.processes):
            if process.pid is None:
                continue  # start() failed before the OS process existed.
            for step in ("terminate", "kill"):
                try:
                    if process.is_alive():
                        getattr(process, step)()
                        process.join(timeout=5)
                except Exception as error:
                    failures.append(f"worker {number} {step}: {type(error).__name__}: {error}")
            try:
                if process.is_alive():
                    failures.append(f"worker {number} is still alive after kill")
                else:
                    process.join(timeout=5)
                    process.close()
            except Exception as error:
                failures.append(f"worker {number} reap: {type(error).__name__}: {error}")
        try:
            self.results.cancel_join_thread()
            self.results.close()
        except Exception as error:
            failures.append(f"result queue: {type(error).__name__}: {error}")
        self.barrier = None  # Released only after every child was handled.
        if failures:
            raise AssertionError("worker cleanup failed: " + "; ".join(failures))


@contextmanager
def worker_group(specs, target=_worker):
    """Ownership starts before the first child can exist."""
    group = Workers()
    try:
        group.start(specs, target)
        yield group
    finally:
        group.close()


def race(specs, target=_worker):
    with worker_group(specs, target) as group:
        return group.results_all()


def tally(results):
    return Counter(r["outcome"] for r in results)


# --- 1 and 2: migration endpoint, identities and privileges --------------------------------

def test_alembic_has_one_head_and_migrated_exactly_to_head(database):
    from alembic.script import ScriptDirectory
    script = ScriptDirectory.from_config(_alembic_config())
    assert script.get_heads() == [HEAD]
    assert tuple(r.revision for r in script.walk_revisions("base", "heads")) == CHAIN
    with _connect(database) as conn:
        assert conn.execute("SELECT version_num FROM kalillac.alembic_version").fetchall() == [(HEAD,)]
        tables = {r[0] for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'kalillac'").fetchall()}
    assert {"provider_usage_pools", *ANONYMOUS_TABLES, "account_recovery_tokens",
            "account_email_verification_tokens", "alembic_version"} <= tables


def test_roles_have_expected_identities_and_limited_privileges(database):
    with _connect(database) as conn:
        attributes = {r[0]: tuple(r[1:]) for r in conn.execute(
            "SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolbypassrls "
            "FROM pg_roles WHERE rolname = ANY(%s)", [[OWNER, MIGRATE, APP]]).fetchall()}
        assert attributes == {OWNER: (False, False, False, False, False, False),
                              MIGRATE: (False, False, False, False, True, False),
                              APP: (False, False, False, False, True, False)}
        members = set(conn.execute(
            "SELECT g.rolname, m.rolname, a.admin_option, a.inherit_option, a.set_option FROM pg_auth_members a "
            "JOIN pg_roles g ON g.oid = a.roleid JOIN pg_roles m ON m.oid = a.member "
            "WHERE g.rolname = ANY(%s) OR m.rolname = ANY(%s)", [[OWNER, MIGRATE, APP]] * 2).fetchall())
        # The migration login's owner membership, and the operator's approved
        # owner->executor edge for 0013: SET only, never INHERIT or ADMIN.
        assert members == {(OWNER, MIGRATE, False, False, True), (EXECUTOR, OWNER, False, False, True)}
        owners = {r[0] for r in conn.execute(
            "SELECT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'kalillac'").fetchall()}
        assert owners == {OWNER}
        table = "kalillac.provider_usage_pools"
        checks = [(APP, p, True) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")]
        checks += [(APP, p + " WITH GRANT OPTION", False) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")]
        checks += [(APP, p, False) for p in ("TRUNCATE", "REFERENCES", "TRIGGER")]
        checks += [(MIGRATE, p, False) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")]
        for role, privilege, expected in checks:
            assert conn.execute("SELECT has_table_privilege(%s::name, %s::text, %s::text)",
                                [role, table, privilege]).fetchone() == (expected,), (role, privilege)
        # The anonymous allowance tables (0007) get the same DML-only grant.
        for name in ANONYMOUS_TABLES:
            assert conn.execute(
                "SELECT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'kalillac' AND c.relname = %s", [name]).fetchall() == [(OWNER,)], name
            for role, privilege, expected in checks:
                assert conn.execute("SELECT has_table_privilege(%s::name, %s::text, %s::text)",
                                    [role, "kalillac." + name, privilege]).fetchone() == (expected,), (name, role, privilege)
        for role in (MIGRATE, APP):
            assert conn.execute("SELECT has_table_privilege(%s::name, 'kalillac.alembic_version'::text, 'SELECT'::text)",
                                [role]).fetchone() == (False,)
            for privilege in ("CREATE", "TEMPORARY", "CONNECT WITH GRANT OPTION"):
                assert conn.execute("SELECT has_database_privilege(%s::name, %s::text, %s::text)",
                                    [role, DATABASE, privilege]).fetchone() == (False,), (role, privilege)
            assert conn.execute("SELECT has_schema_privilege(%s::name, 'kalillac'::text, 'CREATE'::text)",
                                [role]).fetchone() == (False,)
    with _connect(APP) as conn:
        assert _identity(conn) == (APP, APP)
        for statement in ("TRUNCATE kalillac.provider_usage_pools", "CREATE TABLE kalillac.probe (x int)",
                          "CREATE TEMP TABLE probe (x int)", "SELECT version_num FROM kalillac.alembic_version",
                          f"SET ROLE {OWNER}"):
            _expect_sqlstate(conn, statement)
    with _connect(MIGRATE) as conn:
        assert _identity(conn) == (MIGRATE, MIGRATE)
        _expect_sqlstate(conn, "SELECT count(*) FROM kalillac.provider_usage_pools")  # No owner rights without SET ROLE.
        for name in ANONYMOUS_TABLES:
            _expect_sqlstate(conn, f"SELECT count(*) FROM kalillac.{name}")
        with conn.transaction(force_rollback=True):
            conn.execute(f"SET LOCAL ROLE {OWNER}")
            assert _identity(conn) == (MIGRATE, OWNER)
            assert conn.execute("SELECT version_num FROM kalillac.alembic_version").fetchone() == (HEAD,)
            for name in ANONYMOUS_TABLES:
                assert conn.execute(f"SELECT count(*) FROM kalillac.{name}").fetchone() == (0,), name
        assert _identity(conn) == (MIGRATE, MIGRATE)  # SET LOCAL ended with the rolled-back transaction.


# --- 3 to 6: concurrency, last slot, anonymous and total pools ----------------------------

def test_concurrent_first_row_creation(app_engine):
    results = race([_spec(i) for i in range(RACERS)])
    assert tally(results) == Counter(ok=RACERS)
    assert sum(r["entered"] for r in results) == sum(r["dispatched"] for r in results) == RACERS
    assert set(pool_rows(app_engine)) == {"openai"}  # Exactly one row, no duplicate-key failure.
    assert counts(app_engine) == (RACERS, 0)


def test_concurrent_first_row_creation_with_one_slot(app_engine):
    results = race([_spec(i, limits=(1, 1)) for i in range(RACERS)])
    assert tally(results) == Counter(ok=1, busy=RACERS - 1)
    assert sum(r["entered"] for r in results) == 1
    assert counts(app_engine) == (1, 0)


def test_last_slot_contention(app_engine):
    run_sequence(make_service(_factory(app_engine), 4, 4), [("openai", False, "ok", "ok")] * 3)
    results = race([_spec(i, limits=(4, 4)) for i in range(RACERS)])
    assert tally(results) == Counter(ok=1, busy=RACERS - 1)
    assert sum(r["entered"] for r in results) == sum(r["dispatched"] for r in results) == 1
    assert counts(app_engine) == (4, 0)


def test_anonymous_pool_and_total_pool(app_engine):
    service = make_service(_factory(app_engine), 3, 1)
    run_sequence(service, [("openai", True, "ok", "ok"), ("openai", True, "ok", "busy")])
    assert counts(app_engine) == (1, 1)
    run_sequence(service, [("openai", False, "ok", "ok"), ("openai", False, "ok", "ok")])
    assert counts(app_engine) == (3, 1)  # Authenticated reservations consumed only the total pool.
    run_sequence(service, [("openai", False, "ok", "busy"), ("openai", True, "ok", "busy")])
    assert counts(app_engine) == (3, 1)


def test_concurrent_mixed_anonymous_and_authenticated(app_engine):
    specs = [_spec(i, limits=(2, 1), anonymous=i % 2 == 0) for i in range(RACERS)]
    results = race(specs)
    assert tally(results) == Counter(ok=2, busy=RACERS - 2)
    anonymous_ok = sum(1 for s, r in zip(specs, results) if s["anonymous"] and r["outcome"] == "ok")
    assert anonymous_ok <= 1
    assert counts(app_engine) == (2, anonymous_ok)


# --- 7 to 9: refund, conservative charging and crashes ------------------------------------

def test_confirmed_local_rejection_before_dispatch_refunds(app_engine):
    service = make_service(_factory(app_engine), 1, 1)
    ledger = run_sequence(service, [("openai", True, "reject_before_dispatch", "local_reject"),
                                    ("openai", False, "reject_before_dispatch", "local_reject")])
    assert ledger == {"entered": 2, "dispatched": 0}
    assert counts(app_engine) == (0, 0)
    run_sequence(service, [("openai", True, "ok", "ok")])
    assert counts(app_engine) == (1, 1)


def test_dispatched_provider_failure_remains_charged(app_engine):
    service = make_service(_factory(app_engine), 2, 2)
    ledger = run_sequence(service, [("openai", True, "fail_after_dispatch", "provider_failure")])
    assert ledger == {"entered": 1, "dispatched": 1}
    assert counts(app_engine) == (1, 1)


@pytest.mark.parametrize("behavior, events", [
    ("hang_before_dispatch", ["entered"]),
    ("hang_after_dispatch", ["entered", "dispatched"]),
])
def test_crashed_worker_remains_charged(app_engine, behavior, events):
    with worker_group([_spec(0, behavior=behavior, limits=(2, 2), anonymous=True, events=True)]) as group:
        deadline = time.monotonic() + CHILD_SECONDS
        seen = []
        for _ in events:
            index, kind, payload = group.next_message(deadline)
            assert (index, kind) == (0, "event")
            seen.append(payload)
        assert seen == events
        process = group.processes[0]
        process.kill()  # A crash with unknown outcome: no release runs.
        process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
        group.no_trailing_messages()
    end = time.monotonic() + 15
    with app_engine.connect() as conn:
        while conn.exec_driver_sql("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'ceiling-worker-0'"
                                   ).scalar_one():
            assert time.monotonic() < end, "the crashed worker's backend did not end"
            time.sleep(0.2)
            conn.rollback()
    assert counts(app_engine) == (1, 1)
    run_sequence(make_service(_factory(app_engine), 2, 2), [("openai", True, "ok", "ok"), ("openai", True, "ok", "busy")])


# --- 10 to 13: configuration, independence, Tavily delegation, persistence ----------------

MISMATCHES = [(4, 1, PERIOD), (3, 2, PERIOD), (3, 1, PERIOD - 1)]
MISMATCH_IDS = ["total_limit", "anonymous_limit", "period_seconds"]


@pytest.mark.parametrize("total, anonymous, period", MISMATCHES, ids=MISMATCH_IDS)
def test_configuration_mismatch_fails_closed_in_process(app_engine, total, anonymous, period):
    run_sequence(make_service(_factory(app_engine), 3, 1), [("openai", False, "ok", "ok")])
    before = pool_rows(app_engine)
    ledger = run_sequence(make_service(_factory(app_engine), total, anonymous, period),
                          [("openai", False, "ok", "unavailable"), ("openai", True, "ok", "unavailable")])
    assert ledger == {"entered": 0, "dispatched": 0}
    assert pool_rows(app_engine) == before


def test_configuration_mismatch_fails_closed_across_processes(app_engine):
    run_sequence(make_service(_factory(app_engine), 3, 1), [("openai", False, "ok", "ok")])  # Seeded in the parent.
    before = pool_rows(app_engine)
    assert before["openai"][4:] == (1, 0)
    specs = [_spec(i, limits=(total, anonymous), period=period, anonymous=i == 1)
             for i, (total, anonymous, period) in enumerate(MISMATCHES)]
    results = race(specs)
    assert [r["outcome"] for r in results] == ["unavailable"] * len(MISMATCHES)
    assert all((r["entered"], r["dispatched"]) == (0, 0) for r in results)
    assert pool_rows(app_engine) == before


def test_provider_pools_are_independent(app_engine):
    service = make_service(_factory(app_engine), 1, 1)
    run_sequence(service, [("openai", True, "ok", "ok"), ("openai", True, "ok", "busy"),
                           ("brave", True, "ok", "ok"), ("tavily", True, "ok", "ok"),
                           ("brave", False, "ok", "busy"), ("tavily", False, "ok", "busy")])
    assert {p: counts(app_engine, p) for p in PROVIDERS} == {p: (1, 1) for p in PROVIDERS}


@pytest.mark.parametrize("path", ["tavily-delegated", "tavily-extract"])
def test_tavily_delegation_reserves_exactly_once(app_engine, path):
    # One slot: a double reservation would be refused; a bypass would charge nothing.
    service = make_service(_factory(app_engine), 1, 1)
    ledger = {"entered": 0, "dispatched": 0}
    assert attempt_detail(service, path, True, mock_provider("ok", ledger)) == ("ok", 1, 0)
    assert ledger == {"entered": 1, "dispatched": 1}
    assert {p: counts(app_engine, p) for p in PROVIDERS} == {"openai": (0, 0), "brave": (0, 0), "tavily": (1, 1)}
    # Rejection after the pool is full: zero terminal entry, dispatch and admission.
    assert attempt_detail(service, path, True, mock_provider("ok", ledger)) == ("busy", 0, 0)
    assert ledger == {"entered": 1, "dispatched": 1}
    assert counts(app_engine, "tavily") == (1, 1)


@pytest.mark.parametrize("path", ["tavily-delegated", "tavily-extract"])
def test_tavily_delegation_refunds_and_keeps_charges(app_engine, path):
    service = make_service(_factory(app_engine), 2, 2)
    ledger = {"entered": 0, "dispatched": 0}
    assert attempt_detail(service, path, True, mock_provider("reject_before_dispatch", ledger)) \
        == ("local_reject", 1, 0)
    assert ledger == {"entered": 1, "dispatched": 0}
    assert counts(app_engine, "tavily") == (0, 0)  # Confirmed pre-dispatch refund.
    assert attempt_detail(service, path, True, mock_provider("fail_after_dispatch", ledger)) \
        == ("provider_failure", 1, 0)
    assert ledger == {"entered": 2, "dispatched": 1}
    assert counts(app_engine, "tavily") == (1, 1)  # Dispatched failure stays charged.
    assert attempt_detail(service, path, True, mock_provider("ok", ledger)) == ("ok", 1, 0)
    assert counts(app_engine, "tavily") == (2, 2)
    assert attempt_detail(service, path, True, mock_provider("ok", ledger)) == ("busy", 0, 0)
    assert ledger == {"entered": 3, "dispatched": 2}


def test_counters_persist_across_closed_connections_and_a_new_engine(app_engine):
    first = _engine(APP)
    try:
        run_sequence(make_service(_factory(first), 2, 1), [("openai", True, "ok", "ok"), ("brave", False, "ok", "ok")])
        before = pool_rows(first)
    finally:
        first.dispose()  # Every connection of that engine is closed.
    second = _engine(APP)
    try:
        assert pool_rows(second) == before
        assert before["openai"][4:] == (1, 1) and before["brave"][4:] == (1, 0)
        run_sequence(make_service(_factory(second), 2, 1),
                     [("openai", True, "ok", "busy"), ("openai", False, "ok", "ok"), ("openai", False, "ok", "busy")])
        assert counts(second) == (2, 1)
    finally:
        second.dispose()


def test_rejected_requests_never_enter_the_provider_mock_or_dispatch(app_engine):
    service = make_service(_factory(app_engine), 1, 1)
    run_sequence(service, [(p, True, "ok", "ok") for p in PROVIDERS])
    ledger = run_sequence(service, [(p, anonymous, "ok", "busy") for p in PROVIDERS for anonymous in (True, False)])
    assert ledger == {"entered": 0, "dispatched": 0}
    results = race([_spec(i, limits=(1, 1)) for i in range(3)])
    assert tally(results) == Counter(busy=3)
    assert sum(r["entered"] + r["dispatched"] for r in results) == 0


# --- 14 to 18: anonymous daily allowance (0007) ---------------------------------------------

ANONYMOUS_COLUMNS = {
    "anonymous_usage_days": ["visitor_digest", "usage_date"],
    "anonymous_usage_slots": ["visitor_digest", "usage_date", "slot", "expires_at", "state", "completed_date"],
}


def anonymous_rows(engine):
    """(visitor-days, slots) as stored, ordered."""
    with engine.connect() as conn:
        days = conn.exec_driver_sql(
            "SELECT visitor_digest, usage_date FROM kalillac.anonymous_usage_days "
            "ORDER BY usage_date, visitor_digest").all()
        slots = conn.exec_driver_sql(
            "SELECT visitor_digest, usage_date, slot, state, completed_date FROM kalillac.anonymous_usage_slots "
            "ORDER BY usage_date, visitor_digest, slot").all()
    return [tuple(r) for r in days], [tuple(r) for r in slots]


def anonymous_quota(engine, clock=None, limit=ANONYMOUS_LIMIT, **options):
    from kalillac_accounts.anonymous_quota import AnonymousQuota
    factory = _factory(engine)
    return AnonymousQuota(limit, session_factory=lambda: factory, clock=clock, **options)


def anonymous_reserved(service, token=VISITOR):
    request = service.new_request(token)
    request.reserve_now()
    return request


def test_anonymous_first_row_race_admits_exactly_the_limit(app_engine):
    results = race([_anonymous_spec(i) for i in range(ANONYMOUS_RACERS)], _anonymous_worker)
    assert Counter(r["outcome"] for r in results) == Counter(
        reserved=ANONYMOUS_LIMIT, anonymous_daily_limit_reached=ANONYMOUS_RACERS - ANONYMOUS_LIMIT)
    assert all(r["status"] == 429 for r in results if r["outcome"] != "reserved")
    assert sorted(r["slot"] for r in results if r["outcome"] == "reserved") == list(range(ANONYMOUS_LIMIT))
    from kalillac_accounts.anonymous_quota import day_digest
    digest, usage_date = day_digest(VISITOR, RACE_NOW.date()), RACE_NOW.date()
    days, slots = anonymous_rows(app_engine)
    assert days == [(digest, usage_date)]  # Exactly one visitor-day row, no duplicate-key failure.
    assert slots == [(digest, usage_date, n, "pending", None) for n in range(ANONYMOUS_LIMIT)]


def test_anonymous_last_slot_contention(app_engine):
    from kalillac_accounts.anonymous_quota import day_digest
    seeded = anonymous_quota(app_engine, clock=lambda: RACE_NOW)
    for _ in range(ANONYMOUS_LIMIT - 1):
        anonymous_reserved(seeded)  # Nine consuming pending slots at the race instant.
    results = race([_anonymous_spec(i) for i in range(RACERS)], _anonymous_worker)
    assert Counter(r["outcome"] for r in results) == Counter(
        reserved=1, anonymous_daily_limit_reached=RACERS - 1)
    assert [r["slot"] for r in results if r["outcome"] == "reserved"] == [ANONYMOUS_LIMIT - 1]
    digest, usage_date = day_digest(VISITOR, RACE_NOW.date()), RACE_NOW.date()
    days, slots = anonymous_rows(app_engine)
    assert days == [(digest, usage_date)]
    assert slots == [(digest, usage_date, n, "pending", None) for n in range(ANONYMOUS_LIMIT)]


def test_anonymous_midnight_rollover_prepares_under_the_new_day(app_engine, monkeypatch):
    import kalillac_accounts.anonymous_quota as service_module
    from kalillac_accounts.anonymous_quota import day_digest
    old_day, new_day = date(2030, 1, 1), date(2030, 1, 2)
    clock = {"now": datetime(2030, 1, 1, 23, 59, 59, tzinfo=timezone.utc)}
    service = anonymous_quota(app_engine, clock=lambda: clock["now"])
    request = anonymous_reserved(service)
    old = request.lease
    assert (old.visitor_digest, old.usage_date) == (day_digest(VISITOR, old_day), old_day)

    seen = {}
    real = service_module.roll_over_anonymous_slot

    def observed_roll_over(*args):
        replacement = real(*args)
        # Inside the transaction, before commit: the request still holds the
        # old lease, and another connection sees neither change yet.
        seen["lease_before_commit"] = request.lease
        with _connect(APP) as other:
            seen["visible_before_commit"] = other.execute(
                "SELECT usage_date, state FROM kalillac.anonymous_usage_slots ORDER BY usage_date").fetchall()
        return replacement
    monkeypatch.setattr(service_module, "roll_over_anonymous_slot", observed_roll_over)

    clock["now"] = datetime(2030, 1, 2, 0, 0, 1, tzinfo=timezone.utc)
    assert request.complete_now() == new_day
    new = request.lease
    assert seen == {"lease_before_commit": old, "visible_before_commit": [(old_day, "pending")]}
    assert new is not old and not request.holds_token
    assert (new.visitor_digest, new.usage_date) == (day_digest(VISITOR, new_day), new_day)
    assert new.visitor_digest != old.visitor_digest
    days, slots = anonymous_rows(app_engine)
    assert days == [(old.visitor_digest, old_day), (new.visitor_digest, new_day)]
    assert slots == [(old.visitor_digest, old_day, 0, "released", None),
                     (new.visitor_digest, new_day, 0, "ready", new_day)]
    assert request.record_sent_now() == new_day
    assert anonymous_rows(app_engine)[1][1] == (new.visitor_digest, new_day, 0, "completed", new_day)
    # No stored cross-day identifier or mapping: the anonymous schema is
    # unchanged and every row carries only its own day's digest.
    with app_engine.connect() as conn:
        columns = {}
        for table, column in conn.exec_driver_sql(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'kalillac' AND table_name LIKE 'anonymous%%' "
                "ORDER BY table_name, ordinal_position").all():
            columns.setdefault(table, []).append(column)
    assert columns == ANONYMOUS_COLUMNS
    days, slots = anonymous_rows(app_engine)
    assert all(row[0] == day_digest(VISITOR, row[1]) for row in days + slots)


def test_anonymous_expiry_recovers_pending_and_keeps_ready_charged(app_engine):
    from kalillac_db.repositories.anonymous_usage import AnonymousLimitReached
    clock = {"now": datetime(2030, 3, 1, 12, tzinfo=timezone.utc)}
    service = anonymous_quota(app_engine, clock=lambda: clock["now"], limit=3, ttl=timedelta(seconds=5))
    pending = anonymous_reserved(service)   # Crashes before preparation.
    ready = anonymous_reserved(service)
    ready.complete_now()                    # Crashes after preparation, before settlement.
    completed = anonymous_reserved(service)
    completed.complete_now()
    completed.record_sent_now()
    with pytest.raises(AnonymousLimitReached):
        anonymous_reserved(service)
    clock["now"] += timedelta(seconds=5)
    replacement = anonymous_reserved(service)  # Recovery frees only the expired pending slot.
    assert replacement.lease.slot == pending.lease.slot
    assert replacement.lease.expires_at > pending.lease.expires_at

    def states():
        return [row[2:4] for row in anonymous_rows(app_engine)[1]]
    assert states() == [(0, "pending"), (1, "uncertain"), (2, "completed")]
    for lease in (pending.lease, ready.lease, completed.lease):
        service.release(lease)  # Stale, uncertain and completed: no refund.
    assert states() == [(0, "pending"), (1, "uncertain"), (2, "completed")]
    with pytest.raises(AnonymousLimitReached):
        anonymous_reserved(service)  # Uncertain and completed still consume capacity.
    assert len(states()) == 3


def test_anonymous_pruning_skips_locked_rows_and_is_bounded(app_engine):
    from kalillac_accounts.anonymous_quota import day_digest
    from kalillac_db.repositories.anonymous_usage import prune_anonymous_days
    today = date(2030, 6, 15)
    old_days = [today - timedelta(days=n) for n in (6, 5, 4, 3, 2)]  # All older than yesterday.
    kept_days = [today - timedelta(days=1), today]
    seeded = {}
    with app_engine.begin() as conn:
        for number, day in enumerate(old_days + kept_days):
            digest = day_digest(bytes([number + 1]) * 32, day)
            seeded[day] = digest
            conn.exec_driver_sql("INSERT INTO kalillac.anonymous_usage_days VALUES (%(d)s, %(u)s)",
                                 {"d": digest, "u": day})
            conn.exec_driver_sql(
                "INSERT INTO kalillac.anonymous_usage_slots VALUES (%(d)s, %(u)s, 0, %(e)s, 'completed', %(u)s)",
                {"d": digest, "u": day, "e": datetime(2030, 1, 1, tzinfo=timezone.utc)})
    factory = _factory(app_engine)

    def prune(batch):
        started = time.monotonic()
        with factory() as session, session.begin():
            deleted = prune_anonymous_days(session, today, batch=batch)
        elapsed = time.monotonic() - started
        assert elapsed < 3, f"pruning waited {elapsed:.1f}s"  # The connection lock timeout is 8s.
        return deleted

    def remaining():
        days, slots = anonymous_rows(app_engine)
        assert [row[:2] for row in slots] == days  # Each remaining day keeps its own slot.
        return [day for _, day in days]

    locked_day = old_days[0]  # The oldest: first in pruning order.
    holder = _connect(APP, autocommit=False, application="anonymous-lock-holder")
    try:
        assert holder.execute(
            "SELECT usage_date FROM kalillac.anonymous_usage_days WHERE visitor_digest = %s AND usage_date = %s "
            "FOR UPDATE", [seeded[locked_day], locked_day]).fetchall() == [(locked_day,)]
        assert prune(2) == 2
        assert remaining() == [locked_day] + old_days[3:] + kept_days
        assert prune(2) == 2
        assert remaining() == [locked_day] + kept_days
        assert prune(2) == 0  # Only the locked row is eligible, and it is skipped.
        assert remaining() == [locked_day] + kept_days
    finally:
        holder.rollback()
        holder.close()
    assert prune(2) == 1  # A later prune removes it once the lock is released.
    assert remaining() == kept_days
    assert prune(2) == 0
    assert remaining() == kept_days


# --- Financial Safeguards ledger (0015) on real PostgreSQL ---------------------------------
#
# The committed ProviderControls with a FinancialConfig, driven through protect()
# exactly as the application wraps each seam (finance_test_support.attempt).
# Every test uses its own UTC month, so ledger rows never interact across tests;
# the application role cannot delete ledger rows or latches, so latches are
# cleared between tests by the disposable admin role (the operator's action).

FINANCE_TOTAL = 1000  # Attempt ceilings far above every financial ceiling below.
FINANCE_TABLES = {
    "finance_ledger_buckets": {"period_kind", "period_start", "scope", "reserved_microusd", "settled_microusd",
                               "overrun_microusd"},
    "finance_reservations": {"id", "provider", "scope", "day", "month", "reserved_microusd", "state",
                             "charged_microusd", "overrun_microusd", "bound_exceeded", "basis", "created_at",
                             "resolved_at", "account_id"},
    "finance_account_buckets": {"account_id", "period_kind", "period_start", "scope", "reserved_microusd",
                                "settled_microusd", "overrun_microusd"},
    "finance_spending_holds": {"id", "paused", "occurred_at"},
    "finance_unsafe_latches": {"scope", "reason", "latched_at", "reservation_id"},
    "finance_provider_buckets": {"period_kind", "period_start", "provider", "reserved_microusd",
                                 "settled_microusd", "overrun_microusd"},
    "finance_operator_actions": {"id", "action", "scope", "reason", "reservation_id", "charged_microusd",
                                 "performed_at"},
}
# The application may insert into these but never change a row.
FINANCE_APPEND_ONLY = {"finance_unsafe_latches", "finance_operator_actions"}


def _fin():
    import finance_test_support
    return finance_test_support


def _when(month, day=15, hour=12, year=2031, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _r():
    fin = _fin()
    return fin.openai_reservation(fin.finance_config())


def make_finance_service(factory, finance, clock, total=FINANCE_TOTAL):
    from kalillac_routing.provider_controls import ProviderControls
    from kalillac_routing.provider_limits import ControlConfig, ProviderLimit
    config = ControlConfig({p: ProviderLimit(total, total, PERIOD) for p in PROVIDERS})
    return ProviderControls(config, session_factory=lambda: factory,
                            clock=clock if callable(clock) else (lambda: clock), finance=finance)


@pytest.fixture
def finance_latches(database):
    def clear():
        with _connect(database) as conn:
            conn.execute("DELETE FROM kalillac.finance_unsafe_latches")
    clear()
    yield
    clear()


def _finance_worker(spec, barrier, results):
    """Child process: one attempt with both ledgers on its own engine and connection."""
    engine = None
    index = spec["index"]
    try:
        STATE["nonce"] = spec["nonce"]
        _recheck_worker_environment()
        fin = _fin()
        engine = _engine(APP, application=f"finance-worker-{index}", pool_size=1, max_overflow=0)
        finance = fin.finance_config(day=spec["day"], month=spec["month"], provider_day=spec["provider_day"],
                                     max_request=spec["max_request"])
        service = make_finance_service(_factory(engine), finance, spec["now"])
        with engine.connect():
            pass  # The verified physical connection exists before the race starts.
        on_event = (lambda name: results.put((index, "event", name))) if spec["events"] else None
        barrier.wait(timeout=30)
        outcome = fin.attempt(service, provider=spec["provider"], traffic=spec["traffic"], behavior=spec["behavior"],
                              value=spec["value"], on_event=on_event)
        results.put((index, "result", outcome))
    except BaseException as error:  # Reported to the parent, never swallowed.
        results.put((index, "error", f"{type(error).__name__}: {error}"))
        raise
    finally:
        if engine is not None:
            engine.dispose()


def _finance_spec(index, now, day, month=None, traffic="anonymous", behavior="ok", value="missing",
                  provider="openai", events=False, provider_day=None, max_request=None):
    fin = _fin()
    return {"index": index, "now": now, "day": day, "month": month or tuple(v * 31 for v in day),
            "traffic": traffic, "behavior": behavior, "provider": provider, "events": events,
            "provider_day": provider_day, "max_request": max_request,
            "value": fin.model_response(usage=False) if value == "missing" else value, "nonce": STATE["nonce"]}


def _finance_race(specs):
    return race(specs, target=_finance_worker)


def _ledger(app_engine):
    return _factory(app_engine)


def test_finance_tables_columns_and_narrow_grants(database):
    with _connect(database) as conn:
        for table, columns in FINANCE_TABLES.items():
            assert {r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'kalillac' "
                "AND table_name = %s", [table]).fetchall()} == columns, table
            allowed = {"SELECT"}
            if table != "finance_spending_holds":
                allowed.add("INSERT")
                if table not in FINANCE_APPEND_ONLY:
                    allowed.add("UPDATE")
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert conn.execute("SELECT has_table_privilege(%s::name, %s::text, %s::text)",
                                    [APP, "kalillac." + table, privilege]).fetchone() == (privilege in allowed,), \
                    (table, privilege)
                assert conn.execute("SELECT has_table_privilege(%s::name, %s::text, %s::text)",
                                    [APP, "kalillac." + table, privilege + " WITH GRANT OPTION"]).fetchone() \
                    == (False,), (table, privilege)
    with _connect(APP) as conn:
        for statement in ("DELETE FROM kalillac.finance_unsafe_latches",
                          "UPDATE kalillac.finance_unsafe_latches SET reason = 'overrun'",
                          "DELETE FROM kalillac.finance_reservations",
                          "DELETE FROM kalillac.finance_account_buckets",
                          "UPDATE kalillac.finance_spending_holds SET paused = false",
                          "INSERT INTO kalillac.finance_spending_holds(paused,occurred_at) VALUES (true, now())",
                          "DELETE FROM kalillac.finance_ledger_buckets",
                          "TRUNCATE kalillac.finance_ledger_buckets",
                          "DELETE FROM kalillac.finance_provider_buckets",
                          "TRUNCATE kalillac.finance_provider_buckets",
                          "DELETE FROM kalillac.finance_operator_actions",
                          "UPDATE kalillac.finance_operator_actions SET charged_microusd = 0",
                          "SELECT scope FROM kalillac.finance_unsafe_latches FOR UPDATE"):
            _expect_sqlstate(conn, statement)
        _expect_sqlstate(conn, "INSERT INTO kalillac.finance_provider_buckets VALUES "
                               "('month', DATE '2031-01-02', 'openai', 0, 0, 0)", "23514")
        _expect_sqlstate(conn, "INSERT INTO kalillac.finance_provider_buckets VALUES "
                               "('day', DATE '2031-01-02', 'groq', 0, 0, 0)", "23514")
        _expect_sqlstate(conn, "INSERT INTO kalillac.finance_operator_actions VALUES "
                               "(gen_random_uuid(), 'clear_latch', 'free', NULL, NULL, 0, now())", "23514")
        _expect_sqlstate(conn, "INSERT INTO kalillac.finance_operator_actions VALUES "
                               "(gen_random_uuid(), 'refund', NULL, NULL, NULL, 0, now())", "23514")
        # A calendar month is stored by its first day only.
        _expect_sqlstate(conn, "INSERT INTO kalillac.finance_ledger_buckets VALUES "
                               "('month', DATE '2031-01-02', 'global', 0, 0, 0)", "23514")
        _expect_sqlstate(conn, "INSERT INTO kalillac.finance_ledger_buckets VALUES "
                               "('day', DATE '2031-01-02', 'global', -1, 0, 0)", "23514")


def test_finance_concurrent_free_reservations_never_exceed_the_free_ceiling(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(1), fin.scopes_for(3 * R + R // 2, 3 * R + R // 2)
    results = _finance_race([_finance_spec(i, now, day) for i in range(RACERS)])
    assert tally(results) == Counter(ok=3, busy=RACERS - 3)
    assert sum(r["entered"] for r in results) == sum(r["dispatched"] for r in results) == 3
    factory = _ledger(app_engine)
    assert fin.bucket(factory, "day", now.date(), "free") == (0, 3 * R, 0)
    assert fin.bucket(factory, "day", now.date(), "global") == (0, 3 * R, 0)
    assert fin.bucket(factory, "day", now.date(), "paid") == (0, 0, 0)
    fin.check_invariants(factory, fin.finance_config(day=day).limits, {now.date(), date(2031, 1, 1)})
    assert counts(app_engine) == (3, 3)  # Refused reservations consumed no attempt either.


def test_finance_concurrent_paid_reservations_never_exceed_the_paid_ceiling(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(2), fin.scopes_for(R, 2 * R + R // 2)
    results = _finance_race([_finance_spec(i, now, day, traffic="paid") for i in range(RACERS)])
    assert tally(results) == Counter(ok=2, busy=RACERS - 2)
    factory = _ledger(app_engine)
    assert fin.bucket(factory, "day", now.date(), "paid") == (0, 2 * R, 0)
    assert fin.bucket(factory, "day", now.date(), "free") == (0, 0, 0)
    assert counts(app_engine) == (2, 0)


def test_finance_free_racing_cannot_consume_paid_capacity(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(3), fin.scopes_for(2 * R + R // 2, 2 * R + R // 2)
    specs = [_finance_spec(i, now, day, traffic=("anonymous", "free", "paid")[i % 3]) for i in range(RACERS + 1)]
    results = _finance_race(specs)
    by_scope = Counter(("paid" if s["traffic"] == "paid" else "free", r["outcome"]) for s, r in zip(specs, results))
    assert by_scope[("free", "ok")] == 2 and by_scope[("paid", "ok")] == 2
    # Free exhaustion refused free only; paid kept exactly its own ceiling.
    factory = _ledger(app_engine)
    assert fin.attempt(make_finance_service(factory, fin.finance_config(day=day), now), traffic="paid")["outcome"] \
        == "busy"
    assert fin.bucket(factory, "day", now.date(), "global") == (0, 4 * R, 0)


def test_finance_free_and_paid_racing_against_an_exhausted_global_headroom(app_engine, database, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(4), fin.scopes_for(4 * R, 4 * R)
    seeded = day[0] - 3 * R - R // 2  # GLOBAL exposure already consumed (for example by overruns).
    with _connect(database) as conn:
        conn.execute("INSERT INTO kalillac.finance_ledger_buckets VALUES ('day', %s, 'global', 0, %s, 0)",
                     [now.date(), seeded])
    specs = [_finance_spec(i, now, day, traffic="paid" if i % 2 else "anonymous") for i in range(RACERS)]
    results = _finance_race(specs)
    assert tally(results) == Counter(ok=3, busy=RACERS - 3)
    factory = _ledger(app_engine)
    assert fin.bucket(factory, "day", now.date(), "global") == (0, seeded + 3 * R, 0)
    assert sum(fin.bucket(factory, "day", now.date(), s)[1] for s in ("free", "paid")) == 3 * R


def test_finance_day_and_month_ceilings_hold_together_under_concurrency(app_engine, finance_latches):
    fin, R = _fin(), _r()
    day, month = fin.scopes_for(4 * R, 4 * R), fin.scopes_for(5 * R, 5 * R)
    first = _when(5, day=10)
    service = make_finance_service(_ledger(app_engine), fin.finance_config(day=day, month=month), first)
    assert [fin.attempt(service, value=fin.model_response(usage=False))["outcome"] for _ in range(3)] == ["ok"] * 3
    later = _when(5, day=11)  # A fresh day with 4 R of day room, but 2 R of month room.
    results = _finance_race([_finance_spec(i, later, day, month) for i in range(RACERS)])
    assert tally(results) == Counter(ok=2, busy=RACERS - 2)
    factory = _ledger(app_engine)
    assert fin.bucket(factory, "day", first.date(), "free") == (0, 3 * R, 0)
    assert fin.bucket(factory, "day", later.date(), "free") == (0, 2 * R, 0)
    assert fin.bucket(factory, "month", date(2031, 5, 1), "free") == (0, 5 * R, 0)


def test_finance_reservation_commits_before_dispatch_and_release_returns_it(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now = _when(6)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    seen = {}

    def on_event(name):
        if name == "entered":  # Read on another pooled connection: only committed data is visible.
            seen["rows"] = [(r["state"], r["reserved"]) for r in fin.reservations(factory) if r["day"] == now.date()]
            seen["global"] = fin.bucket(factory, "day", now.date(), "global")
    assert fin.attempt(service, value=fin.model_response(10, 10), on_event=on_event)["outcome"] == "ok"
    assert seen == {"rows": [("reserved", R)], "global": (R, 0, 0)}
    assert fin.attempt(service, behavior="reject_before_dispatch")["outcome"] == "local_reject"
    states = sorted(r["state"] for r in fin.reservations(factory) if r["day"] == now.date())
    assert states == ["released", "settled"]
    assert fin.bucket(factory, "day", now.date(), "global")[0] == 0
    assert counts(app_engine) == (1, 1)


@pytest.mark.parametrize("behavior, events", [
    ("hang_before_dispatch", ["entered"]),
    ("hang_after_dispatch", ["entered", "dispatched"]),
])
def test_finance_killed_worker_stays_charged_across_a_restart(app_engine, finance_latches, behavior, events):
    fin, R = _fin(), _r()
    now = _when(7, day=1 if behavior == "hang_before_dispatch" else 2)
    day = fin.scopes_for(2 * R, 2 * R)
    with worker_group([_finance_spec(0, now, day, behavior=behavior, events=True)], _finance_worker) as group:
        deadline = time.monotonic() + CHILD_SECONDS
        assert [group.next_message(deadline)[2] for _ in events] == events
        process = group.processes[0]
        process.kill()  # SIGKILL: no release, settlement or cleanup can run.
        process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
        group.no_trailing_messages()
    end = time.monotonic() + 15
    with app_engine.connect() as conn:
        while conn.exec_driver_sql("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'finance-worker-0'"
                                   ).scalar_one():
            assert time.monotonic() < end, "the killed worker's backend did not end"
            time.sleep(0.2)
            conn.rollback()
    engine = _engine(APP, application="finance-restart", pool_size=1, max_overflow=0)  # A new process's view.
    try:
        factory = _factory(engine)
        assert fin.bucket(factory, "day", now.date(), "free") == (R, 0, 0)
        assert [r["state"] for r in fin.reservations(factory) if r["day"] == now.date()] == ["reserved"]
        service = make_finance_service(factory, fin.finance_config(day=day), now)
        assert [fin.attempt(service)["outcome"] for _ in range(2)] == ["ok", "busy"]
    finally:
        engine.dispose()


def test_finance_settlement_failure_stays_charged(app_engine, database, finance_latches):
    fin, R = _fin(), _r()
    now = _when(8)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    holder = _connect(database, autocommit=False, application="finance-lock-holder")

    def on_event(name):
        if name == "dispatched":  # Settlement will hit a held lock and its 3 s lock timeout.
            holder.execute("LOCK TABLE kalillac.finance_reservations IN ACCESS EXCLUSIVE MODE")
    try:
        assert fin.attempt(service, value=fin.model_response(10, 10), on_event=on_event)["outcome"] == "ok"
    finally:
        holder.rollback()
        holder.close()
    assert [(r["state"], r["reserved"]) for r in fin.reservations(factory) if r["day"] == now.date()] == \
        [("reserved", R)]
    assert fin.bucket(factory, "day", now.date(), "global") == (R, 0, 0)


def test_finance_database_unavailable_means_no_dispatch(app_engine, database, finance_latches):
    fin = _fin()
    now = _when(9)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    holder = _connect(database, autocommit=False, application="finance-lock-holder")
    try:
        holder.execute("LOCK TABLE kalillac.finance_ledger_buckets IN ACCESS EXCLUSIVE MODE")
        result = fin.attempt(service)
    finally:
        holder.rollback()
        holder.close()
    assert result == {"entered": 0, "dispatched": 0, "outcome": "unavailable"}
    assert counts(app_engine) == (0, 0)  # The attempt reservation rolled back with it.


def test_finance_settlement_by_usage(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now = _when(10)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    fin.attempt(service, value=fin.model_response(usage=False))
    fin.attempt(service, value=fin.model_response(1000, 200, cached=400))
    fin.attempt(service, provider="brave")
    fin.attempt(service, provider="tavily", value={"results": []})
    rows = sorted((r["provider"], r["charged"], r["basis"]) for r in fin.reservations(factory) if r["day"] == now.date())
    below = -(-(600 * 125_000 + 400 * 10_000 + 200 * 500_000) // 1_000_000)
    assert rows == sorted([("openai", R, "missing"), ("openai", below, "usage"), ("brave", 5000, "usage"),
                           ("tavily", 8000, "missing")])
    assert fin.bucket(factory, "day", now.date(), "free") == (0, R + below + 5000 + 8000, 0)
    assert fin.latches(factory) == {}


def test_finance_free_overrun_latches_free_and_keeps_safe_paid(app_engine, finance_latches):
    fin = _fin()
    now = _when(11)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    fin.attempt(service, value=fin.model_response(10**6, 3200))
    [row] = [r for r in fin.reservations(factory) if r["day"] == now.date()]
    assert row["overrun"] == row["charged"] - row["reserved"] > 0 and row["bound_exceeded"]
    assert fin.bucket(factory, "day", now.date(), "global") == (0, row["charged"], row["overrun"])
    assert fin.latches(factory) == {"free": "overrun"}
    engine = _engine(APP, application="finance-restart", pool_size=1, max_overflow=0)
    try:  # A restarted process still honours the latch.
        restarted = make_finance_service(_factory(engine), fin.finance_config(), now)
        assert fin.attempt(restarted, traffic="anonymous")["entered"] == 0
        assert fin.attempt(restarted, traffic="free")["entered"] == 0
        assert fin.attempt(restarted, traffic="paid", value=fin.model_response(1, 1))["outcome"] == "ok"
    finally:
        engine.dispose()


def test_finance_overrun_exhausting_global_headroom_stops_everything(app_engine, finance_latches):
    fin = _fin()
    now = _when(12)
    finance = fin.finance_config(day=(100_000, 40_000, 40_000))
    factory = _ledger(app_engine)
    service = make_finance_service(factory, finance, now)
    fin.attempt(service, value=fin.model_response(2 * 10**5, 3200))
    assert fin.latches(factory) == {"free": "overrun", "global": "headroom_exhausted"}
    for traffic in ("anonymous", "free", "paid"):
        assert fin.attempt(service, traffic=traffic)["entered"] == 0


def test_finance_paid_overrun_is_paid_only(app_engine, finance_latches):
    fin = _fin()
    now = _when(4, year=2032)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    fin.attempt(service, traffic="paid", value=fin.model_response(10**6, 3200))
    assert fin.bucket(factory, "day", now.date(), "free") == (0, 0, 0)
    assert fin.bucket(factory, "day", now.date(), "paid")[2] > 0
    assert fin.latches(factory) == {"paid": "overrun"}
    assert fin.attempt(service, traffic="paid")["entered"] == 0
    assert fin.attempt(service, value=fin.model_response(1, 1))["outcome"] == "ok"


def test_finance_utc_day_and_month_rollover_keep_reservations_in_their_period(app_engine, finance_latches):
    fin, R = _fin(), _r()
    clock = {"now": _when(1, day=31, hour=23, minute=59, second=59, year=2032)}
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), lambda: clock["now"])

    def on_event(name):
        if name == "dispatched":  # Settled after the UTC day and month have both rolled over.
            clock["now"] = _when(2, day=1, hour=0, minute=0, second=1, year=2032)
    fin.attempt(service, value=fin.model_response(usage=False), on_event=on_event)
    fin.attempt(service, value=fin.model_response(usage=False))
    assert fin.bucket(factory, "day", date(2032, 1, 31), "free") == (0, R, 0)
    assert fin.bucket(factory, "month", date(2032, 1, 1), "free") == (0, R, 0)
    assert fin.bucket(factory, "day", date(2032, 2, 1), "free") == (0, R, 0)
    assert fin.bucket(factory, "month", date(2032, 2, 1), "free") == (0, R, 0)


def test_finance_and_attempt_ceilings_are_both_required(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now = _when(3, year=2032)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(day=fin.scopes_for(2 * R, 4 * R)), now, total=3)
    outcomes = [fin.attempt(service, value=fin.model_response(usage=False))["outcome"] for _ in range(3)]
    assert outcomes == ["ok", "ok", "busy"] and counts(app_engine) == (2, 2)  # money refusal: no attempt used
    outcomes = [fin.attempt(service, traffic="paid", value=fin.model_response(usage=False))["outcome"]
                for _ in range(2)]
    assert outcomes == ["ok", "busy"] and counts(app_engine) == (3, 2)  # attempt refusal despite money room
    assert fin.bucket(factory, "day", now.date(), "paid") == (0, R, 0)


# --- provider budgets, the request ceiling and operator reconciliation (0016) -------------


def test_finance_concurrent_reservations_never_exceed_the_provider_ceiling(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(5, year=2032), fin.scopes_for(20 * R, 20 * R)
    provider_day = (3 * R + R // 2, day[0], day[0])  # Scope ceilings have room: only the provider's binds.
    specs = [_finance_spec(i, now, day, traffic=("anonymous", "free", "paid")[i % 3], provider_day=provider_day)
             for i in range(RACERS + 1)]
    results = _finance_race(specs)
    assert tally(results) == Counter(ok=3, busy=RACERS + 1 - 3)
    assert sum(r["entered"] for r in results) == sum(r["dispatched"] for r in results) == 3
    factory = _ledger(app_engine)
    assert fin.provider_bucket(factory, "day", now.date(), "openai") == (0, 3 * R, 0)
    assert fin.provider_bucket(factory, "month", date(2032, 5, 1), "openai") == (0, 3 * R, 0)
    assert fin.bucket(factory, "day", now.date(), "global") == (0, 3 * R, 0)
    assert counts(app_engine)[0] == 3  # Refused reservations consumed no attempt either.
    fin.check_invariants(factory, fin.finance_config(day=day, provider_day=provider_day).limits,
                         {now.date(), date(2032, 5, 1)})


def test_finance_provider_budgets_are_independent_under_concurrency(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(6, year=2032), fin.scopes_for(20 * R, 20 * R)
    provider_day = (2 * R + R // 2, 3 * 5_000 + 2_500, 0)  # Brave costs 5,000 µUSD a request; Tavily is closed.
    specs = [_finance_spec(i, now, day, provider=PROVIDERS[i % 3], provider_day=provider_day) for i in range(12)]
    results = _finance_race(specs)
    by_provider = Counter((s["provider"], r["outcome"]) for s, r in zip(specs, results))
    assert by_provider == Counter({("openai", "ok"): 2, ("openai", "busy"): 2, ("brave", "ok"): 3,
                                   ("brave", "busy"): 1, ("tavily", "busy"): 4})
    factory = _ledger(app_engine)
    assert fin.provider_bucket(factory, "day", now.date(), "openai") == (0, 2 * R, 0)
    assert fin.provider_bucket(factory, "day", now.date(), "brave") == (0, 15_000, 0)
    assert fin.provider_bucket(factory, "day", now.date(), "tavily") == (0, 0, 0)
    assert fin.bucket(factory, "day", now.date(), "global") == (0, 2 * R + 15_000, 0)
    assert (counts(app_engine)[0], counts(app_engine, "brave")[0], counts(app_engine, "tavily")[0]) == (2, 3, 0)
    fin.check_invariants(factory, fin.finance_config(day=day, provider_day=provider_day).limits,
                         {now.date(), date(2032, 6, 1)})


def test_finance_request_ceiling_holds_on_postgres(app_engine, finance_latches):
    fin, R = _fin(), _r()
    now, day = _when(9, year=2032), fin.scopes_for(20 * R, 20 * R)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(day=day, max_request=(2 * R + R // 2, day[2])), now)
    missing = fin.model_response(usage=False)
    results = fin.request(service, [dict(behavior="reject_before_dispatch"), dict(value=missing),
                                    dict(value=missing), dict(value=missing)])
    assert [(r["outcome"], r["authorized"]) for r in results] == [
        ("local_reject", 0), ("ok", R), ("ok", 2 * R), ("request_ceiling", 2 * R)]
    assert results[3]["entered"] == 0 and counts(app_engine) == (2, 2)
    assert sorted(r["state"] for r in fin.reservations(factory) if r["day"] == now.date()) == \
        ["released", "settled", "settled"]
    assert fin.bucket(factory, "day", now.date(), "free") == (0, 2 * R, 0)


def test_finance_operator_resolves_a_stranded_reservation_with_application_privileges(app_engine, finance_latches):
    from kalillac_db.repositories import finance_admin
    fin, R = _fin(), _r()
    now = _when(7, year=2032)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    service.release = lambda lease: None  # A process death after dispatch: no cleanup ran.
    service.settle = lambda lease, value, returned: None
    fin.attempt(service, value=fin.model_response(1, 1))
    [stranded] = [r for r in fin.reservations(factory) if r["day"] == now.date()]
    assert stranded["state"] == "reserved"
    later = now + timedelta(hours=2)
    with factory() as session, session.begin():
        assert finance_admin.resolve_stale(session, stranded["id"], now + timedelta(minutes=30), 3600) is None
    with factory() as session, session.begin():
        assert stranded["id"] in finance_admin.stale_ids(session, later, 3600, batch=1000)
    with factory() as session, session.begin():
        assert finance_admin.resolve_stale(session, stranded["id"], later, 3600) == R
    with factory() as session, session.begin():
        assert finance_admin.resolve_stale(session, stranded["id"], later, 3600) is None  # Exactly once.
    [row] = [r for r in fin.reservations(factory) if r["id"] == stranded["id"]]
    assert (row["state"], row["charged"], row["basis"], row["overrun"]) == ("settled", R, "unknown", 0)
    assert fin.bucket(factory, "day", now.date(), "free") == (0, R, 0)
    assert fin.provider_bucket(factory, "day", now.date(), "openai") == (0, R, 0)
    assert [a for a in fin.operator_actions(factory) if a["reservation_id"] == stranded["id"]] == [
        dict(action="resolve_stale", scope="free", reason=None, reservation_id=stranded["id"], amount=R)]
    with factory() as session, session.begin():
        finance_admin.read_snapshot(session)
        mine = {now.date().isoformat(), "2032-07-01"}
        assert [v for v in finance_admin.verify(session) if v[2] in mine] == []


def test_finance_report_reads_one_snapshot_while_spending_commits(app_engine, finance_latches, monkeypatch):
    """Codex audit D3. A reservation that completes between the report's reads made a consistent
    ledger look inconsistent under READ COMMITTED. The schedule below commits one complete request
    (reserve, dispatch, settle) after the reservations are summed and before the buckets are read."""
    import importlib.util
    import io
    import json
    from sqlalchemy import text as sql
    from kalillac_db.repositories import finance_admin
    fin = _fin()
    now = _when(11, year=2032)
    mine = {now.date().isoformat(), "2032-11-01"}
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    assert fin.attempt(service, value=fin.model_response(usage=False))["outcome"] == "ok"
    real_expected, fired = finance_admin._expected, []

    def expected_then_spend(session):
        summed = real_expected(session)
        fired.append(fin.attempt(service, value=fin.model_response(usage=False))["outcome"])  # Commits elsewhere.
        return summed
    monkeypatch.setattr(finance_admin, "_expected", expected_then_spend)

    # The original failure, reproduced: the same reads under READ COMMITTED disagree.
    with factory() as session, session.begin():
        expected, actual = finance_admin._expected(session), finance_admin._actual(session)
    false = [key for key in set(expected) | set(actual)
             if key[2].isoformat() in mine and expected.get(key) != actual.get(key)]
    assert fired == ["ok"] and false, "the schedule must reproduce the inconsistent read"
    # ...and verify refuses to compare outside a snapshot.
    with factory() as session, session.begin():
        with pytest.raises(finance_admin.SnapshotRequired):
            finance_admin.verify(session)

    # The operator report: one REPEATABLE READ, READ ONLY snapshot, no false violation.
    spec = importlib.util.spec_from_file_location("finance_ledger_admin_d3", CANDIDATE_DIR / "tools" / "finance_ledger_admin.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    out = io.StringIO()
    assert tool.run(["report", "--json"], factory=factory, out=out) in (tool.EXIT_OK, tool.EXIT_INCONSISTENT)
    assert fired == ["ok", "ok"]                       # Spending did commit during the report.
    printed = out.getvalue()
    report = json.loads(printed[:printed.rindex("finance_ledger_")])
    assert [v for v in report["violations"] if v[2] in mine] == []
    # The snapshot is read-only: the report's transaction cannot write.
    with factory() as session, session.begin():
        finance_admin.read_snapshot(session)
        with pytest.raises(Exception, match="read-only transaction"):
            session.execute(sql("UPDATE kalillac.finance_ledger_buckets SET reserved_microusd = reserved_microusd"))
    # Once quiet, the ledger is exactly consistent.
    monkeypatch.setattr(finance_admin, "_expected", real_expected)
    with factory() as session, session.begin():
        finance_admin.read_snapshot(session)
        assert [v for v in finance_admin.verify(session) if v[2] in mine] == []


def test_finance_only_the_owner_role_can_clear_a_latch(app_engine, finance_latches, monkeypatch):
    from sqlalchemy import pool
    from kalillac_db import migration_roles
    from kalillac_db.repositories import finance_admin
    fin = _fin()
    now = _when(8, year=2032)
    factory = _ledger(app_engine)
    service = make_finance_service(factory, fin.finance_config(), now)
    fin.attempt(service, value=fin.model_response(10**6, 3200))  # FREE overrun.
    assert fin.latches(factory) == {"free": "overrun"}
    [overrun] = [r for r in fin.reservations(factory) if r["day"] == now.date()]
    spec = importlib.util.spec_from_file_location("finance_ledger_admin",
                                                  CANDIDATE_DIR / "tools" / "finance_ledger_admin.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.setenv(migration_roles.OWNER_ROLE_ENV, OWNER)
    monkeypatch.delenv("KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED", raising=False)
    argv = ["clear-latch", "--scope", "free", "--expect-reason", "overrun", "--apply"]

    # The application login is not a member of the owner role and cannot lock or delete a latch.
    out = io.StringIO()
    assert tool.run(argv, factory=factory, out=out) == tool.EXIT_PRIVILEGE
    assert out.getvalue().strip() == "insufficient_privilege"
    with pytest.raises(Exception) as denied:
        with factory() as session, session.begin():
            finance_admin.clear_latch(session, "free", "overrun", now)
    assert getattr(getattr(denied.value, "orig", None), "sqlstate", None) == INSUFFICIENT_PRIVILEGE
    assert fin.latches(factory) == {"free": "overrun"}
    assert fin.attempt(service)["entered"] == 0

    migrator = _engine(MIGRATE, application="finance-operator", poolclass=pool.NullPool)
    try:
        operator = _factory(migrator)
        out = io.StringIO()  # The wrong reason clears nothing.
        wrong = ["clear-latch", "--scope", "free", "--expect-reason", "bound_exceeded", "--apply"]
        assert tool.run(wrong, factory=operator, out=out) == tool.EXIT_NO_LATCH
        assert fin.latches(factory) == {"free": "overrun"}
        out = io.StringIO()
        assert tool.run(argv, factory=operator, out=out) == tool.EXIT_OK
        assert out.getvalue().strip() == "latch_cleared free overrun"
        assert tool.run(argv, factory=operator, out=io.StringIO()) == tool.EXIT_NO_LATCH
        with migrator.connect() as conn:  # The owner role was assumed for that transaction only.
            assert tuple(conn.exec_driver_sql("SELECT session_user::text, current_user::text").one()) == \
                (MIGRATE, MIGRATE)
    finally:
        migrator.dispose()
    assert fin.latches(factory) == {}
    cleared = [a for a in fin.operator_actions(factory) if a["action"] == "clear_latch"]
    assert cleared[-1] == dict(action="clear_latch", scope="free", reason="overrun",
                               reservation_id=overrun["id"], amount=0)
    assert fin.attempt(service, value=fin.model_response(usage=False))["outcome"] == "ok"

    # The read-only report runs with the application's own privileges.
    out = io.StringIO()
    assert tool.run(["report", "--json"], factory=factory, out=out) in (tool.EXIT_OK, tool.EXIT_INCONSISTENT)
    text = out.getvalue()
    report = __import__("json").loads(text[:text.rindex("finance_ledger_")])
    assert report["configuration"] == "off" and report["latches"] == {}
    mine = {now.date().isoformat(), "2032-08-01"}
    assert [v for v in report["violations"] if v[2] in mine] == []


def _migrate(revision, downgrade=False):
    """Alembic to `revision` as the migration login assuming the owner, exactly as the fixture migrates."""
    from sqlalchemy import pool
    from alembic import command
    from kalillac_db import migration_roles
    settings = {migration_roles.OWNER_ROLE_ENV: OWNER, migration_roles.APP_ROLE_ENV: APP,
                "KALILLAC_MIGRATION_REGISTRATION_ROLE": REGISTRATION,
                migration_roles.V1_SECURITY_SERVICE_ROLE_ENV: SERVICE,
                migration_roles.V1_SECURITY_EXECUTOR_ROLE_ENV: EXECUTOR,
                migration_roles.V1_SECURITY_OPERATOR_ROLE_ENV: OPERATOR}
    saved = {name: os.environ.get(name) for name in settings}
    os.environ.update(settings)
    migrator = _engine(MIGRATE, poolclass=pool.NullPool)
    try:
        with migrator.begin() as conn:
            (command.downgrade if downgrade else command.upgrade)(_alembic_config(connection=conn), revision)
    finally:
        migrator.dispose()
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _render_offline(revisions):
    """The SQL `alembic upgrade <revisions> --sql` renders, without any database connection."""
    import io
    from alembic import command
    from kalillac_db import migration_roles
    settings = {migration_roles.OWNER_ROLE_ENV: OWNER, migration_roles.APP_ROLE_ENV: APP,
                "KALILLAC_MIGRATION_REGISTRATION_ROLE": REGISTRATION,
                migration_roles.V1_SECURITY_SERVICE_ROLE_ENV: SERVICE,
                migration_roles.V1_SECURITY_EXECUTOR_ROLE_ENV: EXECUTOR,
                migration_roles.V1_SECURITY_OPERATOR_ROLE_ENV: OPERATOR}
    saved = {name: os.environ.get(name) for name in settings}
    os.environ.update(settings)
    buffer = io.StringIO()
    try:
        config = _alembic_config()
        config.output_buffer = buffer
        config.set_main_option("sqlalchemy.url", "postgresql+psycopg://offline@127.0.0.1/offline")
        command.upgrade(config, revisions, sql=True)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    return buffer.getvalue()


def _revision(admin):
    with _connect(admin) as conn:
        return conn.execute("SELECT version_num FROM kalillac.alembic_version").fetchall()


def test_finance_provider_budget_migration_refuses_a_ledger_with_reservations(app_engine, database, finance_latches):
    """Keep this the LAST test of the file: it moves the schema below head and back.

    Provider buckets start at zero, which is only exact for an empty ledger,
    so 0016 must refuse to run once any reservation exists."""
    fin = _fin()
    service = make_finance_service(_ledger(app_engine), fin.finance_config(), _when(10, year=2032))
    assert fin.attempt(service, value=fin.model_response(usage=False))["outcome"] == "ok"
    app_engine.dispose()  # No pooled application connection is left inside the schema.
    _migrate("0015_finance_ledger", downgrade=True)
    try:
        assert _revision(database) == [("0015_finance_ledger",)]
        with _connect(database) as conn:
            assert conn.execute("SELECT to_regclass('kalillac.finance_provider_buckets') IS NULL, "
                                "to_regclass('kalillac.finance_operator_actions') IS NULL").fetchone() == (True, True)
            assert conn.execute("SELECT count(*) FROM kalillac.finance_reservations").fetchone()[0] > 0
        from sqlalchemy.exc import DBAPIError
        with pytest.raises(DBAPIError, match="finance_reservations is not empty"):
            _migrate(HEAD)
        assert _revision(database) == [("0015_finance_ledger",)]  # Refused and rolled back.
        with _connect(database) as conn:
            assert conn.execute("SELECT to_regclass('kalillac.finance_provider_buckets') IS NULL").fetchone() == (True,)
        # Codex audit D1: the same refusal must travel in offline-rendered SQL, which cannot read the
        # ledger when it is rendered. Render 0015 -> 0016 with alembic --sql and apply it as the owner.
        script = _render_offline("0015_finance_ledger:0016_finance_provider_budgets")
        assert "LOCK TABLE kalillac.finance_reservations IN SHARE MODE" in script
        assert script.index("finance_provider_budgets_guard") < script.index("CREATE TABLE kalillac.finance_provider_buckets")
        with _connect(MIGRATE, autocommit=False) as conn:
            conn.execute("SET ROLE " + OWNER)
            with pytest.raises(Exception, match="finance_reservations is not empty"):
                conn.execute(script)
            conn.rollback()
        assert _revision(database) == [("0015_finance_ledger",)]
        with _connect(database) as conn:
            assert conn.execute("SELECT to_regclass('kalillac.finance_provider_buckets') IS NULL, "
                                "to_regclass('kalillac.finance_operator_actions') IS NULL").fetchone() == (True, True)
            # The precondition production has: Financial Safeguards were never enabled, so the ledger is empty.
            conn.execute("TRUNCATE kalillac.finance_reservations, kalillac.finance_ledger_buckets, "
                         "kalillac.finance_unsafe_latches")
    finally:
        _migrate(HEAD)
    assert _revision(database) == [(HEAD,)]
    with _connect(database) as conn:
        for table, privileges in (("finance_provider_buckets", ("SELECT", "INSERT", "UPDATE")),
                                  ("finance_operator_actions", ("SELECT", "INSERT"))):
            for privilege in privileges:
                assert conn.execute("SELECT has_table_privilege(%s::name, %s::text, %s::text)",
                                    [APP, "kalillac." + table, privilege]).fetchone() == (True,), (table, privilege)

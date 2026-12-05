"""The monitoring login on real disposable PostgreSQL 16 at the head revision (the shared world of
test_v1_transition_postgres; without a disposable server these tests skip, and CI's REQUIRE_POSTGRES switch turns
that into a failure).

The login is provisioned from deploy/ops/monitor-role.sql.template exactly as written (placeholders substituted).
Then: kalillac_ops.monitor_role.verify passes; the schema, finance, admin-activity and connectivity checks work
under it and read nothing else; each excess privilege (a write, a read of customer content, an audit column
beyond the four, a forbidden membership, CREATE on the schema) is refused, one at a time; the runtime role is
denied the schema check by design; and a check blocked by a lock returns within its bound.

Named *_pg.py, not *_postgres.py, so the commercial verification's PostgreSQL partition (ci/commercial) is
unchanged by this branch; .github/workflows/ops-monitoring-verification.yml runs it."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
import threading
import time
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from kalillac_ops import checks, model, monitor_role
from test_v1_revocation_postgres import admin_sql
from test_v1_transition_postgres import world  # noqa: F401

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy" / "ops" / "monitor-role.sql.template"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
# The launch release's migration head (test_account_migration pins the same lineage).
RELEASE_HEAD = "0034_commercial_checkout_fence"
NOW = datetime.now(timezone.utc)


def _head(w) -> str:
    """The head the schema check must find: the release lineage's single head, which is the revision the world was
    migrated to. A second head, or any other head, fails here instead of being accepted as `schema_at_head`."""
    from alembic.script import ScriptDirectory
    heads = ScriptDirectory(str(MIGRATIONS)).get_heads()
    assert heads == [RELEASE_HEAD], heads
    return RELEASE_HEAD


def template_statements(login: str, database: str) -> list[str]:
    body = "\n".join(line for line in TEMPLATE.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("--"))
    body = body.replace("<MONITOR_LOGIN>", login).replace("<DATABASE>", database)
    assert "<" not in body
    return [statement.strip() for statement in body.split(";") if statement.strip()]


@contextmanager
def monitor(w):
    database = w.runtime_engine.url.database
    login = "kalillac_test_monitor_" + uuid.uuid4().hex[:12]
    password = secrets.token_urlsafe(24)
    admin_sql(w, *template_statements(login, database))
    admin_sql(w, f"ALTER ROLE {login} PASSWORD '{password}'")
    engine = create_engine(w.runtime_engine.url.set(username=login, password=password), hide_parameters=True,
                           pool_size=2, max_overflow=0)
    try:
        yield login, engine, sessionmaker(bind=engine)
    finally:
        engine.dispose()
        admin_sql(w, f"REASSIGN OWNED BY {login} TO {w.names['owner']}", f"DROP OWNED BY {login}",
                  f"DROP ROLE {login}")


def problems(w, factory):
    with factory() as session, session.begin():
        checks._bounded(session)
        return monitor_role.verify(session, (w.names["owner"], w.names["app"], w.names["migrate"]))


@pytest.fixture()
def provisioned(world):
    with monitor(world) as found:
        yield (world, *found)


def test_the_template_login_verifies_clean_and_every_check_works(provisioned):
    w, login, engine, factory = provisioned
    assert problems(w, factory) == []
    head = checks.schema(lambda: factory, _head(w))()
    assert head.code == "schema_at_head", head
    assert checks.database(lambda: factory)().status == model.OK
    finance = checks.finance(lambda: factory)()
    assert finance.status in (model.OK, model.DEGRADED) and finance.code != "not_permitted", finance
    with factory() as session, session.begin():
        assert isinstance(monitor_role.admin_activity(session, NOW - timedelta(days=1)), dict)


def test_the_login_is_read_only(provisioned):
    w, login, engine, factory = provisioned
    with factory() as session, session.begin():
        assert session.scalar(text("SHOW default_transaction_read_only")) == "on"
    with pytest.raises(Exception):
        with factory() as session, session.begin():
            session.execute(text("DELETE FROM kalillac.finance_spending_holds"))


@pytest.mark.parametrize("grant,problem", [
    ("GRANT INSERT ON kalillac.finance_reservations TO {login}", "write_privilege"),
    ("GRANT UPDATE ON kalillac.alembic_version TO {login}", "write_privilege"),
    ("GRANT SELECT ON kalillac.conversations TO {login}", "read_beyond_allowlist"),
    ("GRANT SELECT ON kalillac.messages TO {login}", "read_beyond_allowlist"),
    ("GRANT SELECT ON kalillac.users TO {login}", "read_beyond_allowlist"),
    ("GRANT SELECT (actor, target_id) ON kalillac.admin_audit_events TO {login}", "audit_column_beyond_allowlist"),
    ("GRANT CREATE ON SCHEMA kalillac TO {login}", "schema_create"),
    ("GRANT {app} TO {login}", "member_of_forbidden_role"),
    ("ALTER ROLE {login} CREATEROLE", "role_attribute_createrole"),
    ("GRANT SELECT ON kalillac.finance_reservations TO {login}", "account_identifier_readable"),
    ("GRANT SELECT (account_id) ON kalillac.finance_account_buckets TO {login}", "account_identifier_readable"),
    ("REVOKE SELECT (scope) ON kalillac.finance_account_buckets FROM {login}", "allowlisted_column_missing"),
])
def test_each_excess_privilege_is_refused(provisioned, grant, problem):
    w, login, engine, factory = provisioned
    admin_sql(w, grant.format(login=login, app=w.names["app"]))
    engine.dispose()
    assert problem in problems(w, factory)


def test_the_monitoring_login_never_reads_which_account_spent_what(provisioned):
    # Finding F-3: the account-keyed finance tables are readable column by column, never account_id.
    w, login, engine, factory = provisioned
    for table in ("finance_reservations", "finance_account_buckets"):
        with pytest.raises(Exception) as denied:
            with factory() as session, session.begin():
                session.execute(text(f"SELECT account_id FROM kalillac.{table} LIMIT 1"))
        assert checks._sqlstate(denied.value) == "42501", table
        with pytest.raises(Exception) as denied:
            with factory() as session, session.begin():
                session.execute(text(f"SELECT * FROM kalillac.{table} LIMIT 1"))
        assert checks._sqlstate(denied.value) == "42501", table


def test_the_monitoring_login_cannot_read_customer_content(provisioned):
    w, login, engine, factory = provisioned
    for table in ("users", "conversations", "messages", "spaces", "support_requests"):
        with pytest.raises(Exception) as denied:
            with factory() as session, session.begin():
                session.execute(text(f"SELECT 1 FROM kalillac.{table} LIMIT 1"))
        assert checks._sqlstate(denied.value) == "42501", table
    with pytest.raises(Exception):
        with factory() as session, session.begin():
            session.execute(text("SELECT actor, target_id FROM kalillac.admin_audit_events LIMIT 1"))


def test_the_runtime_role_is_denied_the_schema_check_by_design(world):
    factory = sessionmaker(bind=world.runtime_engine)
    assert checks.schema(lambda: factory, _head(world))().code == "not_permitted"


def test_a_blocked_schema_check_returns_within_its_bound(provisioned):
    w, login, engine, factory = provisioned
    head = _head(w)
    holding, release = threading.Event(), threading.Event()

    def hold():
        with w.admin_engine.begin() as c:
            c.exec_driver_sql("LOCK TABLE kalillac.alembic_version IN ACCESS EXCLUSIVE MODE")
            holding.set()
            release.wait(20)
    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert holding.wait(10)
    try:
        started = time.monotonic()
        found = checks.schema(lambda: factory, head)()
        assert time.monotonic() - started < 5
        assert found.status == model.UNKNOWN and found.code == "schema_unreadable"
    finally:
        release.set()
        thread.join(20)

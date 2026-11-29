"""The Space-file suites' world on two databases: the usual file-backed SQLite, and, when
KALILLAC_REGISTRATION_TEST_POSTGRES_URL names a disposable PostgreSQL (CI's, or a local throwaway cluster), a fresh
database created on it for one test and dropped afterwards. Nothing else on that server is touched.

kill_session(world, session) ends a session's database connection the way a lost connection would: on PostgreSQL the
server terminates its backend (pg_terminate_backend, from a separate administrative connection), releasing every lock
the transaction held; on SQLite the connection is closed under it (invalidate), which releases SQLite's write lock.
"""
from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

import app_fastapi_candidate as app
from account_test_db import make_session_factory
from kalillac_accounts.tokens import hash_session_token
from kalillac_db.models import AccountSession, Base, User
from kalillac_db.repositories.entitlements import create_default_entitlement
from kalillac_accounts.usage_limits import UsageLimits
from spaces_test_support import ACCOUNTS, NOW, SETTINGS, World, make_world, token_for
from test_spaces_chat import provider  # noqa: F401  (fixture: the request limits and a provider-free chat)

POSTGRES_URL_ENV = "KALILLAC_REGISTRATION_TEST_POSTGRES_URL"


def _postgres_url():
    url = os.environ.get(POSTGRES_URL_ENV, "").strip()
    if not url:
        if os.environ.get("KALILLAC_REGISTRATION_REQUIRE_POSTGRES", "").strip().lower() == "true":
            pytest.fail(f"{POSTGRES_URL_ENV} is required here")
        pytest.skip(f"{POSTGRES_URL_ENV} is not set (no disposable PostgreSQL)")
    return url


def make_postgres_world(admin_url):
    name = "kalillac_fence_" + uuid.uuid4().hex[:16]
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(admin_url).set(database=name), pool_size=10, max_overflow=20)
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS kalillac"))
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    users = {}
    with factory() as session, session.begin():
        for key, spec in ACCOUNTS.items():
            user = User(id=uuid.uuid4(), email=f"spaces-{key}@example.test", password_hash="synthetic-hash",
                        email_verified_at=NOW - timedelta(days=1) if spec["verified"] else None)
            session.add(user)
            session.flush()
            create_default_entitlement(session, user.id)
            session.add(AccountSession(user_id=user.id, token_hash=hash_session_token(token_for(key)),
                                       expires_at=NOW + timedelta(days=14)))
            users[key] = user.id
    world = World(engine=engine, factory=factory, users=users)
    world.backend, world.admin, world.database = "postgres", admin, name
    world.governed_engine = None
    if os.environ.get("KALILLAC_TEST_GOVERNED_SPACES") == "1":
        # Phase 4C.3B S2 (opt-in, tests only): the Space router's transactions run on a dedicated governed engine
        # for this database; every other use of world.factory still gets the ordinary sessionmaker.
        from kalillac_db import governed
        u = make_url(admin_url)
        world.governed_engine = governed.GovernedEngine(
            {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": str(u.port or 5432), "dbname": name,
             "user": u.username, "password": u.password or "", "target_session_attrs": "any",
             "load_balance_hosts": "disable", "gssencmode": "disable", "sslmode": "disable",
             "application_name": "kalillac-spaces-governed-test"}, **governed.GOVERNED_POOL)
        world.factory = governed.GovernedSessionFactory(factory, world.governed_engine)
    return world


def drop_postgres_world(world):
    if getattr(world, "governed_engine", None) is not None:
        if os.environ.get("KALILLAC_GOVERNED_EVIDENCE_DIR"):
            import json
            with open(os.path.join(os.environ["KALILLAC_GOVERNED_EVIDENCE_DIR"], "governed-world-attempts.jsonl"),
                      "a") as f:
                f.write(json.dumps({"test": os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0],
                                    "attempts": world.governed_engine.attempts}) + "\n")
        world.governed_engine.sa.dispose()
    world.engine.dispose()
    with world.admin.connect() as connection:
        connection.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                "WHERE datname = :name AND pid <> pg_backend_pid()"), {"name": world.database})
        connection.execute(text(f'DROP DATABASE IF EXISTS "{world.database}"'))
    world.admin.dispose()


def _backends():
    """SQLite always; PostgreSQL when a disposable one is named, or required (then its absence fails). So a run
    without PostgreSQL (the file-generation workflow) collects the SQLite cases only, and skips nothing."""
    named = bool(os.environ.get(POSTGRES_URL_ENV, "").strip())
    required = os.environ.get("KALILLAC_REGISTRATION_REQUIRE_POSTGRES", "").strip().lower() == "true"
    return ["sqlite", "postgres"] if named or required else ["sqlite"]


@pytest.fixture(params=_backends())
def world(request, tmp_path, monkeypatch, provider):
    from kalillac_accounts.quota import UsageQuota
    if request.param == "postgres":
        w = make_postgres_world(_postgres_url())
    else:
        w = make_world(tmp_path)
        w.backend = "sqlite"
    monkeypatch.setattr(app, "_usage_quota", UsageQuota(
        UsageLimits(20, 40), session_factory=lambda: w.factory, settings=SETTINGS, clock=w.clock))
    try:
        yield w
    finally:
        if w.backend == "postgres":
            drop_postgres_world(w)
        else:
            w.engine.dispose()


def kill_session(world, session):
    """End this session's database connection now, as a lost connection would."""
    if world.backend == "postgres":
        pid = session.execute(text("SELECT pg_backend_pid()")).scalar_one()
        with world.admin.connect() as connection:
            assert connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one()
    else:
        session.connection().invalidate()

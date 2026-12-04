"""The owner administration start-up privilege check (kalillac_admin.config.verify_admin_grants) beside
unrelated database objects, on real disposable PostgreSQL 16 at the head revision (the shared world of
test_v1_transition_postgres; without a disposable server these tests skip, and CI's REQUIRE_POSTGRES switch
turns that into a failure).

An isolated admin login with its dedicated NOLOGIN role must start next to what extensions leave in
`public` (PUBLIC-executable SECURITY INVOKER functions, PUBLIC-readable views). It must still be refused
for any grant naming it outside kalillac, PUBLIC write rights, PUBLIC SECURITY DEFINER routines, PUBLIC
reads that reach kalillac, any kalillac right beyond the reviewed set however granted (conversation
content included), and any further membership. Each test has its own world; the roles it creates are
dropped before the world is."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

from contextlib import contextmanager
import secrets
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, text

from kalillac_admin.auth import AdminConfigError
from kalillac_admin.config import verify_admin_grants
from kalillac_db.admin_privileges import HOLD_FUNCTION
from test_owner_admin_postgres import denied
from test_v1_revocation_postgres import admin_sql
from test_v1_transition_postgres import world  # noqa: F401

from test_owner_admin import _migration_0032  # noqa: E402

TABLE = "unexpected table privileges"
COLUMN = "unexpected column privileges"
OTHER = "unexpected database, schema, routine, or sequence privileges"
MEMBERSHIP = "only its dedicated"
PRIVATE = ("conversations", "messages", "spaces")


def owner_sql(w, *statements):
    """Statements as the kalillac owner role, the way the migrations and the operator run them."""
    with w.migration.begin() as c:
        c.exec_driver_sql(f"SET LOCAL ROLE {w.names['owner']}")
        for statement in statements:
            c.exec_driver_sql(statement)


@contextmanager
def provisioned(w):
    """The admin login, its dedicated NOLOGIN role with the reviewed 0032 grants (as in
    test_owner_admin_postgres), and an unrelated NOLOGIN role to own foreign objects. Verified once
    before the test body: the untouched head world must pass."""
    database = w.runtime_engine.url.database
    tag = uuid.uuid4().hex[:12]
    name, password = "kalillac_test_admin_" + tag, secrets.token_urlsafe(24)
    role = "kalillac_test_adminrole_" + tag
    other = "kalillac_test_definer_" + tag
    admin_sql(w, f"CREATE ROLE {name} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{password}'",
              f"GRANT CONNECT ON DATABASE {database} TO {name}",
              f"CREATE ROLE {role} NOLOGIN NOINHERIT",
              f"CREATE ROLE {other} NOLOGIN NOINHERIT")
    engine = create_engine(w.runtime_engine.url.set(username=name, password=password), hide_parameters=True)
    try:
        owner_sql(w, *_migration_0032().admin_grant_statements(role))
        admin_sql(w, f"GRANT {role} TO {name}")
        p = SimpleNamespace(engine=engine, env={"KALILLAC_ADMIN_ROLE": role}, login=name, role=role, other=other)
        passes(p)
        yield p
    finally:
        engine.dispose()
        admin_sql(w, f"REVOKE CONNECT ON DATABASE {database} FROM {name}")
        with w.admin_engine.connect() as c:
            c.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = :n"), {"n": name})
        admin_sql(w, f"DROP OWNED BY {name}, {role}, {other}",
                  f"DROP ROLE {name}", f"DROP ROLE {role}", f"DROP ROLE {other}")


def passes(p):
    verify_admin_grants(p.engine, p.env)


def refused(p, match):
    with pytest.raises(AdminConfigError, match=match):
        verify_admin_grants(p.engine, p.env)


def test_an_isolated_admin_passes_beside_public_objects_every_role_already_has(world):
    w = world
    with provisioned(w) as p:
        admin_sql(w, "CREATE TABLE public.probe_catalog (id integer PRIMARY KEY, label text)",
                  "INSERT INTO public.probe_catalog VALUES (1, 'one')",
                  "CREATE VIEW public.probe_listing AS SELECT id, label FROM public.probe_catalog",
                  "GRANT SELECT ON public.probe_listing TO PUBLIC",
                  "CREATE FUNCTION public.probe_next(integer) RETURNS integer LANGUAGE sql IMMUTABLE"
                  " SECURITY INVOKER AS 'SELECT $1 + 1'")
        with w.admin_engine.connect() as c:
            # The function keeps its default (NULL) ACL, under which PostgreSQL lets PUBLIC execute it.
            assert c.scalar(text("SELECT proacl IS NULL FROM pg_proc"
                                 " WHERE oid = 'public.probe_next(integer)'::regprocedure"))
            assert c.scalar(text("SELECT has_function_privilege(:r, 'public.probe_next(integer)', 'EXECUTE')"),
                            {"r": p.role})
        passes(p)
        # The same PUBLIC right written out as an explicit ACL.
        admin_sql(w, "REVOKE EXECUTE ON FUNCTION public.probe_next(integer) FROM PUBLIC",
                  "GRANT EXECUTE ON FUNCTION public.probe_next(integer) TO PUBLIC")
        passes(p)
        with p.engine.connect() as c:
            assert c.scalar(text("SELECT public.probe_next(1)")) == 2
            assert c.scalar(text("SELECT count(*) FROM public.probe_listing")) == 1
        # Tolerating them grants nothing more: the base table and conversation content stay denied.
        denied(p.engine, "SELECT * FROM public.probe_catalog")
        for private in PRIVATE:
            denied(p.engine, f"SELECT * FROM kalillac.{private}")


def test_an_isolated_admin_passes_beside_installed_extensions(world):
    w = world
    with w.admin_engine.connect() as c:
        available = [name for name in ("pgcrypto", "pg_stat_statements")
                     if c.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = :n)"),
                                 {"n": name})]
    if not available:
        pytest.skip("neither pgcrypto nor pg_stat_statements is installed on the disposable server")
    admin_sql(w, *[f"CREATE EXTENSION IF NOT EXISTS {name} SCHEMA public" for name in available])
    with provisioned(w) as p:                       # The baseline verification inside passes.
        with w.admin_engine.connect() as c:
            # The extensions really did give PUBLIC routines the admin role can execute.
            assert c.scalar(text("SELECT count(*) FROM pg_proc p JOIN pg_depend d"
                                 " ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'"
                                 " WHERE has_function_privilege(:r, p.oid, 'EXECUTE')"), {"r": p.role}) > 0
        passes(p)
        if "pgcrypto" in available:
            with p.engine.connect() as c:
                digest = c.scalar(text("SELECT encode(public.digest(CAST('probe' AS text), 'sha256'), 'hex')"))
                assert len(digest) == 64
        for private in PRIVATE:
            denied(p.engine, f"SELECT * FROM kalillac.{private}")


def test_named_grants_and_unsafe_public_rights_outside_kalillac_are_refused(world):
    w = world
    with provisioned(w) as p:
        # PUBLIC may execute a SECURITY DEFINER routine owned by another role: it runs with that role's rights.
        admin_sql(w, "CREATE FUNCTION public.probe_definer() RETURNS integer LANGUAGE sql SECURITY DEFINER"
                     " AS 'SELECT 1'",
                  f"ALTER FUNCTION public.probe_definer() OWNER TO {p.other}")
        refused(p, OTHER)
        admin_sql(w, "ALTER FUNCTION public.probe_definer() SECURITY INVOKER")
        passes(p)
        admin_sql(w, "ALTER FUNCTION public.probe_definer() SECURITY DEFINER",
                  "REVOKE EXECUTE ON FUNCTION public.probe_definer() FROM PUBLIC")
        passes(p)                                   # A definer the admin cannot execute is not its concern.
        admin_sql(w, "DROP FUNCTION public.probe_definer()")

        # EXECUTE granted by name on a harmless routine, to the role or to the login.
        admin_sql(w, "CREATE FUNCTION public.probe_named() RETURNS integer LANGUAGE sql AS 'SELECT 1'",
                  "REVOKE EXECUTE ON FUNCTION public.probe_named() FROM PUBLIC")
        passes(p)
        for grantee in (p.role, p.login):
            admin_sql(w, f"GRANT EXECUTE ON FUNCTION public.probe_named() TO {grantee}")
            refused(p, OTHER)
            admin_sql(w, f"REVOKE EXECUTE ON FUNCTION public.probe_named() FROM {grantee}")
            passes(p)

        admin_sql(w, "CREATE TABLE public.probe_ledger (id integer PRIMARY KEY, label text)")
        passes(p)
        ledger = "public.probe_ledger"
        for grant, revoke, match in (
            (f"GRANT SELECT ON {ledger} TO {p.role}", f"REVOKE SELECT ON {ledger} FROM {p.role}", TABLE),
            (f"GRANT SELECT ON {ledger} TO {p.login}", f"REVOKE SELECT ON {ledger} FROM {p.login}", TABLE),
            (f"GRANT SELECT (label) ON {ledger} TO {p.role}", f"REVOKE SELECT (label) ON {ledger} FROM {p.role}",
             COLUMN),
            (f"GRANT INSERT ON {ledger} TO PUBLIC", f"REVOKE INSERT ON {ledger} FROM PUBLIC", TABLE),
            (f"GRANT UPDATE, DELETE, TRUNCATE ON {ledger} TO PUBLIC",
             f"REVOKE UPDATE, DELETE, TRUNCATE ON {ledger} FROM PUBLIC", TABLE),
            (f"GRANT UPDATE (label) ON {ledger} TO PUBLIC", f"REVOKE UPDATE (label) ON {ledger} FROM PUBLIC", COLUMN),
            (f"ALTER TABLE {ledger} OWNER TO {p.role}", f"ALTER TABLE {ledger} OWNER TO CURRENT_USER", TABLE),
            (f"GRANT USAGE ON SCHEMA public TO {p.role}", f"REVOKE USAGE ON SCHEMA public FROM {p.role}", OTHER),
            ("GRANT CREATE ON SCHEMA public TO PUBLIC", "REVOKE CREATE ON SCHEMA public FROM PUBLIC", OTHER),
            (f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text) TO {p.role}",
             f"REVOKE EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text) FROM {p.role}", OTHER),
            (f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {p.role}",
             f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT ON TABLES FROM {p.role}", OTHER),
        ):
            admin_sql(w, grant)
            refused(p, match)
            admin_sql(w, revoke)
            passes(p)
        admin_sql(w, f"GRANT SELECT ON {ledger} TO PUBLIC")
        passes(p)                                   # A plain read every role has is tolerated.

        # PUBLIC reads that reach kalillac: a view runs with its owner's rights, directly or through
        # another view, and an inheritance parent returns its children's rows.
        admin_sql(w, "CREATE VIEW public.probe_mirror AS SELECT * FROM kalillac.messages")
        passes(p)                                   # Owner-only so far.
        admin_sql(w, "GRANT SELECT ON public.probe_mirror TO PUBLIC")
        refused(p, TABLE)
        admin_sql(w, "REVOKE SELECT ON public.probe_mirror FROM PUBLIC",
                  "CREATE VIEW public.probe_relay AS SELECT * FROM public.probe_mirror",
                  "GRANT SELECT ON public.probe_relay TO PUBLIC")
        refused(p, TABLE)
        admin_sql(w, "DROP VIEW public.probe_relay", "DROP VIEW public.probe_mirror")
        admin_sql(w, "CREATE TABLE public.probe_parent (id integer)",
                  "GRANT SELECT ON public.probe_parent TO PUBLIC")
        passes(p)
        admin_sql(w, "CREATE TABLE kalillac.probe_child (note text) INHERITS (public.probe_parent)")
        refused(p, TABLE)
        admin_sql(w, "DROP TABLE kalillac.probe_child")
        passes(p)


def test_kalillac_rights_stay_exact_however_granted(world):
    w = world
    with provisioned(w) as p:
        with w.admin_engine.connect() as c:
            column = c.scalar(text("SELECT attname FROM pg_attribute WHERE attrelid = 'kalillac.messages'::regclass"
                                   " AND attnum > 0 AND NOT attisdropped ORDER BY attnum LIMIT 1"))
        # Conversation content stays denied whichever route a grant takes, PUBLIC included.
        for grantee in ("PUBLIC", p.role, p.login):
            for table in ("messages", "conversations"):
                owner_sql(w, f"GRANT SELECT ON kalillac.{table} TO {grantee}")
                refused(p, TABLE)
                owner_sql(w, f"REVOKE SELECT ON kalillac.{table} FROM {grantee}")
            owner_sql(w, f"GRANT SELECT ({column}) ON kalillac.messages TO {grantee}")
            refused(p, COLUMN)
            owner_sql(w, f"REVOKE SELECT ({column}) ON kalillac.messages FROM {grantee}")
        passes(p)

        # A kalillac routine is refused even as SECURITY INVOKER and even only through PUBLIC.
        owner_sql(w, "CREATE FUNCTION kalillac.probe_routine() RETURNS integer LANGUAGE sql AS 'SELECT 1'")
        refused(p, OTHER)
        owner_sql(w, "REVOKE EXECUTE ON FUNCTION kalillac.probe_routine() FROM PUBLIC")
        passes(p)
        owner_sql(w, f"GRANT EXECUTE ON FUNCTION kalillac.probe_routine() TO {p.role}")
        refused(p, OTHER)
        owner_sql(w, "DROP FUNCTION kalillac.probe_routine()")

        owner_sql(w, "CREATE SEQUENCE kalillac.probe_sequence",
                  "GRANT USAGE ON SEQUENCE kalillac.probe_sequence TO PUBLIC")
        refused(p, OTHER)
        owner_sql(w, "DROP SEQUENCE kalillac.probe_sequence")
        passes(p)

        # The reviewed hold routine without a grant option only.
        owner_sql(w, f"GRANT EXECUTE ON FUNCTION {HOLD_FUNCTION} TO {p.role} WITH GRANT OPTION")
        refused(p, "spending-hold routine")
        owner_sql(w, f"REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION {HOLD_FUNCTION} FROM {p.role}")
        passes(p)

        # No runtime-role or schema-owner membership, even one that supplies no inherited grants.
        admin_sql(w, f"GRANT {w.names['app']} TO {p.login} WITH INHERIT FALSE, SET TRUE")
        refused(p, MEMBERSHIP)
        admin_sql(w, f"REVOKE {w.names['app']} FROM {p.login}")
        admin_sql(w, f"GRANT {w.names['owner']} TO {p.role}")
        refused(p, MEMBERSHIP)
        admin_sql(w, f"REVOKE {w.names['owner']} FROM {p.role}")
        passes(p)
        denied(p.engine, f"SET ROLE {w.names['app']}")
        denied(p.engine, f"SET ROLE {w.names['owner']}")
        for private in PRIVATE:
            denied(p.engine, f"SELECT * FROM kalillac.{private}")

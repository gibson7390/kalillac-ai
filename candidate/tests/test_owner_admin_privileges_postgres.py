"""The owner administration start-up privilege check (kalillac_admin.config.verify_admin_grants) beside
unrelated database objects, on real disposable PostgreSQL 16 at the head revision (the shared world of
test_v1_transition_postgres; without a disposable server these tests skip, and CI's REQUIRE_POSTGRES switch
turns that into a failure).

An isolated admin login with its dedicated NOLOGIN role must start next to what extensions leave in
`public` (PUBLIC-executable SECURITY INVOKER functions, PUBLIC-readable views). It must still be refused
for any grant naming it outside kalillac, PUBLIC write rights, PUBLIC SECURITY DEFINER routines, PUBLIC
reads that reach kalillac, any kalillac right beyond the reviewed set however granted (conversation
content included), and any further membership. Each test has its own world; the roles it creates are
dropped before the world is.

The later tests cover the rest of the database privilege boundary (docs/OWNER_ADMIN_API.md, "Database
privilege boundary"): the exact kalillac read and write set and the denial of every content table,
effective memberships (predefined roles, implicit database ownership) and roles that could assume the
admin, foreign data and further connections (wrappers, servers, user mappings, dblink), and every other
object class (large objects, lo_compat_privileges, parameters, languages, types and domains, tablespaces,
other databases, policies, publications, PUBLIC default privileges on kalillac, SECURITY DEFINER routines
created in a system schema). Each rule is exercised as grant, refuse, revoke, pass."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

from contextlib import contextmanager
import secrets
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from kalillac_admin.auth import AdminConfigError
from kalillac_admin.config import _expected_grants, verify_admin_grants
from kalillac_db.admin_privileges import ADMIN_TABLE_GRANTS, HOLD_FUNCTION
from test_owner_admin_postgres import denied
from test_v1_revocation_postgres import admin_sql
from test_v1_transition_postgres import world  # noqa: F401

from test_owner_admin import _migration_0032, head_column_grants  # noqa: E402

TABLE = "unexpected table privileges"
COLUMN = "unexpected column privileges"
OTHER = "unexpected database, schema, routine, or sequence privileges"
MEMBERSHIP = "only its dedicated"
# The reviewed hold routine's ACL admits only a grantee without memberships, so a membership given to
# the dedicated role is refused by that check, which runs first.
HOLD = "spending-hold routine"
ASSUMED = "can be assumed by another role"
CONNECTIONS = "foreign data or open further database connections"
OBJECTS = "privileges or ownership on other database objects"
ROUTINES = "unexpected database, schema, routine, or sequence privileges"
DBLINK_DEFINER_REVOKES = ("REVOKE ALL ON FUNCTION probe_links.dblink_connect_u(text) FROM PUBLIC",
                          "REVOKE ALL ON FUNCTION probe_links.dblink_connect_u(text, text) FROM PUBLIC")
# Private customer content in the database: conversations, their messages, Spaces (with their
# instructions), the file references of Space messages and the pending Space file operations (reply text
# and file list). Uploaded file content itself is on disk in the file store, never in the database.
CONTENT = ("conversations", "messages", "spaces", "space_message_files", "space_file_operations")
PRIVATE = CONTENT
PREDEFINED = ("pg_read_all_data", "pg_write_all_data", "pg_read_server_files", "pg_write_server_files",
              "pg_execute_server_program", "pg_signal_backend", "pg_monitor")


def owner_sql(w, *statements):
    """Statements as the kalillac owner role, the way the migrations and the operator run them."""
    with w.migration.begin() as c:
        c.exec_driver_sql(f"SET LOCAL ROLE {w.names['owner']}")
        for statement in statements:
            c.exec_driver_sql(statement)


@contextmanager
def provisioned(w):
    """The admin login, its dedicated NOLOGIN role with the reviewed grants at the head (0032's, then 0034's
    two column grants exactly as migration 0034 issues them; as in test_owner_admin_postgres), and an unrelated
    NOLOGIN role to own foreign objects. Verified once before the test body: the untouched head world must pass."""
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
        owner_sql(w, *_migration_0032().admin_grant_statements(role), *head_column_grants(role))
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


def cycle(w, p, match, cases):
    """Each (grant, revoke): the grant refuses start-up with `match`, and after the revoke it passes."""
    for grant, revoke in cases:
        admin_sql(w, grant)
        try:
            refused(p, match)
        finally:
            admin_sql(w, revoke)
        passes(p)


def server_version(w):
    with w.admin_engine.connect() as c:
        return int(c.scalar(text("SELECT current_setting('server_version_num')")))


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
            for table in CONTENT:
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
        refused(p, HOLD)                            # A membership of the role: the hold check refuses first.
        admin_sql(w, f"REVOKE {w.names['owner']} FROM {p.role}")
        passes(p)
        denied(p.engine, f"SET ROLE {w.names['app']}")
        denied(p.engine, f"SET ROLE {w.names['owner']}")
        for private in PRIVATE:
            denied(p.engine, f"SELECT * FROM kalillac.{private}")


def test_routine_administration_grants_name_no_content_table():
    """Static: the reviewed grant list itself names no content table, and every content table named here
    exists in the model (so a rename cannot silently empty this guard)."""
    from kalillac_db.models import Base
    modelled = {table.name for table in Base.metadata.tables.values()}
    assert set(CONTENT) <= modelled
    assert not set(CONTENT) & set(ADMIN_TABLE_GRANTS)
    # Neither are the account's personal profile, its tokens or registration intents.
    assert not {"account_profiles", "account_recovery_tokens", "account_email_verification_tokens",
                "account_registration_intents"} & set(ADMIN_TABLE_GRANTS)


def test_the_admin_reads_and_writes_exactly_the_reviewed_kalillac_tables(world):
    w = world
    tables, columns = _expected_grants()

    def expected(privilege):
        return ({table for table, granted in tables if granted == privilege}
                | {table for table, _, granted in columns if granted == privilege})

    # The documented mutation authority: no DELETE or TRUNCATE anywhere, INSERT and UPDATE only here.
    assert expected("INSERT") == {"account_entitlements", "billing_cases", "support_request_notes",
                                  "admin_audit_events"}
    assert expected("UPDATE") == {"users", "account_billing", "account_entitlements", "billing_cases",
                                  "support_requests"}
    assert expected("DELETE") == expected("TRUNCATE") == set()
    with provisioned(w) as p:
        with w.admin_engine.connect() as c:
            for grantee in (p.login, p.role):
                effective = {
                    privilege: set(c.scalars(text(
                        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                        " WHERE n.nspname = 'kalillac' AND c.relkind IN ('r','p','v','m','f')"
                        " AND (has_table_privilege(:r, c.oid, :p)"
                        "      OR CASE WHEN :p IN ('SELECT','INSERT','UPDATE')"
                        "              THEN has_any_column_privilege(:r, c.oid, :p) ELSE false END)"),
                        {"r": grantee, "p": privilege}))
                    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")}
                assert effective["SELECT"] == set(ADMIN_TABLE_GRANTS)
                for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert effective[privilege] == expected(privilege), privilege
        for table in CONTENT:
            for statement in (f"SELECT * FROM kalillac.{table}", f"INSERT INTO kalillac.{table} DEFAULT VALUES",
                              f"UPDATE kalillac.{table} SET id = id", f"DELETE FROM kalillac.{table}",
                              f"TRUNCATE kalillac.{table}"):
                denied(p.engine, statement)


def test_effective_and_assumable_memberships_are_refused(world):
    w = world
    database = w.runtime_engine.url.database
    with provisioned(w) as p:
        # Every predefined role, granted to the login (the membership walk refuses) or to its role (the
        # hold routine's ACL check refuses first), whatever the grant's options.
        for predefined in PREDEFINED:
            cycle(w, p, MEMBERSHIP, [(f"GRANT {predefined} TO {p.login}", f"REVOKE {predefined} FROM {p.login}")])
            cycle(w, p, HOLD, [(f"GRANT {predefined} TO {p.role}", f"REVOKE {predefined} FROM {p.role}")])
        cycle(w, p, MEMBERSHIP, [
            (f"GRANT pg_read_all_data TO {p.login} WITH INHERIT FALSE, SET TRUE",
             f"REVOKE pg_read_all_data FROM {p.login}"),
            (f"GRANT pg_write_all_data TO {p.login} WITH INHERIT FALSE, SET FALSE",
             f"REVOKE pg_write_all_data FROM {p.login}"),
        ])

        # pg_database_owner cannot be granted; owning the database confers it implicitly, without any
        # pg_auth_members row. Only the effective (pg_has_role) check sees it.
        with w.admin_engine.connect() as c:
            original = c.scalar(text("SELECT pg_get_userbyid(datdba) FROM pg_database"
                                     " WHERE datname = current_database()"))
        for grantee in (p.login, p.role):
            cycle(w, p, MEMBERSHIP, [(f'ALTER DATABASE "{database}" OWNER TO {grantee}',
                                      f'ALTER DATABASE "{database}" OWNER TO "{original}"')])

        # The other direction: no other role may become the dedicated role or the login.
        cycle(w, p, ASSUMED, [
            (f"GRANT {p.role} TO {p.other}", f"REVOKE {p.role} FROM {p.other}"),
            (f"GRANT {p.role} TO {p.other} WITH INHERIT TRUE, SET FALSE", f"REVOKE {p.role} FROM {p.other}"),
            (f"GRANT {p.login} TO {p.other}", f"REVOKE {p.login} FROM {p.other}"),
            # ADMIN alone, held by a role that is not a role administrator, still lets it grant itself SET.
            (f"GRANT {p.role} TO {p.other} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE",
             f"REVOKE {p.role} FROM {p.other}"),
        ])
        # ADMIN alone held by a CREATEROLE role administrator (what PostgreSQL 16 gives the role that
        # created a role) is tolerated.
        admin_sql(w, f"ALTER ROLE {p.other} CREATEROLE",
                  f"GRANT {p.role} TO {p.other} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE")
        passes(p)
        admin_sql(w, f"REVOKE {p.role} FROM {p.other}", f"ALTER ROLE {p.other} NOCREATEROLE")
        passes(p)
        for private in CONTENT:
            denied(p.engine, f"SELECT * FROM kalillac.{private}")


def test_foreign_data_and_further_connections_are_refused(world):
    w = world
    with provisioned(w) as p:
        admin_sql(w, "CREATE FOREIGN DATA WRAPPER probe_wrapper",
                  "CREATE SERVER probe_server FOREIGN DATA WRAPPER probe_wrapper")
        passes(p)                                   # Owner-only wrapper and server: nothing reachable.
        try:
            cycle(w, p, CONNECTIONS, [
                ("GRANT USAGE ON FOREIGN DATA WRAPPER probe_wrapper TO PUBLIC",
                 "REVOKE USAGE ON FOREIGN DATA WRAPPER probe_wrapper FROM PUBLIC"),
                (f"GRANT USAGE ON FOREIGN DATA WRAPPER probe_wrapper TO {p.role}",
                 f"REVOKE USAGE ON FOREIGN DATA WRAPPER probe_wrapper FROM {p.role}"),
                ("GRANT USAGE ON FOREIGN SERVER probe_server TO PUBLIC",
                 "REVOKE USAGE ON FOREIGN SERVER probe_server FROM PUBLIC"),
                (f"GRANT USAGE ON FOREIGN SERVER probe_server TO {p.login}",
                 f"REVOKE USAGE ON FOREIGN SERVER probe_server FROM {p.login}"),
                (f"ALTER SERVER probe_server OWNER TO {p.role}", "ALTER SERVER probe_server OWNER TO CURRENT_USER"),
                ("CREATE USER MAPPING FOR PUBLIC SERVER probe_server",
                 "DROP USER MAPPING FOR PUBLIC SERVER probe_server"),
                (f"CREATE USER MAPPING FOR {p.login} SERVER probe_server",
                 f"DROP USER MAPPING FOR {p.login} SERVER probe_server"),
                (f"CREATE USER MAPPING FOR {p.role} SERVER probe_server",
                 f"DROP USER MAPPING FOR {p.role} SERVER probe_server"),
            ])
        finally:
            admin_sql(w, "DROP SERVER probe_server CASCADE", "DROP FOREIGN DATA WRAPPER probe_wrapper")
        passes(p)


def test_an_executable_dblink_is_refused(world):
    w = world
    with w.admin_engine.connect() as c:
        if not c.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'dblink')")):
            pytest.skip("dblink (PostgreSQL contrib) is not installed on the disposable server")
    with provisioned(w) as p:
        admin_sql(w, "CREATE SCHEMA probe_links", "CREATE EXTENSION dblink SCHEMA probe_links")
        try:
            refused(p, CONNECTIONS)                 # Its routines are PUBLIC-executable SECURITY INVOKER.
            admin_sql(w, "REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA probe_links FROM PUBLIC")
            passes(p)
            # Back to the extension's installed privileges: every routine PUBLIC-executable except the two
            # SECURITY DEFINER dblink_connect_u, which its install script revokes from PUBLIC (dblink--1.2.sql).
            admin_sql(w, "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA probe_links TO PUBLIC",
                      *DBLINK_DEFINER_REVOKES)
            refused(p, CONNECTIONS)
            # PUBLIC EXECUTE on a SECURITY DEFINER routine outside kalillac is refused by the earlier routine
            # rule, whatever it reaches (the former full re-grant included these two: hosted run 47596468187).
            admin_sql(w, "GRANT EXECUTE ON FUNCTION probe_links.dblink_connect_u(text) TO PUBLIC")
            refused(p, ROUTINES)
            admin_sql(w, *DBLINK_DEFINER_REVOKES)
            refused(p, CONNECTIONS)
        finally:
            admin_sql(w, "DROP EXTENSION dblink", "DROP SCHEMA probe_links")
        passes(p)


def test_large_objects_languages_types_and_other_objects_are_refused(world):
    w = world
    database = w.runtime_engine.url.database
    with provisioned(w) as p:
        with w.admin_engine.begin() as c:
            blob = int(c.scalar(text("SELECT lo_create(0)")))
        passes(p)                                   # An owner-only large object is not the admin's concern.
        try:
            cycle(w, p, OBJECTS, [
                (f"GRANT SELECT ON LARGE OBJECT {blob} TO PUBLIC", f"REVOKE SELECT ON LARGE OBJECT {blob} FROM PUBLIC"),
                (f"GRANT SELECT, UPDATE ON LARGE OBJECT {blob} TO {p.role}",
                 f"REVOKE SELECT, UPDATE ON LARGE OBJECT {blob} FROM {p.role}"),
                (f"ALTER LARGE OBJECT {blob} OWNER TO {p.login}", f"ALTER LARGE OBJECT {blob} OWNER TO CURRENT_USER"),
            ])
        finally:
            admin_sql(w, f"SELECT lo_unlink({blob})")

        # lo_compat_privileges on lets every role read and write every large object. A role setting
        # applies to new sessions only, so the pool is emptied around it.
        admin_sql(w, f"ALTER ROLE {p.login} SET lo_compat_privileges = on")
        p.engine.dispose()
        try:
            refused(p, OBJECTS)
        finally:
            admin_sql(w, f"ALTER ROLE {p.login} RESET lo_compat_privileges")
            p.engine.dispose()
        passes(p)

        # Languages (plpgsql keeps its PUBLIC USAGE), types, domains, a tablespace, another database, a
        # row security policy: any named grant, ownership or policy refuses.
        admin_sql(w, "CREATE TYPE public.probe_mood AS ENUM ('calm')",
                  "CREATE DOMAIN public.probe_amount AS integer",
                  "CREATE TABLE public.probe_guarded (id integer)")
        owner_sql(w, "CREATE TYPE kalillac.probe_kind AS ENUM ('x')")
        passes(p)
        cycle(w, p, OBJECTS, [
            (f"GRANT USAGE ON LANGUAGE plpgsql TO {p.role}", f"REVOKE USAGE ON LANGUAGE plpgsql FROM {p.role}"),
            (f"GRANT USAGE ON TYPE public.probe_mood TO {p.login}",
             f"REVOKE USAGE ON TYPE public.probe_mood FROM {p.login}"),
            (f"ALTER TYPE public.probe_mood OWNER TO {p.role}", "ALTER TYPE public.probe_mood OWNER TO CURRENT_USER"),
            (f"GRANT USAGE ON DOMAIN public.probe_amount TO {p.role}",
             f"REVOKE USAGE ON DOMAIN public.probe_amount FROM {p.role}"),
            (f"GRANT CREATE ON TABLESPACE pg_default TO {p.role}",
             f"REVOKE CREATE ON TABLESPACE pg_default FROM {p.role}"),
            (f"GRANT CONNECT ON DATABASE template1 TO {p.login}", f"REVOKE CONNECT ON DATABASE template1 FROM {p.login}"),
            (f"CREATE POLICY probe_policy ON public.probe_guarded TO {p.role} USING (true)",
             "DROP POLICY probe_policy ON public.probe_guarded"),
        ])
        # A named grant on a kalillac type is not among the reviewed kalillac grants either.
        owner_sql(w, f"GRANT USAGE ON TYPE kalillac.probe_kind TO {p.role}")
        refused(p, OBJECTS)
        owner_sql(w, "DROP TYPE kalillac.probe_kind")
        passes(p)
        # CONNECT and TEMPORARY on the current database are part of the provisioning.
        admin_sql(w, f'GRANT TEMPORARY ON DATABASE "{database}" TO {p.login}')
        passes(p)
        admin_sql(w, f'REVOKE TEMPORARY ON DATABASE "{database}" FROM {p.login}')

        # A publication the role owns.
        admin_sql(w, "CREATE PUBLICATION probe_publication")
        try:
            cycle(w, p, OBJECTS, [(f"ALTER PUBLICATION probe_publication OWNER TO {p.role}",
                                   "ALTER PUBLICATION probe_publication OWNER TO CURRENT_USER")])
        finally:
            admin_sql(w, "DROP PUBLICATION probe_publication")

        # Default privileges that would make future kalillac tables or sequences PUBLIC-readable, in the
        # schema or globally for its owner.
        for grant, revoke in (
            ("ALTER DEFAULT PRIVILEGES IN SCHEMA kalillac GRANT SELECT ON TABLES TO PUBLIC",
             "ALTER DEFAULT PRIVILEGES IN SCHEMA kalillac REVOKE SELECT ON TABLES FROM PUBLIC"),
            ("ALTER DEFAULT PRIVILEGES GRANT USAGE ON SEQUENCES TO PUBLIC",
             "ALTER DEFAULT PRIVILEGES REVOKE USAGE ON SEQUENCES FROM PUBLIC"),
        ):
            owner_sql(w, grant)
            try:
                refused(p, OBJECTS)
            finally:
                owner_sql(w, revoke)
            passes(p)

        # A SECURITY DEFINER routine created in a system schema after initdb is judged like one in
        # `public`: executable by PUBLIC, it refuses.
        admin_sql(w, "CREATE FUNCTION pg_catalog.probe_definer() RETURNS integer LANGUAGE sql SECURITY DEFINER"
                     " AS 'SELECT 1'")
        try:
            refused(p, OTHER)
            admin_sql(w, "ALTER FUNCTION pg_catalog.probe_definer() SECURITY INVOKER")
            passes(p)
        finally:
            admin_sql(w, "DROP FUNCTION pg_catalog.probe_definer()")
        passes(p)
        for private in CONTENT:
            denied(p.engine, f"SELECT * FROM kalillac.{private}")


def test_parameter_privileges_are_refused(world):
    w = world
    if server_version(w) < 150000:
        # No skip in a mandatory suite: below 15 the risk cannot exist, and the server proves it.
        with pytest.raises(DBAPIError):
            admin_sql(w, "GRANT SET ON PARAMETER work_mem TO PUBLIC")
        return
    with provisioned(w) as p:
        cycle(w, p, OBJECTS, [
            # session_replication_role = replica would stop ordinary triggers from firing.
            (f"GRANT SET ON PARAMETER session_replication_role TO {p.role}",
             f"REVOKE SET ON PARAMETER session_replication_role FROM {p.role}"),
            (f"GRANT ALTER SYSTEM ON PARAMETER work_mem TO {p.login}",
             f"REVOKE ALTER SYSTEM ON PARAMETER work_mem FROM {p.login}"),
            ("GRANT SET ON PARAMETER lo_compat_privileges TO PUBLIC",
             "REVOKE SET ON PARAMETER lo_compat_privileges FROM PUBLIC"),
        ])


def test_maintain_on_a_kalillac_table_is_refused(world):
    w = world
    if server_version(w) < 170000:
        # No skip in a mandatory suite: below 17 the privilege cannot be granted, and the server proves it.
        with pytest.raises(DBAPIError):
            owner_sql(w, "GRANT MAINTAIN ON kalillac.finance_spending_holds TO PUBLIC")
        return
    with provisioned(w) as p:
        for grantee in ("PUBLIC", p.role):
            owner_sql(w, f"GRANT MAINTAIN ON kalillac.finance_spending_holds TO {grantee}")
            try:
                refused(p, TABLE)
            finally:
                owner_sql(w, f"REVOKE MAINTAIN ON kalillac.finance_spending_holds FROM {grantee}")
            passes(p)

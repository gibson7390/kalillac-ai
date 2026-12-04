"""Settings of the private owner administration process (tools/owner_admin_server.py).

    KALILLAC_ADMIN_TOKEN_SHA256        required: SHA-256 hex digest of the owner bearer token
    KALILLAC_ADMIN_DATABASE_URL        required: postgresql+psycopg:// URL of the administration login, which
                                       must differ from the serving application's login (or the file
                                       kalillac_admin_database_url in $CREDENTIALS_DIRECTORY)
    KALILLAC_ADMIN_HOST                bind address, default 127.0.0.1
    KALILLAC_ADMIN_PORT                default 8070
    KALILLAC_ADMIN_ALLOW_NON_LOOPBACK  "true" to bind a non-loopback address (default refused)
    KALILLAC_ADMIN_ALLOWED_HOSTS       extra accepted Host header names, comma separated
    KALILLAC_ADMIN_ACTOR               the actor label written to the audit, default "owner"

Every error names the setting, never its value.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re

from .auth import TOKEN_HASH_ENV, AdminConfigError, parse_token_hash

DATABASE_URL_ENV = "KALILLAC_ADMIN_DATABASE_URL"
DATABASE_URL_CREDENTIAL = "kalillac_admin_database_url"
HOST_ENV = "KALILLAC_ADMIN_HOST"
PORT_ENV = "KALILLAC_ADMIN_PORT"
NON_LOOPBACK_ENV = "KALILLAC_ADMIN_ALLOW_NON_LOOPBACK"
ALLOWED_HOSTS_ENV = "KALILLAC_ADMIN_ALLOWED_HOSTS"
ACTOR_ENV = "KALILLAC_ADMIN_ACTOR"
DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 8070
_ACTOR = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
_HOSTNAME = re.compile(r"[a-z0-9.-]{1,253}|\[[0-9a-f:]{2,39}\]")
_TRUE = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AdminSettings:
    token_sha256: bytes
    actor: str = "owner"
    allowed_hosts: frozenset = frozenset({"127.0.0.1", "localhost", "[::1]"})

    def __repr__(self):
        return f"AdminSettings(actor={self.actor!r})"


@dataclass(frozen=True)
class ServerSettings:
    host: str
    port: int
    database_url: str

    def __repr__(self):
        return f"ServerSettings(host={self.host!r}, port={self.port})"


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_admin_settings(environ=os.environ) -> AdminSettings:
    digest = parse_token_hash(environ.get(TOKEN_HASH_ENV))
    actor = environ.get(ACTOR_ENV, "").strip() or "owner"
    if not _ACTOR.fullmatch(actor):
        raise AdminConfigError(f"{ACTOR_ENV} must be a short lowercase label.")
    hosts = set(AdminSettings.__dataclass_fields__["allowed_hosts"].default)
    for name in (part.strip().lower() for part in environ.get(ALLOWED_HOSTS_ENV, "").split(",")):
        if not name:
            continue
        if not _HOSTNAME.fullmatch(name):
            raise AdminConfigError(f"{ALLOWED_HOSTS_ENV} must list host names.")
        hosts.add(name)
    return AdminSettings(token_sha256=digest, actor=actor, allowed_hosts=frozenset(hosts))


def _database_url(environ):
    directory = environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        try:
            value = (Path(directory) / DATABASE_URL_CREDENTIAL).read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if value:
            return value
    return environ.get(DATABASE_URL_ENV, "").strip()


def _serving_usernames(environ):
    """The serving application's database login names, as far as this environment shows them."""
    from sqlalchemy import make_url
    from kalillac_db.migration_roles import DEFAULT_MIGRATION_APP_ROLE
    names = {DEFAULT_MIGRATION_APP_ROLE, environ.get("KALILLAC_MIGRATION_APP_ROLE", "").strip(),
             environ.get("KALILLAC_DB_USER", "").strip()}
    serving = environ.get("KALILLAC_DATABASE_URL", "").strip()
    if serving:
        try:
            names.add(make_url(serving).username or "")
        except Exception:
            pass
    return {name for name in names if name}


def load_server_settings(environ=os.environ) -> ServerSettings:
    from sqlalchemy import make_url
    host = environ.get(HOST_ENV, "").strip() or DEFAULT_HOST
    allow_remote = environ.get(NON_LOOPBACK_ENV, "").strip().lower() in _TRUE
    if not is_loopback(host) and not allow_remote:
        raise AdminConfigError(f"{HOST_ENV} must be a loopback address unless {NON_LOOPBACK_ENV} is true.")
    raw_port = environ.get(PORT_ENV, "").strip() or str(DEFAULT_PORT)
    if not raw_port.isdigit() or not 1 <= int(raw_port) <= 65535:
        raise AdminConfigError(f"{PORT_ENV} must be a TCP port.")
    url = _database_url(environ)
    if not url.startswith("postgresql+psycopg://"):
        raise AdminConfigError(f"{DATABASE_URL_ENV} must be a postgresql+psycopg:// URL.")
    try:
        parsed = make_url(url)
    except Exception:
        raise AdminConfigError(f"{DATABASE_URL_ENV} must be a postgresql+psycopg:// URL.") from None
    if not parsed.username or parsed.username in _serving_usernames(environ):
        raise AdminConfigError(f"{DATABASE_URL_ENV} must name the administration login, not the serving "
                               "application's.")
    if url == environ.get("KALILLAC_DATABASE_URL", "").strip():
        raise AdminConfigError(f"{DATABASE_URL_ENV} must differ from the serving application's database URL.")
    return ServerSettings(host=host, port=int(raw_port), database_url=url)


def _expected_grants():
    from kalillac_db.admin_privileges import ADMIN_TABLE_GRANTS

    tables, columns = set(), set()
    for table, grants in ADMIN_TABLE_GRANTS.items():
        for privilege, names in re.findall(r"([A-Z]+)(?: [(]([^)]*)[)])?", grants):
            if names:
                columns.update((table, name.strip(), privilege) for name in names.split(","))
            else:
                tables.add((table, privilege))
    return tables, columns


def missing_admin_grants(connection) -> list[str]:
    from sqlalchemy import text
    from kalillac_db.admin_privileges import HOLD_FUNCTION

    if connection.dialect.name != "postgresql":
        return []
    tables, columns = _expected_grants()
    if not connection.scalar(text("SELECT has_schema_privilege('kalillac', 'USAGE')")):
        # Object names in has_*_privilege require schema access. A login
        # without that access cannot exercise any of the commercial grants.
        return [
            *(f"{table}:{privilege}" for table, privilege in sorted(tables)),
            *(f"{table}.{column}:{privilege}" for table, column, privilege in sorted(columns)),
            "spending_hold:EXECUTE",
        ]
    missing = [
        f"{table}:{privilege}" for table, privilege in sorted(tables)
        if not connection.scalar(text("SELECT has_table_privilege(:t, :privilege)"),
                                 {"t": f"kalillac.{table}", "privilege": privilege})
    ]
    missing += [
        f"{table}.{column}:{privilege}" for table, column, privilege in sorted(columns)
        if not connection.scalar(text("SELECT has_column_privilege(:t, :c, :privilege)"),
                                 {"t": f"kalillac.{table}", "c": column, "privilege": privilege})
    ]
    if not connection.scalar(text("SELECT has_function_privilege(:fn, 'EXECUTE')"), {"fn": HOLD_FUNCTION}):
        missing.append("spending_hold:EXECUTE")
    return missing


# Privileges outside schema kalillac, judged from the object ACLs.
#
# Inside kalillac (every customer table, conversation content included) the checks in
# _verify_role_boundary use the effective has_*_privilege() functions, so a grant counts however it
# arrives: directly, through the admin role, or through PUBLIC. Outside kalillac those functions are
# not usable as they are: PostgreSQL gives EXECUTE on every new function to PUBLIC, and extensions
# (pgcrypto, pg_stat_statements, ...) add PUBLIC-executable functions and PUBLIC-readable views to
# `public`, so an isolated admin role would be refused on any database with an unrelated extension.
# The effective functions cannot tell PUBLIC from a named grant; aclexplode() can (grantee 0 is
# PUBLIC). A NULL ACL means the owner defaults, which acldefault() spells out: owner-only for
# relations and schemas, owner plus PUBLIC EXECUTE for functions. Column ACLs have no defaults.
#
# `named` is the admin login and its dedicated role. The membership check has already proven these
# are the only roles the login belongs to, so every non-PUBLIC route to a privilege is a grant to one
# of them, or their ownership of the object. Each flag below refuses start-up:
#
# relations: (1) any ACL entry naming the login or role on any relation outside kalillac, system
#   catalogs included (a named grant there is never part of the reviewed design), or owning any
#   relation anywhere (a session's own temporary objects excepted: they confer nothing beyond that
#   session); (2) a PUBLIC privilege other than plain SELECT on a relation in a non-system
#   schema (INSERT/UPDATE/DELETE/TRUNCATE/REFERENCES/TRIGGER/MAINTAIN granted to PUBLIC is a
#   database-wide misconfiguration the admin must not inherit); (3) PUBLIC SELECT on a foreign table
#   (it reads through a user mapping, possibly as another login), or on a relation that reaches
#   kalillac: a view or materialized view is read with its owner's rights, and an inheritance or
#   partition parent returns its children's rows, so either could expose customer content without
#   any kalillac grant. `reaching` follows view rules and inheritance transitively from kalillac.
#   PUBLIC SELECT on any other non-kalillac relation is tolerated: every role already has it, and it
#   cannot read kalillac data.
# columns: the same rules for column-level ACL entries.
# routines: (1) any ACL entry naming the login or role on a function outside kalillac (pg_catalog
#   included: a named grant of a system function such as pg_read_file is never tolerated), or owning
#   any function (session-temporary ones excepted); (2) PUBLIC EXECUTE on a SECURITY DEFINER
#   function in a non-system schema outside kalillac: it would run with its owner's rights (an admin-owned one is already refused by (1));
#   (3) any PUBLIC grant option. PUBLIC EXECUTE on a SECURITY INVOKER function outside kalillac is
#   tolerated: it runs with the admin's own rights, so it reaches no more than the reviewed grants.
#   Functions inside kalillac stay under the effective check (only the reviewed hold routine).
# schemas: any ACL entry naming the login or role on any schema, except plain USAGE on kalillac
#   (the reviewed grant), or owning a schema. CREATE through PUBLIC is refused by the effective check.
# defaults: default privileges (ALTER DEFAULT PRIVILEGES) that name the login or role, or that the
#   login or role defines, would grant future objects to the admin without review.
_OUTSIDE_KALILLAC = """
    WITH RECURSIVE named AS (
        SELECT oid FROM pg_catalog.pg_roles WHERE rolname IN (:login, :role)
    ), edges(source, exposer) AS (
        SELECT d.refobjid, r.ev_class
        FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_rewrite r ON r.oid = d.objid
        WHERE d.classid = 'pg_catalog.pg_rewrite'::regclass AND d.refclassid = 'pg_catalog.pg_class'::regclass
        UNION ALL
        SELECT i.inhrelid, i.inhparent FROM pg_catalog.pg_inherits i
    ), reaching(oid) AS (
        SELECT c.oid FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'kalillac'
        UNION
        SELECT e.exposer FROM reaching x JOIN edges e ON e.source = x.oid
    )
    SELECT
        EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(c.relacl, pg_catalog.acldefault('r', c.relowner))) a
            WHERE n.nspname <> 'kalillac' AND c.relkind IN ('r','p','v','m','f') AND c.relpersistence <> 't'
              AND (a.grantee IN (SELECT oid FROM named)
                   OR (a.grantee = 0 AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                       AND (a.privilege_type <> 'SELECT' OR a.is_grantable OR c.relkind = 'f'
                            OR c.oid IN (SELECT oid FROM reaching))))
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.relowner IN (SELECT oid FROM named) AND c.relpersistence <> 't'
        ),
        EXISTS (
            SELECT 1 FROM pg_catalog.pg_attribute att JOIN pg_catalog.pg_class c ON c.oid = att.attrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(att.attacl) a
            WHERE n.nspname <> 'kalillac' AND att.attacl IS NOT NULL AND NOT att.attisdropped
              AND c.relpersistence <> 't'
              AND (a.grantee IN (SELECT oid FROM named)
                   OR (a.grantee = 0 AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                       AND (a.privilege_type <> 'SELECT' OR a.is_grantable OR c.relkind = 'f'
                            OR c.oid IN (SELECT oid FROM reaching))))
        ),
        EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))) a
            WHERE n.nspname <> 'kalillac' AND n.nspname !~ '^pg_temp_'
              AND (a.grantee IN (SELECT oid FROM named)
                   OR (a.grantee = 0 AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                       AND (p.prosecdef OR a.is_grantable OR a.privilege_type <> 'EXECUTE')))
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE p.proowner IN (SELECT oid FROM named) AND n.nspname !~ '^pg_temp_'
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
            CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) a
            WHERE a.grantee IN (SELECT oid FROM named)
              AND NOT (n.nspname = 'kalillac' AND a.privilege_type = 'USAGE' AND NOT a.is_grantable)
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n WHERE n.nspowner IN (SELECT oid FROM named)
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_default_acl d
            WHERE d.defaclrole IN (SELECT oid FROM named)
               OR EXISTS (SELECT 1 FROM pg_catalog.aclexplode(d.defaclacl) a
                          WHERE a.grantee IN (SELECT oid FROM named))
        )
"""


def _verify_role_boundary(connection, role):
    from sqlalchemy import text
    from kalillac_db.admin_privileges import HOLD_FUNCTION
    from kalillac_db.migration_roles import validate_role_name

    validate_role_name(role, "KALILLAC_ADMIN_ROLE")
    members = connection.execute(text("""
        WITH RECURSIVE membership AS (
            SELECT oid, rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb,
                   rolreplication, rolbypassrls
            FROM pg_catalog.pg_roles WHERE rolname = current_user
            UNION
            SELECT r.oid, r.rolname, r.rolcanlogin, r.rolsuper, r.rolcreaterole, r.rolcreatedb,
                   r.rolreplication, r.rolbypassrls
            FROM membership m
            JOIN pg_catalog.pg_auth_members a ON a.member = m.oid
            JOIN pg_catalog.pg_roles r ON r.oid = a.roleid
        )
        SELECT m.rolname, m.rolcanlogin,
               (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
                OR EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members a WHERE a.member = m.oid AND a.admin_option)),
               m.rolname = current_user
        FROM membership m
    """)).all()
    standalone_login = [name for name, can_login, elevated, current in members if current and can_login and not elevated]
    if len(members) != 2 or len(standalone_login) != 1 or (role, False, False, False) not in members:
        raise AdminConfigError("The admin login must have only its dedicated, unprivileged NOLOGIN membership.")

    tables, columns = _expected_grants()
    # Outside kalillac: named grants, ownership, and the PUBLIC grants that confer more than every
    # role already has (see _OUTSIDE_KALILLAC). Evaluated once for the login and its role together.
    relations_outside, columns_outside, routines_outside = connection.execute(
        text(_OUTSIDE_KALILLAC), {"login": standalone_login[0], "role": role}).one()
    for effective_role in (standalone_login[0], role):
        # Inside kalillac the effective privilege must be exactly the reviewed set, however it is
        # granted (directly, through the admin role, or through PUBLIC): this is what keeps every
        # other customer table, conversations and messages included, out of reach.
        grants = connection.execute(text("""
            SELECT c.relname, p.privilege
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER',
                                    'SELECT WITH GRANT OPTION','INSERT WITH GRANT OPTION','UPDATE WITH GRANT OPTION'])
                AS p(privilege)
            WHERE n.nspname = 'kalillac'
              AND CASE WHEN c.relkind IN ('r','p','v','m','f')
                      THEN has_table_privilege(:role, c.oid, p.privilege) ELSE false END
        """), {"role": effective_role}).all()
        if relations_outside or any((table, privilege) not in tables for table, privilege in grants):
            raise AdminConfigError("The admin role has unexpected table privileges.")

        column_grants = connection.execute(text("""
            SELECT c.relname, a.attname, p.privilege
            FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES',
                                    'SELECT WITH GRANT OPTION','INSERT WITH GRANT OPTION','UPDATE WITH GRANT OPTION'])
                AS p(privilege)
            WHERE n.nspname = 'kalillac' AND a.attnum > 0 AND NOT a.attisdropped
              AND CASE WHEN c.relkind IN ('r','p','v','m','f')
                      THEN has_column_privilege(:role, c.oid, a.attnum, p.privilege) ELSE false END
        """), {"role": effective_role}).all()
        if columns_outside or any((table, privilege) not in tables and (table, col, privilege) not in columns
                                  for table, col, privilege in column_grants):
            raise AdminConfigError("The admin role has unexpected column privileges.")

        # CREATE on the database or on any non-system schema, however held (PostgreSQL 15+ no longer
        # gives PUBLIC CREATE on `public`, so an isolated role has none); EXECUTE on any kalillac
        # routine other than the reviewed hold routine, PUBLIC's included, and no grant option on it;
        # any sequence privilege in any non-system schema, however held.
        excessive = routines_outside or connection.scalar(text("""
            SELECT has_database_privilege(:role, current_database(), 'CREATE')
                OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_namespace n WHERE n.nspname !~ '^pg_'
                    AND has_schema_privilege(:role, n.oid, 'CREATE')
                ) OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'kalillac'
                      AND has_function_privilege(:role, p.oid, 'EXECUTE')
                      AND (p.oid IS DISTINCT FROM to_regprocedure(:hold)
                           OR has_function_privilege(:role, p.oid, 'EXECUTE WITH GRANT OPTION'))
                ) OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname !~ '^pg_'
                      AND CASE WHEN c.relkind = 'S'
                               THEN has_sequence_privilege(:role, c.oid, 'SELECT,USAGE,UPDATE') ELSE false END
                )
        """), {"role": effective_role, "hold": HOLD_FUNCTION})
        if excessive:
            raise AdminConfigError("The admin role has unexpected database, schema, routine, or sequence privileges.")


def verify_admin_grants(engine, environ=os.environ) -> None:
    """Check the effective and assumable grants before the administration API serves."""
    from kalillac_db.admin_privileges import hold_function_verified

    try:
        with engine.connect() as connection:
            if connection.dialect.name != "postgresql":
                raise AdminConfigError("Owner administration requires PostgreSQL.")
            if not hold_function_verified(connection):
                raise AdminConfigError("The reviewed commercial spending-hold routine could not be verified.")
            role = environ.get("KALILLAC_ADMIN_ROLE", "").strip()
            _verify_role_boundary(connection, role)
            missing = missing_admin_grants(connection)
    except AdminConfigError:
        raise
    except Exception:
        raise AdminConfigError("The administration login or its grants could not be verified.") from None
    if missing:
        raise AdminConfigError("The administration login lacks required grants: " + ", ".join(missing))

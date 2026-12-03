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
    for effective_role in (standalone_login[0], role):
        grants = connection.execute(text("""
            SELECT n.nspname, c.relname, p.privilege
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER',
                                    'SELECT WITH GRANT OPTION','INSERT WITH GRANT OPTION','UPDATE WITH GRANT OPTION'])
                AS p(privilege)
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              AND CASE WHEN c.relkind IN ('r','p','v','m','f')
                      THEN has_table_privilege(:role, c.oid, p.privilege) ELSE false END
        """), {"role": effective_role}).all()
        if any(schema != "kalillac" or (table, privilege) not in tables for schema, table, privilege in grants):
            raise AdminConfigError("The admin role has unexpected table privileges.")

        column_grants = connection.execute(text("""
            SELECT n.nspname, c.relname, a.attname, p.privilege
            FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES',
                                    'SELECT WITH GRANT OPTION','INSERT WITH GRANT OPTION','UPDATE WITH GRANT OPTION'])
                AS p(privilege)
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND a.attnum > 0 AND NOT a.attisdropped
              AND CASE WHEN c.relkind IN ('r','p','v','m','f')
                      THEN has_column_privilege(:role, c.oid, a.attnum, p.privilege) ELSE false END
        """), {"role": effective_role}).all()
        if any(schema != "kalillac" or ((table, privilege) not in tables and (table, col, privilege) not in columns)
               for schema, table, col, privilege in column_grants):
            raise AdminConfigError("The admin role has unexpected column privileges.")

        excessive = connection.scalar(text("""
            SELECT has_database_privilege(:role, current_database(), 'CREATE')
                OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_namespace n WHERE n.nspname !~ '^pg_'
                    AND has_schema_privilege(:role, n.oid, 'CREATE')
                ) OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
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

"""PostgreSQL snapshot and fresh-target boundaries for disaster recovery."""

from __future__ import annotations

from contextlib import contextmanager
import os
import re
from pathlib import Path
import stat

from archive import command
from guard import IDENT, PROTECTED_PORTS, REVISION, directory, match, require

TABLES = """
    SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'kalillac' AND c.relkind IN ('r', 'p') ORDER BY c.relname
"""
S4_TABLES = {"account_data_keys", "content_key_versions", "content_deployment", "account_key_state"}
REQUIRED_TABLES = {"alembic_version", "users"}
POSTGRES_MAJOR = 16
PG_BIN = Path("/usr/lib/postgresql/16/bin")


def endpoint(config, root=None):
    match(IDENT, config["database"])
    match(IDENT, config["user"])
    require(type(config["port"]) is int and 1024 <= config["port"] <= 65535, "invalid_database_port")
    blocked = PROTECTED_PORTS if root is not None else PROTECTED_PORTS - {5432}
    require(config["port"] not in blocked, "protected_database_port")
    socket = directory(root / "socket" if root else config["socket"], private=root is not None)
    data = directory(root / "pg" if root else config["pg"], private=root is not None)
    match(re.compile(r"[1-9][0-9]{0,19}"), config["system_id"], "invalid_cluster_identity")
    require(stat.S_ISSOCK((socket / f".s.PGSQL.{config['port']}").lstat().st_mode), "local_socket_required")
    return socket, data


def pg_flags(config, socket):
    return ("--host", str(socket), "--port", str(config["port"]), "--username", config["user"],
            "--dbname", config["database"], "--no-password")


def connect(config, root=None):
    import psycopg

    require(not any(name.startswith("PG") for name in os.environ), "ambient_libpq_configuration")
    socket, data = endpoint(config, root)
    connection = psycopg.connect(host=str(socket), hostaddr="", port=config["port"], user=config["user"],
                                 dbname=config["database"], password="", passfile=os.devnull,
                                 connect_timeout=5, options="-c statement_timeout=15000 -c lock_timeout=5000")
    try:
        actual = connection.execute("""
            SELECT current_database(), current_user, system_identifier::text, current_setting('data_directory'),
                   current_setting('server_version_num')::int / 10000, pg_is_in_recovery(), inet_server_addr()
            FROM pg_catalog.pg_control_system()
        """).fetchone()
        require(actual[:4] == (config["database"], config["user"], config["system_id"], str(data))
                and not actual[5] and actual[6] is None, "wrong_database_identity")
        require(actual[4] == POSTGRES_MAJOR, "unsupported_postgres_major")
        if root is not None:
            listen = connection.execute("SHOW listen_addresses").fetchone()[0]
            sockets = connection.execute("SHOW unix_socket_directories").fetchone()[0]
            require(listen == "" and sockets == str(socket), "target_database_network_enabled")
        connection.commit()
        return connection, socket, actual[4]
    except BaseException:
        connection.close()
        raise


IDENTITY_FORM = re.compile(r"[1-9][0-9]{0,19}:[1-9][0-9]{0,9}")


def identity(connection):
    """`<cluster system identifier>:<database oid>` of the connected database: the same form restorecheck.py
    qualifies (target_identity), so the handoff can require exactly the restored database."""
    value = connection.execute(
        "SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text"
        " FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()").fetchone()
    match(IDENTITY_FORM, value[0] if value else "", "invalid_database_identity")
    return value[0]


def no_other_sessions(connection):
    other = connection.execute("""
        SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity
          WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend')
    """).fetchone()[0]
    require(other is False, "other_database_clients_present")


def addons(connection):
    return dict(connection.execute("SELECT extname, extversion FROM pg_catalog.pg_extension").fetchall())


def roles(connection):
    # Role attributes, memberships and passwords are not exported or provisioned by recovery.
    return {row[0] for row in connection.execute(
        "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname NOT LIKE 'pg\\_%'").fetchall()}


def contents(connection):
    tables = {row[0] for row in connection.execute(TABLES).fetchall()}
    require(REQUIRED_TABLES <= tables, "missing_kalillac_schema")
    require(not tables & S4_TABLES, "content_key_schema_requires_separate_recovery")
    revisions = connection.execute("SELECT version_num FROM kalillac.alembic_version").fetchall()
    require(len(revisions) == 1, "ambiguous_database_revision")
    revision = match(REVISION, revisions[0][0], "invalid_database_revision")
    activation = None
    if "account_registration_activation" in tables:
        identity = connection.execute(
            "SELECT database_instance_id::text FROM kalillac.account_registration_activation").fetchall()
        require(len(identity) <= 1, "ambiguous_database_activation")
        activation = identity[0][0] if identity else None
    return {"revision": revision, "activation": activation, "extensions": addons(connection),
            "tables": sorted(tables)}


@contextmanager
def source_snapshot(config):
    from psycopg import sql

    connection, socket, major = connect(config)
    with connection, connection.transaction():
        no_other_sessions(connection)
        schema_boundary(connection, kalillac_allowed=True)
        connection.execute("SET LOCAL idle_in_transaction_session_timeout = '0'")
        tables = [row[0] for row in connection.execute(TABLES).fetchall()]
        require(REQUIRED_TABLES <= set(tables), "missing_kalillac_schema")
        # SHARE conflicts with row-writing transactions. Dump's ACCESS SHARE is compatible.
        names = sql.SQL(", ").join(sql.Identifier("kalillac", table) for table in tables)
        connection.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE").format(names))
        information = contents(connection)
        snapshot = connection.execute("SELECT pg_catalog.pg_export_snapshot()").fetchone()[0]
        yield connection, socket, major, snapshot, information
        # Verify the locking connection is still alive and writers remained drained.
        no_other_sessions(connection)
        require(contents(connection) == information, "database_identity_changed")


def dump(config, socket, snapshot, output):
    with command(PG_BIN / "pg_dump", *pg_flags(config, socket), "--format=custom", "--schema=kalillac",
                 "--no-tablespaces", "--snapshot", snapshot, stdout=output):
        pass


def schema_boundary(connection, *, kalillac_allowed):
    extra = connection.execute("""
        SELECT NOT EXISTS (
          SELECT 1 FROM pg_catalog.pg_namespace
          WHERE nspname NOT IN ('public','pg_catalog','information_schema')
             AND nspname !~ '^pg_' AND NOT (%s AND nspname = 'kalillac'))
        AND NOT EXISTS (
          SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public')
        AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_largeobject_metadata)
    """, (kalillac_allowed,)).fetchone()[0]
    require(extra, "unsupported_database_objects")


def fresh(connection, expected):
    no_other_sessions(connection)
    schema_boundary(connection, kalillac_allowed=False)
    require(addons(connection) == expected["extensions"], "required_extension_mismatch")


def restore(config, socket, source):
    with command(PG_BIN / "pg_restore", *pg_flags(config, socket), "--single-transaction", "--exit-on-error",
                 "--no-tablespaces", stdin=source):
        pass
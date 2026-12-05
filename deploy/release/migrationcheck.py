"""Which database would the migration change? Run by window.sh as the migration login, before anything migrates.

    systemd-run ... -p User=<MIGRATION_OS_USER> -p EnvironmentFile=<MIGRATION_ENV_FILE> \
        <venv>/bin/python3 -I -B - <staged release>/candidate <migrationcheck.py

A revision string read through the migration program proves nothing about WHICH database it reads: an
environment file naming another cluster at the same revision would pass `alembic current`. This program
resolves the database URL exactly as candidate/migrations/env.py does (alembic.ini sets no URL: the application
settings, KALILLAC_DATABASE_URL or the component settings), opens one connection, and prints one JSON line:

    {"session_user": ..., "login_superuser": ..., "current_user": ..., "database": ..., "database_oid": ...,
     "nonce": ..., "revision": ...}

The schema and its alembic_version table belong to the NOLOGIN owner role, which the migration login may only
use through explicit membership (as candidate/kalillac_db/migration_roles.assume_migration_owner does before every
migration). So the program first records the session identity, then assumes the configured owner role
(KALILLAC_MIGRATION_OWNER_ROLE, validated; SET LOCAL ROLE inside one READ ONLY transaction, so it ends with the
transaction), and reads the effective role, the nonce and the revision as that role. It grants nothing.

window.sh compares it with what it reads itself, as the database OS user, from the database it fenced: the session
user must be exactly MIGRATION_DB_ROLE and not a superuser, the effective (current) user exactly
MIGRATION_OWNER_ROLE, the database name and oid the fenced database's, and `nonce` the one-time value the window
set on that database (ALTER DATABASE ... SET kalillac.window_nonce) just before: only a new session of that very
database, in that very cluster, sees it. A login that is not a member of the owner role fails at SET ROLE.

Prints no URL, password, host or driver message; an error prints {"error": "<exception class>"} and exits 1.
"""
from __future__ import annotations

import json
import sys

SCHEMA = "kalillac"


def _database_url():
    # Mirrors candidate/migrations/env.py _database_url(): no explicit sqlalchemy.url in alembic.ini.
    from sqlalchemy import URL
    from kalillac_db.config import DatabaseConfigError, load_database_config, load_database_url
    url = load_database_url()
    if url:
        return url
    db = load_database_config()
    if db is None:
        raise DatabaseConfigError("database settings are absent")
    return URL.create(drivername="postgresql+psycopg", username=db.user, password=db.password, host=db.host,
                      port=db.port, database=db.database)


def main(argv):
    if len(argv) != 1:
        print(json.dumps({"error": "usage"}))
        return 2
    sys.path.insert(0, argv[0])
    try:
        from sqlalchemy import create_engine, pool, text
        from kalillac_db.migration_roles import migration_owner_role
        owner = migration_owner_role()   # validated identifier: safe in SET ROLE
        engine = create_engine(_database_url(), poolclass=pool.NullPool, hide_parameters=True)
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                session = connection.execute(text(
                    "SELECT session_user::text, current_user::text,"
                    " (SELECT r.rolsuper FROM pg_catalog.pg_roles r WHERE r.rolname = session_user)")).one()
                connection.exec_driver_sql(f"SET LOCAL ROLE {owner}")
                row = connection.execute(text(
                    "SELECT session_user::text, current_user::text, pg_catalog.current_database()::text,"
                    " (SELECT d.oid::text FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()),"
                    " pg_catalog.current_setting('kalillac.window_nonce', true),"
                    f" (SELECT string_agg(version_num, ',') FROM {SCHEMA}.alembic_version)")).one()
                connection.rollback()
        finally:
            engine.dispose()
    except Exception as error:   # the class only: a message could carry the URL
        print(json.dumps({"error": type(error).__name__}))
        return 1
    if session[0] != session[1] or row[0] != session[0]:
        print(json.dumps({"error": "session_changed"}))   # the login was not the session identity
        return 1
    result = dict(zip(("session_user", "current_user", "database", "database_oid", "nonce", "revision"), row))
    result["login_superuser"] = bool(session[2])
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

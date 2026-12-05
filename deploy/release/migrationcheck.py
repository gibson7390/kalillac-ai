"""Which database would the migration change? Run by window.sh as the migration login, before anything migrates.

    systemd-run ... -p User=<MIGRATION_OS_USER> -p EnvironmentFile=<MIGRATION_ENV_FILE> \
        <venv>/bin/python3 -I -B - <staged release>/candidate <migrationcheck.py

A revision string read through the migration program proves nothing about WHICH database it reads: an
environment file naming another cluster at the same revision would pass `alembic current`. This program
resolves the database URL exactly as candidate/migrations/env.py does (alembic.ini sets no URL: the application
settings, KALILLAC_DATABASE_URL or the component settings), opens one connection, and prints one JSON line:

    {"session_user": ..., "current_user": ..., "database": ..., "database_oid": ..., "nonce": ..., "revision": ...}

window.sh compares it with what it reads itself, as the database OS user, from the database it fenced: the login
must be exactly MIGRATION_DB_ROLE (session and current user), the database name and oid must be the fenced
database's, and `nonce` must be the one-time value the window set on that database (ALTER DATABASE ... SET
kalillac.window_nonce) just before: only a new session of that very database, in that very cluster, sees it.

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
        engine = create_engine(_database_url(), poolclass=pool.NullPool, hide_parameters=True)
        try:
            with engine.connect() as connection:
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
    keys = ("session_user", "current_user", "database", "database_oid", "nonce", "revision")
    print(json.dumps(dict(zip(keys, row)), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

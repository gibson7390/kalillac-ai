"""Provision the subscription-foundation database and roles on the disposable server at 127.0.0.1:5432.

The step `Provision the disposable database and roles` of subscription-foundation-verification.yml (job
billing-postgres), unchanged except that the three passwords are the per-run values in SF_PG_ADMIN_PASSWORD,
SF_PG_MIGRATE_PASSWORD and SF_PG_APP_PASSWORD (names that cannot be mistaken for libpq PG* variables) instead of
committed constants. Needs psycopg (installed by the job). Prints nothing.
"""
import base64
import os

import psycopg
from psycopg import sql

ident, literal = sql.Identifier, sql.Literal
owner, migrate, app = "kalillac_staging_owner", "kalillac_staging_migrate", "kalillac_staging_app"
database = "kalillac_staging"


def connect(dbname):
    return psycopg.connect(host="127.0.0.1", port=5432, user="postgres", dbname=dbname,
                           password=os.environ["SF_PG_ADMIN_PASSWORD"], autocommit=True)


with connect("postgres") as conn:
    assert conn.execute("SELECT count(*) FROM pg_database WHERE datname = %s", [database]).fetchone() == (0,)
    conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(ident(owner)))
    conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
        ident(migrate), literal(os.environ["SF_PG_MIGRATE_PASSWORD"])))
    conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
        ident(app), literal(os.environ["SF_PG_APP_PASSWORD"])))
    registration = "kalillac_staging_registration"
    registration_password = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                         "NOBYPASSRLS PASSWORD {}").format(ident(registration), literal(registration_password)))
    conn.execute(sql.SQL("GRANT {} TO {}").format(ident(owner), ident(migrate)))
    # Migration 0013's operator prerequisites: NOLOGIN service and executor roles, and the single owner->executor
    # edge, SET only.
    service = os.environ["KALILLAC_V1_SECURITY_SERVICE_ROLE"]
    executor = os.environ["KALILLAC_V1_SECURITY_EXECUTOR_ROLE"]
    operator = os.environ["KALILLAC_V1_SECURITY_OPERATOR_ROLE"]   # Migration 0022's operator role P.
    for role in (service, executor, operator):
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                             "NOBYPASSRLS").format(ident(role)))
    conn.execute(sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(ident(executor), ident(owner)))
    conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(ident(database), ident(owner)))
    conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(ident(database)))
    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(ident(database), ident(migrate), ident(app)))
with connect(database) as conn:
    conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    conn.execute(sql.SQL("CREATE SCHEMA kalillac AUTHORIZATION {}").format(ident(owner)))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA kalillac TO {}").format(ident(app)))

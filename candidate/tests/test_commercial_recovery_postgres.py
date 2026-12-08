"""Rehearse commercial upgrade and database/file recovery on disposable PostgreSQL only."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

import kalillac_accounts.v1_schema as v1_schema
from kalillac_db.migration_roles import InvalidRoleName
from test_billing_closure_postgres import BEFORE, HEAD, account, set_billing, world
from test_commercial_release_preflight import preflight
from test_v1_revocation_postgres import admin_sql
from test_v1_schema_postgres import migrate, version


def test_role_set_upgrade_is_atomic_and_a_matched_backup_restores(world, monkeypatch, tmp_path):
    # The harness creates this marker and URL before handing control to pytest.
    log = Path(os.environ.get("KALILLAC_GOVERNED_SERVER_LOG", "no-disposable-cluster"))
    url = make_url(os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"])
    if not log.parent.name.startswith("kalillac-e0x-s2-") or url.host != "127.0.0.1" or url.port in (5432, 8060):
        pytest.fail("the commercial recovery test requires the disposable PostgreSQL harness")
    pgbin = Path(os.environ["KALILLAC_GOVERNED_PGBIN"])
    pg_env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    pg_env.update(PGHOST=url.host, PGPORT=str(url.port), PGUSER=url.username, PGPASSWORD=url.password,
                  PGCONNECT_TIMEOUT="5")

    migrate(world, BEFORE, down=True)
    user, _ = account(world)
    end = datetime.now(timezone.utc) + timedelta(days=2)
    set_billing(world, user, stripe_subscription_id="sub", subscription_status="active",
                cancel_at_period_end=True, current_period_end=end)
    admin_sql(world, """INSERT INTO kalillac.account_entitlements (user_id, tier, source, expires_at)
                         VALUES (:user, 'paid', 'stripe', :expiry)""",
              user=user, expiry=end + timedelta(days=7))
    files = tmp_path / "files"
    files.mkdir()
    document = files / "matched-fixture.txt"
    document.write_bytes(b"synthetic commercial restore fixture")
    digest = sha256(document.read_bytes()).hexdigest()

    database = world.runtime_engine.url.database
    dump = tmp_path / "checkpoint.dump"
    copied_files = tmp_path / "checkpoint-files"
    subprocess.run([pgbin / "pg_dump", "--format=custom", "--file", dump, database],
                   env=pg_env, check=True, timeout=60)
    shutil.copytree(files, copied_files)

    name = "commercial_admin_" + uuid.uuid4().hex[:12]
    reader = "kalillac_commercial_dev_version_" + uuid.uuid4().hex[:12]
    reader_password = uuid.uuid4().hex
    admin_sql(world, f"CREATE ROLE {name} LOGIN")
    admin_sql(world, f"CREATE ROLE {reader} LOGIN PASSWORD '{reader_password}'",
              f"GRANT CONNECT ON DATABASE {database} TO {reader}",
              f"GRANT USAGE ON SCHEMA kalillac TO {reader}",
              f"GRANT SELECT ON kalillac.alembic_version TO {reader}")
    version_settings = {
        "KALILLAC_DB_PORT": str(url.port),
        "KALILLAC_DB_NAME": database,
        "KALILLAC_DB_USER": world.runtime_engine.url.username,
        "KALILLAC_COMMERCIAL_DB_VERSION_USER": reader,
        "KALILLAC_COMMERCIAL_DB_VERSION_PASSWORD": reader_password,
    }
    monkeypatch.setenv("KALILLAC_ADMIN_ROLE", name)
    try:
        with pytest.raises(preflight.PreflightError, match="installed database migration head"):
            preflight.check_database_head(version_settings)
        with pytest.raises(InvalidRoleName):
            migrate(world, HEAD)
        assert version(world) == BEFORE
        with world.admin_engine.connect() as connection:
            assert connection.scalar(text("SELECT to_regclass('kalillac.admin_audit_events')")) is None
            assert connection.scalar(text("SELECT to_regclass('kalillac.finance_spending_holds')")) is None
        admin_sql(world, f"ALTER ROLE {name} NOLOGIN")
        migrate(world, HEAD)
        assert version(world) == HEAD
        assert preflight.check_database_head(version_settings) == HEAD
        with world.admin_engine.connect() as connection:
            assert connection.scalar(text("SELECT expires_at FROM kalillac.account_entitlements WHERE user_id=:user"),
                                     {"user": user}) == end
            assert connection.scalar(text("SELECT has_table_privilege(:r,'kalillac.admin_audit_events','INSERT')"),
                                     {"r": name})
            assert not connection.scalar(text("SELECT has_table_privilege(:r,'kalillac.messages','SELECT')"),
                                         {"r": name})

        with monkeypatch.context() as rollback_env:
            rollback_env.delenv("KALILLAC_ADMIN_ROLE")
            migrate(world, "0031_finance_spending_controls", down=True)
        with world.admin_engine.connect() as connection:
            assert not connection.scalar(text("SELECT has_schema_privilege(:r, 'kalillac', 'USAGE')"), {"r": name})
            assert not connection.scalar(text("SELECT has_table_privilege(:r, 'kalillac.account_billing', 'SELECT')"),
                                         {"r": name})
            assert not connection.scalar(text("SELECT has_column_privilege(:r, 'kalillac.users', 'email', 'SELECT')"),
                                         {"r": name})
        migrate(world, HEAD)
        assert preflight.check_database_head(version_settings) == HEAD
        admin_sql(world, """
            CREATE OR REPLACE FUNCTION kalillac.commercial_change_spending_hold(
                p_paused boolean, p_revision bigint, p_now timestamptz
            ) RETURNS text LANGUAGE sql AS $$ SELECT 'refused'::text $$
        """)
        with pytest.raises(preflight.PreflightError, match="installed commercial migration differs"):
            preflight.check_database_head(version_settings)

        restored = "commercial_restore_" + uuid.uuid4().hex[:12]
        with world.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f"CREATE DATABASE {restored} OWNER {world.names['owner']}")
        migration = create_engine(world.migration.url.set(database=restored), hide_parameters=True)
        try:
            subprocess.run([pgbin / "pg_restore", "--exit-on-error", "--dbname", restored, dump],
                           env=pg_env, check=True, timeout=60)
            restored_files = tmp_path / "restored-files"
            shutil.copytree(copied_files, restored_files)
            assert sha256((restored_files / document.name).read_bytes()).hexdigest() == digest
            recovered = SimpleNamespace(migration=migration, names=world.names)
            assert version(recovered) == BEFORE
            migrate(recovered, HEAD)
            assert version(recovered) == HEAD
            with migration.begin() as connection:
                connection.exec_driver_sql("SET LOCAL ROLE " + world.names["owner"])
                assert connection.execute(text("""
                    SELECT b.subscription_status, b.cancel_at_period_end, e.expires_at
                    FROM kalillac.account_billing b JOIN kalillac.account_entitlements e USING (user_id)
                    WHERE b.user_id=:user
                """), {"user": user}).one() == ("active", True, end)
            print(f"commercial recovery verified: {BEFORE} -> {HEAD}; matched file SHA-256 {digest}")
        finally:
            migration.dispose()
            with world.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql(f"DROP DATABASE {restored}")
    finally:
        # Remove only the per-test role on the disposable cluster.
        admin_sql(world, f"DROP OWNED BY {name}", f"DROP ROLE {name}",
                  f"DROP OWNED BY {reader}", f"DROP ROLE {reader}")


SOURCE = "0015_finance_ledger"                                     # The revision the launch window migrates from.
EVENT_TYPES = "account_security_events.ck_account_security_events_type"
CHECKS = text("""SELECT c.relname || '.' || k.conname, pg_catalog.pg_get_constraintdef(k.oid), k.conbin::text
                 FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
                 JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = 'kalillac' AND k.contype = 'c' AND k.convalidated ORDER BY 1""")


def _checks(engine):
    with engine.connect() as connection:
        return {name: (printed, stored) for name, printed, stored in connection.execute(CHECKS)}


def test_a_restored_0015_database_migrates_to_the_head_as_the_database_it_was_dumped_from_does(world, tmp_path):
    """The launch transition, 0015 to the head, on a database and on a pg_restore of its dump. PostgreSQL 16 rebuilds
    an IN-list CHECK on a character varying column from the dump's text, stores it as another expression and prints
    it another way. Migration 0020 compared that print with the as-built one and refused every restored database
    (hosted launch-schema-rehearsal run 48016290338, step 7a)."""
    log = Path(os.environ.get("KALILLAC_GOVERNED_SERVER_LOG", "no-disposable-cluster"))
    url = make_url(os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"])
    if not log.parent.name.startswith("kalillac-e0x-s2-") or url.host != "127.0.0.1" or url.port in (5432, 8060):
        pytest.fail("the commercial recovery test requires the disposable PostgreSQL harness")
    pgbin = Path(os.environ["KALILLAC_GOVERNED_PGBIN"])
    pg_env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    pg_env.update(PGHOST=url.host, PGPORT=str(url.port), PGUSER=url.username, PGPASSWORD=url.password,
                  PGCONNECT_TIMEOUT="5")

    migrate(world, SOURCE, down=True)
    assert version(world) == SOURCE
    database = world.migration.url.database
    dump = tmp_path / "source.dump"
    subprocess.run([pgbin / "pg_dump", "--format=custom", "--file", dump, database],
                   env=pg_env, check=True, timeout=60)
    restored = "commercial_restore_" + uuid.uuid4().hex[:12]
    with world.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        # A dump carries no database-level grant: the copy gets the source's own.
        allowed = connection.scalars(text("""SELECT r.rolname FROM pg_catalog.pg_database d
                                             CROSS JOIN LATERAL pg_catalog.aclexplode(d.datacl) a
                                             JOIN pg_catalog.pg_roles r ON r.oid = a.grantee
                                             WHERE d.datname = :d AND a.privilege_type = 'CONNECT'
                                             AND r.oid <> d.datdba ORDER BY 1"""), {"d": database}).all()
        assert world.names["migrate"] in allowed and world.names["owner"] not in allowed
        connection.exec_driver_sql(f"CREATE DATABASE {restored} OWNER {world.names['owner']}")
        connection.exec_driver_sql(f"REVOKE CONNECT ON DATABASE {restored} FROM PUBLIC")
        connection.exec_driver_sql(f"GRANT CONNECT ON DATABASE {restored} TO {', '.join(allowed)}")
    migration = create_engine(world.migration.url.set(database=restored), hide_parameters=True)
    observer = create_engine(world.admin_engine.url.set(database=restored), hide_parameters=True)
    try:
        subprocess.run([pgbin / "pg_restore", "--exit-on-error", "--dbname", restored, dump],
                       env=pg_env, check=True, timeout=60)
        recovered = SimpleNamespace(migration=migration, names=world.names)
        assert version(recovered) == SOURCE
        built, rebuilt = _checks(world.admin_engine), _checks(observer)
        assert built.keys() == rebuilt.keys() and EVENT_TYPES in built
        # The restore really did change the stored and printed form of the constraint 0020 examines, and of nothing
        # but IN-list checks.
        assert built[EVENT_TYPES][0] == v1_schema._among("event_type", v1_schema.EVENT_TYPES)
        assert rebuilt[EVENT_TYPES][0] == v1_schema._among_restored("event_type", v1_schema.EVENT_TYPES)
        assert "{ARRAYCOERCEEXPR " in built[EVENT_TYPES][1] and "{ARRAYCOERCEEXPR " not in rebuilt[EVENT_TYPES][1]
        reprinted = sorted(name for name in built if built[name][0] != rebuilt[name][0])
        assert EVENT_TYPES in reprinted
        for name in reprinted:
            assert "::character varying])::text[])" in built[name][0], name
            assert "::character varying)::text])" in rebuilt[name][0], name

        migrate(recovered, HEAD)
        migrate(world, HEAD)
        assert version(recovered) == version(world) == HEAD
        migrated, recovered_checks = _checks(world.admin_engine), _checks(observer)
        assert migrated.keys() == recovered_checks.keys()
        # 0020 and its successors rebuild the event-type constraint: both databases hold the same one.
        assert recovered_checks[EVENT_TYPES][0] == migrated[EVENT_TYPES][0]
        assert "'password_change'::character varying" in migrated[EVENT_TYPES][0]
        # Whatever no migration rebuilt keeps its restored form, and nothing else differs.
        for name in migrated:
            if migrated[name][0] != recovered_checks[name][0]:
                assert name in reprinted and recovered_checks[name][0] == rebuilt[name][0], name
        print(f"restored launch transition verified: {SOURCE} -> {HEAD}; the restore reprinted {len(reprinted)} checks")
    finally:
        migration.dispose()
        observer.dispose()
        with world.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {restored}")

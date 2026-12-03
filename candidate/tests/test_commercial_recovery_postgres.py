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

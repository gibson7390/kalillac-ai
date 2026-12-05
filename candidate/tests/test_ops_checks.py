"""kalillac_ops.checks: every component check, healthy and unhealthy, with fakes (no database, no network).

The database-backed checks are exercised here against fake sessions (unreachable, slow, not permitted, wrong
revision); tests/test_ops_monitor_role_pg.py runs them on a real disposable PostgreSQL.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace

import pytest

from kalillac_ops import checks, jobs, model, recovery_status

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def stamp(delta=timedelta()):
    return model.utc_timestamp(NOW - delta)


# --- maintenance, configuration, deployment, crypto ------------------------------------------------------

def test_maintenance_marker(tmp_path):
    marker = tmp_path / "MAINTENANCE"
    environ = {"KALILLAC_MAINTENANCE_FILE": str(marker)}
    assert checks.maintenance(environ)().status == model.OK
    marker.write_text("")
    assert checks.maintenance(environ)().status == model.MAINTENANCE
    assert checks.maintenance({"KALILLAC_MAINTENANCE_FILE": "relative"})().status == model.UNSAFE
    assert checks.maintenance({})().code == "marker_not_configured"


def test_configuration_reports_missing_names_never_values():
    check = checks.configuration({"KALILLAC_A": "secret-value", "KALILLAC_B": ""}, ["KALILLAC_A", "KALILLAC_B"])
    found = check()
    assert found.status == model.UNSAFE and found.facts["missing"] == ("KALILLAC_B",)
    assert "secret-value" not in repr(found.as_dict())
    with pytest.raises(ValueError):
        checks.configuration({}, ["lower_case_name"])


@pytest.mark.parametrize("setting", checks.REFUSED_ANYWHERE)
def test_deployment_refuses_settings_that_must_never_be_present(setting):
    found = checks.deployment({"KALILLAC_DEPLOYMENT_ID": "prod-1", setting: "2"})()
    assert found.status == model.UNSAFE and setting in found.facts["settings"]


def test_deployment_identity():
    assert checks.deployment({})().code == "deployment_identity_invalid"
    good = checks.deployment({"KALILLAC_DEPLOYMENT_ID": "prod-1", "KALILLAC_RELEASE_SHA": "a" * 40})()
    assert good.status == model.OK and good.facts["release_recorded"] is True


@pytest.mark.parametrize("environ", [{"KALILLAC_ACCOUNT_KEYS": "true"}, {"KALILLAC_GOVERNED_SPACES": "on"},
                                     {"KALILLAC_CONTENT_KEYRING_FILE": "/k"}, {"KALILLAC_KEY_MAINTENANCE_ROLE": "r"}])
def test_crypto_refuses_any_encryption_activation(environ):
    found = checks.crypto(environ)()
    assert found.status == model.UNSAFE and found.code == "encryption_activation_refused"
    assert "/k" not in repr(found.as_dict())


def test_crypto_inactive_is_ok():
    assert checks.crypto({"KALILLAC_ACCOUNT_KEYS": "false"})().status == model.OK


# --- keys, files, storage -------------------------------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_key_files_by_metadata_only(tmp_path):
    key = tmp_path / "keyring"
    environ = {"KALILLAC_ACCOUNTS_ENABLED": "true", "KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE": str(key)}
    assert checks.keys(environ)().status == model.UNAVAILABLE
    key.write_bytes(b"MATERIAL-NEVER-READ")
    key.chmod(0o644)
    assert checks.keys(environ)().status == model.UNSAFE
    key.chmod(0o440)
    found = checks.keys(environ)()
    assert found.status == model.OK and "MATERIAL" not in repr(found.as_dict())
    os.link(key, tmp_path / "second-link")
    assert checks.keys(environ)().facts["problems"] == ("linked",)


def test_no_keys_required_is_disabled():
    assert checks.keys({})().status == model.DISABLED


def test_filestore(tmp_path):
    assert checks.filestore({})().status == model.DISABLED
    on = {"KALILLAC_FILES_ENABLED": "true"}
    assert checks.filestore({**on, "KALILLAC_FILES_ROOT": "rel"})().status == model.UNSAFE
    assert checks.filestore({**on, "KALILLAC_FILES_ROOT": str(tmp_path / "none")})().status == model.UNAVAILABLE
    assert checks.filestore({**on, "KALILLAC_FILES_ROOT": str(tmp_path)})().status == model.OK
    before = sorted(os.listdir(tmp_path))
    checks.filestore({**on, "KALILLAC_FILES_ROOT": str(tmp_path)})()
    assert sorted(os.listdir(tmp_path)) == before            # Nothing written.


@pytest.mark.parametrize("used,free,status", [(50, 50 << 30, "ok"), (88, 12 << 30, "degraded"),
                                              (96, 4 << 30, "unavailable"), (10, 1 << 20, "unavailable")])
def test_storage_capacity(used, free, status):
    usage = lambda path: (100, used, free)
    assert checks.storage({"files": "/srv"}, usage=usage)().status == status


def test_storage_unreadable_volume_is_unknown_not_ok():
    def usage(path):
        raise OSError("gone")
    assert checks.storage({"files": "/srv"}, usage=usage)().status == model.UNKNOWN


# --- billing configuration ------------------------------------------------------------------------------

def test_billing_names_only(tmp_path):
    assert checks.billing({})().status == model.DISABLED
    environ = {"KALILLAC_BILLING_ENABLED": "true", "KALILLAC_STRIPE_PRICE_ID": "price_x",
               "KALILLAC_STRIPE_ALLOWED_PRICE_IDS": "price_x", "KALILLAC_STRIPE_MODE": "test"}
    missing = checks.billing(environ)()
    assert missing.status == model.UNSAFE and "KALILLAC_STRIPE_SECRET_KEY" in missing.facts["missing"]
    (tmp_path / "stripe_secret_key").write_text("sk_test_never_read")
    (tmp_path / "stripe_webhook_secret").write_text("whsec_never_read")
    found = checks.billing(environ, credentials_directory=str(tmp_path))()
    assert found.status == model.OK and found.facts["mode"] == "test"
    assert "never_read" not in repr(found.as_dict())


# --- jobs, backup, recovery -----------------------------------------------------------------------------

def test_jobs(tmp_path):
    beats = jobs.Heartbeats(tmp_path)
    expected = {"billing_reconcile": 3600}
    assert checks.jobs(beats, expected, lambda: NOW)().code == "job_stale"            # Never ran.
    beats.record("billing_reconcile", "ok", NOW - timedelta(minutes=5))
    assert checks.jobs(beats, expected, lambda: NOW)().status == model.OK
    beats.record("billing_reconcile", "ok", NOW - timedelta(hours=2))
    assert checks.jobs(beats, expected, lambda: NOW)().code == "job_stale"
    beats.record("billing_reconcile", "failed", NOW)
    assert checks.jobs(beats, expected, lambda: NOW)().code == "job_failed"
    (tmp_path / "billing_reconcile.json").write_text("{torn")
    assert checks.jobs(beats, expected, lambda: NOW)().code == "job_failed"             # Unreadable is not success.


def status(**changes):
    base = dict(last_created_at=stamp(timedelta(hours=2)), last_verified_at=stamp(timedelta(hours=2)),
                failed_since_success=False, last_rehearsal_at=stamp(timedelta(days=3)),
                rehearsal_failed_since_success=False)
    return recovery_status.RecoveryStatus(**{**base, **changes})


@pytest.mark.parametrize("changes,code", [
    ({}, "backup_current"),
    ({"failed_since_success": True}, "backup_failed"),
    ({"verification_failed_since_success": True}, "backup_verification_failed"),
    ({"last_verified_at": None}, "backup_verified_missing"),
    ({"last_verified_at": stamp(timedelta(days=9))}, "backup_verified_missing"),
    ({"last_created_at": stamp(timedelta(hours=30))}, "backup_age_excessive"),
    ({"unreadable": True}, "ledger_unreadable"),
])
def test_backup(changes, code):
    check = checks.backup(lambda: status(**changes), max_age_hours=26, verify_max_age_hours=192, clock=lambda: NOW)
    assert check().code == code


def test_backup_not_configured_is_disabled():
    assert checks.backup(lambda: None, max_age_hours=26, verify_max_age_hours=192)().status == model.DISABLED


@pytest.mark.parametrize("changes,code", [
    ({}, "recovery_rehearsed"),
    ({"rehearsal_failed_since_success": True}, "recovery_rehearsal_failed"),
    ({"last_rehearsal_at": None}, "recovery_rehearsal_overdue"),
    ({"last_rehearsal_at": stamp(timedelta(days=40))}, "recovery_rehearsal_overdue"),
])
def test_recovery(changes, code):
    assert checks.recovery(lambda: status(**changes), rehearsal_max_age_days=35, clock=lambda: NOW)().code == code


def test_an_isolated_restore_alone_leaves_the_rehearsal_overdue_and_is_reported_apart():
    found = checks.recovery(lambda: status(last_rehearsal_at=None, last_restore_at=stamp(timedelta(hours=1)),
                                           restore_awaiting_qualification=True),
                            rehearsal_max_age_days=35, clock=lambda: NOW)()
    assert found.code == "recovery_rehearsal_overdue"
    assert found.facts["restore_awaiting_qualification"] is True and found.facts["last_rehearsal_at"] is None


def test_a_failed_rehearsal_stays_failed_whatever_restores_followed():
    found = checks.recovery(lambda: status(rehearsal_failed_since_success=True, last_restore_at=stamp(timedelta(0)),
                                           restore_awaiting_qualification=True),
                            rehearsal_max_age_days=35, clock=lambda: NOW)()
    assert found.code == "recovery_rehearsal_failed"


# --- pool and database (fakes) ----------------------------------------------------------------------------

class FakePool:
    def __init__(self, size, out, overflow=0, max_overflow=0):
        self._size, self._out, self._overflow, self._max_overflow = size, out, overflow, max_overflow

    def size(self):
        return self._size

    def checkedout(self):
        return self._out

    def overflow(self):
        return self._overflow


@pytest.mark.parametrize("out,code", [(1, "pool_available"), (8, "pool_near_exhaustion"), (10, "pool_exhausted")])
def test_pool_reads_counters_only(out, code):
    engine = SimpleNamespace(pool=FakePool(10, out))
    assert checks.pool(lambda: engine)().code == code
    assert checks.pool(lambda: None)().status == model.DISABLED


class FakeError(Exception):
    def __init__(self, sqlstate):
        super().__init__("password=secret host=db")
        self.orig = SimpleNamespace(sqlstate=sqlstate)


def failing_factory(sqlstate):
    @contextmanager
    def session():
        raise FakeError(sqlstate)
        yield
    return lambda: session


@pytest.mark.parametrize("sqlstate,code", [(None, "database_unreachable"), ("57014", "database_slow"),
                                           ("55P03", "database_slow")])
def test_database_failures_are_codes(sqlstate, code):
    pytest.importorskip("sqlalchemy")
    found = checks.database(failing_factory(sqlstate))()
    assert found.status == model.UNAVAILABLE and found.code == code and "secret" not in repr(found.as_dict())


def test_database_disabled():
    assert checks.database(lambda: None)().status == model.DISABLED


@pytest.mark.parametrize("sqlstate,code", [("42501", "not_permitted"), (None, "schema_unreadable")])
def test_schema_unreadable_is_unknown(sqlstate, code):
    pytest.importorskip("sqlalchemy")
    assert checks.schema(failing_factory(sqlstate), "0034_commercial_checkout_fence")().code == code


def test_finance_summary_counts_kinds_only():
    found = checks.finance_summary([{"kind": "account_near_ceiling", "account_id": "6f1c0a8e-0000-4000-8000-1234",
                                     "exposure_microusd": 123}, {"kind": "latch", "scope": "chat"},
                                    {"kind": "Not A Code"}])
    assert found == {"account_near_ceiling": 1, "latch": 1}

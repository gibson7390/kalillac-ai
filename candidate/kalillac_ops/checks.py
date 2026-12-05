"""Concrete health checks (docs/OPERATIONS_MONITORING.md, package 1).

Every check:
  * takes its dependencies as arguments (an environment mapping, a session factory, an engine, a path, a
    clock), so it is testable without a database or a real deployment;
  * reads only: no check writes to the database, the FileStore or a key file, opens a key file, or calls a
    paid provider or Stripe;
  * reports configuration by variable NAME, never by value;
  * bounds its own database work (SET LOCAL statement_timeout / lock_timeout) in addition to the runner's
    wall-clock limit.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Callable, Iterable, Mapping

from . import model
from .model import DEGRADED, DISABLED, MAINTENANCE, OK, UNAVAILABLE, UNKNOWN, UNSAFE, result

TRUE = {"1", "true", "yes", "on"}
STATEMENT_TIMEOUT_MS = 1500


def _on(environ: Mapping, name: str) -> bool:
    return environ.get(name, "").strip().lower() in TRUE


def _bounded(session):
    """Statement and lock limits for one check transaction (PostgreSQL only; SQLite has none)."""
    from sqlalchemy import text
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT_MS}ms'"))
        session.execute(text(f"SET LOCAL lock_timeout = '{STATEMENT_TIMEOUT_MS}ms'"))


def _sqlstate(error) -> str | None:
    original = getattr(error, "orig", None)
    return getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)


# --- app and maintenance --------------------------------------------------------------------------------

def app_process(started_at: float | None = None, clock: Callable[[], float] | None = None):
    """The process answers. Liveness only: classify() never treats it as health on its own."""
    import time
    clock = clock or time.monotonic

    def check():
        facts = {} if started_at is None else {"uptime_seconds": int(max(0.0, clock() - started_at))}
        return result("app", OK, "process_running", **facts)
    return check


def maintenance(environ: Mapping):
    """KALILLAC_MAINTENANCE_FILE (the launcher's marker, deploy/ops/maintenance.md): present -> maintenance."""
    def check():
        marker = environ.get("KALILLAC_MAINTENANCE_FILE", "").strip()
        if not marker:
            return result("maintenance", OK, "marker_not_configured")
        if not os.path.isabs(marker):
            return result("maintenance", UNSAFE, "marker_path_invalid")
        try:
            os.lstat(marker)
        except FileNotFoundError:
            return result("maintenance", OK, "not_in_maintenance")
        except OSError:
            return result("maintenance", UNKNOWN, "marker_unreadable")
        return result("maintenance", MAINTENANCE, "maintenance_active")
    return check


# --- database -------------------------------------------------------------------------------------------

def database(session_factory_provider: Callable):
    def check():
        factory = session_factory_provider()
        if factory is None:
            return result("database", DISABLED, "database_disabled")
        from sqlalchemy import text
        import time
        started = time.monotonic()
        try:
            with factory() as session, session.begin():
                _bounded(session)
                session.execute(text("SELECT 1")).scalar_one()
        except Exception as error:
            if _sqlstate(error) in ("57014", "55P03"):
                return result("database", UNAVAILABLE, "database_slow")
            return result("database", UNAVAILABLE, "database_unreachable")
        return result("database", OK, "database_reachable", latency_ms=int((time.monotonic() - started) * 1000))
    return check


def pool(engine_provider: Callable, component: str = "db_pool"):
    """Connection-pool occupancy, read from the pool's counters: no connection is checked out to measure it."""
    def check():
        engine = engine_provider()
        if engine is None:
            return result(component, DISABLED, "pool_not_configured")
        target = engine.pool
        try:
            size, out, overflow = int(target.size()), int(target.checkedout()), int(target.overflow())
            maximum = size + max(0, int(getattr(target, "_max_overflow", 0)))
        except Exception:
            return result(component, UNKNOWN, "pool_unreadable")
        facts = {"size": size, "checked_out": out, "overflow": max(0, overflow), "maximum": maximum}
        if maximum and out >= maximum:
            return result(component, DEGRADED, "pool_exhausted", **facts)
        if maximum and out >= max(1, int(maximum * 0.8)):
            return result(component, DEGRADED, "pool_near_exhaustion", **facts)
        return result(component, OK, "pool_available", **facts)
    return check


def schema(session_factory_provider: Callable, expected_head: str):
    """The installed revision equals this release's head. The runtime role is denied SELECT on
    alembic_version by design, so this check needs the monitoring login (deploy/ops/monitor-role.sql.template)."""
    def check():
        factory = session_factory_provider()
        if factory is None:
            return result("schema", DISABLED, "database_disabled")
        from sqlalchemy import text
        try:
            with factory() as session, session.begin():
                _bounded(session)
                rows = [row[0] for row in session.execute(text("SELECT version_num FROM kalillac.alembic_version"))]
        except Exception as error:
            if _sqlstate(error) == "42501":
                return result("schema", UNKNOWN, "not_permitted")
            return result("schema", UNKNOWN, "schema_unreadable")
        if rows == [expected_head]:
            return result("schema", OK, "schema_at_head")
        if len(rows) != 1:
            return result("schema", UNSAFE, "schema_revision_ambiguous", revisions=len(rows))
        return result("schema", UNSAFE, "schema_mismatch")
    return check


# --- configuration, deployment, crypto, keys ------------------------------------------------------------

# Settings that must never be present in a deployed service (the launcher refuses most of them itself).
REFUSED_ANYWHERE = ("WEB_CONCURRENCY", "UVICORN_WORKERS", "UVICORN_RELOAD", "KALILLAC_GOVERNED_TEST_CONTROLS",
                    "KALILLAC_GOVERNED_TRACE")
# Encryption must not be activated anywhere before the encryption chain is accepted
# (docs/ENCRYPTION_ACTIVATION_INVENTORY.md §17, gate G7). Present and true -> unsafe.
ENCRYPTION_FLAGS = ("KALILLAC_ACCOUNT_KEYS", "KALILLAC_GOVERNED_SPACES")
ENCRYPTION_SETTINGS = ("KALILLAC_CONTENT_KEYRING_FILE", "KALILLAC_CONTENT_KEYRING_SYNTHETIC",
                       "KALILLAC_KEY_MAINTENANCE_ROLE")


def configuration(environ: Mapping, required: Iterable[str]):
    required = tuple(required)
    for name in required:
        if not model.ENV_NAME.fullmatch(name):
            raise ValueError("setting name")

    def check():
        missing = tuple(name for name in required if not environ.get(name, "").strip())
        if missing:
            return result("configuration", UNSAFE, "required_settings_missing", missing=missing[:model.MAX_SEQUENCE])
        return result("configuration", OK, "required_settings_present", required=len(required))
    return check


def deployment(environ: Mapping):
    def check():
        import re
        deployment_id = environ.get("KALILLAC_DEPLOYMENT_ID", "").strip()
        refused = tuple(name for name in REFUSED_ANYWHERE if environ.get(name, "").strip())
        if refused:
            return result("deployment", UNSAFE, "unsafe_settings_present", settings=refused)
        if not deployment_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", deployment_id):
            return result("deployment", UNSAFE, "deployment_identity_invalid")
        release = environ.get("KALILLAC_RELEASE_SHA", "").strip()
        return result("deployment", OK, "deployment_identified",
                      release_recorded=bool(re.fullmatch(r"[0-9a-f]{40}", release)))
    return check


def crypto(environ: Mapping, approved: Iterable[str] = ()):
    """Encryption is off unless the owner approved a named flag (none is approved for any release yet)."""
    approved = frozenset(approved)

    def check():
        active = tuple(name for name in ENCRYPTION_FLAGS if _on(environ, name) and name not in approved)
        stray = tuple(name for name in ENCRYPTION_SETTINGS if environ.get(name, "").strip() and name not in approved)
        if active or stray:
            return result("crypto", UNSAFE, "encryption_activation_refused", settings=active + stray)
        return result("crypto", OK, "encryption_inactive")
    return check


def _protected_file(path: str):
    """(status, code) for a protected credential or key file, from lstat only: it is never opened."""
    if not path or not os.path.isabs(path):
        return UNSAFE, "path_invalid"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return UNAVAILABLE, "missing"
    except PermissionError:
        return UNKNOWN, "not_permitted"
    except OSError:
        return UNKNOWN, "unreadable"
    if not stat.S_ISREG(info.st_mode):
        return UNSAFE, "not_regular_file"
    if info.st_nlink != 1:
        return UNSAFE, "linked"
    if info.st_size <= 0:
        return UNAVAILABLE, "empty"
    if os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o037:
        return UNSAFE, "permissions_too_open"
    return OK, "present"


# (setting naming a protected file, flag that makes it required)
KEY_FILES = (("KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE", "KALILLAC_ACCOUNTS_ENABLED"),
             ("KALILLAC_V1_SERVICE_CREDENTIALS_FILE", "KALILLAC_V1_ACCOUNT_SECURITY_ENABLED"))


def keys(environ: Mapping, files=KEY_FILES):
    """Every required protected key or credential file exists with safe permissions. Key material is never read."""
    def check():
        rank = {OK: 0, UNKNOWN: 1, UNAVAILABLE: 2, UNSAFE: 3}
        worst, codes, required = OK, [], 0
        for setting, flag in files:
            if not _on(environ, flag):
                continue
            required += 1
            status, why = _protected_file(environ.get(setting, "").strip())
            if status != OK:
                codes.append(why)
            if rank[status] > rank[worst]:
                worst = status
        if required == 0:
            return result("keys", DISABLED, "no_keys_required")
        if worst == OK:
            return result("keys", OK, "keys_present", required=required)
        return result("keys", worst, "key_file_problem", required=required, problems=tuple(codes))
    return check


# --- FileStore and storage ------------------------------------------------------------------------------

def filestore(environ: Mapping):
    def check():
        if not _on(environ, "KALILLAC_FILES_ENABLED"):
            return result("filestore", DISABLED, "files_disabled")
        root = environ.get("KALILLAC_FILES_ROOT", "").strip()
        if not root or not os.path.isabs(root):
            return result("filestore", UNSAFE, "files_root_invalid")
        try:
            info = os.lstat(root)
        except FileNotFoundError:
            return result("filestore", UNAVAILABLE, "files_root_missing")
        except OSError:
            return result("filestore", UNKNOWN, "files_root_unreadable")
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return result("filestore", UNSAFE, "files_root_not_directory")
        if not os.access(root, os.W_OK | os.X_OK):
            return result("filestore", UNAVAILABLE, "files_root_not_writable")
        return result("filestore", OK, "files_root_available")
    return check


def storage(paths: Mapping[str, str], *, low_ratio: float = 0.85, exhausted_ratio: float = 0.95,
            minimum_free_bytes: int = 1 << 30, usage: Callable = shutil.disk_usage):
    """Capacity of each named volume (name is a code such as `files` or `database`). Degraded at
    low_ratio, unavailable at exhausted_ratio or below minimum_free_bytes."""
    for name in paths:
        model.code(name)

    def check():
        worst, facts = OK, {}
        for name, path in sorted(paths.items()):
            if not path:
                continue
            try:
                total, used, free = usage(path)
            except OSError:
                facts[f"{name}_status"] = "unreadable"
                worst = UNKNOWN if worst == OK else worst
                continue
            ratio = used / total if total else 1.0
            facts[f"{name}_used_ratio"] = round(ratio, 4)
            facts[f"{name}_free_bytes"] = int(free)
            if ratio >= exhausted_ratio or free < minimum_free_bytes:
                worst = UNAVAILABLE
            elif ratio >= low_ratio and worst in (OK, UNKNOWN):
                worst = DEGRADED
        if not facts:
            return result("storage", DISABLED, "no_volumes_configured")
        codes = {OK: "capacity_available", DEGRADED: "capacity_low", UNAVAILABLE: "capacity_exhausted",
                 UNKNOWN: "capacity_unreadable"}
        return result("storage", worst, codes[worst], **facts)
    return check


ENCRYPTED_PATH = re.compile(r"/[A-Za-z0-9._/-]*")


def encryption_at_rest(volumes: Mapping[str, str], verifier: str, *, timeout: float = 10.0, run=None):
    """Whether every named volume (name: a code such as `database` or `files`; value: an absolute path on
    it) is on a dm-crypt mapping, as deploy/release/volumecheck.py establishes from the kernel's own mount
    and block-device tables (docs/LAUNCH_ENCRYPTION_BOUNDARY.md). This is volume (at-rest) encryption, not
    per-customer record encryption.

    `ok` only when the verifier exits 0, prints VOLUMES_ENCRYPTED last and one ENCRYPTED line for every
    path; `unsafe` only when it exits 3 with VOLUMES_NOT_ENCRYPTED; anything else is `unknown`. A volume
    is never reported encrypted on any other evidence."""
    for name, path in volumes.items():
        model.code(name)
        if not ENCRYPTED_PATH.fullmatch(path):
            raise ValueError("encrypted volume path")
    if len(set(volumes.values())) != len(volumes):
        raise ValueError("encrypted volume paths must differ")
    run = run or subprocess.run

    def check():
        if not volumes:
            return result("encryption", DISABLED, "encryption_paths_not_configured")
        names = {path: name for name, path in volumes.items()}
        try:
            done = run([sys.executable, "-I", "-B", verifier, *names], capture_output=True, text=True,
                       timeout=timeout, check=False)
            lines = [line.split() for line in done.stdout.splitlines() if line.strip()]
            code = done.returncode
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError, AttributeError, TypeError, ValueError):
            return result("encryption", UNKNOWN, "encryption_unverifiable")
        per_path = {}
        for parts in lines[:-1]:
            if len(parts) >= 2 and parts[0] in ("ENCRYPTED", "NOT_ENCRYPTED") and parts[1] in names:
                per_path.setdefault(parts[1], set()).add(parts[0])
        final = lines[-1] if lines else []
        encrypted = sorted(names[p] for p, seen in per_path.items() if seen == {"ENCRYPTED"})
        exposed = sorted(names[p] for p, seen in per_path.items() if "NOT_ENCRYPTED" in seen)
        if code == 0 and final == ["VOLUMES_ENCRYPTED"] and set(per_path) == set(names) and not exposed:
            return result("encryption", OK, "volumes_encrypted", encrypted=tuple(encrypted))
        if code == 3 and final == ["VOLUMES_NOT_ENCRYPTED"] and exposed:
            return result("encryption", UNSAFE, "volumes_not_encrypted", not_encrypted=tuple(exposed),
                          encrypted=tuple(encrypted))
        return result("encryption", UNKNOWN, "encryption_unverifiable")
    return check


# --- billing and finance --------------------------------------------------------------------------------

BILLING_REQUIRED = ("KALILLAC_STRIPE_SECRET_KEY", "KALILLAC_STRIPE_WEBHOOK_SECRET", "KALILLAC_STRIPE_PRICE_ID",
                    "KALILLAC_STRIPE_ALLOWED_PRICE_IDS", "KALILLAC_STRIPE_MODE")


def billing(environ: Mapping, credentials_directory: str | None = None):
    """Billing configured: every required setting is present (by name; secrets may come from systemd
    credentials instead). The Stripe mode is reported; nothing contacts Stripe."""
    def check():
        if not _on(environ, "KALILLAC_BILLING_ENABLED"):
            return result("billing", DISABLED, "billing_disabled")
        credentials = credentials_directory or environ.get("CREDENTIALS_DIRECTORY", "")
        missing = []
        for name in BILLING_REQUIRED:
            if environ.get(name, "").strip():
                continue
            credential = {"KALILLAC_STRIPE_SECRET_KEY": "stripe_secret_key",
                          "KALILLAC_STRIPE_WEBHOOK_SECRET": "stripe_webhook_secret"}.get(name)
            if credential and credentials and os.path.isfile(os.path.join(credentials, credential)):
                continue
            missing.append(name)
        if missing:
            return result("billing", UNSAFE, "billing_settings_missing", missing=tuple(missing))
        mode = environ.get("KALILLAC_STRIPE_MODE", "").strip().lower()
        if mode not in ("test", "live"):
            return result("billing", UNSAFE, "billing_mode_invalid")
        return result("billing", OK, "billing_configured", mode=mode)
    return check


def finance_summary(anomalies: list) -> dict:
    """Counts by kind from kalillac_ops.finance_view.anomalies: never an account (that module reads no account
    id at all), an amount or a date (an operator reads those through the existing finance report)."""
    counts: dict[str, int] = {}
    for item in anomalies:
        kind = item.get("kind")
        if isinstance(kind, str) and model.CODE.fullmatch(kind):
            counts[kind] = counts.get(kind, 0) + 1
    return counts


FINANCE_FAILURES = ("latch", "ledger_drift", "overrun")
FINANCE_CONCERNS = ("stale_reservation", "scope_near_ceiling", "provider_near_ceiling", "account_near_ceiling",
                    "configuration")


def finance(session_factory_provider: Callable, limits_provider: Callable | None = None,
            clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
    """The financial safeguards, from the ledger reconciliation without account identifiers
    (kalillac_ops.finance_view.anomalies, finding F-3) in one REPEATABLE READ, READ ONLY snapshot. Ledger drift or an overrun: unsafe (exposure is not what the ledger
    says); a latch or the spending hold: degraded (paid calls are being refused, by design)."""
    def check():
        factory = session_factory_provider()
        if factory is None:
            return result("finance", DISABLED, "database_disabled")
        from kalillac_db.repositories import finance_admin
        from . import finance_view
        limits = None
        if limits_provider is not None:
            try:
                limits = limits_provider()
            except Exception:
                limits = None
        try:
            with factory() as session, session.begin():
                finance_admin.read_snapshot(session)
                _bounded(session)
                found = finance_view.anomalies(session, clock(), limits)
        except Exception as error:
            if _sqlstate(error) == "42501":
                return result("finance", UNKNOWN, "not_permitted")
            return result("finance", UNKNOWN, "finance_unreadable")
        counts = finance_summary(found)
        facts = {f"{kind}_count": counts.get(kind, 0) for kind in FINANCE_FAILURES + FINANCE_CONCERNS}
        facts["spending_hold"] = counts.get("spending_hold", 0) > 0
        if counts.get("ledger_drift") or counts.get("overrun"):
            return result("finance", UNSAFE, "financial_safeguard_failure", **facts)
        if counts.get("latch") or facts["spending_hold"]:
            return result("finance", DEGRADED, "spending_restricted", **facts)
        if any(counts.get(kind) for kind in FINANCE_CONCERNS):
            return result("finance", DEGRADED, "provider_cost_anomaly", **facts)
        return result("finance", OK, "safeguards_nominal", **facts)
    return check


# --- background jobs, backup and recovery ----------------------------------------------------------------

def jobs(heartbeats, expected: Mapping[str, int], clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
    """Each expected job (name -> maximum age in seconds) recorded a recent successful run
    (kalillac_ops.jobs.Heartbeats)."""
    for name in expected:
        model.code(name)

    def check():
        if not expected:
            return result("jobs", DISABLED, "no_jobs_expected")
        now = clock()
        stale, failed, missing = [], [], []
        for name, max_age in sorted(expected.items()):
            beat = heartbeats.read(name)
            if beat is None:
                missing.append(name)
            elif beat.outcome != "ok":
                failed.append(name)
            elif now - beat.finished_at > timedelta(seconds=max_age):
                stale.append(name)
        facts = {"failed": tuple(failed), "stale": tuple(stale), "missing": tuple(missing)}
        if failed:
            return result("jobs", DEGRADED, "job_failed", **facts)
        if stale or missing:
            return result("jobs", DEGRADED, "job_stale", **facts)
        return result("jobs", OK, "jobs_current", **facts)
    return check


def backup(status_provider: Callable, *, max_age_hours: int, verify_max_age_hours: int,
           clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
    """From the recovery outcome ledger (kalillac_ops.recovery_status): the newest point, the newest
    point whose contents were verified, and any failure after the last success."""
    def check():
        status = status_provider()
        if status is None:
            return result("backup", DISABLED, "backup_monitoring_not_configured")
        now = clock()
        facts = {"last_created_at": status.last_created_at, "last_verified_at": status.last_verified_at,
                 "failed_since_success": status.failed_since_success,
                 "verification_failed": status.verification_failed_since_success}
        if status.unreadable:
            return result("backup", UNKNOWN, "ledger_unreadable", **facts)
        if status.failed_since_success:
            return result("backup", UNAVAILABLE, "backup_failed", **facts)
        if status.verification_failed_since_success:
            return result("backup", UNAVAILABLE, "backup_verification_failed", **facts)
        if status.last_verified_at is None:
            return result("backup", UNAVAILABLE, "backup_verified_missing", **facts)
        verified = model.parse_timestamp(status.last_verified_at)
        created = model.parse_timestamp(status.last_created_at) if status.last_created_at else verified
        if now - verified > timedelta(hours=verify_max_age_hours):
            return result("backup", UNAVAILABLE, "backup_verified_missing", **facts)
        if now - created > timedelta(hours=max_age_hours):
            return result("backup", DEGRADED, "backup_age_excessive", **facts)
        return result("backup", OK, "backup_current", **facts)
    return check


def recovery(status_provider: Callable, *, rehearsal_max_age_days: int,
             clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
    def check():
        status = status_provider()
        if status is None:
            return result("recovery", DISABLED, "recovery_monitoring_not_configured")
        # Only a QUALIFIED rehearsal satisfies or clears anything; an isolated restore is reported apart.
        facts = {"last_rehearsal_at": status.last_rehearsal_at,
                 "rehearsal_failed": status.rehearsal_failed_since_success,
                 "last_restore_at": getattr(status, "last_restore_at", None),
                 "restore_awaiting_qualification": getattr(status, "restore_awaiting_qualification", False)}
        if status.unreadable:
            return result("recovery", UNKNOWN, "ledger_unreadable", **facts)
        if status.rehearsal_failed_since_success:
            return result("recovery", UNAVAILABLE, "recovery_rehearsal_failed", **facts)
        if status.last_rehearsal_at is None:
            return result("recovery", DEGRADED, "recovery_rehearsal_overdue", **facts)
        if clock() - model.parse_timestamp(status.last_rehearsal_at) > timedelta(days=rehearsal_max_age_days):
            return result("recovery", DEGRADED, "recovery_rehearsal_overdue", **facts)
        return result("recovery", OK, "recovery_rehearsed", **facts)
    return check

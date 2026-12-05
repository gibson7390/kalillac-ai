"""One monitoring run (tools/ops_check.py): collect, classify, alert, record (docs/OPERATIONS_MONITORING.md).

Sources, all read-only:
  * the application, from outside: GET /api/health on its loopback address (2 s timeout);
  * the application, from inside: the metrics snapshot it writes (kalillac_ops.metrics.SnapshotWriter), which
    carries request counts, pool occupancy, its release identity and its in-process readiness checks
    (configuration, deployment, crypto, keys, FileStore, maintenance). ops_check never reads the
    application's environment or credential files;
  * the database, through the monitoring login only (kalillac_ops.monitor_role), after verifying that login
    is exactly as specified; an over-privileged login is refused and nothing is collected with it;
  * host storage, job heartbeats, and the recovery outcome ledger (kalillac_ops.recovery_status).

Every check runs under kalillac_ops.health.run_checks (each bounded, the whole run bounded). The run then
evaluates the alert rules (kalillac_ops.alerts), emits events, writes latest-report.json for the owner API
and records its own heartbeat. A second concurrent run is refused (lock), never queued.

Settings (every error names the setting, never its value):
  KALILLAC_OPS_STATE_DIR                    required, absolute: monitoring's private state directory (alert
                                            state, outbox, events, recovery ledger, report)
  KALILLAC_OPS_APP_SNAPSHOT_DIR             absolute: where the application writes its snapshot and its jobs
                                            their heartbeats, when monitoring runs as its own user (finding
                                            F-1: the application cannot then write monitoring's state).
                                            Default: KALILLAC_OPS_STATE_DIR (one shared user, as before)
  KALILLAC_OPS_APP_URL                      required: http://127.0.0.1:<port> or http://[::1]:<port>
  KALILLAC_OPS_DATABASE_URL                 the monitoring login's URL (or the credential file
                                            kalillac_ops_database_url in $CREDENTIALS_DIRECTORY); absent:
                                            database checks report `disabled` (and an alert-worthy unknown
                                            for schema), never a fallback to another login
  KALILLAC_OPS_EXPECTED_HEAD                the schema revision this release expects (default: the head of
                                            this checkout's migrations)
  KALILLAC_OPS_VOLUMES                      name=/path,... volumes to watch (default: state directory)
  KALILLAC_OPS_ENCRYPTED_VOLUMES            name=/path,... volumes that must be on dm-crypt (component
                                            `encryption`, by deploy/release/volumecheck.py); unset: disabled
  KALILLAC_OPS_EXPECTED_JOBS                name=max_age_seconds,... (ops_check records its own heartbeat
                                            "ops_check"; its freshness shows as the report's age)
  KALILLAC_OPS_BACKUP_MONITORING            on (default) | off
  KALILLAC_OPS_BACKUP_MAX_AGE_HOURS         default 26
  KALILLAC_OPS_BACKUP_VERIFY_MAX_AGE_HOURS  default 192
  KALILLAC_OPS_REHEARSAL_MAX_AGE_DAYS       default 35
  KALILLAC_OPS_ERROR_RATIO_PERCENT          default 5;  KALILLAC_OPS_ERROR_MINIMUM_REQUESTS default 50
  KALILLAC_OPS_MAX_NOTIFICATIONS_PER_HOUR   default 6
  KALILLAC_OPS_EVENT_MAX_BYTES / _EVENT_KEEP / _EVENT_MAX_AGE_DAYS   defaults 1048576 / 5 / 30
  KALILLAC_OPS_SNAPSHOT_MAX_AGE_SECONDS     default 120
  KALILLAC_OPS_FORBIDDEN_ROLES              roles the monitoring login must not belong to (plus defaults)
All defaults are proposals awaiting owner approval (docs/OPERATIONS_MONITORING.md, owner decisions).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
from typing import Callable, Mapping
from urllib.parse import urlsplit

from . import alerts, checks, health, jobs, metrics, model, monitor_role, recovery_status, storefile
from .events import DEPLOYMENT, SHA, EventLog, new_id

REPORT_NAME = "latest-report.json"
# The release checkout's own verifier (a full checkout: candidate/ and deploy/ side by side).
VOLUMECHECK = Path(__file__).resolve().parents[2] / "deploy" / "release" / "volumecheck.py"
EVENTS_NAME = "events.jsonl"
LEDGER_NAME = "recovery-ledger.jsonl"
HEARTBEATS = "heartbeats"
OUTBOX = "outbox"
OUTBOX_FALLBACK = "outbox-fallback"
RUN_LOCK = "ops-check.lock"
DATABASE_URL_CREDENTIAL = "kalillac_ops_database_url"
OWN_JOB = "ops_check"
# Jobs run by the monitoring user itself (their heartbeats are in monitoring's own directory).
MONITORING_JOBS = (OWN_JOB, "alert_forward")
RUN_BUDGET_SECONDS = 15.0
PER_CHECK_SECONDS = 5.0
ADMIN_WINDOW_HOURS = 24
# Components the application reports from inside; ops_check's own results for the same component combine
# with them to the worse of the two.
APP_REPORTED = ("configuration", "deployment", "crypto", "keys", "filestore", "maintenance", "db_pool",
                "billing_pool", "billing", "storage", "database")
RANK = {model.OK: 0, model.DISABLED: 0, model.DEGRADED: 1, model.UNKNOWN: 2, model.UNAVAILABLE: 3,
        model.MAINTENANCE: 4, model.UNSAFE: 5}


class OpsConfigurationError(RuntimeError):
    pass


class _Secret(str):
    def __repr__(self):
        return "<redacted>"


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    app_url: str
    database_url: _Secret | None = field(repr=False)
    expected_head: str | None
    volumes: Mapping[str, str]
    expected_jobs: Mapping[str, int]
    backup_monitoring: bool = True
    backup_max_age_hours: int = 26
    verify_max_age_hours: int = 192
    rehearsal_max_age_days: int = 35
    error_ratio: float = 0.05
    minimum_requests: int = 50
    max_notifications_per_hour: int = 6
    event_max_bytes: int = 1 << 20
    event_keep: int = 5
    event_max_age_days: int = 30
    snapshot_max_age_seconds: int = 120
    forbidden_roles: tuple = ()
    app_snapshot_dir: Path | None = None
    encrypted_volumes: Mapping[str, str] = field(default_factory=dict)

    @property
    def app_dir(self) -> Path:
        return self.app_snapshot_dir or self.state_dir


def _int(environ, name, default, low, high) -> int:
    raw = (environ.get(name, "") or "").strip()
    if not raw:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise OpsConfigurationError(f"{name} must be a whole number from {low} to {high}.")
    return int(raw)


def _pairs(environ, name, value_check) -> dict:
    found = {}
    for item in (environ.get(name, "") or "").split(","):
        item = item.strip()
        if not item:
            continue
        key, sep, value = item.partition("=")
        if not sep or not model.CODE.fullmatch(key.strip()) or not value_check(value.strip()):
            raise OpsConfigurationError(f"{name} must be name=value pairs.")
        found[key.strip()] = value.strip()
    return found


def loopback_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        return (parts.scheme == "http" and parts.port is not None and not parts.path.strip("/")
                and not parts.query and not parts.username and ipaddress.ip_address(host).is_loopback)
    except ValueError:
        return False


def migrations_head(versions_dir: Path) -> str | None:
    """The single head of a migrations directory (a revision no other revision names as its parent)."""
    revision_re = re.compile(r"^revision(?:\s*:[^=]+)?\s*=\s*[\"']([^\"']+)[\"']", re.M)
    down_re = re.compile(r"^down_revision(?:\s*:[^=]+)?\s*=\s*(.+)$", re.M)
    revisions, parents = set(), set()
    try:
        files = sorted(versions_dir.glob("*.py"))
    except OSError:
        return None
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        found = revision_re.search(text)
        if not found:
            continue
        revisions.add(found.group(1))
        down = down_re.search(text)
        if down:
            parents.update(re.findall(r"[\"']([^\"']+)[\"']", down.group(1)))
    heads = revisions - parents
    return heads.pop() if len(heads) == 1 else None


def load_settings(environ: Mapping, *, migrations_dir: Path | None = None) -> Settings:
    state = (environ.get("KALILLAC_OPS_STATE_DIR", "") or "").strip()
    if not state or not os.path.isabs(state):
        raise OpsConfigurationError("KALILLAC_OPS_STATE_DIR must be an absolute path.")
    app_url = (environ.get("KALILLAC_OPS_APP_URL", "") or "").strip().rstrip("/")
    if not loopback_url(app_url):
        raise OpsConfigurationError("KALILLAC_OPS_APP_URL must be http://<loopback address>:<port>.")
    url = ""
    credentials = environ.get("CREDENTIALS_DIRECTORY")
    if credentials:
        try:
            url = (Path(credentials) / DATABASE_URL_CREDENTIAL).read_text(encoding="utf-8").strip()
        except OSError:
            url = ""
    url = url or (environ.get("KALILLAC_OPS_DATABASE_URL", "") or "").strip()
    if url and not url.startswith("postgresql+psycopg://"):
        raise OpsConfigurationError("KALILLAC_OPS_DATABASE_URL must be a postgresql+psycopg:// URL.")
    if url and url == (environ.get("KALILLAC_DATABASE_URL", "") or "").strip():
        raise OpsConfigurationError("KALILLAC_OPS_DATABASE_URL must not be the application's login.")
    app_dir = (environ.get("KALILLAC_OPS_APP_SNAPSHOT_DIR", "") or "").strip()
    if app_dir and not os.path.isabs(app_dir):
        raise OpsConfigurationError("KALILLAC_OPS_APP_SNAPSHOT_DIR must be an absolute path.")
    if app_dir and os.path.normpath(app_dir) == os.path.normpath(state):
        app_dir = ""
    head = (environ.get("KALILLAC_OPS_EXPECTED_HEAD", "") or "").strip()
    if head and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", head):
        raise OpsConfigurationError("KALILLAC_OPS_EXPECTED_HEAD is not a revision id.")
    if not head and migrations_dir is not None:
        head = migrations_head(migrations_dir) or ""
    volumes = _pairs(environ, "KALILLAC_OPS_VOLUMES", os.path.isabs) or {"state": state}
    encrypted = _pairs(environ, "KALILLAC_OPS_ENCRYPTED_VOLUMES", checks.ENCRYPTED_PATH.fullmatch)
    if len(set(encrypted.values())) != len(encrypted):
        raise OpsConfigurationError("KALILLAC_OPS_ENCRYPTED_VOLUMES must name each path once.")
    expected = {k: int(v) for k, v in _pairs(environ, "KALILLAC_OPS_EXPECTED_JOBS",
                                              lambda v: v.isdigit() and 60 <= int(v) <= 90 * 86400).items()}
    backup = (environ.get("KALILLAC_OPS_BACKUP_MONITORING", "") or "on").strip().lower()
    if backup not in ("on", "off"):
        raise OpsConfigurationError("KALILLAC_OPS_BACKUP_MONITORING must be on or off.")
    return Settings(
        state_dir=Path(state), app_url=app_url, database_url=_Secret(url) if url else None,
        expected_head=head or None, volumes=volumes, expected_jobs=expected, backup_monitoring=backup == "on",
        backup_max_age_hours=_int(environ, "KALILLAC_OPS_BACKUP_MAX_AGE_HOURS", 26, 1, 24 * 31),
        verify_max_age_hours=_int(environ, "KALILLAC_OPS_BACKUP_VERIFY_MAX_AGE_HOURS", 192, 1, 24 * 93),
        rehearsal_max_age_days=_int(environ, "KALILLAC_OPS_REHEARSAL_MAX_AGE_DAYS", 35, 1, 366),
        error_ratio=_int(environ, "KALILLAC_OPS_ERROR_RATIO_PERCENT", 5, 1, 100) / 100,
        minimum_requests=_int(environ, "KALILLAC_OPS_ERROR_MINIMUM_REQUESTS", 50, 1, 1_000_000),
        max_notifications_per_hour=_int(environ, "KALILLAC_OPS_MAX_NOTIFICATIONS_PER_HOUR", 6, 1, 60),
        event_max_bytes=_int(environ, "KALILLAC_OPS_EVENT_MAX_BYTES", 1 << 20, 4096, 64 << 20),
        event_keep=_int(environ, "KALILLAC_OPS_EVENT_KEEP", 5, 1, 50),
        event_max_age_days=_int(environ, "KALILLAC_OPS_EVENT_MAX_AGE_DAYS", 30, 1, 3650),
        snapshot_max_age_seconds=_int(environ, "KALILLAC_OPS_SNAPSHOT_MAX_AGE_SECONDS", 120, 30, 3600),
        forbidden_roles=monitor_role.forbidden_roles(environ), app_snapshot_dir=Path(app_dir) if app_dir else None,
        encrypted_volumes=encrypted)


# --- sources ------------------------------------------------------------------------------------------

def probe_health(app_url: str, *, timeout: float = 2.0, opener: Callable | None = None):
    """GET /api/health on loopback: the release tooling's exact body {"status": "ok"} is the only success."""
    import urllib.error
    import urllib.request

    def check():
        request = urllib.request.Request(app_url + "/api/health", method="GET")
        try:
            with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
                status, body = response.status, response.read(256)
        except urllib.error.HTTPError as error:
            return model.result("app", model.UNAVAILABLE, "health_endpoint_error", http_status=int(error.code))
        except Exception:
            return model.result("app", model.UNAVAILABLE, "health_endpoint_unreachable")
        try:
            ok = status == 200 and json.loads(body) == {"status": "ok"}
        except ValueError:
            ok = False
        if not ok:
            return model.result("app", model.UNAVAILABLE, "health_endpoint_unexpected", http_status=int(status))
        return model.result("app", model.OK, "health_endpoint_ok")
    return check


def read_snapshot(path: Path, now: datetime, max_age_seconds: int):
    """(snapshot or None, monitoring result) from the application's metrics snapshot."""
    try:
        snapshot = storefile.read_json(path)
    except storefile.StateError:
        return None, model.result("monitoring", model.UNKNOWN, "app_snapshot_unreadable")
    if snapshot is None:
        return None, model.result("monitoring", model.DISABLED, "app_snapshot_absent")
    if not isinstance(snapshot, dict) or snapshot.get("format") != 1:
        return None, model.result("monitoring", model.UNKNOWN, "app_snapshot_invalid")
    try:
        age = (now - model.parse_timestamp(snapshot.get("written_at"))).total_seconds()
    except (TypeError, ValueError):
        return None, model.result("monitoring", model.UNKNOWN, "app_snapshot_invalid")
    if age > max_age_seconds:
        return snapshot, model.result("monitoring", model.DEGRADED, "app_snapshot_stale", age_seconds=int(age))
    return snapshot, model.result("monitoring", model.OK, "app_snapshot_current", age_seconds=int(max(0, age)))


SPENDING_CONTROL_KEYS = ("financial_safeguards", "provider_attempt_ceilings", "account_attempt_limits")
SPENDING_CONTROL_VALUES = ("enforced", "off")
SPENDING_EVIDENCE = ("current", "stale", "absent", "unreadable", "invalid", "not_published", "unidentified")
SNAPSHOT_CLOCK_SKEW_SECONDS = 60


def spending_evidence(snapshot: Mapping | None, snapshot_result, now: datetime, release, deployment) -> dict:
    """The serving process's own spending controls (kalillac_ops.integration.spending_controls), as the owner
    dashboard may rely on them: "current" only from a current snapshot that names its release and deployment and
    holds exactly the known values. Anything else is a fixed code and no control value at all."""
    if snapshot is None:
        return {"evidence": {"app_snapshot_absent": "absent",
                             "app_snapshot_unreadable": "unreadable"}.get(snapshot_result.code, "invalid")}
    if snapshot_result.code != "app_snapshot_current":
        return {"evidence": "stale"}
    written = snapshot.get("written_at")
    try:
        if (now - model.parse_timestamp(written)).total_seconds() < -SNAPSHOT_CLOCK_SKEW_SECONDS:
            return {"evidence": "invalid"}
    except (TypeError, ValueError):
        return {"evidence": "invalid"}
    controls = snapshot.get("spending_controls")
    if not isinstance(controls, dict):
        return {"evidence": "not_published"}
    if set(controls) != set(SPENDING_CONTROL_KEYS) or any(
            controls[key] not in SPENDING_CONTROL_VALUES for key in SPENDING_CONTROL_KEYS):
        return {"evidence": "invalid"}
    if release is None or deployment is None:
        return {"evidence": "unidentified"}
    return {"evidence": "current", "written_at": written, "release": release, "deployment": deployment,
            **{key: controls[key] for key in SPENDING_CONTROL_KEYS}}


def app_components(snapshot: Mapping | None) -> list:
    """The application's in-process check results from its snapshot, re-validated; invalid ones dropped."""
    readiness = (snapshot or {}).get("readiness")
    if not isinstance(readiness, dict):
        return []
    found = []
    for item in readiness.get("components", []) or []:
        try:
            if item["component"] not in APP_REPORTED:
                continue
            facts = {k: tuple(v) if isinstance(v, list) else v for k, v in dict(item.get("facts") or {}).items()}
            found.append(model.CheckResult(item["component"], item["status"], item["code"], facts,
                                           int(item.get("duration_ms", 0))))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return found


def worst_by_component(results) -> dict:
    worst = {}
    for item in results:
        if item.component not in worst or RANK[item.status] > RANK[worst[item.component].status]:
            worst[item.component] = item
    return worst


# --- the run ------------------------------------------------------------------------------------------

@dataclass
class RunResult:
    report: dict
    outcome: alerts.Outcome | None


class RunBusy(Exception):
    pass


def _fixed(name, component, status, code_):
    return health.Check(name, component, lambda: model.result(component, status, code_))


def _database_checks(settings: Settings, engine_factory: Callable, clock):
    """(checks, extra results, admin activity) through the monitoring login only.

    The login is verified first (bounded: connect timeout 3 s, statement and lock timeouts). Over-privileged:
    `monitoring` unsafe, and only the connectivity probe (SELECT 1, reads nothing) runs with it. Not verifiable
    because the database cannot be reached: that is a database problem, not a configuration one, so the
    connectivity probe reports it and `monitoring` is only degraded."""
    if settings.database_url is None:
        return ([_fixed("database", "database", model.DISABLED, "monitoring_login_not_configured"),
                 _fixed("schema", "schema", model.UNKNOWN, "monitoring_login_not_configured")],
                [], {"unavailable": "monitoring_login_not_configured"})
    try:
        engine = engine_factory(str(settings.database_url))
        from sqlalchemy.orm import sessionmaker
        factory = sessionmaker(bind=engine)
    except Exception:
        return ([_fixed("database", "database", model.UNKNOWN, "monitoring_login_unusable"),
                 _fixed("schema", "schema", model.UNKNOWN, "monitoring_login_unusable")],
                [model.result("monitoring", model.DEGRADED, "monitoring_login_unusable")],
                {"unavailable": "monitoring_login_unusable"})
    connectivity = health.Check("database", "database", checks.database(lambda: factory))
    try:
        with factory() as session, session.begin():
            checks._bounded(session)
            problems = monitor_role.verify(session, settings.forbidden_roles)
    except Exception:
        return ([connectivity, _fixed("schema", "schema", model.UNKNOWN, "monitoring_login_unverified")],
                [model.result("monitoring", model.DEGRADED, "monitoring_login_unverified")],
                {"unavailable": "monitoring_login_unverified"})
    if problems:
        return ([connectivity, _fixed("schema", "schema", model.UNKNOWN, "monitoring_login_refused")],
                [model.result("monitoring", model.UNSAFE, "monitoring_login_refused",
                              problems=tuple(problems)[:model.MAX_SEQUENCE])],
                {"unavailable": "monitoring_login_refused"})
    activity = {"unavailable": "not_readable"}
    try:
        with factory() as session, session.begin():
            checks._bounded(session)
            since = clock() - timedelta(hours=ADMIN_WINDOW_HOURS)
            activity = {"window_hours": ADMIN_WINDOW_HOURS, "by_action": monitor_role.admin_activity(session, since)}
    except Exception as error:
        activity = {"unavailable": "not_permitted" if checks._sqlstate(error) == "42501" else "not_readable"}
    found = [connectivity, health.Check("finance", "finance", checks.finance(lambda: factory, _limits, clock))]
    if settings.expected_head:
        found.append(health.Check("schema", "schema", checks.schema(lambda: factory, settings.expected_head)))
    else:
        found.append(_fixed("schema", "schema", model.UNKNOWN, "expected_head_unknown"))
    return found, [model.result("monitoring", model.OK, "monitoring_login_verified")], activity


def _limits():
    """The finance ceilings from this process's environment, or None (anomalies then reports
    `configuration`). Nothing here is required for monitoring."""
    from kalillac_finance.limits import load_limits
    return load_limits(os.environ, RuntimeError)


def _default_engine(url: str):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    return create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 3,
                                                                "application_name": "kalillac_ops_check"})


class _AppJobs:
    """Heartbeats of the application's jobs from its directory; monitoring's own jobs from its private one."""

    def __init__(self, app_directory: Path, own: jobs.Heartbeats):
        self.app, self.own = jobs.Heartbeats(app_directory), own

    def read(self, job: str):
        return (self.own if job in MONITORING_JOBS else self.app).read(job)


def run(settings: Settings, *, clock: Callable[[], datetime] | None = None, engine_factory: Callable | None = None,
        probe: Callable | None = None, channel=None) -> RunResult:
    clock = clock or (lambda: datetime.now(timezone.utc))
    state_dir = settings.state_dir
    if not state_dir.is_dir() or state_dir.is_symlink():
        raise OpsConfigurationError("KALILLAC_OPS_STATE_DIR does not name a directory.")
    for name in (HEARTBEATS, OUTBOX, OUTBOX_FALLBACK):
        path = state_dir / name
        if path.is_symlink():
            raise OpsConfigurationError("KALILLAC_OPS_STATE_DIR contains a link.")
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        with alerts.exclusive(state_dir / RUN_LOCK):
            return _run_locked(settings, clock, engine_factory or _default_engine, probe, channel)
    except alerts.AlertStateBusy:
        raise RunBusy() from None


def _run_locked(settings: Settings, clock, engine_factory, probe, channel) -> RunResult:
    state_dir = settings.state_dir
    now = clock()
    correlation = new_id()
    beats = jobs.Heartbeats(state_dir / HEARTBEATS)
    job_beats = beats if settings.app_snapshot_dir is None else _AppJobs(settings.app_dir / HEARTBEATS, beats)
    snapshot, snapshot_result = read_snapshot(settings.app_dir / metrics.SNAPSHOT_NAME, now,
                                              settings.snapshot_max_age_seconds)
    identity = dict((snapshot or {}).get("identity") or {})
    deployment, release = identity.get("deployment"), identity.get("release")
    deployment = deployment if isinstance(deployment, str) and DEPLOYMENT.fullmatch(deployment) else None
    release = release if isinstance(release, str) and SHA.fullmatch(release) else None
    events = EventLog(state_dir / EVENTS_NAME, max_bytes=settings.event_max_bytes, keep=settings.event_keep,
                      max_age_days=settings.event_max_age_days, deployment=deployment, release=release)
    ledger = state_dir / LEDGER_NAME if settings.backup_monitoring else None
    status = (lambda: recovery_status.read_status(ledger))
    database_checks, login_results, activity = _database_checks(settings, engine_factory, clock)
    run_list = [health.Check("app", "app", probe or probe_health(settings.app_url)),
                *database_checks,
                health.Check("storage_host", "storage", checks.storage(settings.volumes)),
                health.Check("encryption", "encryption",
                             checks.encryption_at_rest(settings.encrypted_volumes, str(VOLUMECHECK))),
                health.Check("jobs", "jobs", checks.jobs(job_beats, settings.expected_jobs, clock)),
                health.Check("backup", "backup", checks.backup(status, max_age_hours=settings.backup_max_age_hours,
                                                               verify_max_age_hours=settings.verify_max_age_hours,
                                                               clock=clock)),
                health.Check("recovery", "recovery",
                             checks.recovery(status, rehearsal_max_age_days=settings.rehearsal_max_age_days,
                                             clock=clock))]
    report = health.run_checks(run_list, budget=RUN_BUDGET_SECONDS, per_check=PER_CHECK_SECONDS)
    results = list(report.results) + app_components(snapshot) + [snapshot_result] + login_results
    overall, ready = health.classify(results)
    combined = worst_by_component(results)

    def observation_for(state):
        previous = state.get("previous") or {}
        numbers = {"requests": 0, "server_error_ratio": 0.0}
        if snapshot is not None:
            numbers = metrics.error_ratio(previous.get("metrics"), snapshot)
            previous["metrics"] = {"started_at": snapshot.get("started_at"), "requests": snapshot.get("requests", [])}
        changes = []
        before = previous.get("statuses") or {}
        for name, item in combined.items():
            if before.get(name) not in (None, item.status):
                changes.append((name, before.get(name), item))
        previous["statuses"] = {name: item.status for name, item in combined.items()}
        state["previous"] = previous
        for name, old, item in changes:
            severity = "critical" if item.status in (model.UNSAFE, model.UNAVAILABLE) else "warning" \
                if item.status in (model.DEGRADED, model.UNKNOWN, model.MAINTENANCE) else "info"
            _safe_emit(events, "component_status_changed", severity, name, item.code, correlation=correlation,
                       facts={"previous": old if old in model.STATUSES else "unknown", "current": item.status})
        return alerts.Observation(combined, numbers)

    evaluator = alerts.Evaluator(state_dir, channel=channel or alerts.FileOutbox(state_dir / OUTBOX),
                                 fallback=alerts.FileOutbox(state_dir / OUTBOX_FALLBACK), events=events,
                                 deployment=deployment, max_notifications_per_hour=settings.max_notifications_per_hour,
                                 clock=clock, rules=alerts.default_rules(error_ratio=settings.error_ratio,
                                                                         minimum_requests=settings.minimum_requests))
    outcome = evaluator.evaluate(observation_for)
    document = {"format": 1, "checked_at": model.utc_timestamp(now), "overall": overall, "ready": ready,
                "components": [item.as_dict() for item in results],
                "identity": {"release": release, "deployment": deployment},
                "spending_controls": spending_evidence(snapshot, snapshot_result, now, release, deployment),
                "admin_activity": activity, "active_alerts": outcome.active, "correlation": correlation}
    storefile.write_json(state_dir / REPORT_NAME, document)
    _safe_emit(events, "ops_check_completed", "info", "monitoring", "run_completed", correlation=correlation,
               facts={"overall": overall, "active_alerts": len(outcome.active)})
    try:
        events.prune()
    except OSError:
        pass
    beats.record(OWN_JOB, "ok", now)
    return RunResult(document, outcome)


def _safe_emit(events: EventLog, *args, **kwargs) -> None:
    try:
        events.emit(*args, **kwargs)
    except Exception:
        pass

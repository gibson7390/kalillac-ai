"""The one hook into the public application (docs/OPERATIONS_MONITORING.md, "Application integration").

    KALILLAC_OPS_METRICS_ENABLED     on: kalillac_ops.metrics.MetricsMiddleware wraps the whole application
                                     (outermost) and a snapshot is written to <state dir>/metrics-snapshot.json
    KALILLAC_OPS_READINESS_ENABLED   on: GET /api/ready answers {"status": <overall>} only:
                                     200 for ready or degraded, 503 for not_ready, maintenance or unsafe
    KALILLAC_OPS_STATE_DIR           absolute path of a private directory (required by metrics)
    KALILLAC_OPS_SNAPSHOT_SECONDS    snapshot interval, 5..300 (default 15)
    KALILLAC_OPS_SNAPSHOT_GROUP_READABLE  on: the snapshot is written 0640 instead of 0600, for a separate
                                     monitoring user in the directory's group (setgid 2750; finding F-1,
                                     docs/OPERATIONS_MONITORING.md, "Monitoring user"). Default off.

Both flags are off by default; then nothing is installed and the application is byte-for-byte the same.
An invalid value stops startup (fail closed), like every other Kalillac flag.

Deliberately untouched: GET /api/health (the release tooling compares its exact body), every chat, search,
model, prompt, streaming, retry and response path. The middleware forwards every ASGI message unchanged.
/api/ready runs only in-process checks that need no extra privilege (the runtime role cannot read
alembic_version, and the finance and backup checks belong to the operator's ops_check with its own login);
its result is cached for 5 s so unauthenticated probes cannot multiply checks or database connections.
"""
from __future__ import annotations

import os
import time
from typing import Mapping

from . import checks, health, metrics
from .serving_controls import spending_controls

TRUE = {"1", "true", "yes", "on"}
FALSE = {"", "0", "false", "no", "off"}
READY_STATUS = {"ready": 200, "degraded": 200}


class OpsConfigurationError(RuntimeError):
    pass


def flag(environ: Mapping, name: str) -> bool:
    value = environ.get(name, "").strip().lower()
    if value in TRUE:
        return True
    if value in FALSE:
        return False
    raise OpsConfigurationError(f"{name} must be on or off.")


def state_directory(environ: Mapping, *, required: bool) -> str | None:
    value = environ.get("KALILLAC_OPS_STATE_DIR", "").strip()
    if not value:
        if required:
            raise OpsConfigurationError("KALILLAC_OPS_STATE_DIR is required by KALILLAC_OPS_METRICS_ENABLED.")
        return None
    if not os.path.isabs(value):
        raise OpsConfigurationError("KALILLAC_OPS_STATE_DIR must be an absolute path.")
    return value


def snapshot_interval(environ: Mapping) -> float:
    value = environ.get("KALILLAC_OPS_SNAPSHOT_SECONDS", "").strip() or "15"
    if not value.isdigit() or not 5 <= int(value) <= 300:
        raise OpsConfigurationError("KALILLAC_OPS_SNAPSHOT_SECONDS must be 5..300.")
    return float(value)


def _billing_engine():
    """The billing pool's engine if billing has already created it; never creates it for monitoring."""
    from kalillac_db import engine as engine_module
    created = getattr(engine_module, "_BILLING", None)
    return created[0] if created else None


def identity(environ: Mapping) -> dict:
    """The release and deployment this process runs, when they are well formed (else null)."""
    import re
    release = environ.get("KALILLAC_RELEASE_SHA", "").strip()
    deployment = environ.get("KALILLAC_DEPLOYMENT_ID", "").strip()
    return {"release": release if re.fullmatch(r"[0-9a-f]{40}", release) else None,
            "deployment": deployment if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", deployment) else None}


def readiness_checks(environ: Mapping, started_at: float) -> list:
    from kalillac_db.engine import get_engine, get_session_factory
    volumes = {}
    if environ.get("KALILLAC_FILES_ROOT", "").strip():
        volumes["files"] = environ["KALILLAC_FILES_ROOT"].strip()
    if environ.get("KALILLAC_OPS_STATE_DIR", "").strip():
        volumes["state"] = environ["KALILLAC_OPS_STATE_DIR"].strip()
    return [
        health.Check("app", "app", checks.app_process(started_at)),
        health.Check("maintenance", "maintenance", checks.maintenance(environ)),
        health.Check("deployment", "deployment", checks.deployment(environ)),
        health.Check("crypto", "crypto", checks.crypto(environ)),
        health.Check("keys", "keys", checks.keys(environ)),
        health.Check("filestore", "filestore", checks.filestore(environ)),
        health.Check("storage", "storage", checks.storage(volumes)),
        health.Check("database", "database", checks.database(get_session_factory)),
        health.Check("db_pool", "db_pool", checks.pool(get_engine, "db_pool")),
        health.Check("billing_pool", "billing_pool", checks.pool(_billing_engine, "billing_pool")),
        health.Check("billing", "billing", checks.billing(environ)),
    ]


def install(api, environ: Mapping | None = None):
    """Install what the flags ask for. Returns a description of what was installed (for tests)."""
    environ = os.environ if environ is None else environ
    metrics_on = flag(environ, "KALILLAC_OPS_METRICS_ENABLED")
    ready_on = flag(environ, "KALILLAC_OPS_READINESS_ENABLED")
    installed = {"metrics": False, "readiness": False}
    if not (metrics_on or ready_on):
        return installed
    started_at = time.monotonic()
    # One cache for the route and the snapshot: at most one round of in-process checks per 5 s in total.
    cached = health.CachedReadiness(lambda: health.run_checks(readiness_checks(environ, started_at)))
    if ready_on:
        from fastapi.responses import JSONResponse

        def ready():
            report = cached.get()
            return JSONResponse(report.public(), status_code=READY_STATUS.get(report.overall, 503),
                                headers={"Cache-Control": "no-store"})
        # A plain (sync) endpoint: Starlette runs it in its thread pool, never on the event loop.
        api.add_api_route("/api/ready", ready, methods=["GET"], include_in_schema=False)
        installed["readiness"] = True
    if metrics_on:
        directory = state_directory(environ, required=True)
        interval = snapshot_interval(environ)
        mode = 0o640 if flag(environ, "KALILLAC_OPS_SNAPSHOT_GROUP_READABLE") else 0o600
        from kalillac_db.engine import get_engine
        writer = metrics.SnapshotWriter(os.path.join(directory, metrics.SNAPSHOT_NAME), interval=interval,
                                        pools={"db_pool": get_engine, "billing_pool": _billing_engine},
                                        readiness=cached.get, identity=identity(environ), mode=mode,
                                        controls=spending_controls)
        # Added last, so it is the outermost middleware and also observes requests other middleware refuse.
        api.add_middleware(metrics.MetricsMiddleware)

        async def _start_snapshots():
            writer.start()

        async def _stop_snapshots():
            writer.stop()
        api.add_event_handler("startup", _start_snapshots)
        api.add_event_handler("shutdown", _stop_snapshots)
        installed["metrics"] = True
    return installed

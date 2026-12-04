"""One monitoring run, for a systemd timer (deploy/ops/kalillac-ops-check.*.template). Read-only everywhere.

    python tools/ops_check.py run [--json]        collect, classify, alert, write latest-report.json
    python tools/ops_check.py verify-role         verify the monitoring login only (kalillac_ops.monitor_role)

Settings: kalillac_ops/collect.py (module docstring). Output: one line `overall=<state> active_alerts=<n>`
(or, with --json, the run's report document: codes, counts, booleans and timestamps only). Never a URL,
credential, path or exception text.

Exit codes: 0 the run completed (whatever the service's health: health is reported, not exit-coded),
1 the run failed (recorded as a failed ops_check heartbeat and an ops_check_failed event when possible),
2 refused (configuration), 3 another run holds the lock (nothing was done), 4 verify-role found problems.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_BUSY, EXIT_ROLE = 0, 1, 2, 3, 4
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def _record_failure(settings) -> None:
    from kalillac_ops import collect, jobs
    from kalillac_ops.events import EventLog
    try:
        jobs.Heartbeats(settings.state_dir / collect.HEARTBEATS).record(collect.OWN_JOB, "failed")
        EventLog(settings.state_dir / collect.EVENTS_NAME, max_bytes=settings.event_max_bytes,
                 keep=settings.event_keep).emit("ops_check_failed", "warning", "monitoring", "run_failed")
    except Exception:
        pass


def verify_role(settings) -> int:
    from kalillac_ops import checks, collect, monitor_role
    if settings.database_url is None:
        print("refused: KALILLAC_OPS_DATABASE_URL is not configured", file=sys.stderr)
        return EXIT_REFUSED
    engine = collect._default_engine(str(settings.database_url))
    try:
        with engine.connect() as connection:
            from sqlalchemy.orm import Session
            with Session(bind=connection) as session, session.begin():
                checks._bounded(session)
                problems = monitor_role.verify(session, settings.forbidden_roles)
    except Exception:
        print("failed: monitoring login unverifiable", file=sys.stderr)
        return EXIT_FAILED
    finally:
        engine.dispose()
    print("monitoring_login=" + ("ok" if not problems else "refused problems=" + ",".join(problems)))
    return EXIT_OK if not problems else EXIT_ROLE


def main(argv=None, environ=os.environ) -> int:
    from kalillac_ops import collect
    parser = argparse.ArgumentParser(prog="ops_check")
    parser.add_argument("command", choices=("run", "verify-role"))
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args(argv)
    try:
        settings = collect.load_settings(environ, migrations_dir=MIGRATIONS)
    except collect.OpsConfigurationError as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    if options.command == "verify-role":
        return verify_role(settings)
    try:
        result = collect.run(settings)
    except collect.RunBusy:
        print("busy: another ops_check run holds the lock", file=sys.stderr)
        return EXIT_BUSY
    except collect.OpsConfigurationError as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as error:
        _record_failure(settings)
        print(f"failed: {type(error).__name__}", file=sys.stderr)
        return EXIT_FAILED
    if options.json:
        print(json.dumps(result.report, sort_keys=True))
    else:
        print(f"overall={result.report['overall']} active_alerts={len(result.report['active_alerts'])}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

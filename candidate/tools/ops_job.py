"""Run a scheduled job and record its heartbeat (kalillac_ops.jobs), without changing the job.

    python tools/ops_job.py --job billing_reconcile -- python tools/billing_reconcile_all.py ...

The command runs with this process's environment, its standard streams untouched, and its exit status is
returned unchanged. Afterwards `<KALILLAC_OPS_STATE_DIR>/heartbeats/<job>.json` records only: the job name,
the outcome (ok for exit 0, interrupted for a signal, failed otherwise) and the time. checks.jobs reports a
failed or overdue job, and the alert rule billing_reconciliation_failure watches `billing_reconcile`.

A heartbeat that cannot be written never changes the job's own exit status (it is reported on stderr;
the missing heartbeat is itself detected as an overdue job).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None, environ=os.environ, runner=subprocess.call) -> int:
    from kalillac_ops import collect, jobs, model
    parser = argparse.ArgumentParser(prog="ops_job")
    parser.add_argument("--job", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    command = options.command[1:] if options.command[:1] == ["--"] else options.command
    if not command:
        print("refused: no command", file=sys.stderr)
        return 2
    try:
        model.code(options.job)
    except model.UnsafeValue:
        print("refused: --job must be a code", file=sys.stderr)
        return 2
    state = (environ.get("KALILLAC_OPS_STATE_DIR", "") or "").strip()
    readable = (environ.get("KALILLAC_OPS_SNAPSHOT_GROUP_READABLE", "") or "").strip().lower() in ("1", "true",
                                                                                               "yes", "on")
    status = runner(command)
    outcome = "ok" if status == 0 else "interrupted" if status < 0 else "failed"
    if state and os.path.isabs(state):
        try:
            directory = Path(state) / collect.HEARTBEATS
            directory.mkdir(mode=0o750 if readable else 0o700, exist_ok=True)
            jobs.Heartbeats(directory, mode=0o640 if readable else 0o600).record(options.job, outcome)
        except Exception:
            print("warning: heartbeat not recorded", file=sys.stderr)
    else:
        print("warning: KALILLAC_OPS_STATE_DIR not set; heartbeat not recorded", file=sys.stderr)
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

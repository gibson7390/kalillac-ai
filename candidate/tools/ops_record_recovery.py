"""Record one outcome line of the disaster-recovery tool for monitoring (kalillac_ops.recovery_status).

    python deploy/recovery/recovery.py create ... | python tools/ops_record_recovery.py create
    python deploy/recovery/recovery.py inspect ... | python tools/ops_record_recovery.py inspect
    python deploy/recovery/recovery.py restore ... | python tools/ops_record_recovery.py restore

Reads standard input (at most 64 KiB) and keeps, from the LAST JSON line, only its operation, fixed status
code, the time it was recorded and the point's creation time, in <KALILLAC_OPS_STATE_DIR>/recovery-ledger.jsonl.
Every input line is passed through to standard output unchanged, so the operator still sees the tool's
own result. The recovery tool itself is not imported, run or changed by this command.

Exit codes: 0 recorded, 2 refused (configuration, or a line that is not a known outcome: nothing recorded),
1 failed (the ledger could not be written). With no outcome line at all (the recovery tool died before
printing one), an `interrupted` outcome is recorded, so a silent failure still counts as a failure.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
MAX_INPUT = 65536


def main(argv=None, environ=os.environ, stdin=None, stdout=None) -> int:
    from kalillac_ops import collect, recovery_status, storefile
    from kalillac_ops.events import EventLog
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    parser = argparse.ArgumentParser(prog="ops_record_recovery")
    parser.add_argument("operation", choices=recovery_status.OPERATIONS)
    options = parser.parse_args(argv)
    state = (environ.get("KALILLAC_OPS_STATE_DIR", "") or "").strip()
    if not state or not os.path.isabs(state) or not os.path.isdir(state):
        print("refused: KALILLAC_OPS_STATE_DIR must name an existing absolute directory", file=sys.stderr)
        return EXIT_REFUSED
    data = stdin.read(MAX_INPUT + 1)
    stdout.write(data[:MAX_INPUT])
    if len(data) > MAX_INPUT:
        print("refused: input too long", file=sys.stderr)
        return EXIT_REFUSED
    lines = [line for line in data.splitlines() if line.strip().startswith("{")]
    line = lines[-1] if lines else json.dumps({"status": "interrupted"})
    ledger = Path(state) / collect.LEDGER_NAME
    events = EventLog(Path(state) / collect.EVENTS_NAME)
    try:
        entry = recovery_status.record(ledger, options.operation, line)
    except recovery_status.RecordRefused as refused:
        try:
            events.emit("recovery_outcome_refused", "warning", "backup", "outcome_line_refused",
                        facts={"reason": str(refused)})
        except Exception:
            pass
        print(f"refused: {refused}", file=sys.stderr)
        return EXIT_REFUSED
    except (OSError, storefile.StateError):
        print("failed: ledger not writable", file=sys.stderr)
        return EXIT_FAILED
    component = "recovery" if options.operation == "restore" else "backup"
    severity = "warning" if entry["status"] in recovery_status.FAILURES else "info"
    try:
        events.emit("recovery_outcome_recorded", severity, component, entry["status"],
                    facts={"operation": options.operation})
    except Exception:
        pass
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

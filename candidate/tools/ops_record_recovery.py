"""Record one outcome line of the disaster-recovery tool for monitoring (kalillac_ops.recovery_status).

    ... recovery.py create ...  | python tools/ops_record_recovery.py create  --collection C --allowed-signers S
    ... recovery.py inspect ... | python tools/ops_record_recovery.py inspect --collection C --allowed-signers S
                                      --attested-at T --attestation SIG --operator-signers O
                                      --expect-system-id I --expect-database D --expect-maintenance-id M
                                      [--expect-deployment L]
    ... recovery.py restore ... | python tools/ops_record_recovery.py restore (same options as inspect)
    ... restorecheck.py ...     | python tools/ops_record_recovery.py qualify (same options as inspect)

A success counts only with evidence (kalillac_ops.recovery_attest, finding F-2): the point it names must be
complete and signed by the backup producer in collection C (verified with the DR allowed-signers file S), and
its signed creation time is what is recorded. Verification, restore and qualification successes also need the
recovery operator's attestation SIG: `ssh-keygen -Y sign -n kalillac-recovery-outcome` with the operator's key over the
four lines "kalillac-recovery-outcome v1", the operation, T and the exact last JSON line (joined by newlines,
no trailing newline), with T (UTC, %Y-%m-%dT%H:%M:%SZ) within 15 minutes of recording, verified against O
(principal kalillac-recovery-operator). A success without that evidence is refused (exit 2) and recorded
nowhere, so it cannot clear a missing-backup alert.

Reads standard input (at most 64 KiB) and keeps, from the LAST JSON line, only its operation, fixed status
code, the time it was recorded and the point's creation time, in <KALILLAC_OPS_STATE_DIR>/recovery-ledger.jsonl.
Every input line is passed through to standard output unchanged, so the operator still sees the tool's
own result. The recovery tool itself is not imported, run or changed by this command.

A `contents_verified` success also needs its deployment and fence binding: the line must name the cluster
(source_system_id), database (source_database), deployment and maintenance id the point was taken under, and they
must equal --expect-system-id, --expect-database, --expect-maintenance-id (and --expect-deployment when given): the
values the window verified with recoverycheck.py. Without the expectations, or with a line that lacks or differs
from them, the success is refused. A `backup_created` is recorded, but monitoring credits it only once a bound
`contents_verified` of the same point is recorded (kalillac_ops.recovery_status).

`restore` records isolated restore completion only, bound to its point and target (the DR tool's line names both).
A recovery rehearsal counts as successful only through `qualify`: restorecheck.py's outcome line
`{"status": "restore_qualified", "point": ..., "target": <restored database>}` for exactly the point AND target of
an attested restore recorded before. Points and targets are matched by identity (one-way digests in the ledger),
never by time. `restore_refused` is a failed rehearsal.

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


def evidence_for(options, line, *, now, verify):
    """The evidence for a success line, or EvidenceRefused / RecordRefused."""
    from kalillac_ops import recovery_attest, recovery_status
    value = recovery_status.parse_line(options.operation, line)
    if value["status"] != recovery_status.SUCCESS[options.operation]:
        return None
    if not options.collection or not options.allowed_signers:
        raise recovery_attest.EvidenceRefused("point_evidence_missing")
    point = value.get("point")
    created = recovery_attest.point_created_at(options.collection, point, options.allowed_signers, verify=verify)
    bound, binding = False, None
    if options.operation == "inspect":
        bound = recovery_status.check_binding(value, recovery_status.Expected(
            system_id=options.expect_system_id, database=options.expect_database,
            maintenance_id=options.expect_maintenance_id, deployment=options.expect_deployment))
    elif options.operation in ("restore", "qualify"):
        binding = recovery_status.target_binding(options.operation, point, value.get("target"))
    attested = None
    if options.operation in recovery_status.ATTESTED:
        attested = recovery_attest.attested(options.operation, line, options.attested_at, options.attestation,
                                            options.operator_signers, now=now, verify=verify)
    return recovery_status.Evidence(point_created_at=created, attested_at=attested,
                                    point_ref=recovery_status.point_reference(point), bound=bound, binding=binding)


def main(argv=None, environ=os.environ, stdin=None, stdout=None, *, clock=None, verify=None) -> int:
    from datetime import datetime, timezone
    from kalillac_ops import collect, recovery_attest, recovery_status, storefile
    from kalillac_ops.events import EventLog
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    parser = argparse.ArgumentParser(prog="ops_record_recovery")
    parser.add_argument("operation", choices=recovery_status.OPERATIONS)
    parser.add_argument("--collection")
    parser.add_argument("--allowed-signers")
    parser.add_argument("--attested-at")
    parser.add_argument("--attestation")
    parser.add_argument("--operator-signers")
    parser.add_argument("--expect-system-id")
    parser.add_argument("--expect-database")
    parser.add_argument("--expect-maintenance-id")
    parser.add_argument("--expect-deployment")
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
        evidence = evidence_for(options, line, now=now, verify=verify or recovery_attest.ssh_verify)
        entry = recovery_status.record(ledger, options.operation, line, evidence=evidence, now=now)
    except (recovery_status.RecordRefused, recovery_attest.EvidenceRefused) as refused:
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
    component = "recovery" if options.operation in ("restore", "qualify") else "backup"
    severity = "warning" if entry["status"] in recovery_status.failures(options.operation) else "info"
    try:
        events.emit("recovery_outcome_recorded", severity, component, entry["status"],
                    facts={"operation": options.operation})
    except Exception:
        pass
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Backup and recovery evidence for monitoring, from the disaster-recovery tool's own outcome lines.

Interface boundary (docs/OPERATIONS_MONITORING.md, "Backup and recovery"): the disaster-recovery package
(deploy/recovery/recovery.py, checkpoint 0255f64, under independent review) prints exactly one JSON line per
command, `{"status": <fixed code>, ...}`. This module does not import, run or depend on that code. An
operator (or the backup timer) pipes that line into tools/ops_record_recovery.py, which keeps an allowlisted
subset here:

    {"operation": create|inspect|restore|qualify, "status": <code>, "recorded_at": <UTC>,
     "point_created_at": <UTC|null>,
     "attested_at": <UTC|null>, "evidence": true|false}

A SUCCESS is recorded only with evidence (kalillac_ops.recovery_attest, finding F-2): the point's signed manifest
supplies `point_created_at`, and verification and restore successes also need the recovery operator's recent
attestation (`attested_at`). A success line without that evidence is refused: it cannot clear a missing-backup
alert or make an old backup look new. Failures need no evidence (a forged failure can only raise an alert).

No point id, path, key, revision, configuration name, signature or reason text is kept. Monitoring then derives:
  * last_created_at       the signed creation time of the newest point whose backup succeeded;
  * last_verified_at      the signed creation time of the newest point whose CONTENTS were verified (decryption,
                          keys, files: `contents_verified`; `ciphertext_verified` alone does not count);
  * failed_since_success  a backup failed after the last successful one;
  * last_restore_at       the attestation time of the newest isolated restore (`restored_isolated_review_required`).
                          A restore is data recovery only: it never satisfies the rehearsal requirement and never
                          clears a failed rehearsal (correction 10);
  * last_rehearsal_at / rehearsal_failed_since_success  for QUALIFIED recovery rehearsals only: a `qualify` success
                          (`restore_qualified`, the outcome line deploy/release/restorecheck.py prints, naming its
                          point) with the point's signed evidence and the recovery operator's attestation, recorded
                          after an attested restore of the SAME point (matched by the point's signed creation time).
                          A restore or qualification failure since the last qualified rehearsal is a failed
                          rehearsal; only a later qualified rehearsal clears it;
  * restore_awaiting_qualification  an isolated restore newer than the last qualified rehearsal.
Ledger entries written before evidence was required (no "evidence": true) count as failures of nothing and
successes of nothing: they are ignored for freshness.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

from . import model, storefile

OPERATIONS = ("create", "inspect", "restore", "qualify")
# The disaster-recovery tool's fixed statuses (deploy/recovery/recovery.py emit()), and restorecheck.py's outcome.
SUCCESS = {"create": "backup_created", "inspect": "contents_verified",
           "restore": "restored_isolated_review_required", "qualify": "restore_qualified"}
# Successes that need the operator's attestation in addition to the signed point.
ATTESTED = ("inspect", "restore", "qualify")
FAILURES = ("incomplete_backup", "refused", "interrupted", "failed")
# Failures only a qualification can report (restorecheck.py refused the restored environment).
OPERATION_FAILURES = {"qualify": ("restore_refused",)}
NEUTRAL = ("dry_run", "ciphertext_verified", "target_registered", "retention_plan")
LEDGER_MAX_BYTES = 256 * 1024
LEDGER_KEEP = 3


class RecordRefused(Exception):
    pass


@dataclass(frozen=True)
class Evidence:
    """What tools/ops_record_recovery.py proved about a success line (kalillac_ops.recovery_attest)."""
    point_created_at: str | None = None
    attested_at: str | None = None


def parse_line(operation: str, line: str) -> dict:
    if operation not in OPERATIONS:
        raise RecordRefused("operation")
    if len(line) > 65536:
        raise RecordRefused("line_too_long")
    try:
        value = json.loads(line)
    except ValueError:
        raise RecordRefused("not_json") from None
    if not isinstance(value, dict):
        raise RecordRefused("not_object")
    if value.get("status") not in (SUCCESS[operation], *failures(operation), *NEUTRAL):
        raise RecordRefused("status_unknown")
    return value


def failures(operation: str) -> tuple:
    return FAILURES + OPERATION_FAILURES.get(operation, ())


def record(ledger, operation: str, line: str, *, evidence: Evidence | None = None,
           now: datetime | None = None) -> dict:
    """Validate one outcome line of the disaster-recovery tool and append its allowlisted summary."""
    status = parse_line(operation, line)["status"]
    point_created = attested = None
    if status == SUCCESS[operation]:
        evidence = evidence or Evidence()
        point_created = evidence.point_created_at
        if not (isinstance(point_created, str) and model.TIMESTAMP.fullmatch(point_created)):
            raise RecordRefused("success_without_signed_point")
        if operation in ATTESTED:
            attested = evidence.attested_at
            if not (isinstance(attested, str) and model.TIMESTAMP.fullmatch(attested)):
                raise RecordRefused("success_without_attestation")
    entry = {"operation": operation, "status": status, "recorded_at": model.utc_timestamp(now),
             "point_created_at": point_created, "attested_at": attested, "evidence": point_created is not None}
    storefile.append_line(ledger, entry, max_bytes=LEDGER_MAX_BYTES, keep=LEDGER_KEEP)
    return entry


@dataclass(frozen=True)
class RecoveryStatus:
    last_created_at: str | None
    last_verified_at: str | None
    failed_since_success: bool
    last_rehearsal_at: str | None
    rehearsal_failed_since_success: bool
    unreadable: bool = False
    verification_failed_since_success: bool = False
    last_restore_at: str | None = None
    restore_awaiting_qualification: bool = False


def _stamp(value):
    return value if isinstance(value, str) and model.TIMESTAMP.fullmatch(value) else None


def read_status(ledger) -> RecoveryStatus | None:
    """None when no ledger is configured; unreadable=True when the ledger cannot be read safely."""
    if ledger is None:
        return None
    path = Path(ledger)
    try:
        records = []
        for index in range(LEDGER_KEEP, 0, -1):
            records += storefile.read_lines(path.with_name(f"{path.name}.{index}"))
        records += storefile.read_lines(path)
    except (OSError, storefile.StateError):
        return RecoveryStatus(None, None, False, None, False, unreadable=True)
    last_created = last_verified = last_rehearsal = last_restore = None
    create_failed = rehearsal_failed = verify_failed = False
    restored_points = set()          # signed creation times of points restored in isolation (attested)
    for item in records:
        operation, status, at = item.get("operation"), item.get("status"), _stamp(item.get("recorded_at"))
        if operation not in OPERATIONS or at is None:
            continue
        point, attested = _stamp(item.get("point_created_at")), _stamp(item.get("attested_at"))
        success = status == SUCCESS[operation] and item.get("evidence") is True and point is not None
        failed = status in failures(operation)
        if operation == "create":
            if success:
                create_failed = False
                if last_created is None or point > last_created:
                    last_created = point
            elif failed:
                create_failed = True
        elif operation == "inspect":
            if success and attested is not None:
                verify_failed = False
                if last_verified is None or point > last_verified:
                    last_verified = point
            elif failed:
                verify_failed = True
        elif operation == "restore":
            # Isolated restore completion: recorded, never a rehearsal, never clears a failed one.
            if success and attested is not None:
                restored_points.add(point)
                if last_restore is None or attested > last_restore:
                    last_restore = attested
            elif failed:
                rehearsal_failed = True
        elif operation == "qualify":
            # Only an attested qualification of a point restored (and attested) earlier counts.
            if success and attested is not None and point in restored_points:
                rehearsal_failed = False
                if last_rehearsal is None or attested > last_rehearsal:
                    last_rehearsal = attested
            elif failed:
                rehearsal_failed = True      # restorecheck refused, or the qualification was interrupted
            # A qualification of a point with no attested restore recorded counts for nothing either way.
    awaiting = last_restore is not None and (last_rehearsal is None or last_restore > last_rehearsal)
    return RecoveryStatus(last_created, last_verified, create_failed, last_rehearsal, rehearsal_failed,
                          verification_failed_since_success=verify_failed, last_restore_at=last_restore,
                          restore_awaiting_qualification=awaiting)

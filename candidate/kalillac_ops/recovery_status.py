"""Backup and recovery evidence for monitoring, from the disaster-recovery tool's own outcome lines.

Interface boundary (docs/OPERATIONS_MONITORING.md, "Backup and recovery"): the disaster-recovery package
(deploy/recovery/recovery.py, checkpoint 0255f64, under independent review) prints exactly one JSON line per
command, `{"status": <fixed code>, ...}`. This module does not import, run or depend on that code. An
operator (or the backup timer) pipes that line into tools/ops_record_recovery.py, which keeps an allowlisted
subset here:

    {"operation": create|inspect|restore, "status": <code>, "recorded_at": <UTC>, "point_created_at": <UTC|null>}

No point id, path, key, revision, configuration name or reason text is kept. Monitoring then derives:
  * last_created_at       when the newest successful backup was recorded;
  * last_verified_at      creation time of the newest point whose CONTENTS were verified (decryption, keys,
                          files: `contents_verified`; `ciphertext_verified` alone does not count);
  * failed_since_success  a backup failed after the last successful one;
  * last_rehearsal_at / rehearsal_failed_since_success  for isolated restore rehearsals.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from . import model, storefile

OPERATIONS = ("create", "inspect", "restore")
# The disaster-recovery tool's fixed statuses (deploy/recovery/recovery.py emit()).
SUCCESS = {"create": "backup_created", "inspect": "contents_verified",
           "restore": "restored_isolated_review_required"}
FAILURES = ("incomplete_backup", "refused", "interrupted", "failed")
NEUTRAL = ("dry_run", "ciphertext_verified", "target_registered", "retention_plan")
LEDGER_MAX_BYTES = 256 * 1024
LEDGER_KEEP = 3


class RecordRefused(Exception):
    pass


def record(ledger, operation: str, line: str, *, now=None) -> dict:
    """Validate one outcome line of the disaster-recovery tool and append its allowlisted summary."""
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
    status = value.get("status")
    if status not in (SUCCESS[operation], *FAILURES, *NEUTRAL):
        raise RecordRefused("status_unknown")
    created = value.get("created_at")
    if created is not None and not (isinstance(created, str) and model.TIMESTAMP.fullmatch(created)):
        created = None
    entry = {"operation": operation, "status": status, "recorded_at": model.utc_timestamp(now),
             "point_created_at": created}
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
    last_created = last_verified = last_rehearsal = None
    create_failed = rehearsal_failed = verify_failed = False
    for item in records:
        operation, status, at = item.get("operation"), item.get("status"), item.get("recorded_at")
        if operation not in OPERATIONS or not isinstance(at, str) or not model.TIMESTAMP.fullmatch(at):
            continue
        if operation == "create":
            if status == SUCCESS["create"]:
                last_created, create_failed = at, False
            elif status in FAILURES:
                create_failed = True
        elif operation == "inspect" and status == SUCCESS["inspect"]:
            point = item.get("point_created_at")
            point = point if isinstance(point, str) and model.TIMESTAMP.fullmatch(point) else at
            verify_failed = False
            if last_verified is None or point > last_verified:
                last_verified = point
        elif operation == "inspect" and status in FAILURES:
            verify_failed = True
        elif operation == "restore":
            if status == SUCCESS["restore"]:
                last_rehearsal, rehearsal_failed = at, False
            elif status in FAILURES:
                rehearsal_failed = True
    return RecoveryStatus(last_created, last_verified, create_failed, last_rehearsal, rehearsal_failed,
                          verification_failed_since_success=verify_failed)

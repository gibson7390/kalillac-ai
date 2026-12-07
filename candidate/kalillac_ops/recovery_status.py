"""Backup and recovery evidence for monitoring, from the disaster-recovery tool's own outcome lines.

Interface boundary (docs/OPERATIONS_MONITORING.md, "Backup and recovery"): the disaster-recovery package
(deploy/recovery/recovery.py, checkpoint 0255f64, under independent review) prints exactly one JSON line per
command, `{"status": <fixed code>, ...}`. This module does not import, run or depend on that code. An
operator (or the backup timer) pipes that line into tools/ops_record_recovery.py, which keeps an allowlisted
subset here:

    {"operation": create|inspect|restore|qualify, "status": <code>, "recorded_at": <UTC>,
     "point_created_at": <UTC|null>,
     "attested_at": <UTC|null>, "evidence": true|false,
     "point_ref": <digest|null>, "bound": true|false, "binding": <digest|null>}

A SUCCESS is recorded only with evidence (kalillac_ops.recovery_attest, finding F-2): the point's signed manifest
supplies `point_created_at`, and verification and restore successes also need the recovery operator's recent
attestation (`attested_at`). A success line without that evidence is refused: it cannot clear a missing-backup
alert or make an old backup look new. Failures need no evidence (a forged failure can only raise an alert).

No point id, path, key, revision, configuration name, signature or reason text is kept. Successes are bound by
IDENTITY, never by time: `point_ref` is a one-way digest of the point id, and `binding` a one-way digest of the
point id with the restore target's database (restore and qualify), so two points created in the same second, or
one point restored into two targets, are never confused, while the ledger still holds no identifier.

A `contents_verified` success counts only `bound`: its (attested) line names the cluster, database, deployment and
maintenance id the point was taken under, and the recorder compared them with the expected values it was given
(the ones the window verified with recoverycheck.py). Monitoring then derives:
  * last_created_at       the signed creation time of the newest point whose backup succeeded AND whose binding was
                          then verified (a bound `contents_verified` of the same point): a `backup_created` alone
                          is credited with nothing, not even clearing an earlier failure;
  * last_verified_at      the signed creation time of the newest point whose CONTENTS were verified (decryption,
                          keys, files: `contents_verified`, bound; `ciphertext_verified` alone does not count);
  * failed_since_success  a backup failed after the last successful one. Only FRESH success evidence clears a
                          failure: a credited point never credited before, whose signed creation time is not older
                          than the newest credited point AND strictly later than the latest failure's recorded time
                          (evidence delivered late, of a point created before the failure, clears nothing; equal
                          times are ambiguous and clear nothing). A replayed backup_created (a point already credited, or an
                          older one) is still credited for freshness, which takes the newest signed time anyway,
                          but clears nothing;
  * last_restore_at       the attestation time of the newest isolated restore (`restored_isolated_review_required`).
                          A restore is data recovery only: it never satisfies the rehearsal requirement and never
                          clears a failed rehearsal (correction 10);
  * last_rehearsal_at / rehearsal_failed_since_success  for QUALIFIED recovery rehearsals only: a `qualify` success
                          (`restore_qualified`, the outcome line deploy/release/restorecheck.py prints, naming its
                          point) with the point's signed evidence and the recovery operator's attestation, recorded
                          after an attested restore of the SAME point INTO THE SAME TARGET (matched by `binding`).
                          A restore or qualification failure since the last qualified rehearsal is a failed
                          rehearsal; only a later qualified rehearsal clears it: its signed attestation is newer than
                          every rehearsal credited before (a replayed qualification clears nothing) and strictly
                          later than the latest restore or qualification failure's recorded time;
  * verification_failed_since_success  a verification failed since the last bound contents_verified that is fresh:
                          attested later than every verification credited before, of a point not older than the
                          newest verified one (a replayed or older verification clears nothing), and the
                          attestation strictly later than the latest verification failure's recorded time.
  * restore_awaiting_qualification  an isolated restore newer than the last qualified rehearsal.
Ledger entries written before evidence was required (no "evidence": true) count as failures of nothing and
successes of nothing: they are ignored for freshness.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re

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
POINT = re.compile(r"[0-9a-f]{32}")
# The restore target's database: deploy/recovery/recovery.py registers target <id> as "kalillac_dr_" + id[:16];
# restorecheck.py names the database it qualified.
TARGET_DATABASE = re.compile(r"kalillac_dr_[0-9a-f]{16}")
SYSTEM_ID = re.compile(r"[1-9][0-9]{0,19}")
DATABASE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
DEPLOYMENT = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")


class RecordRefused(Exception):
    pass


@dataclass(frozen=True)
class Evidence:
    """What tools/ops_record_recovery.py proved about a success line (kalillac_ops.recovery_attest)."""
    point_created_at: str | None = None
    attested_at: str | None = None
    point_ref: str | None = None          # point_reference(the signed point's id)
    bound: bool = False                   # inspect: the line's deployment binding equals the expected one
    binding: str | None = None            # restore / qualify: target_binding(operation, point, target)


@dataclass(frozen=True)
class Expected:
    """The deployment and fence binding a `contents_verified` success must carry (what the window verified)."""
    system_id: str | None = None
    database: str | None = None
    maintenance_id: str | None = None
    deployment: str | None = None


def point_reference(point: str) -> str:
    if not isinstance(point, str) or not POINT.fullmatch(point):
        raise RecordRefused("point_missing")
    return hashlib.sha256(f"kalillac-recovery-point v1\n{point}".encode()).hexdigest()


def target_database(target, *, by_name: bool) -> str:
    """The restore target's database: from a target id (32 hex: the DR tool's restore line names its target so),
    or, with by_name (restorecheck.py's qualification), the database name it qualified. Anything else: refused."""
    if isinstance(target, str) and POINT.fullmatch(target):
        return "kalillac_dr_" + target[:16]
    if by_name and isinstance(target, str) and TARGET_DATABASE.fullmatch(target):
        return target
    raise RecordRefused("success_without_target")


def target_binding(operation: str, point: str, target) -> str:
    """One-way digest of (point, target database) for a restore or qualify success."""
    point_reference(point)
    database = target_database(target, by_name=operation == "qualify")
    return hashlib.sha256(f"kalillac-recovery-binding v1\n{point}\n{database}".encode()).hexdigest()


def check_binding(value: dict, expected: Expected) -> bool:
    """A contents_verified line is bound when it names the cluster, database, deployment and maintenance id the
    point was taken under, in their fixed forms, and each equals the expected value. RecordRefused otherwise."""
    if not (expected.system_id and expected.database and expected.maintenance_id):
        raise RecordRefused("binding_expectation_missing")
    found = {"system_id": value.get("source_system_id"), "database": value.get("source_database"),
             "maintenance_id": value.get("maintenance_id"), "deployment": value.get("deployment")}
    forms = {"system_id": SYSTEM_ID, "database": DATABASE, "maintenance_id": POINT, "deployment": DEPLOYMENT}
    if not all(isinstance(found[k], str) and forms[k].fullmatch(found[k]) for k in forms):
        raise RecordRefused("success_without_binding")
    for key in forms:
        wanted = getattr(expected, key)
        if wanted is not None and found[key] != wanted:
            raise RecordRefused("binding_mismatch")
    return True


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
    point_created = attested = point_ref = binding = None
    bound = False
    if status == SUCCESS[operation]:
        evidence = evidence or Evidence()
        point_created = evidence.point_created_at
        if not (isinstance(point_created, str) and model.TIMESTAMP.fullmatch(point_created)):
            raise RecordRefused("success_without_signed_point")
        point_ref = evidence.point_ref
        if not (isinstance(point_ref, str) and DIGEST.fullmatch(point_ref)):
            raise RecordRefused("success_without_signed_point")
        if operation in ATTESTED:
            attested = evidence.attested_at
            if not (isinstance(attested, str) and model.TIMESTAMP.fullmatch(attested)):
                raise RecordRefused("success_without_attestation")
        if operation == "inspect":
            if evidence.bound is not True:
                raise RecordRefused("success_without_binding")
            bound = True
        if operation in ("restore", "qualify"):
            binding = evidence.binding
            if not (isinstance(binding, str) and DIGEST.fullmatch(binding)):
                raise RecordRefused("success_without_target")
    entry = {"operation": operation, "status": status, "recorded_at": model.utc_timestamp(now),
             "point_created_at": point_created, "attested_at": attested, "evidence": point_created is not None,
             "point_ref": point_ref, "bound": bound, "binding": binding}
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
    rehearsal_failed = verify_failed = False

    def digest(value):
        return value if isinstance(value, str) and DIGEST.fullmatch(value) else None

    def success(item, operation):
        return (item.get("status") == SUCCESS[operation] and item.get("evidence") is True
                and _stamp(item.get("point_created_at")) is not None and digest(item.get("point_ref")) is not None)

    entries = [item for item in records if isinstance(item, dict) and item.get("operation") in OPERATIONS
               and _stamp(item.get("recorded_at")) is not None]
    # Points whose deployment and fence binding was verified (an attested, bound contents_verified).
    bound_points = {item["point_ref"] for item in entries if item["operation"] == "inspect" and success(item, "inspect")
                    and item.get("bound") is True and _stamp(item.get("attested_at")) is not None}
    create_failed = False
    # The recorded time of the latest failure of each kind still outstanding: success evidence clears it only when
    # its own signed time (creation or attestation) is strictly later.
    create_failed_at = verify_failed_at = rehearsal_failed_at = None
    credited_points = set()          # point_ref of every backup_created already credited
    verified_attested = None         # the newest attestation of a credited, bound verification
    restored = set()                 # binding digests (point, target) of attested isolated restores
    def later(value, failed_at):
        return failed_at is None or value > failed_at

    def latest(failed_at, recorded):
        return recorded if failed_at is None or recorded > failed_at else failed_at

    for item in entries:
        operation, status = item["operation"], item.get("status")
        point, attested = _stamp(item.get("point_created_at")), _stamp(item.get("attested_at"))
        recorded = item["recorded_at"]
        ok = success(item, operation)
        failed = status in failures(operation)
        if operation == "create":
            if ok and item["point_ref"] in bound_points:
                # Fresh evidence only clears a failure: replayed success evidence (a point already credited, or
                # older than the newest credited one) cannot clear a failure recorded after it.
                if (item["point_ref"] not in credited_points and (last_created is None or point >= last_created)
                        and later(point, create_failed_at)):
                    create_failed, create_failed_at = False, None
                credited_points.add(item["point_ref"])
                if last_created is None or point > last_created:
                    last_created = point
            elif failed:
                create_failed, create_failed_at = True, latest(create_failed_at, recorded)
            # A backup_created whose binding was never verified is credited with nothing.
        elif operation == "inspect":
            if ok and attested is not None and item.get("bound") is True:
                if ((verified_attested is None or attested > verified_attested)
                        and (last_verified is None or point >= last_verified) and later(attested, verify_failed_at)):
                    verify_failed, verify_failed_at = False, None
                if verified_attested is None or attested > verified_attested:
                    verified_attested = attested
                if last_verified is None or point > last_verified:
                    last_verified = point
            elif failed:
                verify_failed, verify_failed_at = True, latest(verify_failed_at, recorded)
        elif operation == "restore":
            # Isolated restore completion: recorded, never a rehearsal, never clears a failed one.
            binding = digest(item.get("binding"))
            if ok and attested is not None and binding is not None:
                restored.add(binding)
                if last_restore is None or attested > last_restore:
                    last_restore = attested
            elif failed:
                rehearsal_failed, rehearsal_failed_at = True, latest(rehearsal_failed_at, recorded)
        elif operation == "qualify":
            # Only an attested qualification of exactly the point AND target an attested restore produced.
            binding = digest(item.get("binding"))
            if ok and attested is not None and binding is not None and binding in restored:
                if last_rehearsal is None or attested > last_rehearsal:    # not a replayed qualification
                    if later(attested, rehearsal_failed_at):
                        rehearsal_failed, rehearsal_failed_at = False, None
                    last_rehearsal = attested
            elif failed:                     # restorecheck refused, or the qualification was interrupted
                rehearsal_failed, rehearsal_failed_at = True, latest(rehearsal_failed_at, recorded)
            # A qualification of another point or another target counts for nothing either way.
    awaiting = last_restore is not None and (last_rehearsal is None or last_restore > last_rehearsal)
    return RecoveryStatus(last_created, last_verified, create_failed, last_rehearsal, rehearsal_failed,
                          verification_failed_since_success=verify_failed, last_restore_at=last_restore,
                          restore_awaiting_qualification=awaiting)

"""Evidence that binds a disaster-recovery outcome line to something monitoring can check itself (finding F-2).

An outcome line piped into tools/ops_record_recovery.py is only text: before this module, a forged
`contents_verified` line cleared `backup_verified_missing`, and replaying an old `backup_created` line made a stale
backup look fresh. A success now counts only with evidence:

* every success names its point, and the point must exist in the collection with a COMPLETE marker equal to the
  SHA-256 of its manifest and a valid backup-producer signature over that manifest (namespace
  kalillac-disaster-recovery, principal kalillac-backup: the DR tool's own check). The time recorded for the
  point is the signed manifest's `created_at`, never the line's or the clock's: replaying an old line names an
  old point and moves nothing forward, and a new point needs the backup signing key;
* `contents_verified` and `restored_isolated_review_required` also need the recovery operator's attestation: an
  SSH signature (namespace kalillac-recovery-outcome, principal kalillac-recovery-operator) over
  ATTESTATION_HEADER, the operation, an attestation time and the exact outcome line. The attestation time must
  be within ATTESTATION_WINDOW of the recording, so an old signed attestation cannot be replayed later. The
  operator's key is held where the DR tool runs, never by the service or monitoring user.

The signature checks run `ssh-keygen -Y verify` (OpenSSH), as the DR tool does. Nothing here reads key material,
decrypts anything or keeps a point id, path or signature: only the derived time and a boolean reach the ledger.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from . import model

POINT = re.compile(r"[0-9a-f]{32}")
MANIFEST, SIGNATURE, COMPLETE = "manifest.json", "manifest.json.sig", "COMPLETE"
BACKUP_NAMESPACE, BACKUP_SIGNER = "kalillac-disaster-recovery", "kalillac-backup"
OUTCOME_NAMESPACE, OUTCOME_SIGNER = "kalillac-recovery-outcome", "kalillac-recovery-operator"
ATTESTATION_HEADER = "kalillac-recovery-outcome v1"
ATTESTATION_WINDOW = timedelta(minutes=15)
MAX_MANIFEST = 65536


class EvidenceRefused(Exception):
    """The evidence does not prove the outcome (a fixed code, never input text)."""


def ssh_verify(data: bytes, signature: Path, allowed_signers: Path, principal: str, namespace: str) -> bool:
    tool = shutil.which("ssh-keygen", path=os.defpath)
    if not tool:
        raise EvidenceRefused("ssh_keygen_missing")
    result = subprocess.run([tool, "-Y", "verify", "-f", str(allowed_signers), "-I", principal, "-n", namespace,
                             "-s", str(signature)], input=data, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, check=False, timeout=30)
    return result.returncode == 0


def _regular(path: Path, what: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise EvidenceRefused(what)
    return path


def point_created_at(collection, point: str, allowed_signers, *, verify=ssh_verify) -> str:
    """The signed creation time of a complete point, or EvidenceRefused."""
    if not isinstance(point, str) or not POINT.fullmatch(point):
        raise EvidenceRefused("point_missing")
    root = Path(collection)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise EvidenceRefused("collection_invalid")
    directory = root / point
    if directory.is_symlink() or not directory.is_dir():
        raise EvidenceRefused("point_absent")
    with open(_regular(directory / MANIFEST, "manifest_absent"), "rb") as stream:
        raw = stream.read(MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST:
        raise EvidenceRefused("manifest_too_large")
    with open(_regular(directory / COMPLETE, "point_incomplete"), "rb") as stream:
        if stream.read(66) != (hashlib.sha256(raw).hexdigest() + "\n").encode("ascii"):
            raise EvidenceRefused("point_incomplete")
    if not verify(raw, _regular(directory / SIGNATURE, "signature_absent"), _regular(Path(allowed_signers),
                  "signers_absent"), BACKUP_SIGNER, BACKUP_NAMESPACE):
        raise EvidenceRefused("manifest_signature_invalid")
    try:
        manifest = json.loads(raw)
    except ValueError:
        raise EvidenceRefused("manifest_invalid") from None
    created = manifest.get("created_at") if isinstance(manifest, dict) else None
    if manifest.get("point") != point or not isinstance(created, str) or not model.TIMESTAMP.fullmatch(created):
        raise EvidenceRefused("manifest_invalid")
    return created


def attestation_message(operation: str, attested_at: str, line: str) -> bytes:
    return f"{ATTESTATION_HEADER}\n{operation}\n{attested_at}\n{line}".encode("utf-8")


def attested(operation: str, line: str, attested_at: str, signature, allowed_signers, *, now: datetime,
             verify=ssh_verify) -> str:
    """The attestation time, when the operator signed exactly this line recently; EvidenceRefused otherwise."""
    if not isinstance(attested_at, str) or not model.TIMESTAMP.fullmatch(attested_at):
        raise EvidenceRefused("attestation_time_invalid")
    at = model.parse_timestamp(attested_at)
    if abs(now.astimezone(timezone.utc) - at) > ATTESTATION_WINDOW:
        raise EvidenceRefused("attestation_stale")
    if signature is None or allowed_signers is None:
        raise EvidenceRefused("attestation_missing")
    if not verify(attestation_message(operation, attested_at, line), _regular(Path(signature), "attestation_missing"),
                  _regular(Path(allowed_signers), "signers_absent"), OUTCOME_SIGNER, OUTCOME_NAMESPACE):
        raise EvidenceRefused("attestation_invalid")
    return attested_at

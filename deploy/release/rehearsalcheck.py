"""Require a successful, signed restoration-and-migration rehearsal before a migration window fences anything.

Usage (window.sh runs it in its preflight; standard library and OpenSSH's ssh-keygen only):
    python3 -I -B rehearsalcheck.py --receipt R --signature R.sig --operator-signers O \
        --collection C --allowed-signers S --source-sha SHA --source-revision REV \
        --release-commit SHA --release-revision REV --source-system-id ID --source-schema DIGEST \
        [--max-age-days 14]

A production migration may not run until the exact transition it performs has been rehearsed on real data, in
isolation, and has succeeded (docs/LAUNCH_INTEGRATION.md, Package 4). The rehearsal is the operator's procedure
in deploy/release/README.md ("Restoration rehearsal before the migration window"): restore a recovery point of
the production source into a fresh isolated cluster with the DR tool, qualify it with restorecheck.py at the
source revision, migrate it with the staged release's own migrations, qualify it again at the release revision.
Its receipt is a short text file, signed by the recovery operator:

    kalillac-restore-rehearsal v2
    point=<32 hex: the DR point restored>
    target=<32 hex: the isolated target id>
    source_sha=<40 hex: the release that wrote the point (the one running now)>
    source_revision=<the schema revision of the point>
    source_system_id=<the PostgreSQL system identifier of the production cluster the point was taken from>
    source_schema=<64 hex: schema_digest of the restored database before the migration (lib.sh schema_digest)>
    restore=restored_isolated_review_required
    source_qualified=RESTORE_QUALIFIED
    release_commit=<40 hex: the release this window installs>
    release_revision=<the schema revision it migrates to>
    release_schema=<64 hex: schema_digest of the restored database after the migration>
    release_qualified=RESTORE_QUALIFIED
    completed_at=<UTC %Y-%m-%dT%H:%M:%SZ>

signed with `ssh-keygen -Y sign -n kalillac-restore-rehearsal -f <operator key> <receipt>` and verified against the
operator signers file O under the principal kalillac-recovery-operator. Every line is required, in this order,
exactly once; each value must equal what this window will do. The point must be a real, complete point of the
collection C, signed by the backup producer (namespace kalillac-disaster-recovery, principal kalillac-backup, the
DR tool's own check), created before the rehearsal completed. The rehearsal must be no older than --max-age-days.

Matching revision strings are not proof of the same transition: the receipt also binds the production cluster
(source_system_id, which window.sh compares with the cluster it fences, and with the decrypted inventory of the
rehearsed point) and the exact schema on both sides (source_schema must equal production's schema now;
release_schema is what production's schema must be after the migration, and nothing else is accepted).

Prints REHEARSAL_VERIFIED <point> <release_schema> and exits 0, or REFUSED: <reason> and exits 2. Prints no key,
path or secret.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HEADER = "kalillac-restore-rehearsal v2"
NAMESPACE, PRINCIPAL = "kalillac-restore-rehearsal", "kalillac-recovery-operator"
BACKUP_NAMESPACE, BACKUP_SIGNER = "kalillac-disaster-recovery", "kalillac-backup"
FIELDS = ("point", "target", "source_sha", "source_revision", "source_system_id", "source_schema", "restore",
          "source_qualified", "release_commit", "release_revision", "release_schema", "release_qualified",
          "completed_at")
POINT = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{40}")
REVISION = re.compile(r"[A-Za-z0-9_.-]{1,32}")
SYSTEM_ID = re.compile(r"[1-9][0-9]{0,19}")
DIGEST = re.compile(r"[0-9a-f]{64}")
INSTANT = "%Y-%m-%dT%H:%M:%SZ"
MAX_RECEIPT = 4096
MAX_MANIFEST = 65536
CLOCK_SKEW = timedelta(minutes=5)
# Where ssh-keygen is looked up: the system default path, never the caller's PATH.
TOOL_PATH = os.defpath


class Refused(Exception):
    pass


def _instant(value, what):
    try:
        return datetime.strptime(value, INSTANT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise Refused(f"{what} is not a UTC time") from None


def parse(text):
    """The receipt's fields, or Refused: exactly HEADER then every FIELDS line once, in order, nothing else."""
    if not text.endswith("\n") or "\r" in text:
        raise Refused("the receipt must be LF-terminated text")
    lines = text[:-1].split("\n")
    if not lines or lines[0] != HEADER:
        raise Refused("not a rehearsal receipt (header)")
    if len(lines) != 1 + len(FIELDS):
        raise Refused("the receipt must have exactly the documented lines")
    values = {}
    for name, line in zip(FIELDS, lines[1:]):
        key, sep, value = line.partition("=")
        if key != name or not sep or not value or value != value.strip():
            raise Refused(f"line {name} is missing or out of order")
        values[name] = value
    for name in ("point", "target"):
        if not POINT.fullmatch(values[name]):
            raise Refused(f"{name} is not a point or target id")
    for name in ("source_sha", "release_commit"):
        if not SHA.fullmatch(values[name]):
            raise Refused(f"{name} is not a full commit")
    for name in ("source_revision", "release_revision"):
        if not REVISION.fullmatch(values[name]):
            raise Refused(f"{name} is not a revision")
    if not SYSTEM_ID.fullmatch(values["source_system_id"]):
        raise Refused("source_system_id is not a PostgreSQL system identifier")
    for name in ("source_schema", "release_schema"):
        if not DIGEST.fullmatch(values[name]):
            raise Refused(f"{name} is not a schema digest")
    if values["source_schema"] == values["release_schema"] and values["source_revision"] != values["release_revision"]:
        raise Refused("the schema digests before and after the migration are equal: nothing was migrated")
    if values["restore"] != "restored_isolated_review_required":
        raise Refused("the restore did not complete (restore)")
    for name in ("source_qualified", "release_qualified"):
        if values[name] != "RESTORE_QUALIFIED":
            raise Refused(f"the restored database was not qualified ({name})")
    return values


def ssh_verify(data, signature, signers, principal, namespace):
    tool = shutil.which("ssh-keygen", path=TOOL_PATH)
    if not tool:
        raise Refused("ssh-keygen is not available")
    try:
        done = subprocess.run([tool, "-Y", "verify", "-f", str(signers), "-I", principal, "-n", namespace,
                               "-s", str(signature)], input=data, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        raise Refused("ssh-keygen could not run") from None
    return done.returncode == 0


def point_created_at(collection, point, allowed_signers, verify=ssh_verify):
    """The signed creation time of a complete, producer-signed point of the collection."""
    root = Path(collection)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise Refused("the collection is not an absolute directory")
    directory = root / point
    for path in (directory, directory / "manifest.json", directory / "COMPLETE", directory / "manifest.json.sig"):
        if path.is_symlink() or not path.exists():
            raise Refused("the rehearsed point is not in the collection")
    try:
        manifest = (directory / "manifest.json").read_bytes()
        complete = (directory / "COMPLETE").read_bytes()
    except OSError:
        raise Refused("the rehearsed point is not in the collection") from None
    if len(manifest) > MAX_MANIFEST:
        raise Refused("the point's manifest is too large")
    if complete != (hashlib.sha256(manifest).hexdigest() + "\n").encode("ascii"):
        raise Refused("the rehearsed point is not complete")
    if not verify(manifest, directory / "manifest.json.sig", allowed_signers, BACKUP_SIGNER, BACKUP_NAMESPACE):
        raise Refused("the rehearsed point is not signed by the backup producer")
    try:
        value = json.loads(manifest)
    except ValueError:
        raise Refused("the point's manifest is not JSON") from None
    if not isinstance(value, dict) or value.get("point") != point:
        raise Refused("the manifest names another point")
    return _instant(value.get("created_at"), "the point's created_at")


def check(receipt, signature, *, operator_signers, collection, allowed_signers, source_sha, source_revision,
          release_commit, release_revision, source_system_id, source_schema, max_age_days=14, now=None,
          verify=ssh_verify):
    """The verified receipt's fields (a dict), or Refused."""
    now = now or datetime.now(timezone.utc)
    if not 1 <= max_age_days <= 90:
        raise Refused("--max-age-days must be 1 to 90")
    try:
        data = Path(receipt).read_bytes()
    except OSError:
        raise Refused("the receipt cannot be read") from None
    if len(data) > MAX_RECEIPT:
        raise Refused("the receipt is too large")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise Refused("the receipt is not ASCII text") from None
    values = parse(text)
    if not verify(data, Path(signature), operator_signers, PRINCIPAL, NAMESPACE):
        raise Refused("the receipt is not signed by the recovery operator")
    expected = {"source_sha": source_sha, "source_revision": source_revision, "release_commit": release_commit,
                "release_revision": release_revision, "source_system_id": source_system_id,
                "source_schema": source_schema}
    for name, value in expected.items():
        if values[name] != value:
            raise Refused(f"the rehearsal covered another transition ({name})")
    completed = _instant(values["completed_at"], "completed_at")
    if completed > now + CLOCK_SKEW:
        raise Refused("the rehearsal completes in the future")
    if now - completed > timedelta(days=max_age_days):
        raise Refused(f"the rehearsal is older than {max_age_days} days")
    created = point_created_at(collection, values["point"], allowed_signers, verify=verify)
    if created > completed:
        raise Refused("the rehearsed point was created after the rehearsal completed")
    return values


def main(argv=None, stdout=None):
    stdout = stdout or sys.stdout
    parser = argparse.ArgumentParser(prog="rehearsalcheck")
    for name in ("--receipt", "--signature", "--operator-signers", "--collection", "--allowed-signers",
                 "--source-sha", "--source-revision", "--release-commit", "--release-revision", "--source-system-id",
                 "--source-schema"):
        parser.add_argument(name, required=True)
    parser.add_argument("--max-age-days", type=int, default=14)
    args = parser.parse_args(argv)
    try:
        values = check(args.receipt, args.signature, operator_signers=args.operator_signers,
                       collection=args.collection, allowed_signers=args.allowed_signers, source_sha=args.source_sha,
                       source_revision=args.source_revision, release_commit=args.release_commit,
                       release_revision=args.release_revision, source_system_id=args.source_system_id,
                       source_schema=args.source_schema, max_age_days=args.max_age_days)
    except Refused as refusal:
        print(f"REFUSED: {refusal}", file=stdout)
        return 2
    print(f"REHEARSAL_VERIFIED {values['point']} {values['release_schema']}", file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())

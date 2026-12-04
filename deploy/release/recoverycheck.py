"""Check the disaster-recovery tool's inspection of a recovery point before a migration window migrates.

Usage (window.sh runs it; standard library only):
    python3 -I -B recoverycheck.py --point P --source-sha SHA --revision REV --not-before YYYY-mm-ddTHH:MM:SSZ <inspect-output

The input is the standard output of `recovery.py inspect --identity ... --custody ...` (deploy/recovery).
Its last non-empty line must be the tool's JSON result, and it must say:
  * status "contents_verified": the signature, the manifest and every artifact were verified, and the
    database dump and the file store were decrypted and read with the operator's identity, and every
    required key version was found in custody with the recorded digest. "ciphertext_verified" (an
    inspection without the identity) is refused: it proves nothing about restorability;
  * the point named, taken from the source commit (the previous release, which is what runs on the
    database being migrated) at the database revision the migration starts from;
  * created no earlier than the moment the window fenced the database, so the point holds every write
    the application ever made before the migration;
  * PostgreSQL major 16 (the only one the DR tool restores).
Prints RECOVERY_POINT_VERIFIED <point> and exits 0, or REFUSED: <reason> and exits 2. Prints no key
material, path or configuration name.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import re
import sys

POINT = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{40}")
REVISION = re.compile(r"[A-Za-z0-9_.-]{1,32}")
INSTANT = "%Y-%m-%dT%H:%M:%SZ"
POSTGRES_MAJOR = 16
MAX_INPUT = 1 << 20


class Refused(Exception):
    pass


def _instant(value, what):
    if type(value) is not str:
        raise Refused(f"{what} is not a timestamp")
    try:
        return datetime.strptime(value, INSTANT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise Refused(f"{what} is not a timestamp") from None


def check(text, *, point, source_sha, revision, not_before):
    if not POINT.fullmatch(point):
        raise Refused("the point must be 32 lowercase hex characters")
    if not SHA.fullmatch(source_sha):
        raise Refused("the source commit must be 40 lowercase hex characters")
    if not REVISION.fullmatch(revision):
        raise Refused("invalid revision")
    fenced = _instant(not_before, "--not-before")
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise Refused("no inspection result")
    try:
        result = json.loads(lines[-1])
    except ValueError:
        raise Refused("the last line is not the inspection result") from None
    if type(result) is not dict:
        raise Refused("the inspection result is not an object")
    if result.get("status") != "contents_verified":
        raise Refused(f"inspection status is {str(result.get('status'))[:40]!r}, not contents_verified")
    if result.get("point") != point:
        raise Refused("the inspection is of another point")
    if result.get("source_sha") != source_sha:
        raise Refused("the point was not taken from the previous release")
    if result.get("revision") != revision:
        raise Refused("the point is not at the revision the migration starts from")
    if type(result.get("postgres_major")) is not int or result["postgres_major"] != POSTGRES_MAJOR:
        raise Refused("the point is not from PostgreSQL 16")
    created = _instant(result.get("created_at"), "created_at")
    if created < fenced:
        raise Refused("the point was created before the database was fenced: it may miss writes")
    if type(result.get("key_versions")) is not list or type(result.get("file_entries")) is not int:
        raise Refused("the inspection result is incomplete")
    return result


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--point", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--not-before", required=True)
    args = parser.parse_args(argv)
    text = (stdin or sys.stdin).read(MAX_INPUT + 1)
    try:
        if len(text) > MAX_INPUT:
            raise Refused("the inspection output is too large")
        check(text, point=args.point, source_sha=args.source_sha, revision=args.revision,
              not_before=args.not_before)
    except Refused as error:
        print(f"REFUSED: {error}")
        return 2
    print(f"RECOVERY_POINT_VERIFIED {args.point}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

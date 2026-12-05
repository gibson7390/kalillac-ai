"""What the restore handoff (restore-handoff.sh) accepts as recovery authority. Read-only; stdlib only.

A success line, a revision, an exit code or a file's age is never authority on its own. Each command reads the
whole output of the step it judges and accepts it only if every part agrees with what the handoff expects:

  qualified <restorecheck output> --point P --database D --revision R
      restorecheck.py's full qualification, run live by the handoff: every check line passes, every check the
      handoff relies on is present exactly once with the value it needs (the revision R, the V1 latch active, the
      recovery evidence verified, the billing obligations none or reconciled, a target identity), exactly one
      outcome line, and it is exactly {"point": P, "revision": R, "status": "restore_qualified", "target": D},
      RESTORE_QUALIFIED and no RESTORE_REFUSED. Prints `identity=<system identifier>:<database oid>`.
  fence <restorecheck --fence output> --database D --revision R --identity I
      the live restore fence before a step that changes the restore: every catalog fence check passes, exactly one
      outcome line {"identity": I, "revision": R, "status": "fence_holds", "target": D}, and FENCE_HOLDS.
  reconciled <billing_reconcile_all dry run> <billing_reconcile_all --apply output> --identity I
      both runs examined every account of the qualified target: each has exactly one enumeration line,
      `enumeration: complete scanned=N total=N pages=P target=I` (all N accounts of its snapshot, on target I),
      just before its summary; every account the dry run listed has exactly one outcome, reconciled or unchanged;
      nothing else is listed; both runs end with their summary lines. pending, escalated, outcome_unknown, an
      incomplete enumeration, another target or any other word refuses. Prints `reconciled=<n> examined=<N>`.

An input larger than the judge reads (64 MiB) refuses: nothing is ever judged in part.

Exit codes: 0 accepted; 2 refused (one line `refused: <reason>`, never a row or a secret); 1 unreadable input.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

IDENTITY = re.compile(r"[0-9]{1,20}:[0-9]{1,10}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
FENCE_CHECKS = ("target_identity", "revision", "prepared_transactions", "fenced_roles_present",
                "fenced_roles_that_can_log_in", "v1_authority_logins", "application_sessions_open")
QUALIFICATION_CHECKS = FENCE_CHECKS + (
    "schema_tables", "usable_sessions", "live_password_reset_tokens", "live_email_verification_tokens",
    "open_registration_intents", "v1_latch", "accounts_unrestricted", "closed_accounts_active",
    "closing_accounts_active", "billing_obligations", "recovery_evidence")
RECONCILED = frozenset({"reconciled", "unchanged"})
ENUMERATION = re.compile(r"enumeration: ([a-z]+) scanned=([0-9]+) total=([0-9]+) pages=([0-9]+)(?: target=(\S+))?")
READ_LIMIT = 64 * 1024 * 1024


class Refused(Exception):
    pass


def _parse(text):
    """(check results by name, outcome objects, status lines). A repeated check refuses."""
    checks, outcomes, plain = {}, [], []
    for line in text.splitlines():
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                raise Refused("an unreadable JSON line") from None
            if not isinstance(value, dict):
                raise Refused("an unreadable JSON line")
            if "check" in value:
                if value["check"] in checks:
                    raise Refused(f"check {value['check']} reported twice")
                checks[value["check"]] = value
            else:
                outcomes.append(value)
        else:
            plain.append(line)
    return checks, outcomes, plain


def _checks_pass(checks, required):
    failing = sorted(name for name, result in checks.items() if result.get("ok") is not True)
    if failing:
        raise Refused("checks not passed: " + " ".join(failing))
    missing = [name for name in required if name not in checks]
    if missing:
        raise Refused("checks missing: " + " ".join(missing))
    identity = checks["target_identity"].get("value")
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        raise Refused("no target identity")
    return identity


def qualified(text, *, point, database, revision):
    checks, outcomes, plain = _parse(text)
    identity = _checks_pass(checks, QUALIFICATION_CHECKS)
    if checks["revision"].get("value") != revision:
        raise Refused("qualified at another revision")
    if checks["v1_latch"].get("value") != "active":
        raise Refused("the V1 latch was not active")
    if checks["recovery_evidence"].get("value") != "verified":
        raise Refused("the recovery evidence was not verified")
    if checks["billing_obligations"].get("value") not in ("none", "reconciled"):
        raise Refused("the billing obligations were not reconciled")
    if outcomes != [{"point": point, "revision": revision, "status": "restore_qualified", "target": database}]:
        raise Refused("the outcome is not exactly this point, revision and database qualified")
    if plain.count("RESTORE_QUALIFIED") != 1 or any(line.startswith("RESTORE_REFUSED") for line in plain):
        raise Refused("not RESTORE_QUALIFIED exactly once")
    return identity


def fence(text, *, database, revision, identity):
    checks, outcomes, plain = _parse(text)
    live = _checks_pass(checks, FENCE_CHECKS)
    if live != identity:
        raise Refused("another restore target (cluster or database) than the one qualified")
    if checks["revision"].get("value") != revision:
        raise Refused("the database is at another revision")
    if outcomes != [{"identity": identity, "revision": revision, "status": "fence_holds", "target": database}]:
        raise Refused("the outcome is not exactly this target's fence holding")
    if plain.count("FENCE_HOLDS") != 1 or any(line.startswith("FENCE_BROKEN") for line in plain):
        raise Refused("not FENCE_HOLDS exactly once")


def _enumeration(line, identity, what):
    """The number of accounts a complete enumeration of the qualified target examined; anything else refuses."""
    match = ENUMERATION.fullmatch(line)
    if not match:
        raise Refused(f"an unreadable enumeration line in the {what}")
    status, scanned, total, _, target = match.groups()
    if status != "complete" or scanned != total:
        raise Refused(f"the {what} did not examine every account (incomplete enumeration)")
    if target != identity:
        raise Refused(f"the {what} did not run on the qualified restore target")
    return int(total)


def reconciled(dry_run, applied, *, identity):
    """(accounts reconciled or unchanged, accounts examined)."""
    listed, count, examined = [], None, None
    for line in dry_run.splitlines():
        if line.startswith("WARN: "):
            continue
        match = re.fullmatch(r"dry run: ([0-9]+) accounts? need attention;.*", line)
        if match:
            if count is not None:
                raise Refused("two dry-run summaries")
            count = int(match.group(1))
            continue
        if count is not None:
            raise Refused("output after the dry-run summary")
        if line.startswith("enumeration: "):
            if examined is not None:
                raise Refused("two enumeration lines in the dry run")
            examined = _enumeration(line, identity, "dry run")
            continue
        if examined is not None:
            raise Refused("an account listed after the dry run's enumeration")
        parts = line.split(" ")
        if len(parts) != 2 or not UUID.fullmatch(parts[0]):
            raise Refused("an unreadable dry-run line")
        listed.append(parts[0])
    if count is None or count != len(listed) or len(set(listed)) != len(listed):
        raise Refused("the dry run is incomplete")
    if examined is None:
        raise Refused("the dry run has no enumeration of the qualified target")
    outcomes, summary, applied_examined = {}, None, None
    for line in applied.splitlines():
        if line.startswith("WARN: "):
            continue
        if line.startswith("summary: "):
            if summary is not None:
                raise Refused("two summaries")
            summary = line
            continue
        if summary is not None:
            raise Refused("output after the summary")
        if line.startswith("enumeration: "):
            if applied_examined is not None:
                raise Refused("two enumeration lines in the reconciliation")
            applied_examined = _enumeration(line, identity, "reconciliation")
            continue
        if applied_examined is not None:
            raise Refused("an account reconciled after the reconciliation's enumeration")
        match = re.fullmatch(r"(\S+) ([a-z_]+) \([a-z_,]*\)", line)
        if not match or not UUID.fullmatch(match.group(1)):
            raise Refused("an unreadable reconciliation line")
        if match.group(1) in outcomes:
            raise Refused("an account reported twice")
        outcomes[match.group(1)] = match.group(2)
    if summary is None:
        raise Refused("the reconciliation did not finish (no summary)")
    if applied_examined is None:
        raise Refused("the reconciliation has no enumeration of the qualified target")
    if set(outcomes) != set(listed):
        raise Refused("the reconciled accounts are not exactly the listed ones")
    held = sorted({outcome for outcome in outcomes.values() if outcome not in RECONCILED})
    if held:
        raise Refused("not reconciled: " + " ".join(held))
    return len(outcomes), applied_examined


def _read(path):
    with open(path, encoding="utf-8") as handle:
        text = handle.read(READ_LIMIT + 1)
    if len(text) > READ_LIMIT:
        raise Refused("the input is larger than the judge reads (64 MiB): it is never judged in part")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(prog="restore_binding.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    q = commands.add_parser("qualified")
    q.add_argument("output")
    q.add_argument("--point", required=True)
    q.add_argument("--database", required=True)
    q.add_argument("--revision", required=True)
    f = commands.add_parser("fence")
    f.add_argument("output")
    f.add_argument("--database", required=True)
    f.add_argument("--revision", required=True)
    f.add_argument("--identity", required=True)
    r = commands.add_parser("reconciled")
    r.add_argument("dry_run")
    r.add_argument("applied")
    r.add_argument("--identity", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return 0 if stop.code == 0 else 2
    try:
        if args.command == "qualified":
            print("identity=" + qualified(_read(args.output), point=args.point, database=args.database,
                                          revision=args.revision))
        elif args.command == "fence":
            fence(_read(args.output), database=args.database, revision=args.revision, identity=args.identity)
            print("fence_holds")
        else:
            count, examined = reconciled(_read(args.dry_run), _read(args.applied), identity=args.identity)
            print(f"reconciled={count} examined={examined}")
    except Refused as refused:
        print(f"refused: {refused}")
        return 2
    except (OSError, UnicodeDecodeError):
        print("unreadable input")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

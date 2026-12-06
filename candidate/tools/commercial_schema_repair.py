"""Judge, and optionally repair in place, a database migrated with a superseded commercial definition.

Operator command only; there is no HTTP route for this. Migrations 0030 and 0032 were redefined under the
same revision ids, and 0033 requires the corrected 0030, so `alembic upgrade head` fails closed on a
database migrated with an original definition. This command fingerprints the installed commercial catalog
(kalillac_db.commercial_catalog) and, for exactly the reviewed predecessors, brings it to the corrected
definitions in one transaction (kalillac_db.commercial_repair); the ordinary `alembic upgrade head` then
continues. Procedure, variants and recovery: docs/COMMERCIAL_MIGRATION_RECOVERY.md. Take a pg_dump first.

Usage (from candidate/, with the MIGRATION login's database environment, the one Alembic uses; the command
assumes the owner role exactly as a migration does):

    python tools/commercial_schema_repair.py
        Dry run (the default): a READ ONLY transaction. Prints the classification, each component's state,
        the planned steps and the closure counts below. Changes nothing.

    python tools/commercial_schema_repair.py --apply [--report PATH]
        Repair. One transaction: fixed lock and statement timeouts, the owner role, an ACCESS EXCLUSIVE lock
        on kalillac.alembic_version, the fingerprint again, the plan, the reviewed migration statements,
        their own postconditions and a final fingerprint that must be the expected corrected one; any
        failure rolls everything back. A repair that applies 0030's entitlement cap requires --report: a
        new file (refused if PATH exists) that receives each capped entitlement's account id and previous
        and new expiry. Account ids never go to standard output.

Output: fixed lines only (classification and state codes, step names, revisions, counts). Never an
account id, an email, a role password, a connection string or exception text.
  closed_with_live_subscription  accounts whose deletion was requested under the original 0030 guard while
                                 a subscription was not terminal
  closed_with_pending_checkout   the same, with a Checkout attempt or session still stored
Both must be reviewed with tools/billing_reconcile_all.py (they close a subscription Stripe may still bill).

Exit codes: 0 done (dry run, nothing to repair, or repaired); 1 unexpected error, rolled back; 2 refused
(arguments, database not enabled, report path, administration role); 3 unsupported or unknown state, or
a revision this release does not have, nothing changed (see the recovery document); 4 insufficient privilege; 5 busy (a lock or statement
timeout), rolled back; 6 a postcondition failed, rolled back.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_UNSUPPORTED, EXIT_PRIVILEGE, EXIT_BUSY, EXIT_POSTCONDITION = range(7)
INSUFFICIENT_PRIVILEGE = "42501"
BUSY = frozenset({"55P03", "57014"})          # lock_not_available, query_canceled (statement_timeout)
RAISED = "P0001"                              # A migration's own prerequisite or postcondition refused.
RECOVERY = "docs/COMMERCIAL_MIGRATION_RECOVERY.md"
REPORT_FORMAT = "kalillac.commercial_schema_repair.v1"


class Refused(Exception):
    def __init__(self, code: str, exit_code: int = EXIT_REFUSED):
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


def _parser():
    parser = argparse.ArgumentParser(prog="commercial_schema_repair.py", allow_abbrev=False)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--report", type=Path)
    return parser


def parse(argv):
    """The arguments, or Refused for an invalid combination or report path."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as stop:
        raise Refused("help" if stop.code == 0 else "invalid_arguments", EXIT_OK if stop.code == 0 else EXIT_REFUSED)
    if args.report is not None:
        if not args.apply:
            raise Refused("report_requires_apply")
        if args.report.exists() or args.report.is_symlink():
            raise Refused("report_exists")
        if not args.report.parent.is_dir():
            raise Refused("report_directory_missing")
    return args


def _iso(value):
    return None if value is None else value.isoformat()


def write_report(path: Path, outcome) -> None:
    """The operator's record of the repair (account ids included); created exclusively, never overwritten."""
    body = {
        "format": REPORT_FORMAT,
        "classification_before": outcome.before.classification,
        "classification_after": outcome.after.classification if outcome.after else None,
        "revision_before": outcome.before.revision,
        "revision_after": outcome.after.revision if outcome.after else None,
        "steps": list(outcome.plan.steps),
        "closed_with_live_subscription": outcome.closed_with_live_subscription,
        "closed_with_pending_checkout": outcome.closed_with_pending_checkout,
        "entitlement_caps": [{"user_id": str(user), "previous_expires_at": _iso(previous),
                              "capped_expires_at": _iso(capped)}
                             for user, previous, capped in sorted(outcome.caps, key=lambda row: str(row[0]))],
    }
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        json.dump(body, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _describe(outcome, out):
    fp = outcome.before
    print(f"commercial_schema classification={fp.classification} revision={fp.revision} "
          f"installed={fp.installed}", file=out)
    print(f"components c0030={fp.c0030} c0031={fp.c0031} c0032={fp.c0032} audit_actions={fp.audit_actions} "
          f"c0034={fp.c0034} admin_grants={fp.admin_grants}", file=out)
    for reason in fp.reasons:
        print(f"reason {reason}", file=out)
    for step in outcome.plan.steps:
        target = outcome.plan.target_revision
        print(f"plan {step}" + (f" {target}" if step == "restamp_revision" else ""), file=out)
    if outcome.plan.steps:
        print(f"expected_after {outcome.plan.expected}", file=out)
    for note in outcome.notes:
        print(f"note {note}", file=out)
    if outcome.closed_with_live_subscription is not None:
        print(f"closed_with_live_subscription {outcome.closed_with_live_subscription}", file=out)
        print(f"closed_with_pending_checkout {outcome.closed_with_pending_checkout}", file=out)


def _next(classification, outcome, out):
    from kalillac_db import commercial_catalog as catalog
    if classification != catalog.HEAD:
        print("next alembic upgrade head", file=out)
    if outcome.closed_with_live_subscription or outcome.closed_with_pending_checkout:
        print("next billing_reconcile_all", file=out)


def repair(factory, args, out):
    from kalillac_db import commercial_repair
    report = args.report
    written = False
    try:
        with factory() as session:
            with session.begin():
                with commercial_repair._step("begin"):
                    commercial_repair.begin(session, read_only=not args.apply)
                outcome = commercial_repair.run(session, apply=args.apply, reporting=report is not None)
                if outcome.applied and report is not None:
                    write_report(report, outcome)
                    written = True
    except BaseException:
        if written:
            report.unlink()       # The transaction did not commit: the report must not describe it.
        raise
    _describe(outcome, out)
    if not args.apply:
        print("dry_run nothing_changed", file=out)
        return EXIT_OK
    if not outcome.applied:
        print(f"no_repair_needed {outcome.before.classification}", file=out)
        _next(outcome.before.classification, outcome, out)
        return EXIT_OK
    print(f"repaired classification={outcome.after.classification} revision={outcome.after.revision}", file=out)
    if "cap_scheduled_cancellation_entitlements" in outcome.plan.steps:
        print(f"entitlements_capped {len(outcome.caps)}", file=out)
    if written:
        print("report_written", file=out)
    _next(outcome.after.classification, outcome, out)
    return EXIT_OK


def run(argv, factory=None, out=None):
    out = out or sys.stdout
    try:
        args = parse(argv)
        if factory is None:
            from kalillac_db.engine import get_session_factory
            factory = get_session_factory()
            if factory is None:
                raise Refused("database_not_enabled")
        return repair(factory, args, out)
    except Refused as refused:
        if refused.exit_code == EXIT_OK:
            return EXIT_OK
        print("refused " + refused.code, file=out)
        return refused.exit_code
    except Exception as error:
        from kalillac_db.commercial_repair import RepairRefused
        if isinstance(error, RepairRefused):
            if error.code in ("unsupported_state", "revision_unrecognized"):
                print(f"refused {error.code} nothing_changed", file=out)
                print(f"recovery {RECOVERY}", file=out)
                return EXIT_UNSUPPORTED
            if error.code == "postcondition_failed":
                print("postcondition_failed rolled_back", file=out)
                return EXIT_POSTCONDITION
            print("refused " + error.code, file=out)
            return EXIT_REFUSED
        # Never the exception text: it can carry connection details.
        sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
        if sqlstate == INSUFFICIENT_PRIVILEGE:
            print("insufficient_privilege rolled_back", file=out)
            return EXIT_PRIVILEGE
        if sqlstate in BUSY:
            print("busy rolled_back", file=out)
            return EXIT_BUSY
        if sqlstate == RAISED:
            print("postcondition_failed rolled_back", file=out)
            return EXIT_POSTCONDITION
        # Sanitized: the error class, the fixed step it happened in and the server's SQLSTATE (five characters,
        # `none` for a client-side error such as the driver's), never its message.
        step = getattr(error, "repair_step", None)
        step = step if isinstance(step, str) and step.isidentifier() else "unattributed"
        code = sqlstate if isinstance(sqlstate, str) and len(sqlstate) == 5 and sqlstate.isalnum() else "none"
        print(f"unexpected_error {type(error).__name__} step={step} sqlstate={code} rolled_back", file=out)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))

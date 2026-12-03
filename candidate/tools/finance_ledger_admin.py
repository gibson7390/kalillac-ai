"""Audit and reconcile the Financial Safeguards ledger.

Operator command only; there is no HTTP route for any of this. It reads and
writes financial and control metadata only (micro-US-dollar amounts, UTC
dates, provider and scope names, and in report anomalies an opaque account
id): never an email, visitor, prompt, response, key, database URL or
exception text.

Commands (run from the candidate/ directory):

    python tools/finance_ledger_admin.py report [--json]
        Read-only. Exposure against each scope and provider ceiling for the
        current UTC day and month, outstanding reservations, unsafe latches,
        and a full recomputation of every bucket from the reservation rows,
        all read from one REPEATABLE READ, READ ONLY snapshot, so concurrent
        spending can never make a consistent ledger look inconsistent.
        Runs with the application's database environment.

    python tools/finance_ledger_admin.py resolve-stale --older-than-hours N [--apply]
        Finalise outstanding reservations older than N hours (N >= 1) at
        their FULL reserved amount: the outcome of a reservation left behind
        by a process death is unknown, so it is charged, never refunded.
        Exposure is unchanged; the rows stop being outstanding. Without
        --apply it only reports what it would do. Each reservation is its own
        transaction and is recorded in finance_operator_actions. Runs with the
        application's database environment.

    python tools/finance_ledger_admin.py clear-latch --scope SCOPE --expect-reason REASON --apply
        Remove one unsafe latch, only if its reason is the one named, and
        record the action. Deleting a latch needs the owner role: run it with
        the MIGRATION login's database environment (the one Alembic uses);
        the command assumes the owner role exactly as a migration does. Clear
        a latch only after its cause is understood and corrected: the latch is
        what stops spending when a reservation's assumption failed.

    python tools/finance_ledger_admin.py pause-spending --apply
    python tools/finance_ledger_admin.py resume-spending --apply
        Emergency stop: record or lift the database-wide hold on new
        financial admissions (every provider, every scope). A pause waits for
        admissions already in progress to commit; every later admission is
        refused (503) until resume. Attempts admitted before the pause still
        settle. A repeat is a no-op. Both use the migration login's
        environment and the owner role. Neither clears any automatic latch or
        reverses a reservation.

    python tools/finance_ledger_admin.py compare-provider --provider P
            (--day YYYY-MM-DD | --month YYYY-MM) --provider-usd AMOUNT
            [--tolerance-usd T] [--tolerance-percent N] [--json]
        Read-only reconciliation against a figure the owner reads from the
        provider's own usage page (no network call is made): prints the
        ledger's exposure (reserved + settled) for that provider and UTC
        period, the provider's figure and the drift. The tolerance is the
        larger of T dollars (default 0.01) and N percent of the provider's
        figure (default 5). Runs with the application's database environment.

Exit codes:
  0 done (report: the ledger is consistent; compare-provider: within tolerance)
  1 unexpected error, rolled back
  2 refused: arguments, or the database is not enabled or not configured
  3 report: at least one bucket differs from its reservations
  4 the database role lacks the privilege for this command
  5 clear-latch: no latch on that scope with that reason (nothing changed)
  6 compare-provider: the provider reports MORE than the ledger beyond the
    tolerance (spend the ledger did not see: investigate, consider pausing)
  7 compare-provider: the ledger holds more than the provider reports beyond
    the tolerance (conservative over-charging, or usage not yet reported)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_INCONSISTENT = 3
EXIT_PRIVILEGE = 4
EXIT_NO_LATCH = 5
EXIT_PROVIDER_ABOVE_LEDGER = 6
EXIT_LEDGER_ABOVE_PROVIDER = 7
INSUFFICIENT_PRIVILEGE = "42501"
DEFAULT_TOLERANCE_USD = "0.01"
DEFAULT_TOLERANCE_PERCENT = 5


class Refused(Exception):
    pass


def _usd(microusd):
    return f"${microusd // 1_000_000}.{microusd % 1_000_000:06d}"


def _now(session):
    from sqlalchemy import func, select
    if session.get_bind().dialect.name == "postgresql":
        return session.scalar(select(func.clock_timestamp())).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def _bounded(session, assume_owner=False):
    """Fixed operator limits and, for latch clearing, the owner role."""
    from sqlalchemy import text
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SET LOCAL lock_timeout = '5s'"))
    session.execute(text("SET LOCAL statement_timeout = '30s'"))
    if assume_owner:
        from kalillac_db.migration_roles import migration_owner_role
        session.execute(text(f"SET LOCAL ROLE {migration_owner_role()}"))


def _limits():
    """The configured ceilings, or None when Financial Safeguards are off or
    their configuration does not load (the report then omits ceilings)."""
    try:
        from kalillac_finance.config import load_financial_config
        config = load_financial_config()
    except Exception:
        return None, "invalid"
    return (None, "off") if config is None else (config.limits, "on")


def report(factory, as_json, out):
    from kalillac_db.repositories import finance_admin, finance_spending_hold
    limits, state = _limits()
    with factory() as session, session.begin():
        finance_admin.read_snapshot(session)   # First: every read below sees one committed state.
        _bounded(session)
        now = _now(session)
        data = finance_admin.summary(session, now, limits)
        data["spending_hold"] = finance_spending_hold.status(session)
        data["anomalies"] = finance_admin.anomalies(session, now, limits, violations=data["violations"])
    data["configuration"] = state
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True), file=out)
    else:
        print(f"financial safeguards configuration: {state}", file=out)
        hold = data["spending_hold"]
        print("spending hold: " + ("paused" if hold["paused"] else "open")
              + (f", changed {hold['changed_at']}" if hold["changed_at"] else ""), file=out)
        for table in ("scopes", "providers"):
            for kind in ("day", "month"):
                for name, row in data[table][kind].items():
                    used = row["reserved"] + row["settled"]
                    ceiling = f" of {_usd(row['limit'])}" if "limit" in row else ""
                    print(f"{kind} {data['periods'][kind]} {name}: {_usd(used)}{ceiling} "
                          f"(reserved {_usd(row['reserved'])}, settled {_usd(row['settled'])}, "
                          f"overrun {_usd(row['overrun'])})", file=out)
        outstanding = data["outstanding"]
        print(f"outstanding reservations: {outstanding['count']} holding {_usd(outstanding['microusd'])}"
              + (f", oldest {outstanding['oldest']}" if outstanding["oldest"] else ""), file=out)
        print("unsafe latches: " + (", ".join(f"{scope}={reason}" for scope, reason in sorted(data["latches"].items()))
                                    or "none"), file=out)
        for found in data["anomalies"]:
            details = " ".join(f"{key}={value}" for key, value in found.items() if key not in ("kind", "severity"))
            print(f"{found['severity'].upper()} {found['kind']} {details}".rstrip(), file=out)
        for table, kind, start, name, bucket, reservations in data["violations"]:
            print(f"INCONSISTENT {table} {kind} {start} {name}: bucket {tuple(bucket)} "
                  f"reservations {tuple(reservations)}", file=out)
    if data["violations"]:
        print("finance_ledger_inconsistent", file=out)
        return EXIT_INCONSISTENT
    print("finance_ledger_consistent", file=out)
    return EXIT_OK


def resolve_stale(factory, hours, apply, out):
    from kalillac_db.repositories import finance_admin
    seconds = hours * 3600
    with factory() as session, session.begin():
        _bounded(session)
        ids = finance_admin.stale_ids(session, _now(session), seconds)
    if not apply:
        print(f"stale_reservations_found {len(ids)} (nothing changed; pass --apply to finalise them)", file=out)
        return EXIT_OK
    resolved = total = 0
    while ids:
        for reservation_id in ids:
            # One reservation per transaction: reservation row, then its buckets.
            with factory() as session, session.begin():
                _bounded(session)
                amount = finance_admin.resolve_stale(session, reservation_id, _now(session), seconds)
            if amount is not None:
                resolved, total = resolved + 1, total + amount
        with factory() as session, session.begin():
            _bounded(session)
            remaining = finance_admin.stale_ids(session, _now(session), seconds)
        if set(remaining) & set(ids):
            break  # A row that would not resolve must not loop forever.
        ids = remaining
    print(f"stale_reservations_resolved {resolved} charged {_usd(total)}", file=out)
    return EXIT_OK


def clear_latch(factory, scope, reason, out):
    from kalillac_db.repositories import finance_admin
    with factory() as session, session.begin():
        _bounded(session, assume_owner=True)
        cleared = finance_admin.clear_latch(session, scope, reason, _now(session))
    if not cleared:
        print("latch_not_found", file=out)
        return EXIT_NO_LATCH
    print(f"latch_cleared {scope} {reason}", file=out)
    return EXIT_OK


def set_spending_hold(factory, paused, out):
    from kalillac_db.repositories import finance_spending_hold

    with factory() as session, session.begin():
        _bounded(session, assume_owner=True)
        changed = finance_spending_hold.set_paused(session, paused, _now(session))
    state = "paused" if paused else "open"
    print(f"spending_hold {state}" + ("" if changed else " unchanged"), file=out)
    return EXIT_OK


def _period(day, month):
    """("day" | "month", its first date) from exactly one of --day YYYY-MM-DD and --month YYYY-MM."""
    from datetime import date
    import re
    if (day is None) == (month is None):
        raise Refused("give_exactly_one_of_day_or_month")
    if day is not None:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day, re.ASCII) is None:
            raise Refused("invalid_day")
        try:
            return "day", date.fromisoformat(day)
        except ValueError:
            raise Refused("invalid_day") from None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", month, re.ASCII) is None:
        raise Refused("invalid_month")
    try:
        return "month", date.fromisoformat(month + "-01")
    except ValueError:
        raise Refused("invalid_month") from None


def compare_provider(factory, args, out):
    """Ledger vs the provider's own figure for one provider and UTC period. No network call."""
    from kalillac_db.repositories import finance_admin
    from kalillac_finance.money import MAX_MICROUSD, MoneyError, parse_usd
    kind, start = _period(args.day, args.month)
    try:
        provider_microusd = parse_usd(args.provider_usd, maximum_microusd=MAX_MICROUSD)
        tolerance_microusd = parse_usd(args.tolerance_usd, maximum_microusd=MAX_MICROUSD)
    except MoneyError:
        raise Refused("invalid_amount") from None
    if not 0 <= args.tolerance_percent <= 100:
        raise Refused("tolerance_percent_out_of_range")
    with factory() as session, session.begin():
        finance_admin.read_snapshot(session)
        _bounded(session)
        ledger = finance_admin.provider_period(session, args.provider, kind, start)
    tolerance = max(tolerance_microusd, -(-provider_microusd * args.tolerance_percent // 100))
    drift = provider_microusd - ledger["exposure"]   # Positive: the provider billed more than the ledger holds.
    if drift > tolerance:
        verdict, code = "provider_above_ledger", EXIT_PROVIDER_ABOVE_LEDGER
    elif -drift > tolerance:
        verdict, code = "ledger_above_provider", EXIT_LEDGER_ABOVE_PROVIDER
    else:
        verdict, code = "within_tolerance", EXIT_OK
    data = {"provider": args.provider, "period": kind, "period_start": start.isoformat(),
            "provider_microusd": provider_microusd, "ledger": ledger, "drift_microusd": drift,
            "tolerance_microusd": tolerance, "verdict": verdict}
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True), file=out)
    else:
        sign = "-" if drift < 0 else ""
        print(f"{args.provider} {kind} {start.isoformat()}: provider {_usd(provider_microusd)}, "
              f"ledger {_usd(ledger['exposure'])} (settled {_usd(ledger['settled'])}, reserved "
              f"{_usd(ledger['reserved'])}, {ledger['outstanding']} outstanding), drift {sign}{_usd(abs(drift))}, "
              f"tolerance {_usd(tolerance)}", file=out)
    print("compare_provider " + verdict, file=out)
    return code


def _parser():
    parser = argparse.ArgumentParser(prog="finance_ledger_admin.py", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    reporting = commands.add_parser("report", allow_abbrev=False)
    reporting.add_argument("--json", action="store_true")
    stale = commands.add_parser("resolve-stale", allow_abbrev=False)
    stale.add_argument("--older-than-hours", type=int, required=True)
    stale.add_argument("--apply", action="store_true")
    latch = commands.add_parser("clear-latch", allow_abbrev=False)
    latch.add_argument("--scope", required=True, choices=("global", "free", "paid"))
    latch.add_argument("--expect-reason", required=True, choices=("overrun", "bound_exceeded", "headroom_exhausted"))
    latch.add_argument("--apply", action="store_true")
    for name in ("pause-spending", "resume-spending"):
        commands.add_parser(name, allow_abbrev=False).add_argument("--apply", action="store_true")
    compare = commands.add_parser("compare-provider", allow_abbrev=False)
    compare.add_argument("--provider", required=True, choices=("openai", "brave", "tavily"))
    compare.add_argument("--day")
    compare.add_argument("--month")
    compare.add_argument("--provider-usd", required=True)
    compare.add_argument("--tolerance-usd", default=DEFAULT_TOLERANCE_USD)
    compare.add_argument("--tolerance-percent", type=int, default=DEFAULT_TOLERANCE_PERCENT)
    compare.add_argument("--json", action="store_true")
    return parser


def run(argv, factory=None, out=None):
    out = out or sys.stdout
    try:
        args = _parser().parse_args(argv)
    except SystemExit as stop:
        return EXIT_OK if stop.code == 0 else EXIT_REFUSED
    try:
        if args.command == "resolve-stale" and not 1 <= args.older_than_hours <= 24 * 366:
            raise Refused("older_than_hours_out_of_range")
        if args.command in ("clear-latch", "pause-spending", "resume-spending") and not args.apply:
            raise Refused(args.command.replace("-", "_") + "_requires_apply")
        if factory is None:
            from kalillac_db.engine import get_session_factory
            factory = get_session_factory()
            if factory is None:
                raise Refused("database_not_enabled")
        if args.command == "report":
            return report(factory, args.json, out)
        if args.command == "resolve-stale":
            return resolve_stale(factory, args.older_than_hours, args.apply, out)
        if args.command in ("pause-spending", "resume-spending"):
            return set_spending_hold(factory, args.command == "pause-spending", out)
        if args.command == "compare-provider":
            return compare_provider(factory, args, out)
        return clear_latch(factory, args.scope, args.expect_reason, out)
    except Refused as refused:
        print("refused " + str(refused), file=out)
        return EXIT_REFUSED
    except Exception as error:
        # Never the exception text: it can carry connection details.
        original = getattr(error, "orig", None)
        if getattr(original, "sqlstate", None) == INSUFFICIENT_PRIVILEGE:
            print("insufficient_privilege", file=out)
            return EXIT_PRIVILEGE
        print("unexpected_error " + type(error).__name__, file=out)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))

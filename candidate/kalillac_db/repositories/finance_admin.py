"""Operator audit and reconciliation of the Financial Safeguards ledger.

Used by tools/finance_ledger_admin.py and, read-only (summary, anomalies,
account_exposure), by the operator administration API; the chat path never
calls it. Every function runs inside the caller's transaction and handles
financial and control metadata only: amounts, dates, scope and provider
names and opaque account ids, never an email, key or content.

    read_snapshot   make the caller's transaction one REPEATABLE READ, READ
                    ONLY snapshot (its first statement);
    verify          recompute every scope, provider and account bucket from
                    the reservation rows and report each difference;
    summary         exposure, outstanding reservations, latches and
                    violations for a report;
    anomalies       what needs an operator's attention, each with a kind and
                    a severity (needs read_snapshot, like summary);
    account_exposure  the accounts with the highest exposure this UTC day and
                    month;
    provider_period the ledger's exposure for one provider and UTC day or
                    month (reconciliation against the provider's own figure);
    stale_ids       outstanding reservations older than a cutoff;
    resolve_stale   finalise ONE of them at its full reserved amount, with an
                    operator-action record (call once per transaction, so the
                    lock order is exactly the application's: reservation row,
                    then buckets);
    clear_latch     remove one unsafe latch whose reason the operator names,
                    with an operator-action record. Only the owner role can
                    delete a latch.

Nothing here refunds money on a guess: a reservation whose outcome is unknown
is always charged in full.

verify and summary compare several reads (reservations, scope buckets,
provider buckets, latches). Under READ COMMITTED each statement sees the
latest commit, so a reservation settled between two of those reads appears
in one and not the other, and a consistent ledger is reported as
inconsistent (Codex audit D3). On PostgreSQL both therefore refuse to run
outside a REPEATABLE READ (or SERIALIZABLE), READ ONLY transaction: every read
then sees the same committed state, and the report can change nothing.
"""
from datetime import timedelta
import uuid

from sqlalchemy import case, delete, func, select, text

from ..models import (FinanceAccountBucket, FinanceLedgerBucket, FinanceOperatorAction, FinanceProviderBucket,
                      FinanceReservation, FinanceUnsafeLatch)
from . import finance_ledger, finance_spending_hold

# No request can still be in flight after this long, so an older outstanding
# reservation belongs to a process that died or lost its database.
MIN_STALE_SECONDS = 3600
SCOPES = ("global", "free", "paid")
PROVIDERS = ("openai", "brave", "tavily")
LATCH_REASONS = ("overrun", "bound_exceeded", "headroom_exhausted")
ZERO = (0, 0, 0)


class SnapshotRequired(RuntimeError):
    """A ledger comparison was attempted outside one stable, read-only snapshot."""


def read_snapshot(session):
    """Make the caller's new transaction a single REPEATABLE READ, READ ONLY snapshot. It must be the
    transaction's first statement. SQLite (development and tests) has one writer: nothing to set."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))


def _require_snapshot(session):
    if session.get_bind().dialect.name != "postgresql":
        return
    isolation, read_only = session.execute(text(
        "SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")).one()
    if isolation not in ("repeatable read", "serializable") or read_only != "on":
        raise SnapshotRequired("ledger comparisons need one REPEATABLE READ, READ ONLY snapshot")


def _account_name(scope, account_id):
    """The bucket name of an account bucket in verify(): "<scope>:<account id>"."""
    return f"{scope}:{account_id}"


def _expected(session):
    """{(table, period kind, period start, name): amounts} from reservations, for the scope, provider
    and account tables (an account bucket's name is "<scope>:<account id>")."""
    R = FinanceReservation
    reserved = func.coalesce(func.sum(case((R.state == "reserved", R.reserved_microusd), else_=0)), 0)
    settled = func.coalesce(func.sum(case((R.state == "settled", R.charged_microusd), else_=0)), 0)
    overrun = func.coalesce(func.sum(case((R.state == "settled", R.overrun_microusd), else_=0)), 0)
    expected = {}
    for kind, column in (("day", R.day), ("month", R.month)):
        rows = session.execute(select(column, R.scope, R.provider, R.account_id, reserved, settled, overrun)
                               .group_by(column, R.scope, R.provider, R.account_id))
        for start, scope, provider, account_id, *amounts in rows:
            keys = [("scope", kind, start, "global"), ("scope", kind, start, scope),
                    ("provider", kind, start, provider)]
            if account_id is not None:
                keys.append(("account", kind, start, _account_name(scope, account_id)))
            for key in keys:
                current = expected.get(key, ZERO)
                expected[key] = tuple(current[i] + int(amounts[i]) for i in range(3))
    return expected


def _actual(session):
    actual = {}
    for table, model, column in (("scope", FinanceLedgerBucket, FinanceLedgerBucket.scope),
                                 ("provider", FinanceProviderBucket, FinanceProviderBucket.provider)):
        for kind, start, name, *amounts in session.execute(select(
                model.period_kind, model.period_start, column, model.reserved_microusd, model.settled_microusd,
                model.overrun_microusd)):
            actual[(table, kind, start, name)] = tuple(int(v) for v in amounts)
    A = FinanceAccountBucket
    for kind, start, scope, account_id, *amounts in session.execute(select(
            A.period_kind, A.period_start, A.scope, A.account_id, A.reserved_microusd, A.settled_microusd,
            A.overrun_microusd)):
        actual[("account", kind, start, _account_name(scope, account_id))] = tuple(int(v) for v in amounts)
    return actual


def verify(session):
    """Every bucket that differs from the sum of its reservations, as
    (table, period kind, period start ISO date, name, bucket amounts,
    reservation amounts). An empty list means the ledger is consistent.
    On PostgreSQL it requires read_snapshot() (SnapshotRequired otherwise)."""
    _require_snapshot(session)
    expected, actual = _expected(session), _actual(session)
    return [(key[0], key[1], key[2].isoformat(), key[3], actual.get(key, ZERO), expected.get(key, ZERO))
            for key in sorted(set(expected) | set(actual), key=lambda k: (k[0], k[1], k[2], k[3]))
            if actual.get(key, ZERO) != expected.get(key, ZERO)]


def summary(session, now, limits=None):
    """A report for the current UTC day and month. `limits` (FinancialLimits)
    adds each bucket's ceiling when the configuration is available. On
    PostgreSQL it requires read_snapshot() (SnapshotRequired otherwise)."""
    _require_snapshot(session)
    day = now.date()
    periods = {"day": day, "month": day.replace(day=1)}
    actual = _actual(session)

    def bucket(table, kind, name):
        reserved, settled, overrun = actual.get((table, kind, periods[kind], name), ZERO)
        row = {"reserved": reserved, "settled": settled, "overrun": overrun}
        if limits is not None:
            row["limit"] = limits.limit(kind, name) if table == "scope" else limits.provider_limit(kind, name)
        return row

    R = FinanceReservation
    count, amount, oldest = session.execute(select(
        func.count(), func.coalesce(func.sum(R.reserved_microusd), 0), func.min(R.created_at)
    ).where(R.state == "reserved")).one()
    return {
        "periods": {kind: start.isoformat() for kind, start in periods.items()},
        "scopes": {kind: {scope: bucket("scope", kind, scope) for scope in SCOPES} for kind in periods},
        "providers": {kind: {provider: bucket("provider", kind, provider) for provider in PROVIDERS}
                      for kind in periods},
        "outstanding": {"count": int(count), "microusd": int(amount),
                        "oldest": oldest.isoformat() if oldest is not None else None},
        "latches": finance_ledger.latched_scopes(session),
        "violations": verify(session),
    }


def stale_ids(session, now, older_than_seconds, batch=200):
    """Ids of outstanding reservations created more than older_than_seconds ago, oldest first."""
    if type(older_than_seconds) is not int or older_than_seconds < MIN_STALE_SECONDS:
        raise ValueError("A stale reservation must be at least one hour old.")
    if type(batch) is not int or not 1 <= batch <= 1000:
        raise ValueError("Invalid batch size.")
    R = FinanceReservation
    cutoff = now - timedelta(seconds=older_than_seconds)
    return list(session.scalars(select(R.id).where(R.state == "reserved", R.created_at < cutoff)
                                .order_by(R.created_at, R.id).limit(batch)))


def resolve_stale(session, reservation_id, now, older_than_seconds):
    """Finalise one stale outstanding reservation at its full reserved amount
    and record the action. Returns the µUSD amount, or None when it is no
    longer outstanding or not (or no longer) old enough."""
    if type(older_than_seconds) is not int or older_than_seconds < MIN_STALE_SECONDS:
        raise ValueError("A stale reservation must be at least one hour old.")
    R = FinanceReservation
    created = session.scalar(select(R.created_at).where(R.id == reservation_id, R.state == "reserved"))
    if created is None:
        return None
    if created.tzinfo is None:  # SQLite returns naive UTC.
        created = created.replace(tzinfo=now.tzinfo)
    if created >= now - timedelta(seconds=older_than_seconds):
        return None
    resolved = finance_ledger.settle_at_reservation(session, reservation_id, now)
    if resolved is None:
        return None
    scope, amount = resolved
    session.add(FinanceOperatorAction(id=uuid.uuid4(), action="resolve_stale", scope=scope, reason=None,
                                      reservation_id=reservation_id, charged_microusd=amount, performed_at=now))
    session.flush()
    return amount


def clear_latch(session, scope, expected_reason, now):
    """Remove the unsafe latch on `scope` only if its reason is the one the
    operator names, and record the action. Returns False when there is no
    such latch (nothing changes)."""
    if scope not in SCOPES or expected_reason not in LATCH_REASONS:
        raise ValueError("Unknown latch scope or reason.")
    L = FinanceUnsafeLatch
    found = session.execute(select(L.reason, L.reservation_id).where(L.scope == scope).with_for_update()).first()
    if found is None or found[0] != expected_reason:
        return False
    session.execute(delete(L).where(L.scope == scope, L.reason == expected_reason))
    session.add(FinanceOperatorAction(id=uuid.uuid4(), action="clear_latch", scope=scope, reason=expected_reason,
                                      reservation_id=found[1], charged_microusd=0, performed_at=now))
    session.flush()
    return True


# --- operator attention, per-account exposure and provider reconciliation -------------------------

# A bucket at or above this share of its ceiling is reported as near its ceiling.
NEAR_CEILING_PERCENT = 80
MAX_ACCOUNT_ANOMALIES = 50
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _periods(now):
    day = now.date()
    return (("day", day), ("month", day.replace(day=1)))


def _iso(value):
    return value.isoformat() if value is not None else None


def _ceiling_severity(exposure, ceiling):
    """critical at or above the ceiling, warning at or above NEAR_CEILING_PERCENT of it, else None. A
    zero ceiling (a closed provider or scope) is only reported once something is charged to it."""
    if exposure >= ceiling:
        return "critical" if exposure > 0 else None
    if exposure * 100 >= ceiling * NEAR_CEILING_PERCENT:
        return "warning"
    return None


def anomalies(session, now, limits=None, *, violations=None):
    """What needs an operator's attention now, most severe first: a list of
    {"kind", "severity", **details}, JSON-safe, with no email, key or content.

    kind: latch, ledger_drift, stale_reservation, spending_hold, overrun,
    scope_near_ceiling, provider_near_ceiling, account_near_ceiling, and
    configuration (ceilings unavailable: limits is None). severity: critical,
    warning or info. On PostgreSQL it requires read_snapshot() first, like
    summary (SnapshotRequired otherwise). A caller that already computed ledger
    violations in this snapshot can pass them to avoid repeating the scan."""
    _require_snapshot(session)
    found = []

    def add(kind, severity, **details):
        found.append({"kind": kind, "severity": severity, **details})

    hold = finance_spending_hold.status(session)
    if hold["paused"]:
        add("spending_hold", "warning", paused=True, changed_at=hold["changed_at"])
    L = FinanceUnsafeLatch
    for scope, reason, latched_at in session.execute(select(L.scope, L.reason, L.latched_at).order_by(L.scope)):
        add("latch", "critical", scope=scope, reason=reason, latched_at=_iso(latched_at))
    if violations is None:
        violations = verify(session)
    for table, kind, start, name, bucket, reservations in violations:
        add("ledger_drift", "critical", table=table, period=kind, period_start=start, name=name,
            bucket=list(bucket), reservations=list(reservations))
    R = FinanceReservation
    cutoff = now - timedelta(seconds=MIN_STALE_SECONDS)
    count, held, oldest = session.execute(select(
        func.count(), func.coalesce(func.sum(R.reserved_microusd), 0), func.min(R.created_at)
    ).where(R.state == "reserved", R.created_at < cutoff)).one()
    if count:
        add("stale_reservation", "warning", count=int(count), microusd=int(held), oldest=_iso(oldest))
    actual = _actual(session)
    for kind, start in _periods(now):
        for scope in SCOPES:
            reserved, settled, overrun = actual.get(("scope", kind, start, scope), ZERO)
            if overrun > 0:
                add("overrun", "critical", period=kind, period_start=start.isoformat(), scope=scope,
                    overrun_microusd=overrun)
    if limits is None:
        add("configuration", "info", detail="ceilings_unavailable")
    else:
        for kind, start in _periods(now):
            for table, names, ceiling in (("scope", SCOPES, limits.limit), ("provider", PROVIDERS, limits.provider_limit)):
                for name in names:
                    reserved, settled, _overrun = actual.get((table, kind, start, name), ZERO)
                    limit = ceiling(kind, name)
                    severity = _ceiling_severity(reserved + settled, limit)
                    if severity is not None:
                        add(table + "_near_ceiling", severity, period=kind, period_start=start.isoformat(),
                            **{table: name}, exposure_microusd=reserved + settled, limit_microusd=limit)
        if getattr(limits, "account_exposure", None) is not None:
            near = []
            for row in _account_rows(session, now, None):
                limit = limits.account_limit(row["period"], row["scope"])
                severity = _ceiling_severity(row["exposure_microusd"], limit)
                if severity is not None:
                    near.append({"kind": "account_near_ceiling", "severity": severity, **row,
                                 "limit_microusd": limit})
            near.sort(key=lambda a: (_SEVERITY_ORDER[a["severity"]], -a["exposure_microusd"], a["account_id"]))
            found.extend(near[:MAX_ACCOUNT_ANOMALIES])
    found.sort(key=lambda a: _SEVERITY_ORDER[a["severity"]])  # Stable: kinds keep their order.
    return found


def _account_rows(session, now, limit):
    A = FinanceAccountBucket
    exposure = A.reserved_microusd + A.settled_microusd
    rows = []
    for kind, start in _periods(now):
        query = (select(A.account_id, A.scope, A.reserved_microusd, A.settled_microusd, A.overrun_microusd)
                 .where(A.period_kind == kind, A.period_start == start)
                 .order_by(exposure.desc(), A.account_id, A.scope))
        if limit is not None:
            query = query.limit(limit)
        for account_id, scope, reserved, settled, overrun in session.execute(query):
            rows.append({"account_id": str(account_id), "period": kind, "period_start": start.isoformat(),
                         "scope": scope, "reserved_microusd": int(reserved), "settled_microusd": int(settled),
                         "overrun_microusd": int(overrun), "exposure_microusd": int(reserved) + int(settled)})
    return rows


def account_exposure(session, now, limit=20):
    """The `limit` accounts with the highest exposure (reserved + settled) in the current UTC day, then
    the `limit` highest in the current UTC month: dicts with account_id (text), period, period_start,
    scope and the µUSD amounts. Anonymous traffic has no account bucket and never appears."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Invalid account limit.")
    return _account_rows(session, now, limit)


def provider_period(session, provider, kind, start):
    """The ledger's figures for one provider in one UTC day or month (start: its first day):
    {"reserved", "settled", "overrun", "exposure", "outstanding"} in µUSD (outstanding: a count)."""
    if provider not in PROVIDERS or kind not in ("day", "month"):
        raise ValueError("Unknown provider or period.")
    if kind == "month" and start.day != 1:
        raise ValueError("A month starts on its first day.")
    P, R = FinanceProviderBucket, FinanceReservation
    row = session.execute(select(P.reserved_microusd, P.settled_microusd, P.overrun_microusd).where(
        P.period_kind == kind, P.period_start == start, P.provider == provider)).one_or_none()
    reserved, settled, overrun = (int(v) for v in row) if row is not None else ZERO
    column = R.day if kind == "day" else R.month
    outstanding = session.scalar(select(func.count()).where(
        R.provider == provider, column == start, R.state == "reserved"))
    return {"reserved": reserved, "settled": settled, "overrun": overrun, "exposure": reserved + settled,
            "outstanding": int(outstanding)}

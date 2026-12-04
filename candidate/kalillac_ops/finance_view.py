"""The financial safeguards as monitoring sees them: no account identifier ever read (finding F-3).

kalillac_db.repositories.finance_admin.anomalies is the operator's report: it reconciles every account bucket
and names the accounts near their ceilings, so it must read `account_id`. Monitoring only needs to know that
something is wrong, so the monitoring login is granted every finance column EXCEPT `account_id`
(deploy/ops/monitor-role.sql.template; kalillac_ops.monitor_role.verify refuses a login that can read it), and
this module computes the same kinds of findings without referencing that column:

* spending_hold, latch, stale_reservation, overrun, scope/provider_near_ceiling: exactly as finance_admin
  computes them (none of them involves an account);
* ledger_drift: the scope ("global" and per scope) and provider buckets against the sum of their reservations,
  as finance_admin.verify does for those tables. Per-account buckets are not reconciled here: that needs the
  account identifier, and stays in the operator's finance report (tools/finance_ledger_admin.py), which the
  incident runbook runs whenever monitoring reports a finance concern. Every reserved or charged amount is still
  covered by the global and scope buckets, so drift in money is still detected;
* account_near_ceiling: from the account buckets' amounts alone (period, scope, amounts; no identifier), so the
  finding says how many accounts are near a ceiling, never which.

Like finance_admin it needs one REPEATABLE READ, READ ONLY snapshot (finance_admin.read_snapshot first).
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import case, func, select

from kalillac_db.models import (FinanceAccountBucket, FinanceLedgerBucket, FinanceProviderBucket, FinanceReservation,
                                FinanceUnsafeLatch)
from kalillac_db.repositories import finance_admin as admin
from kalillac_db.repositories import finance_spending_hold

# What the monitoring login may read of the two account-keyed tables (everything but account_id).
RESERVATION_COLUMNS = ("id", "provider", "scope", "day", "month", "reserved_microusd", "state", "charged_microusd",
                       "overrun_microusd", "bound_exceeded", "basis", "created_at", "resolved_at")
ACCOUNT_BUCKET_COLUMNS = ("period_kind", "period_start", "scope", "reserved_microusd", "settled_microusd",
                          "overrun_microusd")
ACCOUNT_KEYED = {"finance_reservations": RESERVATION_COLUMNS, "finance_account_buckets": ACCOUNT_BUCKET_COLUMNS}


def _expected(session):
    """{(table, kind, start, name): amounts} for the scope and provider tables, from reservations, without
    account_id (finance_admin._expected minus the account key)."""
    R = FinanceReservation
    reserved = func.coalesce(func.sum(case((R.state == "reserved", R.reserved_microusd), else_=0)), 0)
    settled = func.coalesce(func.sum(case((R.state == "settled", R.charged_microusd), else_=0)), 0)
    overrun = func.coalesce(func.sum(case((R.state == "settled", R.overrun_microusd), else_=0)), 0)
    expected = {}
    for kind, column in (("day", R.day), ("month", R.month)):
        for start, scope, provider, *amounts in session.execute(
                select(column, R.scope, R.provider, reserved, settled, overrun).group_by(column, R.scope, R.provider)):
            for key in (("scope", kind, start, "global"), ("scope", kind, start, scope),
                        ("provider", kind, start, provider)):
                current = expected.get(key, admin.ZERO)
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
    return actual


def anomalies(session, now, limits=None):
    """[{"kind", "severity", ...}] like finance_admin.anomalies, with no account identifier read or returned."""
    admin._require_snapshot(session)
    found = []

    def add(kind, severity, **details):
        found.append({"kind": kind, "severity": severity, **details})

    hold = finance_spending_hold.status(session)
    if hold["paused"]:
        add("spending_hold", "warning", paused=True)
    L = FinanceUnsafeLatch
    for scope, reason in session.execute(select(L.scope, L.reason).order_by(L.scope)):
        add("latch", "critical", scope=scope, reason=reason)
    expected, actual = _expected(session), _actual(session)
    for key in sorted(set(expected) | set(actual), key=lambda k: (k[0], k[1], k[2], k[3])):
        if actual.get(key, admin.ZERO) != expected.get(key, admin.ZERO):
            add("ledger_drift", "critical", table=key[0], period=key[1])
    R = FinanceReservation
    cutoff = now - timedelta(seconds=admin.MIN_STALE_SECONDS)
    count = session.execute(select(func.count()).select_from(R).where(R.state == "reserved",
                                                                       R.created_at < cutoff)).scalar_one()
    if count:
        add("stale_reservation", "warning", count=int(count))
    for kind, start in admin._periods(now):
        for scope in admin.SCOPES:
            if actual.get(("scope", kind, start, scope), admin.ZERO)[2] > 0:
                add("overrun", "critical", period=kind, scope=scope)
    if limits is None:
        add("configuration", "info", detail="ceilings_unavailable")
        return found
    for kind, start in admin._periods(now):
        for table, names, ceiling in (("scope", admin.SCOPES, limits.limit),
                                      ("provider", admin.PROVIDERS, limits.provider_limit)):
            for name in names:
                reserved, settled, _overrun = actual.get((table, kind, start, name), admin.ZERO)
                severity = admin._ceiling_severity(reserved + settled, ceiling(kind, name))
                if severity is not None:
                    add(table + "_near_ceiling", severity, period=kind, **{table: name})
    if getattr(limits, "account_exposure", None) is not None:
        A = FinanceAccountBucket
        near = 0
        for kind, start in admin._periods(now):
            for scope, reserved, settled in session.execute(
                    select(A.scope, A.reserved_microusd, A.settled_microusd)
                    .where(A.period_kind == kind, A.period_start == start)):
                if admin._ceiling_severity(int(reserved) + int(settled), limits.account_limit(kind, scope)) is not None:
                    near += 1
                    if near <= admin.MAX_ACCOUNT_ANOMALIES:
                        add("account_near_ceiling", "warning", period=kind, scope=scope)
    return found

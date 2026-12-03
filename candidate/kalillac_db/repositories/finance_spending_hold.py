"""The database-wide financial admission hold, independent of automatic safety latches.

The operator pauses or resumes all new financial admissions (every provider,
every scope) with tools/finance_ledger_admin.py pause-spending/resume-spending.
The latest finance_spending_holds row decides; no row means open.

Boundary (PostgreSQL): every admission takes a SHARED transaction advisory lock
on _ADMISSION_GATE before reading the hold, and keeps it until it commits; the
operator takes the same lock EXCLUSIVELY before appending a row. A pause
therefore waits for admissions already reading the hold to commit, and every
admission ordered after the pause commits reads it and is refused. Admissions
committed before the pause keep their leases and still settle or release.
A hold that cannot be read (missing table, no privilege, timeout) refuses the
admission: the caller's transaction fails and nothing is dispatched.

The application role may read finance_spending_holds but never write it
(migration 0031); set_paused runs as the owner role.
"""
from sqlalchemy import select, text

from ..models.finance_spending_hold import FinanceSpendingHold

_ADMISSION_GATE = 0x4B414C4C41434801


def _lock(session, *, operator):
    if session.get_bind().dialect.name != "postgresql":
        return
    statement = (text("SELECT current_setting('transaction_isolation'), pg_advisory_xact_lock(:gate)")
                 if operator else
                 text("SELECT current_setting('transaction_isolation'), pg_advisory_xact_lock_shared(:gate)"))
    isolation = session.execute(statement, {"gate": _ADMISSION_GATE}).scalar_one()
    if isolation != "read committed":
        raise RuntimeError("financial admission requires read committed")


def status(session, *, include_revision=False):
    """{"paused": bool, "changed_at": ISO-8601 text or None}."""
    row = session.execute(select(FinanceSpendingHold.paused, FinanceSpendingHold.occurred_at, FinanceSpendingHold.id)
                          .order_by(FinanceSpendingHold.id.desc()).limit(1)).one_or_none()
    if row is None:
        return {"paused": False, "changed_at": None, **({"revision": 0} if include_revision else {})}
    if type(row.paused) is not bool:
        raise RuntimeError("unreadable spending hold")
    result = {"paused": row.paused, "changed_at": row.occurred_at.isoformat()}
    if include_revision:
        result["revision"] = row.id
    return result


def require_spending_open(session):
    """Take the shared hold boundary before admitting an attempt. Keep it through commit."""
    from kalillac_routing.provider_controls import CeilingUnavailable

    _lock(session, operator=False)
    if status(session)["paused"]:
        print("WARN: FINANCE_ADMISSION_REFUSED", "reason=spending_hold")
        raise CeilingUnavailable()


def set_paused(session, paused, now):
    """Append one audited transition as the owner. A repeat (also a concurrent one) is a no-op: False."""
    if type(paused) is not bool:
        raise ValueError("paused must be a bool")
    _lock(session, operator=True)
    if status(session)["paused"] == paused:
        return False
    session.add(FinanceSpendingHold(paused=paused, occurred_at=now))
    session.flush()
    return True


def change_at_revision(session, paused, revision, now):
    """Apply an audited admin decision on the caller's open transaction."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SET LOCAL lock_timeout = '5s'"))
        session.execute(text("SET LOCAL statement_timeout = '30s'"))
        return session.scalar(text("SELECT kalillac.commercial_change_spending_hold(:paused, :revision, :now)"),
                              {"paused": paused, "revision": revision, "now": now})

    # SQLite serializes writes. The caller has already inserted the audit
    # intent in this transaction, acquiring the write lock before this read.
    latest = status(session, include_revision=True)
    if latest["revision"] != revision:
        return "hold_revision_changed"
    session.add(FinanceSpendingHold(paused=paused, occurred_at=now))
    session.flush()
    if latest["paused"] == paused:
        return "unchanged"
    return "paused" if paused else "resumed"

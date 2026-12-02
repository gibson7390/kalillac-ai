"""The database-wide financial admission hold, independent of automatic safety latches."""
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


def status(session):
    row = session.execute(select(FinanceSpendingHold.paused, FinanceSpendingHold.occurred_at)
                          .order_by(FinanceSpendingHold.id.desc()).limit(1)).one_or_none()
    if row is None:
        return {"paused": False, "changed_at": None}
    return {"paused": row.paused, "changed_at": row.occurred_at.isoformat()}


def require_spending_open(session):
    """Take the shared hold boundary before admitting an attempt. Keep it through commit."""
    from kalillac_routing.provider_controls import CeilingUnavailable

    _lock(session, operator=False)
    if status(session)["paused"]:
        raise CeilingUnavailable()


def set_paused(session, paused, now):
    """Append one audited transition as the owner. Concurrent repeats are no-ops."""
    _lock(session, operator=True)
    if status(session)["paused"] == paused:
        return False
    session.add(FinanceSpendingHold(paused=paused, occurred_at=now))
    session.flush()
    return True

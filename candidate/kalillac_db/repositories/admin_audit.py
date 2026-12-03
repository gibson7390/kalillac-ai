"""The owner administration audit (migration 0032): append and read, never update or delete.

Used only by the private owner administration process (kalillac_admin). Each function runs inside the
caller's transaction. Rows carry fixed codes and ids only (see kalillac_db.models.admin_audit_event).
"""
from __future__ import annotations

import uuid

from sqlalchemy import select

from ..models.admin_audit_event import ACTIONS, MAX_ATTEMPTS, PHASES, TARGET_KINDS, AdminAuditEvent


def append(session, *, operation_id, phase, actor, action, target_kind, target_id, detail, outcome, now, attempt=1):
    if phase not in PHASES or action not in ACTIONS or target_kind not in TARGET_KINDS:
        raise ValueError("Unknown audit phase, action or target kind.")
    if (phase == "intent") != (outcome is None):
        raise ValueError("An intent has no outcome; an outcome has one.")
    if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
        raise ValueError("Attempt out of range.")
    session.add(AdminAuditEvent(id=uuid.uuid4(), operation_id=operation_id, attempt=attempt, phase=phase, actor=actor,
                                action=action, target_kind=target_kind, target_id=target_id, detail=detail,
                                outcome=outcome, occurred_at=now))
    session.flush()


def for_operation(session, operation_id):
    """{attempt: {phase: row}} recorded for this operation id (empty when it was never used)."""
    rows = session.scalars(select(AdminAuditEvent).where(AdminAuditEvent.operation_id == operation_id))
    attempts = {}
    for row in rows:
        attempts.setdefault(row.attempt, {})[row.phase] = row
    return attempts


def as_dict(row):
    return {"id": str(row.id), "operation_id": str(row.operation_id), "attempt": row.attempt, "phase": row.phase,
            "actor": row.actor, "action": row.action, "target_kind": row.target_kind, "target_id": row.target_id,
            "detail": None if row.action == "support_note" else row.detail, "outcome": row.outcome, "occurred_at": row.occurred_at.isoformat()}


def recent(session, *, target_kind=None, target_id=None, action=None, before=None, limit=50):
    """Newest first, keyset-paginated on (occurred_at, id): (items, next cursor or None)."""
    A = AdminAuditEvent
    query = select(A)
    if target_kind is not None:
        query = query.where(A.target_kind == target_kind)
    if target_id is not None:
        query = query.where(A.target_id == target_id)
    if action is not None:
        query = query.where(A.action == action)
    if before is not None:
        occurred, last_id = before
        query = query.where((A.occurred_at < occurred) | ((A.occurred_at == occurred) & (A.id < last_id)))
    rows = list(session.scalars(query.order_by(A.occurred_at.desc(), A.id.desc()).limit(limit + 1)))
    cursor = (rows[limit - 1].occurred_at, rows[limit - 1].id) if len(rows) > limit else None
    return [as_dict(r) for r in rows[:limit]], cursor

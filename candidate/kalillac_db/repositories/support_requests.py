"""Support requests (migration 0032): the customer's own view and the owner administration view.

Every function runs inside the caller's transaction. The customer functions (create, list_own) never read
internal notes or another account's requests; the administration functions are used only by the private
owner administration process (kalillac_admin). Lists never carry a contact email or the message: those
appear only in the single-request view (detail), for the operator handling it.
"""
from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import func, select, update

from ..models.support_request import (CATEGORIES, NOTE_MAX, STATUSES, SupportRequest, SupportRequestNote)

LIST_MAX = 200


def create(session, *, user_id, contact_email, category, subject, body, now, throttled=False):
    """Insert one open request; its id. Values are validated by the caller (kalillac_support.router) and
    again by the table's check constraints. throttled: a signed-out request over its address's limit."""
    if category not in CATEGORIES:
        raise ValueError("Unknown support category.")
    request = SupportRequest(id=uuid.uuid4(), user_id=user_id, signed_in=user_id is not None,
                             contact_email=contact_email, category=category, status="open", subject=subject,
                             body=body, throttled=bool(throttled), created_at=now, updated_at=now)
    session.add(request)
    session.flush()
    return request.id


def _iso(value):
    return None if value is None else value.isoformat()


def list_own(session, user_id, limit=50):
    """The account's own requests, newest first: what the customer may see (never notes or the email)."""
    S = SupportRequest
    rows = session.execute(select(S.id, S.category, S.status, S.subject, S.created_at, S.updated_at)
                           .where(S.user_id == user_id).order_by(S.created_at.desc(), S.id).limit(limit)).all()
    return [{"id": str(r.id), "category": r.category, "status": r.status, "subject": r.subject,
             "created_at": _iso(r.created_at), "updated_at": _iso(r.updated_at)} for r in rows]


def _summary(row):
    return {"id": str(row.id), "account_id": None if row.user_id is None else str(row.user_id),
            "signed_in": row.signed_in, "has_contact_email": row.has_contact_email, "throttled": row.throttled,
            "category": row.category,
            "status": row.status, "subject": row.subject, "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at)}


def _summary_columns():
    S = SupportRequest
    return (S.id, S.user_id, S.signed_in, S.contact_email.is_not(None).label("has_contact_email"), S.throttled,
            S.category, S.status, S.subject, S.created_at, S.updated_at)


def admin_list(session, *, statuses=None, categories=None, account_id=None, throttled=None, before=None, limit=50):
    """Newest first, keyset-paginated on (created_at, id): (items, next cursor or None). `before` is the
    previous page's cursor (created_at, id). No email and no message here. throttled: None for all, or
    only requests with (True) or without (False) the over-limit flag."""
    S = SupportRequest
    query = select(*_summary_columns())
    if statuses:
        query = query.where(S.status.in_(tuple(statuses)))
    if categories:
        query = query.where(S.category.in_(tuple(categories)))
    if account_id is not None:
        query = query.where(S.user_id == account_id)
    if throttled is not None:
        query = query.where(S.throttled.is_(bool(throttled)))
    if before is not None:
        created, last_id = before
        query = query.where((S.created_at < created) | ((S.created_at == created) & (S.id < last_id)))
    rows = session.execute(query.order_by(S.created_at.desc(), S.id.desc()).limit(limit + 1)).all()
    items = [_summary(r) for r in rows[:limit]]
    cursor = (rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return items, cursor


def detail(session, request_id):
    """One request for the operator handling it: with the contact email, the message and the internal
    notes. None if absent."""
    S = SupportRequest
    row = session.execute(select(*_summary_columns(), S.contact_email, S.body).where(S.id == request_id)
                          ).one_or_none()
    if row is None:
        return None
    N = SupportRequestNote
    notes = session.execute(select(N.id, N.author, N.note, N.created_at).where(N.request_id == request_id)
                            .order_by(N.created_at, N.id)).all()
    return {**_summary(row), "contact_email": row.contact_email, "message": row.body,
            "internal_notes": [{"id": str(n.id), "author": n.author, "note": n.note,
                                "created_at": _iso(n.created_at)} for n in notes]}


def status_of(session, request_id, *, lock=False):
    query = select(SupportRequest.status).where(SupportRequest.id == request_id)
    if lock:
        query = query.with_for_update()
    return session.scalar(query)


def set_status(session, request_id, status, now):
    """'updated', 'unchanged' or 'not_found'. Locks the row first."""
    if status not in STATUSES:
        raise ValueError("Unknown support status.")
    current = status_of(session, request_id, lock=True)
    if current is None:
        return "not_found"
    if current == status:
        return "unchanged"
    session.execute(update(SupportRequest).where(SupportRequest.id == request_id)
                    .values(status=status, updated_at=now))
    return "updated"


def add_note(session, request_id, author, note, now):
    """Append one internal note; 'added' or 'not_found'."""
    if not isinstance(note, str) or not 1 <= len(note) <= NOTE_MAX:
        raise ValueError("Invalid note.")
    if status_of(session, request_id) is None:
        return "not_found"
    session.add(SupportRequestNote(id=uuid.uuid4(), request_id=request_id, author=author, note=note,
                                   created_at=now))
    session.flush()
    return "added"


def counts(session, *, now: datetime | None = None, stale_before: datetime | None = None):
    """Counts by status and by category (all statuses), and open requests older than stale_before."""
    S = SupportRequest
    by_status = {str(k): int(v) for k, v in session.execute(
        select(S.status, func.count()).group_by(S.status)).all()}
    by_category = {str(k): int(v) for k, v in session.execute(
        select(S.category, func.count()).where(S.status.not_in(("resolved", "closed")))
        .group_by(S.category)).all()}
    result = {"by_status": dict(sorted(by_status.items())), "unresolved_by_category": dict(sorted(by_category.items()))}
    if stale_before is not None:
        result["open_older_than_threshold"] = int(session.scalar(
            select(func.count()).select_from(S).where(S.status == "open", S.created_at < stale_before)))
    return result


def open_counts_by_account(session, account_ids, category=None):
    """{account id: number of unresolved requests} for the given accounts."""
    if not account_ids:
        return {}
    S = SupportRequest
    query = select(S.user_id, func.count()).where(S.user_id.in_(tuple(account_ids)),
                                                  S.status.not_in(("resolved", "closed")))
    if category is not None:
        query = query.where(S.category == category)
    return {row[0]: int(row[1]) for row in session.execute(query.group_by(S.user_id)).all()}

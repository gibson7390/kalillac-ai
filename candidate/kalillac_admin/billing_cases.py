"""Billing case review for the administration API: the same rules as tools/billing_cases.py.

A case is a refund or dispute (or any later kind) Stripe reported through a verified webhook. Kalillac
issues no refund and changes no entitlement because of a case: the operator decides in Stripe and records
here that the case was seen (acknowledge) or settled (close). The transitions are exactly the CLI's
(tests/test_owner_admin.py checks they stay equal).
"""
from __future__ import annotations

from sqlalchemy import select

from kalillac_db.models import BillingCase

from .queries import iso

TRANSITIONS = {"acknowledge": ("open",), "close": ("open", "acknowledged")}
TARGET = {"acknowledge": "acknowledged", "close": "closed"}
REVIEW_STATUSES = ("open", "acknowledged", "closed")


def _summary(case):
    return {"id": str(case.id), "kind": case.kind, "provider_status": case.provider_status,
            "review_status": case.review_status, "linked": case.user_id is not None,
            "account_id": None if case.user_id is None else str(case.user_id),
            "provider_object_id": case.provider_object_id, "reason": case.reason,
            "opened_at": iso(case.opened_at), "updated_at": iso(case.updated_at)}


def list_cases(session, *, statuses=None, after=None, limit=50):
    """Oldest first, keyset-paginated on (opened_at, id): (items, next cursor). Default: not closed."""
    C = BillingCase
    query = select(C)
    query = query.where(C.review_status.in_(tuple(statuses))) if statuses else query.where(C.review_status != "closed")
    if after is not None:
        opened, last_id = after
        query = query.where((C.opened_at > opened) | ((C.opened_at == opened) & (C.id > last_id)))
    rows = list(session.scalars(query.order_by(C.opened_at, C.id).limit(limit + 1)))
    cursor = (rows[limit - 1].opened_at, rows[limit - 1].id) if len(rows) > limit else None
    return [_summary(c) for c in rows[:limit]], cursor


def show(session, case_id):
    case = session.get(BillingCase, case_id)
    if case is None:
        return None
    return {**_summary(case), "charge_id": case.charge_id, "customer_id": case.customer_id,
            "last_event_id": case.last_event_id}


def transition(session, case_id, command):
    """acknowledged | closed | invalid_transition | not_found, under the case's row lock."""
    case = session.get(BillingCase, case_id, with_for_update=True)
    if case is None:
        return "not_found"
    if case.review_status not in TRANSITIONS[command]:
        return "invalid_transition"
    case.review_status = TARGET[command]
    session.flush()
    return TARGET[command]

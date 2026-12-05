"""Read-only queries of the administration API: subscriptions, one account's billing, closures and the
billing anomalies. Each runs inside the caller's (read-only) transaction.

Only identity, billing, entitlement, billing-case, support and audit tables are read here. Lists carry
account ids and states, never an email address; the single-account view (account_detail) is the only
place the account's email appears.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select

from kalillac_billing.closure import closure_blockers
from kalillac_db.models import (AccountBilling, AccountEntitlement, AccountSession, BillingCase,
                                StripeWebhookEvent, User)
from kalillac_db.models.support_request import SupportRequest
from kalillac_db.repositories import admin_audit, support_requests

PAYING = ("active", "trialing", "past_due")
TERMINAL = ("canceled", "incomplete_expired")
SEVERITIES = ("critical", "warning", "info")
ANOMALY_LIMIT = 500


def _subscription_resolved(status, cancel_at_period_end):
    try:
        from kalillac_billing.closure import subscription_resolved
    except ImportError:
        return status in TERMINAL
    return subscription_resolved(status, cancel_at_period_end)


def _subscription_unresolved_sql():
    """kalillac_billing.closure's subscription rule as SQL, so it applies before any LIMIT: a linked
    subscription (any status, including none recorded) that is neither terminal nor active/trialing and set
    to end at its period end."""
    try:
        from kalillac_billing.closure import ENDING_STATUSES, TERMINAL_STATUSES
    except ImportError:
        ENDING_STATUSES, TERMINAL_STATUSES = (), TERMINAL
    B = AccountBilling
    resolved = or_(B.subscription_status.in_(sorted(TERMINAL_STATUSES)),
                   and_(B.subscription_status.in_(sorted(ENDING_STATUSES)), B.cancel_at_period_end.is_(True)))
    return and_(B.stripe_subscription_id.is_not(None), or_(B.subscription_status.is_(None), ~resolved))


def iso(value):
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is None:      # SQLite (tests) stores naive UTC.
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _paid_now(now):
    E = AccountEntitlement
    return and_(E.tier == "paid", or_(E.expires_at.is_(None), E.expires_at > now))


# --- subscriptions -------------------------------------------------------------------------------------


def subscription_summary(session, now, expiring_days=7):
    B, E = AccountBilling, AccountEntitlement
    by_status = {str(s): int(c) for s, c in session.execute(
        select(B.subscription_status, func.count()).where(B.subscription_status.is_not(None))
        .group_by(B.subscription_status)).all()}
    count = lambda *where: int(session.scalar(select(func.count()).select_from(B).where(*where)))  # noqa: E731
    soon = now + timedelta(days=expiring_days)
    return {
        "by_status": dict(sorted(by_status.items())),
        "cancel_scheduled": count(B.cancel_at_period_end.is_(True), B.subscription_status.in_(PAYING)),
        "past_due": count(B.subscription_status == "past_due"),
        "pending_checkouts": count(B.checkout_attempt_id.is_not(None)),
        "paid_entitlements_now": int(session.scalar(select(func.count()).select_from(E).where(_paid_now(now)))),
        "paid_expiring_soon": int(session.scalar(select(func.count()).select_from(E).where(
            E.tier == "paid", E.expires_at.is_not(None), E.expires_at > now, E.expires_at <= soon))),
        "expiring_window_days": expiring_days,
    }


def _subscription_row(row, now):
    expires = row.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return {
        "account_id": str(row.user_id), "subscription_status": row.subscription_status,
        "price_id": row.stripe_price_id, "current_period_end": iso(row.current_period_end),
        "cancel_at_period_end": bool(row.cancel_at_period_end), "pending_checkout": row.checkout_attempt_id is not None,
        "entitlement_tier": row.tier, "entitlement_expires_at": iso(row.expires_at),
        "entitlement_effective": ("paid" if row.tier == "paid" and (expires is None or expires > now) else "free"),
        "deletion_requested": row.deletion_requested_at is not None, "quarantined": row.quarantined_at is not None,
    }


def subscription_list(session, now, *, status=None, cancel_scheduled=None, after=None, limit=50):
    """Keyset-paginated by account id: (items, next cursor or None). status "none" selects rows without a
    subscription status."""
    B, E = AccountBilling, AccountEntitlement
    query = (select(B.user_id, B.subscription_status, B.stripe_price_id, B.current_period_end,
                    B.cancel_at_period_end, B.checkout_attempt_id, E.tier, E.expires_at,
                    User.deletion_requested_at, User.quarantined_at)
             .join(User, User.id == B.user_id).outerjoin(E, E.user_id == B.user_id))
    if status == "none":
        query = query.where(B.subscription_status.is_(None))
    elif status is not None:
        query = query.where(B.subscription_status == status)
    if cancel_scheduled is not None:
        query = query.where(B.cancel_at_period_end.is_(cancel_scheduled))
    if after is not None:
        query = query.where(B.user_id > after)
    rows = session.execute(query.order_by(B.user_id).limit(limit + 1)).all()
    items = [_subscription_row(r, now) for r in rows[:limit]]
    return items, (rows[limit - 1].user_id if len(rows) > limit else None)


def account_detail(session, account_id, now):
    """One account's identity state, billing, entitlement, billing cases, support requests and the audit of
    actions taken on it; None if absent. The only view with the account's email."""
    user = session.execute(select(User.id, User.email, User.created_at, User.is_active, User.email_verified_at,
                                  User.quarantined_at, User.deletion_requested_at)
                           .where(User.id == account_id)).one_or_none()
    if user is None:
        return None
    B, E = AccountBilling, AccountEntitlement
    billing = session.execute(select(
        B.stripe_customer_id, B.stripe_subscription_id, B.stripe_price_id, B.subscription_status,
        B.cancel_at_period_end, B.current_period_end, B.checkout_attempt_id, B.checkout_attempt_created_at,
        B.checkout_session_expires_at, B.stripe_checkout_session_id, B.checkout_session_deadline,
        B.checkout_escalation, B.checkout_customer_id, B.updated_at).where(B.user_id == account_id)
    ).one_or_none()
    blockers = closure_blockers(billing, now)
    entitlement = session.execute(select(E.tier, E.source, E.expires_at, E.updated_at)
                                  .where(E.user_id == account_id)).one_or_none()
    effective = "free"
    if entitlement is not None and entitlement.tier == "paid":
        expires = entitlement.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        effective = "paid" if expires is None or expires > now else "free"
    live = session.scalar(select(func.count()).select_from(AccountSession).where(
        AccountSession.user_id == account_id, AccountSession.revoked_at.is_(None), AccountSession.expires_at > now))
    cases = session.execute(select(BillingCase.id, BillingCase.kind, BillingCase.provider_status,
                                   BillingCase.review_status, BillingCase.opened_at)
                            .where(BillingCase.user_id == account_id).order_by(BillingCase.opened_at.desc())
                            .limit(50)).all()
    requests, _ = support_requests.admin_list(session, account_id=account_id, limit=50)
    audit, _ = admin_audit.recent(session, target_kind="account", target_id=str(account_id), limit=50)
    return {
        "account": {"id": str(user.id), "email": user.email, "created_at": iso(user.created_at),
                    "active": user.is_active, "email_verified": user.email_verified_at is not None,
                    "quarantined_at": iso(user.quarantined_at), "deletion_requested_at": iso(user.deletion_requested_at),
                    "live_sessions": int(live)},
        "billing": None if billing is None else {
            "stripe_customer_id": billing.stripe_customer_id, "stripe_subscription_id": billing.stripe_subscription_id,
            "price_id": billing.stripe_price_id, "subscription_status": billing.subscription_status,
            "cancel_at_period_end": bool(billing.cancel_at_period_end),
            "current_period_end": iso(billing.current_period_end),
            "pending_checkout": None if billing.checkout_attempt_id is None else {
                # The attempt id is what checkout-attempt/resolve evidence must name (A2); the fence and
                # any escalation say whether and why automation stopped (docs/COMMERCIAL_LIFECYCLE_DESIGN.md).
                "attempt_id": str(billing.checkout_attempt_id),
                "fence_deadline": iso(billing.checkout_session_deadline),
                "escalation": billing.checkout_escalation,
                "created_at": iso(billing.checkout_attempt_created_at),
                "session_expires_at": iso(billing.checkout_session_expires_at),
                "session_created": billing.stripe_checkout_session_id is not None},
            "updated_at": iso(billing.updated_at)},
        "entitlement": None if entitlement is None else {
            "tier": entitlement.tier, "source": entitlement.source, "expires_at": iso(entitlement.expires_at),
            "effective": effective, "updated_at": iso(entitlement.updated_at)},
        "billing_resolved": not blockers,
        "closure_blockers": list(blockers),
        "billing_cases": [{"id": str(c.id), "kind": c.kind, "provider_status": c.provider_status,
                           "review_status": c.review_status, "opened_at": iso(c.opened_at)} for c in cases],
        "support_requests": requests,
        "admin_actions": audit,
    }


# --- closures -----------------------------------------------------------------------------------------


def closures(session, now, *, after=None, limit=50):
    """Accounts whose deletion was requested, with their billing state: (items, next cursor)."""
    B, E = AccountBilling, AccountEntitlement
    query = (select(User.id, User.deletion_requested_at, User.quarantined_at, B.user_id.label("billing_row"),
                    B.stripe_customer_id, B.checkout_customer_id, B.subscription_status, B.stripe_subscription_id, B.cancel_at_period_end, B.current_period_end,
                    B.checkout_attempt_id, B.checkout_attempt_created_at, B.stripe_checkout_session_id,
                    B.checkout_session_expires_at, E.tier, E.expires_at)
             .outerjoin(B, B.user_id == User.id).outerjoin(E, E.user_id == User.id)
             .where(User.deletion_requested_at.is_not(None)))
    if after is not None:
        query = query.where(User.id > after)
    rows = session.execute(query.order_by(User.id).limit(limit + 1)).all()
    page = rows[:limit]
    ids = [r.id for r in page]
    closure_requests = support_requests.open_counts_by_account(session, ids)
    items = []
    for r in page:
        expires = r.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        blockers = closure_blockers(r if r.billing_row is not None else None, now)
        items.append({
            "account_id": str(r.id), "deletion_requested_at": iso(r.deletion_requested_at),
            "quarantined": r.quarantined_at is not None, "subscription_status": r.subscription_status,
            "cancel_at_period_end": bool(r.cancel_at_period_end) if r.cancel_at_period_end is not None else False,
            "current_period_end": iso(r.current_period_end), "pending_checkout": r.checkout_attempt_id is not None,
            "entitlement_effective": "paid" if r.tier == "paid" and (expires is None or expires > now) else "free",
            "billing_resolved": not blockers, "closure_blockers": list(blockers),
            "unresolved_support_requests": closure_requests.get(r.id, 0),
        })
    return items, (rows[limit - 1].id if len(rows) > limit else None)


# --- billing anomalies --------------------------------------------------------------------------------


def _item(kind, severity, account_id=None, **details):
    return {"kind": kind, "severity": severity, "source": "billing",
            "account_id": None if account_id is None else str(account_id), "details": details}


def billing_anomalies(session, now, *, past_due_days=7, case_days=7, checkout_hours=24, support_days=3,
                      webhook_silence_days=35, limit=ANOMALY_LIMIT):
    """Billing states that need an operator's attention, computed from the billing, entitlement, case,
    webhook and support tables. Each item: kind, severity (critical | warning | info), source, account_id
    (or None) and fixed details (states, times, ids; never an email or text)."""
    B, E = AccountBilling, AccountEntitlement
    items = []

    def add(rows):
        items.extend(rows)

    # A paid entitlement without a paying subscription (a manual grant shows its source).
    add(_item("paid_without_paying_subscription", "warning", r.user_id, entitlement_source=r.source,
              subscription_status=r.subscription_status, entitlement_expires_at=iso(r.expires_at))
        for r in session.execute(
            select(E.user_id, E.source, E.expires_at, B.subscription_status)
            .outerjoin(B, B.user_id == E.user_id)
            .where(_paid_now(now), or_(B.user_id.is_(None), B.subscription_status.is_(None),
                                       B.subscription_status.not_in(PAYING)))
            .order_by(E.user_id).limit(limit)).all())
    # A paying subscription whose entitlement is free (or expired, or missing).
    add(_item("paying_subscription_free_entitlement", "critical", r.user_id, subscription_status=r.subscription_status,
              entitlement_tier=r.tier, entitlement_expires_at=iso(r.expires_at))
        for r in session.execute(
            select(B.user_id, B.subscription_status, E.tier, E.expires_at)
            .outerjoin(E, E.user_id == B.user_id)
            .where(B.subscription_status.in_(("active", "trialing")),
                   or_(E.user_id.is_(None), E.tier != "paid", and_(E.expires_at.is_not(None), E.expires_at <= now)))
            .order_by(B.user_id).limit(limit)).all())
    # A closed (deletion requested) account whose subscription is neither terminal nor set to end at its
    # period end (kalillac_billing.closure's rule): it can still renew and charge.
    add(_item("closed_account_nonterminal_subscription", "critical", r.user_id,
              subscription_status=r.subscription_status, cancel_at_period_end=bool(r.cancel_at_period_end),
              current_period_end=iso(r.current_period_end), deletion_requested_at=iso(r.deletion_requested_at))
        for r in session.execute(
            select(B.user_id, B.subscription_status, B.cancel_at_period_end, B.current_period_end,
                   User.deletion_requested_at)
            .join(User, User.id == B.user_id)
            .where(User.deletion_requested_at.is_not(None), _subscription_unresolved_sql())
            .order_by(B.user_id).limit(limit)).all()
        if not _subscription_resolved(r.subscription_status, r.cancel_at_period_end))
    # past_due for longer than past_due_days past the period end it failed to renew.
    add(_item("past_due_prolonged", "warning", r.user_id, current_period_end=iso(r.current_period_end))
        for r in session.execute(
            select(B.user_id, B.current_period_end)
            .where(B.subscription_status == "past_due", B.current_period_end.is_not(None),
                   B.current_period_end < now - timedelta(days=past_due_days))
            .order_by(B.user_id).limit(limit)).all())
    # An active subscription whose period ended more than a day ago: a renewal event was probably missed.
    add(_item("period_end_passed", "warning", r.user_id, subscription_status=r.subscription_status,
              current_period_end=iso(r.current_period_end))
        for r in session.execute(
            select(B.user_id, B.subscription_status, B.current_period_end)
            .where(B.subscription_status.in_(("active", "trialing")), B.current_period_end.is_not(None),
                   B.current_period_end < now - timedelta(days=1))
            .order_by(B.user_id).limit(limit)).all())
    # A pending Checkout older than checkout_hours.
    add(_item("stale_pending_checkout", "info", r.user_id, created_at=iso(r.checkout_attempt_created_at))
        for r in session.execute(
            select(B.user_id, B.checkout_attempt_created_at)
            .where(B.checkout_attempt_id.is_not(None), B.checkout_attempt_created_at.is_not(None),
                   B.checkout_attempt_created_at < now - timedelta(hours=checkout_hours))
            .order_by(B.user_id).limit(limit)).all())
    # A Checkout attempt automation could not settle: it blocks Checkout and closure until Stripe evidence
    # moves it (checkout-attempt/resolve).
    add(_item("escalated_checkout_attempt", "warning", r.user_id, escalation=r.checkout_escalation,
              created_at=iso(r.checkout_attempt_created_at))
        for r in session.execute(
            select(B.user_id, B.checkout_escalation, B.checkout_attempt_created_at)
            .where(B.checkout_attempt_id.is_not(None), B.checkout_escalation.is_not(None))
            .order_by(B.user_id).limit(limit)).all())
    # Billing cases still open after case_days (a dispute is critical: it has a response deadline).
    add(_item("stale_billing_case", "critical" if r.kind == "dispute" else "warning", r.user_id,
              case_id=str(r.id), case_kind=r.kind, provider_status=r.provider_status, opened_at=iso(r.opened_at))
        for r in session.execute(
            select(BillingCase.id, BillingCase.user_id, BillingCase.kind, BillingCase.provider_status,
                   BillingCase.opened_at)
            .where(BillingCase.review_status == "open", BillingCase.opened_at < now - timedelta(days=case_days))
            .order_by(BillingCase.opened_at).limit(limit)).all())
    # Paying subscriptions but no verified webhook processed for webhook_silence_days.
    paying = int(session.scalar(select(func.count()).select_from(B).where(B.subscription_status.in_(PAYING))))
    latest = session.scalar(select(func.max(StripeWebhookEvent.processed_at)))
    if latest is not None and latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    if paying and (latest is None or latest < now - timedelta(days=webhook_silence_days)):
        add([_item("webhook_silence", "warning", None, paying_subscriptions=paying, last_processed_at=iso(latest))])
    # Support requests still open after support_days.
    S = SupportRequest
    add(_item("stale_support_request", "info", r.user_id, request_id=str(r.id), category=r.category,
              created_at=iso(r.created_at))
        for r in session.execute(
            select(S.id, S.user_id, S.category, S.created_at)
            .where(S.status == "open", S.created_at < now - timedelta(days=support_days))
            .order_by(S.created_at).limit(limit)).all())
    return items

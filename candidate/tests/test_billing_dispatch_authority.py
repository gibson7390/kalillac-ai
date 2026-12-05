"""The authorized dispatch boundary (service._authorize_dispatch): a payment request is never sent on its admission
alone. Between the admission (the planning or authorization transaction) and the dispatch (a Checkout Session
created, an open Checkout URL handed out, a subscription change sent) the customer can sign out, have the session
revoked, be quarantined or ask for the account's deletion; each of those committed in between refuses the dispatch
and nothing reaches Stripe. The authority is decided in a short transaction of its own, committed before the
provider call, so the account's users row is never held across it; an operation already dispatched keeps its
uncertainty accounting (outcome_unknown, never a recorded success it cannot prove).

File-backed SQLite (separate connections, as on PostgreSQL) and a fake authorization that reads the same rows the V1
recheck reads (kalillac_accounts.auth.authorize_original_identity: the original session, the account's activity,
quarantine and email verification). The real V1 recheck on PostgreSQL is in test_billing_dispatch_authority_postgres.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select, update

import kalillac_billing.service as service
from kalillac_accounts.auth import RequestRejected
from kalillac_billing.gateway import CheckoutSessionState
from kalillac_db.models import AccountBilling, AccountSession, Base, User
from kalillac_db.repositories.billing import get_or_create_billing
from kalillac_db.repositories.entitlements import create_default_entitlement

from account_test_db import make_session_factory, make_sqlite_file_engine
from test_billing import ALLOWED_PRICES, PAID_PRICE, FakeGateway

URLS = dict(success_url="https://kalillac.ai/billing/success", cancel_url="https://kalillac.ai/billing/cancel")


@pytest.fixture
def db(tmp_path):
    engine = make_sqlite_file_engine(str(tmp_path))
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


def _signed_in(db, **billing):
    """An account with one live session (its id), its billing row as given."""
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    with db() as session, session.begin():
        session.add(User(id=user_id, email=f"{user_id.hex[:8]}@example.com", password_hash="h",
                         email_verified_at=now))
        session.flush()
        create_default_entitlement(session, user_id)
        session.add(AccountSession(id=session_id, user_id=user_id, token_hash=uuid.uuid4().hex * 2, created_at=now,
                                   expires_at=now + timedelta(days=30)))
        row = get_or_create_billing(session, user_id)
        for name, value in billing.items():
            setattr(row, name, value)
    return user_id, session_id


def _recheck(user_id, session_id, calls):
    """The V1 recheck's decision, on the rows it reads: 401 for a revoked session, 403 for a quarantined account."""
    def authorize(session):
        calls.append("authorize")
        row = session.execute(select(AccountSession.revoked_at, User.quarantined_at, User.is_active)
                              .join(User, User.id == AccountSession.user_id)
                              .where(AccountSession.id == session_id, User.id == user_id)).one_or_none()
        if row is None or row.revoked_at is not None or not row.is_active:
            raise RequestRejected(401, "not_authenticated")
        if row.quarantined_at is not None:
            raise RequestRejected(403, "account_unavailable")
    return authorize


def _commit_elsewhere(db, user_id, session_id, change):
    """What another request or the operator commits on its own connection while this one is between admission
    and dispatch: the customer signs out (revoked), is quarantined, or asks for the account's deletion."""
    now = datetime.now(timezone.utc)
    with db() as other, other.begin():
        if change == "revoked":
            other.execute(update(AccountSession).where(AccountSession.id == session_id).values(revoked_at=now))
        elif change == "quarantined":
            other.execute(update(User).where(User.id == user_id).values(quarantined_at=now))
        else:
            other.execute(update(User).where(User.id == user_id).values(deletion_requested_at=now))


REFUSALS = [("revoked", 401, "not_authenticated"), ("quarantined", 403, "account_unavailable")]


# --- Checkout ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("change,status,code", REFUSALS)
def test_a_checkout_admitted_then_revoked_or_quarantined_creates_no_session(db, monkeypatch, change, status, code):
    user_id, session_id = _signed_in(db)
    gateway, calls = FakeGateway(), []
    real_window = service._retry_window_open

    def between(deadline, now):        # After the planning transaction committed, before the dispatch.
        _commit_elsewhere(db, user_id, session_id, change)
        return real_window(deadline, now)

    monkeypatch.setattr(service, "_retry_window_open", between)
    with pytest.raises(RequestRejected) as refused:
        service.start_checkout(user_id, gateway=gateway, session_factory=db, price_id=PAID_PRICE,
                               authorize=_recheck(user_id, session_id, calls), **URLS)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert calls == ["authorize", "authorize"]           # Admitted, then refused at the dispatch boundary.
    assert gateway.checkout_calls == []                   # Nothing reached Stripe.
    with db() as session:                                 # The pinned attempt is kept for the next request.
        assert session.get(AccountBilling, user_id).checkout_attempt_id is not None


def test_a_checkout_for_an_account_closed_meanwhile_creates_no_session(db, monkeypatch):
    user_id, session_id = _signed_in(db)
    gateway = FakeGateway()
    real_window = service._retry_window_open

    def between(deadline, now):
        _commit_elsewhere(db, user_id, session_id, "deletion")
        return real_window(deadline, now)

    monkeypatch.setattr(service, "_retry_window_open", between)
    with pytest.raises(LookupError):
        service.start_checkout(user_id, gateway=gateway, session_factory=db, price_id=PAID_PRICE, **URLS)
    assert gateway.checkout_calls == []


@pytest.mark.parametrize("change,status,code", REFUSALS)
def test_an_open_checkout_url_is_not_handed_out_after_revocation_or_quarantine(db, change, status, code):
    user_id, session_id = _signed_in(db, checkout_attempt_id=uuid.uuid4(), stripe_checkout_session_id="cs_open")
    calls = []

    class Revoking(FakeGateway):
        def retrieve_checkout_session(self, session_id_):      # The Stripe read between admission and hand-out.
            _commit_elsewhere(db, user_id, session_id, change)
            return CheckoutSessionState("cs_open", "open", "https://checkout.example/open", None, None)

    with pytest.raises(RequestRejected) as refused:
        service.start_checkout(user_id, gateway=Revoking(), session_factory=db, price_id=PAID_PRICE,
                               authorize=_recheck(user_id, session_id, calls), **URLS)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert calls == ["authorize", "authorize"]


def test_an_authorized_checkout_is_dispatched_once_rechecked(db):
    """Control: nothing changed in between, so the dispatch boundary admits the same request."""
    user_id, session_id = _signed_in(db)
    gateway, calls = FakeGateway(), []
    result = service.start_checkout(user_id, gateway=gateway, session_factory=db, price_id=PAID_PRICE,
                                    authorize=_recheck(user_id, session_id, calls), **URLS)
    assert result.outcome == "url" and len(gateway.checkout_calls) == 1
    assert calls == ["authorize", "authorize"]


# --- subscription changes ------------------------------------------------------------------------------------


def _subscribed(db, cancel_at_period_end=False):
    from test_billing_closure import Stripe, subscription
    user_id, session_id = _signed_in(db, stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
                                     subscription_status="active", cancel_at_period_end=cancel_at_period_end)
    stripe = Stripe()
    stripe.subscriptions["sub_1"] = subscription(user_id, cancel_at_period_end=cancel_at_period_end)
    return user_id, session_id, stripe


@pytest.mark.parametrize("change,status,code", REFUSALS)
@pytest.mark.parametrize("action", ["cancel", "resume"])
def test_a_change_admitted_then_revoked_or_quarantined_is_never_sent(db, monkeypatch, change, status, code, action):
    """Committed after the admission (step 1's own transaction) and before the change transaction. SQLite
    serializes transactions, so nothing commits inside the change transaction here; the commit while it holds the
    billing gate, after its Stripe read, is test_billing_dispatch_authority_postgres."""
    user_id, session_id, stripe = _subscribed(db, cancel_at_period_end=action == "resume")
    calls = []
    real_seat = service._seat_entitlement

    def seat(session_factory, user_id_):         # After the admission committed, before the change began.
        _commit_elsewhere(db, user_id, session_id, change)
        return real_seat(session_factory, user_id_)

    monkeypatch.setattr(service, "_seat_entitlement", seat)
    common = dict(gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED_PRICES,
                  authorize=_recheck(user_id, session_id, calls), operation_id=uuid.uuid4())
    with pytest.raises(RequestRejected) as refused:
        if action == "resume":
            service.resume_subscription(user_id, **common)
        else:
            service.cancel_subscription(user_id, **common)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert calls == ["authorize", "authorize"] and stripe.changes == []
    with db() as session:                          # Nothing recorded either.
        row = session.get(AccountBilling, user_id)
        assert row.cancel_at_period_end is (action == "resume")


def test_a_change_sent_and_then_unconfirmed_keeps_its_uncertainty(db):
    """Control for the accounting: once dispatched, a lost read-back is outcome_unknown, never a success; the
    dispatch boundary never turns a sent change into a refusal."""
    from kalillac_billing.gateway import BillingProviderError
    user_id, session_id, stripe = _subscribed(db)
    calls = []
    real_retrieve = stripe.retrieve_subscription

    def retrieve(subscription_id):
        if stripe.changes:
            raise BillingProviderError()
        return real_retrieve(subscription_id)

    stripe.retrieve_subscription = retrieve
    outcome = service.cancel_subscription(user_id, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED_PRICES,
                                          authorize=_recheck(user_id, session_id, calls), operation_id=uuid.uuid4())
    assert outcome.outcome == "outcome_unknown" and len(stripe.changes) == 1
    assert calls == ["authorize", "authorize"]

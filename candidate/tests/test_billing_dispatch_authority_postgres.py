"""The authorized dispatch boundary on real disposable PostgreSQL 16, with the real V1 recheck
(kalillac_accounts.auth.authorize_original_identity on the same original session).

A customer's subscription change is admitted (step 1, its own committed transaction), then its change transaction
takes the billing gate and reads Stripe. A revocation of the original session or a quarantine of the account that
commits while that transaction waits on Stripe refuses the change at the dispatch boundary
(service._authorize_dispatch): the V1 recheck's own status and code, nothing sent to Stripe, nothing recorded. A
Checkout admitted and then revoked or quarantined before its Checkout Session is created is refused the same way.

The dispatch boundary's transaction commits before the provider call: while the change itself waits on Stripe the
account's users row is free (an owner-level FOR UPDATE NOWAIT succeeds) and only the change transaction holds the
billing gate. Every account and Stripe object is synthetic; no network. Hosted CI only (skipped without
KALILLAC_REGISTRATION_TEST_POSTGRES_URL, like every *_postgres test).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text

import pytest

from kalillac_accounts.auth import RequestRejected
from kalillac_billing import service
from test_billing import PAID_PRICE, FakeGateway
from test_billing_closure import ALLOWED
from test_billing_closure_postgres import signed_in, world  # noqa: F401  (fixture)
from test_billing_signin_contention_postgres import (HOLD, _changing, gate_held, in_background,  # noqa: F401
                                                     v1_recheck)
from test_v1_revocation_postgres import admin_sql, set_user

URLS = dict(success_url="https://kalillac.ai/billing/success", cancel_url="https://kalillac.ai/billing/cancel")


def _revoke(w, user, k):
    admin_sql(w, "UPDATE kalillac.account_sessions SET revoked_at=clock_timestamp() WHERE id=:s", s=k[0])


def _quarantine(w, user, k):
    set_user(w, user, "quarantined_at=clock_timestamp()")


CHANGES = [(_revoke, 401, "not_authenticated"), (_quarantine, 403, "account_unavailable")]


def _billing_row(w, user):
    with w.admin_engine.connect() as c:
        return c.execute(text("SELECT cancel_at_period_end, stripe_subscription_id FROM kalillac.account_billing"
                              " WHERE user_id = :u"), {"u": user}).one()


@pytest.mark.parametrize("commit,status,code", CHANGES)
@pytest.mark.parametrize("action", ["cancel", "resume"])
def test_a_change_revoked_or_quarantined_while_it_reads_stripe_is_never_sent(world, commit, status, code, action):
    w = world
    user, stored, k, sub, stripe = _changing(w, "subscription", cancel_at_period_end=action == "resume")
    before = _billing_row(w, user)
    operation = service.resume_subscription if action == "resume" else service.cancel_subscription
    thread, box = in_background(lambda: operation(user, gateway=stripe, session_factory=w.runtime_factory,
                                                  allowed_price_ids=ALLOWED, authorize=v1_recheck(w, user, k),
                                                  operation_id=uuid.uuid4()).outcome)
    try:
        assert stripe.entered.wait(HOLD), box          # Admitted; the change transaction waits on Stripe.
        assert gate_held(w, user)
        commit(w, user, k)                             # Committed between admission and dispatch.
    finally:
        stripe.release.set()
        thread.join(HOLD)
    assert not thread.is_alive()
    refused = box.get("error")
    assert isinstance(refused, RequestRejected), box
    assert (refused.status, refused.code) == (status, code)
    assert stripe.changes == []                        # Nothing reached Stripe.
    assert _billing_row(w, user) == before             # Nothing recorded.


def test_an_unchanged_admission_is_dispatched_and_the_row_is_free_while_the_change_waits(world):
    """Control, and the lock discipline: the dispatch boundary admits the same request, and its transaction has
    committed before the change is sent; while the change waits on Stripe, the users row is free and the billing
    gate is held by the change transaction alone."""
    w = world
    user, stored, k, sub, stripe = _changing(w, "change")
    thread, box = in_background(lambda: service.cancel_subscription(
        user, gateway=stripe, session_factory=w.runtime_factory, allowed_price_ids=ALLOWED,
        authorize=v1_recheck(w, user, k), operation_id=uuid.uuid4()).outcome)
    try:
        assert stripe.entered.wait(HOLD), box          # The change itself is with Stripe now.
        assert gate_held(w, user)
        with w.admin_engine.begin() as c:              # Nobody holds the account row across the provider call.
            assert c.scalar(text("SELECT id FROM kalillac.users WHERE id = :u FOR UPDATE NOWAIT"), {"u": user})
    finally:
        stripe.release.set()
        thread.join(HOLD)
    assert box == {"value": "scheduled"} and len(stripe.changes) == 1


@pytest.mark.parametrize("commit,status,code", CHANGES)
def test_a_checkout_revoked_or_quarantined_before_its_session_is_created_creates_none(world, monkeypatch, commit,
                                                                                    status, code):
    w = world
    user, stored, k = signed_in(w)
    gateway = FakeGateway()
    real_window = service._retry_window_open

    def between(deadline, now):                        # After the planning transaction, before the dispatch.
        commit(w, user, k)
        return real_window(deadline, now)

    monkeypatch.setattr(service, "_retry_window_open", between)
    with pytest.raises(RequestRejected) as refused:
        service.start_checkout(user, gateway=gateway, session_factory=w.runtime_factory, price_id=PAID_PRICE,
                               authorize=v1_recheck(w, user, k), **URLS)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert gateway.checkout_calls == []


@pytest.mark.parametrize("commit,status,code", CHANGES)
def test_a_checkout_revoked_or_quarantined_while_stripe_creates_it_never_releases_the_url(world, commit, status,
                                                                                         code):
    """B1 with the real V1 recheck: the session was authorized at the dispatch, then revoked or quarantined while
    Stripe created it. The payable URL is not returned; the attempt and the session it created stay stored."""
    w = world
    user, stored, k = signed_in(w)

    class ChangedDuringCreate(FakeGateway):
        def create_checkout_session(self, **kwargs):
            created = super().create_checkout_session(**kwargs)
            commit(w, user, k)
            self.created = created
            return created

    gateway = ChangedDuringCreate()
    with pytest.raises(RequestRejected) as refused:
        service.start_checkout(user, gateway=gateway, session_factory=w.runtime_factory, price_id=PAID_PRICE,
                               authorize=v1_recheck(w, user, k), **URLS)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert len(gateway.checkout_calls) == 1
    with w.admin_engine.connect() as c:
        attempt, session_id = c.execute(text("SELECT checkout_attempt_id, stripe_checkout_session_id"
                                             " FROM kalillac.account_billing WHERE user_id = :u"), {"u": user}).one()
    assert attempt is not None and session_id == gateway.created.session_id

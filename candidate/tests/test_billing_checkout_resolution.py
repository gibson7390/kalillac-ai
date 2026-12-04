"""The Checkout attempt lifecycle: the dispatch fence, settlement from Stripe's records, escalation, and the
operator's evidence (docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A1/A2). Synthetic SQLite and a fake gateway; no
network.

The fake models only documented Stripe behaviour: a repeated idempotency key replays its first answer; a
create whose expires_at is less than 30 minutes after Stripe's now is refused and creates nothing (P1); an
open session past its expires_at reports expired, and expiring is possible only for an open session (P2);
listing is by creation time, newest first, paged (P4). Worker suspension is made deterministic with hooks at
each point of a create: before dispatch reaches Stripe, after Stripe accepted it, after the answer arrived
but before it was stored, and after it was stored.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import uuid

import pytest
from sqlalchemy import select

import kalillac_billing.service as service
from kalillac_billing import closure
from kalillac_billing.gateway import BillingProviderError, CheckoutSessionPage, CheckoutSessionState
from kalillac_db.models import AccountBilling, Base, User
from kalillac_db.repositories.entitlements import create_default_entitlement

from account_test_db import make_session_factory, make_sqlite_engine, make_sqlite_file_engine
from test_billing import ALLOWED_PRICES, PAID_PRICE, FakeGateway, _subscription

URLS = dict(success_url="https://kalillac.ai/billing/success", cancel_url="https://kalillac.ai/billing/cancel")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)
D = T0 + service.CHECKOUT_SESSION_LIFETIME                       # The fence of an attempt persisted at T0.
INSIDE_RETRY = T0 + timedelta(hours=1)
AFTER_RETRY = T0 + service.CHECKOUT_RETRY_WINDOW + timedelta(minutes=5)   # No more sends; not yet settled.
BEFORE_SETTLE = D + service.CHECKOUT_ATTEMPT_SETTLE_MARGIN - timedelta(minutes=1)
SETTLED = D + service.CHECKOUT_ATTEMPT_SETTLE_MARGIN + timedelta(minutes=1)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@dataclass
class StripeLike(FakeGateway):
    """FakeGateway plus what Stripe returns and enforces for Kalillac's sessions (see the module docstring)."""

    now: datetime = T0
    page_size: int = 100
    list_calls: list = field(default_factory=list)
    expire_calls: list = field(default_factory=list)
    refused_creates: list = field(default_factory=list)
    fail_listing: bool = False
    listing: bool = True
    on_list: object = None
    before_create: object = None      # Runs as the request travels: Stripe has not seen it yet.
    after_create: object = None       # Runs after Stripe created the session, before the answer returns.

    def create_checkout_session(self, **kwargs):
        if self.before_create is not None:
            hook, self.before_create = self.before_create, None
            hook()
        key = kwargs["idempotency_key"]
        expires_at = kwargs.get("expires_at")
        # P1: a new session must expire at least 30 minutes after Stripe creates it. A replayed key returns
        # its first answer without re-validating.
        if key not in self.sessions_by_key and expires_at is not None and (
                expires_at - self.now < service.STRIPE_MIN_SESSION_LIFETIME):
            self.checkout_calls.append(kwargs)
            self.refused_creates.append(key)
            raise BillingProviderError()
        state = super().create_checkout_session(**kwargs)
        if self.after_create is not None:
            hook, self.after_create = self.after_create, None
            hook()
        return state

    def _session_for_key(self, key):
        known = key in self.sessions_by_key
        session_id = super()._session_for_key(key)
        if not known:
            params = self.params_by_key[key]
            state = replace(self.sessions_by_id[session_id], kalillac_user_id=params["kalillac_user_id"],
                            created_at=self.now, expires_at=params.get("expires_at") or self.now + timedelta(hours=24),
                            customer_id=params.get("customer_id"))
            self.sessions_by_id[session_id] = state
            self.original_by_key[key] = state
        return session_id

    def _current(self, state):
        if state.status == "open" and state.expires_at is not None and state.expires_at <= self.now:
            return replace(state, status="expired", url=None)
        return state

    def retrieve_checkout_session(self, session_id):
        self.checkout_retrievals.append(session_id)
        if self.fail_provider:
            raise BillingProviderError()
        return self._current(self.sessions_by_id[session_id])

    def expire_checkout_session(self, session_id):
        self.expire_calls.append(session_id)
        state = self._current(self.sessions_by_id[session_id])
        if state.status != "open":
            raise BillingProviderError()
        self.sessions_by_id[session_id] = replace(state, status="expired", url=None)
        return self.sessions_by_id[session_id]

    def set_checkout_status(self, session_id, status, subscription_id=None):
        old = self.sessions_by_id[session_id]
        self.sessions_by_id[session_id] = replace(old, status=status, url=old.url if status == "open" else None,
                                                  subscription_id=subscription_id)

    def add_session(self, *, user_id, reference, created_at, status="open", expires_at=None, customer_id=None):
        session_id = f"cs_test_added_{len(self.sessions_by_id) + 1}"
        self.sessions_by_id[session_id] = CheckoutSessionState(
            session_id=session_id, status=status, url=f"https://checkout.stripe.com/c/pay/{session_id}",
            expires_at=expires_at or created_at + timedelta(hours=4), subscription_id=None,
            attempt_reference=reference, kalillac_user_id=user_id, created_at=created_at, customer_id=customer_id)
        return session_id

    def __getattribute__(self, name):
        if name == "list_checkout_sessions_page" and not object.__getattribute__(self, "listing"):
            raise AttributeError(name)
        return object.__getattribute__(self, name)

    def list_checkout_sessions_page(self, *, created_from, created_to, customer_id, starting_after):
        self.list_calls.append((created_from, created_to, customer_id, starting_after))
        if self.on_list is not None:
            hook, self.on_list = self.on_list, None
            hook()
        if self.fail_listing or self.fail_provider:
            raise BillingProviderError()
        found = sorted((self._current(s) for s in self.sessions_by_id.values()
                        if s.created_at is not None and created_from <= s.created_at <= created_to
                        and (customer_id is None or s.customer_id == customer_id)),
                       key=lambda s: (s.created_at, s.session_id), reverse=True)
        if starting_after is not None:
            ids = [s.session_id for s in found]
            found = found[ids.index(starting_after) + 1:]
        page = tuple(found[:self.page_size])
        return CheckoutSessionPage(sessions=page, has_more=len(found) > len(page),
                                   last_id=page[-1].session_id if page else None)


@pytest.fixture
def db():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def file_db(tmp_path):
    engine = make_sqlite_file_engine(str(tmp_path))
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


def _user(factory):
    user_id = uuid.uuid4()
    with factory() as session, session.begin():
        session.add(User(id=user_id, email=f"{user_id.hex[:8]}@example.com", password_hash="h"))
        session.flush()
        create_default_entitlement(session, user_id)
    return user_id


def _checkout(factory, gateway, user_id, at):
    """A customer request at `at` (Stripe's clock agrees)."""
    gateway.now = at
    return service.start_checkout(user_id, gateway=gateway, session_factory=factory, price_id=PAID_PRICE,
                                  clock=lambda: at, **URLS)


def _reconcile(factory, gateway, user_id, at):
    gateway.now = at
    return service.reconcile_account(user_id, gateway=gateway, session_factory=factory,
                                     allowed_price_ids=ALLOWED_PRICES, clock=lambda: at).result


def _billing(factory, user_id):
    with factory() as session:
        return session.scalar(select(AccountBilling).where(AccountBilling.user_id == user_id))


def _lost_answer(factory, gateway, user_id):
    """Stripe created the session; Kalillac never received the answer."""
    gateway.crash_after_create = True
    with pytest.raises(RuntimeError):
        _checkout(factory, gateway, user_id, T0)
    billing = _billing(factory, user_id)
    assert billing.checkout_attempt_id is not None and billing.stripe_checkout_session_id is None
    return billing.checkout_attempt_id


def _never_sent(factory, gateway, user_id):
    """The create request failed before Stripe created anything."""
    gateway.fail_provider = True
    with pytest.raises(BillingProviderError):
        _checkout(factory, gateway, user_id, T0)
    gateway.fail_provider = False
    billing = _billing(factory, user_id)
    assert billing.checkout_attempt_id is not None and billing.stripe_checkout_session_id is None
    assert gateway.sessions_by_id == {}
    return billing.checkout_attempt_id


def _set(factory, user_id, **values):
    with factory() as session, session.begin():
        billing = session.get(AccountBilling, user_id)
        for name, value in values.items():
            setattr(billing, name, value)


# --- the fence (I2) ------------------------------------------------------------------------------------


def test_every_create_of_an_attempt_carries_its_pinned_fence():
    assert service.CHECKOUT_RETRY_WINDOW < timedelta(hours=24)                 # Inside key retention.
    assert service.CHECKOUT_SESSION_LIFETIME <= timedelta(hours=24)
    assert service.CHECKOUT_RETRY_WINDOW + service.STRIPE_MIN_SESSION_LIFETIME < service.CHECKOUT_SESSION_LIFETIME


def test_the_fence_is_pinned_once_and_resent_unchanged_on_every_retry(db):
    gateway = StripeLike()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    assert _billing(db, user_id).checkout_session_deadline.replace(tzinfo=timezone.utc) == D
    assert _checkout(db, gateway, user_id, INSIDE_RETRY).outcome == "url"
    assert [call["expires_at"] for call in gateway.checkout_calls] == [D, D]
    assert len({call["idempotency_key"] for call in gateway.checkout_calls}) == 1


def test_no_create_is_sent_after_the_retry_window(db):
    gateway = StripeLike(listing=False)
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    calls = len(gateway.checkout_calls)
    assert _checkout(db, gateway, user_id, AFTER_RETRY).outcome == "billing_processing"
    assert len(gateway.checkout_calls) == calls


def test_a_window_is_the_attempt_to_its_fence_widened_before_by_the_margin():
    start, end = service.checkout_attempt_search_window(T0.replace(tzinfo=None), D)
    assert (start, end) == (T0 - service.CHECKOUT_ATTEMPT_SETTLE_MARGIN, D)
    assert service.checkout_attempt_settles_at(D) == D + service.CHECKOUT_ATTEMPT_SETTLE_MARGIN


# --- suspended workers (A1, deterministic) --------------------------------------------------------------


def test_a_worker_suspended_before_dispatch_cannot_create_anything_after_settlement(file_db, capsys):
    """The worker passed every local check at T0, then stopped before its request reached Stripe. While it
    was stopped the attempt settled as absent and the customer started again. Stripe refuses the late
    create (the fence), so the old attempt can never yield a payable session."""
    gateway = StripeLike()
    user_id = _user(file_db)
    _never_sent(file_db, gateway, user_id)
    old_attempt = _billing(file_db, user_id).checkout_attempt_id

    def suspended():
        assert _reconcile(file_db, gateway, user_id, SETTLED) == "checkout_attempt_absent"
        assert _checkout(file_db, gateway, user_id, SETTLED).outcome == "url"      # The new attempt.

    # The suspended worker: its local check ran at INSIDE_RETRY (allowed), its request arrives at SETTLED.
    gateway.before_create = suspended
    with pytest.raises(BillingProviderError):
        service.start_checkout(user_id, gateway=gateway, session_factory=file_db, price_id=PAID_PRICE,
                               clock=lambda: INSIDE_RETRY, **URLS)
    assert gateway.refused_creates == [service.checkout_idempotency_key(user_id, old_attempt)]
    assert [s.attempt_reference for s in gateway.sessions_by_id.values()] == [
        str(_billing(file_db, user_id).checkout_reference)]                          # Only the new attempt's.


def test_a_worker_suspended_after_stripe_accepted_never_serves_its_session(file_db, capsys):
    """Stripe created the session, then the worker stopped before reading the answer. The session expired at
    the fence, so settlement clears the attempt; the resumed worker's answer is never stored or served."""
    gateway = StripeLike()
    user_id = _user(file_db)
    clock = Clock(T0)
    created = []

    def suspended():
        (session_id,) = gateway.sessions_by_id
        created.append(session_id)
        assert _reconcile(file_db, gateway, user_id, SETTLED) == "checkout_attempt_absent"
        clock.now = SETTLED

    gateway.after_create = suspended
    result = service.start_checkout(user_id, gateway=gateway, session_factory=file_db, price_id=PAID_PRICE,
                                    clock=clock, **URLS)
    assert result.outcome == "url" and created[0] not in result.url          # A new attempt's session.
    assert "BILLING_CHECKOUT_LATE_SESSION" in capsys.readouterr().out
    assert _billing(file_db, user_id).stripe_checkout_session_id != created[0]


def test_a_worker_suspended_after_the_answer_but_before_storing_it_never_serves_it(file_db, monkeypatch):
    """The answer arrived but the worker stopped before recording it; meanwhile the attempt was replaced.
    The late answer is not stored, its open session is expired at Stripe (I6), and no URL of it is served."""
    gateway = StripeLike()
    user_id = _user(file_db)
    original = service._store_session
    served = []

    def store(attempt_id, state):
        if not served:
            served.append(state.session_id)
            # Meanwhile: the attempt was replaced (here, an operator cleared it after Stripe showed the
            # attempt's only session expired) and the account has moved on.
            _set(file_db, user_id, checkout_attempt_id=uuid.uuid4(), checkout_reference=None,
                 checkout_session_deadline=T0 + service.CHECKOUT_SESSION_LIFETIME)
        return original(attempt_id, state)

    monkeypatch.setattr(service, "_store_session", store)
    result = service.start_checkout(user_id, gateway=gateway, session_factory=file_db, price_id=PAID_PRICE,
                                    clock=lambda: T0, **URLS)
    assert served[0] in gateway.expire_calls
    assert gateway.sessions_by_id[served[0]].status == "expired"
    assert result.outcome != "url" or served[0] not in result.url


def test_a_session_stored_before_the_worker_stopped_is_the_attempts_and_settles_normally(db):
    gateway = StripeLike()
    user_id = _user(db)
    result = _checkout(db, gateway, user_id, T0)
    (session_id,) = gateway.sessions_by_id
    assert result.outcome == "url" and _billing(db, user_id).stripe_checkout_session_id == session_id
    assert _reconcile(db, gateway, user_id, INSIDE_RETRY) == "checkout_open"
    assert _reconcile(db, gateway, user_id, SETTLED) == "checkout_expired"    # Expired at the fence.
    assert _billing(db, user_id).checkout_attempt_id is None


def test_an_undelivered_session_that_is_the_stored_one_is_never_expired(db):
    gateway = StripeLike()
    user_id = _user(db)
    _checkout(db, gateway, user_id, T0)
    (session_id,) = gateway.sessions_by_id
    service._retire_undelivered(db, user_id, gateway, gateway.sessions_by_id[session_id])
    assert gateway.expire_calls == []


# --- settlement from Stripe's records (I3) --------------------------------------------------------------


def test_a_lost_answer_inside_the_retry_window_is_recovered_by_the_same_key(db):
    gateway = StripeLike()
    user_id = _user(db)
    _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    result = _checkout(db, gateway, user_id, INSIDE_RETRY)
    assert result.outcome == "url" and session_id in result.url and gateway.list_calls == []


def test_a_lost_answer_found_before_settlement_is_recorded_and_served_from_a_fresh_read(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    creates = len(gateway.checkout_calls)
    result = _checkout(db, gateway, user_id, AFTER_RETRY)
    assert result.outcome == "url" and session_id in result.url
    assert len(gateway.checkout_calls) == creates
    billing = _billing(db, user_id)
    assert billing.checkout_attempt_id == attempt and billing.stripe_checkout_session_id == session_id
    assert gateway.checkout_retrievals[-1] == session_id


def test_an_attempt_stripe_never_saw_is_pending_until_its_fence_has_settled(db, capsys):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    for at in (AFTER_RETRY, BEFORE_SETTLE):
        assert _checkout(db, gateway, user_id, at).outcome == "billing_processing"
        assert _billing(db, user_id).checkout_attempt_id == attempt
    assert _checkout(db, gateway, user_id, SETTLED).outcome == "url"
    assert _billing(db, user_id).checkout_attempt_id not in (None, attempt)
    assert "BILLING_CHECKOUT_ATTEMPT_ABSENT" in capsys.readouterr().out
    start, end = service.checkout_attempt_search_window(T0, D)
    assert all((c[0], c[1]) == (start, end) for c in gateway.list_calls)


def test_after_settlement_every_expired_session_of_the_attempt_is_accounted_for(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    second = gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(minutes=5),
                                 expires_at=D)
    assert _reconcile(db, gateway, user_id, BEFORE_SETTLE) == "checkout_attempt_pending"   # Two: wait.
    assert _reconcile(db, gateway, user_id, SETTLED) == "checkout_attempt_absent"
    assert second in gateway.checkout_retrievals and _billing(db, user_id).checkout_attempt_id is None
    assert attempt is not None


def test_after_settlement_one_completed_session_is_recorded_and_reconciled(db):
    gateway = StripeLike()
    user_id = _user(db)
    _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    gateway.set_checkout_status(session_id, "complete", "sub_1")
    gateway.subscriptions["sub_1"] = _subscription(user_id)
    assert _checkout(db, gateway, user_id, SETTLED).outcome == "billing_processing"
    assert _billing(db, user_id).stripe_checkout_session_id == session_id
    assert _reconcile(db, gateway, user_id, SETTLED) == "checkout_recovered"
    billing = _billing(db, user_id)
    assert billing.stripe_subscription_id == "sub_1" and billing.checkout_attempt_id is None


def test_every_page_is_read_before_anything_is_concluded(db):
    gateway = StripeLike(page_size=2)
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    for minute in range(7):
        gateway.add_session(user_id=str(uuid.uuid4()), reference=str(uuid.uuid4()),
                            created_at=T0 + timedelta(minutes=minute + 1))
    assert _checkout(db, gateway, user_id, AFTER_RETRY).outcome == "url"
    assert _billing(db, user_id).checkout_attempt_id == attempt
    assert len(gateway.list_calls) == 4


def test_a_listing_failure_concludes_nothing_and_writes_nothing(db):
    gateway = StripeLike(fail_listing=True)
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    assert _checkout(db, gateway, user_id, SETTLED).outcome == "billing_processing"
    billing = _billing(db, user_id)
    assert billing.checkout_attempt_id == attempt and billing.checkout_escalation is None


def test_a_gateway_without_listing_holds_without_escalating(db):
    gateway = StripeLike(listing=False)
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    assert _checkout(db, gateway, user_id, SETTLED).outcome == "billing_processing"
    assert _reconcile(db, gateway, user_id, SETTLED) == "checkout_attempt_unresolved"
    billing = _billing(db, user_id)
    assert billing.checkout_attempt_id == attempt and billing.checkout_escalation is None


def test_an_attempt_replaced_during_the_search_is_left_alone(db):
    gateway = StripeLike()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    replacement = uuid.uuid4()
    gateway.on_list = lambda: _set(db, user_id, checkout_attempt_id=replacement, checkout_reference=replacement,
                                   checkout_attempt_created_at=SETTLED,
                                   checkout_session_deadline=SETTLED + service.CHECKOUT_SESSION_LIFETIME)
    assert service._settle_unstored_attempt(user_id, gateway=gateway, session_factory=db,
                                            clock=lambda: SETTLED) == "checkout_attempt_changed"
    assert _billing(db, user_id).checkout_attempt_id == replacement


# --- escalation (I4, I5) ---------------------------------------------------------------------------------


def _escalated(factory, gateway, user_id, reason, at=SETTLED):
    assert _reconcile(factory, gateway, user_id, at) == "checkout_attempt_escalated"
    billing = _billing(factory, user_id)
    assert billing.checkout_attempt_id is not None and billing.checkout_escalation == reason
    assert _checkout(factory, gateway, user_id, at).outcome == "billing_processing"
    assert closure.closure_blockers(billing)


def test_an_attempt_from_before_the_fence_is_escalated_never_cleared(db):
    gateway = StripeLike()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    _set(db, user_id, checkout_session_deadline=None)
    _escalated(db, gateway, user_id, "unfenced_attempt", at=T0 + timedelta(days=30))
    assert gateway.list_calls == [] and gateway.checkout_calls[-1]["expires_at"] == D   # Never sent again.


def test_an_attempt_from_before_references_is_escalated(db):
    gateway = StripeLike()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    _set(db, user_id, checkout_reference=None)
    _escalated(db, gateway, user_id, "unreferenced_attempt")


def test_an_incomplete_listing_escalates(db):
    gateway = StripeLike(page_size=1)
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    for minute in range(service.CHECKOUT_SEARCH_MAX_PAGES + 1):
        gateway.add_session(user_id=str(uuid.uuid4()), reference=str(uuid.uuid4()),
                            created_at=T0 + timedelta(minutes=minute))
    _escalated(db, gateway, user_id, "listing_incomplete")


@pytest.mark.parametrize("conflict", ["account", "customer", "created"])
def test_conflicting_identity_evidence_escalates(db, conflict):
    gateway = StripeLike()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    if conflict == "customer":
        _set(db, user_id, checkout_customer_id="cus_pinned")
    session_id = gateway.add_session(user_id=str(uuid.uuid4()) if conflict == "account" else str(user_id),
                                     reference=reference, created_at=T0 + timedelta(minutes=1), expires_at=D,
                                     customer_id="cus_pinned" if conflict != "customer" else None)
    if conflict == "customer":
        # Listed under the pinned customer, but its own record names another one.
        real = gateway.retrieve_checkout_session

        def retrieve(sid):
            state = real(sid)
            return replace(state, customer_id="cus_other") if sid == session_id else state
        gateway.retrieve_checkout_session = retrieve
    if conflict == "created":
        real = gateway.retrieve_checkout_session

        def retrieve(sid):
            state = real(sid)
            return replace(state, created_at=None) if sid == session_id else state
        gateway.retrieve_checkout_session = retrieve
    _escalated(db, gateway, user_id, "identity_conflict")


def test_two_completed_sessions_for_one_attempt_escalate(db):
    gateway = StripeLike()
    user_id = _user(db)
    _lost_answer(db, gateway, user_id)
    (first,) = gateway.sessions_by_id
    reference = str(_billing(db, user_id).checkout_reference)
    second = gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(minutes=2),
                                 expires_at=D)
    gateway.set_checkout_status(first, "complete", "sub_1")
    gateway.set_checkout_status(second, "complete", "sub_2")
    _escalated(db, gateway, user_id, "multiple_completed")


def test_an_open_session_after_the_fence_contradicts_it_and_escalates(db):
    gateway = StripeLike()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(minutes=1),
                        expires_at=SETTLED + timedelta(hours=1))
    _escalated(db, gateway, user_id, "fence_contradicted")


def test_the_migration_admits_exactly_the_services_escalations():
    path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0034_commercial_checkout_fence.py"
    spec = importlib.util.spec_from_file_location("fence_0034", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert frozenset(module.ESCALATIONS) == service.CHECKOUT_ESCALATIONS


# --- closure -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("at,code,closes", [(BEFORE_SETTLE, "checkout_attempt_pending", False),
                                            (SETTLED, "checkout_attempt_absent", True)])
def test_closure_waits_for_the_fence_and_proceeds_once_the_attempt_settles(file_db, at, code, closes):
    gateway = StripeLike()
    user_id = _user(file_db)
    _never_sent(file_db, gateway, user_id)
    gateway.now = at
    calls = []

    def reconcile(*args, **kwargs):
        return service._reconcile_account(*args, clock=lambda: at, **kwargs)

    result = closure.refresh_before_closure(user_id, uuid.uuid4(), lambda: calls.append(1) or "closed",
                                            gateway=gateway, session_factory=file_db,
                                            allowed_price_ids=ALLOWED_PRICES, reconcile=reconcile)
    assert result == ((code, "closed") if closes else (code, None))
    assert bool(calls) is closes


def test_closure_is_refused_while_the_attempt_is_escalated(file_db):
    gateway = StripeLike()
    user_id = _user(file_db)
    _never_sent(file_db, gateway, user_id)
    _set(file_db, user_id, checkout_session_deadline=None)
    calls = []

    def reconcile(*args, **kwargs):
        return service._reconcile_account(*args, clock=lambda: SETTLED, **kwargs)

    result = closure.refresh_before_closure(user_id, uuid.uuid4(), lambda: calls.append(1),
                                            gateway=gateway, session_factory=file_db,
                                            allowed_price_ids=ALLOWED_PRICES, reconcile=reconcile)
    assert result == ("checkout_attempt_escalated", None) and calls == []


# --- the operator's evidence (A2) ------------------------------------------------------------------------


def _resolve(factory, gateway, user_id, at=SETTLED, **evidence):
    gateway.now = at
    evidence.setdefault("kind", "provider_session")
    return service.resolve_checkout_attempt(user_id, service.AttemptEvidence(**evidence), gateway=gateway,
                                            session_factory=factory, allowed_price_ids=ALLOWED_PRICES,
                                            clock=lambda: at).result


def test_an_operator_statement_of_absence_is_not_evidence(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    _set(db, user_id, checkout_session_deadline=None)
    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=attempt) == "evidence_insufficient"
    assert _resolve(db, gateway, user_id, session_id=None, attempt_id=attempt) == "evidence_insufficient"
    assert _resolve(db, gateway, user_id, session_id="cs_test_x") == "evidence_insufficient"   # Unbound.
    assert _billing(db, user_id).checkout_attempt_id == attempt


def test_evidence_is_bound_to_the_exact_attempt_and_is_idempotent(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    assert _resolve(db, gateway, user_id, AFTER_RETRY, session_id=session_id,
                    attempt_id=uuid.uuid4()) == "checkout_attempt_changed"
    assert _resolve(db, gateway, user_id, AFTER_RETRY, session_id="cs_test_other",
                    attempt_id=attempt) == "evidence_mismatch"
    assert _resolve(db, gateway, user_id, AFTER_RETRY, session_id=session_id, attempt_id=attempt) == "checkout_open"
    # Repeating the applied operation changes nothing.
    assert _resolve(db, gateway, user_id, AFTER_RETRY, session_id=session_id,
                    attempt_id=attempt) == "no_unrecorded_attempt"


def test_stripes_proven_absence_is_applied_only_for_a_session_it_accounted_for(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    assert _resolve(db, gateway, user_id, session_id="cs_test_unrelated", attempt_id=attempt) == "evidence_mismatch"
    assert _resolve(db, gateway, user_id, session_id=session_id, attempt_id=attempt) == "checkout_attempt_absent"
    assert _billing(db, user_id).checkout_attempt_id is None


def test_a_window_still_open_is_never_overridden(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    other = gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(minutes=3))
    assert _resolve(db, gateway, user_id, BEFORE_SETTLE, session_id=other,
                    attempt_id=attempt) == "checkout_attempt_pending"


def test_an_unfenced_attempt_records_its_own_open_or_complete_session_but_never_clears(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    _set(db, user_id, checkout_session_deadline=None)
    reference = str(_billing(db, user_id).checkout_reference)
    expired = gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0, status="expired")
    assert _resolve(db, gateway, user_id, session_id=expired, attempt_id=attempt) == "evidence_insufficient"
    billing = _billing(db, user_id)
    assert billing.checkout_attempt_id == attempt and billing.checkout_escalation == "unfenced_attempt"

    foreign = gateway.add_session(user_id=str(uuid.uuid4()), reference=reference, created_at=T0,
                                  expires_at=SETTLED + timedelta(hours=2))
    assert _resolve(db, gateway, user_id, session_id=foreign, attempt_id=attempt) == "evidence_mismatch"
    own = gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(hours=5),
                              expires_at=SETTLED + timedelta(hours=2))
    assert _resolve(db, gateway, user_id, session_id=own, attempt_id=attempt) == "checkout_open"
    billing = _billing(db, user_id)
    assert billing.stripe_checkout_session_id == own and billing.checkout_escalation is None


def test_one_of_two_completions_is_recorded_only_once_the_others_subscription_ended(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (first,) = gateway.sessions_by_id
    reference = str(_billing(db, user_id).checkout_reference)
    second = gateway.add_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(minutes=2),
                                 expires_at=D)
    gateway.set_checkout_status(first, "complete", "sub_1")
    gateway.set_checkout_status(second, "complete", "sub_2")
    gateway.subscriptions["sub_1"] = _subscription(user_id)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2")
    assert _resolve(db, gateway, user_id, session_id=first, attempt_id=attempt) == "evidence_insufficient"
    assert _billing(db, user_id).checkout_escalation == "multiple_completed"
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status="canceled")
    assert _resolve(db, gateway, user_id, session_id=first, attempt_id=attempt) == "checkout_recovered"
    billing = _billing(db, user_id)
    assert billing.stripe_subscription_id == "sub_1" and billing.checkout_attempt_id is None


def test_an_unreferenced_attempt_cannot_be_bound_to_any_session(db):
    gateway = StripeLike()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    _set(db, user_id, checkout_reference=None)
    own = gateway.add_session(user_id=str(user_id), reference=None, created_at=T0, expires_at=D)
    gateway.set_checkout_status(own, "complete", "sub_1")
    assert _resolve(db, gateway, user_id, session_id=own, attempt_id=attempt) == "evidence_mismatch"
    assert _billing(db, user_id).checkout_escalation == "unreferenced_attempt"


# --- the administration API -------------------------------------------------------------------------------


def test_the_admin_api_binds_the_evidence_to_the_attempt_and_never_stores_an_id():
    from kalillac_admin.app import _attempt_evidence
    from kalillac_db.models.admin_audit_event import ACTIONS
    operation, attempt = uuid.uuid4(), uuid.uuid4()
    evidence, detail = _attempt_evidence({"operation_id": operation, "kind": "provider_session",
                                          "session_id": "cs_test_a1B2c3D4e5", "attempt_id": str(attempt)})
    assert evidence == {"kind": "provider_session", "session_id": "cs_test_a1B2c3D4e5", "attempt_id": attempt}
    assert detail.startswith("session:") and len(detail) <= 48
    assert "cs_test" not in detail and str(attempt) not in detail
    other = _attempt_evidence({"operation_id": operation, "kind": "provider_session",
                               "session_id": "cs_test_a1B2c3D4e5", "attempt_id": str(uuid.uuid4())})[1]
    assert other != detail                                         # The digest binds the attempt too.
    assert _attempt_evidence({"operation_id": operation, "kind": "provider_session",
                              "session_id": "cs_test_a1B2c3D4e5", "attempt_id": str(attempt)})[1] == detail
    assert "checkout_attempt_resolve" in ACTIONS


@pytest.mark.parametrize("body", [
    {"kind": "provider_session", "session_id": "pi_123", "attempt_id": str(uuid.uuid4())},
    {"kind": "provider_session", "session_id": "cs_test_ok123456"},
    {"kind": "provider_session", "session_id": "cs_test_ok123456", "attempt_id": "x"},
    {"kind": "no_session", "attempt_id": str(uuid.uuid4()), "searched_from": "2026-11-02T08:00:00Z",
     "searched_to": "2026-11-03T09:00:00Z"},
    {"kind": "elapsed"},
])
def test_the_admin_api_refuses_anything_but_bound_session_evidence(body):
    from kalillac_admin.app import ApiError, _attempt_evidence
    with pytest.raises(ApiError):
        _attempt_evidence({"operation_id": uuid.uuid4(), **body})

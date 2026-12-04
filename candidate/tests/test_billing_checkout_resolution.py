"""A Checkout attempt whose session was never recorded, settled from Stripe's own records (no network).

The attempt is persisted before its create request is sent; a lost answer leaves it without a session.
Within CHECKOUT_RETRY_WINDOW the same idempotency key recovers it. Afterwards (the key may be pruned) it is
never retried and never cleared by age alone: Stripe's Checkout Session list is searched for the attempt's
reference. One verified match is recorded and served only through the stored-session path; a complete
listing with no match, once the whole window is past, clears it; anything else keeps the hold. An
operator's evidence settles only what the search cannot. Synthetic SQLite and a fake gateway only.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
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
WINDOW_END = T0 + service.CHECKOUT_RETRY_WINDOW + service.CHECKOUT_ATTEMPT_SETTLE_MARGIN
INSIDE_RETRY = T0 + timedelta(hours=1)
AFTER_RETRY_BEFORE_END = T0 + service.CHECKOUT_RETRY_WINDOW + timedelta(minutes=30)
PAST_END = WINDOW_END + timedelta(minutes=1)


@dataclass
class RecordingGateway(FakeGateway):
    """FakeGateway whose sessions carry what Stripe returns for Kalillac's sessions: the account
    (client_reference_id) and the creation time. No listing: an attempt cannot be resolved automatically."""

    now: datetime = T0

    def _session_for_key(self, key):
        known = key in self.sessions_by_key
        session_id = super()._session_for_key(key)
        if not known:
            state = replace(self.sessions_by_id[session_id], kalillac_user_id=self.params_by_key[key]["kalillac_user_id"],
                            created_at=self.now)
            self.sessions_by_id[session_id] = state
            self.original_by_key[key] = state
        return session_id

    def set_checkout_status(self, session_id, status, subscription_id=None):
        old = self.sessions_by_id[session_id]
        self.sessions_by_id[session_id] = replace(old, status=status, url=old.url if status == "open" else None,
                                                  subscription_id=subscription_id)

    def add_foreign_session(self, *, user_id, reference, created_at, status="open"):
        session_id = f"cs_test_foreign_{len(self.sessions_by_id) + 1}"
        self.sessions_by_id[session_id] = CheckoutSessionState(
            session_id=session_id, status=status, url=f"https://checkout.stripe.com/c/pay/{session_id}",
            expires_at=created_at + timedelta(hours=24), subscription_id=None, attempt_reference=reference,
            kalillac_user_id=user_id, created_at=created_at)
        return session_id


@dataclass
class ListingGateway(RecordingGateway):
    """Also lists Checkout Sessions as Stripe does: by creation time, newest first, paged."""

    page_size: int = 100
    list_calls: list = field(default_factory=list)
    fail_listing: bool = False
    on_list: object = None

    def list_checkout_sessions_page(self, *, created_from, created_to, customer_id, starting_after):
        self.list_calls.append((created_from, created_to, customer_id, starting_after))
        if self.on_list is not None:
            self.on_list()
        if self.fail_listing or self.fail_provider:
            raise BillingProviderError()
        found = sorted((s for s in self.sessions_by_id.values()
                        if s.created_at is not None and created_from <= s.created_at <= created_to),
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
    return service.start_checkout(user_id, gateway=gateway, session_factory=factory, price_id=PAID_PRICE,
                                  clock=lambda: at, **URLS)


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


# --- start_checkout ------------------------------------------------------------------------------------


def test_a_lost_answer_is_recovered_from_stripes_records_and_served_only_from_the_stored_session(db):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    creates = len(gateway.checkout_calls)

    result = _checkout(db, gateway, user_id, PAST_END)

    assert result.outcome == "url" and result.url == gateway.sessions_by_id[session_id].url
    assert len(gateway.checkout_calls) == creates                      # No create after the window.
    billing = _billing(db, user_id)
    assert billing.checkout_attempt_id == attempt and billing.stripe_checkout_session_id == session_id
    # The URL came from a fresh read of the stored session, after it was recorded.
    assert gateway.checkout_retrievals[-1] == session_id


def test_a_found_session_that_expired_is_discarded_and_a_new_attempt_begins(db):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    gateway.set_checkout_status(session_id, "expired")
    gateway.now = PAST_END

    result = _checkout(db, gateway, user_id, PAST_END)

    assert result.outcome == "url" and result.url != f"https://checkout.stripe.com/c/pay/{session_id}"
    assert _billing(db, user_id).checkout_attempt_id not in (None, attempt)


def test_a_found_session_already_paid_is_recorded_but_never_turned_into_a_second_checkout(db):
    gateway = ListingGateway()
    user_id = _user(db)
    _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    gateway.set_checkout_status(session_id, "complete", "sub_1")

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    assert _billing(db, user_id).stripe_checkout_session_id == session_id
    assert len(gateway.checkout_calls) == 1


def test_an_attempt_stripe_never_saw_is_cleared_only_after_its_whole_window(db, capsys):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)

    # Retry window: the same key is retried, never searched.
    gateway.fail_provider = True
    with pytest.raises(BillingProviderError):
        _checkout(db, gateway, user_id, INSIDE_RETRY)
    gateway.fail_provider = False
    assert gateway.list_calls == []

    # Past the retry window but inside the settle margin: absence is not yet proof.
    calls = len(gateway.checkout_calls)
    assert _checkout(db, gateway, user_id, AFTER_RETRY_BEFORE_END).outcome == "billing_processing"
    assert _billing(db, user_id).checkout_attempt_id == attempt and len(gateway.checkout_calls) == calls

    # Past the whole window, a complete listing with no match: the attempt produced nothing.
    gateway.now = PAST_END
    result = _checkout(db, gateway, user_id, PAST_END)
    assert result.outcome == "url"
    assert _billing(db, user_id).checkout_attempt_id not in (None, attempt)
    assert "BILLING_CHECKOUT_ATTEMPT_ABSENT" in capsys.readouterr().out
    start, end = service.checkout_attempt_search_window(T0)
    assert all((c[0], c[1]) == (start, end) for c in gateway.list_calls)


def test_a_window_is_exactly_the_retry_window_widened_by_the_margin():
    start, end = service.checkout_attempt_search_window(T0.replace(tzinfo=None))
    assert start == T0 - service.CHECKOUT_ATTEMPT_SETTLE_MARGIN
    assert end == T0 + service.CHECKOUT_RETRY_WINDOW + service.CHECKOUT_ATTEMPT_SETTLE_MARGIN
    assert service.CHECKOUT_RETRY_WINDOW < timedelta(hours=24)                # Inside Stripe's key retention.


def test_an_incomplete_listing_keeps_the_hold(db):
    gateway = ListingGateway(page_size=1)
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    for minute in range(service.CHECKOUT_SEARCH_MAX_PAGES + 1):
        gateway.add_foreign_session(user_id=str(uuid.uuid4()), reference=str(uuid.uuid4()),
                                    created_at=T0 + timedelta(minutes=minute))

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    assert _billing(db, user_id).checkout_attempt_id == attempt
    assert len(gateway.list_calls) == service.CHECKOUT_SEARCH_MAX_PAGES


def test_every_page_is_read_before_absence_is_concluded(db):
    gateway = ListingGateway(page_size=2)
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    for minute in range(7):   # Newer foreign sessions push the attempt's own onto the last page.
        gateway.add_foreign_session(user_id=str(uuid.uuid4()), reference=str(uuid.uuid4()),
                                    created_at=T0 + timedelta(minutes=minute + 1))

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "url"
    assert _billing(db, user_id).checkout_attempt_id == attempt
    assert len(gateway.list_calls) == 4


def test_a_session_with_the_reference_but_another_account_keeps_the_hold(db):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    gateway.add_foreign_session(user_id=str(uuid.uuid4()), reference=reference, created_at=T0)

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    assert _billing(db, user_id).checkout_attempt_id == attempt


def test_two_sessions_for_one_attempt_keep_the_hold(db):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    gateway.add_foreign_session(user_id=str(user_id), reference=reference, created_at=T0 + timedelta(minutes=5))

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    billing = _billing(db, user_id)
    assert billing.checkout_attempt_id == attempt and billing.stripe_checkout_session_id is None


def test_an_attempt_from_before_references_is_never_matched_by_guesswork(db):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    with db() as session, session.begin():
        session.get(AccountBilling, user_id).checkout_reference = None
    gateway.add_foreign_session(user_id=str(user_id), reference=None, created_at=T0 + timedelta(minutes=1))

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    assert _billing(db, user_id).checkout_attempt_id == attempt

    # Without any reference-less session of this account in the window, its absence is provable.
    gateway.sessions_by_id.clear()
    assert _checkout(db, gateway, user_id, PAST_END).outcome == "url"


def test_a_listing_failure_writes_nothing(db):
    gateway = ListingGateway(fail_listing=True)
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    assert _billing(db, user_id).checkout_attempt_id == attempt


def test_a_gateway_without_listing_keeps_the_previous_behaviour(db):
    gateway = RecordingGateway()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)

    assert _checkout(db, gateway, user_id, PAST_END).outcome == "billing_processing"
    assert _billing(db, user_id).checkout_attempt_id == attempt


def test_an_attempt_replaced_during_the_search_is_left_alone(db):
    gateway = ListingGateway()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    replacement = uuid.uuid4()

    def replace_attempt():
        gateway.on_list = None
        with db() as session, session.begin():
            billing = session.get(AccountBilling, user_id)
            billing.checkout_attempt_id = replacement
            billing.checkout_reference = replacement
            billing.checkout_attempt_created_at = PAST_END

    gateway.on_list = replace_attempt
    assert service._settle_unstored_attempt(user_id, gateway=gateway, session_factory=db,
                                            clock=lambda: PAST_END) == "checkout_attempt_changed"
    assert _billing(db, user_id).checkout_attempt_id == replacement


# --- reconciliation and closure ------------------------------------------------------------------------


def test_reconciliation_recovers_a_paid_session_whose_answer_was_lost(db):
    gateway = ListingGateway()
    user_id = _user(db)
    _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    gateway.set_checkout_status(session_id, "complete", "sub_1")
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    outcome = service.reconcile_account(user_id, gateway=gateway, session_factory=db,
                                        allowed_price_ids=ALLOWED_PRICES, clock=lambda: PAST_END)

    assert outcome.result == "checkout_recovered"
    billing = _billing(db, user_id)
    assert billing.stripe_subscription_id == "sub_1" and billing.checkout_attempt_id is None


@pytest.mark.parametrize("at,expected", [(AFTER_RETRY_BEFORE_END, "checkout_attempt_pending"),
                                         (PAST_END, "checkout_attempt_absent")])
def test_reconciliation_reports_pending_until_absence_is_proven(db, at, expected):
    gateway = ListingGateway()
    user_id = _user(db)
    _never_sent(db, gateway, user_id)
    outcome = service.reconcile_account(user_id, gateway=gateway, session_factory=db,
                                        allowed_price_ids=ALLOWED_PRICES, clock=lambda: at)
    assert outcome.result == expected
    assert (_billing(db, user_id).checkout_attempt_id is None) is (expected == "checkout_attempt_absent")


@pytest.mark.parametrize("at,code,closes", [(AFTER_RETRY_BEFORE_END, "checkout_attempt_pending", False),
                                            (PAST_END, "checkout_attempt_absent", True)])
def test_closure_waits_for_the_attempt_and_proceeds_once_it_is_proven_absent(file_db, at, code, closes):
    gateway = ListingGateway()
    user_id = _user(file_db)
    _never_sent(file_db, gateway, user_id)
    calls = []

    def reconcile(*args, **kwargs):
        return service._reconcile_account(*args, clock=lambda: at, **kwargs)

    result = closure.refresh_before_closure(user_id, uuid.uuid4(), lambda: calls.append(1) or "closed",
                                            gateway=gateway, session_factory=file_db,
                                            allowed_price_ids=ALLOWED_PRICES, reconcile=reconcile)
    assert result == ((code, "closed") if closes else (code, None))
    assert bool(calls) is closes


# --- the operator's evidence ---------------------------------------------------------------------------


def _resolve(factory, gateway, user_id, at=PAST_END, **evidence):
    return service.resolve_checkout_attempt(user_id, service.AttemptEvidence(**evidence), gateway=gateway,
                                            session_factory=factory, allowed_price_ids=ALLOWED_PRICES,
                                            clock=lambda: at).result


def test_an_attestation_never_overrides_stripes_own_records(db):
    gateway = ListingGateway()
    user_id = _user(db)
    attempt = _lost_answer(db, gateway, user_id)
    (session_id,) = gateway.sessions_by_id
    start, end = service.checkout_attempt_search_window(T0)

    # Stripe shows a session: "no session" is refused.
    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=attempt, searched_from=start,
                    searched_to=end) == "evidence_mismatch"
    assert _resolve(db, gateway, user_id, kind="provider_session", session_id="cs_test_other") == "evidence_mismatch"
    assert _billing(db, user_id).checkout_attempt_id == attempt
    # The matching session is applied as reconciliation would.
    assert _resolve(db, gateway, user_id, kind="provider_session", session_id=session_id) == "checkout_open"
    assert _billing(db, user_id).stripe_checkout_session_id == session_id


def test_a_no_session_attestation_must_cover_the_window_and_follow_it(db, capsys):
    gateway = RecordingGateway()                      # The automatic search cannot run.
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    start, end = service.checkout_attempt_search_window(T0)

    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=uuid.uuid4(), searched_from=start,
                    searched_to=end) == "evidence_mismatch"
    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=attempt,
                    searched_from=start + timedelta(minutes=1), searched_to=end) == "evidence_insufficient"
    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=attempt, searched_from=start,
                    searched_to=end - timedelta(minutes=1)) == "evidence_insufficient"
    assert _resolve(db, gateway, user_id, AFTER_RETRY_BEFORE_END, kind="no_session", attempt_id=attempt,
                    searched_from=start, searched_to=end) == "checkout_attempt_pending"
    assert _billing(db, user_id).checkout_attempt_id == attempt

    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=attempt, searched_from=start,
                    searched_to=end) == "checkout_attempt_attested_absent"
    assert _billing(db, user_id).checkout_attempt_id is None
    assert "BILLING_CHECKOUT_ATTEMPT_ATTESTED_ABSENT" in capsys.readouterr().out
    assert _resolve(db, gateway, user_id, kind="no_session", attempt_id=attempt, searched_from=start,
                    searched_to=end) == "no_unrecorded_attempt"


def test_an_attested_session_must_name_this_account_and_this_attempt(db):
    gateway = RecordingGateway()
    user_id = _user(db)
    attempt = _never_sent(db, gateway, user_id)
    reference = str(_billing(db, user_id).checkout_reference)
    other_account = gateway.add_foreign_session(user_id=str(uuid.uuid4()), reference=reference, created_at=T0)
    other_attempt = gateway.add_foreign_session(user_id=str(user_id), reference=str(uuid.uuid4()), created_at=T0)
    too_late = gateway.add_foreign_session(user_id=str(user_id), reference=reference, created_at=PAST_END)
    for session_id in (other_account, other_attempt, too_late):
        assert _resolve(db, gateway, user_id, kind="provider_session", session_id=session_id) == "evidence_mismatch"
    assert _billing(db, user_id).checkout_attempt_id == attempt

    own = gateway.add_foreign_session(user_id=str(user_id), reference=reference, created_at=T0, status="expired")
    assert _resolve(db, gateway, user_id, kind="provider_session", session_id=own) == "checkout_expired"
    assert _billing(db, user_id).checkout_attempt_id is None


def test_the_admin_api_binds_the_evidence_and_never_stores_a_session_id():
    from kalillac_admin.app import _attempt_evidence
    from kalillac_db.models.admin_audit_event import ACTIONS
    operation = uuid.uuid4()
    evidence, detail = _attempt_evidence({"operation_id": operation, "kind": "provider_session",
                                          "session_id": "cs_test_a1B2c3D4e5"})
    assert evidence == {"kind": "provider_session", "session_id": "cs_test_a1B2c3D4e5"}
    assert detail.startswith("session:") and len(detail) <= 48 and "cs_test" not in detail
    attempt = uuid.uuid4()
    evidence, detail = _attempt_evidence({"operation_id": operation, "kind": "no_session", "attempt_id": str(attempt),
                                          "searched_from": "2026-11-02T08:00:00Z",
                                          "searched_to": "2026-11-03T09:00:00+00:00"})
    assert evidence["attempt_id"] == attempt and evidence["searched_from"].tzinfo is not None
    assert detail.startswith("absent:") and len(detail) <= 48
    assert "checkout_attempt_resolve" in ACTIONS


@pytest.mark.parametrize("body", [
    {"kind": "provider_session", "session_id": "pi_123"},
    {"kind": "provider_session", "session_id": "cs_test_ok123456", "attempt_id": str(uuid.uuid4())},
    {"kind": "no_session", "attempt_id": "x", "searched_from": "2026-11-02T08:00:00Z",
     "searched_to": "2026-11-03T09:00:00Z"},
    {"kind": "no_session", "attempt_id": str(uuid.uuid4()), "searched_from": "2026-11-02T08:00:00",
     "searched_to": "2026-11-03T09:00:00Z"},
    {"kind": "no_session", "attempt_id": str(uuid.uuid4()), "searched_from": "2026-11-03T09:00:00Z",
     "searched_to": "2026-11-02T08:00:00Z"},
    {"kind": "elapsed"},
])
def test_the_admin_api_refuses_malformed_evidence(body):
    from kalillac_admin.app import ApiError, _attempt_evidence
    with pytest.raises(ApiError):
        _attempt_evidence({"operation_id": uuid.uuid4(), **body})

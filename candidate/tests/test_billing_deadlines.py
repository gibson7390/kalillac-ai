"""Bounded billing work (kalillac_billing.deadlines): provider budgets, operation deadlines, database limits.

A provider call is started only while its operation's deadline still covers it; a call not started changed
nothing (BillingDeadlineExceeded is a BillingRequestRefused). A started call keeps its own meaning, so a
deadline never turns an unknown outcome into a known one. Every billing transaction bounds its lock waits,
statements and idle time. Synthetic SQLite and a fake gateway only; no network.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy.exc import OperationalError

import kalillac_billing.deadlines as deadlines
import kalillac_billing.service as service
from kalillac_billing import closure
from kalillac_billing.gateway import BillingProviderError, BillingRequestRefused
from kalillac_db.models import AccountBilling, Base, User
from kalillac_db.repositories.entitlements import create_default_entitlement

from account_test_db import make_session_factory, make_sqlite_engine, make_sqlite_file_engine
from test_billing import ALLOWED_PRICES, CONFIG, PAID_PRICE, FakeGateway, _subscription
from test_billing_closure import Stripe

URLS = dict(success_url="https://kalillac.ai/billing/success", cancel_url="https://kalillac.ai/billing/cancel")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Orig(Exception):
    def __init__(self, sqlstate):
        super().__init__("synthetic")
        self.sqlstate = sqlstate


def _db_error(sqlstate="55P03"):
    return OperationalError("SELECT 1", {}, _Orig(sqlstate))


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


@pytest.fixture
def gateway():
    return FakeGateway()


def _user(factory):
    user_id = uuid.uuid4()
    with factory() as session, session.begin():
        session.add(User(id=user_id, email=f"{user_id.hex[:8]}@example.com", password_hash="h"))
        session.flush()
        create_default_entitlement(session, user_id)
    return user_id


def _link(factory, user_id, **values):
    with factory() as session, session.begin():
        billing = session.get(AccountBilling, user_id) or AccountBilling(user_id=user_id)
        values = {"stripe_customer_id": "cus_1", "stripe_subscription_id": "sub_1", **values}
        for name, value in values.items():
            setattr(billing, name, value)
        session.add(billing)


# --- the budget arithmetic ------------------------------------------------------------------------------


def test_the_fixed_budgets_are_consistent():
    assert deadlines.STRIPE_MAX_NETWORK_RETRIES == 0
    assert deadlines.PROVIDER_CALL_BUDGET_SECONDS == (deadlines.STRIPE_CONNECT_TIMEOUT_SECONDS
                                                      + deadlines.STRIPE_READ_TIMEOUT_SECONDS)
    idle = int(deadlines.BILLING_IDLE_TIMEOUT.rstrip("s"))
    for seconds in (deadlines.CHECKOUT_DEADLINE_SECONDS, deadlines.WEBHOOK_DEADLINE_SECONDS,
                    deadlines.SUBSCRIPTION_CHANGE_DEADLINE_SECONDS, deadlines.RECONCILE_DEADLINE_SECONDS,
                    deadlines.CLOSURE_DEADLINE_SECONDS):
        assert deadlines.PROVIDER_CALL_BUDGET_SECONDS <= seconds < idle
    # A cancel or resume fits its read, its change and the change's read-back.
    assert deadlines.SUBSCRIPTION_CHANGE_DEADLINE_SECONDS >= 3 * deadlines.PROVIDER_CALL_BUDGET_SECONDS
    assert deadlines.BILLING_TIMEOUT_STATEMENTS == (
        "SET LOCAL lock_timeout = '5s'", "SET LOCAL statement_timeout = '30s'",
        "SET LOCAL idle_in_transaction_session_timeout = '180s'")


def test_a_call_starts_only_while_the_deadline_covers_it():
    clock = Clock()
    deadline = deadlines.BillingDeadline(50, clock=clock, call_budget=20)
    deadline.require_call()
    deadline.require_call(calls=2)
    clock.now += 11
    deadline.require_call()
    with pytest.raises(deadlines.BillingDeadlineExceeded):
        deadline.require_call(calls=2)
    clock.now += 20
    with pytest.raises(deadlines.BillingDeadlineExceeded) as exceeded:
        deadline.require_call()
    # "Not sent, nothing changed": every caller already treats a refusal that way.
    assert isinstance(exceeded.value, BillingRequestRefused) and isinstance(exceeded.value, BillingProviderError)
    assert str(exceeded.value) == ""


def test_the_bounded_gateway_checks_only_provider_calls(gateway):
    clock = Clock()
    bounded = deadlines.DeadlineGateway(gateway, deadlines.BillingDeadline(25, clock=clock, call_budget=20))
    gateway.subscriptions["sub_1"] = _subscription(uuid.uuid4())
    assert bounded.retrieve_subscription("sub_1").subscription_id == "sub_1"
    assert bounded.subscriptions is gateway.subscriptions                  # State passes straight through.
    clock.now += 10
    with pytest.raises(deadlines.BillingDeadlineExceeded):
        bounded.retrieve_subscription("sub_1")
    assert gateway.retrieve_calls == ["sub_1"]                              # The late call was never sent.
    with pytest.raises(Exception):
        bounded.parse_webhook(b"{}", "invalid")                             # Local: not bounded, not refused.
    assert deadlines.bounded(bounded, 1) is bounded                         # The outer deadline is kept.
    assert deadlines.bounded(None, 1) is None
    assert getattr(deadlines.bounded(gateway, 1), "list_checkout_sessions_page", None) is None


def test_the_stripe_client_is_built_without_automatic_retries_and_with_timeouts(monkeypatch):
    stripe = pytest.importorskip("stripe")
    from kalillac_billing import stripe_gateway
    built = {}

    class Http:
        def __init__(self, **kwargs):
            built["http"] = kwargs

    def client(key, **kwargs):
        built["client"] = (key, kwargs)
        return object()

    monkeypatch.setattr(stripe, "RequestsClient", Http)
    monkeypatch.setattr(stripe, "StripeClient", client)
    stripe_gateway.StripeGateway(CONFIG)
    key, options = built["client"]
    assert key == CONFIG.secret_key and options["max_network_retries"] == 0
    assert isinstance(options["http_client"], Http)
    assert built["http"] == {"timeout": (deadlines.STRIPE_CONNECT_TIMEOUT_SECONDS,
                                         deadlines.STRIPE_READ_TIMEOUT_SECONDS)}


# --- database limits ------------------------------------------------------------------------------------


class _RecordingSession:
    def __init__(self, dialect):
        self.executed = []
        self._bind = type("Bind", (), {"dialect": type("D", (), {"name": dialect})()})()

    def get_bind(self):
        return self._bind

    def execute(self, statement):
        self.executed.append(str(statement))


def test_every_billing_transaction_gets_the_limits_and_an_unknown_database_is_refused():
    session = _RecordingSession("postgresql")
    service.apply_billing_limits(session)
    assert session.executed == list(deadlines.BILLING_TIMEOUT_STATEMENTS)
    session = _RecordingSession("sqlite")
    service.apply_billing_limits(session)
    assert session.executed == []
    with pytest.raises(RuntimeError):
        service.apply_billing_limits(_RecordingSession("mysql"))


def test_the_limits_precede_the_billing_gate_in_customer_transactions(db, gateway, monkeypatch):
    user_id = _user(db)
    order = []
    real_limits, real_gate = service.apply_billing_limits, service.lock_billing_operations
    monkeypatch.setattr(service, "apply_billing_limits", lambda s: order.append("limits") or real_limits(s))
    monkeypatch.setattr(service, "lock_billing_operations", lambda s, u: order.append("gate") or real_gate(s, u))
    assert service.start_checkout(user_id, gateway=gateway, session_factory=db, price_id=PAID_PRICE,
                                  **URLS).outcome == "url"
    subscriber = _user(db)
    _link(db, subscriber, subscription_status="active")
    stripe = Stripe()
    stripe.subscriptions["sub_1"] = _subscription(subscriber)
    assert service.cancel_subscription(subscriber, gateway=stripe, session_factory=db,
                                       allowed_price_ids=ALLOWED_PRICES).outcome == "scheduled"
    gates = [i for i, step in enumerate(order) if step == "gate"]
    assert len(gates) >= 2 and all(i > 0 and order[i - 1] == "limits" for i in gates)


def test_a_checkout_lock_timeout_is_a_clean_retry_later(db, gateway, monkeypatch):
    user_id = _user(db)

    def busy(session, user):
        raise _db_error("55P03")

    monkeypatch.setattr(service, "lock_billing_operations", busy)
    with pytest.raises(BillingProviderError):
        service.start_checkout(user_id, gateway=gateway, session_factory=db, price_id=PAID_PRICE, **URLS)
    assert gateway.checkout_calls == []


def test_a_checkout_without_time_for_its_create_sends_nothing(db, gateway, monkeypatch):
    user_id = _user(db)
    # The operation's deadline is fixed when start_checkout is decorated (with_deadline), so the exhausted
    # deadline is given as the caller's own, earlier one, which a nested operation always keeps.
    spent = deadlines.DeadlineGateway(gateway, deadlines.BillingDeadline(0))
    with pytest.raises(deadlines.BillingDeadlineExceeded):
        service.start_checkout(user_id, gateway=spent, session_factory=db, price_id=PAID_PRICE, **URLS)
    assert gateway.checkout_calls == []
    with db() as session:                      # The attempt is kept: the next request retries its key.
        assert session.get(AccountBilling, user_id).checkout_attempt_id is not None


# --- subscription changes: unknown outcomes stay unknown -------------------------------------------------


def test_a_database_failure_before_any_change_is_not_an_unknown_outcome(db, monkeypatch):
    user_id = _user(db)
    _link(db, user_id, subscription_status="active")
    gateway = Stripe()
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    def busy(session, user):
        raise _db_error("55P03")

    # The billing gate is the first lock the change waits for (the account row is locked only at its end).
    monkeypatch.setattr(service, "lock_billing_operations", busy)
    outcome = service.cancel_subscription(user_id, gateway=gateway, session_factory=db,
                                          allowed_price_ids=ALLOWED_PRICES)
    assert outcome.outcome == "provider_unavailable"
    assert gateway.retrievals == [] and gateway.changes == []


def test_the_account_row_lock_at_the_end_of_a_sent_change_failing_stays_unknown(db, monkeypatch):
    """The account row is locked only at the end (_AccountSeal), after Stripe: a lock timeout there rolls
    the record back, but the change was sent, so the outcome is unknown, never 'not sent'."""
    user_id = _user(db)
    _link(db, user_id, subscription_status="active")
    gateway = Stripe()
    gateway.subscriptions["sub_1"] = _subscription(user_id)

    def busy(session, user):
        raise _db_error("55P03")

    monkeypatch.setattr(service, "lock_account", busy)
    outcome = service.cancel_subscription(user_id, gateway=gateway, session_factory=db,
                                          allowed_price_ids=ALLOWED_PRICES)
    assert outcome.outcome == "outcome_unknown" and len(gateway.changes) == 1


def test_a_database_failure_after_the_change_was_sent_stays_unknown(db, monkeypatch):
    user_id = _user(db)
    _link(db, user_id, subscription_status="active")
    gateway = Stripe()
    gateway.subscriptions["sub_1"] = _subscription(user_id)
    real = service._reconcile_subscription
    calls = []

    def failing(session, user, state, **kwargs):
        calls.append(state.cancel_at_period_end)
        if state.cancel_at_period_end:
            raise _db_error("57014")
        return real(session, user, state, **kwargs)

    monkeypatch.setattr(service, "_reconcile_subscription", failing)
    outcome = service.cancel_subscription(user_id, gateway=gateway, session_factory=db,
                                          allowed_price_ids=ALLOWED_PRICES)
    assert outcome.outcome == "outcome_unknown" and True in calls and len(gateway.changes) == 1


def test_a_change_is_not_sent_without_time_for_its_read_back(gateway):
    clock = Clock()
    bounded = deadlines.DeadlineGateway(gateway, deadlines.BillingDeadline(30, clock=clock, call_budget=20))
    sent = []
    result = service._change_subscription(bounded, "sub_1", lambda: sent.append(1), lambda state: True)
    assert result == "provider_unavailable" and sent == []


def test_a_change_with_time_for_its_read_back_is_sent_and_read_back(gateway):
    user_id = uuid.uuid4()
    gateway.subscriptions["sub_1"] = _subscription(user_id, cancel_at_period_end=True)
    clock = Clock()
    bounded = deadlines.DeadlineGateway(gateway, deadlines.BillingDeadline(45, clock=clock, call_budget=20))
    sent = []
    state, confirmed = service._change_subscription(bounded, "sub_1", lambda: sent.append(1),
                                                    lambda state: state.cancel_at_period_end)
    assert sent == [1] and confirmed and gateway.retrieve_calls == ["sub_1"]


# --- closure without Stripe: only an account Stripe cannot know --------------------------------------------


@pytest.mark.parametrize("values,guard_admits", [
    (dict(), True),                                                                         # Never subscribed.
    (dict(subscription_status="canceled"), False),                                         # 0039: a customer
    (dict(subscription_status="incomplete_expired"), False),                               # needs Stripe.
    (dict(subscription_status="active", cancel_at_period_end=True), False),               # Still needs Stripe.
    (dict(subscription_status="active"), False),
    (dict(subscription_status="past_due"), False),
    (dict(subscription_status="canceled", checkout_attempt_id=uuid.uuid4()), False),       # Checkout pending.
    (dict(subscription_status="canceled", stripe_checkout_session_id="cs_test_1"), False),
])
def test_an_unreachable_stripe_never_closes_a_known_customer(file_db, values, guard_admits, monkeypatch):
    # A3 / 0039: an account Stripe knows (a customer, even with an ended subscription) is never closed without
    # Stripe's complete customer-wide answer, and the database guard (guard_admits) now requires it as well.
    gateway = FakeGateway(fail_provider=True)
    user_id = _user(file_db)
    if values:
        _link(file_db, user_id, **values)
    calls = []
    code, result = closure.refresh_before_closure(
        user_id, uuid.uuid4(), lambda: calls.append(1) or "closed", gateway=gateway, session_factory=file_db,
        allowed_price_ids=ALLOWED_PRICES)
    with file_db() as session:
        billing = session.get(AccountBilling, user_id)
        mirror = not closure.confirmation_required(billing) and not closure.closure_blockers(billing)
        confirmed = billing is not None and billing.closure_operation_id is not None
    if values == dict():
        # Nothing at Stripe: no provider call is needed at all.
        assert (code, result) == ("nothing_to_reconcile", "closed")
    else:
        assert code in ("provider_unavailable", "customer_listing_unavailable")
        assert (result, calls, confirmed) == (None, [], False)
    assert mirror is guard_admits


def test_an_unreachable_stripe_still_closes_an_account_stripe_never_knew(file_db):
    # The fallback is kept for what Stripe cannot charge: a billing row with no customer and nothing pending.
    gateway = FakeGateway(fail_provider=True)
    user_id = _user(file_db)
    _link(file_db, user_id, stripe_customer_id=None, stripe_subscription_id=None)
    code, result = closure.refresh_before_closure(
        user_id, uuid.uuid4(), lambda: "closed", gateway=gateway, session_factory=file_db,
        allowed_price_ids=ALLOWED_PRICES)
    assert result == "closed"


def test_a_closure_refresh_out_of_time_never_closes_a_known_customer(file_db, monkeypatch):
    monkeypatch.setattr(deadlines, "CLOSURE_DEADLINE_SECONDS", 0)
    gateway = FakeGateway()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="canceled")
    gateway.subscriptions["sub_1"] = _subscription(user_id, status="canceled")
    calls = []
    code, result = closure.refresh_before_closure(
        user_id, uuid.uuid4(), lambda: calls.append(1) or "closed", gateway=gateway, session_factory=file_db,
        allowed_price_ids=ALLOWED_PRICES)
    assert (code, result, calls) == ("provider_unavailable", None, []) and gateway.retrieve_calls == []


def test_the_close_step_is_admitted_only_while_it_fits_the_closure_deadline(file_db, monkeypatch):
    # A4, outer admission: even an account with nothing at Stripe is not closed once the closure's deadline can
    # no longer cover the close step itself (the V1 authority's transaction, CLOSURE_ADMISSION_SECONDS).
    user_id = _user(file_db)
    calls = []
    monkeypatch.setattr(deadlines, "CLOSURE_DEADLINE_SECONDS", deadlines.CLOSURE_ADMISSION_SECONDS - 1)
    code, result = closure.refresh_before_closure(
        user_id, uuid.uuid4(), lambda: calls.append(1) or "closed", gateway=FakeGateway(), session_factory=file_db,
        allowed_price_ids=ALLOWED_PRICES)
    assert (code, result, calls) == ("deadline_exceeded", None, [])
    monkeypatch.setattr(deadlines, "CLOSURE_DEADLINE_SECONDS", deadlines.CLOSURE_ADMISSION_SECONDS + 30)
    code, result = closure.refresh_before_closure(
        user_id, uuid.uuid4(), lambda: calls.append(1) or "closed", gateway=FakeGateway(), session_factory=file_db,
        allowed_price_ids=ALLOWED_PRICES)
    assert (code, result, calls) == ("nothing_to_reconcile", "closed", [1])
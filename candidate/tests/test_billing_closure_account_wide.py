"""A3: a closure reconciles the whole Stripe customer, never the linked subscription alone
(docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A3).

The guard judges the linked subscription. Before a closure confirmation is written, the refresh reads, for the
account's Stripe customer: every open Checkout Session (expired first, then read back), every subscription,
every invoice and every PaymentIntent. Anything the customer can still be charged for refuses the closure with
its own code (no confirmation written, nothing closed). Only complete evidence counts: a failed, malformed,
over-long or mislabelled listing, an unconfirmed expiry or a missing listing refuses with its own code too,
whatever the linked subscription's state, and Stripe being unreachable never closes a known customer.
Synthetic SQLite and a fake gateway only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import uuid

import pytest
from sqlalchemy import select, update

from kalillac_billing import closure, service
from kalillac_billing.gateway import (BillingProviderError, BillingRequestRefused, CheckoutSessionPage,
                                      CheckoutSessionState, InvoicePage, InvoiceState, PaymentIntentState,
                                      SubscriptionPage)
from kalillac_db.models import AccountBilling, BillingCase, User

from test_billing import ALLOWED_PRICES, FakeGateway, _subscription
from test_billing_deadlines import _link, _user, file_db  # noqa: F401  (fixture)


@dataclass
class Listing(FakeGateway):
    """FakeGateway whose customer listings can fail, be served in pages, or name another customer, and whose
    Checkout Sessions can be expired."""

    fail_listing: bool = False
    page_size: int = 100
    listings: list = field(default_factory=list)
    expire_calls: list = field(default_factory=list)
    expire_fails: bool = False
    complete_on_expire: bool = False

    def list_customer_subscriptions_page(self, *, customer_id, starting_after):
        self.listings.append(("subscriptions", customer_id, starting_after))
        if self.fail_listing:
            raise BillingProviderError()
        found = [s for s in self.subscriptions.values() if s.customer_id == customer_id and s.status != "canceled"]
        if starting_after is not None:
            ids = [s.subscription_id for s in found]
            found = found[ids.index(starting_after) + 1:]
        page = tuple(found[:self.page_size])
        return SubscriptionPage(subscriptions=page, has_more=len(found) > len(page),
                                last_id=page[-1].subscription_id if page else None)

    def list_customer_open_checkout_sessions_page(self, *, customer_id, starting_after):
        self.listings.append(("sessions", customer_id, starting_after))
        return super().list_customer_open_checkout_sessions_page(customer_id=customer_id,
                                                                  starting_after=starting_after)

    def list_customer_invoices_page(self, *, customer_id, starting_after):
        self.listings.append(("invoices", customer_id, starting_after))
        return super().list_customer_invoices_page(customer_id=customer_id, starting_after=starting_after)

    def list_customer_payment_intents_page(self, *, customer_id, starting_after):
        self.listings.append(("payment_intents", customer_id, starting_after))
        return super().list_customer_payment_intents_page(customer_id=customer_id, starting_after=starting_after)

    def expire_checkout_session(self, session_id):
        self.expire_calls.append(session_id)
        old = self.sessions_by_id[session_id]
        if self.complete_on_expire:          # Paid a moment before the expiry: Stripe refuses it.
            self.sessions_by_id[session_id] = CheckoutSessionState(
                session_id, "complete", None, old.expires_at, "sub_late", customer_id=old.customer_id)
            raise BillingRequestRefused()
        if self.expire_fails:
            raise BillingProviderError()
        self.sessions_by_id[session_id] = CheckoutSessionState(
            session_id, "expired", None, old.expires_at, None, customer_id=old.customer_id)
        return self.sessions_by_id[session_id]


def _ending(user_id):
    return _subscription(user_id, cancel_at_period_end=True)


def _close(db, gateway, user_id, operation=None):
    calls = []
    code, result = closure.refresh_before_closure(
        user_id, operation or uuid.uuid4(), lambda: calls.append(1) or "closed", gateway=gateway,
        session_factory=db, allowed_price_ids=ALLOWED_PRICES)
    return code, result, calls


def _confirmation(db, user_id):
    with db() as session:
        return session.get(AccountBilling, user_id).closure_operation_id


def _ending_account(db, gateway):
    user_id = _user(db)
    _link(db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    return user_id


def _refused(db, gateway, user_id, code):
    assert _close(db, gateway, user_id) == (code, None, [])
    assert _confirmation(db, user_id) is None                     # No confirmation exists to close with.


# --- a complete reading that finds nothing owed closes ----------------------------------------------------


def test_the_whole_customer_is_read_and_then_closed(file_db):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    operation = uuid.uuid4()
    code, result, calls = _close(file_db, gateway, user_id, operation)
    assert result == "closed" and calls == [1]
    assert [kind for kind, _, _ in gateway.listings] == ["sessions", "subscriptions", "invoices", "payment_intents"]
    assert {customer for _, customer, _ in gateway.listings} == {"cus_1"}
    assert _confirmation(file_db, user_id) == operation


@pytest.mark.parametrize("status", ["canceled", "incomplete_expired"])
def test_terminal_subscriptions_of_the_customer_do_not_block(file_db, status):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status=status)
    assert _close(file_db, gateway, user_id)[1] == "closed"


@pytest.mark.parametrize("status,remaining", [("paid", 0), ("void", 0), ("open", 0), ("draft", 0),
                                              ("uncollectible", 0)])
def test_settled_or_empty_invoices_do_not_block(file_db, status, remaining):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.invoices.append(InvoiceState("in_1", "cus_1", status, remaining))
    assert _close(file_db, gateway, user_id)[1] == "closed"


@pytest.mark.parametrize("status", ["succeeded", "canceled"])
def test_final_payments_do_not_block(file_db, status):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.payment_intents.append(PaymentIntentState("pi_1", "cus_1", status))
    assert _close(file_db, gateway, user_id)[1] == "closed"


def test_an_account_without_a_customer_lists_nothing(file_db):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, stripe_customer_id=None, stripe_subscription_id=None)
    code, result, calls = _close(file_db, gateway, user_id)
    assert result == "closed" and gateway.listings == []


# --- anything the customer can still be charged for refuses ----------------------------------------------


@pytest.mark.parametrize("status", ["active", "trialing", "past_due", "unpaid", "incomplete", "paused",
                                    "some_future_status"])
def test_another_live_subscription_of_the_customer_refuses_the_closure(file_db, status):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status=status)
    _refused(file_db, gateway, user_id, "customer_subscription_live")


def test_an_unlinked_subscription_set_to_end_still_refuses(file_db):
    # No safety net reacts if it is resumed later, so only a terminal one is accepted.
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="canceled")
    gateway.subscriptions["sub_1"] = _subscription(user_id, status="canceled")
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", cancel_at_period_end=True)
    _refused(file_db, gateway, user_id, "customer_subscription_live")


def test_a_terminal_linked_subscription_does_not_excuse_the_rest_of_the_customer(file_db):
    # The guard alone would close this account (its linked subscription is terminal): the refresh does not.
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="canceled")
    gateway.subscriptions["sub_1"] = _subscription(user_id, status="canceled")
    gateway.invoices.append(InvoiceState("in_1", "cus_1", "open", 1200))
    _refused(file_db, gateway, user_id, "customer_invoice_outstanding")


@pytest.mark.parametrize("status", ["open", "draft", "uncollectible", "some_future_status"])
def test_an_amount_still_owed_refuses_the_closure(file_db, status):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.invoices.append(InvoiceState("in_1", "cus_1", status, 500))
    _refused(file_db, gateway, user_id, "customer_invoice_outstanding")


@pytest.mark.parametrize("status", ["processing", "requires_action", "requires_confirmation", "requires_capture",
                                    "requires_payment_method", None, "some_future_status"])
def test_a_payment_still_in_flight_refuses_the_closure(file_db, status):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.payment_intents.append(PaymentIntentState("pi_1", "cus_1", status))
    _refused(file_db, gateway, user_id, "customer_payment_pending")


# --- Checkout: nothing can be completed after the closure -------------------------------------------------


def _open_session(gateway, session_id="cs_open", customer="cus_1"):
    gateway.sessions_by_id[session_id] = CheckoutSessionState(session_id, "open", "https://checkout/x", None, None,
                                                              customer_id=customer)


def test_an_open_checkout_of_the_customer_is_expired_before_the_closure(file_db):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    _open_session(gateway)
    assert _close(file_db, gateway, user_id)[1] == "closed"
    assert gateway.expire_calls == ["cs_open"] and gateway.sessions_by_id["cs_open"].status == "expired"


def test_a_checkout_completed_while_closing_refuses_the_closure(file_db):
    gateway = Listing(complete_on_expire=True)
    user_id = _ending_account(file_db, gateway)
    _open_session(gateway)
    _refused(file_db, gateway, user_id, "customer_checkout_completed")


def test_an_expiry_that_cannot_be_confirmed_refuses_the_closure(file_db):
    gateway = Listing(expire_fails=True)                  # Not expired, and the read-back still says open.
    user_id = _ending_account(file_db, gateway)
    _open_session(gateway)
    _refused(file_db, gateway, user_id, "customer_checkout_expiry_unconfirmed")


def test_the_accounts_own_open_session_is_expired_and_cleared(file_db):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="canceled", checkout_attempt_id=uuid.uuid4(),
          stripe_checkout_session_id="cs_own")
    gateway.subscriptions["sub_1"] = _subscription(user_id, status="canceled")
    gateway.sessions_by_id["cs_own"] = CheckoutSessionState("cs_own", "open", "https://checkout/own", None, None)
    assert _close(file_db, gateway, user_id)[1] == "closed"
    assert "cs_own" in gateway.expire_calls
    with file_db() as session:
        row = session.get(AccountBilling, user_id)
        assert (row.stripe_checkout_session_id, row.checkout_attempt_id) == (None, None)


def _expired_checkout_only(db, gateway, reported_customer, linked_customer=None, snapshot=None):
    """The regression: an account whose only evidence of a Stripe relationship is its stored Checkout Session.
    Stripe created a customer for it (Checkout does so on the first payment attempt) and the session then
    expired; no webhook linked the customer. snapshot: the attempt's own customer (checkout_customer_id)."""
    user_id = _user(db)
    _link(db, user_id, stripe_customer_id=linked_customer, stripe_subscription_id=None,
          checkout_attempt_id=uuid.uuid4(), stripe_checkout_session_id="cs_exp", checkout_customer_id=snapshot)
    gateway.sessions_by_id["cs_exp"] = CheckoutSessionState("cs_exp", "expired", None, None, None,
                                                            customer_id=reported_customer)
    return user_id


def _stored(db, user_id):
    with db() as session:
        row = session.get(AccountBilling, user_id)
        return row.stripe_customer_id, row.stripe_checkout_session_id


def test_an_expired_checkout_keeps_the_customer_it_created_and_its_debt_refuses_the_closure(file_db):
    """Discarding the expired session must not erase the only evidence of the customer: it is kept on the
    account, the whole customer is read, and what it still owes refuses the closure."""
    gateway = Listing()
    user_id = _expired_checkout_only(file_db, gateway, "cus_new")
    gateway.invoices.append(InvoiceState("in_1", "cus_new", "open", 1200))
    _refused(file_db, gateway, user_id, "customer_invoice_outstanding")
    assert _stored(file_db, user_id)[0] == "cus_new"
    assert {customer for _, customer, _ in gateway.listings} == {"cus_new"}


def test_an_expired_checkout_customer_with_nothing_owed_is_read_and_then_closed(file_db):
    gateway = Listing()
    user_id = _expired_checkout_only(file_db, gateway, "cus_new")
    code, result, calls = _close(file_db, gateway, user_id)
    assert result == "closed" and calls == [1]
    assert [kind for kind, _, _ in gateway.listings] == ["sessions", "subscriptions", "invoices", "payment_intents"]
    assert {customer for _, customer, _ in gateway.listings} == {"cus_new"}
    assert _stored(file_db, user_id) == ("cus_new", None)


def test_an_expired_checkout_naming_another_customer_keeps_its_evidence_and_refuses(file_db):
    """The session reports a customer other than the account's: identity is not resolved, so nothing is
    discarded and the closure is refused."""
    gateway = Listing()
    user_id = _expired_checkout_only(file_db, gateway, "cus_other", linked_customer="cus_1")
    code, result, calls = _close(file_db, gateway, user_id)
    assert result is None and calls == [] and code is not None
    assert _confirmation(file_db, user_id) is None
    assert _stored(file_db, user_id) == ("cus_1", "cs_exp")


def test_an_expired_checkout_whose_customer_belongs_to_another_account_refuses(file_db):
    gateway = Listing()
    other = _user(file_db)
    _link(file_db, other, stripe_customer_id="cus_new", stripe_subscription_id=None)
    user_id = _expired_checkout_only(file_db, gateway, "cus_new")
    code, result, calls = _close(file_db, gateway, user_id)
    assert result is None and calls == [] and code is not None
    assert _stored(file_db, user_id) == (None, "cs_exp")


def _snapshot(db, user_id):
    with db() as session:
        return session.get(AccountBilling, user_id).checkout_customer_id


# B2: Stripe's report of the expired session carries no customer, but the attempt was created for one (its
# snapshot). The absence proves nothing: the snapshot customer is kept, read whole, and what it owes refuses.
def test_an_expired_checkout_reported_without_a_customer_keeps_the_snapshot_and_its_debt_refuses(file_db):
    gateway = Listing()
    user_id = _expired_checkout_only(file_db, gateway, None, snapshot="cus_snap")
    gateway.invoices.append(InvoiceState("in_1", "cus_snap", "open", 1200))
    _refused(file_db, gateway, user_id, "customer_invoice_outstanding")
    assert _stored(file_db, user_id)[0] == "cus_snap"
    assert {customer for _, customer, _ in gateway.listings} == {"cus_snap"}


def test_an_expired_checkout_reported_without_a_customer_closes_only_after_the_snapshot_is_read(file_db):
    gateway = Listing()
    user_id = _expired_checkout_only(file_db, gateway, None, snapshot="cus_snap")
    code, result, calls = _close(file_db, gateway, user_id)
    assert result == "closed" and calls == [1]
    assert {customer for _, customer, _ in gateway.listings} == {"cus_snap"}
    assert _stored(file_db, user_id) == ("cus_snap", None)


def test_an_expired_checkout_naming_another_customer_than_its_snapshot_keeps_everything_and_refuses(file_db):
    """The session was created for cus_snap but Stripe reports cus_other: neither is written over the other,
    nothing is cleared, no confirmation is written and the closure is refused until reconciled."""
    gateway = Listing()
    user_id = _expired_checkout_only(file_db, gateway, "cus_other", snapshot="cus_snap")
    code, result, calls = _close(file_db, gateway, user_id)
    assert result is None and calls == [] and code is not None
    assert _confirmation(file_db, user_id) is None
    assert _stored(file_db, user_id) == (None, "cs_exp") and _snapshot(file_db, user_id) == "cus_snap"


# --- only complete evidence counts ------------------------------------------------------------------------


def _many(gateway, user_id, count):
    for n in range(count):
        gateway.subscriptions[f"sub_x{n}"] = _subscription(user_id, subscription_id=f"sub_x{n}",
                                                           status="incomplete_expired")


def test_every_page_is_read(file_db):
    gateway = Listing(page_size=1)
    user_id = _ending_account(file_db, gateway)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status="incomplete_expired")
    gateway.subscriptions["sub_3"] = _subscription(user_id, subscription_id="sub_3")
    _refused(file_db, gateway, user_id, "customer_subscription_live")
    assert [after for kind, _, after in gateway.listings if kind == "subscriptions"] == [None, "sub_1", "sub_2"]


@pytest.mark.parametrize("linked", [dict(subscription_status="active", cancel_at_period_end=True),
                                    dict(subscription_status="canceled")])
@pytest.mark.parametrize("failure,code", [
    ("failed", "customer_listing_unavailable"),
    ("incomplete", "customer_listing_incomplete"),
    ("other_customer", "customer_identity_mismatch"),
    ("no_customer", "customer_identity_mismatch"),
    ("invoices_other_customer", "customer_identity_mismatch"),
])
def test_without_complete_evidence_a_known_customer_is_never_closed(file_db, linked, failure, code):
    # The second case is the one the guard alone would admit: a terminal linked subscription.
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, **linked)
    gateway.subscriptions["sub_1"] = _subscription(
        user_id, **({"status": "canceled"} if linked["subscription_status"] == "canceled"
                    else {"cancel_at_period_end": True}))
    if failure == "failed":
        gateway.fail_listing = True
    elif failure == "incomplete":
        gateway.page_size = 1
        _many(gateway, user_id, service.CUSTOMER_LISTING_PAGES + 1)
    elif failure in ("other_customer", "no_customer"):
        original = gateway.list_customer_subscriptions_page
        stray = "cus_9" if failure == "other_customer" else None

        def mislabelled(**kwargs):
            page = original(**kwargs)
            return SubscriptionPage(subscriptions=page.subscriptions + (
                _subscription(None, subscription_id="sub_9", customer_id=stray),), has_more=False, last_id="sub_9")

        gateway.list_customer_subscriptions_page = mislabelled
    else:
        gateway.list_customer_invoices_page = lambda **kwargs: InvoicePage(
            invoices=(InvoiceState("in_9", "cus_9", "paid", 0),), has_more=False, last_id="in_9")
    _refused(file_db, gateway, user_id, code)


@pytest.mark.parametrize("missing", ["list_customer_subscriptions_page", "list_customer_invoices_page",
                                     "list_customer_payment_intents_page",
                                     "list_customer_open_checkout_sessions_page"])
def test_a_gateway_without_a_listing_is_never_taken_as_evidence(file_db, missing):
    NoListing = type("NoListing", (Listing,), {missing: None})
    gateway = NoListing()
    user_id = _ending_account(file_db, gateway)
    _refused(file_db, gateway, user_id, "customer_listing_unsupported")


def test_a_page_with_more_and_no_cursor_is_incomplete(file_db):
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    gateway.list_customer_open_checkout_sessions_page = lambda **kwargs: CheckoutSessionPage(
        sessions=(), has_more=True, last_id=None)
    _refused(file_db, gateway, user_id, "customer_listing_incomplete")


def test_a_refresh_that_wrote_no_confirmation_never_closes_a_known_customer(file_db):
    # Defence in depth: whatever a reconciliation reports, a customer closes only on its own confirmation.
    gateway = Listing()
    user_id = _ending_account(file_db, gateway)
    calls = []
    code, result = closure.refresh_before_closure(
        user_id, uuid.uuid4(), lambda: calls.append(1) or "closed", gateway=gateway, session_factory=file_db,
        allowed_price_ids=ALLOWED_PRICES, reconcile=lambda *args, **kwargs: service.ReconcileOutcome("checkout_open"))
    assert (code, result, calls) == ("customer_closure_unconfirmed", None, [])


# --- after the closure: a late subscription is accounted for, never silently dropped ----------------------


def _deleted(db, user_id):
    from datetime import datetime, timezone
    with db() as session, session.begin():
        session.execute(update(User).where(User.id == user_id).values(deletion_requested_at=datetime.now(timezone.utc)))


def _deliver(db, gateway, event_id, sub, user_id, customer="cus_1"):
    payload = json.dumps({"id": event_id, "type": "customer.subscription.created", "subscription": sub,
                          "customer": customer, "user": str(user_id)}).encode()
    return service.process_webhook(payload, "valid", gateway=gateway, session_factory=db,
                                   allowed_price_ids=ALLOWED_PRICES, livemode=False).result


class Cancelling(Listing):
    def cancel_subscription(self, subscription_id, *, at_period_end, idempotency_key):
        from dataclasses import replace
        self.subscriptions[subscription_id] = replace(self.subscriptions[subscription_id], cancel_at_period_end=True)
        return self.subscriptions[subscription_id]


def _closed_cases(db):
    with db() as session:
        return [(c.kind, c.provider_object_id, c.reason) for c in session.scalars(select(BillingCase))]


def test_a_conflicting_subscription_after_closure_is_cancelled_and_recorded(file_db):
    gateway = Cancelling()
    user_id = _ending_account(file_db, gateway)
    _deleted(file_db, user_id)
    gateway.subscriptions["sub_late"] = _subscription(user_id, subscription_id="sub_late")
    assert _deliver(file_db, gateway, "evt_late", "sub_late", user_id) == "processed"
    assert _closed_cases(file_db) == [("closed_account", "sub_late", "cancellation_scheduled")]
    assert gateway.subscriptions["sub_late"].cancel_at_period_end is True
    with file_db() as session:
        assert session.get(AccountBilling, user_id).stripe_subscription_id == "sub_1"      # Never linked.


def test_a_late_subscription_under_a_new_customer_naming_the_account_is_recorded(file_db):
    gateway = Cancelling()
    user_id = _ending_account(file_db, gateway)
    _deleted(file_db, user_id)
    gateway.subscriptions["sub_new"] = _subscription(user_id, subscription_id="sub_new", customer_id="cus_new")
    assert _deliver(file_db, gateway, "evt_new", "sub_new", user_id, customer="cus_new") == "processed"
    assert _closed_cases(file_db) == [("closed_account", "sub_new", "cancellation_scheduled")]


def test_an_open_account_still_reports_the_conflict(file_db):
    gateway = Cancelling()
    user_id = _ending_account(file_db, gateway)
    gateway.subscriptions["sub_late"] = _subscription(user_id, subscription_id="sub_late")
    with pytest.raises(service.ReconciliationConflict):
        _deliver(file_db, gateway, "evt_late", "sub_late", user_id)
    assert _closed_cases(file_db) == []


# --- the Stripe adapter -----------------------------------------------------------------------------------


def test_the_stripe_gateway_lists_the_customers_subscriptions(monkeypatch):
    pytest.importorskip("stripe")
    from kalillac_billing import stripe_gateway
    from test_billing import CONFIG

    seen = []

    def listing(params=None, options=None):
        seen.append(params)
        return {"data": [{"id": "sub_2", "customer": "cus_1", "status": "active", "items": {"data": []}}],
                "has_more": True}

    gateway = stripe_gateway.StripeGateway(CONFIG)
    monkeypatch.setattr(gateway._client.v1.subscriptions, "list", listing)
    page = gateway.list_customer_subscriptions_page(customer_id="cus_1", starting_after="sub_1")
    assert seen == [{"customer": "cus_1", "limit": 100, "starting_after": "sub_1"}]
    assert [s.subscription_id for s in page.subscriptions] == ["sub_2"] and page.has_more and page.last_id == "sub_2"

    monkeypatch.setattr(gateway._client.v1.subscriptions, "list", lambda params=None, options=None: {"data": None})
    with pytest.raises(BillingProviderError):
        gateway.list_customer_subscriptions_page(customer_id="cus_1", starting_after=None)


def test_the_stripe_gateway_lists_invoices_payments_and_open_sessions(monkeypatch):
    pytest.importorskip("stripe")
    from kalillac_billing import stripe_gateway
    from test_billing import CONFIG

    gateway = stripe_gateway.StripeGateway(CONFIG)
    seen = {}

    def answer(kind, data, has_more=False):
        def listing(params=None, options=None):
            seen[kind] = params
            return {"data": data, "has_more": has_more}
        return listing

    monkeypatch.setattr(gateway._client.v1.invoices, "list", answer("invoices", [
        {"id": "in_1", "customer": "cus_1", "status": "open", "amount_remaining": 700}], True))
    page = gateway.list_customer_invoices_page(customer_id="cus_1", starting_after="in_0")
    assert seen["invoices"] == {"customer": "cus_1", "limit": 100, "starting_after": "in_0"}
    assert page.invoices == (InvoiceState("in_1", "cus_1", "open", 700),) and page.has_more and page.last_id == "in_1"

    monkeypatch.setattr(gateway._client.v1.payment_intents, "list", answer("payment_intents", [
        {"id": "pi_1", "customer": {"id": "cus_1"}, "status": "processing"}]))
    page = gateway.list_customer_payment_intents_page(customer_id="cus_1", starting_after=None)
    assert seen["payment_intents"] == {"customer": "cus_1", "limit": 100}
    assert page.payment_intents == (PaymentIntentState("pi_1", "cus_1", "processing"),) and not page.has_more

    monkeypatch.setattr(gateway._client.v1.checkout.sessions, "list", answer("sessions", [
        {"id": "cs_1", "customer": "cus_1", "status": "open"}]))
    page = gateway.list_customer_open_checkout_sessions_page(customer_id="cus_1", starting_after=None)
    assert seen["sessions"] == {"customer": "cus_1", "limit": 100, "status": "open"}
    assert [(s.session_id, s.status, s.customer_id) for s in page.sessions] == [("cs_1", "open", "cus_1")]

    # Malformed answers are provider errors, never a shorter list.
    for broken in ([{"id": "in_2", "customer": "cus_1", "status": "open"}],          # no amount_remaining
                   [{"id": "in_2", "customer": "cus_1", "status": "open", "amount_remaining": True}],
                   [{"id": "in_2", "customer": "cus_1", "amount_remaining": 0}]):     # no status
        monkeypatch.setattr(gateway._client.v1.invoices, "list", answer("invoices", broken))
        with pytest.raises(BillingProviderError):
            gateway.list_customer_invoices_page(customer_id="cus_1", starting_after=None)
    monkeypatch.setattr(gateway._client.v1.payment_intents, "list",
                        lambda params=None, options=None: {"data": [], "has_more": "yes"})
    with pytest.raises(BillingProviderError):
        gateway.list_customer_payment_intents_page(customer_id="cus_1", starting_after=None)

"""A3: a closure looks at every subscription of the account's Stripe customer (docs/COMMERCIAL_LIFECYCLE_DESIGN.md).

The guard judges the linked subscription. Before a closure confirmation is written, the refresh also lists
the customer's other subscriptions; one that Stripe does not report terminal refuses the closure
(billing_resolution_required, no confirmation written, nothing closed), because the closed-account safety net
covers only the linked one. Only a complete listing is evidence: a failed, inconsistent or over-long listing
is treated as Stripe being unreachable, whose rule is unchanged (close only what needs no confirmation and
has nothing pending). Synthetic SQLite and a fake gateway only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import uuid

import pytest

from kalillac_billing import closure, service
from kalillac_billing.gateway import BillingProviderError, SubscriptionPage
from kalillac_db.models import AccountBilling

from test_billing import ALLOWED_PRICES, FakeGateway, _subscription
from test_billing_deadlines import _link, _user, file_db  # noqa: F401  (fixture)


@dataclass
class Listing(FakeGateway):
    """FakeGateway whose customer listing can fail, be served in pages, or name another customer."""

    fail_listing: bool = False
    page_size: int = 100
    listings: list = field(default_factory=list)

    def list_customer_subscriptions_page(self, *, customer_id, starting_after):
        self.listings.append((customer_id, starting_after))
        if self.fail_listing:
            raise BillingProviderError()
        found = [s for s in self.subscriptions.values() if s.customer_id == customer_id and s.status != "canceled"]
        if starting_after is not None:
            ids = [s.subscription_id for s in found]
            found = found[ids.index(starting_after) + 1:]
        page = tuple(found[:self.page_size])
        return SubscriptionPage(subscriptions=page, has_more=len(found) > len(page),
                                last_id=page[-1].subscription_id if page else None)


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


def test_the_linked_subscription_alone_is_confirmed_and_closed(file_db):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    operation = uuid.uuid4()
    code, result, calls = _close(file_db, gateway, user_id, operation)
    assert result == "closed" and calls == [1]
    assert gateway.listings == [("cus_1", None)]
    assert _confirmation(file_db, user_id) == operation


@pytest.mark.parametrize("status", ["active", "trialing", "past_due", "unpaid", "incomplete", "paused"])
def test_another_live_subscription_of_the_customer_refuses_the_closure(file_db, status):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status=status)
    code, result, calls = _close(file_db, gateway, user_id)
    assert (code, result, calls) == ("billing_resolution_required", None, [])
    assert _confirmation(file_db, user_id) is None                  # No confirmation exists to close with.


def test_an_unlinked_subscription_set_to_end_still_refuses(file_db):
    # No safety net reacts if it is resumed later, so only a terminal one is accepted.
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="canceled")
    gateway.subscriptions["sub_1"] = _subscription(user_id, status="canceled")
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", cancel_at_period_end=True)
    assert _close(file_db, gateway, user_id)[:2] == ("billing_resolution_required", None)


@pytest.mark.parametrize("status", ["canceled", "incomplete_expired"])
def test_terminal_subscriptions_of_the_customer_do_not_block(file_db, status):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status=status)
    assert _close(file_db, gateway, user_id)[1] == "closed"


def test_another_customers_subscription_is_not_this_accounts(file_db):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    gateway.subscriptions["sub_9"] = _subscription(None, subscription_id="sub_9", customer_id="cus_9")
    assert _close(file_db, gateway, user_id)[1] == "closed"


def test_every_page_is_read(file_db):
    gateway = Listing(page_size=1)
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    gateway.subscriptions["sub_2"] = _subscription(user_id, subscription_id="sub_2", status="incomplete_expired")
    gateway.subscriptions["sub_3"] = _subscription(user_id, subscription_id="sub_3")
    assert _close(file_db, gateway, user_id)[:2] == ("billing_resolution_required", None)
    assert [after for _, after in gateway.listings] == [None, "sub_1", "sub_2"]


def _many(gateway, user_id, count):
    for n in range(count):
        gateway.subscriptions[f"sub_x{n}"] = _subscription(user_id, subscription_id=f"sub_x{n}",
                                                           status="incomplete_expired")


@pytest.mark.parametrize("linked,closes", [
    (dict(subscription_status="active", cancel_at_period_end=True), False),   # Needs the confirmation.
    (dict(subscription_status="canceled"), True),                             # Needs none: unchanged rule.
])
@pytest.mark.parametrize("failure", ["failed", "incomplete", "other_customer"])
def test_without_a_complete_listing_the_unreachable_rule_applies(file_db, linked, closes, failure):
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
        _many(gateway, user_id, service.CUSTOMER_SUBSCRIPTION_PAGES + 1)
    else:
        original = gateway.list_customer_subscriptions_page

        def mislabelled(**kwargs):
            page = original(**kwargs)
            return SubscriptionPage(subscriptions=page.subscriptions + (
                _subscription(None, subscription_id="sub_9", customer_id="cus_9"),), has_more=False,
                last_id="sub_9")

        gateway.list_customer_subscriptions_page = mislabelled
    code, result, calls = _close(file_db, gateway, user_id)
    assert code == "provider_unavailable"
    assert (result == "closed") is closes and bool(calls) is closes
    assert _confirmation(file_db, user_id) is None


def test_a_gateway_without_the_listing_is_never_taken_as_evidence(file_db):
    class NoListing(FakeGateway):
        list_customer_subscriptions_page = None

    gateway = NoListing()
    user_id = _user(file_db)
    _link(file_db, user_id, subscription_status="active", cancel_at_period_end=True)
    gateway.subscriptions["sub_1"] = _ending(user_id)
    assert _close(file_db, gateway, user_id)[:2] == ("provider_unavailable", None)


def test_an_account_without_a_customer_lists_nothing(file_db):
    gateway = Listing()
    user_id = _user(file_db)
    _link(file_db, user_id, stripe_customer_id=None, stripe_subscription_id=None)
    code, result, calls = _close(file_db, gateway, user_id)
    assert result == "closed" and gateway.listings == []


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

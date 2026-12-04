"""A5: a subscription change bound to the subscription it was issued for (docs/COMMERCIAL_LIFECYCLE_DESIGN.md).

An administration retry carries the subscription linked when the operation was first issued. If the account
now links another subscription (or one appeared where none was), nothing is sent and the outcome is
target_changed; the customer's own unbound request keeps acting on whatever is linked now. Synthetic
SQLite and a fake Stripe only.
"""
from __future__ import annotations

import pytest

from kalillac_billing import service
from test_billing_closure import ALLOWED, account, billing, db, stripe, subscribed  # noqa: F401  (fixtures)


def _cancel(db, stripe, user, **kwargs):
    return service.cancel_subscription(user, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED, **kwargs)


def test_a_bound_cancel_acts_only_on_its_own_subscription(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    assert _cancel(db, stripe, user, expected_subscription_id="sub_other").outcome == "target_changed"
    assert stripe.changes == []                                   # Nothing was sent.
    assert _cancel(db, stripe, user, expected_subscription_id="sub_1").outcome == "scheduled"
    assert [change[0] for change in stripe.changes] == ["sub_1"]


def test_a_cancel_bound_to_no_subscription_never_acts_on_one_that_appeared(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    assert _cancel(db, stripe, user, expected_subscription_id="").outcome == "target_changed"
    assert stripe.changes == []


@pytest.mark.parametrize("expected,outcome", [(None, "no_subscription"), ("", "no_subscription"),
                                              ("sub_1", "target_changed")])
def test_without_a_linked_subscription(db, stripe, expected, outcome):
    user = account(db)
    assert _cancel(db, stripe, user, expected_subscription_id=expected).outcome == outcome
    assert stripe.changes == []


def test_target_changed_is_a_final_outcome_of_both_changes():
    assert "target_changed" in service.CANCELLATION_OUTCOMES and "target_changed" in service.RESUME_OUTCOMES
    from kalillac_admin.actions import RETRYABLE
    assert "target_changed" not in RETRYABLE

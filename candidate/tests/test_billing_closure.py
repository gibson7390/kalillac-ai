"""Commercial billing and account lifecycle without a database server: the closure policy and its pinned
trigger, cancellation and resumption (customer routes and the service the owner API calls), the
closed-account safety net, failed payments, renewals, pauses, invoice shapes, interrupted operations,
and the support, bulk reconciliation and test-mode tools. A fake Stripe; no network.
The real trigger, the S and P paths and the race with webhooks: test_billing_closure_postgres.py."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import uuid

import pytest

os.environ.setdefault("GROQ_API_KEY", "test-not-real")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from kalillac_billing import closure, service
from kalillac_accounts import v1_schema
from kalillac_billing.config import BillingConfig
from kalillac_billing.gateway import (BillingOutcomeUnknown, BillingProviderError, BillingRequestRefused,
                                      CheckoutSessionPage, CheckoutSessionState, InvalidWebhookSignature,
                                      InvoicePage, PaymentIntentPage, SubscriptionPage, SubscriptionState,
                                      WebhookEvent)
from kalillac_billing.router import build_billing_router
from kalillac_db.models import AccountBilling, AccountEntitlement, Base, BillingCase, StripeWebhookEvent, User

from account_test_db import make_session_factory, make_sqlite_engine

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))

PRICE = "price_kalillacpaid"
ALLOWED = frozenset({PRICE})
NOW = datetime.now(timezone.utc).replace(microsecond=0)
PERIOD_END = NOW + timedelta(days=30)
CONFIG = BillingConfig(secret_key="sk_test_secretvalue123", webhook_secret="whsec_secretvalue456", price_id=PRICE,
                       success_url="https://kalillac.ai/billing/success", cancel_url="https://kalillac.ai/billing/cancel",
                       portal_return_url="https://kalillac.ai/account", mode="test", allowed_price_ids=ALLOWED)


def subscription(user_id, status="active", **changes):
    values = dict(subscription_id="sub_1", customer_id="cus_1", status=status, price_id=PRICE,
                  cancel_at_period_end=False, current_period_end=PERIOD_END,
                  kalillac_user_id=str(user_id) if user_id else None)
    values.update(changes)
    return SubscriptionState(**values)


@dataclass
class Stripe:
    """Fake Stripe with cancellation. A failure mode makes the next change raise; `applied_anyway`
    applies it in Stripe first (the request reached Stripe but its answer was lost)."""

    subscriptions: dict = field(default_factory=dict)
    sessions: dict = field(default_factory=dict)
    changes: list = field(default_factory=list)
    retrievals: list = field(default_factory=list)
    fail_change: BaseException | None = None
    applied_anyway: bool = False
    fail_retrieve: bool = False

    def retrieve_subscription(self, subscription_id):
        self.retrievals.append(subscription_id)
        if self.fail_retrieve:
            raise BillingProviderError()
        return self.subscriptions[subscription_id]

    def retrieve_checkout_session(self, session_id):
        return self.sessions[session_id]

    def list_customer_subscriptions_page(self, *, customer_id, starting_after):
        """Stripe's default listing: the customer's subscriptions that are not canceled, one page."""
        if self.fail_retrieve:
            raise BillingProviderError()
        found = tuple(s for s in self.subscriptions.values() if s.customer_id == customer_id and s.status != "canceled")
        return SubscriptionPage(subscriptions=found, has_more=False, last_id=found[-1].subscription_id if found else None)

    # A3: the rest of the customer-wide reading before a closure; this customer owes nothing and has no open
    # Checkout unless a test says otherwise.
    def list_customer_open_checkout_sessions_page(self, *, customer_id, starting_after):
        if self.fail_retrieve:
            raise BillingProviderError()
        found = tuple(s for s in self.sessions.values() if s.customer_id == customer_id and s.status == "open")
        return CheckoutSessionPage(sessions=found, has_more=False, last_id=found[-1].session_id if found else None)

    def list_customer_invoices_page(self, *, customer_id, starting_after):
        if self.fail_retrieve:
            raise BillingProviderError()
        return InvoicePage(invoices=(), has_more=False, last_id=None)

    def list_customer_payment_intents_page(self, *, customer_id, starting_after):
        if self.fail_retrieve:
            raise BillingProviderError()
        return PaymentIntentPage(payment_intents=(), has_more=False, last_id=None)

    def _change(self, subscription_id, key, **values):
        self.changes.append((subscription_id, key, values))
        new = replace(self.subscriptions[subscription_id], **values)
        if self.fail_change is not None:
            failure, self.fail_change = self.fail_change, None
            if self.applied_anyway:
                self.subscriptions[subscription_id] = new
            raise failure
        self.subscriptions[subscription_id] = new
        return new

    def cancel_subscription(self, subscription_id, *, at_period_end, idempotency_key):
        if at_period_end:
            return self._change(subscription_id, idempotency_key, cancel_at_period_end=True)
        return self._change(subscription_id, idempotency_key, status="canceled")

    def resume_subscription(self, subscription_id, *, idempotency_key):
        return self._change(subscription_id, idempotency_key, cancel_at_period_end=False)

    def create_portal_session(self, **kwargs):
        return "https://billing.stripe.com/p/session/fake"

    def parse_webhook(self, payload, signature):
        if signature != "valid":
            raise InvalidWebhookSignature()
        data = json.loads(payload)
        return WebhookEvent(event_id=data["id"], event_type=data["type"], subscription_id=data.get("subscription"),
                            customer_id=data.get("customer"), kalillac_user_id=data.get("user"),
                            livemode=False, object_id=data.get("object"))


@pytest.fixture
def db():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def stripe():
    return Stripe()


def account(db, email="person@example.com"):
    from kalillac_accounts.passwords import hash_password
    with db() as session, session.begin():
        user = User(id=uuid.uuid4(), email=email, password_hash=hash_password("a password here"), is_active=True)
        session.add(user)
        session.flush()
        session.add(AccountEntitlement(user_id=user.id, tier="free", source="registration"))
        return user.id


def mark_deleted(db, user_id):
    with db() as session, session.begin():
        session.execute(update(User).where(User.id == user_id).values(deletion_requested_at=NOW))


def webhook(db, stripe, event_id, event_type, user_id=None, sub="sub_1"):
    payload = json.dumps({"id": event_id, "type": event_type, "subscription": sub, "customer": "cus_1",
                          "user": str(user_id) if user_id else None}).encode()
    return service.process_webhook(payload, "valid", gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED,
                                   livemode=False).result


def billing(db, user_id):
    with db() as session:
        return session.get(AccountBilling, user_id)


def tier(db, user_id):
    with db() as session:
        row = session.get(AccountEntitlement, user_id)
        expires = row.expires_at.replace(tzinfo=timezone.utc) if row.expires_at else None
        return row.tier, expires


def cases(db):
    with db() as session:
        return [(c.kind, c.provider_object_id, c.provider_status, c.reason, c.review_status)
                for c in session.scalars(select(BillingCase).order_by(BillingCase.opened_at))]


def subscribed(db, stripe, user_id, **changes):
    stripe.subscriptions["sub_1"] = subscription(user_id, **changes)
    assert webhook(db, stripe, f"evt_{uuid.uuid4().hex}", "customer.subscription.created", user_id) == "processed"


# --- the closure policy and its pinned trigger ---------------------------------------------------------

def _row(**values):
    base = dict(stripe_subscription_id=None, subscription_status=None, cancel_at_period_end=False,
                checkout_attempt_id=None, checkout_attempt_created_at=None, stripe_checkout_session_id=None,
                checkout_session_expires_at=None)
    base.update(values)
    return AccountBilling(user_id=uuid.uuid4(), **base)


@pytest.mark.parametrize("status,ending,blocked", [
    ("canceled", False, False), ("incomplete_expired", False, False),
    ("active", True, False), ("trialing", True, False),
    ("active", False, True), ("trialing", False, True), ("past_due", False, True), ("past_due", True, True),
    ("unpaid", False, True), ("unpaid", True, True), ("incomplete", False, True), ("paused", True, True),
    (None, False, True), (None, True, True), ("some_future_status", True, True),
])
def test_a_linked_subscription_blocks_closure_unless_terminal_or_ending_at_period_end(status, ending, blocked):
    found = closure.closure_blockers(_row(stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
                                          subscription_status=status, cancel_at_period_end=ending), NOW)
    assert found == (("subscription_unresolved",) if blocked else ())


def test_no_billing_row_or_no_subscription_never_blocks():
    assert closure.closure_blockers(None) == ()
    assert closure.closure_blockers(_row(subscription_status="active"), NOW) == ()   # status without an id


@pytest.mark.parametrize("values,blocked", [
    (dict(stripe_checkout_session_id="cs_1", checkout_session_expires_at=NOW + timedelta(hours=1)), True),
    (dict(stripe_checkout_session_id="cs_1", checkout_session_expires_at=None), True),
    # Recorded as expired, but it may have been paid first with its webhook delayed: still blocks.
    (dict(stripe_checkout_session_id="cs_1", checkout_session_expires_at=NOW - timedelta(days=3)), True),
    (dict(checkout_attempt_id=uuid.uuid4(), checkout_attempt_created_at=NOW - timedelta(hours=47)), True),
    (dict(checkout_attempt_id=uuid.uuid4(), checkout_attempt_created_at=None), True),
    (dict(checkout_attempt_id=uuid.uuid4(), checkout_attempt_created_at=NOW - timedelta(hours=49)), True),
])
def test_a_pending_checkout_blocks_until_it_can_no_longer_create_a_subscription(values, blocked):
    assert closure.closure_blockers(_row(**values), NOW) == (("checkout_pending",) if blocked else ())


def _migration(name="0030_commercial_billing_closure"):
    path = CANDIDATE / "migrations" / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"closure_{name[:4]}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TERMINAL = "0033_commercial_closure_terminal"
GUARD_REVISION = "0039_billing_closure_guard"
GUARD_0030_SHA256 = "724e13751ead7bc0e44f9a020d2517b0c8565c7ea5a33b7f476716170922b998"
GUARD_0033_SHA256 = "041170306e71d9a01cc031b6ac66d0361d2054408e7f83ef19a3fd2a58b6f0e2"


def test_the_head_migration_installs_exactly_the_reviewed_guard():
    migration = _migration(GUARD_REVISION)
    previous = _migration(TERMINAL)
    assert (migration.revision, migration.down_revision) == (GUARD_REVISION, "0034_commercial_checkout_fence")
    assert migration.BODY == closure.GUARD_BODY
    assert migration.BODY_SHA256 == closure.GUARD_SOURCE_SHA256 == closure.body_sha256()
    # 0033 itself is unchanged (it ran wherever 0034 did).
    assert previous.BODY_SHA256 == GUARD_0033_SHA256 != closure.GUARD_SOURCE_SHA256
    upgrade = migration.upgrade_statements()
    # Requires exactly 0033's installed guard, replaces only its body, then verifies the same shape.
    assert upgrade[0] == previous.postcondition()
    assert upgrade[1] == previous._function(closure.GUARD_BODY)
    assert upgrade[1].startswith("CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS"
                                 " trigger LANGUAGE plpgsql VOLATILE SECURITY DEFINER PARALLEL UNSAFE"
                                 " SET search_path = pg_catalog, pg_temp AS $closure_guard$")
    assert closure.GUARD_SOURCE_SHA256 in upgrade[2] and GUARD_0033_SHA256 not in upgrade[2]
    assert upgrade[2].replace(closure.GUARD_SOURCE_SHA256, GUARD_0033_SHA256) \
        .replace("BILLING_CLOSURE_GUARD_POSTCONDITION_INVALID", "COMMERCIAL_CLOSURE_TERMINAL_POSTCONDITION_INVALID") \
        .replace("$billing_closure_guard_postcondition$", "$closure_terminal_postcondition$") \
        == previous.postcondition()
    downgrade = migration.downgrade_statements()
    assert downgrade == [upgrade[2], previous._function(previous.BODY), previous.postcondition()]
    assert not any("GRANT" in statement or "OWNER" in statement for statement in upgrade + downgrade)


def test_the_0033_migration_is_unchanged_and_still_installs_its_own_guard():
    migration = _migration(TERMINAL)
    original = _migration()
    assert (migration.revision, migration.down_revision) == (TERMINAL, "0032_commercial_support_admin")
    assert migration.BODY_SHA256 == GUARD_0033_SHA256
    # 0030 itself is unchanged (it may have run on persistent development databases).
    assert original.BODY_SHA256 == GUARD_0030_SHA256
    assert migration.SIGNATURE == original.SIGNATURE == closure.GUARD_SIGNATURE
    upgrade = migration.upgrade_statements()
    # Requires exactly 0030's reviewed guard, replaces only its body, then verifies the same shape.
    assert upgrade[0] == original.POSTCONDITION
    assert upgrade[1].startswith("CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS"
                                 " trigger LANGUAGE plpgsql VOLATILE SECURITY DEFINER PARALLEL UNSAFE"
                                 " SET search_path = pg_catalog, pg_temp AS $closure_guard$")
    assert upgrade[1].endswith(migration.BODY + "$closure_guard$")
    assert GUARD_0033_SHA256 in upgrade[2] and GUARD_0030_SHA256 not in upgrade[2]
    assert upgrade[2].replace(GUARD_0033_SHA256, GUARD_0030_SHA256)         .replace("COMMERCIAL_CLOSURE_TERMINAL_POSTCONDITION_INVALID", "COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID")         .replace("$closure_terminal_postcondition$", "$closure_guard_postcondition$") == original.POSTCONDITION
    downgrade = migration.downgrade_statements()
    assert downgrade[0] == upgrade[2] and downgrade[2] == original.POSTCONDITION
    assert downgrade[1].endswith(original.BODY + "$closure_guard$")
    assert not any("GRANT" in statement or "OWNER" in statement for statement in upgrade + downgrade)
    assert migration.ACTIONS == migration.ACTIONS_BEFORE + ("checkout_attempt_resolve",)
    from kalillac_db.models.admin_audit_event import ACTIONS
    assert ACTIONS == migration.ACTIONS


def test_the_terminal_rule_differs_from_0030_only_in_needing_no_confirmation():
    before = _migration().BODY
    after = _migration(TERMINAL).BODY
    # Exactly the subscription branch changed: a terminal subscription skips both checks.
    assert before.replace(
        """ IF v_billing.stripe_subscription_id IS NOT NULL THEN
  IF NOT COALESCE(v_billing.subscription_status IN ('canceled', 'incomplete_expired')
          OR (v_billing.subscription_status IN ('active', 'trialing') AND v_billing.cancel_at_period_end), false) THEN""",
        """ IF v_billing.stripe_subscription_id IS NOT NULL
    AND NOT COALESCE(v_billing.subscription_status IN ('canceled', 'incomplete_expired'), false) THEN
  IF NOT COALESCE(v_billing.subscription_status IN ('active', 'trialing') AND v_billing.cancel_at_period_end, false) THEN""",
    ) == after
    # The pending-Checkout refusal still comes first, before any subscription rule.
    assert after.index("stripe_checkout_session_id IS NOT NULL") < after.index("stripe_subscription_id IS NOT NULL")


def _normalized(sql: str) -> str:
    return " ".join(sql.split())


def test_the_0039_guard_keeps_0033s_lock_proof_and_applies_it_to_every_provider_footprint():
    terminal, complete = _normalized(_migration(TERMINAL).BODY), _normalized(closure.GUARD_BODY)
    # The two live-lock proofs (the billing gate held by the confirming backend, and the operation's proof lock)
    # are exactly 0033's, token for token.
    gate = terminal[terminal.index("OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_locks l"):
                    terminal.index(") THEN RAISE EXCEPTION USING ERRCODE = 'KLB02'")]
    assert gate in complete
    # Order: no footprint returns first; then a pending Checkout or a footprint without a customer (KLB01); then a
    # subscription that can still charge (KLB01); then the proof, required for every footprint (KLB02).
    order = [complete.index(part) for part in (
        "v_billing.checkout_customer_id IS NULL THEN RETURN NEW;",
        "OR v_billing.stripe_customer_id IS NULL THEN RAISE EXCEPTION USING ERRCODE = 'KLB01'",
        "v_billing.cancel_at_period_end, false) THEN RAISE EXCEPTION USING ERRCODE = 'KLB01'",
        "IF v_billing.closure_operation_id IS NULL OR v_billing.closure_backend_pid IS NULL OR"
        " v_billing.closure_proof_id IS NULL OR v_billing.closure_operation_id IS DISTINCT FROM NEW.operation_id",
        "THEN RAISE EXCEPTION USING ERRCODE = 'KLB02'")]
    assert order == sorted(order)
    assert complete.count("RETURN NEW;") == 4 and complete.count("ERRCODE = 'KLB02'") == 1


@pytest.mark.parametrize("values", [
    dict(stripe_customer_id="cus_1"),
    dict(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", subscription_status="canceled"),
    dict(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", subscription_status="incomplete_expired"),
    dict(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", subscription_status="active",
         cancel_at_period_end=True),
    dict(stripe_subscription_id="sub_1", subscription_status="canceled"),
    dict(checkout_customer_id="cus_1"),
    dict(stripe_checkout_session_id="cs_1"),
    dict(checkout_attempt_id=uuid.uuid4()),
])
def test_any_provider_footprint_requires_the_stripe_confirmation(values):
    # 0039: a terminal subscription or a bare customer no longer closes unconfirmed (it did under 0033).
    assert closure.confirmation_required(_row(**values)) is True
    assert closure.confirmation_required(_row()) is False
    assert closure.confirmation_required(None) is False


@pytest.mark.parametrize("values,blockers", [
    (dict(stripe_subscription_id="sub_1", subscription_status="canceled"), ("customer_unknown",)),
    (dict(checkout_customer_id="cus_1"), ("customer_unknown",)),
    (dict(stripe_customer_id="cus_1"), ()),
    (dict(stripe_customer_id="cus_1", stripe_subscription_id="sub_1", subscription_status="canceled"), ()),
    (dict(checkout_attempt_id=uuid.uuid4()), ("checkout_pending",)),
    (dict(), ()),
])
def test_a_footprint_without_a_stripe_customer_is_blocked(values, blockers):
    assert closure.closure_blockers(_row(**values)) == blockers


def test_the_0030_migration_is_unchanged_and_still_installs_its_own_guard():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ("0030_commercial_billing_closure",
                                                             "0029_account_preferences")
    assert migration.BODY_SHA256 == GUARD_0030_SHA256
    assert migration.SIGNATURE == closure.GUARD_SIGNATURE and migration.TRIGGER == closure.GUARD_TRIGGER
    assert migration.TRIGGER_DEFINITION == (f"CREATE TRIGGER {closure.GUARD_TRIGGER} "
                                            + v1_schema.BILLING_GUARD_TRIGGER_DEFINITION)
    assert f"ERRCODE = '{closure.BLOCKED_SQLSTATE}'" in closure.GUARD_BODY
    assert len(closure.BLOCKED_SQLSTATE) == 5 and closure.BLOCKED_SQLSTATE.isalnum()
    assert closure.BLOCKED_SQLSTATE.isupper() and closure.BLOCKED_SQLSTATE[0] in "IJKLMNOPQRSTUVWXYZ"
    statements = migration.upgrade_statements()
    assert "SECURITY DEFINER" in statements[2] and "SET search_path = pg_catalog, pg_temp" in statements[2]
    assert statements[3] == f"REVOKE ALL ON FUNCTION {closure.GUARD_SIGNATURE} FROM PUBLIC"
    assert not any("GRANT " in s and "REVOKE" not in s for s in statements)
    assert "('canceled', 'incomplete_expired')" in closure.GUARD_BODY
    assert "('active', 'trialing')" in closure.GUARD_BODY
    assert "closure_operation_id IS DISTINCT FROM NEW.operation_id" in closure.GUARD_BODY
    assert "pg_catalog.pg_locks" in closure.GUARD_BODY and "48 hours" not in closure.GUARD_BODY
    assert closure.TERMINAL_STATUSES == service.REPLACEABLE_SUBSCRIPTION_STATUSES


def test_guard_verification_needs_postgresql(db):
    with db() as session:
        assert closure.guard_verified(session) is False


def test_the_sqlite_migration_widens_case_kinds_and_downgrade_refuses_closed_account_history():
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    engine = make_sqlite_engine()
    config = Config(str(CANDIDATE / "alembic.ini"))
    config.set_main_option("script_location", str(CANDIDATE / "migrations"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0030_commercial_billing_closure")
        created = connection.execute(text("SELECT sql FROM kalillac.sqlite_master WHERE name = 'billing_cases'")).scalar()
        assert "ck_billing_cases_review" in created and "'closed_account'" in created
        with pytest.raises(Exception):
            connection.execute(text("INSERT INTO kalillac.billing_cases (id, kind, provider_object_id,"
                                    " provider_status, review_status, last_event_id) VALUES (:i, 'refund',"
                                    " 'ch_1', 'refunded', 'bogus', 'evt')"), {"i": uuid.uuid4().hex})
        connection.execute(text("INSERT INTO kalillac.billing_cases (id, kind, provider_object_id, provider_status,"
                                " review_status, last_event_id) VALUES (:i, 'closed_account', 'sub_1', 'active',"
                                " 'open', 'evt')"), {"i": uuid.uuid4().hex})
        with pytest.raises(RuntimeError, match="COMMERCIAL_BILLING_CLOSURE_DOWNGRADE_REFUSED"):
            command.downgrade(config, "0029_account_preferences")
        connection.execute(text("DELETE FROM kalillac.billing_cases"))
        command.downgrade(config, "0029_account_preferences")
        with pytest.raises(Exception):
            connection.execute(text("INSERT INTO kalillac.billing_cases (id, kind, provider_object_id,"
                                    " provider_status, review_status, last_event_id) VALUES (:i, 'closed_account',"
                                    " 'sub_1', 'active', 'open', 'evt')"), {"i": uuid.uuid4().hex})
    engine.dispose()


def test_the_sqlite_head_admits_the_resolution_action_and_downgrade_refuses_its_history():
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    engine = make_sqlite_engine()
    config = Config(str(CANDIDATE / "alembic.ini"))
    config.set_main_option("script_location", str(CANDIDATE / "migrations"))
    insert = text("INSERT INTO kalillac.admin_audit_events (id, operation_id, attempt, phase, actor, action,"
                  " target_kind, target_id) VALUES (:i, :o, 1, 'intent', 'owner', 'checkout_attempt_resolve',"
                  " 'account', 'x')")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, TERMINAL)
        connection.execute(insert, {"i": uuid.uuid4().hex, "o": uuid.uuid4().hex})
        with pytest.raises(RuntimeError, match="COMMERCIAL_CLOSURE_TERMINAL_DOWNGRADE_REFUSED"):
            command.downgrade(config, "0032_commercial_support_admin")
        connection.execute(text("DELETE FROM kalillac.admin_audit_events"))
        command.downgrade(config, "0032_commercial_support_admin")
        with pytest.raises(Exception):
            connection.execute(insert, {"i": uuid.uuid4().hex, "o": uuid.uuid4().hex})
        command.upgrade(config, TERMINAL)
    engine.dispose()


# --- invoices, pauses, renewals, dunning, refunds ------------------------------------------------------

def test_invoice_events_name_their_subscription_in_either_api_shape():
    from kalillac_billing.stripe_gateway import webhook_event_from_stripe
    user = str(uuid.uuid4())
    newer = {"id": "evt_1", "type": "invoice.payment_failed", "livemode": False, "data": {"object": {
        "id": "in_1", "customer": "cus_1", "parent": {"type": "subscription_details", "subscription_details": {
            "subscription": "sub_new", "metadata": {"kalillac_user_id": user}}}}}}
    legacy = {"id": "evt_2", "type": "invoice.paid", "livemode": False, "data": {"object": {
        "id": "in_2", "customer": "cus_1", "subscription": {"id": "sub_old"},
        "subscription_details": {"metadata": {"kalillac_user_id": user}}}}}
    plain = {"id": "evt_3", "type": "invoice.payment_succeeded", "livemode": False, "data": {"object": {
        "id": "in_3", "customer": "cus_1", "parent": None}}}
    assert (webhook_event_from_stripe(newer).subscription_id, webhook_event_from_stripe(newer).kalillac_user_id) == (
        "sub_new", user)
    assert (webhook_event_from_stripe(legacy).subscription_id, webhook_event_from_stripe(legacy).kalillac_user_id) == (
        "sub_old", user)
    assert webhook_event_from_stripe(plain).subscription_id is None
    assert webhook_event_from_stripe(plain).object_id is None


def test_a_failed_renewal_keeps_dunning_access_bounded_then_unpaid_is_free(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    stripe.subscriptions["sub_1"] = subscription(user, "past_due")
    assert webhook(db, stripe, "evt_fail", "invoice.payment_failed", user) == "processed"
    assert tier(db, user) == ("paid", PERIOD_END + service.PAID_ENTITLEMENT_GRACE)
    assert billing(db, user).subscription_status == "past_due"
    stripe.subscriptions["sub_1"] = subscription(user, "unpaid")
    assert webhook(db, stripe, "evt_unpaid", "invoice.payment_failed", user) == "processed"
    assert tier(db, user) == ("free", None)


def test_a_paid_renewal_moves_the_period_and_expiry_forward(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    renewed = PERIOD_END + timedelta(days=30)
    stripe.subscriptions["sub_1"] = subscription(user, current_period_end=renewed)
    assert webhook(db, stripe, "evt_paid", "invoice.paid", user) == "processed"
    assert tier(db, user) == ("paid", renewed + service.PAID_ENTITLEMENT_GRACE)
    assert billing(db, user).current_period_end.replace(tzinfo=timezone.utc) == renewed
    assert webhook(db, stripe, "evt_paid", "invoice.paid", user) == "duplicate"
    assert webhook(db, stripe, "evt_succeeded", "invoice.payment_succeeded", user) == "processed"


def test_pause_and_resume_follow_the_current_subscription(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    stripe.subscriptions["sub_1"] = subscription(user, "paused")
    assert webhook(db, stripe, "evt_pause", "customer.subscription.paused", user) == "processed"
    assert tier(db, user) == ("free", None)
    stripe.subscriptions["sub_1"] = subscription(user, "active")
    assert webhook(db, stripe, "evt_resume", "customer.subscription.resumed", user) == "processed"
    assert tier(db, user)[0] == "paid"


def test_out_of_order_delivery_follows_stripe_not_arrival(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    stripe.subscriptions["sub_1"] = subscription(user, "canceled")
    assert webhook(db, stripe, "evt_late_paid", "invoice.paid", user) == "processed"   # Older event, newer state.
    assert tier(db, user) == ("free", None)
    assert webhook(db, stripe, "evt_deleted", "customer.subscription.deleted", user) == "processed"
    assert tier(db, user) == ("free", None)


def test_scheduled_access_expires_at_period_end_without_a_cancellation_event(db, stripe):
    from kalillac_accounts.entitlements import FREE, PAID, effective_entitlement
    user = account(db)
    subscribed(db, stripe, user, cancel_at_period_end=True)
    _tier, expires = tier(db, user)
    assert expires == PERIOD_END
    with db() as session:
        row = session.get(AccountEntitlement, user)
        assert effective_entitlement(row, expires + timedelta(seconds=1)) == FREE
        assert effective_entitlement(row, PERIOD_END - timedelta(seconds=1)) == PAID
        assert effective_entitlement(row, PERIOD_END) == FREE


# --- cancellation and resumption (the service) ---------------------------------------------------------

def cancel(db, stripe, user, **kwargs):
    return service.cancel_subscription(user, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED, **kwargs)


def resume(db, stripe, user, **kwargs):
    return service.resume_subscription(user, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED, **kwargs)


def test_cancel_at_period_end_keeps_paid_access_until_then_and_reconciles_stripes_answer(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    result = cancel(db, stripe, user)
    assert result == service.CancellationOutcome("scheduled", PERIOD_END)
    ((sub, key, values),) = stripe.changes
    assert (sub, values) == ("sub_1", {"cancel_at_period_end": True})
    assert key.startswith(f"kalillac-cancel-period-end-{user}-")
    assert billing(db, user).cancel_at_period_end is True
    assert tier(db, user) == ("paid", PERIOD_END)
    # The eventual cancellation makes it free.
    stripe.subscriptions["sub_1"] = subscription(user, "canceled", cancel_at_period_end=True)
    assert webhook(db, stripe, "evt_end", "customer.subscription.deleted", user) == "processed"
    assert tier(db, user) == ("free", None)
    assert cancel(db, stripe, user).outcome == "already_canceled" and len(stripe.changes) == 1


def test_cancel_now_and_the_operation_id_key(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    operation = uuid.uuid4()
    assert cancel(db, stripe, user, at_period_end=False, operation_id=operation) == service.CancellationOutcome(
        "canceled", None)
    assert stripe.changes[0][1] == f"kalillac-cancel-now-{user}-{operation}"
    assert tier(db, user) == ("free", None)


def test_nothing_to_cancel(db, stripe):
    user = account(db)
    assert cancel(db, stripe, user).outcome == "no_subscription"
    with pytest.raises(LookupError):
        cancel(db, stripe, uuid.uuid4())
    assert stripe.changes == []


def test_a_refused_change_is_provider_unavailable_and_changes_nothing(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    stripe.fail_change = BillingRequestRefused()
    assert cancel(db, stripe, user).outcome == "provider_unavailable"
    assert billing(db, user).cancel_at_period_end is False and not stripe.subscriptions["sub_1"].cancel_at_period_end


def test_a_lost_answer_is_confirmed_by_reading_stripe_back(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    stripe.fail_change, stripe.applied_anyway = BillingOutcomeUnknown(), True
    assert cancel(db, stripe, user) == service.CancellationOutcome("scheduled", PERIOD_END)
    assert billing(db, user).cancel_at_period_end is True


def test_an_unconfirmed_change_is_outcome_unknown_never_success(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    stripe.fail_change = BillingOutcomeUnknown()                 # Not applied, and Stripe says so.
    assert cancel(db, stripe, user).outcome == "outcome_unknown"
    stripe.fail_change, stripe.fail_retrieve = BillingOutcomeUnknown(), True
    sends = len(stripe.changes)
    assert cancel(db, stripe, user).outcome == "provider_unavailable"
    assert len(stripe.changes) == sends


def test_an_interruption_after_stripe_changed_is_uncertain_then_repaired(db, stripe, monkeypatch):
    user = account(db)
    subscribed(db, stripe, user)
    real = service._reconcile_subscription
    calls = {"n": 0}

    def crash_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("process interrupted before the local commit")
        return real(*args, **kwargs)
    monkeypatch.setattr(service, "_reconcile_subscription", crash_once)
    assert cancel(db, stripe, user).outcome == "outcome_unknown"       # Stripe changed; Kalillac did not.
    assert stripe.subscriptions["sub_1"].cancel_at_period_end and not billing(db, user).cancel_at_period_end
    # Reconciliation repairs it from Stripe; a retry is then reported truthfully.
    assert service.reconcile_account(user, gateway=stripe, session_factory=db,
                                     allowed_price_ids=ALLOWED).result == "subscription_reconciled"
    assert billing(db, user).cancel_at_period_end is True
    assert cancel(db, stripe, user) == service.CancellationOutcome("scheduled", PERIOD_END)


def test_resume_undoes_a_scheduled_cancellation_and_is_refused_after_closure(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    assert resume(db, stripe, user).outcome == "not_scheduled"
    cancel(db, stripe, user)
    assert resume(db, stripe, user).outcome == "resumed"
    assert billing(db, user).cancel_at_period_end is False and stripe.changes[-1][2] == {"cancel_at_period_end": False}
    cancel(db, stripe, user)
    mark_deleted(db, user)
    count = len(stripe.changes)
    assert resume(db, stripe, user).outcome == "account_closed" and len(stripe.changes) == count


# --- the closed-account safety net ---------------------------------------------------------------------

def test_a_live_subscription_on_a_closed_account_is_scheduled_to_end_and_opens_a_case(db, stripe, capsys):
    user = account(db)
    mark_deleted(db, user)
    stripe.subscriptions["sub_1"] = subscription(user)
    assert webhook(db, stripe, "evt_late", "checkout.session.completed", user) == "processed"
    ((sub, key, values),) = stripe.changes
    assert (sub, values) == ("sub_1", {"cancel_at_period_end": True})
    assert key.startswith("kalillac-closure-cancel-sub_1-") and str(user) not in key
    assert tier(db, user) == ("free", None)                         # Never paid on a closed account.
    assert billing(db, user).cancel_at_period_end is True
    assert cases(db) == [("closed_account", "sub_1", "active", "cancellation_scheduled", "open")]
    out = capsys.readouterr().out
    assert "closed_account cancellation_scheduled" in out and "sub_1" not in out and str(user) not in out
    # Later deliveries see it already ending: no second request, no new case.
    assert webhook(db, stripe, "evt_update", "customer.subscription.updated", user) == "processed"
    assert len(stripe.changes) == 1 and len(cases(db)) == 1


@pytest.mark.parametrize("failure,reason", [(BillingRequestRefused(), "cancellation_refused"),
                                            (BillingOutcomeUnknown(), "cancellation_unconfirmed")])
def test_a_failed_closed_account_cancellation_is_recorded_for_the_owner(db, stripe, failure, reason):
    user = account(db)
    subscribed(db, stripe, user)
    mark_deleted(db, user)
    stripe.fail_change = failure
    assert webhook(db, stripe, "evt_renewal", "invoice.paid", user) == "processed"
    assert cases(db) == [("closed_account", "sub_1", "active", reason, "open")]
    assert tier(db, user) == ("free", None)
    # Reconciliation retries with a fresh key (Stripe would replay a reused key's failed answer for 24
    # hours) and updates the case.
    result = service.reconcile_account(user, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED)
    assert (result.result, result.closure) == ("subscription_reconciled", "cancellation_scheduled")
    keys = [c[1] for c in stripe.changes]
    assert len(keys) == 2 and len(set(keys)) == 2 and all(k.startswith("kalillac-closure-cancel-sub_1-") for k in keys)
    assert cases(db) == [("closed_account", "sub_1", "active", "cancellation_scheduled", "open")]


def test_a_lost_answer_to_a_closed_account_cancellation_is_read_back_from_stripe(db, stripe):
    user = account(db)
    subscribed(db, stripe, user)
    mark_deleted(db, user)
    stripe.fail_change, stripe.applied_anyway = BillingOutcomeUnknown(), True     # Applied; answer lost.
    assert webhook(db, stripe, "evt_renewal", "invoice.paid", user) == "processed"
    assert stripe.retrievals[-1] == "sub_1" and billing(db, user).cancel_at_period_end is True
    assert cases(db) == [("closed_account", "sub_1", "active", "cancellation_scheduled", "open")]


class RacingStripe(Stripe):
    """Simulate a Stripe resume observed after closure at the provider boundary."""

    def __init__(self):
        super().__init__()
        self.observe_closed = False

    def resume_subscription(self, subscription_id, *, idempotency_key):
        self.observe_closed = True
        return super().resume_subscription(subscription_id, idempotency_key=idempotency_key)


def test_a_resume_racing_a_closure_is_never_reported_resumed_and_the_end_is_scheduled_again(db, monkeypatch):
    user = account(db)
    stripe = RacingStripe()

    def deleted(session, account_id):
        return account_id == user and stripe.observe_closed

    monkeypatch.setattr(service, "deletion_requested", deleted)
    subscribed(db, stripe, user)
    assert cancel(db, stripe, user).outcome == "scheduled"
    assert resume(db, stripe, user).outcome == "account_closed"
    resumed, rescheduled = stripe.changes[-2:]
    assert resumed[2] == {"cancel_at_period_end": False} and rescheduled[2] == {"cancel_at_period_end": True}
    assert rescheduled[1].startswith("kalillac-closure-cancel-sub_1-")
    assert stripe.subscriptions["sub_1"].cancel_at_period_end is True
    assert billing(db, user).cancel_at_period_end is True and tier(db, user) == ("free", None)
    assert cases(db) == [("closed_account", "sub_1", "active", "cancellation_scheduled", "open")]


def _stored_session(db, user, stripe, status, subscription_id=None):
    with db() as session, session.begin():
        row = session.get(AccountBilling, user)
        row.checkout_attempt_id, row.checkout_attempt_created_at = uuid.uuid4(), NOW - timedelta(days=3)
        row.stripe_checkout_session_id, row.checkout_session_expires_at = "cs_1", NOW - timedelta(days=2)
    stripe.sessions["cs_1"] = CheckoutSessionState(session_id="cs_1", status=status, url=None,
                                                   expires_at=NOW - timedelta(days=2),
                                                   subscription_id=subscription_id)


@pytest.mark.parametrize("status,subscription_id,cleared", [
    ("expired", None, True), ("complete", "sub_1", True), ("open", None, False), ("complete", "sub_9", False)])
def test_reconciliation_resolves_a_session_stored_beside_a_linked_subscription(db, stripe, status,
                                                                               subscription_id, cleared):
    # A subscription not paid yet keeps its Checkout attempt; a session stored beside it blocks closure until
    # reconciliation (the pre-closure refresh) settles it from Stripe, so it never blocks for good.
    user = account(db)
    subscribed(db, stripe, user, status="incomplete")
    _stored_session(db, user, stripe, status, subscription_id)
    assert "checkout_pending" in closure.closure_blockers(billing(db, user))
    result = service.reconcile_account(user, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED)
    assert result.result == "subscription_reconciled"
    assert (billing(db, user).stripe_checkout_session_id is None) is cleared
    assert ("checkout_pending" in closure.closure_blockers(billing(db, user))) is not cleared


def test_a_closed_account_whose_subscription_already_ends_needs_nothing(db, stripe):
    user = account(db)
    subscribed(db, stripe, user, cancel_at_period_end=True)
    mark_deleted(db, user)
    assert webhook(db, stripe, "evt_x", "customer.subscription.updated", user) == "processed"
    assert stripe.changes == [] and cases(db) == [] and tier(db, user) == ("free", None)


def test_refunds_and_disputes_never_change_entitlement(db, stripe):
    from kalillac_billing.gateway import ChargeState
    user = account(db)
    subscribed(db, stripe, user)
    before = tier(db, user)
    stripe.retrieve_charge = lambda charge_id: ChargeState(charge_id=charge_id, customer_id="cus_1", amount=1000,
                                                           amount_refunded=1000, currency="usd", refunded=True)
    payload = json.dumps({"id": "evt_refund", "type": "charge.refunded", "customer": "cus_1",
                          "object": "ch_1"}).encode()
    assert service.process_webhook(payload, "valid", gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED,
                                   livemode=False).result == "case_recorded"
    assert tier(db, user) == before and cases(db)[0][:3] == ("refund", "ch_1", "refunded")


# --- the routes ----------------------------------------------------------------------------------------

SETTINGS = None


def client(db, stripe):
    from kalillac_accounts.router import AccountSettings, build_account_router
    global SETTINGS
    SETTINGS = AccountSettings(cookie_secure=True, session_days=14)
    api = FastAPI()
    api.include_router(build_account_router(session_factory=lambda: db, settings=SETTINGS))
    api.include_router(build_billing_router(config=CONFIG, settings=SETTINGS, gateway=stripe,
                                            session_factory=lambda: db, closure_state=api.state))
    return TestClient(api, base_url="https://testserver")


def signed_in(c, db, email="person@example.com"):
    assert c.post("/api/account/register", json={"email": email, "password": "a long password"}).status_code == 201
    token = c.post("/api/account/login", json={"email": email, "password": "a long password"}).cookies[
        SETTINGS.cookie_name]
    c.cookies.clear()
    with db() as session:
        return session.scalar(select(User.id).where(User.email == email)), {"Cookie": f"{SETTINGS.cookie_name}={token}"}


def test_customer_cancel_and_resume_routes(db, stripe):
    with client(db, stripe) as c:
        assert c.post("/api/account/billing/cancel").json() == {"error": "not_authenticated"}
        user, cookie = signed_in(c, db)
        response = c.post("/api/account/billing/cancel", headers=cookie, json={"at_period_end": False,
                                                                                "subscription": "sub_other"})
        assert (response.status_code, response.json()) == (409, {"error": "no_subscription"})
        subscribed(db, stripe, user)
        status = c.get("/api/account/billing", headers=cookie).json()["billing"]
        assert (status["cancellation_scheduled"], status["access_until"], status["closure_blocked"]) == (
            False, None, True)
        response = c.post("/api/account/billing/cancel", headers=cookie, json={"at_period_end": False})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json() == {"cancellation": {"outcome": "scheduled", "access_until": PERIOD_END.isoformat()}}
        assert stripe.changes[0][2] == {"cancel_at_period_end": True}      # The body never chooses "now".
        status = c.get("/api/account/billing", headers=cookie).json()["billing"]
        assert status == {"subscription_status": "active", "cancel_at_period_end": True,
                          "current_period_end": PERIOD_END.isoformat(), "portal_available": True,
                          "cancellation_scheduled": True, "access_until": PERIOD_END.isoformat(),
                          "closure_blocked": False}
        response = c.post("/api/account/billing/resume", headers=cookie)
        assert response.json() == {"cancellation": {"outcome": "resumed", "access_until": None}}
        assert c.post("/api/account/billing/resume", headers=cookie).json()["cancellation"]["outcome"] == "not_scheduled"
        stripe.fail_change = BillingRequestRefused()
        assert c.post("/api/account/billing/cancel", headers=cookie).json() == {"error": "billing_unavailable"}
        stripe.fail_change = BillingOutcomeUnknown()
        response = c.post("/api/account/billing/cancel", headers=cookie)
        assert (response.status_code, response.json()) == (503, {"error": "billing_outcome_unknown"})
        for leaked in ("sub_", "cus_", "price_"):
            assert leaked not in response.text


def test_the_new_billing_routes_are_request_guarded():
    from kalillac_accounts.request_guard import guarded_route
    for path in ("/api/account/billing/cancel", "/api/account/billing/resume"):
        route = guarded_route("POST", path)
        assert route is not None and route.family == "billing"


def test_building_the_billing_router_registers_a_refresh_that_reconciles(db, stripe):
    with client(db, stripe) as billed, client(db, Stripe()) as other:
        refresh = billed.app.state.billing_closure_refresh
        assert refresh is not None
        assert other.app.state.billing_closure_refresh is not refresh
        user = account(db, "other@example.com")
        operation = uuid.uuid4()
        assert refresh(user, operation, lambda: "called") == ("nothing_to_reconcile", "called")
        subscribed(db, stripe, user)
        stripe.subscriptions["sub_1"] = subscription(user, "past_due")
        assert refresh(user, operation, lambda: pytest.fail("closure ran")) == ("billing_resolution_required", None)
        assert billing(db, user).subscription_status == "past_due"
        stripe.fail_retrieve = True
        assert refresh(user, operation, lambda: pytest.fail("closure ran")) == ("provider_unavailable", None)



# --- the customer's deletion route ---------------------------------------------------------------------

def _routes():
    import test_v1_account_routes as routes
    return routes


@pytest.mark.parametrize("answer,status,body", [
    ("billing_resolution_required", 409, {"error": "billing_resolution_required"}),
    ("outcome_unknown", 503, {"error": "closure_outcome_unknown"}),
])
def test_a_refused_or_unconfirmed_closure_keeps_the_session(db, answer, status, body):
    from kalillac_accounts.v1_authority import DeletionRequested
    routes = _routes()
    _, _, token, _ = routes.signed_in(db)
    limiter = routes.RecordingLimiter()
    authority = routes.Authority(request_own_deletion=[DeletionRequested(answer, None, False)])
    with routes.v1_client(db, authority, limiter=limiter) as c:
        response = routes.post(c, "/api/account/deletion-request", token, json={"current_password": routes.PASSWORD})
    assert (response.status_code, response.json()) == (status, body)
    assert "set-cookie" not in response.headers                 # The customer stays signed in.
    assert limiter.calls == ["begin", "release"] and limiter.in_flight() == 0


def test_the_deletion_route_refreshes_billing_after_the_password_proof_and_before_the_authority(db):
    from kalillac_accounts.v1_authority import DeletionRequested
    routes = _routes()
    user_id, _, token, _ = routes.signed_in(db)
    order = []
    authority = routes.Authority(request_own_deletion=[DeletionRequested("requested", None, False)])
    original = authority.request_own_deletion
    authority.request_own_deletion = lambda **a: (order.append("authority"), original(**a))[1]
    def refresh(uid, operation, close):
        assert isinstance(operation, uuid.UUID)
        order.append(("refresh", uid))
        return "subscription_reconciled", close()
    with routes.v1_client(db, authority) as c:
        c.app.state.billing_closure_refresh = refresh
        wrong = routes.post(c, "/api/account/deletion-request", token, json={"current_password": "wrong one"})
        assert wrong.status_code == 403 and order == []           # No Stripe call without the proof.
        response = routes.post(c, "/api/account/deletion-request", token, json={"current_password": routes.PASSWORD})
    assert response.status_code == 200 and order == [("refresh", user_id), "authority"]


def test_the_closure_outcomes_extend_but_do_not_change_the_functions_contract():
    from kalillac_accounts import v1_authority
    assert v1_authority.OWN_DELETION_OUTCOMES == frozenset({"requested", "not_authenticated", "account_unavailable",
                                                            "too_many_operations", "security_unavailable"})
    assert v1_authority.OWN_CLOSURE_OUTCOMES == v1_authority.OWN_DELETION_OUTCOMES | {
        "billing_resolution_required", "billing_unavailable", "outcome_unknown"}
    assert issubclass(v1_authority.V1BillingClosureBlocked, v1_authority.V1AuthorityUnavailable)
    assert issubclass(v1_authority.V1ClosureOutcomeUnknown, v1_authority.V1AuthorityUnavailable)


# --- the Stripe adapter ---------------------------------------------------------------------------------

class _Subscriptions:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def _answer(self, name, subscription_id, params=None, options=None):
        self.calls.append((name, subscription_id, params, options))
        if self.error is not None:
            raise self.error
        return {"id": subscription_id, "customer": "cus_1", "status": "canceled" if name == "cancel" else "active",
                "cancel_at_period_end": bool(params and params.get("cancel_at_period_end")),
                "items": {"data": [{"price": {"id": PRICE}, "current_period_end": int(PERIOD_END.timestamp())}]},
                "metadata": {}}

    def update(self, subscription_id, params=None, options=None):
        return self._answer("update", subscription_id, params, options)

    def cancel(self, subscription_id, params=None, options=None):
        return self._answer("cancel", subscription_id, params, options)


def _gateway(error=None):
    from types import SimpleNamespace
    from kalillac_billing.stripe_gateway import StripeGateway
    gateway = StripeGateway(CONFIG)
    subscriptions = _Subscriptions(error)
    gateway._client = SimpleNamespace(v1=SimpleNamespace(subscriptions=subscriptions))
    return gateway, subscriptions


def test_the_stripe_adapter_schedules_cancels_and_resumes_with_idempotency_keys():
    gateway, calls = _gateway()
    scheduled = gateway.cancel_subscription("sub_1", at_period_end=True, idempotency_key="k1")
    now = gateway.cancel_subscription("sub_1", at_period_end=False, idempotency_key="k2")
    resumed = gateway.resume_subscription("sub_1", idempotency_key="k3")
    assert calls.calls == [
        ("update", "sub_1", {"cancel_at_period_end": True}, {"idempotency_key": "k1"}),
        ("cancel", "sub_1", None, {"idempotency_key": "k2"}),
        ("update", "sub_1", {"cancel_at_period_end": False, "cancel_at": ""}, {"idempotency_key": "k3"})]
    assert scheduled.cancel_at_period_end and scheduled.current_period_end == PERIOD_END
    assert now.status == "canceled" and not resumed.cancel_at_period_end


def test_the_stripe_adapter_tells_refused_from_unknown_without_details():
    import stripe as stripe_sdk
    for error, kind in ((stripe_sdk.InvalidRequestError("secret detail", "id"), BillingRequestRefused),
                        (stripe_sdk.RateLimitError("secret detail"), BillingRequestRefused),
                        (stripe_sdk.AuthenticationError("secret detail"), BillingRequestRefused),
                        (stripe_sdk.APIConnectionError("secret detail"), BillingOutcomeUnknown),
                        (stripe_sdk.APIError("secret detail"), BillingOutcomeUnknown),
                        (stripe_sdk.IdempotencyError("secret detail"), BillingOutcomeUnknown)):
        gateway, _ = _gateway(error)
        with pytest.raises(kind) as raised:
            gateway.cancel_subscription("sub_1", at_period_end=True, idempotency_key="k")
        assert "secret" not in str(raised.value) and "secret" not in repr(raised.value)


# --- the support, bulk reconciliation and test-mode tools ----------------------------------------------

def test_support_billing_snapshot_shows_closure_blockers_and_no_email(db, stripe, capsys):
    import v1_account_support as tool
    user = account(db)
    subscribed(db, stripe, user)
    assert tool.run(["billing", str(user)], reader_factory=db, operator_factory=None, environ={}) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["closure_blocked_by"] == ["subscription_unresolved"]
    assert shown["subscription"]["status"] == "active" and shown["entitlement"]["tier"] == "paid"
    assert "person@example.com" not in json.dumps(shown)
    assert tool.run(["billing", str(uuid.uuid4())], reader_factory=db, operator_factory=None, environ={}) == 2


@pytest.mark.parametrize("outcome,code", [("billing_resolution_required", 0), ("outcome_unknown", 1),
                                          ("requested", 0)])
def test_support_request_deletion_reports_each_outcome_and_refreshes_first(db, tmp_path, capsys, outcome, code):
    import v1_account_support as tool
    from kalillac_accounts.v1_authority import OperatorResult
    user = account(db)
    order = []

    class Operator:
        def operate(self, action, **arguments):
            order.append(action)
            return OperatorResult(outcome, False)
    def refresh(account_id, operation_id, close):
        assert isinstance(operation_id, uuid.UUID)
        order.append(("refresh", account_id))
        return "subscription_reconciled", close()
    argv = ["request-deletion", str(user), "--reason", "customer_request"]
    environ = {tool.RECORD_FILE_ENV: str(tmp_path / "record")}
    assert tool.run(argv, reader_factory=db, operator_factory=Operator, environ=environ,
                    billing_refresh=refresh) == 0 and order == []           # Dry run: no Stripe, no call.
    assert tool.run(argv + ["--apply"], reader_factory=db, operator_factory=Operator, environ=environ,
                    billing_refresh=refresh) == code
    assert order == [("refresh", user), "request_deletion"]
    out = capsys.readouterr().out
    assert f'"outcome": "{outcome}"' in out
    if outcome != "requested":
        assert f"{outcome}: " in out


def test_bulk_reconciliation_lists_attention_then_reconciles_each_account(db, stripe, capsys):
    import billing_reconcile_all as tool
    healthy, unresolved, closed, stale_paid, pending = (account(db, f"{n}@example.com") for n in "abcde")
    subscribed(db, stripe, healthy)
    with db() as session, session.begin():
        session.add(AccountBilling(user_id=unresolved, stripe_customer_id="cus_2", stripe_subscription_id="sub_2",
                                   stripe_price_id=PRICE, subscription_status="incomplete"))
        session.add(AccountBilling(user_id=closed, stripe_customer_id="cus_3", stripe_subscription_id="sub_3",
                                   stripe_price_id=PRICE, subscription_status="active", current_period_end=PERIOD_END))
        session.add(AccountBilling(user_id=pending, checkout_attempt_id=uuid.uuid4(), checkout_attempt_created_at=NOW))
        session.execute(update(AccountEntitlement).where(AccountEntitlement.user_id == stale_paid)
                        .values(tier="paid", source="stripe", expires_at=PERIOD_END))
    mark_deleted(db, closed)
    stripe.subscriptions["sub_2"] = subscription(unresolved, "incomplete_expired", subscription_id="sub_2",
                                                 customer_id="cus_2")
    stripe.subscriptions["sub_3"] = subscription(closed, subscription_id="sub_3", customer_id="cus_3")

    def run(argv):
        return tool.main(argv, open_database=lambda: (db, lambda: None), billing_config=lambda mode: CONFIG,
                         make_gateway=lambda config: stripe)
    assert run([]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-2] == "enumeration: complete scanned=5 total=5 pages=1"       # every account examined
    listed = {line.split()[0]: line.split()[1] for line in out[:-2]}
    assert listed == {str(unresolved): "subscription_unresolved", str(closed): "closed_account_live",
                      str(stale_paid): "paid_without_subscription", str(pending): "checkout_pending"}
    assert stripe.changes == [] and stripe.retrievals.count("sub_2") == 0       # A dry run calls nothing.
    assert run(["--apply"]) == 2                                                 # The mode must be named.
    assert "REFUSED: expect_stripe_mode_required" in capsys.readouterr().out
    code = run(["--apply", "--expect-stripe-mode", "test"])
    out = capsys.readouterr().out
    outcomes = {line.split()[0]: line.split()[1] for line in out.splitlines()
                if line[:8] != "summary:" and not line.startswith(("WARN: ", "enumeration: "))}
    assert "\nenumeration: complete scanned=5 total=5 pages=1\nsummary: " in out
    assert "WARN: STRIPE_BILLING_CASE closed_account cancellation_scheduled" in out
    # B3: the attempt-only account (no session, no fence) cannot be proven resolved: escalated (exit 8), never
    # "unchanged" success.
    assert outcomes == {str(unresolved): "reconciled", str(closed): "reconciled", str(stale_paid): "unchanged",
                        str(pending): "escalated"} and code == 8
    assert cases(db) == [("closed_account", "sub_3", "active", "cancellation_scheduled", "open")]
    for leaked in ("@example.com", "sub_", "cus_", "price_", "sk_test"):
        assert leaked not in out
    stripe.fail_retrieve = True
    assert run(["--apply", "--expect-stripe-mode", "test", "--include-active"]) == 8
    assert " provider_unavailable (" in capsys.readouterr().out


# --- every account of a recovery population, however large; only the qualified restore target -------------------


def _population(db, stripe, needing, healthy):
    """`needing` accounts whose linked subscription Stripe has since ended (subscription_unresolved, reconciled by
    --apply) and `healthy` accounts with nothing to reconcile. Returns the needing accounts' ids."""
    users = [User(id=uuid.uuid4(), email=f"bulk{n}@example.com", password_hash="!bulk", is_active=True)
             for n in range(needing + healthy)]
    with db() as session, session.begin():
        session.add_all(users)
        session.flush()
        session.add_all([AccountBilling(user_id=user.id, stripe_customer_id=f"cus_b{n}",
                                        stripe_subscription_id=f"sub_b{n}", stripe_price_id=PRICE,
                                        subscription_status="incomplete") for n, user in enumerate(users[:needing])])
    for n, user in enumerate(users[:needing]):
        stripe.subscriptions[f"sub_b{n}"] = subscription(user.id, "incomplete_expired", subscription_id=f"sub_b{n}",
                                                         customer_id=f"cus_b{n}")
    return [user.id for user in users[:needing]]


def _bulk(db, stripe, argv, **kwargs):
    import billing_reconcile_all as tool
    return tool.main(argv, open_database=lambda: (db, lambda: None), billing_config=lambda mode: CONFIG,
                     make_gateway=lambda config: stripe, **kwargs)


def test_bulk_reconciliation_examines_and_reconciles_every_account_of_a_population_over_1000(db, stripe, capsys):
    needing = _population(db, stripe, 1205, 300)                   # 1,505 accounts: four pages of at most 500
    assert _bulk(db, stripe, []) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-2] == "enumeration: complete scanned=1505 total=1505 pages=4"
    assert out[-1].startswith("dry run: 1205 accounts need attention;")
    assert sorted(line.split()[0] for line in out[:-2]) == sorted(str(user) for user in needing)
    assert _bulk(db, stripe, ["--apply", "--expect-stripe-mode", "test"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-2:] == ["enumeration: complete scanned=1505 total=1505 pages=4", "summary: reconciled 1205"]
    assert sorted(line.split()[0] for line in out[:-2]) == sorted(str(user) for user in needing)
    assert _bulk(db, stripe, []) == 0                               # nothing left behind
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "enumeration: complete scanned=1505 total=1505 pages=4",
        "dry run: 0 accounts need attention; add --apply --expect-stripe-mode <mode> to reconcile"]


def test_a_limited_enumeration_that_leaves_an_account_out_is_never_complete(db, stripe, capsys):
    import re
    _population(db, stripe, 1205, 300)
    assert _bulk(db, stripe, ["--limit", "1000"]) == 9               # never silent, never success
    out = capsys.readouterr().out.splitlines()
    scanned = re.fullmatch(r"enumeration: incomplete scanned=([0-9]+) total=1505 pages=[0-9]+", out[-2])
    assert scanned and 1000 <= int(scanned.group(1)) < 1505 and len(out[:-2]) == 1000
    assert _bulk(db, stripe, ["--apply", "--expect-stripe-mode", "test", "--limit", "1000"]) == 9
    out = capsys.readouterr().out.splitlines()
    assert out[-2].startswith("enumeration: incomplete ") and out[-1] == "summary: reconciled 1000"
    # A limit that leaves nothing out is complete.
    assert _bulk(db, stripe, ["--limit", "205"]) == 0
    assert capsys.readouterr().out.splitlines()[-2] == "enumeration: complete scanned=1505 total=1505 pages=4"
    for bad in (["--limit", "0"], ["--limit", "-1"]):
        assert _bulk(db, stripe, bad) == 2 and "REFUSED: invalid_arguments" in capsys.readouterr().out


def test_the_enumeration_is_paged_and_exhaustive_at_every_boundary(db, stripe):
    import billing_reconcile_all as tool
    needing = _population(db, stripe, 7, 4)
    for page_size in (1, 2, 3, 7, 10, 11, 12, 1000):
        with db() as session:
            listed, enumeration = tool.survey(session, page_size=page_size)
        assert sorted(user for user, _ in listed) == sorted(needing)
        assert enumeration == tool.Enumeration(11, 11, -(-11 // page_size), True)   # pages that held accounts


QUALIFIED = "7311234567890123456:16384"


def test_bulk_reconciliation_runs_only_on_the_qualified_restore_target(db, stripe, capsys):
    _population(db, stripe, 3, 1)
    for reached in ("7311234567890123456:16999", "7311234567890123457:16384"):      # another database; cluster
        for argv in ([], ["--apply", "--expect-stripe-mode", "test"]):
            assert _bulk(db, stripe, argv + ["--expect-target", QUALIFIED],
                         identify_target=lambda factory, reached=reached: reached) == 2
            assert capsys.readouterr().out == "REFUSED: target_mismatch\n"
    assert stripe.changes == [] and stripe.retrievals == []

    def unidentifiable(factory):
        raise RuntimeError("permission denied for function pg_control_system")
    assert _bulk(db, stripe, ["--expect-target", QUALIFIED], identify_target=unidentifiable) == 2
    assert capsys.readouterr().out == "REFUSED: target_unidentified\n"
    for malformed in ("db.example:5432", "1:2; DROP", ""):
        assert _bulk(db, stripe, ["--expect-target", malformed], identify_target=lambda factory: QUALIFIED) == 2
        assert capsys.readouterr().out == "REFUSED: invalid_arguments\n"
    assert _bulk(db, stripe, ["--expect-target", QUALIFIED], identify_target=lambda factory: QUALIFIED) == 0
    assert capsys.readouterr().out.splitlines()[-2] == f"enumeration: complete scanned=4 total=4 pages=1 target={QUALIFIED}"
    assert _bulk(db, stripe, ["--apply", "--expect-stripe-mode", "test", "--expect-target", QUALIFIED],
                 identify_target=lambda factory: QUALIFIED) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == [
        f"enumeration: complete scanned=4 total=4 pages=1 target={QUALIFIED}", "summary: reconciled 3"]


# B3: a hold, an escalation, an unknown result, or an account that still holds a Checkout or an escalation after
# a resolving result is never reported reconciled or unchanged (a restore handoff stays fenced on any of them).
@pytest.mark.parametrize("result,escalation,attempt,expected", [
    ("checkout_attempt_pending", None, True, "pending"),
    ("checkout_attempt_changed", None, True, "pending"),
    ("checkout_attempt_stored", None, True, "pending"),
    ("checkout_open", None, True, "pending"),
    ("checkout_attempt_escalated", "identity_conflict", True, "escalated"),
    ("checkout_attempt_unresolved", None, True, "escalated"),
    ("billing_resolution_required", None, False, "escalated"),
    ("evidence_insufficient", None, True, "escalated"),
    ("evidence_mismatch", None, True, "escalated"),
    ("a_result_this_tool_does_not_know", None, False, "outcome_unknown"),
    ("nothing_to_reconcile", "identity_conflict", False, "escalated"),
    ("subscription_reconciled", None, True, "pending"),
    ("nothing_to_reconcile", None, False, "unchanged"),
])
def test_bulk_reconciliation_never_reports_a_hold_as_success(db, stripe, monkeypatch, result, escalation, attempt,
                                                             expected):
    import billing_reconcile_all as tool
    user = account(db)
    with db() as session, session.begin():
        session.add(AccountBilling(user_id=user, checkout_escalation=escalation,
                                   checkout_attempt_id=uuid.uuid4() if attempt else None,
                                   checkout_attempt_created_at=NOW if attempt else None))
    monkeypatch.setattr(service, "reconcile_account", lambda *a, **k: service.ReconcileOutcome(result))
    outcome = tool.reconcile_one(user, gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED)
    assert outcome == expected
    assert (tool.OUTCOME_EXIT[outcome] == 0) == (expected == "unchanged")


def test_the_test_mode_runner_refuses_before_touching_anything(monkeypatch, capsys):
    import stripe_test_mode_verify as tool
    base = {"KALILLAC_BILLING_ENABLED": "true", "KALILLAC_STRIPE_MODE": "test",
            "KALILLAC_STRIPE_SECRET_KEY": "sk_test_abc123", "KALILLAC_STRIPE_WEBHOOK_SECRET": "whsec_abc",
            "KALILLAC_STRIPE_PRICE_ID": PRICE, "KALILLAC_STRIPE_ALLOWED_PRICE_IDS": PRICE,
            "KALILLAC_BILLING_SUCCESS_URL": "https://kalillac.ai/s", "KALILLAC_BILLING_CANCEL_URL": "https://kalillac.ai/c",
            "KALILLAC_BILLING_PORTAL_RETURN_URL": "https://kalillac.ai/a"}
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    for name in ("CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL"):
        monkeypatch.delenv(name, raising=False)

    def refused(argv, environ, code):
        for key in (*base, "CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL"):
            monkeypatch.delenv(key, raising=False)
        for key, value in environ.items():
            monkeypatch.setenv(key, value)
        with pytest.raises(tool.Refused) as raised:
            tool.preflight(argv, dict(os.environ))
        assert raised.value.code == code
    refused([], base, "authorization_flag_required")
    refused(["--i-am-authorized"], {**base, "CI": "true"}, "ci_environment")
    refused(["--i-am-authorized"], {**base, "KALILLAC_BILLING_ENABLED": ""}, "billing_disabled")
    refused(["--i-am-authorized"], {**base, "KALILLAC_STRIPE_MODE": "live",
                                    "KALILLAC_STRIPE_SECRET_KEY": "sk_live_abc123"}, "not_test_mode")
    refused(["--i-am-authorized"], {**base, "KALILLAC_STRIPE_SECRET_KEY": "rk_live_abc123"}, "billing_config_invalid")
    refused(["--i-am-authorized"], {**base, "KALILLAC_STRIPE_SECRET_KEY": "pk_test_abc123"}, "billing_config_invalid")
    # A restricted test key is accepted like a test secret key: its mode is pinned by its prefix all the same.
    for key, value in {**base, "KALILLAC_STRIPE_SECRET_KEY": "rk_test_abc123"}.items():
        monkeypatch.setenv(key, value)
    assert tool.preflight(["--i-am-authorized"], dict(os.environ))[1].secret_key == "rk_test_abc123"
    refused(["--i-am-authorized", "--exercise-account", "nope"], base, "invalid_account_id")
    for key, value in base.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert tool.main(["--i-am-authorized"]) == 2 and "REFUSED: ci_environment" in capsys.readouterr().out


@pytest.mark.parametrize("result,status", [("provider_unavailable", 503), ("checkout_attempt_unresolved", 409)])
def test_customer_closure_preserves_session_when_confirmation_is_unavailable(db, result, status):
    routes = _routes()
    _, _, token, _ = routes.signed_in(db)
    authority = routes.Authority()
    authority.request_own_deletion = lambda **kw: pytest.fail("closure ran without fresh confirmation")
    with routes.v1_client(db, authority) as c:
        c.app.state.billing_closure_refresh = lambda user, operation, close: (result, None)
        response = routes.post(c, "/api/account/deletion-request", token,
                               json={"current_password": routes.PASSWORD})
    assert response.status_code == status and "set-cookie" not in response.headers


def test_billing_refresh_does_not_escape_to_an_unconfigured_application(db, stripe):
    from kalillac_accounts.v1_authority import DeletionRequested

    routes = _routes()
    _, _, token, _ = routes.signed_in(db)
    billed = FastAPI()
    billed.include_router(build_billing_router(config=CONFIG, gateway=stripe,
                                               session_factory=lambda: None, closure_state=billed.state))
    authority = routes.Authority(request_own_deletion=[DeletionRequested("requested", None, False)])
    with routes.v1_client(db, authority) as standalone:
        response = routes.post(standalone, "/api/account/deletion-request", token,
                               json={"current_password": routes.PASSWORD})
    assert (response.status_code, response.json()) == (200, {"ok": True})
    assert [name for name, _ in authority.calls] == ["request_own_deletion"]


def test_successful_mutation_snapshot_cannot_overwrite_a_newer_provider_state(db, stripe, monkeypatch):
    user = account(db)
    subscribed(db, stripe, user)
    mutation = stripe.cancel_subscription

    def stale_answer(*args, **kwargs):
        original = mutation(*args, **kwargs)
        stripe.subscriptions["sub_1"] = subscription(user, "active")
        return original

    monkeypatch.setattr(stripe, "cancel_subscription", stale_answer)
    assert cancel(db, stripe, user).outcome == "outcome_unknown"
    assert billing(db, user).cancel_at_period_end is False
    webhook(db, stripe, "evt_late_cancel", "customer.subscription.updated", user)
    assert billing(db, user).cancel_at_period_end is False


def test_resume_reads_stripe_before_using_a_stale_local_flag(db, stripe):
    from dataclasses import replace

    user = account(db)
    subscribed(db, stripe, user)
    stripe.subscriptions["sub_1"] = replace(stripe.subscriptions["sub_1"], cancel_at_period_end=True)
    assert billing(db, user).cancel_at_period_end is False
    assert resume(db, stripe, user).outcome == "resumed"
    assert len(stripe.changes) == 1


def test_operator_does_not_call_authority_on_failed_confirmation(db, tmp_path):
    import v1_account_support as tool

    class Operator:
        def operate(self, *args, **kwargs):
            pytest.fail("operator bypassed billing confirmation")

    user = account(db)
    record = tmp_path / "record"
    assert tool.run(
        ["request-deletion", str(user), "--reason", "customer_request", "--apply"],
        reader_factory=db, operator_factory=Operator, environ={tool.RECORD_FILE_ENV: str(record)},
        billing_refresh=lambda account_id, operation_id, close: ("provider_unavailable", None),
    ) == 1
    assert "billing_unavailable" in record.read_text()


def test_one_expired_session_never_clears_an_old_unfenced_attempt(db, stripe, monkeypatch):
    # I5 (docs/COMMERCIAL_LIFECYCLE_DESIGN.md, A1): an attempt without its fence deadline can still have another
    # session that no one recorded, so neither a stray event nor its own expired session clears it; it stays
    # (holding the closure) for the escalation path.
    from kalillac_billing.gateway import CheckoutSessionState, WebhookEvent

    user = account(db)
    subscribed(db, stripe, user)
    attempt = uuid.uuid4()
    with db() as session, session.begin():
        row = session.get(AccountBilling, user)
        row.checkout_attempt_id = row.checkout_reference = attempt
        row.checkout_attempt_created_at = NOW - timedelta(days=10)

    def deliver(event, reference):
        monkeypatch.setattr(stripe, "parse_webhook", lambda *_: WebhookEvent(
            event, "checkout.session.expired", None, "cus_1", str(user), False,
            "cs_recovered", str(reference),
        ))
        return service.process_webhook(
            bytes(), "signed", gateway=stripe, session_factory=db, allowed_price_ids=ALLOWED, livemode=False,
        )

    webhook(db, stripe, "evt_subscription", "customer.subscription.updated", user)
    assert billing(db, user).checkout_attempt_id == attempt
    deliver("evt_old", uuid.uuid4())
    assert billing(db, user).checkout_attempt_id == attempt
    stripe.sessions["cs_recovered"] = CheckoutSessionState("cs_recovered", "expired", None, None, None, str(attempt))
    assert deliver("evt_match", attempt).result == "processed"
    assert billing(db, user).checkout_attempt_id == attempt
    assert deliver("evt_match", attempt).result == "duplicate"


@pytest.mark.parametrize("linked,reported,kept", [
    (None, "cus_new", True),            # The only evidence of the customer Stripe created: kept, session cleared.
    ("cus_1", "cus_other", False),      # Not this account's customer: nothing discarded, nothing relinked.
])
def test_an_expired_checkout_webhook_never_erases_the_customer_it_created(db, stripe, monkeypatch, linked,
                                                                           reported, kept):
    from kalillac_billing.gateway import CheckoutSessionState, WebhookEvent

    user = account(db)
    attempt = uuid.uuid4()
    with db() as session, session.begin():
        session.add(AccountBilling(user_id=user, stripe_customer_id=linked, checkout_attempt_id=attempt,
                                   checkout_reference=attempt, checkout_attempt_created_at=NOW,
                                   stripe_checkout_session_id="cs_exp"))
    stripe.sessions["cs_exp"] = CheckoutSessionState("cs_exp", "expired", None, None, None, str(attempt),
                                                     customer_id=reported)
    monkeypatch.setattr(stripe, "parse_webhook", lambda *_: WebhookEvent(
        "evt_expired", "checkout.session.expired", None, reported, str(user), False, "cs_exp", str(attempt)))
    try:
        outcome = service.process_webhook(bytes(), "signed", gateway=stripe, session_factory=db,
                                          allowed_price_ids=ALLOWED, livemode=False).result
    except service.ReconciliationRefused:  # Refused like any unrecognized Checkout state: Stripe redelivers.
        outcome = "refused"
    assert outcome == ("processed" if kept else "refused")
    row = billing(db, user)
    if kept:
        assert (row.stripe_customer_id, row.stripe_checkout_session_id) == ("cus_new", None)
    else:
        assert (row.stripe_customer_id, row.stripe_checkout_session_id) == ("cus_1", "cs_exp")
    with db() as session:                # Either way the account still carries billing evidence for a closure.
        assert closure.billing_evidence(session.get(AccountBilling, user))


# B2: the attempt's customer snapshot (checkout_customer_id, the customer the session was created for) is provider
# identity evidence too. An expired report without a customer proves nothing and never erases it; a report naming
# another customer than the snapshot is an unresolved identity: nothing is cleared, and the closure keeps refusing.
@pytest.mark.parametrize("linked,snapshot,reported,outcome,kept_customer,session_kept", [
    pytest.param(None, "cus_snap", None, "processed", "cus_snap", False, id="snapshot-only-missing-customer"),
    pytest.param("cus_1", "cus_1", None, "processed", "cus_1", False, id="linked-and-snapshot-missing-customer"),
    pytest.param(None, "cus_snap", "cus_snap", "processed", "cus_snap", False, id="snapshot-agrees"),
    pytest.param(None, "cus_snap", "cus_other", "refused", None, True, id="snapshot-conflicting-customer"),
    pytest.param("cus_1", "cus_1", "cus_other", "refused", "cus_1", True, id="linked-conflicting-customer"),
    pytest.param("cus_1", "cus_snap", None, "refused", "cus_1", True, id="snapshot-conflicts-with-linked"),
])
def test_an_expired_checkout_never_erases_or_overwrites_the_attempts_customer(db, stripe, monkeypatch, linked,
                                                                              snapshot, reported, outcome,
                                                                              kept_customer, session_kept):
    from kalillac_billing.gateway import CheckoutSessionState, WebhookEvent

    user = account(db)
    attempt = uuid.uuid4()
    with db() as session, session.begin():
        session.add(AccountBilling(user_id=user, stripe_customer_id=linked, checkout_attempt_id=attempt,
                                   checkout_reference=attempt, checkout_attempt_created_at=NOW,
                                   checkout_customer_id=snapshot, stripe_checkout_session_id="cs_exp"))
    stripe.sessions["cs_exp"] = CheckoutSessionState("cs_exp", "expired", None, None, None, str(attempt),
                                                     customer_id=reported)
    monkeypatch.setattr(stripe, "parse_webhook", lambda *_: WebhookEvent(
        "evt_expired", "checkout.session.expired", None, reported, str(user), False, "cs_exp", str(attempt)))
    try:
        result = service.process_webhook(bytes(), "signed", gateway=stripe, session_factory=db,
                                         allowed_price_ids=ALLOWED, livemode=False).result
    except service.ReconciliationRefused:
        result = "refused"
    assert result == outcome
    row = billing(db, user)
    assert row.stripe_customer_id == kept_customer
    if session_kept:      # Nothing cleared: the session, the attempt and its snapshot stay for reconciliation.
        assert (row.stripe_checkout_session_id, row.checkout_attempt_id, row.checkout_customer_id) == (
            "cs_exp", attempt, snapshot)
    else:                 # Cleared only after the customer it names was kept as the account's own.
        assert row.stripe_checkout_session_id is None and row.checkout_attempt_id is None
    with db() as session:
        assert closure.billing_evidence(session.get(AccountBilling, user))


# --- closure without a Stripe adapter (close_without_provider) ------------------------------------------------


@pytest.mark.parametrize("evidence", [
    {"stripe_customer_id": "cus_1"}, {"stripe_subscription_id": "sub_1", "subscription_status": "canceled"},
    {"stripe_checkout_session_id": "cs_1"}, {"checkout_attempt_id": uuid.uuid4(), "checkout_attempt_created_at": NOW},
    {"checkout_customer_id": "cus_1"},
])
def test_without_a_provider_any_billing_evidence_refuses_and_nothing_is_called(db, evidence):
    user_id = account(db)
    with db() as session, session.begin():
        session.add(AccountBilling(user_id=user_id, **evidence))
    called = []
    assert closure.close_without_provider(user_id, lambda: called.append(1) or "closed", session_factory=db) == (
        "billing_unavailable", None)
    assert called == []
    assert closure.closure_refusal("billing_unavailable") == "billing_unavailable"


def test_without_a_provider_an_account_stripe_cannot_know_is_closed(db):
    no_row, empty_row = account(db), account(db, "empty@example.com")
    with db() as session, session.begin():
        session.add(AccountBilling(user_id=empty_row))
    for user_id in (no_row, empty_row):
        assert closure.close_without_provider(user_id, lambda: "closed", session_factory=db) == (
            "no_billing_evidence", "closed")


def test_without_a_provider_failures_before_and_after_the_call_are_distinguished(db):
    user_id = account(db)

    def broken_factory():
        raise RuntimeError("no connection")
    assert closure.close_without_provider(user_id, lambda: "closed", session_factory=broken_factory) == (
        "failed", None)

    def lost():
        raise RuntimeError("commit not confirmed")
    assert closure.close_without_provider(user_id, lost, session_factory=db) == ("outcome_unknown", None)
    assert closure.closure_refusal("outcome_unknown") == "outcome_unknown"


@pytest.mark.parametrize("code", sorted(service.CLOSURE_RESOLUTION_CODES | closure.RESOLUTION_REFRESH_CODES))
def test_every_obligation_code_is_billing_resolution_required(code):
    assert closure.closure_refusal(code) == "billing_resolution_required"


@pytest.mark.parametrize("code", sorted(service.CLOSURE_EVIDENCE_CODES | {
    "provider_unavailable", "busy", "refused", "failed", "deadline_exceeded", "customer_closure_unconfirmed",
    "not_configured", "database_disabled"}))
def test_every_other_refusal_is_billing_unavailable(code):
    assert closure.closure_refusal(code) == "billing_unavailable"

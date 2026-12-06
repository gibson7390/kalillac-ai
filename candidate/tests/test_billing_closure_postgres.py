"""Migration 0030, the billing closure guard, on real disposable PostgreSQL 16.

The world stands on the head. The trigger refuses a deletion request while billing is unresolved, through
the customer's function as S and the operator's as P (each first through SET LOCAL ROLE from the
disposable superuser, then through the application's own V1Authority and V1Operator logins, as the
operator transition would give them); the policy matches closure_blockers exactly; the V1 classifier,
guard_verified and startup accept exactly the reviewed objects and refuse any tampering; a webhook
completing a purchase and the application's closure serialize on the account's billing gate (a direct
deletion call serializes at the billing commit: test_billing_signin_contention_postgres.py); the downgrade
is safe. Every password
and Stripe object is synthetic; no network.
"""
from __future__ import annotations

import base64
from datetime import timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import threading
import time
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import kalillac_accounts.v1_schema as v1_schema
from kalillac_accounts.v1_authority import (V1AuthorityUnavailable, V1Operator, build_v1_authority)
from kalillac_billing import closure, service
from test_billing_closure import ALLOWED, Stripe, subscription
from test_v1_issuance_postgres import account, authorized, issue, key, sessions
from test_v1_revocation_postgres import admin_sql
from test_v1_schema_postgres import classify, migrate, version
from test_v1_session_end_postgres import head_world

DEPLOYMENT = "closure-test"
HEAD = "0039_billing_closure_guard"
CLOSURE = "0030_commercial_billing_closure"
BEFORE = "0029_account_preferences"


def _password():
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


@pytest.fixture
def world(monkeypatch):
    with head_world(monkeypatch) as w:
        w.passwords = {"service": _password(), "operator": _password()}
        w.logins = False
        with w.admin_engine.connect() as c:
            w.instance = c.scalar(text("SELECT database_instance_id FROM kalillac.account_registration_activation"))
        w.built = []
        yield w
        for authority in w.built:
            authority.dispose()
        if w.logins:
            for role in w.passwords:
                admin_sql(w, f"REVOKE CONNECT ON DATABASE {w.migration.url.database} FROM {w.names[role]}",
                          f"ALTER ROLE {w.names[role]} NOLOGIN PASSWORD NULL")
        assert w.admin_engine.pool.checkedout() == 0 and w.runtime_engine.pool.checkedout() == 0


def _logins(w, on):
    for role, password in w.passwords.items():
        if on:
            admin_sql(w, f"ALTER ROLE {w.names[role]} LOGIN PASSWORD '{password}'",
                      f"GRANT CONNECT ON DATABASE {w.migration.url.database} TO {w.names[role]}")
        else:
            admin_sql(w, f"ALTER ROLE {w.names[role]} NOLOGIN")


def catalog(w, factory):
    """classify() with S and P NOLOGIN, as the prepared latch requires; the logins this world gave them (as
    the operator transition would) are restored afterwards."""
    if not w.logins:
        return classify(factory)
    _logins(w, False)
    try:
        return classify(factory)
    finally:
        _logins(w, True)


def build(w, role="service"):
    if not w.logins:
        _logins(w, True)
        w.logins = True
    body = {"format_version": 1, "role": w.names[role], "database_instance_id": str(w.instance),
            "deployment_id": DEPLOYMENT, "password": w.passwords[role]}
    authority = build_v1_authority(w.runtime_engine.url, role=w.names[role], executor=w.names["executor"],
                                   credential=json.dumps(body).encode(), database_instance_id=w.instance,
                                   deployment_id=DEPLOYMENT,
                                   **({"authority_class": V1Operator} if role == "operator" else {}))
    w.built.append(authority)
    return authority


def own(w, operation, k, verified):
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["service"])
        return tuple(c.execute(text("SELECT * FROM kalillac.v1_request_own_deletion(:o,:s,:t,:v)"),
                               {"o": operation, "s": k[0], "t": k[1], "v": verified}).one())


def operate(w, operation, user):
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["operator"])
        return tuple(c.execute(text("SELECT * FROM kalillac.v1_request_deletion(:o,:u)"),
                               {"o": operation, "u": user}).one())


def blocked(call):
    with pytest.raises(DBAPIError) as raised:
        call()
    return raised.value.orig.sqlstate == closure.BLOCKED_SQLSTATE


def signed_in(w):
    user, stored = account(w)
    k = key()
    assert issue(w, *k, user, stored)[0] == "issued"
    return user, stored, k


def requested_at(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT deletion_requested_at FROM kalillac.users WHERE id=:u"), {"u": user})


def set_billing(w, user, **values):
    columns = {"stripe_customer_id": f"cus_{user.hex[:12]}", **values}
    if "stripe_subscription_id" in values and values["stripe_subscription_id"] == "sub":
        columns["stripe_subscription_id"] = f"sub_{user.hex[:12]}"
    names = ", ".join(columns)
    admin_sql(w, "DELETE FROM kalillac.account_billing WHERE user_id=:user_id",
              f"INSERT INTO kalillac.account_billing (user_id, {names}) VALUES (:user_id, "
              + ", ".join(":" + n for n in columns) + ")", user_id=user, **columns)


def installed_guard_digest(w):
    with w.admin_engine.connect() as c:
        source = c.scalar(text("SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure(:f)"),
                          {"f": closure.GUARD_SIGNATURE})
    return None if source is None else hashlib.sha256(source.encode()).hexdigest()


def closure_0030():
    path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0030_commercial_billing_closure.py"
    spec = importlib.util.spec_from_file_location("migration_0030_closure_for_tests", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Unreachable:
    """A gateway whose every provider call fails, as when Stripe cannot be reached."""

    def __getattr__(self, name):
        from kalillac_billing.gateway import BillingProviderError

        def fail(*args, **kwargs):
            raise BillingProviderError()
        return fail


def guard_ok(factory):
    with factory() as session, session.begin():
        return closure.guard_verified(session)


# --- the catalog ---------------------------------------------------------------------------------------

def test_the_head_carries_exactly_the_reviewed_guard_and_classifies(world):
    w = world
    assert version(w) == HEAD and classify(w.owner_factory) == v1_schema.PREPARED
    assert guard_ok(w.owner_factory) and guard_ok(w.runtime_factory)
    with w.admin_engine.connect() as c:
        row = c.execute(text("SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, p.proacl::text"
                             " FROM pg_proc p WHERE p.oid = to_regprocedure(:f)"), {"f": closure.GUARD_SIGNATURE}).one()
        assert row[0] == w.names["owner"] and row[1] is True and row[2] == closure.GUARD_CONFIG
        assert row[3] == "{" + w.names["owner"] + "=X/" + w.names["owner"] + "}"
        for role in ("service", "operator", "executor"):
            assert not c.scalar(text("SELECT has_function_privilege(:r, to_regprocedure(:f), 'EXECUTE')"),
                                {"r": w.names[role], "f": closure.GUARD_SIGNATURE})
        assert c.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='ck_billing_cases_ck_billing_cases_kind'")) \
            == "CHECK (((kind)::text = ANY ((ARRAY['refund'::character varying, 'dispute'::character varying," \
               " 'closed_account'::character varying])::text[])))"
    # S and P still see exactly their reviewed functions (the guard is executable by nobody).
    build(w, "service").verify()
    build(w, "operator").verify()


TAMPERING = {
    "body": "CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS trigger LANGUAGE plpgsql"
            " SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$BEGIN RETURN NEW; END$$",
    "invoker": "ALTER FUNCTION kalillac.commercial_billing_closure_guard() SECURITY INVOKER",
    "search_path": "ALTER FUNCTION kalillac.commercial_billing_closure_guard() SET search_path = public",
    "execute": "GRANT EXECUTE ON FUNCTION kalillac.commercial_billing_closure_guard() TO PUBLIC",
    "disabled": "ALTER TABLE kalillac.account_security_events DISABLE TRIGGER trg_account_closure_billing_guard",
    "second_trigger": "CREATE TRIGGER trg_account_closure_billing_extra BEFORE UPDATE ON kalillac.account_billing"
                      " FOR EACH ROW EXECUTE FUNCTION kalillac.commercial_billing_closure_guard()",
    "dropped_trigger": "DROP TRIGGER trg_account_closure_billing_guard ON kalillac.account_security_events",
}


@pytest.mark.parametrize("tamper", list(TAMPERING))
def test_any_tampering_with_the_guard_is_refused_everywhere(world, tamper):
    w = world
    authority = build(w, "service")
    admin_sql(w, TAMPERING[tamper])
    assert not guard_ok(w.owner_factory)
    for factory in (w.owner_factory, w.runtime_factory):
        with pytest.raises(v1_schema.V1SchemaRefused, match="inconsistent_schema"):
            catalog(w, factory)
    # The customer's closure refuses to run unguarded (nothing is called, nothing changes).
    user, stored, k = signed_in(w)
    with pytest.raises(V1AuthorityUnavailable):
        authority.request_own_deletion(operation_id=uuid.uuid4(), session_id=k[0], token_hash=k[1],
                                       verified_password_hash=stored)
    assert requested_at(w, user) is None and authorized(w, user, k) is True


def test_startup_with_billing_needs_the_guard(world):
    w = world
    admin_sql(w, "DROP TRIGGER trg_account_closure_billing_guard ON kalillac.account_security_events",
              "DROP FUNCTION kalillac.commercial_billing_closure_guard()")
    assert classify(w.owner_factory) == v1_schema.PREPARED          # The 0029 shape, accepted as such.
    with pytest.raises(v1_schema.V1SchemaRefused, match="billing_closure_unqualified"):
        v1_schema.require_qualified_authority(lambda: w.owner_factory, {"KALILLAC_BILLING_ENABLED": "true"})
    with pytest.raises(v1_schema.V1SchemaRefused, match="prepared_inactive"):
        v1_schema.require_qualified_authority(lambda: w.owner_factory, {})


def test_downgrade_removes_the_guard_and_is_refused_by_closed_account_history(world):
    w = world
    migrate(w, BEFORE, down=True)
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT to_regprocedure(:f)"), {"f": closure.GUARD_SIGNATURE}) is None
        assert not c.scalar(text("SELECT count(*) FROM pg_trigger WHERE tgname = :t"), {"t": closure.GUARD_TRIGGER})
    assert classify(w.owner_factory) == v1_schema.PREPARED
    migrate(w, CLOSURE)
    # 0030 installs its own (stricter) body; this code accepts only the head's (0033), so the guard is not
    # qualified until the head is reached, and an 0030-0032 database is refused rather than trusted.
    assert installed_guard_digest(w) == closure_0030().BODY_SHA256 != closure.GUARD_SOURCE_SHA256
    assert not guard_ok(w.owner_factory)
    admin_sql(w, "INSERT INTO kalillac.billing_cases (id, kind, provider_object_id, provider_status, review_status,"
                 " last_event_id) VALUES (gen_random_uuid(), 'closed_account', 'sub_x', 'active', 'open', 'evt')")
    with pytest.raises(DBAPIError, match="COMMERCIAL_BILLING_CLOSURE_DOWNGRADE_REFUSED"):
        migrate(w, BEFORE, down=True)
    assert version(w) == CLOSURE and installed_guard_digest(w) == closure_0030().BODY_SHA256
    migrate(w, HEAD)
    assert guard_ok(w.owner_factory) and classify(w.owner_factory) == v1_schema.PREPARED


# --- the policy, through both functions ----------------------------------------------------------------

def test_a_live_subscription_refuses_both_paths_and_changes_nothing(world):
    w = world
    user, stored, k = signed_in(w)
    set_billing(w, user, stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=False)
    before = sessions(w, user)
    assert blocked(lambda: own(w, uuid.uuid4(), k, stored))
    assert blocked(lambda: operate(w, uuid.uuid4(), user))
    assert requested_at(w, user) is None and sessions(w, user) == before and authorized(w, user, k) is True
    with w.admin_engine.connect() as c:
        assert not c.scalar(text("SELECT count(*) FROM kalillac.account_security_events WHERE user_id=:u"), {"u": user})
        # The refusal stored no admission charge either: the whole function rolled back.
        assert not c.scalar(text("SELECT count(*) FROM kalillac.account_security_admission WHERE user_id=:u"), {"u": user})
    # Scheduled to end at period end: closure proceeds and ends every session.
    admin_sql(w, "UPDATE kalillac.account_billing SET cancel_at_period_end = true WHERE user_id=:u", u=user)
    operation = uuid.uuid4()
    with pytest.raises(DBAPIError) as unconfirmed:
        own(w, operation, k, stored)
    assert unconfirmed.value.orig.sqlstate == closure.CONFIRMATION_SQLSTATE
    stripe = Stripe()
    sub = f"sub_{user.hex[:12]}"
    stripe.subscriptions[sub] = subscription(
        user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}", cancel_at_period_end=True,
    )
    assert closure.refresh_before_closure(
        user, operation, lambda: own(w, operation, k, stored), gateway=stripe,
        session_factory=w.runtime_factory, allowed_price_ids=ALLOWED,
    ) == ("subscription_reconciled", ("requested", None, False))
    assert requested_at(w, user) is not None and authorized(w, user, k) == 401
    # A replay is reported even if billing changed since (nothing new is inserted).
    admin_sql(w, "UPDATE kalillac.account_billing SET cancel_at_period_end = false WHERE user_id=:u", u=user)
    assert own(w, operation, k, stored) == ("requested", None, True)


CASES = [
    dict(), dict(stripe_subscription_id="sub", subscription_status="canceled"),
    dict(stripe_subscription_id="sub", subscription_status="incomplete_expired"),
    dict(stripe_subscription_id="sub", subscription_status="trialing", cancel_at_period_end=True),
    dict(stripe_subscription_id="sub", subscription_status="trialing"),
    dict(stripe_subscription_id="sub", subscription_status="past_due", cancel_at_period_end=True),
    dict(stripe_subscription_id="sub", subscription_status="unpaid"),
    dict(stripe_subscription_id="sub", subscription_status="incomplete"),
    dict(stripe_subscription_id="sub", subscription_status="paused", cancel_at_period_end=True),
    dict(stripe_subscription_id="sub", subscription_status=None, cancel_at_period_end=True),
    dict(stripe_subscription_id="sub", subscription_status="brand_new_status"),
    dict(subscription_status="active"),
    dict(stripe_checkout_session_id="cs", checkout_session_expires_at="+1 hour"),
    dict(stripe_checkout_session_id="cs", checkout_session_expires_at=None),
    dict(stripe_checkout_session_id="cs", checkout_session_expires_at="-1 minute"),
    dict(checkout_attempt_id="attempt", checkout_attempt_created_at="-47 hours"),
    dict(checkout_attempt_id="attempt", checkout_attempt_created_at=None),
    dict(checkout_attempt_id="attempt", checkout_attempt_created_at="-49 hours"),
    dict(stripe_subscription_id="sub", subscription_status="canceled", checkout_attempt_id="attempt",
         checkout_attempt_created_at="-1 hour"),
]


@pytest.mark.parametrize("values", CASES, ids=[str(i) for i in range(len(CASES))])
def test_the_database_and_the_python_mirror_apply_one_policy(world, values):
    w = world
    user, stored, k = signed_in(w)
    with w.admin_engine.connect() as c:
        now = c.scalar(text("SELECT clock_timestamp()"))
    resolved = dict(values)
    for name in ("checkout_session_expires_at", "checkout_attempt_created_at"):
        if isinstance(resolved.get(name), str):
            amount, unit = resolved[name].split()
            resolved[name] = now + timedelta(**{unit if unit.endswith("s") else unit + "s": int(amount)})
    if resolved.get("stripe_checkout_session_id") == "cs":
        resolved["stripe_checkout_session_id"] = f"cs_{user.hex[:12]}"
    if resolved.get("checkout_attempt_id") == "attempt":
        resolved["checkout_attempt_id"] = uuid.uuid4()
    set_billing(w, user, **resolved)
    with w.runtime_factory() as session:
        from kalillac_db.models import AccountBilling
        row = session.get(AccountBilling, user)
        expected = bool(closure.closure_blockers(row, now))
        confirming = closure.confirmation_required(row)
    if expected:
        assert blocked(lambda: operate(w, uuid.uuid4(), user))
        assert requested_at(w, user) is None
    elif confirming:
        operation = uuid.uuid4()
        with pytest.raises(DBAPIError) as refused:
            operate(w, operation, user)
        assert refused.value.orig.sqlstate == closure.CONFIRMATION_SQLSTATE
        assert requested_at(w, user) is None and authorized(w, user, k)
        stripe = Stripe()
        linked = resolved.get("stripe_subscription_id")
        if linked:
            sub = f"sub_{user.hex[:12]}"
            stripe.subscriptions[sub] = subscription(
                user, status=resolved["subscription_status"], subscription_id=sub,
                customer_id=f"cus_{user.hex[:12]}", cancel_at_period_end=resolved.get("cancel_at_period_end", False),
            )
        code, result = closure.refresh_before_closure(
            user, operation, lambda: operate(w, operation, user), gateway=stripe,
            session_factory=w.runtime_factory, allowed_price_ids=ALLOWED,
        )
        # 0039: any footprint (a bare customer and an ended subscription included) closes only on this
        # operation's confirmation, written by the complete customer-wide reconciliation.
        assert code == ("subscription_reconciled" if linked else "nothing_to_reconcile")
        assert result == ("requested", False)
    else:
        # No provider footprint at all: closes with no Stripe confirmation.
        assert not closure.billing_evidence(row)
        assert operate(w, uuid.uuid4(), user) == ("requested", False)


def test_a_stored_session_past_its_recorded_expiry_still_blocks(world):
    # It may have been paid before it expired with the completion webhook delayed: only reconciliation
    # (Stripe reporting it expired, or linking its subscription) clears it.
    w = world
    user, stored, k = signed_in(w)
    with w.admin_engine.connect() as c:
        now = c.scalar(text("SELECT clock_timestamp()"))
    set_billing(w, user, stripe_checkout_session_id=f"cs_{user.hex[:12]}",
                checkout_session_expires_at=now - timedelta(days=3))
    assert blocked(lambda: operate(w, uuid.uuid4(), user))
    assert requested_at(w, user) is None


def test_another_accounts_billing_never_blocks(world):
    w = world
    user, stored, k = signed_in(w)
    other, _other_stored, _ = signed_in(w)
    set_billing(w, other, stripe_subscription_id="sub", subscription_status="active")
    assert own(w, uuid.uuid4(), k, stored) == ("requested", None, False)


# --- the application's connections ----------------------------------------------------------------------

def test_the_customers_authority_reports_billing_resolution_and_keeps_the_session(world):
    w = world
    authority = build(w, "service")
    user, stored, k = signed_in(w)
    set_billing(w, user, stripe_subscription_id="sub", subscription_status="past_due")
    result = authority.request_own_deletion(operation_id=uuid.uuid4(), session_id=k[0], token_hash=k[1],
                                            verified_password_hash=stored)
    assert (result.outcome, result.retry_after_seconds, result.replayed) == ("billing_resolution_required", None, False)
    assert requested_at(w, user) is None and authorized(w, user, k) is True
    # Scheduled to end: still needs this closure's own Stripe confirmation.
    admin_sql(w, "UPDATE kalillac.account_billing SET subscription_status='active', cancel_at_period_end=true"
                 " WHERE user_id=:u", u=user)
    ending = uuid.uuid4()
    assert authority.request_own_deletion(operation_id=ending, session_id=k[0], token_hash=k[1],
                                          verified_password_hash=stored).outcome == "billing_unavailable"
    assert authorized(w, user, k) is True
    # Ended in Stripe, Stripe unreachable: still refused (A3, eb1cb09). The account keeps its Stripe customer, who
    # may still owe an invoice or a payment; only a complete customer-wide reading may close it. Nothing is closed
    # or recorded, and the session is kept. (Before A3 this closed unconfirmed: the rule A3 removed as unsafe.)
    admin_sql(w, "UPDATE kalillac.account_billing SET subscription_status='canceled', cancel_at_period_end=false"
                 " WHERE user_id=:u", u=user)
    operation = uuid.uuid4()

    def request():
        return authority.request_own_deletion(operation_id=operation, session_id=k[0], token_hash=k[1],
                                              verified_password_hash=stored)

    code, result = closure.refresh_before_closure(
        user, operation, request, gateway=Unreachable(), session_factory=w.runtime_factory,
        allowed_price_ids=ALLOWED,
    )
    assert (code, result) == ("provider_unavailable", None)
    assert closure.closure_refusal(code) == "billing_unavailable"
    assert requested_at(w, user) is None and authorized(w, user, k) is True


def test_the_operators_authority_and_tool_report_billing_resolution(world, tmp_path, capsys):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import v1_account_support as tool
    w = world
    operator = build(w, "operator")
    user, stored, k = signed_in(w)
    set_billing(w, user, stripe_checkout_session_id=f"cs_{user.hex[:12]}")      # Expiry unknown: pending.
    result = operator.operate("request_deletion", operation_id=uuid.uuid4(), account_id=user)
    assert (result.outcome, result.replayed) == ("billing_resolution_required", False)
    environ = {tool.RECORD_FILE_ENV: str(tmp_path / "record")}
    code = tool.run(["request-deletion", str(user), "--reason", "customer_request", "--apply"],
                    reader_factory=w.runtime_factory, operator_factory=lambda: build(w, "operator"), environ=environ,
                    billing_refresh=lambda uid, operation, close: ("billing_resolution_required", None))
    out = capsys.readouterr().out
    assert code == 0 and '"outcome": "billing_resolution_required"' in out and "billing_refresh" in out
    assert requested_at(w, user) is None and authorized(w, user, k) is True


def test_an_unconfirmed_commit_is_reported_as_unknown_not_unavailable(world, monkeypatch):
    from kalillac_accounts import v1_authority as module
    w = world
    authority = build(w, "service")
    user, stored, k = signed_in(w)
    from sqlalchemy.orm.session import SessionTransaction
    original = SessionTransaction.commit

    def lost(self, *args, **kwargs):
        original(self, *args, **kwargs)    # Applied in the database, but the answer is lost.
        raise DBAPIError("COMMIT", {}, Exception("connection lost"))
    monkeypatch.setattr(SessionTransaction, "commit", lost)
    operation = uuid.uuid4()
    try:
        result = authority.request_own_deletion(operation_id=operation, session_id=k[0], token_hash=k[1],
                                                verified_password_hash=stored)
    finally:
        monkeypatch.setattr(SessionTransaction, "commit", original)
    assert result.outcome == "outcome_unknown" and module.OWN_CLOSURE_OUTCOMES >= {result.outcome}
    # It had taken effect; a retry of the same operation says so.
    assert requested_at(w, user) is not None


# --- the race with a webhook -----------------------------------------------------------------------------

class HeldStripe(Stripe):
    """Holds the webhook inside its transaction (under the billing gate) until released."""

    def __init__(self):
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def retrieve_subscription(self, subscription_id):
        self.entered.set()
        assert self.release.wait(20)
        return super().retrieve_subscription(subscription_id)


def deliver(w, stripe, event_id, user, sub):
    payload = json.dumps({"id": event_id, "type": "checkout.session.completed", "subscription": sub,
                          "customer": f"cus_{user.hex[:12]}", "user": str(user)}).encode()
    return service.process_webhook(payload, "valid", gateway=stripe, session_factory=w.runtime_factory,
                                   allowed_price_ids=ALLOWED, livemode=False).result


def waiting_on_lock(w):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                             " AND datname = current_database()"))


def test_a_purchase_completing_first_makes_a_racing_closure_wait_and_then_refuses_it(world):
    w = world
    user, stored, k = signed_in(w)
    sub = f"sub_{user.hex[:12]}"
    stripe = HeldStripe()
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    results = {}
    webhook = threading.Thread(target=lambda: results.update(webhook=deliver(w, stripe, "evt_race_1", user, sub)))
    webhook.start()
    assert stripe.entered.wait(20)                     # The webhook holds the account's billing gate.

    def close():
        # The application's closure (customer route, owner API, support tool): the billing gate first.
        operation = uuid.uuid4()
        try:
            results["closure"] = closure.refresh_before_closure(
                user, operation, lambda: own(w, operation, k, stored), gateway=stripe,
                session_factory=w.runtime_factory, allowed_price_ids=ALLOWED)
        except DBAPIError as error:
            results["closure"] = error.orig.sqlstate
    closing = threading.Thread(target=close)
    closing.start()
    deadline = time.monotonic() + 10
    while not waiting_on_lock(w) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert waiting_on_lock(w) >= 1 and "closure" not in results       # Serialized on the billing gate.
    stripe.release.set()
    webhook.join(30)
    closing.join(30)
    # The purchase committed first; the closure then refreshed it and was refused, nothing closed.
    assert results == {"webhook": "processed", "closure": ("billing_resolution_required", None)}
    assert requested_at(w, user) is None and authorized(w, user, k) is True


def test_a_closure_completing_first_makes_a_late_purchase_end_and_opens_a_case(world, capsys):
    w = world
    user, stored, k = signed_in(w)
    assert own(w, uuid.uuid4(), k, stored)[0] == "requested"
    sub = f"sub_{user.hex[:12]}"
    stripe = Stripe()
    stripe.subscriptions[sub] = subscription(user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}")
    assert deliver(w, stripe, "evt_late_purchase", user, sub) == "processed"
    ((changed, key, _),) = stripe.changes
    assert changed == sub and key.startswith(f"kalillac-closure-cancel-{sub}-")
    with w.admin_engine.connect() as c:
        assert c.execute(text("SELECT tier, expires_at FROM kalillac.account_entitlements WHERE user_id=:u"),
                         {"u": user}).one() == ("free", None)
        assert c.execute(text("SELECT kind, provider_status, reason, review_status FROM kalillac.billing_cases"
                              " WHERE user_id=:u"), {"u": user}).all() == [
            ("closed_account", "active", "cancellation_scheduled", "open")]
        assert c.scalar(text("SELECT cancel_at_period_end FROM kalillac.account_billing WHERE user_id=:u"), {"u": user})
    assert "cancellation_scheduled" in capsys.readouterr().out


def test_both_direct_authorities_refuse_an_abandoned_confirmation(world):
    user, stored, k = signed_in(world)
    operation = uuid.uuid4()
    sub = f"sub_{user.hex[:12]}"
    set_billing(world, user, stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=True)
    stripe = Stripe()
    stripe.subscriptions[sub] = subscription(
        user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}", cancel_at_period_end=True,
    )
    # The refresh succeeds and persists its proof, then the request ends without
    # sending either authority call. That proof cannot be used on a later connection.
    assert closure.refresh_before_closure(
        user, operation, lambda: "abandoned", gateway=stripe,
        session_factory=world.runtime_factory, allowed_price_ids=ALLOWED,
    ) == ("subscription_reconciled", "abandoned")
    for close in (lambda: own(world, operation, k, stored), lambda: operate(world, operation, user)):
        with pytest.raises(DBAPIError) as refused:
            close()
        assert refused.value.orig.sqlstate == closure.CONFIRMATION_SQLSTATE
    from kalillac_db.repositories.billing import lock_billing_operations
    with world.runtime_factory() as first, first.begin(), world.runtime_factory() as second, second.begin():
        with world.admin_engine.connect() as connection:
            proof_pid = connection.scalar(text("SELECT closure_backend_pid FROM kalillac.account_billing"
                                               " WHERE user_id=:user"), {"user": user})
        candidate = next(s for s in (first, second) if s.scalar(text("SELECT pg_backend_pid()")) == proof_pid)
        assert lock_billing_operations(candidate, user) == proof_pid
        with pytest.raises(DBAPIError) as stale:
            operate(world, operation, user)
        assert stale.value.orig.sqlstate == closure.CONFIRMATION_SQLSTATE
    stripe.fail_retrieve = True
    assert closure.refresh_before_closure(
        user, operation, lambda: pytest.fail("failed Stripe read reached authority"), gateway=stripe,
        session_factory=world.runtime_factory, allowed_price_ids=ALLOWED,
    ) == ("provider_unavailable", None)
    assert requested_at(world, user) is None and authorized(world, user, k)


def test_resume_waits_for_confirmed_closure_and_never_revives_it(world):
    user, stored, k = signed_in(world)
    sub = f"sub_{user.hex[:12]}"
    set_billing(world, user, stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=True)
    stripe = Stripe()
    stripe.subscriptions[sub] = subscription(
        user, subscription_id=sub, customer_id=f"cus_{user.hex[:12]}", cancel_at_period_end=True,
    )
    operation, entered, release = uuid.uuid4(), threading.Event(), threading.Event()

    def close():
        entered.set()
        assert release.wait(10)
        return own(world, operation, k, stored)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        closing = pool.submit(closure.refresh_before_closure, user, operation, close, gateway=stripe,
                              session_factory=world.runtime_factory, allowed_price_ids=ALLOWED)
        assert entered.wait(10)
        resuming = pool.submit(service.resume_subscription, user, gateway=stripe,
                               session_factory=world.runtime_factory, allowed_price_ids=ALLOWED)
        deadline = time.monotonic() + 3
        while not waiting_on_lock(world) and time.monotonic() < deadline:
            time.sleep(0.02)
        try:
            assert waiting_on_lock(world) >= 1 and stripe.changes == []
        finally:
            release.set()
        assert closing.result(15) == ("subscription_reconciled", ("requested", None, False))
        assert resuming.result(15).outcome == "account_closed"
    assert stripe.changes == [] and requested_at(world, user) is not None


def test_unreviewed_spending_hold_routine_is_refused_by_the_v1_classifier(world):
    from kalillac_db.admin_privileges import HOLD_FUNCTION

    assert classify(world.owner_factory) == v1_schema.PREPARED
    admin_sql(world, f"ALTER FUNCTION {HOLD_FUNCTION} RESET search_path")
    with pytest.raises(v1_schema.V1SchemaRefused, match="inconsistent_schema"):
        classify(world.owner_factory)


def test_bulk_reconciliation_identifies_its_restore_target_through_the_runtime_login(world, capsys):
    """The restore handoff's --expect-target, read through the application's own (runtime) login exactly as the
    handoff runs the tool: the same value restorecheck.py reports as target_identity; another database of the
    cluster is refused before anything is read."""
    import re
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import billing_reconcile_all as tool
    from test_billing_closure import CONFIG
    w = world
    with w.admin_engine.connect() as c:
        qualified = c.scalar(text(tool.TARGET_SQL))
    assert tool.identify_target(w.runtime_factory) == qualified

    def run(argv, factory):
        return tool.main(argv, open_database=lambda: (factory, lambda: None), billing_config=lambda mode: CONFIG,
                         make_gateway=lambda config: Stripe())
    assert run(["--expect-target", qualified], w.runtime_factory) == 0
    line = capsys.readouterr().out.splitlines()[-2]
    assert re.fullmatch(rf"enumeration: complete scanned=([0-9]+) total=\1 pages=[0-9]+ target={qualified}", line)
    elsewhere = create_engine(w.admin_engine.url.set(database="postgres"), hide_parameters=True)
    try:
        assert run(["--expect-target", qualified], sessionmaker(bind=elsewhere)) == 2
        assert capsys.readouterr().out == "REFUSED: target_mismatch\n"
    finally:
        elsewhere.dispose()

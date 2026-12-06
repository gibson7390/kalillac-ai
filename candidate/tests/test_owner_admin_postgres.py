"""Migration 0032 on real disposable PostgreSQL 16 after the operator transition (V1 active, the runtime
login R under E1a's final grants): customer support requests through the real V1 session authority, and the
owner administration API through a dedicated NOLOGIN role, including the pre-closure Stripe refresh,
the real V1 operator authority, and atomic spending-hold mutations.

Reaching `live` at all proves the 0032 catalog leaves the V1 classification (kalillac_accounts/v1_schema.py)
qualified: the transition refuses any unreviewed trigger, function, rule or bridge."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import secrets
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from kalillac_accounts.request_guard import UnsafeRequestGuard
from kalillac_accounts.v1_authority import V1Operator, build_v1_authority
from kalillac_admin.adapters import BillingActions, OperatorActions
from kalillac_admin.app import build_admin_app
from kalillac_admin.auth import AdminConfigError
from kalillac_admin.config import AdminSettings, missing_admin_grants, verify_admin_grants
from kalillac_billing.gateway import SubscriptionState
from kalillac_support.router import build_support_router
from test_v1_lifecycle_postgres import EMAIL, ORIGIN, PASSWORDS, SETTINGS, TABLES, account_row, live, post, sign_in  # noqa: F401
from test_v1_revocation_postgres import admin_sql
from test_v1_transition_postgres import DEPLOYMENT, credential, world  # noqa: F401

from test_owner_admin import _migration_0032, head_column_grants  # noqa: E402

TOKEN = secrets.token_urlsafe(32)
AUTH = {"Authorization": f"Bearer {TOKEN}"}
P = "/admin/v1"
PRICE = "price_TESTADMIN"


class Gateway:
    def __init__(self, user):
        self.user = user
        self.status = "active"

    def retrieve_subscription(self, subscription_id):
        return SubscriptionState(subscription_id=subscription_id, customer_id="cus_ADMINPG", status=self.status,
                                 price_id=PRICE, cancel_at_period_end=False,
                                 current_period_end=datetime.now(timezone.utc) + timedelta(days=30),
                                 kalillac_user_id=str(self.user))

    # The closure's customer-wide reading (A3) lists every open Checkout Session, subscription, invoice and
    # PaymentIntent of the customer, as StripeGateway does; a listing the gateway lacks refuses the closure
    # (customer_listing_unsupported: hosted run 47596468187). This customer has only the linked subscription
    # (which the account-wide check skips) and nothing else open, owing or pending.
    def list_customer_open_checkout_sessions_page(self, *, customer_id, starting_after):
        from kalillac_billing.gateway import CheckoutSessionPage
        return CheckoutSessionPage(sessions=(), has_more=False, last_id=None)

    def list_customer_subscriptions_page(self, *, customer_id, starting_after):
        from kalillac_billing.gateway import SubscriptionPage
        return SubscriptionPage(subscriptions=(), has_more=False, last_id=None)

    def list_customer_invoices_page(self, *, customer_id, starting_after):
        from kalillac_billing.gateway import InvoicePage
        return InvoicePage(invoices=(), has_more=False, last_id=None)

    def list_customer_payment_intents_page(self, *, customer_id, starting_after):
        from kalillac_billing.gateway import PaymentIntentPage
        return PaymentIntentPage(payment_intents=(), has_more=False, last_id=None)


def denied(engine, statement, **params):
    with pytest.raises(ProgrammingError) as refused:
        with engine.begin() as c:
            c.execute(text(statement), params)
    assert getattr(refused.value.orig, "sqlstate", None) == "42501", statement


def test_support_and_administration_under_the_final_grants(live, monkeypatch):
    w = live
    assert post(w, "/api/account/register", {"email": EMAIL}).status_code == 202
    assert post(w, "/api/account/register/confirm", {"token": w.token(), "password": PASSWORDS[0]}).status_code == 200
    cookie = sign_in(w, PASSWORDS[0])
    user = account_row(w).id

    # The customer, through the real V1 session authority as R.
    support = FastAPI()
    support.include_router(build_support_router(settings=SETTINGS, session_factory=lambda: w.runtime_factory,
                                                v1_security=w.security))
    customer = TestClient(UnsafeRequestGuard(support, origin=ORIGIN), base_url="https://testserver")
    headers = {"Origin": ORIGIN, "Cookie": f"{SETTINGS.cookie_name}={cookie}"}
    body = {"category": "account_closure", "subject": "Please close my account", "message": "Thanks.\nMe"}
    assert customer.post("/api/support/requests", json=body, headers=headers).status_code == 202
    signed_out = {"category": "billing_after_closure", "subject": "Refund", "message": "After closure",
                  "contact_email": "former@example.test"}
    assert customer.post("/api/support/requests", json=signed_out, headers={"Origin": ORIGIN}).status_code == 202
    own = customer.get("/api/support/requests", headers={"Cookie": headers["Cookie"]}).json()["requests"]
    assert [r["subject"] for r in own] == ["Please close my account"]

    # The public runtime role R holds only what the customer routes use: no audit, no notes, no status update.
    denied(w.runtime_engine, "INSERT INTO kalillac.admin_audit_events (id, operation_id, attempt, phase, actor,"
           " action, target_kind, outcome) VALUES (:i, :o, 1, 'outcome', 'forger', 'account_reconcile', 'account',"
           " 'requested')", i=uuid.uuid4(), o=uuid.uuid4())
    denied(w.runtime_engine, "SELECT count(*) FROM kalillac.admin_audit_events")
    denied(w.runtime_engine, "SELECT count(*) FROM kalillac.support_request_notes")
    denied(w.runtime_engine, "UPDATE kalillac.support_requests SET status = 'closed'")

    # The admin login and its parent have only the installed commercial grants.
    database = w.runtime_engine.url.database
    name, password = "kalillac_test_admin_" + uuid.uuid4().hex[:12], secrets.token_urlsafe(24)
    role = "kalillac_test_adminrole_" + uuid.uuid4().hex[:12]
    env = {"KALILLAC_ADMIN_ROLE": role}
    admin_sql(w, f"CREATE ROLE {name} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{password}'",
              f"GRANT CONNECT ON DATABASE {database} TO {name}")
    engine = create_engine(w.runtime_engine.url.set(username=name, password=password), hide_parameters=True)
    with engine.connect() as c:
        assert "admin_audit_events:INSERT" in missing_admin_grants(c)
    with pytest.raises(AdminConfigError):
        verify_admin_grants(engine, env)
    admin_sql(w, f"CREATE ROLE {role} NOLOGIN NOINHERIT")
    with w.migration.begin() as c:
        c.exec_driver_sql(f"SET LOCAL ROLE {w.names['owner']}")
        for statement in (*_migration_0032().admin_grant_statements(role), *head_column_grants(role)):
            c.exec_driver_sql(statement)
    admin_sql(w, f"GRANT {role} TO {name}")
    # The shared lifecycle fixture deliberately grants PUBLIC INSERT on its
    # statement recorder. Startup must reject that inherited excess grant.
    with pytest.raises(AdminConfigError, match="unexpected table privileges"):
        verify_admin_grants(engine, env)
    admin_sql(w, "REVOKE INSERT ON public.e3_writes FROM PUBLIC",
              "REVOKE EXECUTE ON FUNCTION public.e3_record() FROM PUBLIC",
              *[f"ALTER TABLE kalillac.{table} DISABLE TRIGGER e3_record" for table in TABLES])
    verify_admin_grants(engine, env)
    for private in ("conversations", "messages", "spaces"):
        denied(engine, f"SELECT * FROM kalillac.{private}")
    denied(engine, f"SET ROLE {w.names['owner']}")
    denied(engine, f"SET ROLE {w.names['app']}")
    # Include a membership that can be assumed but supplies no inherited grants.
    admin_sql(w, f"GRANT {w.names['app']} TO {name} WITH INHERIT FALSE, SET TRUE")
    with pytest.raises(AdminConfigError, match="only its dedicated"):
        verify_admin_grants(engine, env)
    admin_sql(w, f"REVOKE {w.names['app']} FROM {name}")
    with w.migration.begin() as c:
        c.exec_driver_sql(f"SET LOCAL ROLE {w.names['owner']}")
        c.exec_driver_sql(f"GRANT SELECT ON kalillac.messages TO {name}")
    with pytest.raises(AdminConfigError, match="unexpected table privileges"):
        verify_admin_grants(engine, env)
    with w.migration.begin() as c:
        c.exec_driver_sql(f"SET LOCAL ROLE {w.names['owner']}")
        c.exec_driver_sql(f"REVOKE SELECT ON kalillac.messages FROM {name}")
        c.exec_driver_sql(f"GRANT SELECT ON kalillac.messages TO {role}")
    with pytest.raises(AdminConfigError, match="unexpected table privileges"):
        verify_admin_grants(engine, env)
    with w.migration.begin() as c:
        c.exec_driver_sql(f"SET LOCAL ROLE {w.names['owner']}")
        c.exec_driver_sql(f"REVOKE SELECT ON kalillac.messages FROM {role}")
    verify_admin_grants(engine, env)
    operator_engines = []

    def operator_factory():
        authority = build_v1_authority(w.runtime_engine.url, role=w.names["operator"], executor=w.names["executor"],
                                       credential=credential(w, "operator"), database_instance_id=w.instance,
                                       deployment_id=DEPLOYMENT, authority_class=V1Operator)
        operator_engines.append(authority)
        return authority
    try:
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        settings = AdminSettings(token_sha256=hashlib.sha256(TOKEN.encode()).digest(), actor="owner-pg")
        gateway = Gateway(user)
        billing = BillingActions(gateway=gateway, session_factory=factory, allowed_price_ids={PRICE})
        admin = TestClient(build_admin_app(settings=settings, session_factory=factory, billing=billing,
                                           operator=OperatorActions(operator_factory)),
                           base_url="http://127.0.0.1:8070")
        def get(path):
            reply = admin.get(P + path, headers=AUTH)
            assert reply.status_code == 200, (path, reply.text)
            return reply.json()

        def act(path, client=None, **fields):
            reply = (client or admin).post(P + path, json={"operation_id": str(uuid.uuid4()), **fields}, headers=AUTH)
            assert reply.status_code == 200, (path, reply.text)
            return reply.json()

        assert get("/health")["database"] == "ok"
        requests = get("/support-requests")["items"]
        assert {r["category"] for r in requests} == {"account_closure", "billing_after_closure"}
        mine = next(r for r in requests if r["account_id"] == str(user))
        detail = get(f"/support-requests/{mine['id']}")
        assert detail["message"] == "Thanks.\nMe" and detail["contact_email"] is None
        assert act(f"/support-requests/{mine['id']}/status", status="in_progress")["outcome"] == "updated"
        assert act(f"/support-requests/{mine['id']}/notes", note="Customer verified.")["outcome"] == "added"
        assert get(f"/support-requests/{mine['id']}")["internal_notes"][0]["author"] == "owner-pg"
        assert customer.get("/api/support/requests", headers={"Cookie": headers["Cookie"]}).json()[
            "requests"][0]["status"] == "in_progress"

        # The grants: append-only audit and notes, only status and updated_at updatable, no DELETE anywhere.
        for who in (engine, w.runtime_engine):
            denied(who, "UPDATE kalillac.admin_audit_events SET outcome = 'forged'")
            denied(who, "DELETE FROM kalillac.admin_audit_events")
            denied(who, "UPDATE kalillac.support_request_notes SET note = 'x'")
            denied(who, "DELETE FROM kalillac.support_request_notes")
            denied(who, "UPDATE kalillac.support_requests SET body = 'x'")
            denied(who, "DELETE FROM kalillac.support_requests")
        with w.admin_engine.connect() as c:
            registration = w.names["registration"]
            for table in ("support_requests", "support_request_notes", "admin_audit_events"):
                assert not c.scalar(text("SELECT has_table_privilege(:r, :t, 'SELECT') OR has_table_privilege(:r, :t,"
                                         " 'INSERT')"), {"r": registration, "t": "kalillac." + table})

        # Billing: seeded as the superuser (Stripe would, through a verified webhook), read and reconciled.
        admin_sql(w, "INSERT INTO kalillac.account_billing (user_id, stripe_customer_id, stripe_subscription_id,"
                     " stripe_price_id, subscription_status, cancel_at_period_end, current_period_end)"
                     " VALUES (:u, 'cus_ADMINPG', 'sub_ADMINPG', :p, 'past_due', false, now() - interval '10 days')",
                  "INSERT INTO kalillac.billing_cases (id, user_id, kind, provider_object_id, provider_status,"
                  " review_status, last_event_id, opened_at) VALUES (:c, :u, 'dispute', 'dp_ADMINPG',"
                  " 'needs_response', 'open', 'evt_ADMINPG', now() - interval '9 days')",
                  u=user, p=PRICE, c=uuid.uuid4())
        summary = get("/subscriptions/summary")
        assert summary["by_status"] == {"past_due": 1} and summary["past_due"] == 1
        listing = admin.get(P + "/subscriptions", headers=AUTH)
        assert EMAIL not in listing.text and listing.json()["items"][0]["account_id"] == str(user)
        account = get(f"/accounts/{user}")
        assert account["account"]["email"] == EMAIL and account["billing"]["subscription_status"] == "past_due"
        kinds = {i["kind"] for i in get("/anomalies")["items"]}
        assert {"past_due_prolonged", "stale_billing_case", "webhook_silence"} <= kinds
        case = get("/billing-cases")["items"][0]
        assert act(f"/billing-cases/{case['id']}/acknowledge")["outcome"] == "acknowledged"
        overview = get("/overview")["sections"]
        assert "saved_work" not in overview and not [n for n, v in overview.items() if "unavailable" in v]
        finance = get("/finance")
        assert "unavailable" not in finance["summary"] and finance["spending_hold"]["paused"] is False
        reconciled = act(f"/accounts/{user}/reconcile")
        assert (reconciled["outcome"], reconciled["completed"]) == ("subscription_reconciled", True)
        assert get(f"/accounts/{user}")["billing"]["subscription_status"] == "active"

        # The narrow routine can change the hold without ownership or direct writes.
        denied(engine, "UPDATE kalillac.finance_spending_holds SET paused = false")
        denied(w.runtime_engine, "SELECT kalillac.commercial_change_spending_hold(false, 0, now())")
        revision = get("/spending-hold")["revision"]
        assert act("/spending-hold/pause", expected_revision=revision)["outcome"] == "paused"
        assert get("/spending-hold")["paused"] is True
        stale_resume = act("/spending-hold/resume", expected_revision=revision)
        assert (stale_resume["outcome"], stale_resume["completed"]) == ("hold_revision_changed", False)
        assert get("/spending-hold")["paused"] is True

        from concurrent.futures import ThreadPoolExecutor
        revision = get("/spending-hold")["revision"]
        operation = str(uuid.uuid4())
        payload = {"operation_id": operation, "expected_revision": revision}
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: admin.post(P + "/spending-hold/resume", json=payload, headers=AUTH),
                                    range(2)))
        assert all(reply.status_code == 200 and reply.json()["outcome"] == "resumed" for reply in replies)
        assert sorted(reply.json()["replayed"] for reply in replies) == [False, True]
        assert get("/spending-hold")["paused"] is False

        # Closure through the real V1 operator authority (P). Stored state still says active (the
        # cancellation's webhook has not arrived): the pre-closure refresh reads Stripe first, so the guard
        # judges the canceled subscription, not the stale row.
        assert get(f"/accounts/{user}")["closure_blockers"] == ["subscription_unresolved"]
        gateway.status = "canceled"
        operation = str(uuid.uuid4())
        closure = admin.post(P + f"/accounts/{user}/request-closure",
                             json={"operation_id": operation, "reason": "customer_request"}, headers=AUTH).json()
        assert closure["billing_refresh"] == "subscription_reconciled", closure
        assert (closure["outcome"], closure["completed"], closure["replayed"]) == ("requested", True, False)
        assert account_row(w).deletion_requested_at is not None
        replay = admin.post(P + f"/accounts/{user}/request-closure",
                            json={"operation_id": operation, "reason": "customer_request"}, headers=AUTH).json()
        assert (replay["outcome"], replay["replayed"]) == ("requested", True)
        closures = get("/closures")
        assert [i["account_id"] for i in closures["items"]] == [str(user)]
        assert closures["items"][0]["billing_resolved"] is True

        events = get("/audit-events?limit=200")["items"]
        assert {e["action"] for e in events} >= {"support_status", "support_note", "billing_case_acknowledge",
                                                  "account_reconcile", "spending_pause", "spending_resume",
                                                  "account_closure_request"}
        assert all(e["actor"] == "owner-pg" for e in events)
        assert "Customer verified." not in str(events) and EMAIL not in str(events)
    finally:
        engine.dispose()
        for authority in operator_engines:
            try:
                authority.dispose()
            except Exception:
                pass
        admin_sql(w, f"REVOKE CONNECT ON DATABASE {database} FROM {name}")
        with w.admin_engine.connect() as c:
            c.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = :n"), {"n": name})
        admin_sql(w, f"DROP ROLE {name}")
        admin_sql(w, f"DROP OWNED BY {role}", f"DROP ROLE IF EXISTS {role}")

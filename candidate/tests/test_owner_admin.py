"""The private owner administration API (kalillac_admin): authentication, every endpoint, the audit,
idempotency, truthful outcomes and the privacy boundary.

SQLite with synthetic rows; Stripe and the V1 operator authority are faked (no network). The PostgreSQL
run under the real grants is tests/test_owner_admin_postgres.py.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import io
from pathlib import Path
import re
import secrets
import sys
from types import SimpleNamespace
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from account_test_db import make_session_factory, make_sqlite_engine
from kalillac_admin import auth as admin_auth
from kalillac_admin.adapters import BillingActions, OperatorActions
from kalillac_admin.actions import IN_PROGRESS_SECONDS
from kalillac_admin.app import CLOSURE_REASONS, build_admin_app, subscription_binding
from kalillac_admin.auth import AdminConfigError, TokenVerifier, parse_token_hash
from kalillac_admin.config import AdminSettings, load_admin_settings, load_server_settings
from kalillac_billing import deadlines, service as billing_service
from kalillac_billing.gateway import BillingProviderError
from kalillac_db.models import (AccountBilling, AccountEntitlement, AdminAuditEvent, Base, BillingCase,
                                SupportRequest, User)
from kalillac_db.repositories import admin_audit

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))
import owner_admin_server  # noqa: E402

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
TOKEN = secrets.token_urlsafe(32)
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {TOKEN}"}
P = "/admin/v1"
SECRET_EMAIL = "private.customer@example.test"


def op():
    return str(uuid.uuid4())


class World:
    pass


def _user(session, email, **fields):
    account = User(id=uuid.uuid4(), email=email, password_hash="synthetic-hash", created_at=NOW - timedelta(days=40))
    session.add(account)
    session.flush()
    for name, value in fields.items():
        setattr(account, name, value)
    session.flush()
    return account.id


def _seed(session):
    w = World()
    w.paying = _user(session, SECRET_EMAIL)
    w.past_due = _user(session, "late@example.test")
    w.closed = _user(session, "closed@example.test", deletion_requested_at=NOW - timedelta(days=2))
    w.manual = _user(session, "manual@example.test")
    w.unpaid_access = _user(session, "free@example.test")
    session.add_all([
        AccountEntitlement(user_id=w.paying, tier="paid", source="stripe", expires_at=NOW + timedelta(days=3)),
        AccountBilling(user_id=w.paying, stripe_customer_id="cus_SECRET1", stripe_subscription_id="sub_SECRET1",
                       stripe_price_id="price_A", subscription_status="active", cancel_at_period_end=True,
                       current_period_end=NOW + timedelta(days=3)),
        AccountEntitlement(user_id=w.past_due, tier="paid", source="stripe", expires_at=NOW + timedelta(days=1)),
        AccountBilling(user_id=w.past_due, stripe_customer_id="cus_2", stripe_subscription_id="sub_2",
                       subscription_status="past_due", current_period_end=NOW - timedelta(days=10),
                       checkout_attempt_id=uuid.uuid4(), checkout_attempt_created_at=NOW - timedelta(days=2)),
        AccountEntitlement(user_id=w.closed, tier="paid", source="stripe", expires_at=NOW + timedelta(days=20)),
        AccountBilling(user_id=w.closed, stripe_customer_id="cus_3", stripe_subscription_id="sub_3",
                       subscription_status="active", current_period_end=NOW + timedelta(days=20)),
        AccountEntitlement(user_id=w.manual, tier="paid", source="manual", expires_at=None),
        AccountEntitlement(user_id=w.unpaid_access, tier="free", source="registration"),
        AccountBilling(user_id=w.unpaid_access, stripe_customer_id="cus_5", stripe_subscription_id="sub_5",
                       subscription_status="active", current_period_end=NOW - timedelta(days=3)),
    ])
    w.case = uuid.uuid4()
    w.refund = uuid.uuid4()
    session.add_all([
        BillingCase(id=w.case, user_id=w.paying, kind="dispute", provider_object_id="dp_SECRET",
                    provider_status="needs_response", last_event_id="evt_1", opened_at=NOW - timedelta(days=9)),
        BillingCase(id=w.refund, user_id=None, kind="refund", provider_object_id="re_1",
                    provider_status="succeeded", last_event_id="evt_2", opened_at=NOW - timedelta(hours=2)),
    ])
    w.request = uuid.uuid4()
    w.closure_request = uuid.uuid4()
    session.add_all([
        SupportRequest(id=w.request, user_id=None, signed_in=False, contact_email="someone@example.test",
                       category="billing_after_closure", status="open", subject="Refund question",
                       body="PRIVATE SUPPORT MESSAGE", created_at=NOW - timedelta(days=5),
                       updated_at=NOW - timedelta(days=5)),
        SupportRequest(id=w.closure_request, user_id=w.closed, signed_in=True, contact_email=None,
                       category="account_closure", status="open", subject="Close my account",
                       body="please close", created_at=NOW - timedelta(days=1), updated_at=NOW - timedelta(days=1)),
    ])
    session.flush()
    return w


class FakeService:
    """kalillac_billing.service's surface, with the real exception classes."""

    SubscriptionStateInvalid = billing_service.SubscriptionStateInvalid
    ReconciliationConflict = billing_service.ReconciliationConflict
    ReconciliationRefused = billing_service.ReconciliationRefused
    ReconciliationBusy = billing_service.ReconciliationBusy

    def __init__(self):
        self.reconcile_result = billing_service.ReconcileOutcome("subscription_reconciled")
        self.cancel_result = SimpleNamespace(outcome="scheduled", access_until=NOW + timedelta(days=3))
        self.calls = []

    def reconcile_account(self, user_id, **kwargs):
        self.calls.append(("reconcile", user_id))
        if isinstance(self.reconcile_result, BaseException):
            raise self.reconcile_result
        confirmation = kwargs.get("closure_confirmation")
        if confirmation is not None and self.reconcile_result.result == "subscription_reconciled":
            # As the real refresh after a complete customer-wide reading (A3): this operation's confirmation is
            # written, the only one a closure of an account with a Stripe customer accepts.
            with kwargs["session_factory"]() as session, session.begin():
                row = session.get(AccountBilling, user_id)
                if row is not None:
                    row.closure_operation_id, row.closure_backend_pid, row.closure_proof_id = confirmation
        return self.reconcile_result

    def cancel_subscription(self, user_id, *, gateway, session_factory, allowed_price_ids, at_period_end=True,
                            operation_id=None):
        self.calls.append(("cancel", user_id, at_period_end, operation_id))
        if isinstance(self.cancel_result, BaseException):
            raise self.cancel_result
        return self.cancel_result


class FakeOperator:
    def __init__(self, outcome="requested", fail=False):
        self.outcome, self.fail, self.calls, self.disposed = outcome, fail, [], 0

    def operate(self, action, *, operation_id, account_id):
        from kalillac_accounts.v1_authority import V1AuthorityUnavailable
        self.calls.append((action, operation_id, account_id))
        if self.fail:
            raise V1AuthorityUnavailable()
        return SimpleNamespace(outcome=self.outcome, replayed=False)

    def dispose(self):
        self.disposed += 1


@pytest.fixture
def world():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as session, session.begin():
        w = _seed(session)
    w.engine, w.factory, w.time = engine, factory, [NOW]
    w.service = FakeService()
    w.operator = FakeOperator()
    w.billing = BillingActions(gateway=object(), session_factory=factory, allowed_price_ids={"price_A"},
                               service=w.service)
    w.settings = AdminSettings(token_sha256=bytes.fromhex(DIGEST), actor="owner-test")

    def build(**overrides):
        options = dict(settings=w.settings, session_factory=factory, billing=w.billing,
                       operator=OperatorActions(lambda: w.operator), clock=lambda: w.time[0])
        options.update(overrides)
        return TestClient(build_admin_app(**options), base_url="http://127.0.0.1:8070")
    w.build = build
    w.client = build()
    yield w
    engine.dispose()


def audit_rows(w):
    with w.factory() as session:
        return list(session.scalars(select(AdminAuditEvent).order_by(AdminAuditEvent.occurred_at)))


def post(w, path, body, client=None):
    return (client or w.client).post(P + path, json=body, headers=AUTH)


# --- authentication ------------------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer " + "x" * 43}, {"Authorization": "Bearer " + TOKEN + "x"},
    {"Authorization": "bearer " + TOKEN}, {"Authorization": "Basic " + TOKEN}, {"Authorization": TOKEN},
    {"Authorization": "Bearer short"}, {"Authorization": "Bearer  " + TOKEN},
    {"Authorization": "Bearer " + DIGEST},
])
def test_every_request_needs_the_owner_token(world, headers):
    for method, path in (("GET", "/health"), ("GET", "/subscriptions"), ("POST", "/spending-hold/pause"),
                         ("GET", "/no-such-route"), ("GET", "/docs")):
        reply = world.client.request(method, P + path, headers=headers, json={"operation_id": op()})
        assert reply.status_code == 401 and reply.json() == {"error": "not_authenticated"}
        assert reply.headers["www-authenticate"] == "Bearer"
        assert reply.headers["cache-control"] == "no-store"
    assert audit_rows(world) == []


def test_the_owner_token_opens_json_only_no_store_responses(world):
    reply = world.client.get(P + "/health", headers=AUTH)
    assert reply.status_code == 200 and reply.json()["ok"] is True and reply.json()["database"] == "ok"
    for name, value in (("cache-control", "no-store"), ("x-content-type-options", "nosniff"),
                        ("x-frame-options", "DENY"), ("referrer-policy", "no-referrer")):
        assert reply.headers[name] == value
    assert reply.headers["content-type"] == "application/json"
    for path in ("/docs", "/openapi.json", "/redoc", P + "/nothing"):
        missing = world.client.get(path, headers=AUTH)
        assert missing.status_code == 404 and missing.json() == {"error": "not_found"}
        assert missing.headers["cache-control"] == "no-store"
    assert world.client.delete(P + "/health", headers=AUTH).json() == {"error": "method_not_allowed"}


def test_a_duplicate_authorization_header_or_foreign_host_is_refused(world):
    reply = world.client.get(P + "/health", headers=[("Authorization", AUTH["Authorization"]),
                                                     ("Authorization", AUTH["Authorization"])])
    assert reply.status_code == 401
    foreign = TestClient(world.client.app, base_url="http://admin.evil.example")
    reply = foreign.get(P + "/health", headers=AUTH)
    assert reply.status_code == 400 and reply.json() == {"error": "host_not_allowed"}


def test_the_comparison_is_constant_time_on_every_path(world, monkeypatch):
    calls = []
    real = admin_auth.hmac.compare_digest
    monkeypatch.setattr(admin_auth.hmac, "compare_digest", lambda a, b: calls.append((len(a), len(b))) or real(a, b))
    verifier = TokenVerifier(bytes.fromhex(DIGEST))
    for header in (None, "", "Basic x", "Bearer short", "Bearer " + "y" * 43, "Bearer " + TOKEN):
        verifier.verify(header)
    assert calls == [(32, 32)] * 6                       # Always one full-length digest comparison.
    assert verifier.verify("Bearer " + TOKEN) and not verifier.verify("Bearer " + "y" * 43)
    assert "TokenVerifier()" == repr(verifier) and DIGEST not in repr(world.settings)


@pytest.mark.parametrize("value", [None, "", "abc", DIGEST.upper(), DIGEST[:-1], DIGEST + "0", " " + DIGEST,
                                   hashlib.sha256(b"").hexdigest(), "0" * 64, "g" * 64])
def test_startup_is_refused_without_a_valid_token_digest(value):
    with pytest.raises(AdminConfigError) as refused:
        parse_token_hash(value)
    assert "KALILLAC_ADMIN_TOKEN_SHA256" in str(refused.value)
    if value:
        assert value.strip() not in str(refused.value)
    env = {} if value is None else {"KALILLAC_ADMIN_TOKEN_SHA256": value}
    with pytest.raises(AdminConfigError):
        load_admin_settings(env)
    with pytest.raises(TypeError):
        build_admin_app(settings=None, session_factory=None)


def test_the_server_refuses_to_start_and_never_prints_a_secret(capsys):
    url = "postgresql+psycopg://kalillac_admin_login:VERYSECRETPW@127.0.0.1/kalillac"
    base = {"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST, "KALILLAC_ADMIN_DATABASE_URL": url}
    served = []
    cases = [
        {"KALILLAC_ADMIN_DATABASE_URL": url},                                     # No token digest.
        {**base, "KALILLAC_ADMIN_TOKEN_SHA256": TOKEN},                           # The token, not its digest.
        {"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST},                                  # No database URL.
        {**base, "KALILLAC_ADMIN_HOST": "0.0.0.0"},                               # Non-loopback.
        {**base, "KALILLAC_ADMIN_PORT": "99999"},
        {**base, "KALILLAC_ADMIN_DATABASE_URL": url.replace("kalillac_admin_login", "kalillac_app")},
        {**base, "KALILLAC_DATABASE_URL": url},                                   # The serving app's own URL.
        {**base, "KALILLAC_ADMIN_ACTOR": "Owner With Spaces"},
    ]
    for env in cases:
        assert owner_admin_server.main([], environ=env, serve=lambda app, server: served.append(1)) == 2
    assert served == []
    output = capsys.readouterr()
    for secret in (TOKEN, "VERYSECRETPW", DIGEST):
        assert secret not in output.out + output.err
    assert "KALILLAC_ADMIN_TOKEN_SHA256" in output.err and "KALILLAC_ADMIN_HOST" in output.err


def test_the_server_binds_loopback_by_default_and_remote_only_when_explicit():
    url = "postgresql+psycopg://kalillac_admin_login:pw@127.0.0.1/kalillac"
    env = {"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST, "KALILLAC_ADMIN_DATABASE_URL": url}
    settings = load_server_settings(env)
    assert (settings.host, settings.port) == ("127.0.0.1", 8070) and "pw" not in repr(settings)
    assert load_server_settings({**env, "KALILLAC_ADMIN_HOST": "::1"}).host == "::1"
    assert load_server_settings({**env, "KALILLAC_ADMIN_HOST": "10.0.0.5",
                                 "KALILLAC_ADMIN_ALLOW_NON_LOOPBACK": "true"}).host == "10.0.0.5"
    served = []
    assert owner_admin_server.main([], environ=env, serve=lambda app, server: served.append(server),
                                   verify=lambda engine: None) == 0
    assert served[0].host == "127.0.0.1"


def test_the_server_refuses_a_login_without_the_administration_grants(capsys):
    """Regression: the administration privileges belong to their own role (KALILLAC_ADMIN_ROLE), not the
    public runtime role; a login lacking them (or an unreachable database) is refused before serving."""
    from kalillac_admin.config import missing_admin_grants, verify_admin_grants
    env = {"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST,
           "KALILLAC_ADMIN_DATABASE_URL": "postgresql+psycopg://kalillac_admin_login:VERYSECRETPW@127.0.0.1:1/kalillac"}
    served = []

    def lacking(engine):
        raise AdminConfigError("KALILLAC_ADMIN_DATABASE_URL login lacks the administration grants")
    assert owner_admin_server.main([], environ=env, serve=lambda app, server: served.append(1), verify=lacking) == 2
    assert owner_admin_server.main([], environ=env, serve=lambda app, server: served.append(1)) == 2   # Unreachable.
    output = capsys.readouterr()
    assert served == [] and "VERYSECRETPW" not in output.out + output.err
    assert "administration grants" in output.err
    sqlite = make_sqlite_engine()
    with sqlite.connect() as connection:
        assert missing_admin_grants(connection) == []          # No roles to check on SQLite.
    with pytest.raises(AdminConfigError, match="requires PostgreSQL"):
        verify_admin_grants(sqlite)
    sqlite.dispose()


def test_admin_grant_manifest_separates_table_and_column_permissions():
    from kalillac_admin.config import _expected_grants

    tables, columns = _expected_grants()
    assert ("finance_spending_holds", "SELECT") in tables
    assert ("finance_spending_holds", "INSERT") not in tables
    assert ("users", "UPDATE") not in tables
    assert ("users", "row_lock_anchor", "UPDATE") in columns
    assert ("users", "password_hash", "SELECT") not in columns
    assert ("anonymous_usage_days", "SELECT") not in tables
    assert ("anonymous_usage_days", "usage_date", "SELECT") in columns
    assert not any(grant[0] in ("spaces", "conversations", "messages") for grant in tables | columns)


def _migration_0032():
    import importlib.util
    path = CANDIDATE / "migrations" / "versions" / "0032_commercial_support_admin.py"
    spec = importlib.util.spec_from_file_location("migration_0032_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def head_column_grants(role):
    """Migration 0034's additions to the administration role (ADMIN_COLUMN_GRANTS_0034), exactly as 0034 issues
    them: with 0032's statements, the reviewed grants at the head that the administration server verifies."""
    from kalillac_db.admin_privileges import ADMIN_COLUMN_GRANTS_0034
    return [f"GRANT {privileges} ON TABLE kalillac.{table} TO {role}"
            for table, privileges in ADMIN_COLUMN_GRANTS_0034.items()]


def test_the_head_grants_are_0032s_and_0034s_exactly():
    """B (hosted run 47587973905): PostgreSQL fixtures that provision the administration role must give it the
    head's grants (admin_grants_at_head), not 0032's alone, or the strict startup check refuses them."""
    from kalillac_db.admin_privileges import ADMIN_TABLE_GRANTS, admin_grants_at_head
    assert len(ADMIN_TABLE_GRANTS) + len(head_column_grants("r")) == len(admin_grants_at_head())
    assert head_column_grants("kalillac_admin") == [
        "GRANT UPDATE (checkout_session_deadline, checkout_escalation) ON TABLE kalillac.account_billing TO kalillac_admin"]
    for name in ("test_owner_admin_postgres.py", "test_owner_admin_privileges_postgres.py"):
        source = (CANDIDATE / "tests" / name).read_text(encoding="utf-8")
        assert source.count("admin_grant_statements(role)") == source.count("head_column_grants(role)") == 1, name


def test_the_public_runtime_role_gets_only_the_customer_support_grants(monkeypatch):
    """Regression: 0032 granted INSERT on the audit and the notes to the public runtime role, so a
    compromised public application could forge owner audit and idempotency rows."""
    from kalillac_db.migration_roles import InvalidRoleName
    migration = _migration_0032()
    assert migration.runtime_grant_statements("kalillac_app") == [
        "GRANT SELECT, INSERT ON TABLE kalillac.support_requests TO kalillac_app"]
    grants = set(migration.admin_grant_statements("kalillac_admin"))
    assert {
        "GRANT USAGE ON SCHEMA kalillac TO kalillac_admin",
        "GRANT SELECT, UPDATE (status, updated_at) ON TABLE kalillac.support_requests TO kalillac_admin",
        "GRANT SELECT, INSERT ON TABLE kalillac.support_request_notes TO kalillac_admin",
        "GRANT SELECT, INSERT ON TABLE kalillac.admin_audit_events TO kalillac_admin",
        "GRANT EXECUTE ON FUNCTION kalillac.commercial_change_spending_hold(boolean,bigint,timestamptz) TO kalillac_admin",
    } <= grants
    assert not any("conversations" in grant or "messages" in grant for grant in grants)
    assert "GRANT SELECT ON TABLE kalillac.finance_spending_holds TO kalillac_admin" in grants
    monkeypatch.delenv("KALILLAC_ADMIN_ROLE", raising=False)
    assert migration.admin_role() is None
    monkeypatch.setenv("KALILLAC_ADMIN_ROLE", "kalillac_admin")
    assert migration.admin_role() == "kalillac_admin"
    for bad in ("kalillac_app", "kalillac_owner", "Admin", "x; DROP ROLE y"):
        monkeypatch.setenv("KALILLAC_ADMIN_ROLE", bad)
        with pytest.raises(InvalidRoleName):
            migration.admin_role()
    with pytest.raises(InvalidRoleName):
        migration.admin_grant_statements("x; DROP ROLE y")


# --- read endpoints ------------------------------------------------------------------------------------


def test_health_reports_what_is_configured(world):
    plain = world.build(billing=None, operator=None)
    body = plain.get(P + "/health", headers=AUTH).json()
    assert body == {"ok": True, "database": "ok", "billing_actions": False, "closure_requests": False,
                    "actor": "owner-test"}


def test_overview_reuses_the_owner_report_without_saved_work(world):
    body = world.client.get(P + "/overview", headers=AUTH).json()
    sections = body["sections"]
    assert "saved_work" not in sections
    assert sections["accounts"]["deletion_requested"] == 1
    assert sections["support"]["by_status"] == {"open": 2}
    assert sections["support"]["open_older_than_threshold"] == 1


def test_subscription_summary(world):
    body = world.client.get(P + "/subscriptions/summary", headers=AUTH).json()
    assert body["by_status"] == {"active": 3, "past_due": 1}
    assert body["cancel_scheduled"] == 1 and body["past_due"] == 1 and body["pending_checkouts"] == 1
    assert body["paid_entitlements_now"] == 4 and body["paid_expiring_soon"] == 2
    assert world.client.get(P + "/subscriptions/summary?expiring_days=1", headers=AUTH).json()[
        "paid_expiring_soon"] == 1
    assert world.client.get(P + "/subscriptions/summary?expiring_days=0", headers=AUTH).status_code == 422


def test_subscription_list_pages_and_never_names_an_email(world):
    first = world.client.get(P + "/subscriptions?limit=2", headers=AUTH)
    assert first.status_code == 200
    page = first.json()
    assert len(page["items"]) == 2 and page["next_cursor"]
    rest = world.client.get(P + f"/subscriptions?limit=2&cursor={page['next_cursor']}", headers=AUTH).json()
    ids = [i["account_id"] for i in page["items"] + rest["items"]]
    assert len(ids) == len(set(ids)) == 4 and rest["next_cursor"] is None and ids == sorted(ids)
    item = next(i for i in page["items"] + rest["items"] if i["account_id"] == str(world.paying))
    assert item == {"account_id": str(world.paying), "subscription_status": "active", "price_id": "price_A",
                    "current_period_end": (NOW + timedelta(days=3)).isoformat(), "cancel_at_period_end": True,
                    "pending_checkout": False, "entitlement_tier": "paid",
                    "entitlement_expires_at": (NOW + timedelta(days=3)).isoformat(), "entitlement_effective": "paid",
                    "deletion_requested": False, "quarantined": False}
    for text in (first.text, str(rest)):
        assert "@" not in text and "cus_" not in text and "sub_" not in text
    past_due = world.client.get(P + "/subscriptions?status=past_due", headers=AUTH).json()["items"]
    assert [i["account_id"] for i in past_due] == [str(world.past_due)]
    scheduled = world.client.get(P + "/subscriptions?cancel_scheduled=true", headers=AUTH).json()["items"]
    assert [i["account_id"] for i in scheduled] == [str(world.paying)]
    for bad in ("status=bogus", "limit=0", "limit=201", "cursor=nope", "cancel_scheduled=yes", "other=1",
                "limit=1&limit=2"):
        assert world.client.get(P + "/subscriptions?" + bad, headers=AUTH).status_code in (400, 422), bad


def test_account_detail_is_the_one_view_with_the_email(world):
    reply = world.client.get(P + f"/accounts/{world.paying}", headers=AUTH)
    body = reply.json()
    assert body["account"]["email"] == SECRET_EMAIL and body["account"]["live_sessions"] == 0
    assert body["billing"]["stripe_subscription_id"] == "sub_SECRET1" and body["billing"]["pending_checkout"] is None
    # Active and set to end at its period end: closure is not blocked (kalillac_billing.closure's rule).
    assert body["entitlement"]["effective"] == "paid" and body["billing_resolved"] is True
    assert body["closure_blockers"] == []
    late = world.client.get(P + f"/accounts/{world.past_due}", headers=AUTH).json()
    assert late["billing_resolved"] is False and "subscription_unresolved" in late["closure_blockers"]
    assert late["billing"]["pending_checkout"]["session_created"] is False
    assert [c["id"] for c in body["billing_cases"]] == [str(world.case)]
    assert body["support_requests"] == [] and body["admin_actions"] == []
    assert "password" not in reply.text and "synthetic-hash" not in reply.text
    assert world.client.get(P + f"/accounts/{uuid.uuid4()}", headers=AUTH).status_code == 404
    assert world.client.get(P + "/accounts/not-a-uuid", headers=AUTH).status_code == 404


def test_closures_list_deletion_requested_accounts_with_billing_state(world):
    body = world.client.get(P + "/closures", headers=AUTH).json()
    assert [i["account_id"] for i in body["items"]] == [str(world.closed)]
    item = body["items"][0]
    assert item["subscription_status"] == "active" and item["billing_resolved"] is False
    assert item["unresolved_support_requests"] == 1 and item["entitlement_effective"] == "paid"
    assert {r["id"] for r in body["unresolved_closure_support_requests"]} == {str(world.request),
                                                                             str(world.closure_request)}
    assert "@" not in str(body)


def test_finance_reports_each_part_or_why_it_is_unavailable(world):
    body = world.client.get(P + "/finance", headers=AUTH).json()
    assert body["configuration"] in ("on", "off", "invalid")
    assert set(body["summary"]) >= {"periods", "scopes", "providers", "outstanding", "latches", "violations"}
    assert body["spending_hold"] == {"paused": False, "changed_at": None}
    assert isinstance(body["account_exposure"], list) or body["account_exposure"] == {"unavailable": "not_available"}


def test_anomalies_find_every_billing_inconsistency(world):
    body = world.client.get(P + "/anomalies", headers=AUTH).json()
    kinds = {(i["kind"], i["account_id"]) for i in body["items"] if i["source"] == "billing"}
    w = world
    assert ("paid_without_paying_subscription", str(w.manual)) in kinds
    assert ("paying_subscription_free_entitlement", str(w.unpaid_access)) in kinds
    assert ("closed_account_nonterminal_subscription", str(w.closed)) in kinds
    assert ("past_due_prolonged", str(w.past_due)) in kinds
    assert ("period_end_passed", str(w.unpaid_access)) in kinds
    assert ("stale_pending_checkout", str(w.past_due)) in kinds
    assert ("stale_billing_case", str(w.paying)) in kinds
    assert ("webhook_silence", None) in kinds
    assert ("stale_support_request", None) in kinds
    assert ("paid_without_paying_subscription", str(w.paying)) not in kinds
    severities = [i["severity"] for i in body["items"]]
    assert severities == sorted(severities, key=["critical", "warning", "info"].index)
    assert body["counts"]["critical"] == sum(1 for s in severities if s == "critical")
    assert body["sources"]["billing"] == "ok" and body["sources"]["finance"] in ("ok", "not_available")
    assert "@" not in str(body) and "PRIVATE" not in str(body)
    with world.factory() as session, session.begin():          # A scheduled cancellation no longer renews.
        session.get(AccountBilling, w.closed).cancel_at_period_end = True
    after = world.client.get(P + "/anomalies", headers=AUTH).json()
    assert "closed_account_nonterminal_subscription" not in {i["kind"] for i in after["items"]}
    narrow = world.client.get(P + "/anomalies?case_days=30&past_due_days=30", headers=AUTH).json()
    narrow_kinds = {i["kind"] for i in narrow["items"]}
    assert "stale_billing_case" not in narrow_kinds and "past_due_prolonged" not in narrow_kinds


def test_closed_accounts_with_unresolved_subscriptions_are_found_before_the_limit(world):
    """Regression: the resolved-subscription filter ran after SQL LIMIT (resolved rows crowded out the
    critical ones), and a linked subscription with no recorded status was skipped although the closure
    guard treats it as unresolved."""
    from kalillac_admin import queries
    closed_at = NOW - timedelta(days=1)
    resolved = [uuid.UUID(int=n) for n in (1, 2, 3)]
    no_status = uuid.UUID(int=4)
    with world.factory() as session, session.begin():
        for n, account in enumerate([*resolved, no_status]):
            session.add(User(id=account, email=f"r{n}@example.test", password_hash="h",
                             deletion_requested_at=closed_at))
        session.flush()
        session.add_all([
            AccountBilling(user_id=resolved[0], stripe_customer_id="cus_r0", stripe_subscription_id="sub_r0",
                           subscription_status="canceled"),
            AccountBilling(user_id=resolved[1], stripe_customer_id="cus_r1", stripe_subscription_id="sub_r1",
                           subscription_status="active", cancel_at_period_end=True),
            AccountBilling(user_id=resolved[2], stripe_customer_id="cus_r2", stripe_subscription_id="sub_r2",
                           subscription_status="incomplete_expired"),
            AccountBilling(user_id=no_status, stripe_customer_id="cus_r4", stripe_subscription_id="sub_r4",
                           subscription_status=None),
        ])
    expected = sorted([str(no_status), str(world.closed)])
    for limit in (2, 500):
        with world.factory() as session:
            found = [i["account_id"] for i in queries.billing_anomalies(session, NOW, limit=limit)
                     if i["kind"] == "closed_account_nonterminal_subscription"]
        assert sorted(found) == expected, limit
    with world.factory() as session:                   # The guard agrees: no status is not resolved.
        assert queries.closure_blockers(session.get(AccountBilling, no_status), NOW) == ("subscription_unresolved",)


def test_finance_anomalies_are_merged_when_provided(world, monkeypatch):
    from kalillac_db.repositories import finance_admin
    monkeypatch.setattr(finance_admin, "anomalies", lambda session, now, limits: [
        {"kind": "provider_overrun", "severity": "critical", "details": {"provider": "openai"}},
        {"kind": "odd", "severity": "bogus"}], raising=False)
    body = world.client.get(P + "/anomalies", headers=AUTH).json()
    finance = [i for i in body["items"] if i["source"] == "finance"]
    assert {(i["kind"], i["severity"]) for i in finance} == {("provider_overrun", "critical"), ("odd", "info")}
    assert body["sources"]["finance"] == "ok"
    monkeypatch.setattr(finance_admin, "anomalies", lambda *a: 1 / 0, raising=False)
    assert world.client.get(P + "/anomalies", headers=AUTH).json()["sources"]["finance"] == "not_readable"


# --- billing cases -------------------------------------------------------------------------------------


def test_billing_case_review_follows_the_cli_rules(world):
    import tools.billing_cases as cli
    from kalillac_admin import billing_cases
    assert billing_cases.TRANSITIONS == cli.TRANSITIONS and billing_cases.TARGET == cli.TARGET
    listing = world.client.get(P + "/billing-cases", headers=AUTH).json()
    assert [c["id"] for c in listing["items"]] == [str(world.case), str(world.refund)]
    shown = world.client.get(P + f"/billing-cases/{world.case}", headers=AUTH).json()
    assert shown["kind"] == "dispute" and shown["provider_object_id"] == "dp_SECRET" and "last_event_id" in shown
    first = op()
    ack = post(world, f"/billing-cases/{world.case}/acknowledge", {"operation_id": first}).json()
    assert (ack["outcome"], ack["completed"], ack["replayed"]) == ("acknowledged", True, False)
    again = post(world, f"/billing-cases/{world.case}/acknowledge", {"operation_id": first}).json()
    assert (again["outcome"], again["replayed"]) == ("acknowledged", True)
    refused = post(world, f"/billing-cases/{world.case}/acknowledge", {"operation_id": op()}).json()
    assert (refused["outcome"], refused["completed"]) == ("invalid_transition", False)
    closed = post(world, f"/billing-cases/{world.case}/close", {"operation_id": op()}).json()
    assert closed["outcome"] == "closed"
    assert world.client.get(P + "/billing-cases", headers=AUTH).json()["items"][0]["id"] == str(world.refund)
    everything = world.client.get(P + "/billing-cases?status=all", headers=AUTH).json()["items"]
    assert len(everything) == 2
    assert post(world, f"/billing-cases/{uuid.uuid4()}/close", {"operation_id": op()}).status_code == 404
    rows = audit_rows(world)
    assert [(r.action, r.phase, r.outcome) for r in rows if r.phase == "outcome"] == [
        ("billing_case_acknowledge", "outcome", "acknowledged"), ("billing_case_acknowledge", "outcome",
                                                                  "invalid_transition"),
        ("billing_case_close", "outcome", "closed")]
    assert all(r.actor == "owner-test" and r.target_id == str(world.case) for r in rows)


def test_the_billing_case_list_pages_with_an_opaque_cursor(world):
    page = world.client.get(P + "/billing-cases?limit=1", headers=AUTH).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    rest = world.client.get(P + f"/billing-cases?limit=1&cursor={page['next_cursor']}", headers=AUTH).json()
    assert [c["id"] for c in rest["items"]] == [str(world.refund)] and rest["next_cursor"] is None


# --- support requests ----------------------------------------------------------------------------------


def test_support_requests_list_show_and_handle(world):
    listing = world.client.get(P + "/support-requests?category=account_closure", headers=AUTH).json()
    assert [r["id"] for r in listing["items"]] == [str(world.closure_request)]
    every = world.client.get(P + "/support-requests", headers=AUTH)
    assert "someone@example.test" not in every.text and "PRIVATE SUPPORT MESSAGE" not in every.text
    assert {r["has_contact_email"] for r in every.json()["items"]} == {True, False}
    detail = world.client.get(P + f"/support-requests/{world.request}", headers=AUTH).json()
    assert detail["contact_email"] == "someone@example.test" and detail["message"] == "PRIVATE SUPPORT MESSAGE"
    assert detail["internal_notes"] == []

    first = op()
    moved = post(world, f"/support-requests/{world.request}/status", {"operation_id": first, "status": "in_progress"})
    assert moved.json()["outcome"] == "updated" and moved.json()["completed"] is True
    replay = post(world, f"/support-requests/{world.request}/status", {"operation_id": first,
                                                                       "status": "in_progress"}).json()
    assert replay["replayed"] is True
    conflict = post(world, f"/support-requests/{world.request}/status", {"operation_id": first, "status": "closed"})
    assert conflict.status_code == 409 and conflict.json() == {"error": "operation_id_reused"}
    same = post(world, f"/support-requests/{world.request}/status", {"operation_id": op(), "status": "in_progress"})
    assert same.json()["outcome"] == "unchanged"
    note = post(world, f"/support-requests/{world.request}/notes",
                {"operation_id": op(), "note": "Refund approved in Stripe.\nCustomer told."})
    assert note.json()["outcome"] == "added"
    detail = world.client.get(P + f"/support-requests/{world.request}", headers=AUTH).json()
    assert detail["status"] == "in_progress" and detail["internal_notes"][0]["note"].startswith("Refund approved")
    assert detail["internal_notes"][0]["author"] == "owner-test"
    assert {a["action"] for a in detail["admin_actions"]} == {"support_status", "support_note"}
    for bad in ({"operation_id": op(), "status": "done"}, {"operation_id": "nope", "status": "open"},
                {"status": "open"}, {"operation_id": op(), "status": "open", "extra": 1}):
        assert post(world, f"/support-requests/{world.request}/status", bad).status_code in (400, 422)
    for bad in ("", " ", "x" * 2001, "bad\x00byte", 5):
        assert post(world, f"/support-requests/{world.request}/notes",
                    {"operation_id": op(), "note": bad}).status_code == 422
    assert post(world, f"/support-requests/{uuid.uuid4()}/notes", {"operation_id": op(), "note": "x"}).status_code == 404
    for row in audit_rows(world):
        if row.action == "support_note":
            assert len(row.detail) == 43 and "Refund" not in row.detail
        else:
            assert row.detail == "in_progress"
    filtered = world.client.get(P + "/support-requests?status=in_progress", headers=AUTH).json()["items"]
    assert [r["id"] for r in filtered] == [str(world.request)]


def test_throttled_support_requests_are_listed_and_filterable(world):
    flagged = uuid.uuid4()
    with world.factory() as session, session.begin():
        session.add(SupportRequest(id=flagged, user_id=None, signed_in=False, contact_email="flood@example.test",
                                   category="billing", status="open", subject="Over the limit", body="b",
                                   throttled=True, created_at=NOW, updated_at=NOW))
    every = world.client.get(P + "/support-requests", headers=AUTH).json()["items"]
    assert {i["id"]: i["throttled"] for i in every}[str(flagged)] is True
    only = world.client.get(P + "/support-requests?throttled=true", headers=AUTH).json()["items"]
    assert [i["id"] for i in only] == [str(flagged)]
    rest = world.client.get(P + "/support-requests?throttled=false", headers=AUTH).json()["items"]
    assert str(flagged) not in {i["id"] for i in rest} and len(rest) == len(every) - 1
    bad = world.client.get(P + "/support-requests?throttled=maybe", headers=AUTH)
    assert bad.status_code == 422 and bad.json() == {"error": "invalid_throttled"}
    assert world.client.get(P + f"/support-requests/{flagged}", headers=AUTH).json()["throttled"] is True


def test_mutations_are_json_only_and_bounded(world):
    url = P + f"/support-requests/{world.request}/status"
    assert world.client.post(url, content=b"status=open", headers={**AUTH, "content-type": "text/plain"}
                             ).json() == {"error": "json_required"}
    assert world.client.post(url, content=b"{", headers={**AUTH, "content-type": "application/json"}
                             ).json() == {"error": "invalid_json"}
    assert world.client.post(url, content=b"[]", headers={**AUTH, "content-type": "application/json"}
                             ).json() == {"error": "invalid_body"}
    big = b'{"operation_id":"' + b"a" * 20000 + b'"}'
    assert world.client.post(url, content=big, headers={**AUTH, "content-type": "application/json"}
                             ).status_code == 413
    assert world.client.post(url + "?x=1", json={"operation_id": op(), "status": "open"}, headers=AUTH
                             ).json() == {"error": "query_not_allowed"}
    assert audit_rows(world) == []


# --- account actions -----------------------------------------------------------------------------------


def test_reconcile_is_audited_and_idempotent(world):
    first = op()
    body = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": first}).json()
    assert (body["outcome"], body["completed"], body["replayed"], body["audit_recorded"]) == (
        "subscription_reconciled", True, False, True)
    again = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": first}).json()
    assert (again["outcome"], again["replayed"]) == ("subscription_reconciled", True)
    assert world.service.calls == [("reconcile", world.paying)]
    other_target = post(world, f"/accounts/{world.closed}/reconcile", {"operation_id": first})
    assert other_target.status_code == 409
    rows = audit_rows(world)
    assert [(r.phase, r.action, r.target_kind, r.target_id, r.outcome) for r in rows] == [
        ("intent", "account_reconcile", "account", str(world.paying), None),
        ("outcome", "account_reconcile", "account", str(world.paying), "subscription_reconciled")]
    assert post(world, f"/accounts/{uuid.uuid4()}/reconcile", {"operation_id": op()}).status_code == 404
    detail = world.client.get(P + f"/accounts/{world.paying}", headers=AUTH).json()
    assert sorted(a["phase"] for a in detail["admin_actions"]) == ["intent", "outcome"]


@pytest.mark.parametrize("failure,outcome", [
    (BillingProviderError(), "provider_unavailable"),
    (billing_service.ReconciliationRefused("ownership_mismatch"), "ownership_mismatch"),
    (billing_service.ReconciliationRefused("something_new"), "reconciliation_refused"),
    (billing_service.ReconciliationBusy(), "reconciliation_busy"),
    (billing_service.ReconciliationConflict(), "reconciliation_conflict"),
    (billing_service.SubscriptionStateInvalid(), "subscription_state_invalid"),
    (RuntimeError("connection to db.internal:5432 lost"), "outcome_unknown"),
    (billing_service.ReconcileOutcome("weird"), "outcome_unknown"),
])
def test_reconcile_failures_are_never_reported_as_success(world, failure, outcome):
    world.service.reconcile_result = failure
    reply = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": op()})
    body = reply.json()
    assert reply.status_code == 200 and (body["outcome"], body["completed"]) == (outcome, False)
    assert "db.internal" not in reply.text


@pytest.mark.parametrize("result,outcome,completed", [
    (SimpleNamespace(outcome="scheduled", access_until=NOW + timedelta(days=3)), "scheduled", True),
    (SimpleNamespace(outcome="canceled", access_until=None), "canceled", True),
    (SimpleNamespace(outcome="no_subscription", access_until=None), "no_subscription", True),
    (SimpleNamespace(outcome="provider_unavailable", access_until=None), "provider_unavailable", False),
    (SimpleNamespace(outcome="outcome_unknown", access_until=None), "outcome_unknown", False),
    (SimpleNamespace(outcome="success", access_until=None), "outcome_unknown", False),
    (BillingProviderError(), "outcome_unknown", False),
    (RuntimeError("boom"), "outcome_unknown", False),
    (LookupError(), "account_not_found", False),
])
def test_cancellation_reports_its_outcome_truthfully(world, result, outcome, completed):
    world.service.cancel_result = result
    operation = op()
    body = post(world, f"/accounts/{world.closed}/cancel-subscription",
                {"operation_id": operation, "when": "immediately"}).json()
    assert (body["outcome"], body["completed"], body["detail"]) == (
        outcome, completed, subscription_binding("immediately", "sub_3"))
    assert world.service.calls == [("cancel", world.closed, False, uuid.UUID(operation))]
    if outcome == "scheduled":
        assert body["access_until"] == (NOW + timedelta(days=3)).isoformat()


def test_cancellation_validation_and_availability(world):
    url = f"/accounts/{world.paying}/cancel-subscription"
    assert post(world, url, {"operation_id": op(), "when": "tomorrow"}).status_code == 422
    assert post(world, url, {"operation_id": op()}).status_code == 400
    del FakeService.cancel_subscription
    try:
        reply = post(world, url, {"operation_id": op(), "when": "period_end"})
        assert reply.status_code == 503 and reply.json() == {"error": "not_available"}
    finally:
        FakeService.cancel_subscription = _cancel
    unconfigured = world.build(billing=None)
    assert post(world, url, {"operation_id": op(), "when": "period_end"}, client=unconfigured).json() == {
        "error": "not_configured"}
    assert audit_rows(world) == []


_cancel = FakeService.cancel_subscription


def test_an_interrupted_operation_is_in_progress_then_resumed_once(world):
    operation = uuid.uuid4()
    with world.factory() as session, session.begin():
        admin_audit.append(session, operation_id=operation, phase="intent", actor="owner-test",
                           action="subscription_cancel", target_kind="account", target_id=str(world.closed),
                           detail=subscription_binding("period_end", "sub_3"), outcome=None, now=NOW)
    body = {"operation_id": str(operation), "when": "period_end"}
    reply = post(world, f"/accounts/{world.closed}/cancel-subscription", body)
    assert reply.status_code == 409 and reply.json() == {"error": "operation_in_progress"}
    assert world.service.calls == []
    world.time[0] = NOW + timedelta(seconds=IN_PROGRESS_SECONDS + 1)
    resumed = post(world, f"/accounts/{world.closed}/cancel-subscription", body).json()
    # Resumed as a fresh attempt, claimed by its own intent row (A5): the abandoned one keeps its record.
    assert (resumed["outcome"], resumed["replayed"], resumed["attempt"]) == ("scheduled", False, 2)
    assert world.service.calls == [("cancel", world.closed, True, operation)]
    replayed = post(world, f"/accounts/{world.closed}/cancel-subscription", body).json()
    assert replayed["replayed"] is True and len(world.service.calls) == 1
    assert sorted((r.attempt, r.phase) for r in audit_rows(world)) == [(1, "intent"), (2, "intent"), (2, "outcome")]


def test_an_outcome_that_is_not_final_can_be_retried_under_the_same_operation_id(world):
    """Regression: outcome_unknown and provider_unavailable were replayed forever, although the documented
    advice was to retry with the same operation id."""
    operation = op()
    url = f"/accounts/{world.paying}/reconcile"
    world.service.reconcile_result = RuntimeError("lost")
    first = post(world, url, {"operation_id": operation}).json()
    assert (first["outcome"], first["attempt"], first["retry"]) == ("outcome_unknown", 1, "same_operation_id")
    world.service.reconcile_result = BillingProviderError()
    second = post(world, url, {"operation_id": operation}).json()
    # Attempt 2 sent nothing, so attempt 1's unknown effect stands (A5): never reported as "nothing changed".
    assert (second["outcome"], second["attempt"], second["replayed"], second["retry"]) == (
        "outcome_unknown", 2, False, "same_operation_id")
    world.service.reconcile_result = billing_service.ReconcileOutcome("subscription_reconciled")
    third = post(world, url, {"operation_id": operation}).json()
    assert (third["outcome"], third["completed"], third["attempt"], third["retry"]) == (
        "subscription_reconciled", True, 3, None)
    replay = post(world, url, {"operation_id": operation}).json()
    assert (replay["outcome"], replay["replayed"], replay["attempt"]) == ("subscription_reconciled", True, 3)
    assert world.service.calls == [("reconcile", world.paying)] * 3
    assert sorted((r.attempt, r.phase) for r in audit_rows(world)) == [
        (1, "intent"), (1, "outcome"), (2, "intent"), (2, "outcome"), (3, "intent"), (3, "outcome")]
    assert post(world, f"/accounts/{world.closed}/reconcile", {"operation_id": operation}).status_code == 409


def test_a_final_refusal_is_replayed_and_says_a_new_operation_id_is_needed(world):
    world.service.reconcile_result = billing_service.ReconciliationRefused("ownership_mismatch")
    operation = op()
    url = f"/accounts/{world.paying}/reconcile"
    first = post(world, url, {"operation_id": operation}).json()
    assert (first["outcome"], first["retry"]) == ("ownership_mismatch", "new_operation_id")
    again = post(world, url, {"operation_id": operation}).json()
    assert (again["replayed"], again["retry"], len(world.service.calls)) == (True, "new_operation_id", 1)
    local = post(world, f"/support-requests/{world.request}/status",
                 {"operation_id": op(), "status": "in_progress"}).json()
    assert (local["completed"], local["retry"], local["attempt"]) == (True, None, 1)


def test_retries_stop_after_the_maximum_attempts(world):
    from kalillac_db.models.admin_audit_event import MAX_ATTEMPTS
    world.service.reconcile_result = BillingProviderError()
    operation = op()
    url = f"/accounts/{world.paying}/reconcile"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        body = post(world, url, {"operation_id": operation}).json()
        assert (body["attempt"], body["replayed"]) == (attempt, False)
    assert body["retry"] == "new_operation_id"
    last = post(world, url, {"operation_id": operation}).json()
    assert (last["replayed"], last["attempt"], last["retry"]) == (True, MAX_ATTEMPTS, "new_operation_id")
    assert len(world.service.calls) == MAX_ATTEMPTS


def test_a_concurrently_claimed_retry_is_in_progress_not_run_twice(world):
    operation = uuid.uuid4()
    world.service.reconcile_result = BillingProviderError()
    post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": str(operation)})
    with world.factory() as session, session.begin():      # Another request claimed attempt 2 just now.
        admin_audit.append(session, operation_id=operation, phase="intent", actor="owner-test",
                           action="account_reconcile", target_kind="account", target_id=str(world.paying),
                           detail=None, outcome=None, now=NOW, attempt=2)
    reply = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": str(operation)})
    assert reply.status_code == 409 and reply.json() == {"error": "operation_in_progress"}
    assert len(world.service.calls) == 1


def test_concurrent_resumptions_of_an_abandoned_attempt_run_it_at_most_once(world):
    operation = uuid.uuid4()
    with world.factory() as session, session.begin():
        admin_audit.append(session, operation_id=operation, phase="intent", actor="owner-test",
                           action="account_reconcile", target_kind="account", target_id=str(world.paying),
                           detail=None, outcome=None, now=NOW)
        # Another resumption already claimed attempt 2.
        admin_audit.append(session, operation_id=operation, phase="intent", actor="owner-test",
                           action="account_reconcile", target_kind="account", target_id=str(world.paying),
                           detail=None, outcome=None, now=NOW, attempt=2)
    world.time[0] = NOW + timedelta(seconds=IN_PROGRESS_SECONDS + 1)
    reply = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": str(operation)})
    # Attempt 2's intent is itself abandoned now, so a third attempt may be claimed exactly once.
    assert reply.status_code == 200 and reply.json()["attempt"] == 3
    assert len(world.service.calls) == 1
    again = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": str(operation)}).json()
    assert again["replayed"] is True and len(world.service.calls) == 1


def test_an_unsent_attempt_never_erases_an_earlier_unknown_effect_even_on_replay(world):
    operation = op()
    url = f"/accounts/{world.closed}/cancel-subscription"
    body = {"operation_id": operation, "when": "period_end"}
    world.service.cancel_result = SimpleNamespace(outcome="outcome_unknown", access_until=None)
    assert post(world, url, body).json()["outcome"] == "outcome_unknown"
    world.service.cancel_result = SimpleNamespace(outcome="provider_unavailable", access_until=None)
    for _ in range(2):
        reply = post(world, url, body).json()
        assert (reply["outcome"], reply["completed"], reply["retry"]) == ("outcome_unknown", False,
                                                                        "same_operation_id")
    world.service.cancel_result = SimpleNamespace(outcome="scheduled", access_until=NOW + timedelta(days=3))
    settled = post(world, url, body).json()
    assert (settled["outcome"], settled["completed"]) == ("scheduled", True)


def test_a_retry_after_the_subscription_was_replaced_is_refused_not_redirected(world):
    operation = op()
    url = f"/accounts/{world.closed}/cancel-subscription"
    world.service.cancel_result = SimpleNamespace(outcome="outcome_unknown", access_until=None)
    assert post(world, url, {"operation_id": operation, "when": "period_end"}).json()["outcome"] == "outcome_unknown"
    with world.factory() as session, session.begin():
        session.get(AccountBilling, world.closed).stripe_subscription_id = "sub_replacement"
    reply = post(world, url, {"operation_id": operation, "when": "period_end"})
    assert reply.status_code == 409 and reply.json() == {"error": "operation_id_reused"}
    assert len(world.service.calls) == 1


def test_a_cancel_detail_binds_the_subscription_without_revealing_it():
    detail = subscription_binding("immediately", "sub_SECRET1")
    assert detail.startswith("immediately:") and len(detail) <= 48 and "SECRET" not in detail
    assert subscription_binding("period_end", "") == "period_end:none"
    assert subscription_binding("period_end", "sub_a") != subscription_binding("period_end", "sub_b")
    assert IN_PROGRESS_SECONDS > max(deadlines.CLOSURE_DEADLINE_SECONDS, deadlines.RECONCILE_DEADLINE_SECONDS,
                                     deadlines.SUBSCRIPTION_CHANGE_DEADLINE_SECONDS)


def test_a_failed_audit_append_is_reported_not_hidden(world, monkeypatch):
    real = admin_audit.append

    def flaky(session, **row):
        if row["phase"] == "outcome":
            raise RuntimeError("disk full")
        return real(session, **row)
    monkeypatch.setattr(admin_audit, "append", flaky)
    body = post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": op()}).json()
    assert (body["outcome"], body["audit_recorded"]) == ("subscription_reconciled", False)


def test_closure_requests_go_through_the_v1_operator_only_when_configured(world):
    url = f"/accounts/{world.paying}/request-closure"
    assert set(CLOSURE_REASONS) == set(__import__("v1_account_support").REASONS)
    unconfigured = world.build(operator=None)
    reply = post(world, url, {"operation_id": op(), "reason": "customer_request"}, client=unconfigured)
    assert reply.status_code == 503 and reply.json() == {"error": "not_configured"}
    assert post(world, url, {"operation_id": op(), "reason": "because"}).status_code == 422
    operation = op()
    body = post(world, url, {"operation_id": operation, "reason": "customer_request"}).json()
    assert (body["outcome"], body["completed"], body["detail"]) == ("requested", True, "customer_request")
    assert world.operator.calls == [("request_deletion", uuid.UUID(operation), world.paying)]
    assert world.operator.disposed == 1
    world.operator.outcome = "billing_resolution_required"
    blocked = post(world, url, {"operation_id": op(), "reason": "customer_request"}).json()
    assert (blocked["outcome"], blocked["completed"]) == ("billing_resolution_required", False)
    world.operator.fail = True
    unknown = post(world, url, {"operation_id": op(), "reason": "customer_request"}).json()
    assert (unknown["outcome"], unknown["completed"]) == ("outcome_unknown", False)
    world.operator.fail, world.operator.outcome = False, "surprise"
    assert post(world, url, {"operation_id": op(), "reason": "customer_request"}).json()["outcome"] == "outcome_unknown"


def test_a_closure_request_refreshes_billing_from_stripe_first(world, monkeypatch):
    """Regression: the administration closure judged stored billing state without the pre-closure refresh
    the customer route and the CLI do (a customer who resumed in the Portal, a webhook still pending)."""
    order = []
    real_operate = FakeOperator.operate

    def operate(self, action, **kwargs):
        order.append(("operate", list(world.service.calls)))
        return real_operate(self, action, **kwargs)
    monkeypatch.setattr(FakeOperator, "operate", operate)
    body = post(world, f"/accounts/{world.paying}/request-closure",
                {"operation_id": op(), "reason": "customer_request"}).json()
    assert (body["billing_refresh"], body["outcome"]) == ("subscription_reconciled", "requested")
    assert order == [("operate", [("reconcile", world.paying)])]


@pytest.mark.parametrize("failure,code", [
    (BillingProviderError(), "provider_unavailable"),
    (billing_service.ReconciliationBusy(), "busy"),
    (RuntimeError("boom"), "failed"),
])
def test_a_failed_refresh_never_bypasses_the_closure_guard(world, failure, code):
    world.service.reconcile_result = failure
    body = post(world, f"/accounts/{world.paying}/request-closure",
                {"operation_id": op(), "reason": "customer_request"}).json()
    assert body["billing_refresh"] == code
    assert (body["outcome"], body["completed"]) == ("billing_unavailable", False)
    assert world.operator.calls == [] and world.operator.disposed == 1


def test_a_refresh_that_raises_does_not_reach_the_authority(world, monkeypatch):
    def explode(*args):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(BillingActions, "confirmed_closure", explode)
    body = post(world, f"/accounts/{world.paying}/request-closure",
                {"operation_id": op(), "reason": "customer_request"}).json()
    assert (body["billing_refresh"], body["outcome"], body["completed"]) == (
        "outcome_unknown", "outcome_unknown", False)
    assert world.operator.calls == []


def test_without_billing_an_account_stripe_may_know_is_never_closed(world):
    """Regression (closure bypass): without a Stripe adapter the owner API closed any account on the database
    guard alone, which judges only the linked subscription (a customer with an amount owed, another live
    subscription or a payment in flight was closed). Any billing evidence now refuses, nothing is called."""
    client = world.build(billing=None)
    with world.factory() as session, session.begin():
        checkout_only = _user(session, "checkout-only@example.test")
        session.add(AccountBilling(user_id=checkout_only, checkout_attempt_id=uuid.uuid4(),
                                   checkout_attempt_created_at=NOW))
        customer_only = _user(session, "customer-only@example.test")
        session.add(AccountBilling(user_id=customer_only, stripe_customer_id="cus_ONLY"))
    for account in (world.paying, world.past_due, world.unpaid_access, checkout_only, customer_only):
        body = post(world, f"/accounts/{account}/request-closure",
                    {"operation_id": op(), "reason": "customer_request"}, client=client).json()
        assert (body["billing_refresh"], body["outcome"], body["completed"]) == (
            "billing_unavailable", "billing_unavailable", False)
    assert world.operator.calls == [] and world.service.calls == []


def test_without_billing_an_account_with_no_billing_evidence_still_closes(world):
    client = world.build(billing=None)
    with world.factory() as session, session.begin():
        empty_row = _user(session, "empty-row@example.test")
        session.add(AccountBilling(user_id=empty_row))      # A row naming nothing Stripe knows.
    for account in (world.manual, empty_row):
        operation = op()
        body = post(world, f"/accounts/{account}/request-closure",
                    {"operation_id": operation, "reason": "customer_request"}, client=client).json()
        assert (body["billing_refresh"], body["outcome"], body["completed"]) == (
            "no_billing_evidence", "requested", True)
        assert world.operator.calls[-1] == ("request_deletion", uuid.UUID(operation), account)
    assert world.service.calls == []


@pytest.mark.parametrize("code", sorted(billing_service.CLOSURE_RESOLUTION_CODES))
def test_a_customer_obligation_is_billing_resolution_required(world, code):
    """The customer-wide obligations (A3) are a 409-class refusal, as on the customer route and in the
    support tool; before, the owner API reported them as billing_unavailable."""
    world.service.reconcile_result = billing_service.ReconcileOutcome(code)
    body = post(world, f"/accounts/{world.paying}/request-closure",
                {"operation_id": op(), "reason": "customer_request"}).json()
    assert (body["billing_refresh"], body["outcome"], body["completed"]) == (
        code, "billing_resolution_required", False)
    assert world.operator.calls == []


def test_an_unverifiable_operator_is_refused_before_anything_is_recorded(world):
    from kalillac_accounts.v1_authority import V1AuthorityUnavailable

    def broken():
        raise V1AuthorityUnavailable()
    client = world.build(operator=OperatorActions(broken))
    reply = post(world, f"/accounts/{world.paying}/request-closure", {"operation_id": op(), "reason": "customer_request"},
                 client=client)
    assert reply.status_code == 503 and reply.json() == {"error": "operator_unavailable"}
    assert audit_rows(world) == []


# --- emergency spending ---------------------------------------------------------------------------------


def hold_change(world, action, *, revision=None, operation=None):
    if revision is None:
        revision = world.client.get(P + "/spending-hold", headers=AUTH).json()["revision"]
    return post(world, f"/spending-hold/{action}", {"operation_id": operation or op(),
                                                    "expected_revision": revision})


def test_the_spending_hold_pauses_and_resumes_with_an_audit(world):
    paused = hold_change(world, "pause").json()
    assert (paused["outcome"], paused["completed"]) == ("paused", True)
    assert world.client.get(P + "/spending-hold", headers=AUTH).json()["paused"] is True
    assert hold_change(world, "pause").json()["outcome"] == "unchanged"
    assert hold_change(world, "resume").json()["outcome"] == "resumed"
    assert world.client.get(P + "/finance", headers=AUTH).json()["spending_hold"]["paused"] is False
    assert [r.outcome for r in audit_rows(world) if r.phase == "outcome"] == ["paused", "unchanged", "resumed"]


def serving_document(financial="enforced", ceilings="enforced", written=None, **changes):
    """/ops/v1/spending as the loopback ops API serves it: the serving process's own published controls."""
    document = {"checked_at": "2026-12-02T12:00:00Z", "report_age_seconds": 5, "report_stale": False,
                "evidence": "current", "written_at": written or "2026-12-02T11:59:50Z", "release": "b" * 40,
                "deployment": "prod-1", "financial_safeguards": financial, "provider_attempt_ceilings": ceilings,
                "account_attempt_limits": ceilings}
    document.update(changes)
    return document


def test_the_hold_status_separates_request_admissions_and_outstanding_work_and_never_claims_a_stop(world, monkeypatch):
    """Correction 9: a paused hold blocks new admissions only where Financial Safeguards are on; admitted
    reservations may still spend; nothing reports that all provider spending stopped. Whether they are on is
    what the SERVING application published, never this server's configuration."""
    import kalillac_admin.app as admin_app
    from kalillac_db.models.finance_ledger import FinanceReservation
    with world.factory() as session, session.begin():
        session.add(FinanceReservation(id=uuid.uuid4(), provider="openai", scope="paid", day=NOW.date(),
                                       month=NOW.date().replace(day=1), reserved_microusd=1500000, state="reserved",
                                       charged_microusd=None, overrun_microusd=0, bound_exceeded=False, basis=None,
                                       created_at=NOW, resolved_at=None, account_id=None))
    published, calls = [serving_document()], []

    def fetch(url, token):
        calls.append((url, token))
        return 200, published[0]
    client = ops_client(world, fetch)
    OPS = {**AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN}
    monkeypatch.setattr(admin_app, "financial_limits", lambda: (None, "on"))
    control = client.get(P + "/spending-hold", headers=OPS).json()["control"]
    assert calls == [("http://127.0.0.1:8071/ops/v1/spending", OPS_TOKEN)]
    assert (control["state"], control["hold"], control["new_admissions"]) == ("open", "not_requested",
                                                                               "admitted_within_limits")
    assert control["serving_evidence"]["release"] == "b" * 40 and control["provider_attempt_ceilings"] == "enforced"
    assert hold_change(world, "pause").json()["outcome"] == "paused"
    body = client.get(P + "/spending-hold", headers=OPS).json()
    control = body["control"]
    assert body["paused"] is True and isinstance(body["revision"], int)
    assert control["state"] == "admissions_blocked_operations_outstanding" and control["new_admissions"] == "blocked"
    assert control["outstanding"]["count"] == 1 and control["outstanding"]["microusd"] == 1500000
    assert control["provider_spending_stopped"] == "not_established"
    published[0] = serving_document(financial="off")
    control = client.get(P + "/spending-hold", headers=OPS).json()["control"]
    assert (control["state"], control["new_admissions"]) == ("hold_requested_not_enforced", "not_controlled")
    assert (control["admin_configuration"], control["admin_configuration_agrees"]) == ("on", False)
    published[0] = serving_document(financial="off", ceilings="off")
    control = client.get(P + "/spending-hold", headers=OPS).json()["control"]
    assert (control["state"], control["provider_attempt_ceilings"]) == ("hold_requested_not_enforced", "off")
    finance = client.get(P + "/finance", headers=OPS).json()
    assert finance["spending_control"]["provider_spending_stopped"] == "not_established"
    assert finance["spending_control"]["protection"] == "disabled"


@pytest.mark.parametrize("fetch_result, reason", [
    ((200, serving_document(written="2026-12-02T11:44:59Z")), "serving_evidence_stale"),
    ((200, serving_document(report_stale=True)), "ops_report_stale"),
    ((200, serving_document(evidence="absent")), "serving_evidence_absent"),
    ((200, serving_document(evidence="not_published")), "serving_evidence_not_published"),
    ((200, serving_document(release=None)), "serving_identity_missing"),
    ((200, serving_document(ceilings="off", account_attempt_limits="off")), "serving_evidence_contradictory"),
    ((200, serving_document(financial="yes")), "serving_evidence_invalid"),
    ((401, {"error": "unauthorized"}), "ops_token_refused"),
    ((503, {"error": "no_report_yet"}), "ops_unavailable"),
    ((200, ["not", "a", "document"]), "ops_unavailable"),
    (OSError("refused"), "ops_unreachable"),
])
def test_unverifiable_serving_evidence_makes_protection_unknown_even_where_this_server_says_on(
        world, monkeypatch, fetch_result, reason):
    import kalillac_admin.app as admin_app
    monkeypatch.setattr(admin_app, "financial_limits", lambda: (None, "on"))

    def fetch(url, token):
        if isinstance(fetch_result, Exception):
            raise fetch_result
        return fetch_result
    client = ops_client(world, fetch)
    for path, key in (("/spending-hold", "control"), ("/finance", "spending_control")):
        response = client.get(P + path, headers={**AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN})
        assert response.status_code == 200
        control = response.json()[key]
        assert (control["state"], control["protection"], control["provider_attempt_ceilings"]) == (
            "unknown", "unknown", "unknown"), path
        assert control["serving_evidence"] == {"status": "unknown", "reason": reason}, path


def test_without_ops_or_an_ops_token_protection_is_unknown_and_nothing_is_fetched(world, monkeypatch):
    import kalillac_admin.app as admin_app
    monkeypatch.setattr(admin_app, "financial_limits", lambda: (None, "on"))
    never = lambda url, token: pytest.fail("fetched")  # noqa: E731
    cases = ((world.build(ops_fetch=never), {"X-Kalillac-Ops-Token": OPS_TOKEN}, "ops_not_configured"),
             (ops_client(world, never), {}, "ops_token_not_supplied"),
             (ops_client(world, never), {"X-Kalillac-Ops-Token": "short"}, "ops_token_invalid"))
    for client, extra, reason in cases:
        control = client.get(P + "/spending-hold", headers={**AUTH, **extra}).json()["control"]
        assert (control["state"], control["protection"]) == ("unknown", "unknown")
        assert control["serving_evidence"]["reason"] == reason
        assert control["admin_configuration"] == "on"


def test_the_dashboard_never_claims_that_provider_spending_stopped():
    script = (DASHBOARD / "app.js").read_text(encoding="utf-8")
    page = (DASHBOARD / "index.html").read_text(encoding="utf-8")
    assert "provider spending stopped)" not in script and "Pause ALL provider spending" not in script
    assert "Pause all provider spending" not in page and 'id="hold-detail"' in page
    for state in ("protection_disabled", "hold_requested_not_enforced", "open", "admissions_blocked",
                  "admissions_blocked_operations_outstanding", "admissions_blocked_outstanding_unknown", "unknown"):
        assert state + ":" in script, state
    assert '"All provider spending stopped", "not established by this view"' in script
    assert "Provider attempt ceilings (separate control, not the hold)" in script
    assert 'request("/spending-hold", { ops: true })' in script


def test_an_interrupted_hold_transition_rolls_back_with_its_audit(world, monkeypatch):
    from kalillac_db.repositories import admin_audit

    assert hold_change(world, "pause").json()["outcome"] == "paused"
    revision = world.client.get(P + "/spending-hold", headers=AUTH).json()["revision"]
    operation = op()
    original = admin_audit.append

    def interrupted(session, **row):
        if row["phase"] == "outcome" and str(row["operation_id"]) == operation:
            raise RuntimeError("synthetic crash after the hold write")
        return original(session, **row)

    monkeypatch.setattr(admin_audit, "append", interrupted)
    assert hold_change(world, "resume", revision=revision, operation=operation).status_code == 503
    assert world.client.get(P + "/spending-hold", headers=AUTH).json()["paused"] is True
    assert all(str(row.operation_id) != operation for row in audit_rows(world))
    assert hold_change(world, "pause").json()["outcome"] == "unchanged"
    monkeypatch.setattr(admin_audit, "append", original)
    stale = hold_change(world, "resume", revision=revision, operation=operation).json()
    assert (stale["outcome"], stale["completed"]) == ("hold_revision_changed", False)
    replay = hold_change(world, "resume", revision=revision, operation=operation).json()
    assert replay["outcome"] == "hold_revision_changed" and replay["replayed"] is True
    assert world.client.get(P + "/spending-hold", headers=AUTH).json()["paused"] is True


def test_hold_function_permission_refusal_rolls_back_the_audit(world, monkeypatch):
    from kalillac_db.repositories import finance_spending_hold

    class Denied(Exception):
        orig = SimpleNamespace(sqlstate="42501")

    def deny(session, paused, revision, now):
        raise Denied()

    monkeypatch.setattr(finance_spending_hold, "change_at_revision", deny)
    reply = hold_change(world, "pause")
    assert reply.status_code == 503 and reply.json() == {"error": "not_permitted_for_database_role"}
    assert audit_rows(world) == []
    assert world.client.get(P + "/spending-hold", headers=AUTH).json()["paused"] is False


# --- the audit -----------------------------------------------------------------------------------------


def test_the_audit_lists_and_never_holds_text_or_secrets(world):
    post(world, f"/support-requests/{world.request}/notes", {"operation_id": op(), "note": "SECRET NOTE TEXT"})
    post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": op()})
    assert hold_change(world, "pause").json()["outcome"] == "paused"
    listing = world.client.get(P + "/audit-events?limit=2", headers=AUTH).json()
    assert len(listing["items"]) == 2 and listing["next_cursor"]
    rest = world.client.get(P + f"/audit-events?limit=50&cursor={listing['next_cursor']}", headers=AUTH).json()
    assert len(listing["items"]) + len(rest["items"]) == 6
    only = world.client.get(P + "/audit-events?action=account_reconcile", headers=AUTH).json()["items"]
    assert {i["action"] for i in only} == {"account_reconcile"}
    assert world.client.get(P + "/audit-events?action=drop_table", headers=AUTH).status_code == 422
    text = str(listing) + str(rest)
    for secret in ("SECRET NOTE TEXT", SECRET_EMAIL, TOKEN, DIGEST, "cus_", "sub_"):
        assert secret not in text


# --- privacy boundary -----------------------------------------------------------------------------------

PRIVATE_MODULES = ("kalillac_db.models.conversation", "kalillac_db.models.message", "kalillac_db.models.space",
                   "kalillac_db.models.space_file", "kalillac_spaces", "kalillac_files")
PRIVATE_NAMES = {"Conversation", "Message", "Space", "SpaceMessageFile", "SpaceFileOperation"}
PRIVATE_TABLES = re.compile(r"\b(conversations|messages|spaces|space_files|space_message_files|"
                            r"space_file_operations|instructions)\b", re.IGNORECASE)
PACKAGE_FILES = sorted([*(CANDIDATE / "kalillac_admin").rglob("*.py"), *(CANDIDATE / "kalillac_support").rglob("*.py"),
                        CANDIDATE / "kalillac_db" / "repositories" / "support_requests.py",
                        CANDIDATE / "kalillac_db" / "repositories" / "admin_audit.py",
                        CANDIDATE / "kalillac_db" / "models" / "support_request.py",
                        CANDIDATE / "kalillac_db" / "models" / "admin_audit_event.py",
                        CANDIDATE / "tools" / "owner_admin_server.py"])


def _docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=lambda p: p.name)
def test_no_administration_or_support_module_can_reach_private_conversations(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith(PRIVATE_MODULES) and not module.endswith(
                (".conversation", ".message", ".space", ".space_file")), (path, module)
            assert not {alias.name for alias in node.names} & PRIVATE_NAMES, (path, module)
        elif isinstance(node, ast.Import):
            assert not any(alias.name.startswith(PRIVATE_MODULES) for alias in node.names), path
        elif isinstance(node, (ast.Name, ast.Attribute)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            assert name not in PRIVATE_NAMES, (path, name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            assert not PRIVATE_TABLES.search(node.value), (path, node.value)


def test_no_administration_route_executes_sql_on_private_tables(world):
    statements = []

    @event.listens_for(world.engine, "before_cursor_execute")
    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    for path in ("/health", "/overview", "/subscriptions/summary", "/subscriptions", f"/accounts/{world.paying}",
                 "/closures", "/finance", "/revenue", "/anomalies", "/spending-hold", "/billing-cases",
                 f"/billing-cases/{world.case}", "/support-requests", f"/support-requests/{world.request}",
                 "/audit-events"):
        assert world.client.get(P + path, headers=AUTH).status_code == 200, path
    post(world, f"/accounts/{world.paying}/reconcile", {"operation_id": op()})
    post(world, f"/support-requests/{world.request}/notes", {"operation_id": op(), "note": "n"})
    assert statements
    for statement in statements:
        assert not PRIVATE_TABLES.search(statement), statement


def test_the_public_application_never_imports_the_administration_package():
    source = (CANDIDATE / "app_fastapi_candidate.py").read_text(encoding="utf-8")
    assert "kalillac_admin" not in source and "owner_admin" not in source
    assert source.count("KALILLAC_SUPPORT_ENABLED") >= 1 and "build_support_router" in source


def test_owner_report_still_reports_counts_only_with_support(world):
    import owner_report
    out = io.StringIO()
    assert owner_report.run(["report", "--json"], factory=world.factory, clock=lambda: NOW, out=out) == 0
    text = out.getvalue()
    assert '"support"' in text and "someone@example.test" not in text and "Refund question" not in text


def test_support_note_replay_is_bound_to_the_private_payload(world):
    route = f"/support-requests/{world.request}/notes"
    operation = op()
    payload = {"operation_id": operation, "note": "First private note"}
    first = post(world, route, payload).json()
    same = post(world, route, payload).json()
    assert first["outcome"] == "added" and not first["replayed"]
    assert same["outcome"] == "added" and same["replayed"]
    changed = post(world, route, {**payload, "note": "Second private note"})
    assert changed.status_code == 409 and changed.json() == {"error": "operation_id_reused"}
    different_payload = post(world, route, {**payload, "note": " First private note "})
    assert different_payload.status_code == 409 and different_payload.json() == {"error": "operation_id_reused"}
    detail = world.client.get(P + f"/support-requests/{world.request}", headers=AUTH).json()
    assert [note["note"] for note in detail["internal_notes"]] == ["First private note"]
    events = world.client.get(P + "/audit-events", headers=AUTH).json()["items"]
    assert len(events) == 2 and all(event["detail"] is None for event in events)


# --- the private dashboard, the revenue estimate and the monitoring pass-through ---------------------------

DASHBOARD = CANDIDATE / "kalillac_admin" / "dashboard"


@pytest.mark.parametrize("path,media", [("/admin/dashboard", "text/html"), ("/admin/dashboard/app.js", "text/javascript"),
                                        ("/admin/dashboard/app.css", "text/css")])
def test_the_dashboard_files_load_without_a_token_under_a_strict_policy(world, path, media):
    response = world.client.get(path)
    assert response.status_code == 200 and response.headers["content-type"].startswith(media)
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "script-src 'self'" in policy and "connect-src 'self'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy and "frame-ancestors 'none'" in policy
    assert response.headers["cache-control"] == "no-store" and response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_the_dashboard_files_still_require_an_allowed_host_and_are_read_only(world):
    assert world.client.get("/admin/dashboard", headers={"Host": "evil.example"}).status_code == 400
    assert world.client.post("/admin/dashboard", content=b"x").status_code == 405
    # Nothing else under /admin is open: every data route still needs the token.
    assert world.client.get("/admin/dashboard/other.js").status_code == 401
    for path in ("/revenue", "/finance", "/operations/health", "/overview"):
        assert world.client.get(P + path).status_code == 401, path


def test_the_dashboard_holds_no_data_and_writes_no_markup():
    script = (DASHBOARD / "app.js").read_text(encoding="utf-8")
    page = (DASHBOARD / "index.html").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function(",
                      "localStorage", "sessionStorage", "document.cookie", "indexedDB", "http://", "https://"):
        assert forbidden not in script, forbidden
    assert "<script>" not in page and "style=" not in page and " on" + "click" not in page
    assert re.findall(r'<script[^>]*src="([^"]+)"', page) == ["/admin/dashboard/app.js"]
    assert 'var API = "/admin/v1";' in script
    for text in (script, page):
        assert not PRIVATE_TABLES.search(text)


def test_revenue_is_an_estimate_from_subscriptions_and_the_ledger(world):
    body = world.client.get(P + "/revenue", headers=AUTH).json()
    assert body["basis"] == "estimate" and body["authoritative"] == {"revenue": "stripe_dashboard",
                                                                     "provider_cost": "provider_invoices"}
    assert body["estimated_from"] == {"revenue": "active_subscriptions_x_configured_price",
                                      "provider_cost": "finance_ledger_configured_prices"}
    assert body["price_configured"] is False and body["estimated_monthly_revenue_usd"] is None
    assert body["subscriptions"]["active"] >= 1
    priced = world.build(settings=AdminSettings(token_sha256=bytes.fromhex(DIGEST), actor="owner-test",
                                                plan_price_cents=2000))
    found = priced.get(P + "/revenue", headers=AUTH).json()
    assert found["estimated_monthly_revenue_usd"] == f"{found['subscriptions']['active'] * 20}.00"
    assert SECRET_EMAIL not in priced.get(P + "/revenue", headers=AUTH).text


OPS_TOKEN = "ops-token-" + "x" * 30


def ops_client(world, fetch):
    settings = AdminSettings(token_sha256=bytes.fromhex(DIGEST), actor="owner-test", ops_url="http://127.0.0.1:8071")
    return world.build(settings=settings, ops_fetch=fetch)


def test_operations_forward_the_owners_ops_token_to_the_loopback_ops_api(world):
    calls = []

    def fetch(url, token):
        calls.append((url, token))
        return 200, {"status": "ok", "code": "volumes_encrypted", "facts": {"encrypted": ["database"]}}
    client = ops_client(world, fetch)
    response = client.get(P + "/operations/encryption", headers={**AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN})
    assert response.status_code == 200 and response.json()["document"]["code"] == "volumes_encrypted"
    assert calls == [("http://127.0.0.1:8071/ops/v1/encryption", OPS_TOKEN)]


@pytest.mark.parametrize("fetch_result,status,code", [
    ((401, {"error": "unauthorized"}), 502, "ops_token_refused"),
    ((503, {"error": "not_collected"}), 502, "ops_unavailable"),
    ((200, ["not", "a", "document"]), 502, "ops_unavailable"),
    ((200, None), 502, "ops_unavailable"),
    (OSError("refused"), 503, "ops_unreachable"),
])
def test_an_ops_failure_is_reported_never_turned_into_a_status(world, fetch_result, status, code):
    def fetch(url, token):
        if isinstance(fetch_result, Exception):
            raise fetch_result
        return fetch_result
    response = ops_client(world, fetch).get(P + "/operations/backup",
                                            headers={**AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN})
    assert (response.status_code, response.json()) == (status, {"error": code})


def test_operations_refuse_without_configuration_token_or_a_known_document(world):
    never = lambda url, token: pytest.fail("fetched")  # noqa: E731
    assert world.build(ops_fetch=never).get(P + "/operations/health", headers={
        **AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN}).json() == {"error": "ops_not_configured"}
    client = ops_client(world, never)
    assert client.get(P + "/operations/health", headers=AUTH).json() == {"error": "ops_token_required"}
    assert client.get(P + "/operations/health", headers={**AUTH, "X-Kalillac-Ops-Token": "short"}).status_code == 400
    for name in ("events", "finance", "admin-actions", "..%2Fhealth", "provider-cost"):
        assert client.get(P + "/operations/" + name, headers={
            **AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN}).status_code == 404, name
    assert client.get(P + "/operations/health?limit=5", headers={
        **AUTH, "X-Kalillac-Ops-Token": OPS_TOKEN}).status_code == 400

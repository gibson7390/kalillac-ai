"""The customer's response allowance and the provider expense are separate ledgers (item 6).

The real /api/chat runs a signed-in account's request with its daily response allowance (UsageQuota),
provider controls and Financial Safeguards on, through the application's own OpenAI seam (reasoning
mode -> service-tier pin -> protect -> observe -> the attempt function). Only the bounded transport's
single POST (_post_openai_bounded) is replaced, by a local terminal that marks dispatch exactly as the
transport does and then answers or fails. Verified: a successful response uses exactly one response from
the allowance and is charged its actual cost; a provider error, a lost connection after dispatch or a
timeout uses none of the allowance while its provider expense stays charged at the full reservation in
the financial ledger (and in the account's exposure); a request refused before dispatch (spending hold)
uses neither. Nothing leaves the process.
"""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app_fastapi_candidate as app
import finance_test_support as f
from kalillac_db.models import AccountUsageDaily, AccountUsageSlot, FinanceAccountBucket, FinanceReservation
from kalillac_routing import provider_controls, provider_usage
from kalillac_routing.provider_limits import ControlConfig, ProviderLimit
from test_usage_enforcement import MESSAGE, REPLY, SETTINGS, TOKEN, foundation, install_budget  # noqa: F401

# The application's own functions, captured before the shared fixture replaces them with fakes.
REAL_INVOKE_LLM = app.invoke_llm
REAL_OPENAI_SEAM = app._post_openai_for_attempt


@pytest.fixture
def financial(foundation, monkeypatch):
    install_budget(monkeypatch, True)
    monkeypatch.setattr(app, "V31_NATIVE_TOOL_ROUTING", False)
    monkeypatch.setattr(app, "invoke_llm", REAL_INVOKE_LLM)
    monkeypatch.setattr(app, "_post_openai_for_attempt", REAL_OPENAI_SEAM)
    monkeypatch.setattr(app, "OPENAI_API_KEY", "synthetic-key")
    monkeypatch.setattr(app, "OPENAI_MODEL", f.PAYLOAD["model"])
    config = f.finance_config()
    service = provider_controls.ProviderControls(
        ControlConfig({p: ProviderLimit(1000, 1000, 86_400) for p in ("openai", "brave", "tavily")}),
        session_factory=lambda: foundation["factory"], clock=lambda: foundation["now"], finance=config)
    monkeypatch.setattr(provider_controls, "SERVICE", service)
    state = {"behavior": "ok", "sent": 0}

    def bounded(payload, budget, timeout, request_selected):
        provider_usage.dispatched()                      # What the bounded transport does before sending.
        state["sent"] += 1
        behavior = state["behavior"]
        if behavior == "provider_error":
            raise RuntimeError("synthetic provider failure after dispatch")
        if behavior == "connection_lost":
            raise ConnectionResetError("synthetic: outcome unknown")
        if behavior == "timeout":
            raise app.RequestDeadlineExceeded()
        return {"status": "completed", "model": payload["model"], "service_tier": "default",
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": REPLY}]}],
                "usage": {"input_tokens": 900, "output_tokens": 40, "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}}}
    monkeypatch.setattr(app, "_post_openai_bounded", bounded)
    foundation.update(state=state, service=service, config=config)
    return foundation


def chat():
    with TestClient(app.api) as client:
        return client.post("/api/chat", json={"message": MESSAGE},
                           headers={"Cookie": SETTINGS.cookie_name + "=" + TOKEN})


def used(data):
    with data["factory"]() as session:
        row = session.scalar(select(AccountUsageDaily).where(AccountUsageDaily.user_id == data["user_id"]))
        return 0 if row is None else row.successful_chats


def settled_slots(data):
    """Wait for the asynchronous cleanup of a failed request; returns the slot states."""
    deadline = time.monotonic() + 30  # Generous: the cleanup is asynchronous and suites run under load.
    while time.monotonic() < deadline:
        with data["factory"]() as session:
            states = list(session.scalars(select(AccountUsageSlot.state)))
        if "pending" not in states:
            return states
        time.sleep(0.02)
    pytest.fail("the allowance reservation was never resolved")


def charges(data):
    """The ledger rows once none is still open: a failed request's lease may resolve after the response."""
    deadline = time.monotonic() + 30
    while True:
        with data["factory"]() as session:
            rows = [(r.state, r.basis, r.charged_microusd, r.reserved_microusd, r.account_id)
                    for r in session.scalars(select(FinanceReservation).order_by(FinanceReservation.created_at))]
        if all(row[0] != "reserved" for row in rows) or time.monotonic() >= deadline:
            return rows
        time.sleep(0.02)


def account_exposure(data):
    with data["factory"]() as session:
        row = session.scalar(select(FinanceAccountBucket).where(
            FinanceAccountBucket.account_id == data["user_id"], FinanceAccountBucket.period_kind == "day"))
        return 0 if row is None else row.reserved_microusd + row.settled_microusd


@pytest.mark.parametrize("behavior, status, code", [
    ("provider_error", 503, "model_provider_unavailable"),
    ("connection_lost", 503, "model_provider_unavailable"),
    ("timeout", 504, "request_timeout"),
])
def test_a_failed_response_uses_no_allowance_but_its_expense_stays_charged(financial, behavior, status, code):
    data = financial
    data["state"]["behavior"] = behavior
    response = chat()
    assert (response.status_code, response.json()) == (status, {"error": code})
    assert data["state"]["sent"] == 1                                  # The provider was reached...
    assert settled_slots(data) == ["released"] and used(data) == 0     # ...the customer was not charged...
    [(state, basis, charged, reserved, account)] = charges(data)       # ...Kalillac's expense was.
    assert (state, basis, charged) == ("settled", "unknown", reserved) and account == data["user_id"]
    assert account_exposure(data) == reserved
    # The allowance is still whole: the next, successful, response uses exactly one.
    data["state"]["behavior"] = "ok"
    response = chat()
    assert response.status_code == 200 and response.json()["reply"] == REPLY
    assert used(data) == 1


def test_a_successful_response_uses_exactly_one_and_is_charged_its_actual_cost(financial):
    data = financial
    response = chat()
    assert response.status_code == 200 and response.json()["reply"] == REPLY
    assert used(data) == 1 and data["state"]["sent"] == 1
    [(state, basis, charged, reserved, account)] = charges(data)
    expected = -(-(900 * 125_000 + 40 * 500_000) // 1_000_000)  # Uncached split unreported: dearest input rate.
    assert (state, basis, charged, account) == ("settled", "usage", expected, data["user_id"]) and charged < reserved
    assert account_exposure(data) == charged
    # The daily allowance (1 in the shared fixture) is now used: refused before any provider work.
    response = chat()
    assert (response.status_code, response.json()) == (429, {"error": "daily_limit_reached"})
    assert data["state"]["sent"] == 1 and len(charges(data)) == 1


def test_a_request_refused_before_dispatch_uses_neither(financial):
    from kalillac_db.repositories import finance_spending_hold
    data = financial
    with data["factory"]() as session, session.begin():
        finance_spending_hold.set_paused(session, True, data["now"])
    response = chat()
    assert (response.status_code, response.json()) == (503, {"error": "service_unavailable"})
    assert data["state"]["sent"] == 0 and charges(data) == []
    assert settled_slots(data) == ["released"] and used(data) == 0

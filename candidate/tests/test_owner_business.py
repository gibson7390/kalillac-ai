"""The owner's revenue and margin estimate (kalillac_admin.business): pure arithmetic, labelled an estimate.

    python -m pytest candidate/tests/test_owner_business.py -v
"""
from datetime import datetime, timezone
import hashlib

import pytest

from kalillac_admin import business
from kalillac_admin.auth import AdminConfigError
from kalillac_admin.config import load_admin_settings

DIGEST = hashlib.sha256(b"a strong owner token used only by these tests").hexdigest()
MID_MONTH = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)   # 15 of 31 days elapsed


def ledger(openai=0, brave=0, tavily=0, reserved=0):
    month = {"openai": {"reserved": reserved, "settled": openai, "overrun": 0},
             "brave": {"reserved": 0, "settled": brave, "overrun": 0},
             "tavily": {"reserved": 0, "settled": tavily, "overrun": 0}}
    return {"providers": {"day": month, "month": month}}


def test_revenue_is_active_subscriptions_times_the_configured_price():
    found = business.estimate({"active": 12, "trialing": 3, "past_due": 2, "canceled": 9}, 1, ledger(),
                              2000, MID_MONTH)
    assert found["basis"] == "estimate" and found["authoritative"]["revenue"] == "stripe_dashboard"
    # The ledger is an estimate at configured prices: never named the authority for what providers charged.
    assert found["authoritative"]["provider_cost"] == "provider_invoices"
    assert found["estimated_from"]["provider_cost"] == "finance_ledger_configured_prices"
    assert found["subscriptions"] == {"active": 12, "trialing": 3, "past_due": 2, "cancel_scheduled": 1}
    assert found["estimated_monthly_revenue_usd"] == "240.00" and found["price_per_month_usd"] == "20.00"
    assert "stripe_fees" in found["excludes"] and "refunds" in found["excludes"]


def test_provider_cost_is_the_settled_ledger_projected_over_the_month():
    found = business.estimate({"active": 10}, 0, ledger(openai=15_000_000, brave=1_500_000, reserved=250_000),
                              2000, MID_MONTH)
    cost = found["provider_cost"]
    assert cost["month_to_date_usd"] == "16.50" and cost["in_flight_usd"] == "0.25"
    assert cost["projected_month_usd"] == "34.10"                 # 16.50 x 31 / 15
    assert cost["by_provider_month_to_date_usd"] == {"openai": "15.00", "brave": "1.50", "tavily": "0.00"}
    assert found["estimated_monthly_margin_usd"] == "165.90"      # 200.00 - 34.10


def test_without_a_price_there_is_no_revenue_or_margin_figure():
    found = business.estimate({"active": 10}, 0, ledger(openai=1_000_000), None, MID_MONTH)
    assert found["price_configured"] is False
    assert found["estimated_monthly_revenue_usd"] is None and found["estimated_monthly_margin_usd"] is None
    assert found["provider_cost"]["month_to_date_usd"] == "1.00"


def test_an_unreadable_ledger_is_reported_never_taken_as_zero_cost():
    found = business.estimate({"active": 10}, 0, {"unavailable": "not_readable"}, 2000, MID_MONTH)
    assert found["provider_cost"] == {"unavailable": "not_readable"}
    assert found["estimated_monthly_margin_usd"] is None


def test_the_first_hour_of_a_month_does_not_explode_the_projection():
    start = datetime(2026, 12, 1, 0, 0, 5, tzinfo=timezone.utc)
    found = business.estimate({}, 0, ledger(openai=1_000), 2000, start)
    assert found["provider_cost"]["projected_month_usd"] == "0.74"   # 0.001 x 744 hours


@pytest.mark.parametrize("value,cents", [("20", 2000), ("19.99", 1999), ("0.5", 50), ("9999.99", 999999)])
def test_the_price_setting(value, cents):
    settings = load_admin_settings({"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST, "KALILLAC_ADMIN_PLAN_PRICE_USD": value})
    assert settings.plan_price_cents == cents


@pytest.mark.parametrize("value", ["0", "0.00", "-5", "20.001", "1e3", "$20", "10000", "20,00"])
def test_a_bad_price_is_refused(value):
    with pytest.raises(AdminConfigError):
        load_admin_settings({"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST, "KALILLAC_ADMIN_PLAN_PRICE_USD": value})


@pytest.mark.parametrize("value,ok", [("http://127.0.0.1:8071", True), ("http://[::1]:8071/", True),
                                      ("http://localhost:8071", False), ("https://127.0.0.1:8071", False),
                                      ("http://10.0.0.5:8071", False), ("http://127.0.0.1:8071/ops", False),
                                      ("http://127.0.0.1:99999", False), ("http://user@127.0.0.1:8071", False)])
def test_the_ops_url_must_be_loopback(value, ok):
    environ = {"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST, "KALILLAC_ADMIN_OPS_URL": value}
    if ok:
        assert load_admin_settings(environ).ops_url == value.rstrip("/")
    else:
        with pytest.raises(AdminConfigError):
            load_admin_settings(environ)


def test_both_are_optional():
    settings = load_admin_settings({"KALILLAC_ADMIN_TOKEN_SHA256": DIGEST})
    assert settings.plan_price_cents is None and settings.ops_url is None


# --- the emergency spending control as the owner may rely on it (kalillac_admin.spending) ------------------------
from kalillac_admin import spending  # noqa: E402

PAUSED = {"paused": True, "changed_at": "2026-12-16T00:00:00+00:00", "revision": 4}
OPEN = {"paused": False, "changed_at": None, "revision": 0}
NONE_OUTSTANDING = {"count": 0, "microusd": 0, "oldest": None}
TWO_OUTSTANDING = {"count": 2, "microusd": 1500000, "oldest": "2026-12-15T23:59:00+00:00"}


RELEASE = "a" * 40
WRITTEN = "2026-12-16T00:00:00Z"


def ops_doc(financial="enforced", ceilings="enforced", accounts="enforced", **changes):
    """An /ops/v1/spending document as the ops API serves it (kalillac_ops.api.spending_document)."""
    document = {"checked_at": WRITTEN, "report_age_seconds": 10, "report_stale": False, "evidence": "current",
                "written_at": WRITTEN, "release": RELEASE, "deployment": "prod-1", "financial_safeguards": financial,
                "provider_attempt_ceilings": ceilings, "account_attempt_limits": accounts}
    document.update(changes)
    return {k: v for k, v in document.items() if v is not ...}


def serving(protection):
    """Verified serving evidence for "on"/"off"; unverifiable evidence for anything else."""
    if protection == "on":
        return spending.serving_evidence(ops_doc(), MID_MONTH)
    if protection == "off":
        return spending.serving_evidence(ops_doc(financial="off"), MID_MONTH)
    return spending.unverified("ops_unreachable")


@pytest.mark.parametrize("hold, protection, outstanding, state, admissions", [
    (OPEN, "off", NONE_OUTSTANDING, "protection_disabled", "not_controlled"),
    (PAUSED, "off", NONE_OUTSTANDING, "hold_requested_not_enforced", "not_controlled"),
    (OPEN, "on", TWO_OUTSTANDING, "open", "admitted_within_limits"),
    (PAUSED, "on", NONE_OUTSTANDING, "admissions_blocked", "blocked"),
    (PAUSED, "on", TWO_OUTSTANDING, "admissions_blocked_operations_outstanding", "blocked"),
    (PAUSED, "on", {"unavailable": "not_readable"}, "admissions_blocked_outstanding_unknown", "blocked"),
    (PAUSED, "on", None, "admissions_blocked_outstanding_unknown", "blocked"),
    ({"unavailable": "not_readable"}, "on", NONE_OUTSTANDING, "unknown", "unknown"),
    (PAUSED, "invalid", NONE_OUTSTANDING, "unknown", "unknown"),
    ({"paused": "yes"}, "on", NONE_OUTSTANDING, "unknown", "unknown"),
])
def test_the_spending_control_distinguishes_every_state(hold, protection, outstanding, state, admissions):
    found = spending.spending_control(hold, serving(protection), outstanding)
    assert (found["state"], found["new_admissions"]) == (state, admissions)
    assert found["state"] in spending.STATES


@pytest.mark.parametrize("hold", [PAUSED, OPEN, {"unavailable": "x"}])
@pytest.mark.parametrize("protection", ["on", "off", "invalid"])
@pytest.mark.parametrize("outstanding", [NONE_OUTSTANDING, TWO_OUTSTANDING, None])
def test_the_spending_control_never_claims_provider_spending_stopped(hold, protection, outstanding):
    found = spending.spending_control(hold, serving(protection), outstanding)
    assert found["provider_spending_stopped"] == "not_established"
    assert "stopped" not in found["summary"].lower()


def test_outstanding_operations_are_reported_with_their_count_and_amount():
    found = spending.spending_control(PAUSED, serving("on"), TWO_OUTSTANDING)
    assert found["outstanding"] == TWO_OUTSTANDING and "2 previously admitted" in found["summary"]
    assert spending.spending_control(PAUSED, serving("on"), {"count": -1, "microusd": 0})["outstanding"] == "unknown"


def test_a_hold_requested_with_protection_off_is_said_not_to_block_anything():
    found = spending.spending_control(PAUSED, serving("off"), NONE_OUTSTANDING)
    assert found["hold"] == "requested" and found["protection"] == "disabled"
    assert "NOT blocked" in found["summary"]


# --- effective protection comes from the serving process's own evidence, never this server's configuration ---


@pytest.mark.parametrize("own", ["on", "off", "invalid", None])
def test_the_admin_servers_own_configuration_never_establishes_protection(own):
    """Negative control: without serving evidence, "on" here is not "enabled"."""
    for reason in ("ops_not_configured", "ops_token_not_supplied", "ops_unreachable", "ops_token_refused"):
        found = spending.spending_control(OPEN, spending.unverified(reason), NONE_OUTSTANDING, own)
        assert (found["state"], found["protection"], found["provider_attempt_ceilings"]) == (
            "unknown", "unknown", "unknown")
        assert found["serving_evidence"] == {"status": "unknown", "reason": reason}
        assert found["admin_configuration"] == own


@pytest.mark.parametrize("document, reason", [
    (ops_doc(report_stale=True), "ops_report_stale"),
    (ops_doc(report_stale=...), "ops_report_stale"),
    (ops_doc(evidence="stale"), "serving_evidence_stale"),
    (ops_doc(evidence="absent"), "serving_evidence_absent"),
    (ops_doc(evidence="not_published"), "serving_evidence_not_published"),
    (ops_doc(evidence="unidentified"), "serving_evidence_unidentified"),
    (ops_doc(evidence="Current; enabled"), "serving_evidence_invalid"),
    (ops_doc(written_at="2026-12-15T23:44:59Z"), "serving_evidence_stale"),          # 901 s before "now"
    (ops_doc(written_at="2026-12-16T00:01:01Z"), "serving_evidence_from_future"),
    (ops_doc(written_at=None), "serving_evidence_invalid"),
    (ops_doc(release=None), "serving_identity_missing"),
    (ops_doc(release="A" * 40), "serving_identity_missing"),
    (ops_doc(deployment=...), "serving_identity_missing"),
    (ops_doc(financial="on"), "serving_evidence_invalid"),
    (ops_doc(financial=True), "serving_evidence_invalid"),
    (ops_doc(ceilings=...), "serving_evidence_invalid"),
    (ops_doc(ceilings="off"), "serving_evidence_contradictory"),
    (ops_doc(financial="off", ceilings="off", accounts="enforced"), "serving_evidence_contradictory"),
    ([], "serving_evidence_invalid"),
    (None, "serving_evidence_invalid"),
])
def test_stale_absent_or_contradictory_serving_evidence_is_unknown_never_enabled(document, reason):
    evidence = spending.serving_evidence(document, MID_MONTH)
    assert evidence == {"status": "unknown", "reason": reason}
    found = spending.spending_control(PAUSED, evidence, NONE_OUTSTANDING, "on")
    assert (found["state"], found["protection"], found["new_admissions"]) == ("unknown", "unknown", "unknown")
    assert found["provider_attempt_ceilings"] == "unknown" and found["admin_configuration_agrees"] is None


def test_current_serving_evidence_names_the_release_and_keeps_ceilings_separate_from_the_hold():
    evidence = spending.serving_evidence(ops_doc(financial="off", accounts="off"), MID_MONTH)
    assert evidence == {"status": "verified", "financial_safeguards": "off", "provider_attempt_ceilings": "enforced",
                        "account_attempt_limits": "off", "release": RELEASE, "deployment": "prod-1",
                        "written_at": WRITTEN, "age_seconds": 0}
    found = spending.spending_control(PAUSED, evidence, NONE_OUTSTANDING, "off")
    # The ceilings are enforced, yet the hold is NOT enforced: the two controls are never merged.
    assert (found["state"], found["protection"], found["provider_attempt_ceilings"]) == (
        "hold_requested_not_enforced", "disabled", "enforced")
    assert found["admin_configuration_agrees"] is True
    on = spending.spending_control(PAUSED, serving("on"), NONE_OUTSTANDING, "on")
    off_ceilings = spending.spending_control(PAUSED, spending.serving_evidence(
        ops_doc(financial="off", ceilings="off", accounts="off"), MID_MONTH), NONE_OUTSTANDING, "off")
    assert on["provider_attempt_ceilings"] == "enforced" and off_ceilings["provider_attempt_ceilings"] == "off"
    assert off_ceilings["state"] == "hold_requested_not_enforced"


def test_the_serving_application_decides_when_this_servers_configuration_disagrees():
    found = spending.spending_control(PAUSED, serving("off"), NONE_OUTSTANDING, "on")
    assert (found["state"], found["protection"], found["admin_configuration_agrees"]) == (
        "hold_requested_not_enforced", "disabled", False)
    assert "differs from the serving application's" in found["summary"]
    found = spending.spending_control(PAUSED, serving("on"), NONE_OUTSTANDING, "off")
    assert (found["state"], found["admin_configuration_agrees"]) == ("admissions_blocked", False)

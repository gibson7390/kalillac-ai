"""Financial spending controls (migration 0031) and the pricing-seam audit, on SQLite.

  * the account ceiling variables are known to the price loader (the confirmed start-up refusal);
  * the pricing seam refuses or over-reserves, never under-reserves: Tavily extraction per URL, absent
    or unknown depths and arguments, OpenAI server-side state, hosted tools, files, other service tiers,
    keyword payloads, and the single-search seam's Tavily bypass;
  * the operator spending hold (emergency stop) and its commands;
  * per-account financial exposure buckets and ceilings;
  * the read API for the operator administration (anomalies, account_exposure) and compare-provider.

Real multi-process PostgreSQL concurrency is in test_finance_spending_controls_postgres.py. Ceilings
are synthetic; prices are the owner-approved values. No network or provider.
"""
from __future__ import annotations

import contextlib
from datetime import date, datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import re
import threading
from types import SimpleNamespace
import uuid

import pytest

import finance_test_support as f
from account_test_db import make_session_factory, make_sqlite_file_engine
from kalillac_finance import config as finance_config_module, cost, pricing
from kalillac_finance.cost import ReservationError
from kalillac_finance.pricing import PricingConfigError

CANDIDATE = Path(__file__).resolve().parents[1]
NOW = datetime(2030, 3, 14, 12, tzinfo=timezone.utc)
DAY, MONTH = NOW.date(), date(2030, 3, 1)
DEFAULT_DAY = (f.BIG, f.BIG * 4 // 10, f.BIG * 4 // 10)
ACCOUNT_NAMES = ("KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD", "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD",
                 "KALILLAC_FINANCE_ACCOUNT_MONTH_FREE_LIMIT_USD", "KALILLAC_FINANCE_ACCOUNT_MONTH_PAID_LIMIT_USD")
MISSING = f.model_response(usage=False)  # Unpriceable: settles at the full reservation.


def account_vars(free_day, paid_day, free_month=None, paid_month=None):
    values = (free_day, paid_day, free_month if free_month is not None else free_day * 31,
              paid_month if paid_month is not None else paid_day * 31)
    return {name: f.usd(value) for name, value in zip(ACCOUNT_NAMES, values)}


def env(accounts=None, day=DEFAULT_DAY):
    values = {**f.OFFICIAL_PRICES, **f.limits_env(day, tuple(v * 31 for v in day))}
    values.update(accounts or {})
    return values


def R():
    return f.openai_reservation(f.finance_config())


def make(tmp_path, finance=None, users=3):
    from kalillac_db.models import Base, User
    from kalillac_routing.provider_controls import ProviderControls
    from kalillac_routing.provider_limits import ControlConfig, ProviderLimit
    engine = make_sqlite_file_engine(str(tmp_path))
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    ids = [uuid.uuid4() for _ in range(users)]
    with factory() as session, session.begin():
        for n, user in enumerate(ids):
            session.add(User(id=user, email=f"synthetic{n}@example.invalid", password_hash="x"))
    clock = {"now": NOW}
    config = ControlConfig({p: ProviderLimit(1000, 1000, 400 * 86400) for p in ("openai", "brave", "tavily")})
    finance = finance if finance is not None else f.finance_config()
    service = ProviderControls(config, session_factory=lambda: factory, clock=lambda: clock["now"], finance=finance)
    return SimpleNamespace(engine=engine, factory=factory, clock=clock, service=service, finance=finance, users=ids)


@pytest.fixture
def ledger(tmp_path):
    data = make(tmp_path)
    yield data
    data.engine.dispose()


def attempt(service, account=None, paid=False, provider="openai", behavior="ok", value=None, payload=None,
            arguments=None, operation="search", on_event=None, signed_in=None, keyword=False):
    """One chat request for `account` (None: anonymous unless signed_in) making one attempt through
    protect(), exactly as the application wraps each seam. Returns (outcome, terminal calls)."""
    from kalillac_accounts.entitlements import PAID
    from kalillac_finance.traffic import issue_paid_entitlement
    from kalillac_routing import provider_controls as pc, provider_usage
    from kalillac_routing.request_budget import RequestBudget, budget_scope
    calls = []

    def terminal(*_args, **_kwargs):
        calls.append("entered")
        if on_event:
            on_event("entered")
        if behavior == "reject":
            raise f.LocalReject()
        provider_usage.dispatched()
        calls.append("dispatched")
        if on_event:
            on_event("dispatched")
        if behavior == "fail":
            raise f.ProviderFailure()
        return value

    # Install the service for this call only when the caller has not: concurrent callers install it once
    # around all their threads (installed()), since swapping a process global per thread races.
    swap = pc.SERVICE is not service
    previous = pc.SERVICE
    if swap:
        pc.SERVICE = service
    state, token = pc.begin_request()
    budget = RequestBudget(duration_seconds=30, max_model_attempts=8, max_search_attempts=8)
    try:
        proof = issue_paid_entitlement(state, PAID) if paid else None
        authenticated = account is not None if signed_in is None else signed_in
        pc.account_status(authenticated, proof, account_id=account)
        with budget_scope(budget):
            try:
                if provider == "openai":
                    guarded = pc.protect(provider_usage.observe_model(terminal), "openai")
                    sent = dict(payload or f.PAYLOAD)
                    guarded(payload=sent) if keyword else guarded(sent)
                elif provider == "brave":
                    pc.protect(provider_usage.observe_single_search(terminal))("brave", {})
                else:
                    pc.protect(provider_usage.observe_tavily(terminal), "tavily")(
                        budget, operation, arguments if arguments is not None else {"search_depth": "basic"})
                outcome = "ok"
            except pc.AccountCostLimitReached as refused:
                assert (refused.status_code, refused.code) == (429, "account_processing_limit_reached")
                outcome = "account_limit"
            except pc.RequestCostCeiling:
                outcome = "request_ceiling"
            except pc.CeilingBusy:
                outcome = "busy"
            except pc.CeilingUnavailable:
                outcome = "unavailable"
            except f.LocalReject:
                outcome = "local_reject"
            except f.ProviderFailure:
                outcome = "provider_failure"
    finally:
        pc.end_request(state, token)
        if swap:
            pc.SERVICE = previous
    return outcome, calls


@contextlib.contextmanager
def installed(service):
    """Install `service` as the process's provider controls for a block of concurrent attempts."""
    from kalillac_routing import provider_controls as pc
    previous = pc.SERVICE
    pc.SERVICE = service
    try:
        yield
    finally:
        pc.SERVICE = previous


def account_buckets(factory):
    from kalillac_db.models import FinanceAccountBucket
    with factory() as session:
        return {(r.account_id, r.period_kind, r.period_start, r.scope): (r.reserved_microusd, r.settled_microusd,
                                                                         r.overrun_microusd)
                for r in session.query(FinanceAccountBucket).all()}


def reservation_accounts(factory):
    from kalillac_db.models import FinanceReservation
    with factory() as session:
        return sorted((str(r.account_id), r.state) for r in session.query(FinanceReservation).all())


def verify(data):
    from kalillac_db.repositories import finance_admin
    with data.factory() as session, session.begin():
        return finance_admin.verify(session)


def admin_tool():
    spec = importlib.util.spec_from_file_location("finance_ledger_admin_controls",
                                                  CANDIDATE / "tools" / "finance_ledger_admin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_tool(tool, data, *argv):
    out = io.StringIO()
    code = tool.run(list(argv), factory=data.factory, out=out)
    return code, out.getvalue()


# --- the confirmed pricing-seam failure: account variables refused at start-up --------------------


def test_account_ceiling_variables_are_known_to_the_price_loader():
    """The regression: with any KALILLAC_FINANCE_ACCOUNT_* variable set, load_pricing refused start-up
    ("Unsupported pricing variable"), because pricing.KNOWN did not include them."""
    values = env(account_vars(100, 200))
    assert pricing.load_pricing(values) is not None
    assert pricing.load_pricing(dict(values, KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS="true")) is not None
    config = finance_config_module.load_financial_config(dict(values, KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS="true"))
    exposure = config.limits.account_exposure
    assert (exposure.free_day, exposure.paid_day, exposure.free_month, exposure.paid_month) == (100, 200, 3100, 6200)
    assert config.limits.account_limit("day", "paid") == 200
    assert set(ACCOUNT_NAMES) | {"KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS"} <= pricing.KNOWN
    # Still refused: a mistyped account variable.
    with pytest.raises(PricingConfigError, match="KALILLAC_FINANCE_ACCOUNT_DAY_FRE_LIMIT_USD"):
        pricing.load_pricing(dict(values, KALILLAC_FINANCE_ACCOUNT_DAY_FRE_LIMIT_USD="1"))


def test_without_account_variables_nothing_changes():
    config = finance_config_module.load_financial_config(env())
    assert config.limits.account_exposure is None
    assert finance_config_module.load_financial_config(dict(env(), KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS="false")
                                                       ).limits.account_exposure is None


@pytest.mark.parametrize("missing", ACCOUNT_NAMES)
def test_any_account_variable_requires_all_four(missing):
    values = env(account_vars(100, 200))
    del values[missing]
    with pytest.raises(PricingConfigError, match=re.escape(missing)):
        finance_config_module.load_financial_config(values)
    with pytest.raises(PricingConfigError, match=re.escape(missing)):
        finance_config_module.load_financial_config(
            {**env(), "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS": "true",
             **{k: v for k, v in account_vars(100, 200).items() if k != missing}})


@pytest.mark.parametrize("values, message", [
    ({"KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS": "true"}, "KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD"),
    ({"KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS": "maybe", **account_vars(100, 200)}, "true or false"),
    (account_vars(DEFAULT_DAY[1] + 1, 200), "account ceiling exceeds its scope ceiling"),
    (account_vars(100, 200, free_month=99), "day ceiling exceeds its month ceiling"),
    ({**account_vars(100, 200), ACCOUNT_NAMES[1]: "1e3"}, ACCOUNT_NAMES[1]),
])
def test_invalid_account_ceilings_are_refused(values, message):
    with pytest.raises(PricingConfigError, match=re.escape(message)):
        finance_config_module.load_financial_config(env(values))


def test_required_account_ceilings_need_financial_safeguards():
    with pytest.raises(PricingConfigError, match="require Financial Safeguards"):
        finance_config_module.load_financial_config({"KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS": "true"})
    # Off and not required: nothing is read beyond the two switches.
    assert finance_config_module.load_financial_config(account_vars(100, 200)) is None


def test_the_application_starts_with_account_ceilings():
    from test_finance_ledger import CEILINGS, COMPLETE, _start
    result = _start({**CEILINGS, **COMPLETE, **account_vars(100, 100, 1000, 1000),
                     "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS": "true"})
    assert result.returncode == 0, result.stderr[-1500:]
    assert result.stdout.strip().splitlines()[-1] == "SERVICE True True"


# --- the pricing seam: refuse or over-reserve, never under-reserve ----------------------------------


def tavily():
    return f.finance_config().prices.tavily


def test_tavily_extraction_is_reserved_per_url():
    t = tavily()
    one = cost.reserve_tavily_request(t, "extract", {"urls": "https://a.example", "extract_depth": "basic"})
    assert one == 8_000
    three = {"urls": ["https://a.example", "https://b.example", "https://c.example"], "extract_depth": "advanced"}
    assert cost.reserve_tavily_request(t, "extract", three) == 3 * 2 * 8_000
    twenty = {"urls": [f"https://{n}.example" for n in range(20)], "extract_depth": "basic"}
    assert cost.reserve_tavily_request(t, "extract", twenty) == 20 * 8_000
    for urls in ([f"https://{n}.example" for n in range(21)], [], "", ["https://a.example", ""], [1], None,
                 ("https://a.example",)):
        with pytest.raises(ReservationError):
            cost.reserve_tavily_request(t, "extract", {"urls": urls, "extract_depth": "basic"})


def test_tavily_absent_depth_is_priced_at_the_dearer_depth():
    t = tavily()
    assert cost.reserve_tavily_request(t, "search", {"query": "q"}) == 2 * 8_000
    assert cost.reserve_tavily_request(t, "search", {"query": "q", "search_depth": None}) == 2 * 8_000
    assert cost.reserve_tavily_request(t, "extract", {"urls": "https://a.example"}) == 2 * 8_000


@pytest.mark.parametrize("operation, arguments", [
    ("search", {"query": "q", "search_depth": "fast"}),
    ("search", {"query": "q", "search_depth": "ultra-fast"}),
    ("search", {"query": "q", "search_depth": "basic", "auto_parameters": True}),
    ("search", {"query": "q", "search_depth": "basic", "include_usage": True}),
    ("search", {"query": "q", "search_depth": "basic", "include_raw_content": True}),
    ("extract", {"urls": "https://a.example", "extract_depth": "basic", "include_images": True}),
    ("crawl", {"url": "https://a.example"}),
    ("search", ["not", "a", "mapping"]),
])
def test_unpriced_tavily_operations_are_refused(operation, arguments):
    with pytest.raises(ReservationError):
        cost.reserve_tavily_request(tavily(), operation, arguments)


def test_the_applications_own_tavily_calls_are_priced_at_their_depth():
    """The exact argument shapes app_fastapi_candidate sends (search, domain retry, news, extraction)."""
    t = tavily()
    basic = {"query": "q", "search_depth": "basic", "max_results": 3, "timeout": 10}
    advanced = {"query": "q", "search_depth": "advanced", "max_results": 5, "timeout": 10, "chunks_per_source": 1,
                "topic": "news", "time_range": "day", "include_domains": ["a.example"]}
    extract = {"urls": "https://a.example", "query": "title", "chunks_per_source": 1, "extract_depth": "basic",
               "format": "markdown"}
    assert [cost.reserve_tavily_request(t, op, a) for op, a in (("search", basic), ("search", advanced),
                                                               ("extract", extract))] == [8_000, 16_000, 8_000]


def test_tavily_extraction_of_several_urls_through_the_seam_reserves_and_charges_each(ledger):
    urls = {"urls": ["https://a.example", "https://b.example"], "extract_depth": "basic"}
    assert attempt(ledger.service, provider="tavily", operation="extract", arguments=urls,
                   value={"results": []}) == ("ok", ["entered", "dispatched"])
    [row] = f.reservations(ledger.factory)
    assert (row["reserved"], row["charged"], row["basis"]) == (16_000, 16_000, "missing")
    # More credits reported than reserved are charged in full and latch the scope.
    assert attempt(ledger.service, provider="tavily", operation="extract", arguments=urls,
                   value={"usage": {"credits": 3}})[0] == "ok"
    assert f.latches(ledger.factory) == {"free": "overrun"}


@pytest.mark.parametrize("change", [
    {"tools": [{"type": "web_search"}]},
    {"tools": [{"type": "file_search", "vector_store_ids": ["vs"]}]},
    {"tools": [{"type": "code_interpreter", "container": {"type": "auto"}}]},
    {"tools": [{"type": "image_generation"}]},
    {"tools": [{"type": "function", "name": "f", "parameters": {}}, {"type": "web_search_preview"}]},
    {"tools": "web_search"},
    {"previous_response_id": "resp_synthetic"},
    {"conversation": "conv_synthetic"},
    {"prompt": {"id": "pmpt_synthetic"}},
    {"background": True},
    {"service_tier": "priority"},
    {"service_tier": "flex"},
    {"service_tier": "auto"},
    {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file-synthetic"}]}]},
    {"input": [{"role": "user", "content": [{"type": "input_file", "file_data": "data:application/pdf;base64,AA"}]}]},
    {"input": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "AA"}}]}]},
    {"input": [{"type": "item_reference", "id": "msg_synthetic"}]},
])
def test_openai_input_billed_outside_the_body_is_refused(change):
    prices = f.finance_config().prices.openai
    with pytest.raises(ReservationError):
        cost.reserve_openai(prices, {**f.PAYLOAD, **change})


def test_openai_priced_shapes_still_reserve():
    prices = f.finance_config().prices.openai
    base = cost.reserve_openai(prices, f.PAYLOAD).microusd
    function_tools = {"tools": [{"type": "function", "name": "search_web", "parameters": {"type": "object"}}],
                      "tool_choice": "auto"}
    for change in ({"service_tier": "default"}, {"background": False}, {"previous_response_id": None},
                   function_tools, {"tools": []}):
        assert cost.reserve_openai(prices, {**f.PAYLOAD, **change}).microusd >= base


def test_a_response_billed_at_another_service_tier_is_charged_in_full_and_flagged():
    prices = f.finance_config().prices.openai
    reservation = cost.reserve_openai(prices, f.PAYLOAD)
    normal = cost.settle_openai(prices, reservation, f.model_response(100, 10))
    assert normal.charged < reservation.microusd and not normal.bound_exceeded
    priority = cost.settle_openai(prices, reservation, {**f.model_response(100, 10), "service_tier": "priority"})
    assert priority.charged == reservation.microusd and priority.bound_exceeded and priority.basis == "usage"


def test_a_priority_billed_response_latches_its_scope(ledger):
    assert attempt(ledger.service, value={**f.model_response(100, 10), "service_tier": "priority"})[0] == "ok"
    [row] = f.reservations(ledger.factory)
    assert row["charged"] == row["reserved"] and row["bound_exceeded"] is True
    assert f.latches(ledger.factory) == {"free": "bound_exceeded"}


def test_usage_too_large_to_price_is_charged_in_full_and_flagged():
    prices = f.finance_config().prices
    reservation = cost.reserve_openai(prices.openai, f.PAYLOAD)
    for usage in ({"input_tokens": 2_000_001, "output_tokens": 10},
                  {"input_tokens": 10, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 3_000_000}}):
        settled = cost.settle_openai(prices.openai, reservation, {"usage": usage})
        assert (settled.charged, settled.basis, settled.bound_exceeded) == (reservation.microusd, "invalid", True)
    malformed = cost.settle_openai(prices.openai, reservation, {"usage": {"input_tokens": -1, "output_tokens": 1}})
    assert (malformed.charged, malformed.bound_exceeded) == (reservation.microusd, False)   # Unchanged.
    settled = cost.settle_tavily(prices.tavily, 16_000, {"usage": {"credits": 1_001}})
    assert (settled.charged, settled.basis, settled.bound_exceeded) == (16_000, "invalid", True)
    assert cost.settle_tavily(prices.tavily, 16_000, {"usage": {"credits": "2"}}).bound_exceeded is False


def test_a_tavily_bill_beyond_any_operation_latches_its_scope(ledger):
    assert attempt(ledger.service, provider="tavily", value={"usage": {"credits": 5_000}})[0] == "ok"
    [row] = f.reservations(ledger.factory)
    assert (row["charged"], row["basis"], row["bound_exceeded"]) == (8_000, "invalid", True)
    assert f.latches(ledger.factory) == {"free": "bound_exceeded"}


def test_a_payload_passed_by_keyword_is_refused_before_anything(ledger):
    assert attempt(ledger.service, keyword=True) == ("unavailable", [])
    assert f.reservations(ledger.factory) == []


def test_a_hosted_tool_payload_never_reaches_the_provider(ledger):
    payload = {**f.PAYLOAD, "tools": [{"type": "web_search"}]}
    assert attempt(ledger.service, payload=payload) == ("unavailable", [])
    assert f.reservations(ledger.factory) == []


def test_the_single_search_seam_never_sends_tavily_unprotected(ledger):
    """protect(provider=None) passes "tavily" through to the shared Tavily seam; if the function behind
    it ever sent without its own protection, dispatch() refuses (no lease), so nothing is sent unpaid."""
    from kalillac_routing import provider_controls as pc, provider_usage
    from kalillac_routing.request_budget import RequestBudget, budget_scope
    sent = []

    def unprotected(provider, arguments):
        provider_usage.dispatched()
        sent.append(provider)

    def through_tavily_seam(provider, arguments):
        return pc.protect(provider_usage.observe_tavily(lambda b, o, a: provider_usage.dispatched() or sent.append(o)),
                          "tavily")(current, "search", arguments)

    previous = pc.SERVICE
    pc.SERVICE = ledger.service
    state, token = pc.begin_request()
    current = RequestBudget(duration_seconds=30, max_model_attempts=4, max_search_attempts=4)
    try:
        with budget_scope(current):
            with pytest.raises(pc.CeilingUnavailable):
                pc.protect(provider_usage.observe_single_search(unprotected))("tavily", {"search_depth": "basic"})
            assert sent == [] and f.reservations(ledger.factory) == []
            pc.protect(provider_usage.observe_single_search(through_tavily_seam))("tavily", {"search_depth": "basic"})
    finally:
        pc.end_request(state, token)
        pc.SERVICE = previous
    assert sent == ["search"]
    assert [(r["provider"], r["state"], r["reserved"]) for r in f.reservations(ledger.factory)] == [
        ("tavily", "settled", 8_000)]


# --- the spending hold ---------------------------------------------------------------------------


def hold(data, paused):
    from kalillac_db.repositories import finance_spending_hold
    with data.factory() as session, session.begin():
        return finance_spending_hold.set_paused(session, paused, data.clock["now"])


def hold_status(data):
    from kalillac_db.repositories import finance_spending_hold
    with data.factory() as session:
        return finance_spending_hold.status(session)


def test_a_paused_hold_admits_nothing_and_resume_reopens(ledger, capsys):
    from kalillac_db.models import ProviderUsagePool
    assert hold_status(ledger) == {"paused": False, "changed_at": None}
    assert attempt(ledger.service, value=MISSING)[0] == "ok"
    assert hold(ledger, True) is True
    assert hold(ledger, True) is False                     # A repeat is a no-op.
    assert hold_status(ledger)["paused"] is True
    for provider in ("openai", "brave", "tavily"):
        assert attempt(ledger.service, provider=provider) == ("unavailable", [])
        assert attempt(ledger.service, provider=provider, account=ledger.users[0]) == ("unavailable", [])
    assert "WARN: FINANCE_ADMISSION_REFUSED reason=spending_hold" in capsys.readouterr().out
    assert len(f.reservations(ledger.factory)) == 1         # Nothing reserved while paused...
    with ledger.factory() as session:                       # ...and no attempt slot used.
        assert {r.provider: r.total_attempts for r in session.query(ProviderUsagePool).all()} == {"openai": 1}
    assert hold(ledger, False) is True and hold(ledger, False) is False
    assert attempt(ledger.service, value=MISSING)[0] == "ok"
    from kalillac_db.models import FinanceSpendingHold
    with ledger.factory() as session:
        assert [r.paused for r in session.query(FinanceSpendingHold).order_by(FinanceSpendingHold.id)] == [True, False]


def test_an_attempt_admitted_before_the_pause_still_settles(ledger):
    paused = []

    def on_event(name):
        if name == "dispatched":
            paused.append(hold(ledger, True))
    assert attempt(ledger.service, value=f.model_response(100, 10), on_event=on_event)[0] == "ok"
    [row] = f.reservations(ledger.factory)
    assert paused == [True] and row["state"] == "settled" and row["basis"] == "usage"
    f.check_invariants(ledger.factory, ledger.finance.limits)


def test_an_unreadable_hold_refuses_admission(ledger):
    from sqlalchemy import text
    with ledger.engine.begin() as connection:
        connection.execute(text("DROP TABLE kalillac.finance_spending_holds"))
    assert attempt(ledger.service) == ("unavailable", [])
    assert f.reservations(ledger.factory) == []


def test_pause_and_resume_commands_need_apply_and_are_recorded(ledger):
    tool = admin_tool()
    for command in ("pause-spending", "resume-spending"):
        code, output = run_tool(tool, ledger, command)
        assert (code, output.strip()) == (tool.EXIT_REFUSED, f"refused {command.replace('-', '_')}_requires_apply")
    assert hold_status(ledger)["paused"] is False
    assert run_tool(tool, ledger, "pause-spending", "--apply") == (tool.EXIT_OK, "spending_hold paused\n")
    assert run_tool(tool, ledger, "pause-spending", "--apply") == (tool.EXIT_OK, "spending_hold paused unchanged\n")
    code, output = run_tool(tool, ledger, "report")
    assert code == tool.EXIT_OK and "spending hold: paused" in output and "WARNING spending_hold" in output
    assert attempt(ledger.service) == ("unavailable", [])
    assert run_tool(tool, ledger, "resume-spending", "--apply") == (tool.EXIT_OK, "spending_hold open\n")
    assert attempt(ledger.service, value=MISSING)[0] == "ok"


# --- per-account exposure --------------------------------------------------------------------------


def with_accounts(tmp_path, free_day, paid_day, free_month=None, paid_month=None):
    config = finance_config_module.load_financial_config(env(account_vars(free_day, paid_day, free_month, paid_month)))
    return make(tmp_path, config)


def test_each_account_is_bounded_by_its_own_ceiling(tmp_path):
    r = R()
    data = with_accounts(tmp_path, 2 * r + r // 2, 3 * r)
    try:
        a, b, c = data.users
        assert [attempt(data.service, a, value=MISSING)[0] for _ in range(3)] == ["ok", "ok", "account_limit"]
        assert attempt(data.service, b, value=MISSING)[0] == "ok"           # Another account: its own bucket.
        assert [attempt(data.service, c, paid=True, value=MISSING)[0] for _ in range(4)] == [
            "ok", "ok", "ok", "account_limit"]                               # PAID: its own ceiling.
        assert attempt(data.service, None, value=MISSING)[0] == "ok"         # Anonymous: no account bucket.
        buckets = account_buckets(data.factory)
        assert buckets[(a, "day", DAY, "free")] == (0, 2 * r, 0) and buckets[(a, "month", MONTH, "free")] == (0, 2 * r, 0)
        assert buckets[(c, "day", DAY, "paid")] == (0, 3 * r, 0)
        assert len(buckets) == 6                                             # a, b, c: day and month each.
        assert reservation_accounts(data.factory).count(("None", "settled")) == 1
        assert verify(data) == []
        f.check_invariants(data.factory, data.finance.limits)
    finally:
        data.engine.dispose()


def test_account_exposure_follows_release_settlement_and_failure(tmp_path):
    r = R()
    data = with_accounts(tmp_path, 10 * r, 10 * r)
    try:
        user = data.users[0]
        assert attempt(data.service, user, behavior="reject")[0] == "local_reject"   # Never sent: released.
        assert account_buckets(data.factory)[(user, "day", DAY, "free")] == (0, 0, 0)
        assert attempt(data.service, user, behavior="fail")[0] == "provider_failure"  # Sent, then failed.
        assert account_buckets(data.factory)[(user, "day", DAY, "free")] == (0, r, 0)
        assert attempt(data.service, user, value=f.model_response(1000, 200))[0] == "ok"
        charged = [row["charged"] for row in f.reservations(data.factory) if row["basis"] == "usage"][0]
        assert account_buckets(data.factory)[(user, "month", MONTH, "free")] == (0, r + charged, 0)
        assert verify(data) == []
    finally:
        data.engine.dispose()


def test_the_account_month_ceiling_spans_days(tmp_path):
    r = R()
    data = with_accounts(tmp_path, 2 * r, 2 * r, free_month=3 * r, paid_month=3 * r)
    try:
        user = data.users[0]
        assert [attempt(data.service, user, value=MISSING)[0] for _ in range(3)] == ["ok", "ok", "account_limit"]
        data.clock["now"] = NOW + timedelta(days=1)
        assert [attempt(data.service, user, value=MISSING)[0] for _ in range(2)] == ["ok", "account_limit"]
    finally:
        data.engine.dispose()


def test_a_signed_in_request_without_an_account_is_refused_when_account_ceilings_apply(tmp_path, ledger):
    (tmp_path / "accounts").mkdir()
    data = with_accounts(tmp_path / "accounts", 10 * R(), 10 * R())
    try:
        assert attempt(data.service, None, signed_in=True) == ("unavailable", [])
        assert f.reservations(data.factory) == []
    finally:
        data.engine.dispose()
    # Without account ceilings the same request is admitted, and nothing is kept per account.
    assert attempt(ledger.service, None, signed_in=True, value=MISSING)[0] == "ok"
    assert account_buckets(ledger.factory) == {}


def test_without_account_ceilings_signed_in_exposure_is_still_recorded(ledger):
    user = ledger.users[0]
    assert attempt(ledger.service, user, value=MISSING)[0] == "ok"
    assert account_buckets(ledger.factory)[(user, "day", DAY, "free")] == (0, R(), 0)
    assert verify(ledger) == []


def test_a_mismatched_account_tier_is_refused(ledger):
    from kalillac_finance.runtime import charge_for
    from kalillac_finance.scopes import TrafficClass
    from kalillac_routing.provider_controls import CeilingUnavailable
    charge = charge_for(ledger.finance.prices, "openai", (f.PAYLOAD,), TrafficClass.FREE_ACCOUNT)
    with pytest.raises(CeilingUnavailable):
        ledger.service.reserve("openai", False, charge, account=(ledger.users[0], True))
    with pytest.raises(CeilingUnavailable):
        ledger.service.reserve("openai", True, charge, account=(ledger.users[0], False))
    assert f.reservations(ledger.factory) == []


def test_deleting_an_account_removes_its_buckets_and_keeps_the_ledger_consistent(ledger):
    from sqlalchemy import text
    from kalillac_db.repositories import finance_ledger
    user, other = ledger.users[:2]
    assert attempt(ledger.service, user, value=MISSING)[0] == "ok"
    assert attempt(ledger.service, other, value=MISSING)[0] == "ok"
    # An outstanding reservation of the account (its process died after dispatch) ...
    from kalillac_finance.runtime import charge_for
    from kalillac_finance.scopes import TrafficClass
    charge = charge_for(ledger.finance.prices, "openai", (f.PAYLOAD,), TrafficClass.FREE_ACCOUNT)
    lease = ledger.service.reserve("openai", False, charge, account=(user, False))
    with ledger.engine.begin() as connection:
        connection.execute(text("DELETE FROM kalillac.users WHERE id = :id"), {"id": user.hex})
    assert {key[0] for key in account_buckets(ledger.factory)} == {other}
    assert reservation_accounts(ledger.factory).count(("None", "settled")) == 1
    assert verify(ledger) == []
    # ... still settles, in its scope and provider buckets only.
    settlement = SimpleNamespace(reserved=lease.finance.reserved, charged=lease.finance.reserved, basis="unknown",
                                 overrun=0, bound_exceeded=False)
    with ledger.factory() as session, session.begin():
        assert finance_ledger.settle(session, lease.finance, settlement, NOW, ledger.finance.limits) is True
    assert verify(ledger) == []
    f.check_invariants(ledger.factory, ledger.finance.limits)


def test_verify_detects_a_tampered_account_bucket(ledger):
    from sqlalchemy import text
    user = ledger.users[0]
    assert attempt(ledger.service, user, value=MISSING)[0] == "ok"
    with ledger.engine.begin() as connection:
        connection.execute(text("UPDATE kalillac.finance_account_buckets SET settled_microusd = settled_microusd + 1 "
                                "WHERE period_kind = 'day'"))
    assert [v[:4] for v in verify(ledger)] == [("account", "day", DAY.isoformat(), f"free:{user}")]


def test_concurrent_requests_of_one_account_never_pass_its_ceiling(tmp_path):
    r = R()
    data = with_accounts(tmp_path, 5 * r, 5 * r)
    try:
        user = data.users[0]
        barrier = threading.Barrier(10)
        outcomes = []

        def race():
            barrier.wait(10)
            outcomes.append(attempt(data.service, user, value=MISSING)[0])
        threads = [threading.Thread(target=race) for _ in range(10)]
        with installed(data.service):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        assert len(outcomes) == 10 and outcomes.count("ok") <= 5
        assert set(outcomes) <= {"ok", "account_limit", "unavailable"}
        reserved, settled, _ = account_buckets(data.factory)[(user, "day", DAY, "free")]
        assert reserved + settled == outcomes.count("ok") * r <= 5 * r
        assert verify(data) == []
    finally:
        data.engine.dispose()


# --- the read API for the operator administration ---------------------------------------------------


def read(data, function, *args):
    from kalillac_db.repositories import finance_admin
    with data.factory() as session, session.begin():
        finance_admin.read_snapshot(session)
        return getattr(finance_admin, function)(session, *args)


def test_anomalies_name_what_needs_attention(tmp_path):
    from kalillac_db.repositories import finance_admin
    r = R()
    data = with_accounts(tmp_path, 2 * r, 2 * r)
    try:
        assert read(data, "anomalies", NOW, data.finance.limits) == []
        assert read(data, "anomalies", NOW, None) == [
            {"kind": "configuration", "severity": "info", "detail": "ceilings_unavailable"}]
        user = data.users[0]
        assert [attempt(data.service, user, value=MISSING)[0] for _ in range(2)] == ["ok", "ok"]
        # An outstanding reservation from more than an hour ago, a latch and a pause.
        from kalillac_finance.runtime import charge_for
        from kalillac_finance.scopes import TrafficClass
        data.clock["now"] = NOW - timedelta(hours=2)
        data.service.reserve("openai", True, charge_for(data.finance.prices, "openai", (f.PAYLOAD,),
                                                        TrafficClass.ANONYMOUS))
        data.clock["now"] = NOW
        assert attempt(data.service, None, value=f.model_response(10**6, 3200))[0] == "ok"   # Overrun: latches FREE.
        hold(data, True)
        found = read(data, "anomalies", NOW, data.finance.limits)
        kinds = {(a["kind"], a["severity"]) for a in found}
        assert {("latch", "critical"), ("overrun", "critical"), ("spending_hold", "warning"),
                ("stale_reservation", "warning"), ("account_near_ceiling", "critical")} <= kinds
        assert [a["severity"] for a in found] == sorted((a["severity"] for a in found),
                                                        key=finance_admin._SEVERITY_ORDER.get)
        account = [a for a in found if a["kind"] == "account_near_ceiling"]
        assert {a["period"] for a in account} == {"day"} and account[0]["account_id"] == str(user)
        assert account[0]["exposure_microusd"] == account[0]["limit_microusd"] == 2 * r
        stale = [a for a in found if a["kind"] == "stale_reservation"][0]
        assert (stale["count"], stale["microusd"]) == (1, r)
        text = json.dumps(found)
        assert "@" not in text and "synthetic" not in text
    finally:
        data.engine.dispose()


def test_anomalies_report_ledger_drift_and_ceilings(tmp_path):
    from sqlalchemy import text
    r = R()
    data = make(tmp_path, f.finance_config(day=f.scopes_for(3 * r, 3 * r), provider_day=(3 * r, 3 * r, 3 * r)))
    try:
        assert [attempt(data.service, value=MISSING)[0] for _ in range(3)] == ["ok", "ok", "ok"]
        found = read(data, "anomalies", NOW, data.finance.limits)
        assert {(a["kind"], a.get("scope") or a.get("provider"), a["period"]) for a in found} == {
            ("scope_near_ceiling", "free", "day"), ("provider_near_ceiling", "openai", "day")}
        assert all(a["severity"] == "critical" for a in found)
        with data.engine.begin() as connection:
            connection.execute(text("UPDATE kalillac.finance_ledger_buckets SET settled_microusd = settled_microusd + 7 "
                                    "WHERE period_kind = 'month' AND scope = 'free'"))
        drift = [a for a in read(data, "anomalies", NOW, data.finance.limits) if a["kind"] == "ledger_drift"]
        assert drift == [{"kind": "ledger_drift", "severity": "critical", "table": "scope", "period": "month",
                          "period_start": MONTH.isoformat(), "name": "free", "bucket": [0, 3 * r + 7, 0],
                          "reservations": [0, 3 * r, 0]}]
    finally:
        data.engine.dispose()


def test_account_exposure_lists_the_highest_accounts_per_period(ledger):
    a, b, c = ledger.users
    for user, count in ((a, 1), (b, 3), (c, 2)):
        for _ in range(count):
            assert attempt(ledger.service, user, value=MISSING)[0] == "ok"
    assert attempt(ledger.service, None, value=MISSING)[0] == "ok"
    rows = read(ledger, "account_exposure", NOW, 2)
    r = R()
    assert [(row["account_id"], row["period"], row["exposure_microusd"]) for row in rows] == [
        (str(b), "day", 3 * r), (str(c), "day", 2 * r), (str(b), "month", 3 * r), (str(c), "month", 2 * r)]
    assert rows[0] == {"account_id": str(b), "period": "day", "period_start": DAY.isoformat(), "scope": "free",
                       "reserved_microusd": 0, "settled_microusd": 3 * r, "overrun_microusd": 0,
                       "exposure_microusd": 3 * r}
    assert len(read(ledger, "account_exposure", NOW)) == 6
    for bad in (0, 1001, "20", None):
        with pytest.raises(ValueError):
            read(ledger, "account_exposure", NOW, bad)


# --- compare-provider -----------------------------------------------------------------------------


def test_compare_provider_reports_drift_against_the_owners_figure(ledger):
    tool = admin_tool()
    assert attempt(ledger.service, provider="brave", value={"results": []})[0] == "ok"   # $0.005 settled.
    day = ["compare-provider", "--provider", "brave", "--day", DAY.isoformat()]
    code, output = run_tool(tool, ledger, *day, "--provider-usd", "0.005")
    assert code == tool.EXIT_OK and output.strip().endswith("compare_provider within_tolerance")
    assert "brave day 2030-03-14: provider $0.005000, ledger $0.005000" in output
    code, output = run_tool(tool, ledger, *day, "--provider-usd", "1.00")
    assert code == tool.EXIT_PROVIDER_ABOVE_LEDGER and "provider_above_ledger" in output
    code, output = run_tool(tool, ledger, *day, "--provider-usd", "0", "--tolerance-usd", "0", "--tolerance-percent", "0")
    assert code == tool.EXIT_LEDGER_ABOVE_PROVIDER and "drift -$0.005000" in output
    code, output = run_tool(tool, ledger, "compare-provider", "--provider", "brave", "--month", "2030-03",
                            "--provider-usd", "0.0051", "--json")
    assert code == tool.EXIT_OK
    data = json.loads(output[:output.rindex("compare_provider")])
    assert (data["period"], data["period_start"], data["provider_microusd"], data["drift_microusd"]) == (
        "month", "2030-03-01", 5_100, 100)
    assert data["ledger"] == {"reserved": 0, "settled": 5_000, "overrun": 0, "exposure": 5_000, "outstanding": 0}
    code, output = run_tool(tool, ledger, "compare-provider", "--provider", "openai", "--day", DAY.isoformat(),
                            "--provider-usd", "0")
    assert code == tool.EXIT_OK                             # Nothing in either: no drift.


@pytest.mark.parametrize("argv", [
    ("--provider", "brave", "--provider-usd", "1"),
    ("--provider", "brave", "--day", "2030-03-14", "--month", "2030-03", "--provider-usd", "1"),
    ("--provider", "brave", "--day", "2030-02-30", "--provider-usd", "1"),
    ("--provider", "brave", "--day", "14/03/2030", "--provider-usd", "1"),
    ("--provider", "brave", "--month", "2030-13", "--provider-usd", "1"),
    ("--provider", "brave", "--day", "2030-03-14", "--provider-usd", "1e3"),
    ("--provider", "brave", "--day", "2030-03-14", "--provider-usd", "-1"),
    ("--provider", "brave", "--day", "2030-03-14", "--provider-usd", "1", "--tolerance-percent", "101"),
    ("--provider", "groq", "--day", "2030-03-14", "--provider-usd", "1"),
    ("--provider", "brave", "--day", "2030-03-14"),
])
def test_compare_provider_refuses_bad_arguments(ledger, argv):
    tool = admin_tool()
    assert run_tool(tool, ledger, "compare-provider", *argv)[0] == tool.EXIT_REFUSED


# --- schema ---------------------------------------------------------------------------------------


def test_0031_rendered_offline_grants_read_only_holds_and_account_buckets(monkeypatch):
    from alembic import command
    from alembic.config import Config
    from kalillac_db import migration_roles
    for name, value in ((migration_roles.OWNER_ROLE_ENV, "kalillac_owner"), (migration_roles.APP_ROLE_ENV, "kalillac_app"),
                        ("KALILLAC_MIGRATION_REGISTRATION_ROLE", "kalillac_registration"),
                        (migration_roles.V1_SECURITY_SERVICE_ROLE_ENV, "kalillac_v1_service"),
                        (migration_roles.V1_SECURITY_EXECUTOR_ROLE_ENV, "kalillac_v1_executor"),
                        (migration_roles.V1_SECURITY_OPERATOR_ROLE_ENV, "kalillac_v1_operator")):
        monkeypatch.setenv(name, value)
    config = Config(str(CANDIDATE / "alembic.ini"))
    config.set_main_option("script_location", str(CANDIDATE / "migrations"))
    config.set_main_option("sqlalchemy.url", "postgresql+psycopg://offline@127.0.0.1/offline")
    config.output_buffer = io.StringIO()
    command.upgrade(config, "0030_commercial_billing_closure:0031_finance_spending_controls", sql=True)
    script = config.output_buffer.getvalue()
    assert "CREATE TABLE kalillac.finance_spending_holds" in script
    assert "CREATE TABLE kalillac.finance_account_buckets" in script
    assert "GRANT SELECT ON TABLE kalillac.finance_spending_holds TO kalillac_app" in script
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE kalillac.finance_account_buckets TO kalillac_app" in script
    assert re.search(r"ALTER TABLE kalillac\.finance_reservations ADD (COLUMN )?account_id UUID", script)
    assert "ON DELETE SET NULL" in script and "ON DELETE CASCADE" in script
    assert "DELETE ON TABLE kalillac.finance" not in script and "INSERT ON TABLE kalillac.finance_spending_holds" not in script

"""Financial spending controls (migration 0031) on a real disposable PostgreSQL 16 database.

Run with tools/run_with_disposable_postgres.py (KALILLAC_REGISTRATION_TEST_POSTGRES_URL); skipped without
it. The application login (runtime role) admits, settles and reads; the migration login assumes the owner
role for the operator's hold. Verified here: the grants of 0031 (the runtime role reads the hold and never
writes it), the hold boundary under concurrency (an admission in progress commits before a pause; every
admission after the pause is refused; a repeat pause is a no-op; resume reopens; admissions committed
before the pause still settle), per-account exposure under concurrent admissions of one account (exactly
its ceiling, nothing more), account deletion, and the operator read API inside a snapshot. Provider
terminals are never called: nothing leaves the process.
"""
# ruff: noqa: F811
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import os
from pathlib import Path
import threading
import time
import uuid

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

import finance_test_support as f
from kalillac_finance import config as finance_config_module
from kalillac_finance.runtime import charge_for, settlement_for
from kalillac_finance.scopes import TrafficClass
from kalillac_routing.provider_controls import (AccountCostLimitReached, CeilingUnavailable, ProviderControls)
from kalillac_routing.provider_limits import ControlConfig, ProviderLimit
from registration_test_support import postgres_world

CANDIDATE = Path(__file__).resolve().parents[1]
ACCOUNT_NAMES = ("KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD", "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD",
                 "KALILLAC_FINANCE_ACCOUNT_MONTH_FREE_LIMIT_USD", "KALILLAC_FINANCE_ACCOUNT_MONTH_PAID_LIMIT_USD")
INSUFFICIENT_PRIVILEGE = "42501"


@pytest.fixture
def world(monkeypatch):
    with postgres_world(monkeypatch, active=False) as w:
        url = make_url(os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"]).set(database=w.migration.url.database)
        w.admin_engine = create_engine(url, hide_parameters=True)
        w.owner_factory = sessionmaker(bind=w.migration)        # The migration login; the tool assumes the owner.
        try:
            yield w
        finally:
            w.admin_engine.dispose()


def users(w, count):
    """Synthetic accounts, inserted by the superuser with triggers off (the registration guard is not under test)."""
    ids = [uuid.uuid4() for _ in range(count)]
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("SET LOCAL session_replication_role = replica")
        for n, user in enumerate(ids):
            c.execute(text("INSERT INTO kalillac.users (id, email, password_hash) VALUES (:i, :e, 'x')"),
                      {"i": user, "e": f"finance{n}-{user.hex[:8]}@example.invalid"})
    return ids


def finance(account_units=None):
    r = f.openai_reservation(f.finance_config())
    values = {**f.OFFICIAL_PRICES, **f.limits_env((f.BIG, f.BIG * 4 // 10, f.BIG * 4 // 10),
                                                  (f.BIG * 31, f.BIG * 12, f.BIG * 12))}
    if account_units is not None:
        values.update({name: f.usd(account_units * r * (31 if "MONTH" in name else 1)) for name in ACCOUNT_NAMES})
    return finance_config_module.load_financial_config(values), r


def controls(w, config):
    limits = ControlConfig({p: ProviderLimit(100_000, 100_000, 86_400) for p in ("openai", "brave", "tavily")})
    return ProviderControls(limits, session_factory=lambda: w.runtime_factory, finance=config)


def charge(config, traffic=TrafficClass.FREE_ACCOUNT):
    return charge_for(config.prices, "openai", (f.PAYLOAD,), traffic)


def admit(service, config, account=None):
    anonymous = account is None
    traffic = TrafficClass.ANONYMOUS if anonymous else TrafficClass.FREE_ACCOUNT
    return service.reserve("openai", anonymous, charge(config, traffic),
                           account=None if anonymous else (account, False))


def settle_unknown(service, lease):
    lease.dispatched = True
    return service.settle(lease, None, False)


def admin_tool():
    spec = importlib.util.spec_from_file_location("finance_ledger_admin_pg", CANDIDATE / "tools" / "finance_ledger_admin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_tool(tool, factory, *argv):
    out = io.StringIO()
    return tool.run(list(argv), factory=factory, out=out), out.getvalue()


def test_0031_grants_the_runtime_role_read_only_holds(world):
    w = world
    app = w.names["app"]
    with w.admin_engine.connect() as c:
        def has(table, right):
            return c.scalar(text("SELECT has_table_privilege(:r, :t, :p)"), {"r": app, "t": "kalillac." + table, "p": right})
        assert [has("finance_spending_holds", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")] == [
            True, False, False, False, False]
        assert [has("finance_account_buckets", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")] == [
            True, True, True, False]
        assert has("finance_reservations", "DELETE") is False
        owner = c.scalar(text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = 'kalillac.finance_spending_holds'::regclass"))
        assert owner == w.names["owner"]
    with pytest.raises(Exception) as refused:
        with w.runtime_factory() as s, s.begin():
            s.execute(text("INSERT INTO kalillac.finance_spending_holds (paused, occurred_at) VALUES (true, now())"))
    assert getattr(refused.value.orig, "sqlstate", None) == INSUFFICIENT_PRIVILEGE
    tool = admin_tool()
    # The application login cannot pause: it cannot assume the owner role.
    assert run_tool(tool, lambda: w.runtime_factory(), "pause-spending", "--apply")[0] == tool.EXIT_PRIVILEGE


def test_pause_blocks_new_admissions_and_earlier_ones_still_settle(world, capsys):
    w = world
    config, r = finance()
    service = controls(w, config)
    tool = admin_tool()
    owner = lambda: w.owner_factory()  # noqa: E731
    before = admit(service, config)
    assert run_tool(tool, owner, "pause-spending") == (tool.EXIT_REFUSED, "refused pause_spending_requires_apply\n")
    assert run_tool(tool, owner, "pause-spending", "--apply") == (tool.EXIT_OK, "spending_hold paused\n")
    assert run_tool(tool, owner, "pause-spending", "--apply") == (tool.EXIT_OK, "spending_hold paused unchanged\n")
    with pytest.raises(CeilingUnavailable):
        admit(service, config)
    assert "FINANCE_ADMISSION_REFUSED reason=spending_hold" in capsys.readouterr().out
    assert settle_unknown(service, before) == r                    # Admitted before the pause: settles.
    code, output = run_tool(tool, lambda: w.runtime_factory(), "report")
    assert code == tool.EXIT_OK and "spending hold: paused" in output
    assert run_tool(tool, owner, "resume-spending", "--apply") == (tool.EXIT_OK, "spending_hold open\n")
    settle_unknown(service, admit(service, config))
    with w.admin_engine.connect() as c:
        assert [tuple(row) for row in c.execute(text(
            "SELECT paused FROM kalillac.finance_spending_holds ORDER BY id"))] == [(True,), (False,)]
        assert c.scalar(text("SELECT count(*) FROM kalillac.finance_reservations WHERE state = 'settled'")) == 2


def test_a_pause_waits_for_an_admission_in_progress_and_refuses_every_later_one(world, monkeypatch):
    from kalillac_db.repositories import finance_ledger
    w = world
    config, _r = finance()
    service = controls(w, config)
    inside, proceed = threading.Event(), threading.Event()
    real = finance_ledger.lock_buckets
    held = {"first": True}

    def slow_lock_buckets(session, keys):
        if held.pop("first", False):            # Only the first admission: it holds the shared gate.
            inside.set()
            assert proceed.wait(20)
        return real(session, keys)
    monkeypatch.setattr(finance_ledger, "lock_buckets", slow_lock_buckets)
    tool = admin_tool()
    results = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lambda: admit(service, config))
        assert inside.wait(20)
        pausing = pool.submit(lambda: run_tool(tool, lambda: w.owner_factory(), "pause-spending", "--apply"))
        time.sleep(1.0)
        results["paused_while_admitting"] = pausing.done()
        proceed.set()
        lease = first.result(30)
        results["pause"] = pausing.result(30)
    assert results["paused_while_admitting"] is False              # The pause waited for the admission.
    assert results["pause"] == (tool.EXIT_OK, "spending_hold paused\n")
    assert lease.finance is not None                               # Committed before the pause: admitted.
    with pytest.raises(CeilingUnavailable):
        admit(service, config)
    settle_unknown(service, lease)


def test_concurrent_admissions_of_one_account_never_pass_its_ceiling(world):
    w = world
    racer, bystander = users(w, 2)
    config, r = finance(account_units=5)
    barrier = threading.Barrier(16)

    def race(n):
        service = controls(w, config)
        account = racer if n < 12 else bystander
        barrier.wait(30)
        try:
            admit(service, config, account)
            return account, "ok"
        except AccountCostLimitReached:
            return account, "account_limit"
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(race, range(16)))
    assert sorted(o for a, o in results if a == racer) == ["account_limit"] * 7 + ["ok"] * 5
    assert [o for a, o in results if a == bystander] == ["ok"] * 4
    with w.admin_engine.connect() as c:
        rows = {(str(a), k): (int(res), int(st)) for a, k, res, st in c.execute(text(
            "SELECT account_id, period_kind, reserved_microusd, settled_microusd FROM kalillac.finance_account_buckets"))}
    assert rows == {(str(racer), "day"): (5 * r, 0), (str(racer), "month"): (5 * r, 0),
                    (str(bystander), "day"): (4 * r, 0), (str(bystander), "month"): (4 * r, 0)}


def test_account_deletion_and_the_read_api_inside_a_snapshot(world):
    from kalillac_db.repositories import finance_admin
    w = world
    gone, kept = users(w, 2)
    config, r = finance(account_units=10)
    service = controls(w, config)
    for account in (gone, kept, None):
        settle_unknown(service, admit(service, config, account))
    outstanding = admit(service, config, gone)
    with w.runtime_factory() as s, s.begin():
        with pytest.raises(finance_admin.SnapshotRequired):
            finance_admin.anomalies(s, None, config.limits)        # Refused before reading anything.
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("DELETE FROM kalillac.users WHERE id = '%s'" % gone)
    assert settle_unknown(service, outstanding) == r               # Its reservation still settles.
    with w.runtime_factory() as s, s.begin():
        finance_admin.read_snapshot(s)
        now = s.scalar(text("SELECT clock_timestamp()"))
        assert finance_admin.verify(s) == []
        exposure = finance_admin.account_exposure(s, now)
        found = finance_admin.anomalies(s, now, config.limits)
    assert {row["account_id"] for row in exposure} == {str(kept)}
    assert [(row["period"], row["exposure_microusd"]) for row in exposure] == [("day", r), ("month", r)]
    assert found == []
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.finance_reservations WHERE account_id IS NULL")) == 3

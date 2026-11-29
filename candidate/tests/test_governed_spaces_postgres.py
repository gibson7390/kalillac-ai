"""Phase 4C.3B S2: the real Space runner under governance, on disposable PostgreSQL 16 with synthetic data.

Real application paths only: kalillac_spaces.router (the HTTP API and run_transaction), the real repository work
functions, the real models and migrations, and the dedicated governed engine of kalillac_db.governed. Independent
evidence: the PostgreSQL statement log, the wire-protocol proxy, an observer connection and durable rows.
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import timedelta

import psycopg
import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import make_url

import app_fastapi_candidate as app
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures
from kalillac_accounts.quota import UsageQuota
from kalillac_accounts.usage_limits import UsageLimits
from kalillac_db import governed
from kalillac_db.models import Message
from kalillac_routing.request_budget import RequestBudget, RequestCancelled, RequestDeadlineExceeded
from kalillac_spaces import repository as repo
from kalillac_spaces.router import bound_phase, run_transaction
from space_files_pg_support import drop_postgres_world, make_postgres_world
from spaces_test_support import SETTINGS, build_app, client, headers, new_request_id
from test_spaces_chat import provider  # noqa: F401  (fixture: request limits and a provider-free chat)


def _governed_params(admin_url, dbname, app_name, port=None):
    u = make_url(admin_url)
    return {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": str(port or u.port), "dbname": dbname,
            "user": u.username, "password": u.password or "", "target_session_attrs": "any",
            "load_balance_hosts": "disable", "gssencmode": "disable", "sslmode": "disable",
            "application_name": app_name}


@pytest.fixture()
def space_world(cluster, monkeypatch, provider):  # noqa: F811
    """A real Space schema database (the application's models) with four synthetic accounts, its Space router's
    transactions on a dedicated governed engine. `through(proxy)` re-points the governed engine at a proxy."""
    assert os.environ.get("KALILLAC_TEST_GOVERNED_SPACES") != "1", "this module builds its own governed engines"
    w = make_postgres_world(cluster.admin_url)
    plain_factory = w.factory
    monkeypatch.setattr(app, "_usage_quota", UsageQuota(
        UsageLimits(20, 40), session_factory=lambda: plain_factory, settings=SETTINGS, clock=w.clock))
    w.app_name = "s2g" + uuid.uuid4().hex[:8]
    engines = []

    def through(port=None, **pool):
        eng = governed.GovernedEngine(_governed_params(cluster.admin_url, w.database, w.app_name, port),
                                      **{**governed.GOVERNED_POOL, **pool})
        engines.append(eng)
        w.governed_engine = eng
        w.factory = governed.GovernedSessionFactory(plain_factory, eng)
        return eng
    w.plain_factory, w.through = plain_factory, through
    through()
    try:
        yield w
    finally:
        for eng in engines:
            eng.sa.dispose()
        w.governed_engine = None
        drop_postgres_world(w)


def _new_space(api, key="a"):
    r = api.post("/api/spaces", json={"name": "S2", "instructions": ""}, headers=headers(key))
    assert r.status_code == 201, r.text
    sid = r.json()["space"]["id"]
    r = api.post(f"/api/spaces/{sid}/conversations", json={}, headers=headers(key))
    assert r.status_code == 201, r.text
    return sid, r.json()["conversation"]["id"]


def _send(api, sid, cid, message, request_id, key="a"):
    return api.post(f"/api/spaces/{sid}/conversations/{cid}/messages",
                    json={"message": message, "client_request_id": request_id}, headers=headers(key))


# --- the real HTTP Space flow ------------------------------------------------------------------------------------
def test_s2_real_space_send_and_same_key_replay_run_governed(space_world, log, record):
    w = space_world
    calls = []

    async def generate(request, *, user_id, lock_key, message, history, workspace, budget, finalize):
        calls.append(message)
        return await finalize("Echo: " + message)

    styles = []
    event.listen(w.governed_engine.sa, "before_cursor_execute",
                 lambda conn, cur, st, p, ctx, many: styles.append((ctx.execute_style.name, st.split()[0].upper())))
    off = log.offset()
    with client(build_app(w, generate=generate)) as api:
        sid, cid = _new_space(api)
        rid = new_request_id()
        first = _send(api, sid, cid, "hello s2", rid)
        replay = _send(api, sid, cid, "hello s2", rid)
    got = harness.ServerLog.statements(log.since(off), app=w.app_name)
    with w.plain_factory() as s:
        saved = s.scalar(select(func.count()).select_from(Message).where(Message.content == "hello s2"))
    record(first=first.status_code, replay=replay.status_code, generate_calls=len(calls),
           governed_attempts=w.governed_engine.attempts, governed_commits=sum(1 for _, t in got if t == "COMMIT"),
           execute_styles=sorted(set(styles)), saved=saved)
    assert first.status_code in (200, 201) and replay.status_code in (200, 201)
    assert first.json()["assistant_message"]["content"] == replay.json()["assistant_message"]["content"]
    assert len(calls) == 1 and saved == 1                            # replayed, never generated or saved twice
    assert w.governed_engine.attempts >= 4 and any(t == "COMMIT" for _, t in got)
    assert all(style in ("EXECUTE", "INSERTMANYVALUES", "EXECUTEMANY") for style, _ in styles)


@pytest.mark.parametrize("variant,action", [("server-committed", "forward_swallow"),
                                            ("server-rolled-back", "drop_close")])
def test_s2_lost_commit_ack_on_finish_send(space_world, proxy, variant, action, record):  # noqa: F811
    """The save transaction's COMMIT acknowledgement is lost. The send answers 503 and nothing retries; a later
    same-key send by the client replays the saved exchange, or (rolled back) saves exactly one."""
    w = space_world
    p = proxy()
    w.through(port=p.port)
    calls = []

    async def generate(request, *, user_id, lock_key, message, history, workspace, budget, finalize):
        calls.append(message)
        if len(calls) == 1:
            p.rules.append(harness.sql_rule(r"^COMMIT", action))   # the next COMMIT is the save's
        return await finalize("Echo: " + message)

    with client(build_app(w, generate=generate)) as api:
        sid, cid = _new_space(api)
        rid = new_request_id()
        first = _send(api, sid, cid, "lost ack " + variant, rid)
        with w.plain_factory() as s:
            after_first = s.scalar(select(func.count()).select_from(Message)
                                   .where(Message.content == "lost ack " + variant))
        again = _send(api, sid, cid, "lost ack " + variant, rid)
    with w.plain_factory() as s:
        final = s.scalar(select(func.count()).select_from(Message).where(Message.content == "lost ack " + variant))
    record(variant=variant, first=(first.status_code, first.json()), after_first=after_first,
           again=again.status_code, final=final, generate_calls=len(calls))
    assert first.status_code == 503 and first.json() == {"error": "database_unavailable"}
    assert after_first == (1 if variant == "server-committed" else 0)
    assert again.status_code in (200, 201) and final == 1
    assert len(calls) == (1 if variant == "server-committed" else 2)   # replayed, or new work exactly once


# --- run_transaction mappings with the real repository ----------------------------------------------------------
def _space_and_conversation(w):
    with w.plain_factory() as s, s.begin():
        space = repo.create_space(s, w.users["a"], "map", "", w.clock())
        conversation = repo.create_conversation(s, w.users["a"], space.id, "map", w.clock())
        return space.id, conversation.id


def test_s2_budget_deadline_and_cancellation_raise_the_budgets_own_errors(space_world, record):
    w = space_world
    sid, cid = _space_and_conversation(w)

    def work(s):
        return repo.get_space(s, w.users["a"], sid).id

    ok = run_transaction(lambda: w.factory, work, w.budget(30), 3.0)

    def expire(s):
        w.advance(31)                                            # the budget's absolute deadline passes in work
        return repo.get_space(s, w.users["a"], sid).id
    with pytest.raises(RequestDeadlineExceeded):
        run_transaction(lambda: w.factory, expire, w.budget(30), 3.0)

    budget = w.budget(30)

    def cancel(s):
        budget.cancel()
        return repo.get_space(s, w.users["a"], sid).id
    with pytest.raises(RequestCancelled):
        run_transaction(lambda: w.factory, cancel, budget, 3.0)

    sub_ms = w.budget(30)

    def nearly(s):
        w.advance(30 - 0.0005)                                   # 0.5 ms left: ensure_open() would still pass
        return repo.get_space(s, w.users["a"], sid).id
    with pytest.raises(RequestDeadlineExceeded):
        run_transaction(lambda: w.factory, nearly, sub_ms, 3.0)
    record(ok=str(ok))
    assert ok == sid


def test_s2_cleanup_attempt_is_bounded_by_its_cap(space_world, record):
    """No-request cleanup (budget None): the deadline is now + cap; a refusal is a database failure (503)."""
    w = space_world
    sid, cid = _space_and_conversation(w)
    t0 = time.monotonic()
    with pytest.raises(Exception) as err:
        run_transaction(lambda: w.factory, lambda s: s.execute(text("SELECT pg_sleep(2)")), None, 0.5)
    elapsed = time.monotonic() - t0
    record(error=type(err.value).__name__, elapsed=elapsed)
    assert not isinstance(err.value, (RequestDeadlineExceeded, RequestCancelled)) and elapsed < 1.5


def test_s2_bound_phase_cap_preserved_and_refreshed_when_the_deadline_binds(space_world, log, record):
    w = space_world
    sid, cid = _space_and_conversation(w)
    seen = {}

    def work(s):
        seen["cap_binds"] = s.execute(text("SELECT current_setting('statement_timeout')")).scalar()
        return True
    run_transaction(lambda: w.factory, work, w.budget(30), 3.0)

    def near(s):
        w.advance(30 - 1.2)                                       # 1.2 s left, below the 3 s cap
        seen["deadline_binds"] = s.execute(text("SELECT current_setting('statement_timeout')")).scalar()
        return True
    run_transaction(lambda: w.factory, near, w.budget(30), 3.0)
    record(**seen)
    assert seen["cap_binds"] == "3s"
    assert int(seen["deadline_binds"].rstrip("ms")) <= 1202      # lowered to the remaining time, cap still applies


def test_s2_a_timeout_set_in_another_form_is_refreshed_before_the_next_statement(space_world, record):
    """Defensive rule: no code inside a Space transaction sets a timeout in another form today (V1, quota and
    registration set '3s' only in their own, ungoverned transactions). If such code ran inside one, the recorded
    limits are cleared and the next statement is refreshed to min(remaining, cap). The ungoverned baseline keeps the
    larger value until the next bound_phase."""
    w = space_world
    sid, cid = _space_and_conversation(w)

    def observe(seen):
        def work(s):
            w.advance(30 - 1.2)                                   # 1.2 s left, below both the cap and '3s'
            s.execute(text("SET LOCAL lock_timeout = '3s'"))
            s.execute(text("SET LOCAL statement_timeout = '3s'"))
            seen["lock"] = s.execute(text("SELECT current_setting('lock_timeout')")).scalar()
            seen["statement"] = s.execute(text("SELECT current_setting('statement_timeout')")).scalar()
            return True
        return work
    governed_seen, baseline_seen = {}, {}
    run_transaction(lambda: w.factory, observe(governed_seen), w.budget(30), 3.0)
    run_transaction(lambda: w.plain_factory, observe(baseline_seen), w.budget(30), 3.0)
    record(governed=governed_seen, baseline=baseline_seen)
    assert baseline_seen == {"lock": "3s", "statement": "3s"}     # the control: the larger value stays in force
    for value in governed_seen.values():
        assert value.endswith("ms") and int(value[:-2]) <= 1202  # refreshed to the remaining time


# --- acquisition: late connect, cancellation, pool capacity -------------------------------------------------------
def test_s2_late_connect_result_and_cancellation_during_connect(space_world, proxy, record):  # noqa: F811
    w = space_world
    sid, cid = _space_and_conversation(w)
    p = proxy()
    eng = w.through(port=p.port)
    eng.warm_up()
    eng.sa.dispose()                                             # force a fresh connect for the next attempt
    p.startup_delay = 1.0
    real = RequestBudget(duration_seconds=0.5, max_model_attempts=1, max_search_attempts=1)
    t0 = time.monotonic()
    with pytest.raises(RequestDeadlineExceeded):
        run_transaction(lambda: w.factory, lambda s: repo.get_space(s, w.users["a"], sid), real, 3.0)
    late = time.monotonic() - t0
    eng.sa.dispose()
    p.startup_delay = 1.0
    cancelled = RequestBudget(duration_seconds=10, max_model_attempts=1, max_search_attempts=1)
    threading.Timer(0.3, cancelled.cancel).start()
    with pytest.raises(RequestCancelled):
        run_transaction(lambda: w.factory, lambda s: repo.get_space(s, w.users["a"], sid), cancelled, 3.0)
    record(late_connect_elapsed=late, checked_out=eng.sa.pool.checkedout())
    assert eng.sa.pool.checkedout() == 0


def test_s2_pool_capacity_after_failed_checkouts(space_world, record):
    w = space_world
    sid, cid = _space_and_conversation(w)
    eng = w.governed_engine
    failures = {"left": 2}

    def failing(dbapi_connection, rec, proxy_):
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("synthetic checkout failure")
    event.listen(eng.sa.pool, "checkout", failing)
    for _ in range(2):
        with pytest.raises(Exception):
            run_transaction(lambda: w.factory, lambda s: repo.get_space(s, w.users["a"], sid), w.budget(30), 3.0)
    event.remove(eng.sa.pool, "checkout", failing)
    barrier, results = threading.Barrier(2), []

    def concurrent():
        def work(s):
            barrier.wait(5)                                       # both hold a connection at the same time
            return repo.get_space(s, w.users["a"], sid).id
        results.append(run_transaction(lambda: w.factory, work, w.budget(30), 3.0))
    threads = [threading.Thread(target=concurrent) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    record(results=len(results), checked_out=eng.sa.pool.checkedout(), owner_map=len(eng.sa.pool._kalillac_map()))
    assert results == [sid, sid] and eng.sa.pool.checkedout() == 0 and len(eng.sa.pool._kalillac_map()) == 0


# --- end-to-end NC-12 through the real driver and protocol --------------------------------------------------------
@pytest.mark.parametrize("expired", [True, False], ids=["resumed-after-expiry", "resumed-in-time"])
def test_s2_nc12_commit_generator_created_in_time_and_resumed_late(make_engine, proxy, expired, record):
    p = proxy()
    eng = make_engine(port=p.port)
    clock = [1000.0]
    seen = {}

    def work(s):
        s.execute(text("INSERT INTO items (note) VALUES (:n)"), {"n": f"nc12-{expired}"})
        a = governed.current_attempt()
        raw = a.current
        a.phase, a.token = "committing", raw                    # as the owner's root commit would
        gen = raw._commit_gen()                                  # the real driver's COMMIT generator, created now
        seen["mark"] = p.mark()
        if expired:
            clock[0] += 10.0                                     # the deadline passes before the first resume
        try:
            raw.wait(gen)                                        # first resume: G1 checks here
            seen["resumed"] = "sent"
        except governed.DeadlineExceeded:
            seen["resumed"] = "refused"
        seen["messages"] = [m for t, m in harness.frontend(p, seen["mark"]) if t == "Q"]
        clock[0] = 1000.0 if not expired else clock[0]

    try:
        out = governed.run_governed(eng, work, deadline_s=5, cap=3, clock=lambda: clock[0], space_shape=False)
        outcome = out.outcome
    except governed.GovernedError as e:
        outcome = type(e).__name__
    record(expired=expired, outcome=outcome, **seen)
    if expired:
        assert seen["resumed"] == "refused" and "COMMIT" not in seen["messages"]
    else:
        assert seen["resumed"] == "sent" and "COMMIT" in seen["messages"] and outcome == "committed"


# --- role and target; isolation from P1, P2 and P3 callers -------------------------------------------------------
@pytest.fixture()
def migrated_world(cluster, monkeypatch):
    from registration_test_support import postgres_world
    assert os.environ.get("KALILLAC_TEST_GOVERNED_SPACES") != "1"
    with postgres_world(monkeypatch, active=False) as w:
        yield w


def test_s2_governed_engine_uses_the_intended_runtime_role_and_target(migrated_world, record):
    w = migrated_world
    u = make_url(os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"])
    runtime = make_url(w.runtime_engine.url)
    eng = governed.GovernedEngine({"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": str(u.port),
                                   "dbname": runtime.database, "user": runtime.username,
                                   "password": runtime.password, "target_session_attrs": "any",
                                   "load_balance_hosts": "disable", "gssencmode": "disable", "sslmode": "disable",
                                   "application_name": "kalillac-spaces-governed"}, **governed.GOVERNED_POOL)
    try:
        eng.warm_up()
        identity_sql = ("SELECT current_user, session_user, current_database(), inet_server_port(),"
                        " current_setting('application_name')")
        governed_identity = governed.run_governed(
            eng, lambda s: tuple(s.execute(text(identity_sql)).one()), space_shape=False).result
        with w.runtime_engine.connect() as c:
            p1_identity = tuple(c.execute(text(identity_sql)).one())
    finally:
        eng.sa.dispose()
    record(governed=governed_identity, p1=p1_identity)
    assert governed_identity[:4] == p1_identity[:4] == (w.names["app"], w.names["app"], runtime.database, u.port)
    assert governed_identity[4] == "kalillac-spaces-governed"


def test_s2_p1_and_p3_callers_unchanged_while_the_governed_module_is_active(migrated_world, cluster, record):
    w = migrated_world
    from psycopg import _cursor_base, _pipeline_base
    installed = (_cursor_base.BaseCursor._execute_send is governed._g2,
                 _pipeline_base.BasePipeline.__init__ is governed._pipeline_init)
    results = {}
    with w.runtime_engine.begin() as c:                           # P1: SQLAlchemy executemany and raw driver modes
        raw = c.connection.dbapi_connection
        raw.cursor().executemany("SELECT %s", [(1,), (2,)])
        with raw.pipeline():
            cur = raw.cursor()
            cur.execute("SELECT 41 + 1")
        results["p1_pipeline"] = cur.fetchone()[0]
        results["p1_client_cursor"] = psycopg.ClientCursor(raw).execute("SELECT 7").fetchone()[0]
        results["p1_server_cursor"] = list(raw.cursor(name="s2p1").execute("SELECT 8"))[0][0]
    with w.engine.connect() as c:                                 # P3: the registration engine and its role
        results["p3_role"] = c.execute(text("SELECT current_user")).scalar()
    record(installed=installed, **results)
    assert installed == (True, True)
    assert results["p1_pipeline"] == 42 and results["p1_client_cursor"] == 7 and results["p1_server_cursor"] == 8
    assert results["p3_role"] == w.names["registration"]


# --- S2 final correction: shutdown through the real HTTP API ---------------------------------------------------------
def test_s2f_space_send_on_a_shut_down_engine_is_503(space_world, record):
    """A Space send after the governed engine is shut down answers 503 database_unavailable; the provider is never
    called and nothing is saved."""
    w = space_world
    calls = []

    async def generate(request, *, user_id, lock_key, message, history, workspace, budget, finalize):
        calls.append(message)
        return await finalize("synthetic response")

    with client(build_app(w, generate=generate, new_budget=w.budget)) as api:
        sid, cid = _new_space(api)
        w.governed_engine.close()
        r = _send(api, sid, cid, "s2f shut down", new_request_id())
    with w.plain_factory() as s:
        saved = s.scalar(select(func.count()).select_from(Message).where(Message.content == "s2f shut down"))
    record(status=r.status_code, body=r.json(), generate_calls=len(calls), saved=saved)
    assert r.status_code == 503 and r.json() == {"error": "database_unavailable"}
    assert calls == [] and saved == 0

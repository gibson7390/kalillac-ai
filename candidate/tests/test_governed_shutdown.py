"""Phase 4C.3B S2 final correction: the shutdown admission fence.

An attempt that completed checkout before GovernedEngine.close() owns its transaction and drains under the accepted
policy: its statements run, its ROLLBACK is always admitted, an admitted COMMIT's result is read, and its connection
is invalidated on release. Every acquisition still pending at close() is refused wherever it is (queue entry and
every wait slice, connect, the physical connection return, first-connect initialization, the checkout ping and
checkout completion) without admitting setup or business SQL. After dispose_governed_engine() the process accessor
refuses until an explicit application lifecycle start (begin_governed_lifecycle). Refusals map to 503.

Independent evidence: the wire-protocol proxy (frontend messages after a mark), the PostgreSQL statement log, an
observer's durable rows and pg_stat_activity, and the pools' own owner maps. Disposable PostgreSQL 16, synthetic data.
"""
import threading
import time

import pytest
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures
from kalillac_routing.request_budget import RequestBudget
from kalillac_spaces.router import run_transaction

SENDS = {"Q", "P", "B", "D", "E", "S", "H", "F", "C", "d", "c", "f"}   # every frontend message but Terminate (X)


def _budget(seconds=12):
    return RequestBudget(duration_seconds=seconds, max_model_attempts=1, max_search_attempts=1)


def _sends(p, mark):
    return [(t, m) for t, m in harness.frontend(p, mark) if t in SENDS]


def _backends(observer, app):
    deadline = time.monotonic() + 3
    while True:
        n = observer.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                             (app,)).fetchone()[0]
        if n == 0 or time.monotonic() > deadline:
            return n
        time.sleep(0.05)


def _call(results, key, factory, work, budget=None):
    try:
        results[key] = run_transaction(lambda: factory, work, budget or _budget(), 3.0)
    except BaseException as e:                       # noqa: BLE001
        results[key] = type(e).__name__


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_s2f_shutdown_while_a_physical_acquisition_is_pending_admits_no_sql(make_engine, proxy, log, observer,
                                                                           warm, monkeypatch, record):
    """The reviewer's schedules: the request's physical connection completes its startup handshake, the engine is
    closed, then the connection is returned. Cold: no BEGIN or initialization probe. Warm (initialized dialect,
    empty pool): no business SQL and no COMMIT."""
    p = proxy()
    engine = make_engine(port=p.port, warm=warm, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    old_pool = engine.sa.pool
    if warm:
        old_pool.dispose()                           # initialized dialect; the next request must connect physically
    live, resume = threading.Event(), threading.Event()
    real = governed.GovernedConnection.connect
    seen, results = {}, {}
    note = f"s2f-pending-{'warm' if warm else 'cold'}"

    def connect(*a, **kw):
        conn = real(*a, **kw)
        seen.update(conn=conn, mark=p.mark())
        live.set()
        assert resume.wait(6)
        return conn

    def work(s):
        seen["business"] = True
        s.execute(text("INSERT INTO items (note) VALUES (:n)"), {"n": note})
        return "committed"
    monkeypatch.setattr(governed.GovernedConnection, "connect", staticmethod(connect))
    off = log.offset()
    t = threading.Thread(target=_call, args=(results, "result", factory, work))
    t.start()
    try:
        assert live.wait(6)
        engine.close()
    finally:
        resume.set()
        t.join(10)
    monkeypatch.undo()
    sent = _sends(p, seen["mark"])
    statements = harness.statements(log, off, engine.app)
    durable = harness.rows(observer, note)
    backends = _backends(observer, engine.app)
    record(case="warm" if warm else "cold", result=results["result"], sends_after_return=sent,
           server_statements=statements, business=seen.get("business", False), durable=durable,
           connection_closed=seen["conn"].closed, old_pool_owners=len(old_pool._kalillac_map()),
           checked_out=engine.sa.pool.checkedout(), backends=backends)
    assert results["result"] == "Refused" and not seen.get("business")
    assert sent == [] and statements == [] and durable == 0          # no setup, no business SQL, no COMMIT
    assert seen["conn"].closed and not old_pool._kalillac_map() and engine.sa.pool.checkedout() == 0
    assert backends == 0


def test_s2f_a_queue_waiter_at_shutdown_is_refused_while_the_owned_transaction_drains(make_engine, log, observer,
                                                                                    record):
    engine = make_engine(pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    inside, release = threading.Event(), threading.Event()
    results, seen = {}, {}

    def owner_work(s):
        s.execute(text("INSERT INTO items (note) VALUES ('s2f-drain-owner')"))
        seen["owner"] = governed.current_attempt()
        inside.set()
        release.wait(6)
        return "owner-committed"

    def waiter_work(s):
        seen["waiter_business"] = True
        s.execute(text("INSERT INTO items (note) VALUES ('s2f-drain-waiter')"))
    owner = threading.Thread(target=_call, args=(results, "owner", factory, owner_work))
    owner.start()
    assert inside.wait(6)
    waiter = threading.Thread(target=_call, args=(results, "waiter", factory, waiter_work))
    waiter.start()
    time.sleep(0.2)                                   # the waiter is in the queue-wait loop (pool of one, in use)
    t0 = time.monotonic()
    engine.close()
    waiter.join(5)
    waiter_refused_after = time.monotonic() - t0
    release.set()
    owner.join(10)
    a = seen["owner"]
    record(results=results, waiter_refused_after=waiter_refused_after, owner_outcome=a.final_outcome,
           owner_disposition=a.disposition, owner_rows=harness.rows(observer, "s2f-drain-owner"),
           waiter_rows=harness.rows(observer, "s2f-drain-waiter"), backends=_backends(observer, engine.app))
    assert results["waiter"] == "Refused" and waiter_refused_after < 0.3 and not seen.get("waiter_business")
    assert results["owner"] == "owner-committed" and a.final_outcome == "committed"     # the accepted drain
    assert harness.rows(observer, "s2f-drain-owner") == 1 and harness.rows(observer, "s2f-drain-waiter") == 0
    assert a.disposition == "invalidated" and _backends(observer, engine.app) == 0


def test_s2f_shutdown_between_dequeue_and_checkout_completion_is_refused_before_the_ping(make_engine, proxy, log,
                                                                                       record):
    """The record has left the queue when the engine closes: the checkout ping and checkout completion refuse."""
    p = proxy()
    engine = make_engine(port=p.port, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    seen, results = {}, {}

    def close_on_dequeue(pool, rec):
        seen["mark"] = p.mark()
        engine.close()
    governed.TEST_HOOKS["on_queue_get"] = close_on_dequeue
    off = log.offset()
    _call(results, "result", factory, lambda s: seen.setdefault("business", True))
    governed.TEST_HOOKS["on_queue_get"] = None
    sent = _sends(p, seen["mark"])
    record(result=results["result"], sends_after_close=sent, business=seen.get("business", False),
           statements=harness.statements(log, off, engine.app))
    assert results["result"] == "Refused" and not seen.get("business")
    assert all(t == "Q" and m == "ROLLBACK" for t, m in sent)        # at most the always-admitted ROLLBACK
    assert engine.sa.pool.checkedout() == 0


def test_s2f_an_owned_transaction_rolls_back_after_shutdown(make_engine, log, observer, record):
    engine = make_engine(pool_size=1)
    factory = governed.GovernedSessionFactory(None, engine)
    seen = {}

    class Planted(Exception):
        pass

    def work(s):
        s.execute(text("INSERT INTO items (note) VALUES ('s2f-rollback')"))
        seen["attempt"] = governed.current_attempt()
        engine.close()
        raise Planted()
    off = log.offset()
    with pytest.raises(Planted):
        run_transaction(lambda: factory, work, _budget(), 3.0)
    a = seen["attempt"]
    statements = harness.statements(log, off, engine.app)
    record(outcome=a.final_outcome, rollback_ack=a.rollback_ack, disposition=a.disposition, statements=statements)
    assert "ROLLBACK" in statements and a.rollback_ack and a.final_outcome == "confirmed_rollback"
    assert harness.rows(observer, "s2f-rollback") == 0 and a.disposition == "invalidated"


def test_s2f_an_admitted_commit_resolves_after_shutdown(make_engine, proxy, log, observer, record):
    """Shutdown lands while an owned transaction's COMMIT is on the wire: its result is still read (committed)."""
    p = proxy()
    engine = make_engine(port=p.port, pool_size=1)
    factory = governed.GovernedSessionFactory(None, engine)
    seen = {}

    def commit_then_close(st, mtype, payload):
        if mtype == "Q" and payload.startswith(b"COMMIT") and "closed" not in seen:
            seen["closed"] = True
            threading.Timer(0.1, engine.close).start()
            return ("delay_reply", 0.4)
        return None
    p.rules.append(commit_then_close)

    def work(s):
        s.execute(text("INSERT INTO items (note) VALUES ('s2f-admitted-commit')"))
        seen["attempt"] = governed.current_attempt()
        return "done"
    result = run_transaction(lambda: factory, work, _budget(), 3.0)
    a = seen["attempt"]
    record(result=result, outcome=a.final_outcome, closed=engine.closed, disposition=a.disposition,
           durable=harness.rows(observer, "s2f-admitted-commit"))
    assert result == "done" and a.final_outcome == "committed" and engine.closed
    assert harness.rows(observer, "s2f-admitted-commit") == 1 and a.disposition == "invalidated"


def test_s2f_the_process_accessor_refuses_after_shutdown_until_a_lifecycle_begins(make_engine, monkeypatch, record):
    engine = make_engine(warm=False)
    monkeypatch.setattr(governed, "_ENGINE", engine)
    monkeypatch.setattr(governed, "_SHUT_DOWN", False)
    created = []
    real_engine = governed.GovernedEngine

    def counting(*a, **kw):
        created.append(1)
        return real_engine(*a, **kw)
    monkeypatch.setattr(governed, "load_governed_params", lambda: engine.params)
    monkeypatch.setattr(governed, "GovernedEngine", counting)
    governed.dispose_governed_engine()
    refusals = []
    for _ in range(3):
        with pytest.raises(governed.Refused) as err:
            governed.get_governed_engine()
        refusals.append(str(err.value))
    assert engine.closed and created == [] and governed._ENGINE is None
    governed.begin_governed_lifecycle()               # the application's startup event
    successor = governed.get_governed_engine()
    try:
        value = run_transaction(lambda: governed.GovernedSessionFactory(None, successor),
                                lambda s: s.execute(text("SELECT 17")).scalar_one(), _budget(), 3.0)
    finally:
        governed.dispose_governed_engine()
        monkeypatch.setattr(governed, "_SHUT_DOWN", False)
    record(refusals=refusals, created=len(created), value=value, successor_is_new=successor is not engine)
    assert created == [1] and successor is not engine and value == 17


"""Phase 4C.3B S2 correction (S2-1): the first governed Space transaction's start-up is bound to that request.

The warm-up (the first physical connection and SQLAlchemy's first-connect initialization) runs inside the original
request's deadline and cancellation, or inside a cleanup's own cap. Every schedule here stops the request at the
actual physical connection return boundary, during initialization, or while another caller holds the first-use gate.

Independent evidence: the wire-protocol proxy (every frontend message after a mark), the PostgreSQL statement log,
pg_stat_activity through an observer, and the pool's own counters. Disposable PostgreSQL 16, synthetic data.
"""
import threading
import time

import pytest
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures
from kalillac_routing.request_budget import RequestBudget, RequestCancelled, RequestDeadlineExceeded
from kalillac_spaces.router import run_transaction

SENDS = {"Q", "P", "B", "D", "E", "S", "H", "F", "C", "d", "c", "f"}   # everything but Terminate (X)


def _budget(seconds, clock=None):
    kw = {"clock": clock} if clock is not None else {}
    return RequestBudget(duration_seconds=seconds, max_model_attempts=1, max_search_attempts=1, **kw)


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


def _select_one(session):
    return session.execute(text("SELECT 1")).scalar_one()


@pytest.mark.parametrize("stop", ["deadline", "cancellation"])
def test_s2c_cold_request_stopped_at_connect_return_sends_nothing(make_engine, proxy, log, observer, monkeypatch,
                                                                  stop, record):
    """The reviewer's schedules: the request stops immediately after the physical connection returns."""
    p = proxy()
    engine = make_engine(port=p.port, warm=False, pool_size=2)
    factory = governed.GovernedSessionFactory(None, engine)
    now = [1000.0]
    b = _budget(1.0, clock=lambda: now[0])
    original = governed.GovernedConnection.connect
    seen = {}

    def connect_then_stop(*args, **kwargs):
        conn = original(*args, **kwargs)
        seen["kind"] = governed.current_attempt().kind
        seen["mark"] = p.mark()
        if stop == "deadline":
            now[0] += 2
        else:
            b.cancel()
        return conn
    monkeypatch.setattr(governed.GovernedConnection, "connect", staticmethod(connect_then_stop))
    off = log.offset()
    error = RequestDeadlineExceeded if stop == "deadline" else RequestCancelled
    with pytest.raises(error):
        run_transaction(lambda: factory, lambda s: pytest.fail("business work must never run"), b, 3.0)
    sent = _sends(p, seen["mark"])
    statements = harness.statements(log, off, engine.app)
    monkeypatch.undo()
    backends = _backends(observer, engine.app)
    record(stop=stop, startup_kind=seen["kind"], sends_after_connect=sent, server_statements=statements,
           warmed=engine.warmed, checked_out=engine.sa.pool.checkedout(), backends=backends)
    assert seen["kind"] == "startup"
    assert sent == [] and statements == []           # no BEGIN, no initialization probe, nothing at all
    assert engine.warmed is False and engine.sa.pool.checkedout() == 0 and backends == 0

    # Cold start still works for a live request, and capacity is intact afterwards.
    off = log.offset()
    assert run_transaction(lambda: factory, _select_one, _budget(10), 3.0) == 1
    got = harness.statements(log, off, engine.app)
    assert engine.warmed is True and "select pg_catalog.version()" in got and "COMMIT" in got
    assert engine.sa.pool.checkedout() == 0


@pytest.mark.parametrize("stop", ["deadline", "cancellation"])
def test_s2c_cold_request_stopped_during_initialization_sends_no_further_probe(make_engine, proxy, log, stop,
                                                                              record):
    """The request stops while its BEGIN is on the wire: no initialization probe follows it."""
    p = proxy()
    engine = make_engine(port=p.port, warm=False)
    factory = governed.GovernedSessionFactory(None, engine)
    now = [1000.0]
    b = _budget(5.0, clock=lambda: now[0])
    seen = {}

    def stop_on_begin(st, mtype, payload):
        if mtype == "Q" and payload.startswith(b"BEGIN") and "mark" not in seen:
            seen["mark"] = p.mark()
            if stop == "deadline":
                now[0] += 10
            else:
                b.cancel()
        return None
    p.rules.append(stop_on_begin)
    error = RequestDeadlineExceeded if stop == "deadline" else RequestCancelled
    with pytest.raises(error):
        run_transaction(lambda: factory, lambda s: pytest.fail("business work must never run"), b, 3.0)
    after = _sends(p, seen["mark"])
    record(stop=stop, sends_after_begin=after, warmed=engine.warmed, checked_out=engine.sa.pool.checkedout())
    assert not any(t == "P" for t, _ in after)       # no initialization probe after the stop
    assert all(t == "Q" and m == "ROLLBACK" for t, m in after)   # at most the always-admitted ROLLBACK
    assert engine.warmed is False and engine.sa.pool.checkedout() == 0
    assert run_transaction(lambda: factory, _select_one, _budget(10), 3.0) == 1


def test_s2c_waiters_behind_initialization_are_bounded_by_their_own_requests(make_engine, proxy, observer, record):
    """Two distinct factory wrappers share the engine's one first-use gate. While a live request warms through a
    slow connect, a waiter's own deadline (504) and another's cancellation (499) end their waits; neither connects.
    The warmer then completes and a later caller finds the engine warm."""
    p = proxy()
    p.startup_delay = 1.0
    engine = make_engine(port=p.port, warm=False, pool_size=2)
    wrappers = [governed.GovernedSessionFactory(None, engine) for _ in range(3)]
    assert wrappers[0] is not wrappers[1]
    results = {}

    def warmer():
        try:
            results["warmer"] = run_transaction(lambda: wrappers[0], _select_one, _budget(10), 3.0)
        except BaseException as e:                       # noqa: BLE001
            results["warmer"] = type(e).__name__
    t = threading.Thread(target=warmer)
    t.start()
    started = time.monotonic()
    while not (engine._warm_lock.locked() and len(engine.connect_log) >= 1):   # the warmer is connecting
        assert time.monotonic() - started < 2
        time.sleep(0.005)
    connects_before = len(engine.connect_log)

    t0 = time.monotonic()
    with pytest.raises(RequestDeadlineExceeded):
        run_transaction(lambda: wrappers[1], lambda s: pytest.fail("never runs"), _budget(0.25), 3.0)
    deadline_wait = time.monotonic() - t0

    cancelled = _budget(10)
    threading.Timer(0.2, cancelled.cancel).start()
    t0 = time.monotonic()
    with pytest.raises(RequestCancelled):
        run_transaction(lambda: wrappers[2], lambda s: pytest.fail("never runs"), cancelled, 3.0)
    cancel_wait = time.monotonic() - t0
    connects_by_waiters = len(engine.connect_log) - connects_before

    t.join(10)
    later = run_transaction(lambda: wrappers[2], _select_one, _budget(10), 3.0)
    record(deadline_wait=deadline_wait, cancel_wait=cancel_wait, connects_by_waiters=connects_by_waiters,
           warmer=results.get("warmer"), later=later, accepts=p.accepts, checked_out=engine.sa.pool.checkedout())
    assert 0.2 <= deadline_wait < 0.6 and 0.15 <= cancel_wait < 0.6
    assert connects_by_waiters == 0
    assert results["warmer"] == 1 and later == 1 and engine.warmed
    assert engine.sa.pool.checkedout() == 0


def test_s2c_a_failed_warmer_leaves_the_next_caller_to_warm_within_its_own_bounds(make_engine, proxy, observer,
                                                                                  record):
    p = proxy()
    p.startup_delay = 0.8
    engine = make_engine(port=p.port, warm=False, pool_size=2)
    factory = governed.GovernedSessionFactory(None, engine)
    results = {}

    def short():
        try:
            run_transaction(lambda: factory, _select_one, _budget(0.3), 3.0)
            results["short"] = "committed"
        except BaseException as e:                       # noqa: BLE001
            results["short"] = type(e).__name__
    t = threading.Thread(target=short)
    t.start()
    while not engine._warm_lock.locked():
        time.sleep(0.005)
    # The second caller waits behind the gate, then warms on its own (also delayed) connection within its budget.
    second = run_transaction(lambda: factory, _select_one, _budget(10), 3.0)
    t.join(10)
    backends = observer.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                                (engine.app,)).fetchone()[0]
    record(short=results["short"], second=second, warmed=engine.warmed, backends=backends,
           checked_out=engine.sa.pool.checkedout())
    assert results["short"] == "RequestDeadlineExceeded"   # the late connection was closed before any listener
    assert second == 1 and engine.warmed and engine.sa.pool.checkedout() == 0
    assert backends <= 2


def test_s2c_cold_cleanup_is_bounded_by_its_cap(make_engine, proxy, log, record):
    """No request (cleanup): warm-up and work share one absolute deadline, now plus the cap; a refusal is a
    database failure (503), never 504 or 499."""
    p = proxy()
    p.startup_delay = 1.0
    engine = make_engine(port=p.port, warm=False)
    factory = governed.GovernedSessionFactory(None, engine)
    mark, off = p.mark(), log.offset()
    t0 = time.monotonic()
    with pytest.raises(governed.DeadlineExceeded) as err:
        run_transaction(lambda: factory, lambda s: pytest.fail("never runs"), None, 0.5)
    elapsed = time.monotonic() - t0
    sent = _sends(p, mark)
    record(error=type(err.value).__name__, elapsed=elapsed, sends=sent,
           statements=harness.statements(log, off, engine.app))
    assert not isinstance(err.value, (RequestDeadlineExceeded, RequestCancelled))   # the governed error, no budget
    assert elapsed < 1.6 and sent == [] and engine.warmed is False and engine.sa.pool.checkedout() == 0


def test_s2c_first_use_stays_lazy_until_the_first_space_transaction(make_engine, observer, record):
    """Building the factory and reading its engine opens nothing (V1's closed-ingress transition depends on it)."""
    engine = make_engine(warm=False)
    factory = governed.GovernedSessionFactory(None, engine)
    assert factory.governed_engine is engine
    backends = observer.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                                (engine.app,)).fetchone()[0]
    record(connects=len(engine.connect_log), backends=backends, warmed=engine.warmed)
    assert engine.connect_log == [] and backends == 0 and engine.warmed is False
    assert run_transaction(lambda: factory, _select_one, _budget(10), 3.0) == 1 and engine.warmed


def test_s2c_shutdown_refuses_waiting_and_new_requests_and_leaves_no_connection(make_engine, proxy, observer,
                                                                               record):
    """Shutdown while one request warms through a slow connect and another waits behind it: the waiter is refused
    promptly (503), the warmer's connection is invalidated, new requests are refused, and no backend remains."""
    p = proxy()
    p.startup_delay = 1.0
    engine = make_engine(port=p.port, warm=False, pool_size=2)
    factory = governed.GovernedSessionFactory(None, engine)
    results = {}

    def call(name, seconds):
        try:
            results[name] = run_transaction(lambda: factory, _select_one, _budget(seconds), 3.0)
        except BaseException as e:                       # noqa: BLE001
            results[name] = type(e).__name__
    warmer = threading.Thread(target=call, args=("warmer", 10))
    warmer.start()
    while not engine._warm_lock.locked():
        time.sleep(0.005)
    waiter = threading.Thread(target=call, args=("waiter", 10))
    waiter.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    engine.close()
    waiter.join(5)
    waiter_refused_after = time.monotonic() - t0
    warmer.join(10)
    with pytest.raises(governed.Refused):
        run_transaction(lambda: factory, _select_one, _budget(10), 3.0)
    backends = _backends(observer, engine.app)
    record(results=results, waiter_refused_after=waiter_refused_after, backends=backends,
           checked_out=engine.sa.pool.checkedout())
    assert results["waiter"] == "Refused" and waiter_refused_after < 0.5
    assert results["warmer"] == "Refused"            # its own checkout is refused on the closed engine
    assert backends == 0 and engine.sa.pool.checkedout() == 0


def test_s2c_shutdown_during_an_in_flight_transaction_invalidates_its_connection(make_engine, observer, record):
    """An admitted transaction finishes its own commit; on release after shutdown its connection is invalidated,
    never returned to the disposed pool."""
    engine = make_engine(pool_size=2)
    factory = governed.GovernedSessionFactory(None, engine)
    note = "s2c-in-flight"
    inside, release = threading.Event(), threading.Event()
    results = {}

    def work(s):
        s.execute(text("INSERT INTO items (note) VALUES (:n)"), {"n": note})
        results["attempt"] = governed.current_attempt()
        inside.set()
        release.wait(5)
        return "done"

    def call():
        try:
            results["value"] = run_transaction(lambda: factory, work, _budget(10), 3.0)
        except BaseException as e:                       # noqa: BLE001
            results["value"] = type(e).__name__
    t = threading.Thread(target=call)
    t.start()
    assert inside.wait(5)
    engine.close()
    release.set()
    t.join(5)
    backends = _backends(observer, engine.app)
    durable = harness.rows(observer, note)
    a = results["attempt"]
    record(value=results["value"], disposition=a.disposition, outcome=a.final_outcome, durable=durable,
           backends=backends)
    assert results["value"] == "done" and a.final_outcome == "committed" and durable == 1
    assert a.disposition == "invalidated" and backends == 0

"""Phase 4C.3B S2 admission correction: one final admission decision under the engine's state lock.

Invariant: a pending acquisition's NEW command (the setup BEGIN, a first-connect probe, the checkout ping or a role
check) and its transfer to owned state are admitted only if, after `_state_lock` is acquired and immediately before
the non-blocking driver submission, all of these still hold: the connection is still the attempt's own current,
unrefused connection; the attempt is still in the authorizing phase; the request is not cancelled; at least
MIN_REMAINING of its absolute deadline remains (the cleanup cap's for a cleanup attempt); the engine is not sealed.
A check passed before waiting for the mutex is never sufficient on its own.

Each schedule pauses the request right after its last pre-lock check (Attempt.check_time for the command's label),
then, on the test thread and while holding the same `_state_lock` the admission needs, changes one condition and
marks the wire position. Nothing may reach the wire after that mark, the public error class is preserved
(RequestDeadlineExceeded 504, RequestCancelled 499, Refused 503) and nothing is durable.

Evidence: every frontend message (wire proxy), observer rows. Disposable PostgreSQL 16, synthetic data.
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

COMMANDS = {
    # name: (warm engine, phase, pre-lock check label, the command's frame)
    "setup-BEGIN": (False, "setup", "command BEGIN", ("Q", "BEGIN")),
    "setup-version-probe": (False, "setup", "statement send", ("P", "name='' select pg_catalog.version()")),
    "acquire-ping": (True, "acquire", "statement send", ("P", "name='' ;")),
}


def _statement_frames(p, mark):
    return [(t, m) for t, m in harness.frontend(p, mark) if t in ("Q", "P") and m != "ROLLBACK"]


def _schedule(engine, factory, monkeypatch, phase, label, change, note, budget):
    """Run one request; pause it right after its first pre-lock check for (phase, label); then, holding
    _state_lock, apply change(attempt, budget) and let it continue. Returns the outcome facts and the attempt."""
    passed, go = threading.Event(), threading.Event()
    held = {}
    real = governed.Attempt.check_time

    def check_time(self, what):
        real(self, what)
        if self.phase == phase and what == label and not passed.is_set():
            held["attempt"] = self
            passed.set()
            assert go.wait(10)
    monkeypatch.setattr(governed.Attempt, "check_time", check_time)
    facts, out = {}, {}

    def work(s):
        facts["business"] = True
        s.execute(text("INSERT INTO items (note) VALUES (:n)"), {"n": note})
        return "committed"

    def call():
        try:
            out["result"] = run_transaction(lambda: factory, work, budget, 3.0)
        except BaseException as e:                     # noqa: BLE001 - the class is the observation
            out["result"] = type(e).__name__
    t = threading.Thread(target=call)
    t.start()
    try:
        assert passed.wait(10), "the pre-lock check was never reached"
        assert engine._state_lock.acquire(timeout=2), "the request must be paused outside the admission lock"
        try:
            change(held["attempt"], budget)
        finally:
            engine._state_lock.release()
    finally:
        go.set()
        t.join(10)
    monkeypatch.undo()
    assert not t.is_alive()
    facts["result"] = out["result"]
    return facts, held


class _Clock:
    """The budget's monotonic clock, advanceable: expiry is modelled by time passing, as in production."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.monotonic() + self.offset


def _budget():
    return RequestBudget(duration_seconds=12, max_model_attempts=1, max_search_attempts=1, clock=_Clock())


def _expire(a, budget):
    budget.clock.offset = 60.0                           # the request's absolute deadline has passed


def _cancel(a, budget):
    budget.cancel()


STOPS = {"deadline": (_expire, "RequestDeadlineExceeded"), "cancellation": (_cancel, "RequestCancelled")}


@pytest.mark.parametrize("stop", sorted(STOPS))
@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_s2a_a_request_stopped_while_waiting_for_the_admission_lock_submits_nothing(
        make_engine, proxy, observer, monkeypatch, record, command, stop):
    """The six independent schedules: cold setup BEGIN, cold version probe and warm checkout ping, each after
    expiry and after cancellation published while the request waits for the admission lock."""
    warm, phase, label, frame = COMMANDS[command]
    change, expected = STOPS[stop]
    p = proxy()
    engine = make_engine(port=p.port, warm=warm, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    note = f"s2a-{command}-{stop}"
    budget = _budget()
    marks = {}

    def stop_now(a, b):
        change(a, b)
        marks["boundary"] = p.mark()
    facts, _ = _schedule(engine, factory, monkeypatch, phase, label, stop_now, note, budget)
    after = _statement_frames(p, marks["boundary"])
    record(command=command, stop=stop, frames_after_stop=after, durable=harness.rows(observer, note), **facts)
    assert facts["result"] == expected
    assert not facts.get("business") and harness.rows(observer, note) == 0
    assert after == [], "a new command reached the wire after the request stopped"
    assert engine.sa.pool.checkedout() == 0


def test_s2a_ownership_lost_while_waiting_for_the_admission_lock_submits_nothing(
        make_engine, proxy, observer, monkeypatch, record):
    p = proxy()
    engine = make_engine(port=p.port, warm=True, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    budget = _budget()
    marks = {}

    def lose(a, b):
        a.current._kalillac_refused = True             # the connection was refused/disposed by another path
        marks["boundary"] = p.mark()
    facts, _ = _schedule(engine, factory, monkeypatch, "acquire", "statement send", lose, "s2a-owner", budget)
    after = _statement_frames(p, marks["boundary"])
    record(frames_after_stop=after, result=facts["result"])
    assert facts["result"] == "Refused" and after == [] and not facts.get("business")
    assert harness.rows(observer, "s2a-owner") == 0


def test_s2a_a_cleanup_cap_expiring_while_waiting_for_the_admission_lock_submits_nothing(
        make_engine, proxy, observer, monkeypatch, record):
    """A cleanup attempt (no request budget: the cap's absolute deadline governs) is held to the same decision."""
    p = proxy()
    engine = make_engine(port=p.port, warm=True, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    marks = {}

    def expire_cap(a, b):
        assert a.budget is None and a.kind == "cleanup"
        a.deadline = a.clock() - 1.0
        marks["boundary"] = p.mark()
    facts, _ = _schedule(engine, factory, monkeypatch, "acquire", "statement send", expire_cap, "s2a-cleanup",
                         None)
    after = _statement_frames(p, marks["boundary"])
    record(frames_after_stop=after, result=facts["result"])
    assert facts["result"] == "DeadlineExceeded" and after == [] and not facts.get("business")
    assert harness.rows(observer, "s2a-cleanup") == 0


@pytest.mark.parametrize("stop", sorted(STOPS))
def test_s2a_ownership_transfer_is_part_of_the_same_decision(make_engine, proxy, observer, monkeypatch, record, stop):
    """Expiry or cancellation between the checkout ping's reply and activation: the attempt never becomes owned,
    no business statement is sent and the connection is released."""
    change, expected = STOPS[stop]
    p = proxy()
    engine = make_engine(port=p.port, warm=True, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    budget = _budget()
    marks = {}

    def stop_now(a, b):
        change(a, b)
        marks["boundary"] = p.mark()
    facts, held = _schedule(engine, factory, monkeypatch, "acquire", "on return to the owner", stop_now,
                            f"s2a-activate-{stop}", budget)
    after = _statement_frames(p, marks["boundary"])
    became_owned = any(kind == "phase" and what == "active" for _, _, kind, what, _ in held["attempt"].trace)
    record(stop=stop, frames_after_stop=after, result=facts["result"], became_owned=became_owned)
    assert facts["result"] == expected and after == [] and not facts.get("business")
    # The decision refused the transfer itself: the attempt never entered the owned phase (the trace records every
    # phase change). Without the locked decision it would become owned and only its next statement would refuse.
    assert not became_owned
    assert engine.sa.pool.checkedout() == 0 and harness.rows(observer, f"s2a-activate-{stop}") == 0


def test_s2a_a_cancellation_published_after_admission_is_ordered_after_that_command(
        make_engine, proxy, observer, monkeypatch, record):
    """The defined order: the cancellation is published after the decision (inside the critical section, between
    the decision and the submission). That one command was already admitted and is submitted; the request is then
    refused at its next admission point, before any further command, with 499."""
    p = proxy()
    engine = make_engine(port=p.port, warm=True, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    budget = _budget()
    real = governed.Attempt.note
    mark = {}

    def note(self, kind, what, detail=""):
        if kind == "admit" and self.phase == "acquire" and what == "statement" and "start" not in mark:
            mark["start"] = p.mark()
            budget.cancel()                              # after the decision, before the submission
        return real(self, kind, what, detail)
    monkeypatch.setattr(governed.Attempt, "note", note)

    def work(s):
        s.execute(text("INSERT INTO items (note) VALUES ('s2a-ordering')"))
    try:
        run_transaction(lambda: factory, work, budget, 3.0)
        result = "committed"
    except BaseException as e:                           # noqa: BLE001
        result = type(e).__name__
    monkeypatch.undo()
    after = _statement_frames(p, mark["start"])
    record(result=result, frames_after_cancellation=after)
    assert result == "RequestCancelled"
    assert after == [("P", "name='' ;")]                  # exactly the already admitted ping, nothing after it
    assert harness.rows(observer, "s2a-ordering") == 0

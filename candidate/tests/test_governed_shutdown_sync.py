"""Phase 4C.3B S2 mechanism closure: the shutdown synchronization boundary, by deterministic schedules.

Invariant: once shutdown takes effect (GovernedEngine.seal(), which process disposal performs inside the same
critical section that makes the process accessor refuse), no pending acquisition submits another setup or business
command or becomes an owned transaction. A submission admitted before the seal is that single command only. Owned
transactions drain; ROLLBACK and an admitted COMMIT's resolution are never blocked; the shutdown lock is never held
while a database reply is awaited.

Each schedule pauses a pending acquisition at an exact point of the admission path, through monkeypatched
Attempt.check_time / Attempt.note / GovernedEngine.activate / GovernedEngine.close, which exist with the same roles
in the reviewed and the corrected code:

  before-admission   the pending command has passed its time check and not yet entered the boundary;
  within-admission   the pending command is between its closed check and the driver submission (the reviewer's
                     position): shutdown must wait for that one submission, and nothing after it may follow.

Independent evidence: every frontend message on the connection (wire-protocol proxy), the PostgreSQL statement
log, observer rows and pg_stat_activity. Disposable PostgreSQL 16, synthetic data.
"""
import random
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

COMMANDS = {"Q", "P", "B", "D", "E", "S", "H", "F", "C", "d", "c", "f"}   # every command frame (not startup or X)


def _budget(seconds=12):
    return RequestBudget(duration_seconds=seconds, max_model_attempts=1, max_search_attempts=1)


def _frames(p):
    return [(t, m) for t, m in harness.frontend(p, 0) if t in COMMANDS]


def _backends(observer, app):
    deadline = time.monotonic() + 3
    while True:
        n = observer.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                             (app,)).fetchone()[0]
        if n == 0 or time.monotonic() > deadline:
            return n
        time.sleep(0.05)


class Pause:
    """A barrier: the first matching call blocks until release(); `hit` is set when it is reached."""

    def __init__(self):
        self.hit, self.go, self.used = threading.Event(), threading.Event(), False

    def wait_here(self):
        if not self.used:
            self.used = True
            self.hit.set()
            assert self.go.wait(10)


def _schedule(monkeypatch, position, match):
    """Install the pause at `position` for the first call matching match(attempt, args)."""
    pause = Pause()
    if position == "before-admission":
        real = governed.Attempt.check_time

        def check_time(self, what):
            real(self, what)
            if match(self, ("check", what)):
                pause.wait_here()
        monkeypatch.setattr(governed.Attempt, "check_time", check_time)
    else:
        real = governed.Attempt.note

        def note(self, kind, what, detail=""):
            if kind == "admit" and match(self, ("admit", what, detail)):
                pause.wait_here()
            return real(self, kind, what, detail)
        monkeypatch.setattr(governed.Attempt, "note", note)
    return pause


def _run_schedule(engine, factory, pause, note):
    """The request runs in a thread; when it reaches the pause, close() runs in another thread. Returns facts."""
    results, facts = {}, {}

    def work(s):
        facts["business"] = True
        s.execute(text("INSERT INTO items (note) VALUES (:n)"), {"n": note})
        return "committed"

    def call():
        try:
            results["result"] = run_transaction(lambda: factory, work, _budget(), 3.0)
        except BaseException as e:                       # noqa: BLE001
            results["result"] = type(e).__name__
    request = threading.Thread(target=call)
    request.start()
    assert pause.hit.wait(10), "the schedule's pause point was never reached"
    closer = threading.Thread(target=engine.close)
    closer.start()
    closer.join(0.3)
    facts["close_waited_for_the_paused_admission"] = closer.is_alive()
    pause.go.set()
    closer.join(10)
    request.join(10)
    assert not closer.is_alive() and not request.is_alive()
    facts["result"] = results["result"]
    return facts


def _is_setup(a):
    return a.kind == "startup" and a.phase == "setup"


@pytest.mark.parametrize("position", ["before-admission", "within-admission"])
@pytest.mark.parametrize("command", ["setup-BEGIN", "setup-probe"])
def test_s2m_cold_setup_command_at_shutdown(make_engine, proxy, log, observer, monkeypatch, position, command,
                                            record):
    p = proxy()
    engine = make_engine(port=p.port, warm=False, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    note = f"s2m-cold-{command}-{position}"
    if command == "setup-BEGIN":
        def match(a, args):
            return _is_setup(a) and (args == ("check", "command BEGIN") or args[:2] == ("admit", "command BEGIN")
                                     or args[:2] == ("admit", "BEGIN"))
    else:
        def match(a, args):
            return _is_setup(a) and (args == ("check", "statement send") or args[:2] == ("admit", "statement"))
    pause = _schedule(monkeypatch, position, match)
    off = log.offset()
    facts = _run_schedule(engine, factory, pause, note)
    monkeypatch.undo()
    frames = _frames(p)
    statements = harness.statements(log, off, engine.app)
    record(position=position, command=command, frames=frames, statements=statements,
           durable=harness.rows(observer, note), backends=_backends(observer, engine.app), **facts)
    assert facts["result"] == "Refused" and not facts.get("business") and harness.rows(observer, note) == 0
    setup_frames = [f for f in frames if f[0] in ("Q", "P") and f[1] != "ROLLBACK"]
    if position == "before-admission":
        # Shutdown won: the paused command was never submitted, nor anything after it.
        assert not facts["close_waited_for_the_paused_admission"]
        expected = [] if command == "setup-BEGIN" else [("Q", "BEGIN")]
    else:
        # The admission won: close() waited for that one submission, and nothing after it was admitted.
        assert facts["close_waited_for_the_paused_admission"]
        expected = [("Q", "BEGIN")] if command == "setup-BEGIN" else [("Q", "BEGIN"),
                                                                       ("P", "name='' select pg_catalog.version()")]
    assert setup_frames == expected, setup_frames
    assert engine.warmed is False and engine.sa.pool.checkedout() == 0 and _backends(observer, engine.app) == 0


@pytest.mark.parametrize("position", ["before-admission", "within-admission"])
def test_s2m_warm_checkout_ping_at_shutdown(make_engine, proxy, observer, monkeypatch, position, record):
    """A warm engine with an idle pooled connection: the checkout ping (acquire phase) at shutdown."""
    p = proxy()
    engine = make_engine(port=p.port, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    note = f"s2m-warm-ping-{position}"

    def match(a, args):
        return a.kind == "request" and a.phase == "acquire" and (
            args == ("check", "statement send") or args[:2] == ("admit", "statement"))
    pause = _schedule(monkeypatch, position, match)
    mark = p.mark()
    facts = _run_schedule(engine, factory, pause, note)
    monkeypatch.undo()
    after = [(t, m) for t, m in harness.frontend(p, mark) if t in COMMANDS]
    pings = [f for f in after if f == ("P", "name='' ;")]
    business = [f for f in after if f[0] in ("Q", "P") and f not in (("P", "name='' ;"), ("Q", "ROLLBACK"))]
    record(position=position, frames_after_mark=after, durable=harness.rows(observer, note), **facts)
    assert facts["result"] == "Refused" and not facts.get("business") and business == []
    assert harness.rows(observer, note) == 0 and engine.sa.pool.checkedout() == 0
    assert facts["close_waited_for_the_paused_admission"] == (position == "within-admission")
    assert len(pings) == (1 if position == "within-admission" else 0)
    assert _backends(observer, engine.app) == 0


def test_s2m_transfer_to_owned_state_at_shutdown(make_engine, proxy, observer, monkeypatch, record):
    """Shutdown between a completed checkout and its activation: the attempt never becomes owned."""
    p = proxy()
    engine = make_engine(port=p.port, pool_size=1, max_overflow=0)
    factory = governed.GovernedSessionFactory(None, engine)
    pause = Pause()
    real = governed.GovernedEngine.activate

    def activate(self, a):
        pause.wait_here()
        return real(self, a)
    monkeypatch.setattr(governed.GovernedEngine, "activate", activate)
    mark = p.mark()
    facts = _run_schedule(engine, factory, pause, "s2m-transfer")
    monkeypatch.undo()
    # Statement-bearing frames only (Q, P); the checkout ping's own extended-protocol frames precede activation.
    after = [(t, m) for t, m in harness.frontend(p, mark) if t in ("Q", "P") and m not in ("ROLLBACK", "name='' ;")]
    record(frames_after_mark=after, durable=harness.rows(observer, "s2m-transfer"), **facts)
    assert facts["result"] == "Refused" and not facts.get("business") and after == []
    assert harness.rows(observer, "s2m-transfer") == 0 and engine.sa.pool.checkedout() == 0


def test_s2m_process_shutdown_fences_a_previously_obtained_factory(make_engine, observer, monkeypatch, record):
    """The reviewer's schedule: process disposal has made the accessor refuse and the engine's own close() is
    paused. A factory obtained before shutdown must already be refused (the engine is sealed in the same critical
    section that makes the accessor refuse)."""
    engine = make_engine(pool_size=2)
    monkeypatch.setattr(governed, "_ENGINE", engine)
    monkeypatch.setattr(governed, "_SHUT_DOWN", False)
    cached = governed.GovernedSessionFactory(None, engine)              # obtained before shutdown
    pause = Pause()
    real_close = governed.GovernedEngine.close

    def close(self):
        pause.wait_here()
        return real_close(self)
    monkeypatch.setattr(governed.GovernedEngine, "close", close)
    disposer = threading.Thread(target=governed.dispose_governed_engine)
    disposer.start()
    assert pause.hit.wait(10)
    facts = {}
    try:
        governed.get_governed_engine()
        facts["accessor"] = "returned"
    except governed.Refused:
        facts["accessor"] = "Refused"

    def work(s):
        facts["business"] = True
        s.execute(text("INSERT INTO items (note) VALUES ('s2m-cached-factory')"))
        return "committed"
    try:
        facts["cached_factory"] = run_transaction(lambda: cached, work, _budget(), 3.0)
    except governed.Refused:
        facts["cached_factory"] = "Refused"
    pause.go.set()
    disposer.join(10)
    monkeypatch.setattr(governed, "_SHUT_DOWN", False)
    facts["durable"] = harness.rows(observer, "s2m-cached-factory")
    record(**facts)
    assert facts["accessor"] == "Refused" and facts["cached_factory"] == "Refused"
    assert not facts.get("business") and facts["durable"] == 0


def test_s2m_shutdown_never_waits_for_a_database_reply(make_engine, proxy, observer, record):
    """close() returns promptly while (a) a pending acquisition's setup BEGIN awaits a delayed reply and (b) an
    owned transaction waits inside the database: the shutdown lock is held only across non-blocking submissions."""
    p = proxy()
    cold = make_engine(port=p.port, warm=False, pool_size=1)
    p.rules.append(harness.sql_rule(r"^BEGIN", ("delay_reply", 1.0)))
    results = {}

    def cold_call():
        try:
            results["cold"] = run_transaction(lambda: governed.GovernedSessionFactory(None, cold),
                                              lambda s: "x", _budget(), 3.0)
        except BaseException as e:                       # noqa: BLE001
            results["cold"] = type(e).__name__
    t = threading.Thread(target=cold_call)
    t.start()
    while not any(m == "BEGIN" for _, m in harness.frontend(p, 0)):
        time.sleep(0.01)
    t0 = time.monotonic()
    cold.close()
    cold_close = time.monotonic() - t0
    t.join(10)

    owned = make_engine(pool_size=1)
    inside = threading.Event()

    def owned_work(s):
        inside.set()
        return s.execute(text("SELECT pg_sleep(1)")).scalar_one_or_none()
    o = threading.Thread(target=lambda: results.setdefault("owned", run_transaction(
        lambda: governed.GovernedSessionFactory(None, owned), owned_work, _budget(), 3.0)))
    o.start()
    assert inside.wait(5)
    time.sleep(0.1)
    t0 = time.monotonic()
    owned.close()
    owned_close = time.monotonic() - t0
    o.join(10)
    record(cold_close_seconds=cold_close, owned_close_seconds=owned_close, results=results)
    assert cold_close < 0.3 and owned_close < 0.3
    assert results["cold"] == "Refused"                 # its next setup command is refused after the delayed reply
    assert results["owned"] in (None, "")               # the owned transaction drained and committed (void)


def test_s2m_randomized_close_timing_keeps_outcomes_consistent(make_engine, observer, record):
    """Fifty cold requests, each with shutdown at a random moment: every request either committed its row (it
    became owned before the seal) or was refused with no business work and no row; nothing is left checked out."""
    rng = random.Random(4242)
    outcomes = {"committed": 0, "Refused": 0}
    for i in range(50):
        engine = make_engine(warm=False, pool_size=1)
        note = f"s2m-random-{i}"
        seen, result = {}, {}

        def work(s, note=note, seen=seen):
            seen["business"] = True
            s.execute(text("INSERT INTO items (note) VALUES (:n)"), {"n": note})
            return "committed"

        def call(engine=engine, work=work, result=result):
            try:
                result["r"] = run_transaction(lambda: governed.GovernedSessionFactory(None, engine), work,
                                              _budget(), 3.0)
            except governed.Refused:
                result["r"] = "Refused"
        t = threading.Thread(target=call)
        t.start()
        time.sleep(rng.uniform(0, 0.03))
        engine.close()
        t.join(10)
        rows = harness.rows(observer, note)
        assert result["r"] in ("committed", "Refused"), result
        assert (result["r"] == "committed") == (rows == 1) == bool(seen.get("business"))
        assert engine.sa.pool.checkedout() == 0
        outcomes[result["r"]] += 1
    record(outcomes=outcomes)
    assert outcomes["committed"] + outcomes["Refused"] == 50

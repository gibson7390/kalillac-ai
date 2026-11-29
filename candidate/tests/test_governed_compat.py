"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_c_compat.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Compatibility and cost: startup, phase transitions, handoffs, wait ceilings, ungoverned pass-through, overhead.

import statistics
import threading
import time

import psycopg
import pytest
from governed_pg_support import Item, statements
from sqlalchemy import create_engine, event, text
from sqlalchemy import exc as sa_exc

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures

ROLE_CHECK = b"SELECT session_user, current_user, system_user"


def test_c1_cold_start_probes_exactly(make_engine, log, record):
    off = log.offset()
    eng = make_engine(warm=False)
    a = eng.warm_up()
    got = statements(log, off, eng.app)
    record(server_statements=got, setup_seen=sorted(x.decode() for x in a.setup_seen))
    assert got == ["BEGIN", "select pg_catalog.version()", "select current_schema()",
                   "show transaction isolation level", "show standard_conforming_strings", "ROLLBACK"]
    assert eng.warmed


def test_c2_planted_setup_statement_fails_warm_up(make_engine, log, record):
    eng = make_engine(warm=False)

    def planted(dbapi_connection, rec):
        dbapi_connection.cursor().execute("SELECT 'planted-c2'")
    event.listen(eng.sa.pool, "connect", planted, insert=True)
    off = log.offset()
    with pytest.raises(governed.Refused) as err:
        eng.warm_up()
    with pytest.raises(governed.Refused) as err2:
        governed.run_governed(eng, lambda s: None, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(warm_error=str(err.value), request_error=str(err2.value), server_statements=got)
    assert not eng.warmed and not any("planted-c2" in g for g in got)
    assert "has not completed warm-up" in str(err2.value)


@pytest.mark.parametrize("text_,ok", [(ROLE_CHECK.decode(), True), ("SELECT session_user", False)],
                         ids=["pinned-role-check", "other-text"])
def test_c3_role_check_runs_in_acquire_with_pinned_bytes(make_engine, log, text_, ok, record):
    eng = make_engine(warm=False, role_checks=[ROLE_CHECK])
    phases = []

    def role_check(dbapi_connection, rec, proxy_):
        phases.append(governed.current_attempt().phase)
        with dbapi_connection.cursor() as cur:
            cur.execute(text_)
            cur.fetchone()
        dbapi_connection.rollback()
    event.listen(eng.sa.pool, "checkout", role_check)
    if ok:
        eng.warm_up()
        out = governed.run_governed(eng, lambda s: s.execute(text("SELECT 1")).scalar(), deadline_s=5, cap=3)
        record(phases=phases, outcome=out.outcome)
        assert set(phases) == {"acquire"} and out.outcome == "committed"
    else:
        with pytest.raises(governed.Refused) as err:
            eng.warm_up()
        record(phases=phases, error=str(err.value))
        assert "acquire send not allowed" in str(err.value)


def test_c4_recycle_handoff_on_the_same_record(make_engine, log, record):
    eng = make_engine(pool_recycle=1)
    first = governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(),
                                  deadline_s=5, cap=3)
    time.sleep(1.3)
    second = governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(),
                                   deadline_s=5, cap=3)
    handoffs = [t[3] for t in second.attempt.trace if t[2] == "handoff"]
    record(pids=[first.result, second.result], handoffs=handoffs)
    assert first.result != second.result and handoffs


def test_c5_failed_ping_handoff(make_engine, observer, record):
    eng = make_engine()
    pid = governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(),
                                deadline_s=5, cap=3).result
    observer.execute("SELECT pg_terminate_backend(%s)", (pid,))
    time.sleep(0.2)
    out = governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(),
                                deadline_s=5, cap=3)
    handoffs = [t[3] for t in out.attempt.trace if t[2] == "handoff"]
    record(old_pid=pid, new_pid=out.result, handoffs=handoffs)
    assert out.result != pid and handoffs and out.outcome == "committed"


def test_c6_pool_ceiling_and_deadline_both_bound_the_wait(make_engine, record):
    eng = make_engine(pool_size=1, max_overflow=0, pool_timeout=0.5)
    release = threading.Event()
    holder = threading.Thread(target=lambda: governed.run_governed(
        eng, lambda s: release.wait(5), deadline_s=8, cap=3))
    holder.start()
    time.sleep(0.3)
    t0 = time.monotonic()
    with pytest.raises(sa_exc.TimeoutError):
        governed.run_governed(eng, lambda s: None, deadline_s=5, cap=3)        # the ceiling binds
    ceiling_elapsed = time.monotonic() - t0
    t1 = time.monotonic()
    with pytest.raises(governed.DeadlineExceeded):
        governed.run_governed(eng, lambda s: None, deadline_s=0.3, cap=3)      # the deadline binds
    deadline_elapsed = time.monotonic() - t1
    release.set()
    holder.join(5)
    record(ceiling_elapsed=ceiling_elapsed, deadline_elapsed=deadline_elapsed)
    assert 0.45 < ceiling_elapsed < 0.7 and 0.25 < deadline_elapsed < 0.45


def test_c7_second_checkout_and_other_pool_refused_before_waiting(make_engine, record):
    eng = make_engine(pool_size=2, max_overflow=0)
    other = make_engine()
    errors = {}
    for name, fn in (("same-pool", lambda s: eng.sa.connect()), ("other-pool", lambda s: other.sa.connect())):
        t0 = time.monotonic()
        with pytest.raises(governed.Refused) as err:
            governed.run_governed(eng, fn, deadline_s=5, cap=3)
        errors[name] = (str(err.value), time.monotonic() - t0)
    record(errors=errors)
    assert "second checkout" in errors["same-pool"][0] and "other than the attempt's own" in errors["other-pool"][0]
    assert all(e[1] < 0.5 for e in errors.values())


def test_c8_ungoverned_connections_pass_through_unchanged(cluster, record):
    conn = psycopg.connect(**harness.tcp_params(cluster.port, "ungoverned-c8"))
    results = {}
    results["client_cursor"] = psycopg.ClientCursor(conn).execute("SELECT 1").fetchone()[0]
    with conn.pipeline():
        cur = conn.cursor()
        cur.execute("SELECT 2")
    results["pipeline"] = cur.fetchone()[0]
    conn.cursor().executemany("SELECT %s", [(1,), (2,)])
    results["executemany"] = "ok"
    conn.rollback()
    conn.close()
    plain = create_engine(f"postgresql+psycopg://app@127.0.0.1:{cluster.port}/nd5")
    with plain.begin() as c:
        c.execute(text("INSERT INTO items (note) VALUES (:n)"), [{"n": "c8a"}, {"n": "c8b"}])
    plain.dispose()
    results["stock_sqlalchemy_executemany"] = "ok"
    record(results=results)
    assert results["client_cursor"] == 1 and results["pipeline"] == 2


def test_c9_overhead_and_connection_cost(make_engine, cluster, observer, record):
    eng = make_engine(pool_size=1)
    plain = create_engine(f"postgresql+psycopg://app@127.0.0.1:{cluster.port}/nd5?application_name=plain-c9",
                          pool_size=1, max_overflow=0, pool_pre_ping=True)
    n, per_tx = 400, 20

    def governed_tx():
        governed.run_governed(eng, lambda s: [s.execute(text("SELECT 1")) for _ in range(per_tx)],
                              deadline_s=5, cap=3)

    def plain_tx():
        with plain.begin() as c:
            c.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            c.execute(text("SET LOCAL lock_timeout = '3000ms'"))
            c.execute(text("SET LOCAL statement_timeout = '3000ms'"))
            for _ in range(per_tx):
                c.execute(text("SELECT 1"))
            c.execute(text("SET LOCAL lock_timeout = '3000ms'"))
            c.execute(text("SET LOCAL statement_timeout = '3000ms'"))

    for fn in (governed_tx, plain_tx):
        fn()                                              # warm both

    def measure(fn):
        samples = []
        for _ in range(n // per_tx):
            t = time.perf_counter()
            fn()
            samples.append((time.perf_counter() - t) * 1000)
        return samples
    g, p = measure(governed_tx), measure(plain_tx)
    backends = observer.execute("SELECT application_name, count(*) FROM pg_stat_activity "
                                "WHERE backend_type = 'client backend' GROUP BY 1 ORDER BY 1").fetchall()
    rss = observer.execute("SELECT pid FROM pg_stat_activity WHERE application_name = %s", (eng.app,)).fetchall()
    rss_kb = []
    for (pid,) in rss:
        with open(f"/proc/{pid}/status") as f:
            rss_kb += [int(ln.split()[1]) for ln in f if ln.startswith("VmRSS")]
    plain.dispose()
    record(transactions=len(g), statements_per_tx=per_tx,
           governed_ms={"median": statistics.median(g), "p95": sorted(g)[int(len(g) * 0.95) - 1]},
           plain_ms={"median": statistics.median(p), "p95": sorted(p)[int(len(p) * 0.95) - 1]},
           per_statement_overhead_us=(statistics.median(g) - statistics.median(p)) * 1000 / (per_tx + 5),
           backends=backends, governed_backend_rss_kb=rss_kb)
    assert statistics.median(g) < 10 * statistics.median(p)          # a sanity bound, not a performance claim


@pytest.mark.parametrize("compensation", [True, False], ids=["compensated", "uncompensated"])
@pytest.mark.parametrize("path", ["direct", "proxied"])
def test_c10_refresh_convergence_at_the_2ms_tolerance(make_engine, proxy, path, compensation, record):
    """Measurement: how often the strict 2 ms re-sampling rule converges when the deadline (not the cap) binds.

    Each of 100 attempts runs 40 statements under a 2.5 s deadline and a 3 s cap, so the remaining time, and with it the
    target limit, falls with every statement and the limits are refreshed repeatedly."""
    governed.CONTROLS["refresh_compensation"] = compensation
    port = proxy().port if path == "proxied" else None
    eng = make_engine(port=port)
    attempts, refusals, refreshes, rtts = 100, 0, 0, []

    def work(s):
        for _ in range(40):
            t = time.perf_counter()
            s.execute(text("SELECT 1"))
            rtts.append((time.perf_counter() - t) * 1000)

    for _ in range(attempts):
        try:
            out = governed.run_governed(eng, work, deadline_s=2.5, cap=3.0)
            refreshes += sum(1 for t in out.attempt.trace if t[2] == "refresh")
        except governed.Refused as e:
            assert "could not be refreshed" in str(e)
            refusals += 1
    rtts.sort()
    record(path=path, compensation=compensation, attempts=attempts, refusals=refusals, refreshes=refreshes,
           statement_ms={"median": statistics.median(rtts), "p95": rtts[int(len(rtts) * 0.95)],
                         "max": rtts[-1]}, tolerance_ms=governed.REFRESH_TOLERANCE_MS)
    if path == "direct" and compensation:
        assert refusals == 0                                # the deployed shape: a local, direct connection


def test_c11_orm_multi_row_update_flush(make_engine, log, observer, record):
    """An ORM flush that updates several rows of one table (SQLAlchemy executemany) commits under governance."""
    from sqlalchemy import select
    eng = make_engine()
    governed.run_governed(eng, lambda s: [s.add(Item(note=f"c11-{i}")) for i in range(3)], deadline_s=5, cap=3)

    def update(s):
        for it in s.scalars(select(Item).where(Item.note.like("c11-%"))):
            it.note = it.note + "-updated"

    off = log.offset()
    out = governed.run_governed(eng, update, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    n = observer.execute("SELECT count(*) FROM items WHERE note LIKE 'c11-%-updated'").fetchone()[0]
    record(outcome=out.outcome, updated=n, server_statements=got)
    assert out.outcome == "committed" and n == 3 and sum(1 for g in got if g.startswith("UPDATE items")) == 3


def test_c12_deadline_interrupts_per_row_executemany(make_engine, proxy, log, observer, record):
    p = proxy()
    eng = make_engine(port=p.port)

    def work(s):
        p.rules.append(harness.sql_rule(r"UPDATE items SET note", ("delay_reply", 0.8)))
        s.execute(text("UPDATE items SET note = :n WHERE note = :o"),
                  [{"n": "c12-x", "o": "none-1"}, {"n": "c12-y", "o": "none-2"}, {"n": "c12-z", "o": "none-3"}])

    off = log.offset()
    with pytest.raises(governed.DeadlineExceeded):
        governed.run_governed(eng, work, deadline_s=0.5, cap=3)
    got = statements(log, off, eng.app)
    record(server_statements=got)
    assert sum(1 for g in got if g.startswith("UPDATE items")) == 1 and "COMMIT" not in got

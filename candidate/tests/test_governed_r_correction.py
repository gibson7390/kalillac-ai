"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_r_correction.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Focused regressions for the two ND-5F acceptance blockers and the two nonblocking observations.
# 
# R1 pipeline entry · R2 ownership across recycle, reconnect and invalidation · R3 refresh final comparison ·
# R4 per-row executemany scope. Each correction has a negative control that reproduces its defect.

import threading
import weakref

import psycopg
import pytest
from governed_pg_support import Item, frontend, rows, statements
from sqlalchemy import event, select, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import exc as orm_exc

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


# --- R1 · pipeline entry -------------------------------------------------------------------------------------------
def _direct_pipeline_run(make_engine, proxy, *, expired):
    """The reviewer's schedule: a governed connection, then a public psycopg.Pipeline(conn) context."""
    p = proxy()
    eng = make_engine(port=p.port)
    clock = [0.0]
    seen = {}

    def work(session):
        seen["mark"] = p.mark()
        raw = governed.current_attempt().current
        if expired:
            clock[0] = 2.0                                 # the 1 s deadline has passed
        try:
            with psycopg.Pipeline(raw):
                pass
        except governed.GovernedError as e:
            seen["error"] = f"{type(e).__name__}: {e}"
            raise
        finally:
            seen["pipeline_attr"] = raw._pipeline

    try:
        governed.run_governed(eng, work, deadline_s=1, clock=lambda: clock[0], space_shape=False)
    except governed.GovernedError:
        pass
    seen["messages"] = frontend(p, seen["mark"])           # the whole remaining window, including cleanup
    return seen


@pytest.mark.parametrize("expired", [True, False], ids=["after-expiry", "before-expiry"])
def test_r1_direct_pipeline_constructor_refused_with_zero_messages(make_engine, proxy, expired, record):
    seen = _direct_pipeline_run(make_engine, proxy, expired=expired)
    record(expired=expired, **seen)
    assert seen["messages"] == [] and seen["pipeline_attr"] is None
    assert "pipeline entry on a governed connection" in seen["error"]


def test_r1_enter_guard_is_a_second_layer(make_engine, proxy, record):
    governed.CONTROLS["pipeline_init_guard"] = False      # only the shared _enter_gen guard remains
    seen = _direct_pipeline_run(make_engine, proxy, expired=True)
    record(**seen)
    assert seen["messages"] == [] and "pipeline entry" in seen["error"]


def test_r1_nc_without_the_shared_entry_guard_sync_and_flush_are_sent(make_engine, proxy, record):
    """Negative control: the subclass override alone (the original prototype) leaves the constructor route open."""
    governed.CONTROLS["pipeline_init_guard"] = False
    governed.CONTROLS["pipeline_enter_guard"] = False
    seen = _direct_pipeline_run(make_engine, proxy, expired=True)
    record(**seen)
    assert [m[0] for m in seen["messages"]] == ["S", "H"]  # the reviewer's reproduction


@pytest.mark.parametrize("layer", ["subclass-override", "shared-constructor-guard"])
def test_r1_internal_executemany_pipeline_still_refused(make_engine, proxy, layer, record):
    if layer == "shared-constructor-guard":
        governed.CONTROLS["pipeline_refusal"] = False      # the _pipeline_nolock override is off; the shared guard holds
    p = proxy()
    eng = make_engine(port=p.port)
    seen = {}

    def work(s):
        raw = s.connection().connection.dbapi_connection
        seen["mark"] = p.mark()
        psycopg.Cursor(raw).executemany("SELECT %s", [(1,), (2,)])

    with pytest.raises(governed.Refused) as err:
        governed.run_governed(eng, work, deadline_s=5, cap=3, space_shape=False)
    msgs = frontend(p, seen["mark"])
    record(layer=layer, error=str(err.value), messages=msgs)
    assert msgs == []


def test_r1_plain_connection_pipeline_behaviour_unchanged(cluster, proxy, record):
    p = proxy()
    conn = psycopg.connect(**harness.tcp_params(p.port, "plain-r1"))
    mark = p.mark()
    with psycopg.Pipeline(conn):
        pass
    empty = frontend(p, mark)
    with conn.pipeline():
        cur = conn.cursor()
        cur.execute("SELECT 41 + 1")
    value = cur.fetchone()[0]
    conn.close()
    record(empty_pipeline_messages=empty, value=value)
    assert [m[0] for m in empty] == ["S", "H"] and value == 42


# --- R2 · ownership across recycle, reconnect and invalidation ------------------------------------------------------
PATHS = ["automatic-invalidation", "owner-invalidation", "ordinary-return", "failed-checkout"]


def _chained(eng, observer, monkeypatch, path):
    """Owner A checks out a recycled record (a reconnect handoff), borrower B waits for it, and A releases it
    through `path`. The pool's put is held at an explicit barrier until B's queue get has observed the record."""
    returned, borrower_started = threading.Event(), threading.Event()
    state, results = {}, {}
    mine = threading.current_thread()
    orig_return = governed.GovernedQueuePool._do_return_conn

    def barrier_return(pool, rec):
        orig_return(pool, rec)
        if threading.current_thread() is mine and rec is state.get("record") and not returned.is_set():
            if not returned.wait(4):
                raise AssertionError("borrower did not see the record before the owner continued")

    monkeypatch.setattr(governed.GovernedQueuePool, "_do_return_conn", barrier_return)

    def on_get(pool, rec):
        if threading.current_thread() is mine:
            state.setdefault("replaced", rec.dbapi_connection)   # the physical connection the recycle replaces
            return
        if rec is state.get("record") and not returned.is_set():
            prev, prev_dbapi = state["attempt"], state["dbapi"]
            results["borrower_view"] = {
                "map_owner": pool._kalillac_owner_of(rec) is not None,
                "info_owner": rec.info.get("kalillac_owner") is not None,
                "old_attempt_retains_record": prev.record is not None,
                "old_attempt_retains_physical": prev.current is not None,
                "old_physical_retains_owner": getattr(prev_dbapi, "_kalillac_owner", None) is not None,
                "replaced_physical_retains_owner":
                    getattr(state.get("replaced"), "_kalillac_owner", None) is not None,
                "old_physical_closed": prev_dbapi.closed,
            }
            returned.set()

    governed.TEST_HOOKS["on_queue_get"] = on_get

    def borrower():
        borrower_started.set()
        try:
            out = governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(),
                                        deadline_s=8, space_shape=False)
            results["borrower_pid"] = out.result
            results["borrower_attempt_clean"] = out.attempt.record is None and out.attempt.current is None
        except BaseException as e:                         # noqa: BLE001
            results["borrower_error"] = repr(e)

    b = threading.Thread(target=borrower)

    def capture(a):
        state.update(attempt=a, record=a.record, dbapi=a.current)
        results["map_owner_after_recycle"] = a.pool._kalillac_owner_of(a.record) is a
        results["info_owner_after_recycle"] = a.record.info.get("kalillac_owner") is a
        results["handoff"] = any(t[2] == "handoff" for t in a.trace)

    def start_borrower():
        b.start()
        assert borrower_started.wait(3)
        import time
        time.sleep(0.3)                                    # B is now waiting in the governed queue

    listener = None
    if path == "failed-checkout":
        def listener(dbapi_connection, rec, proxy_):
            a = governed.current_attempt()
            if a is state.get("attempt") or "attempt" in state:
                return
            capture(a)
            start_borrower()
            raise RuntimeError("checkout listener failure after the recycle handoff")
        event.listen(eng.sa.pool, "checkout", listener)

    def work(s):
        capture(governed.current_attempt())
        pid = s.execute(text("SELECT pg_backend_pid()")).scalar()
        results["owner_pid"] = pid
        start_borrower()
        if path == "automatic-invalidation":
            observer.execute("SELECT pg_terminate_backend(%s)", (pid,))
            import time
            time.sleep(0.2)
            s.execute(text("SELECT 'r2-after-terminate'"))
        elif path == "owner-invalidation":
            s.execute(text("COMMIT"))                      # refused: the owner disposes of the connection

    try:
        governed.run_governed(eng, work, deadline_s=8, space_shape=False)
    except BaseException as e:                             # noqa: BLE001
        results["owner_error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        if listener is not None:
            event.remove(eng.sa.pool, "checkout", listener)
    if b.ident is not None:
        b.join(10)
    a = state["attempt"]
    results["after"] = {
        "old_attempt_record": a.record is not None, "old_attempt_physical": a.current is not None,
        "old_physical_owner": getattr(state["dbapi"], "_kalillac_owner", None) is not None,
        "replaced_physical_owner": getattr(state.get("replaced"), "_kalillac_owner", None) is not None,
        "owner_map_entries": len(eng.sa.pool._kalillac_map()),
    }
    return results


@pytest.mark.parametrize("path", PATHS)
def test_r2_chained_recycle_then_release_leaves_no_stale_ownership(make_engine, observer, monkeypatch, path,
                                                                   record):
    eng = make_engine(pool_recycle=0, pool_timeout=8)
    results = _chained(eng, observer, monkeypatch, path)
    record(path=path, **results)
    assert results["handoff"] and results["map_owner_after_recycle"] and results["info_owner_after_recycle"]
    view = results["borrower_view"]
    assert not any(view[k] for k in ("map_owner", "info_owner", "old_attempt_retains_record",
                                     "old_attempt_retains_physical", "old_physical_retains_owner",
                                     "replaced_physical_retains_owner")), view
    assert "borrower_pid" in results, results.get("borrower_error")
    assert results["borrower_attempt_clean"]
    assert not any(v for k, v in results["after"].items() if k != "owner_map_entries")
    assert results["after"]["owner_map_entries"] == 0
    if path in ("automatic-invalidation", "owner-invalidation"):
        assert results["borrower_pid"] != results["owner_pid"]


def test_r2_nc_record_info_bookkeeping_reproduces_stale_ownership(make_engine, observer, monkeypatch, record):
    """Negative control: ownership kept only in record.info (the original prototype) is lost at the recycle."""
    governed.CONTROLS["owner_map"] = False
    eng = make_engine(pool_recycle=0, pool_timeout=8)
    results = _chained(eng, observer, monkeypatch, "automatic-invalidation")
    record(**results)
    view = results["borrower_view"]
    assert view["old_attempt_retains_record"] and view["old_attempt_retains_physical"]
    assert view["old_physical_retains_owner"]               # the reviewer's reproduction


def test_r2_former_attempt_cannot_clear_a_later_borrowers_ownership(make_engine, record):
    eng = make_engine(pool_recycle=0)
    first = governed.run_governed(eng, lambda s: s.execute(text("SELECT 1")).scalar(), deadline_s=5,
                                  space_shape=False)
    former = first.attempt
    seen = {}

    def later(s):
        b = governed.current_attempt()
        rec, physical = b.record, b.current
        # Make the former attempt as stale as it could possibly be, then let it run its own cleanup.
        former.record, former.current, former.pool = rec, physical, b.pool
        former.unbind("late cleanup by a former attempt")
        seen.update(map_owner_is_b=b.pool._kalillac_owner_of(rec) is b,
                    physical_owner_is_b=physical._kalillac_owner is b,
                    info_owner_is_b=rec.info.get("kalillac_owner") is b,
                    b_still_bound=b.record is rec and b.current is physical)
        return s.execute(text("SELECT 2")).scalar()

    out = governed.run_governed(eng, later, deadline_s=5, space_shape=False)
    record(seen=seen, outcome=out.outcome)
    assert all(seen.values()) and out.outcome == "committed" and out.result == 2


def test_r2_failed_ping_reconnect_keeps_map_ownership(make_engine, observer, record):
    eng = make_engine()
    pid = governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(),
                                deadline_s=5, space_shape=False).result
    observer.execute("SELECT pg_terminate_backend(%s)", (pid,))
    import time
    time.sleep(0.2)
    seen = {}

    def work(s):
        a = governed.current_attempt()
        seen.update(handoff=any(t[2] == "handoff" for t in a.trace),
                    map_owner=a.pool._kalillac_owner_of(a.record) is a,
                    info_owner=a.record.info.get("kalillac_owner") is a,
                    physical_owner=a.current._kalillac_owner is a)
        return s.execute(text("SELECT pg_backend_pid()")).scalar()

    out = governed.run_governed(eng, work, deadline_s=5, space_shape=False)
    record(seen=seen, old_pid=pid, new_pid=out.result, map_entries=len(eng.sa.pool._kalillac_map()))
    assert all(seen.values()) and out.result != pid and len(eng.sa.pool._kalillac_map()) == 0


# --- R3 · refresh final comparison (socket-free) -------------------------------------------------------------------
class _StubCursor:
    def __init__(self, sent):
        self.sent = sent

    def execute(self, stmt):
        self.sent.append(stmt)


class _StubConn:
    def __init__(self):
        self.sent = []

    def cursor(self):
        return _StubCursor(self.sent)


class _StubAttempt:
    def __init__(self, samples):
        self._samples = iter(samples)
        self.limits_ms, self.approval, self.trace, self.refusals = 100, None, [], []

    def limit_ms(self):
        return next(self._samples)

    def note(self, *a):
        self.trace.append(a)

    def check_time(self, what):
        pass

    def refuse(self, why):
        raise governed.Refused(why)


@pytest.mark.parametrize("samples,admitted", [((20, 17, 14, 13), True), ((20, 17, 14, 10), False)],
                         ids=["final-sample-within-tolerance", "final-sample-outside-tolerance"])
def test_r3_refresh_final_comparison(samples, admitted, record):
    governed.CONTROLS["refresh_compensation"] = False
    a, conn = _StubAttempt(samples), _StubConn()
    try:
        governed._refresh(a, conn)
        result = "admitted"
    except governed.Refused as e:
        result = f"refused: {e}"
    record(samples=samples, result=result, refreshes_sent=len(conn.sent), limits_ms=a.limits_ms)
    assert (result == "admitted") is admitted and len(conn.sent) == governed.REFRESH_ROUNDS


def test_r3_nc_without_the_final_comparison_a_good_last_refresh_is_refused(record):
    """Negative control: the original loop refuses before comparing the sample after its last reply."""
    governed.CONTROLS["refresh_compensation"] = False
    governed.CONTROLS["refresh_final_comparison"] = False
    a, conn = _StubAttempt((20, 17, 14, 13)), _StubConn()
    with pytest.raises(governed.Refused) as err:
        governed._refresh(a, conn)
    record(error=str(err.value), refreshes_sent=len(conn.sent), limits_ms=a.limits_ms)
    assert a.limits_ms == 14                                # within 2 ms of the unchecked final sample (13)


# --- R4 · per-row executemany scope --------------------------------------------------------------------------------
@pytest.mark.parametrize("sql", ["UPDATE items SET note = :n WHERE id = :i RETURNING id",
                                 "SELECT :n, :i"], ids=["returning", "select"])
def test_r4_result_modes_refused_before_the_first_row(make_engine, log, sql, record):
    eng = make_engine()
    off = log.offset()
    with pytest.raises(governed.Refused) as err:
        governed.run_governed(eng, lambda s: s.execute(text(sql), [{"n": "a", "i": -1}, {"n": "b", "i": -2}]),
                              deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(error=str(err.value), server_statements=got)
    assert not any("$1" in g for g in got)               # no row of the batch reached the server
    assert "rowcount-only" in str(err.value)


def test_r4_nc_without_scope_a_returning_batch_runs_row_by_row(make_engine, log, record):
    governed.CONTROLS["executemany_scope"] = False
    eng = make_engine()
    off = log.offset()
    try:
        governed.run_governed(eng, lambda s: s.execute(text("UPDATE items SET note = :n WHERE id = :i RETURNING id"),
                                                       [{"n": "a", "i": -1}, {"n": "b", "i": -2}]),
                              deadline_s=5, cap=3)
    except Exception:                                      # noqa: BLE001
        pass
    got = statements(log, off, eng.app)
    record(server_statements=got)
    assert sum(1 for g in got if g.startswith("UPDATE items") and "RETURNING" in g) == 2


def test_r4_rowcount_only_insert_batch_supported(make_engine, observer, record):
    eng = make_engine()
    out = governed.run_governed(eng, lambda s: s.execute(text("INSERT INTO items (note) VALUES (:n)"),
                                                         [{"n": "r4-ins"}, {"n": "r4-ins"}, {"n": "r4-ins"}]).rowcount,
                                deadline_s=5, cap=3)
    record(rowcount=out.result, rows=rows(observer, "r4-ins"))
    assert out.result == 3 and rows(observer, "r4-ins") == 3


def test_r4_insertmanyvalues_unchanged(make_engine, log, record):
    eng = make_engine()
    styles = []
    event.listen(eng.sa, "before_cursor_execute",
                 lambda conn, cur, st, p, ctx, many: styles.append(ctx.execute_style.name) if "INSERT" in st else None)
    off = log.offset()
    governed.run_governed(eng, lambda s: [s.add(Item(note=f"r4-imv-{i}")) for i in range(3)], deadline_s=5, cap=3)
    got = [g for g in statements(log, off, eng.app) if g.startswith("INSERT")]
    record(styles=styles, inserts=got)
    assert styles == ["INSERTMANYVALUES"] and len(got) == 1


def test_r4_stale_row_detected_and_rolled_back(make_engine, observer, record):
    eng = make_engine()
    governed.run_governed(eng, lambda s: [s.add(Item(note=f"r4-stale-{i}")) for i in range(3)], deadline_s=5, cap=3)

    def work(s):
        items = list(s.scalars(select(Item).where(Item.note.like("r4-stale-%"))))
        observer.execute("DELETE FROM items WHERE note = 'r4-stale-1'")
        for it in items:
            it.note = it.note + "-u"

    with pytest.raises(orm_exc.StaleDataError) as err:
        governed.run_governed(eng, work, deadline_s=5, cap=3)
    updated = observer.execute("SELECT count(*) FROM items WHERE note LIKE 'r4-stale-%-u'").fetchone()[0]
    record(error=str(err.value)[:200], updated=updated)
    assert updated == 0


def test_r4_later_row_error_rolls_back_earlier_rows(make_engine, observer, record):
    eng = make_engine()
    governed.run_governed(eng, lambda s: [s.add(Item(note=f"r4-err-{i}")) for i in range(2)], deadline_s=5, cap=3)
    ids = [r[0] for r in observer.execute("SELECT id FROM items WHERE note LIKE 'r4-err-%' ORDER BY id")]

    with pytest.raises(sa_exc.IntegrityError):
        governed.run_governed(eng, lambda s: s.execute(text("UPDATE items SET note = :n WHERE id = :i"),
                                                       [{"n": "r4-err-changed", "i": ids[0]},
                                                        {"n": None, "i": ids[1]}]), deadline_s=5, cap=3)
    changed = rows(observer, "r4-err-changed")
    record(ids=ids, changed=changed)
    assert changed == 0

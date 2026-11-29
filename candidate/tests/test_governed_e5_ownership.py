"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e5_ownership.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 5: ownership is cleared before a pool record can become available to another borrower.
# 
# A one-slot pool forces the second borrower to receive exactly the record the first owner releases. The
# observation is taken at the moment the borrower's queue get returns, before any governed check runs.

import threading
import time

import pytest
from governed_pg_support import Item
from sqlalchemy import event, text

from kalillac_db import governed
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


def _observe_gets(eng):
    seen = []

    def hook(pool, rec):
        if getattr(pool, "_kalillac_engine", None) is eng:
            dbapi = rec.dbapi_connection
            seen.append({"t": time.monotonic(), "record": id(rec), "record_owner": rec.info.get("kalillac_owner"),
                         "physical_owner": getattr(dbapi, "_kalillac_owner", None) if dbapi is not None else None,
                         "physical": id(dbapi) if dbapi is not None else None})
    governed.TEST_HOOKS["on_queue_get"] = hook
    return seen


def _borrower(eng, started, result):
    def run():
        started.set()
        try:
            result["outcome"] = governed.run_governed(
                eng, lambda s: s.execute(text("SELECT pg_backend_pid()")).scalar(), deadline_s=8, cap=3)
        except BaseException as e:                       # noqa: BLE001
            result["error"] = e
    t = threading.Thread(target=run)
    return t


def _race(eng, owner_work, *, owner_kwargs=None):
    """Owner A holds the only record; borrower B waits for it; A releases through the path under test."""
    seen = _observe_gets(eng)
    b_started, b_result, a_info = threading.Event(), {}, {}
    b = _borrower(eng, b_started, b_result)

    def work(s):
        a_info["attempt"] = governed.current_attempt()
        a_info["record"] = id(governed.current_attempt().record)
        b.start()
        b_started.wait(2)
        time.sleep(0.3)                                   # B is now blocked in the governed queue wait
        return owner_work(s)

    try:
        a_info["outcome"] = governed.run_governed(eng, work, deadline_s=8, cap=3, **(owner_kwargs or {}))
    except BaseException as e:                            # noqa: BLE001
        a_info["error"] = e
    b.join(10)
    return seen, a_info, b_result


def _assert_clean_handover(seen, a_info, b_result):
    a = a_info["attempt"]
    b_gets = [g for g in seen if g["t"] > a.trace[0][0] and g["record"] == a_info["record"]]
    assert b_gets, "the borrower never received the released record"
    first = b_gets[-1]
    assert first["record_owner"] is None and first["physical_owner"] is None
    assert a.unbound_at <= first["t"]
    assert "outcome" in b_result, b_result.get("error")
    return first


@pytest.fixture()
def one_slot(make_engine):
    return make_engine(pool_size=1, max_overflow=0, pool_timeout=8)


def test_e5_a_ordinary_return(one_slot, record):
    seen, a_info, b = _race(one_slot, lambda s: s.add(Item(note="e5a")))
    first = _assert_clean_handover(seen, a_info, b)
    record(a=a_info["outcome"].outcome, disposition=a_info["attempt"].disposition, borrower_view=first,
           unbound_at=a_info["attempt"].unbound_at)


def test_e5_b_failed_checkout(one_slot, record):
    """The owner's checkout fails inside a checkout listener; SQLAlchemy checks the record back in."""
    eng = one_slot
    seen = _observe_gets(eng)
    b_started, b_result, a_info = threading.Event(), {}, {}
    b = _borrower(eng, b_started, b_result)
    state = {"fail_next": True}

    def listener(dbapi_connection, record_, proxy_):
        if state["fail_next"]:
            state["fail_next"] = False
            a = governed.current_attempt()
            a_info["attempt"], a_info["record"] = a, id(a.record)
            b.start()
            b_started.wait(2)
            time.sleep(0.3)
            raise RuntimeError("checkout listener failure")
    event.listen(eng.sa.pool, "checkout", listener)
    try:
        with pytest.raises(RuntimeError):
            governed.run_governed(eng, lambda s: None, deadline_s=8, cap=3)
        b.join(10)
    finally:
        event.remove(eng.sa.pool, "checkout", listener)
    first = _assert_clean_handover(seen, a_info, b_result)
    record(borrower_view=first, unbound_at=a_info["attempt"].unbound_at, trace=a_info["attempt"].trace[-4:])


def test_e5_c_owner_invalidation(one_slot, record):
    def work(s):
        s.execute(text("COMMIT"))                         # refused: the owner disposes the connection
    seen, a_info, b = _race(one_slot, work)
    first = _assert_clean_handover(seen, a_info, b)
    record(a_error=repr(a_info.get("error")), disposition=a_info["attempt"].disposition, borrower_view=first)
    assert a_info["attempt"].disposition == "invalidated" and first["physical"] is None


def test_e5_d_automatic_invalidation_on_disconnect(one_slot, observer, record):
    """SQLAlchemy invalidates and checks in the record itself, inside the owner's failing statement."""
    eng = one_slot
    checkins = []
    event.listen(eng.sa.pool, "checkin", lambda dbapi, rec: checkins.append(
        {"t": time.monotonic(), "dbapi_is_none": dbapi is None}))

    def work(s):
        pid = s.execute(text("SELECT pg_backend_pid()")).scalar()
        observer.execute("SELECT pg_terminate_backend(%s)", (pid,))
        time.sleep(0.2)
        s.execute(text("SELECT 'e5d-after-terminate'"))
    seen, a_info, b = _race(eng, work)
    first = _assert_clean_handover(seen, a_info, b)
    record(a_error=repr(a_info.get("error"))[:200], checkins=checkins, borrower_view=first,
           a_outcome=getattr(a_info["attempt"], "final_outcome", None))
    assert any(c["dbapi_is_none"] for c in checkins)     # the review's observation, reproduced
    assert a_info["attempt"].final_outcome in ("not_committed", "confirmed_rollback")


def test_e5_nc_clearing_after_put_exposes_stale_owner(one_slot, observer, record):
    """Negative control: clearing after the record re-enters the queue lets the borrower see the old owner.

    The automatic-invalidation path is used because there SQLAlchemy checks the record in by itself, inside
    the owner's failing statement, before the owner's own explicit unbinding can run."""
    governed.CONTROLS["clear_before_put"] = False
    governed.TEST_HOOKS["after_put_before_clear"] = lambda rec: time.sleep(0.3)

    def work(s):
        pid = s.execute(text("SELECT pg_backend_pid()")).scalar()
        observer.execute("SELECT pg_terminate_backend(%s)", (pid,))
        time.sleep(0.2)
        s.execute(text("SELECT 'e5nc-after-terminate'"))
    seen, a_info, b = _race(one_slot, work)
    stale = [g for g in seen if g["record_owner"] is not None and g["record"] == a_info["record"]]
    record(stale_views=len(stale), borrower_error=repr(b.get("error")))
    assert stale and isinstance(b.get("error"), governed.Refused)   # the bind check catches it; the record leaked

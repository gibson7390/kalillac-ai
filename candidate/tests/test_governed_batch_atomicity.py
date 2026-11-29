"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_b_batch_atomicity.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Batch atomicity: a failed governed batch makes the attempt irreversibly ineligible for COMMIT.
# 
# Independent evidence: the PostgreSQL statement log (what reached the server) and an observer connection (what is
# durable). The first row of each failing batch is admitted and executed before the failure.

import psycopg
import pytest
from governed_pg_support import rows, statements
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures

INSERT = "INSERT INTO items (note) VALUES (:n)"


def _inserts(got):
    return sum(1 for g in got if g.startswith("INSERT INTO items"))


def _batch(note, second, *, catch, seen, continue_after=False, before=None):
    def work(s):
        seen["attempt"] = governed.current_attempt()
        if before:
            before(s)
        try:
            s.execute(text(INSERT), [{"n": note}, {"n": second}])
        except Exception as e:                             # noqa: BLE001
            seen["caught"] = type(e).__name__
            seen["original"] = type(getattr(e, "orig", e)).__name__
            seen["marker_after_failure"] = governed.current_attempt().commit_ineligible is not None
            if not catch:
                raise
            if continue_after:                             # the application tries to carry on
                seen["continued_select"] = s.execute(text("SELECT 1")).scalar()
                s.execute(text(INSERT), {"n": note + "-continued"})
                seen["continued_insert"] = True
        else:
            raise AssertionError("expected the batch to fail")
    return work


def _run(eng, work):
    try:
        out = governed.run_governed(eng, work, deadline_s=5, cap=3)
        return out, None
    except BaseException as e:                             # noqa: BLE001
        return None, e


def _facts(log, off, eng, observer, note, seen, err):
    a = seen["attempt"]
    got = statements(log, off, eng.app)
    return {
        "server_statements": got, "inserts_admitted": _inserts(got), "commit_sent": "COMMIT" in got,
        "rollback_sent": "ROLLBACK" in got, "rollback_acknowledged": a.rollback_ack,
        "final_outcome": getattr(a, "final_outcome", None), "durable_rows": rows(observer, note),
        "raised": type(err).__name__ if err else None,
        "raised_is_original": err is not None and err is (a.commit_ineligible or (None, None))[1],
        "ineligible": a.commit_ineligible[0] if a.commit_ineligible else None,
        "disposition": a.disposition, **{k: v for k, v in seen.items() if k != "attempt"},
    }


# --- the required case: a caught client-side conversion failure ------------------------------------------------------
def test_b1_caught_client_side_conversion_failure_refuses_commit(make_engine, log, observer, record):
    eng, seen, note = make_engine(), {}, "b1-caught"
    off = log.offset()
    out, err = _run(eng, _batch(note, object(), catch=True, seen=seen))
    f = _facts(log, off, eng, observer, note, seen, err)
    record(**f)
    assert f["inserts_admitted"] == 1                      # first row admitted
    assert f["original"] == "ProgrammingError"             # second row failed in client-side conversion
    assert f["caught"] == "ProgrammingError"               # the application caught it
    assert not f["commit_sent"]                            # COMMIT refused
    assert f["rollback_sent"] and f["rollback_acknowledged"] and f["final_outcome"] == "confirmed_rollback"
    assert f["durable_rows"] == 0                          # zero durable rows
    assert isinstance(err, psycopg.ProgrammingError) and f["raised_is_original"]   # original classification


def test_b2_propagated_conversion_failure(make_engine, log, observer, record):
    eng, seen, note = make_engine(), {}, "b2-propagated"
    off = log.offset()
    out, err = _run(eng, _batch(note, object(), catch=False, seen=seen))
    f = _facts(log, off, eng, observer, note, seen, err)
    record(**f)
    assert f["inserts_admitted"] == 1 and not f["commit_sent"] and f["rollback_acknowledged"]
    assert f["durable_rows"] == 0 and isinstance(err, sa_exc.ProgrammingError)   # unchanged: SQLAlchemy-wrapped


@pytest.mark.parametrize("catch", [True, False], ids=["caught", "propagated"])
def test_b3_later_row_server_error(make_engine, log, observer, catch, record):
    eng, seen, note = make_engine(), {}, f"b3-server-{catch}"
    off = log.offset()
    out, err = _run(eng, _batch(note, None, catch=catch, seen=seen))   # NOT NULL violation on the server
    f = _facts(log, off, eng, observer, note, seen, err)
    record(**f)
    assert f["inserts_admitted"] == 2 and not f["commit_sent"] and f["rollback_acknowledged"]
    assert f["durable_rows"] == 0 and f["original"] == "NotNullViolation"
    raised_orig = getattr(err, "orig", err)
    assert type(raised_orig).__name__ == "NotNullViolation"            # never the later 'transaction aborted'


@pytest.mark.parametrize("catch", [True, False], ids=["caught", "propagated"])
def test_b4_deadline_interrupts_the_batch(make_engine, proxy, log, observer, catch, record):
    p = proxy()
    eng, seen, note = make_engine(port=p.port), {}, f"b4-deadline-{catch}"

    def arm(s):
        p.rules.append(harness.sql_rule(r"INSERT INTO items", ("delay_reply", 0.8)))

    work = _batch(note, "second", catch=catch, seen=seen, before=arm)
    off = log.offset()
    try:
        governed.run_governed(eng, work, deadline_s=0.5, cap=3)
        err = None
    except BaseException as e:                             # noqa: BLE001
        err = e
    f = _facts(log, off, eng, observer, note, seen, err)
    record(**f)
    assert f["inserts_admitted"] == 1 and not f["commit_sent"] and f["durable_rows"] == 0
    assert f["original"] == "DeadlineExceeded" and isinstance(err, governed.DeadlineExceeded)   # 504 preserved
    assert f["rollback_acknowledged"]


def test_b5_successful_batch_commits(make_engine, log, observer, record):
    eng, note = make_engine(), "b5-ok"
    seen = {}

    def work(s):
        seen["attempt"] = governed.current_attempt()
        return s.execute(text(INSERT), [{"n": note}, {"n": note}, {"n": note}]).rowcount

    off = log.offset()
    out = governed.run_governed(eng, work, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(outcome=out.outcome, rowcount=out.result, inserts=_inserts(got), durable=rows(observer, note),
           ineligible=seen["attempt"].commit_ineligible)
    assert out.outcome == "committed" and out.result == 3 and rows(observer, note) == 3
    assert seen["attempt"].commit_ineligible is None and "COMMIT" in got


def test_b6_continuation_after_failure_cannot_restore_eligibility(make_engine, log, observer, record):
    eng, seen, note = make_engine(), {}, "b6-continued"
    off = log.offset()
    out, err = _run(eng, _batch(note, object(), catch=True, seen=seen, continue_after=True))
    f = _facts(log, off, eng, observer, note, seen, err)
    a = seen["attempt"]
    with pytest.raises(AttributeError):
        a.commit_ineligible = None                         # no setter: eligibility cannot be reset
    f["continued_durable"] = rows(observer, note + "-continued")
    record(**f)
    assert seen["continued_select"] == 1 and seen["continued_insert"]   # later statements succeeded...
    assert f["inserts_admitted"] == 2 and not f["commit_sent"]          # ...and COMMIT was still refused
    assert f["durable_rows"] == 0 and f["continued_durable"] == 0 and f["rollback_acknowledged"]
    assert isinstance(err, psycopg.ProgrammingError) and f["raised_is_original"]


def test_b7_refused_batch_shape_caught(make_engine, log, observer, record):
    """A batch refused before its first row (RETURNING) also marks the attempt; an earlier single row is lost."""
    eng, seen, note = make_engine(), {}, "b7-shape"

    def work(s):
        seen["attempt"] = governed.current_attempt()
        s.execute(text(INSERT), {"n": note})
        try:
            s.execute(text("UPDATE items SET note = :n WHERE id = :i RETURNING id"), [{"n": "x", "i": -1},
                                                                                       {"n": "y", "i": -2}])
        except governed.Refused as e:
            seen["caught"] = str(e)

    off = log.offset()
    out, err = _run(eng, work)
    got = statements(log, off, eng.app)
    record(caught=seen.get("caught"), server_statements=got, durable=rows(observer, note), raised=repr(err))
    assert "rowcount-only" in seen["caught"] and "COMMIT" not in got and rows(observer, note) == 0
    assert isinstance(err, governed.Refused) and "rowcount-only" in str(err)


def test_b8_g1_refuses_even_if_the_root_commit_check_is_bypassed(make_engine, log, observer, monkeypatch, record):
    """The authoritative send boundary refuses on its own: do_commit without its marker check still cannot send."""
    def bypassing_do_commit(self, dbapi_connection):
        dbapi_connection = getattr(dbapi_connection, "dbapi_connection", dbapi_connection)
        a = governed._owner(dbapi_connection)
        a.armed, a.phase, a.token = False, "committing", dbapi_connection
        try:
            dbapi_connection.commit()
        finally:
            a.token = None

    monkeypatch.setattr(governed.GovernedDialect, "do_commit", bypassing_do_commit)
    eng, seen, note = make_engine(), {}, "b8-g1"
    off = log.offset()
    out, err = _run(eng, _batch(note, object(), catch=True, seen=seen))
    f = _facts(log, off, eng, observer, note, seen, err)
    f["g1_refusal"] = [r for r in seen["attempt"].refusals if "at the G1" in r]
    record(**f)
    assert f["g1_refusal"] and not f["commit_sent"] and f["durable_rows"] == 0


def test_b9_nc_without_the_marker_the_partial_batch_commits(make_engine, log, observer, record):
    """Negative control: without the irreversible marker, the caught failure lets the owner commit row one."""
    governed.CONTROLS["batch_failure_marker"] = False
    eng, seen, note = make_engine(), {}, "b9-nc"
    off = log.offset()
    out, err = _run(eng, _batch(note, object(), catch=True, seen=seen))
    got = statements(log, off, eng.app)
    record(outcome=out.outcome if out else None, server_statements=got, durable=rows(observer, note))
    assert out is not None and out.outcome == "committed" and "COMMIT" in got and rows(observer, note) == 1

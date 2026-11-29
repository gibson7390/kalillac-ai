"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e7_outcomes.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 7: confirmed rollback, committed and unknown outcomes stay distinct; unknown is never retried.

import pytest
from governed_pg_support import Item, rows, statements
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


def _pid(s):
    return s.execute(text("SELECT pg_backend_pid()")).scalar()


def test_e7_1_confirmed_rollback_and_healthy_reuse(make_engine, log, observer, record):
    eng = make_engine()
    pids, calls = [], []

    def failing(s):
        calls.append(1)
        pids.append(_pid(s))
        s.add(Item(note="e7-1"))
        s.flush()
        raise ValueError("business failure before COMMIT")

    off = log.offset()
    with pytest.raises(ValueError):
        governed.run_governed(eng, failing, deadline_s=5, cap=3)
    out = governed.run_governed(eng, lambda s: pids.append(_pid(s)), deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(pids=pids, calls=len(calls), server_statements=got, second=out.outcome)
    assert rows(observer, "e7-1") == 0 and len(calls) == 1
    assert pids[0] == pids[1]                             # acknowledged rollback: the connection was reused


def test_e7_2_committed(make_engine, observer, record):
    eng = make_engine()
    out = governed.run_governed(eng, lambda s: s.add(Item(note="e7-2")), deadline_s=5, cap=3)
    record(outcome=out.outcome, commit_result=out.attempt.commit_result, disposition=out.attempt.disposition)
    assert out.outcome == "committed" and rows(observer, "e7-2") == 1 and out.attempt.disposition == "returned"


@pytest.mark.parametrize("variant,action,expected_rows", [
    ("server-committed", "forward_swallow", 1),           # COMMIT reaches the server; its reply is lost
    ("server-rolled-back", "drop_close", 0),              # COMMIT never reaches the server
])
def test_e7_3_unknown_outcome_both_server_truths(make_engine, proxy, log, observer, variant, action,
                                                 expected_rows, record):
    p = proxy()
    eng = make_engine(port=p.port)
    note = f"e7-3-{variant}"
    calls, pids = [], []

    def work(s):
        calls.append(1)
        pids.append(_pid(s))
        s.add(Item(note=note))
        p.rules.append(harness.sql_rule(r"^COMMIT", action))

    off = log.offset()
    with pytest.raises(governed.UnknownCommit) as err:
        governed.run_governed(eng, work, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    a_disp = None
    out = governed.run_governed(eng, lambda s: pids.append(_pid(s)), deadline_s=5, cap=3)
    record(error=str(err.value)[:200], calls=len(calls), server_statements=got, rows=rows(observer, note),
           pids=pids, public=governed.UnknownCommit.public)
    assert rows(observer, note) == expected_rows
    assert len(calls) == 1 and sum(1 for g in got if g.startswith("INSERT INTO items")) == 1   # never retried
    assert got.count("COMMIT") == (1 if variant == "server-committed" else 0)
    assert pids[0] != pids[1]                             # the unknown connection was invalidated, not reused


def test_e7_4_no_work(make_engine, log, record):
    eng = make_engine()
    off = log.offset()
    out = governed.run_governed(eng, lambda s: None, deadline_s=5, cap=3, space_shape=False)
    got = statements(log, off, eng.app)
    record(outcome=out.outcome, server_statements=got)
    assert out.outcome == "no_work" and "BEGIN" not in got and "COMMIT" not in got


def test_e7_5_deadline_refusal_is_confirmed_rollback_and_reusable(make_engine, proxy, log, observer, record):
    p = proxy()
    eng = make_engine(port=p.port)
    seen = {}

    def work(s):
        seen["pid"] = _pid(s)
        s.add(Item(note="e7-5"))
        s.flush()
        seen["attempt"] = governed.current_attempt()
        p.rules.append(harness.sql_rule(r"e7-5-slow", ("delay_reply", 0.8)))
        s.execute(text("SELECT 'e7-5-slow'"))
        s.execute(text("SELECT 'e7-5-never'"))

    with pytest.raises(governed.DeadlineExceeded):
        governed.run_governed(eng, work, deadline_s=0.5, cap=3)
    a = seen["attempt"]
    record(outcome=a.final_outcome, disposition=a.disposition, rollback_ack=a.rollback_ack)
    assert a.final_outcome == "confirmed_rollback" and rows(observer, "e7-5") == 0
    # A deadline refusal changes no driver state and the ROLLBACK was acknowledged, so the connection is
    # reusable; interface refusals (Refused) always dispose of it (test_e2_n4).
    assert a.rollback_ack and a.disposition == "returned"

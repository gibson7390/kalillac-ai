"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e4_commit.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 4: owner-authorized root COMMIT after the final ORM flush; unauthorized commits; post-ack failures.

import pytest
from governed_pg_support import Item, rows, statements
from sqlalchemy import event, text

from kalillac_db import governed
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


def _raw(s):
    return s.connection().connection.dbapi_connection


def test_e4_p1_commit_after_final_flush_and_orm_event_order(make_engine, log, observer, record):
    eng = make_engine()
    order = []
    session_events = ("before_flush", "after_flush", "after_flush_postexec", "after_commit",
                      "after_transaction_end")
    added = []
    for name in session_events:
        fn = (lambda _n: lambda *a: order.append(("orm", _n)))(name)
        event.listen(governed.GovernedSession, name, fn)
        added.append((name, fn))
    event.listen(eng.sa, "commit", lambda conn: order.append(("connection", "commit event")))
    off = log.offset()
    try:
        out = governed.run_governed(eng, lambda s: s.add(Item(note="e4p1")), deadline_s=5, cap=3)
    finally:
        for name, fn in added:
            event.remove(governed.GovernedSession, name, fn)
    got = statements(log, off, eng.app)
    admits = [(t[2], t[3]) for t in out.attempt.trace if t[2] in ("admit", "ack")]
    record(orm_order=order, server_statements=got, admissions=admits)
    assert out.outcome == "committed" and rows(observer, "e4p1") == 1
    assert got.index(next(g for g in got if g.startswith("INSERT"))) < got.index("COMMIT")
    assert ("orm", "after_commit") not in order            # the ORM never reports a commit of its own
    assert order.index(("orm", "after_flush")) < order.index(("connection", "commit event"))


UNAUTHORIZED = {
    "business-session-commit": lambda s, eng: s.commit(),
    "business-connection-commit": lambda s, eng: s.connection().commit(),
    "business-raw-commit": lambda s, eng: _raw(s).commit(),
    "commit-statement": lambda s, eng: s.execute(text("COMMIT")),
    "end-statement": lambda s, eng: s.execute(text("END")),
}


@pytest.mark.parametrize("case", sorted(UNAUTHORIZED))
def test_e4_n1_unauthorized_commit_in_work_refused(make_engine, log, observer, case, record):
    eng = make_engine()
    note = f"e4n1-{case}"

    def work(s):
        s.add(Item(note=note))
        s.flush()
        UNAUTHORIZED[case](s, eng)

    off = log.offset()
    with pytest.raises(governed.GovernedError) as err:
        governed.run_governed(eng, work, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(error=str(err.value), server_statements=got)
    assert "COMMIT" not in got and rows(observer, note) == 0


HOOKS = {
    "before_flush-raw-commit": ("session", "before_flush", lambda session, *a: _raw(session).commit()),
    "after_flush-raw-commit": ("session", "after_flush", lambda session, *a: _raw(session).commit()),
    "after_flush-connection-commit": ("session", "after_flush", lambda session, *a: session.connection().commit()),
    "connection-commit-event-raw-commit": ("engine", "commit", lambda conn: conn.connection.dbapi_connection.commit()),
}


@pytest.mark.parametrize("case", sorted(HOOKS))
def test_e4_n2_commit_from_flush_and_commit_hooks_refused(make_engine, log, observer, case, record):
    eng = make_engine()
    where, name, fn = HOOKS[case]
    target = governed.GovernedSession if where == "session" else eng.sa
    event.listen(target, name, fn)
    note = f"e4n2-{case}"
    off = log.offset()
    try:
        with pytest.raises(Exception) as err:
            governed.run_governed(eng, lambda s: s.add(Item(note=note)), deadline_s=5, cap=3)
    finally:
        event.remove(target, name, fn)
    got = statements(log, off, eng.app)
    record(error=repr(err.value)[:300], server_statements=got)
    assert "COMMIT" not in got and rows(observer, note) == 0


def test_e4_n3_raw_rollback_cannot_restart_the_transaction(make_engine, log, observer, record):
    eng = make_engine()

    def work(s):
        s.add(Item(note="e4n3"))
        s.flush()
        _raw(s).rollback()                                  # ends the business transaction
        s.execute(text("SELECT 'e4n3-after-rollback'"))     # would need a new BEGIN

    off = log.offset()
    with pytest.raises(governed.Refused) as err:
        out = governed.run_governed(eng, work, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(error=str(err.value), server_statements=got)
    assert got.count("BEGIN") == 1 and "ROLLBACK" in got and "COMMIT" not in got
    assert not any("e4n3-after-rollback" in g for g in got) and rows(observer, "e4n3") == 0


def test_e4_n4_owner_commit_after_hidden_rollback_is_confirmed_rollback(make_engine, log, observer, record):
    eng = make_engine()
    seen = {}

    def work(s):
        s.add(Item(note="e4n4"))
        s.flush()
        _raw(s).rollback()
        seen["attempt"] = governed.current_attempt()

    with pytest.raises(governed.Refused) as err:
        governed.run_governed(eng, work, deadline_s=5, cap=3, space_shape=False)
    a = seen["attempt"]
    record(error=str(err.value), outcome=a.final_outcome, rollback_ack=a.rollback_ack)
    assert a.final_outcome == "confirmed_rollback" and rows(observer, "e4n4") == 0


def test_e4_p2_genuine_post_ack_failure_keeps_committed(make_engine, log, observer, record):
    eng = make_engine()

    def fail_on_close(session, transaction):
        if transaction.parent is None:
            raise RuntimeError("post-ack failure while closing the session")

    event.listen(governed.GovernedSession, "after_transaction_end", fail_on_close)
    try:
        out = governed.run_governed(eng, lambda s: s.add(Item(note="e4p2")), deadline_s=5, cap=3)
    finally:
        event.remove(governed.GovernedSession, "after_transaction_end", fail_on_close)
    record(outcome=out.outcome, post_ack_failures=out.attempt.post_ack_failures,
           commit_result=out.attempt.commit_result)
    assert out.outcome == "committed" and rows(observer, "e4p2") == 1
    assert "RuntimeError" in out.attempt.post_ack_failures      # recorded by type only (redaction)


def test_e4_p3_network_loss_right_after_ack_keeps_committed(make_engine, proxy, observer, log, record):
    p = proxy()
    eng = make_engine(port=p.port)
    import governed_pg_support as harness
    p.rules.append(harness.sql_rule(r"^COMMIT", "close_after_reply"))
    out = governed.run_governed(eng, lambda s: s.add(Item(note="e4p3")), deadline_s=5, cap=3)
    disposition = out.attempt.disposition
    # The next attempt finds the connection dead at its ping and reconnects on the same record.
    out2 = governed.run_governed(eng, lambda s: s.execute(text("SELECT 1")).scalar(), deadline_s=5, cap=3)
    record(outcome=out.outcome, disposition=disposition, next_outcome=out2.outcome,
           next_trace=[t[2:] for t in out2.attempt.trace if t[2] in ("handoff", "connect", "bind")])
    assert out.outcome == "committed" and rows(observer, "e4p3") == 1 and out2.outcome == "committed"


def test_e4_nc_without_owner_token_flush_hook_commits_early(make_engine, log, observer, record):
    """Negative control: without the owner token a raw COMMIT inside after_flush reaches the server."""
    eng = make_engine()
    governed.CONTROLS["owner_token"] = False
    fn = HOOKS["after_flush-raw-commit"][2]
    event.listen(governed.GovernedSession, "after_flush", fn)
    off = log.offset()
    try:
        try:
            governed.run_governed(eng, lambda s: s.add(Item(note="e4nc")), deadline_s=5, cap=3)
        except Exception:                                   # noqa: BLE001
            pass
    finally:
        event.remove(governed.GovernedSession, "after_flush", fn)
    got = statements(log, off, eng.app)
    record(server_statements=got, rows=rows(observer, "e4nc"))
    assert "COMMIT" in got and rows(observer, "e4nc") == 1  # committed during the flush, before the owner

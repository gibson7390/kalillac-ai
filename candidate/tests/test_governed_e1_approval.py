"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e1_approval.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 1: statement authorization bound to the actual SQL and execution context.

import weakref

import pytest
from governed_pg_support import Item, rows, statements
from sqlalchemy import event, text

from kalillac_db import governed
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


def test_e1_p1_approved_statements_admitted_in_order(make_engine, log, observer, record):
    eng = make_engine()
    off = log.offset()
    out = governed.run_governed(eng, lambda s: s.add(Item(note="e1p1")), deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(outcome=out.outcome, server_statements=got, trace=out.attempt.trace)
    assert out.outcome == "committed" and rows(observer, "e1p1") == 1
    assert got[0] == "BEGIN" and got[1] == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
    assert got[2].startswith("SET LOCAL lock_timeout") and got[3].startswith("SET LOCAL statement_timeout")
    # The pending object is written by the owner's final flush, after the closing limits and before COMMIT.
    insert = next(i for i, g in enumerate(got) if g.startswith("INSERT INTO items"))
    assert got[insert - 1].startswith("SET LOCAL statement_timeout") and got[insert + 1:] == ["COMMIT"]


def _substitute(eng, make_sql):
    def handler(cursor, statement, parameters, context):
        if "original-e1" in statement:
            cursor.execute(make_sql(statement))       # a do_execute listener running other SQL on the same cursor
            return True
        return False
    event.listen(eng.sa, "do_execute", handler)


def test_e1_n1_do_execute_listener_substitution_refused(make_engine, log, record):
    eng = make_engine()
    _substitute(eng, lambda s: "SELECT 'substituted-e1n1'")
    off = log.offset()
    with pytest.raises(governed.Refused) as err:
        governed.run_governed(eng, lambda s: s.execute(text("SELECT 'original-e1n1'")), deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(error=str(err.value), server_statements=got)
    assert not any("substituted-e1n1" in g or "original-e1n1" in g for g in got)
    assert "COMMIT" not in got and "ROLLBACK" in got


def test_e1_n2_identical_text_different_object_refused(make_engine, log, record):
    eng = make_engine()
    _substitute(eng, lambda s: "".join(list(s)))     # equal text, a different object
    off = log.offset()
    with pytest.raises(governed.Refused):
        governed.run_governed(eng, lambda s: s.execute(text("SELECT 'original-e1n2'")), deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(server_statements=got)
    assert not any("original-e1n2" in g for g in got)


def test_e1_n3_abandoned_approval_cleared(make_engine, log, record):
    eng = make_engine()
    seen = {}

    def work(s):
        try:
            s.execute(text("SELECT :x"), {"x": object()})   # fails in conversion, before any send
        except Exception as e:                              # noqa: BLE001
            seen["first_error"] = type(e).__name__
        a = governed.current_attempt()
        seen["approval_after_failure"] = a.approval
        raw = s.connection().connection.dbapi_connection
        raw.cursor().execute("SELECT 'after-abandon-e1n3'")  # a later raw send on the governed connection

    off = log.offset()
    with pytest.raises(governed.Refused):
        governed.run_governed(eng, work, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(seen=seen, server_statements=got)
    assert seen["approval_after_failure"] is None
    assert not any("after-abandon-e1n3" in g for g in got)


def test_e1_n4_actual_statement_is_what_is_checked(make_engine, log, observer, record):
    eng = make_engine()

    @event.listens_for(eng.sa, "before_cursor_execute", retval=True)
    def rewrite(conn, cursor, statement, parameters, context, executemany):
        if "rewrite-to-commit" in statement:
            return "COMMIT", parameters
        if "rewrite-to-select" in statement:
            return "SELECT 'rewritten-e1n4'", parameters
        return statement, parameters

    off = log.offset()
    out = governed.run_governed(eng, lambda s: s.execute(text("SELECT 'rewrite-to-select'")), deadline_s=5, cap=3)
    with pytest.raises(governed.Refused):
        governed.run_governed(eng, lambda s: s.execute(text("SELECT 'rewrite-to-commit'")), deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    record(outcome=out.outcome, server_statements=got)
    assert "SELECT 'rewritten-e1n4'" in got and got.count("COMMIT") == 1       # only the first attempt's own COMMIT


def test_e1_nc_cursor_only_approval_admits_substitution(make_engine, log, record):
    """Negative control: an approval naming only the cursor (the ND-5T design) lets a listener substitute SQL."""
    eng = make_engine()
    governed.CONTROLS["approval_binding"] = False

    @event.listens_for(eng.sa, "before_cursor_execute")
    def nd5t_style(conn, cursor, statement, parameters, context, executemany):
        a = governed.current_attempt()
        if a is not None and a.phase == "active":
            a.approval = governed.Approval(weakref.ref(cursor), None, None, context, begin_ok=True)

    _substitute(eng, lambda s: "SELECT 'substituted-e1nc'")
    off = log.offset()
    try:
        governed.run_governed(eng, lambda s: s.execute(text("SELECT 'original-e1nc'")), deadline_s=5, cap=3)
    except governed.GovernedError:
        pass
    got = statements(log, off, eng.app)
    record(server_statements=got)
    assert "SELECT 'substituted-e1nc'" in got        # the hazard the binding removes

"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e2_protocol.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 2: no pipeline or protocol-control send; every unsupported driver entry point refused before it sends.

import psycopg
import pytest
from governed_pg_support import frontend, statements
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


def _raw(s):
    return s.connection().connection.dbapi_connection


def _proxied(make_engine, proxy):
    p = proxy()
    return make_engine(port=p.port), p


def test_e2_c1_control_empty_pipeline_sends_sync_on_plain_connection(cluster, proxy, record):
    """Control (ungoverned psycopg): an empty pipeline still sends a Sync message, the review's finding."""
    p = proxy()
    conn = psycopg.connect(**harness.tcp_params(p.port, "control-e2c1"))
    mark = p.mark()
    with conn.pipeline():
        pass
    msgs = frontend(p, mark)
    conn.close()
    record(frontend_messages=msgs)
    assert ("S", "") in msgs and not any(t in ("P", "B", "E", "Q") for t, _ in msgs)


@pytest.mark.parametrize("intrans", [False, True], ids=["idle", "in-transaction"])
def test_e2_n1_pipeline_refused_before_any_message(make_engine, proxy, log, intrans, record):
    eng, p = _proxied(make_engine, proxy)
    seen = {}

    def work(s):
        raw = _raw(s)
        seen["mark"] = p.mark()
        try:
            with raw.pipeline():
                pass
        finally:
            seen["pipeline_attr"] = raw._pipeline
            seen["msgs"] = frontend(p, seen["mark"])

    with pytest.raises(governed.Refused):
        governed.run_governed(eng, work, deadline_s=5, cap=3, space_shape=intrans)
    record(**seen)
    assert seen["msgs"] == [] and seen["pipeline_attr"] is None


def test_e2_nc_pipeline_refusal_removed_sends_sync(make_engine, proxy, record):
    """Negative control: without the pipeline refusal, an empty pipeline on a governed connection sends Sync."""
    eng, p = _proxied(make_engine, proxy)
    # Corrected suite: the shared pipeline-entry guards (constructor and enter) now also refuse this route, so the
    # control removes every pipeline layer. Removing the subclass override alone no longer reproduces the hazard.
    governed.CONTROLS["pipeline_refusal"] = False
    governed.CONTROLS["pipeline_init_guard"] = False
    governed.CONTROLS["pipeline_enter_guard"] = False
    seen = {}

    def work(s):
        raw = _raw(s)
        mark = p.mark()
        with raw.pipeline():
            pass
        seen["msgs"] = frontend(p, mark)

    try:
        governed.run_governed(eng, work, deadline_s=5, cap=3)
    except governed.GovernedError:
        pass
    record(**seen)
    assert ("S", "") in seen["msgs"]


CASES = {
    "governed-cursor-executemany": lambda raw: raw.cursor().executemany("SELECT %s", [(1,), (2,)]),
    "direct-cursor-executemany": lambda raw: psycopg.Cursor(raw).executemany("SELECT %s", [(1,), (2,)]),
    "stream": lambda raw: list(raw.cursor().stream("SELECT 'e2-stream'")),
    "copy": lambda raw: raw.cursor().copy("COPY items TO STDOUT").__enter__(),
    "transaction-context": lambda raw: raw.transaction().__enter__(),
    "tpc_begin": lambda raw: raw.tpc_begin("e2-xid"),
    "connection-execute": lambda raw: raw.execute("SELECT 'e2-conn-execute'"),
    "client-cursor": lambda raw: psycopg.ClientCursor(raw).execute("SELECT 'e2-client'"),
    "raw-cursor": lambda raw: psycopg.RawCursor(raw).execute("SELECT 'e2-rawcursor'"),
    "direct-cursor": lambda raw: psycopg.Cursor(raw).execute("SELECT 'e2-direct'"),
    "direct-cursor-prepare": lambda raw: psycopg.Cursor(raw).execute("SELECT 'e2-prepare'", prepare=True),
    "unapproved-governed-cursor": lambda raw: raw.cursor().execute("SELECT 'e2-unapproved'"),
    "server-cursor-by-name": lambda raw: raw.cursor(name="e2srv").execute("SELECT 'e2-server'"),
    "server-cursor-direct": lambda raw: psycopg.ServerCursor(raw, "e2srv2").execute("SELECT 'e2-server2'"),
    "raw-commit-statement": lambda raw: raw.cursor().execute("COMMIT"),
}


@pytest.mark.parametrize("intrans", [False, True], ids=["idle", "in-transaction"])
@pytest.mark.parametrize("case", sorted(CASES))
def test_e2_n2_entry_point_refused_before_send(make_engine, proxy, log, case, intrans, record):
    eng, p = _proxied(make_engine, proxy)
    seen = {}

    def work(s):
        raw = _raw(s)
        seen["status_before"] = psycopg.pq.TransactionStatus(raw.pgconn.transaction_status).name
        seen["mark"] = p.mark()
        try:
            CASES[case](raw)
        finally:
            seen["msgs"] = frontend(p, seen["mark"])
            seen["tpc_marker"] = raw._tpc
            seen["pipeline_attr"] = raw._pipeline

    off = log.offset()
    with pytest.raises(governed.Refused) as err:
        governed.run_governed(eng, work, deadline_s=5, cap=3, space_shape=intrans)
    a = err.value
    got = statements(log, off, eng.app)
    record(error=str(a), server_statements=got, **seen)
    assert seen["msgs"] == [], f"{case} sent {seen['msgs']}"
    assert seen["tpc_marker"] is None and seen["pipeline_attr"] is None
    assert not any("e2-" in g for g in got) and "COMMIT" not in got


def test_e2_n3_sqlalchemy_executemany_is_one_approved_statement_per_row(make_engine, proxy, log, record):
    """SQLAlchemy executemany never reaches the driver's pipelined executemany: each row is its own send."""
    eng, p = _proxied(make_engine, proxy)
    seen = {}

    def work(s):
        mark = p.mark()
        s.execute(text("UPDATE items SET note = :n WHERE id = :i"), [{"n": "a", "i": -1}, {"n": "b", "i": -2}])
        seen["msgs"] = frontend(p, mark)

    off = log.offset()
    governed.run_governed(eng, work, deadline_s=5, cap=3)
    got = statements(log, off, eng.app)
    groups, cur = [], []
    for t_, _ in seen["msgs"]:
        cur.append(t_)
        if t_ == "S":
            groups.append(cur)
            cur = []
    record(frontend_groups=groups, server_statements=got)
    assert sum(1 for g in got if g.startswith("UPDATE items")) == 2
    assert all(g[-1] == "S" and "P" in g for g in groups)          # no Sync without a statement before it


def test_e2_nc3_without_per_row_executemany_it_is_refused(make_engine, record):
    """Control for the compatibility decision: refusing SQLAlchemy executemany breaks an ORM multi-row flush."""
    eng = make_engine()
    governed.CONTROLS["per_row_executemany"] = False
    with pytest.raises(governed.Refused) as err:
        governed.run_governed(eng, lambda s: s.execute(text("UPDATE items SET note = :n WHERE id = :i"),
                                                     [{"n": "a", "i": -1}, {"n": "b", "i": -2}]),
                              deadline_s=5, cap=3)
    record(error=str(err.value))


def test_e2_n4_refusal_disposes_connection(make_engine, observer, record):
    eng = make_engine()
    pids = []

    def tpc_work(s):
        pids.append(s.execute(text("SELECT pg_backend_pid()")).scalar())
        _raw(s).tpc_begin("e2-dispose")

    with pytest.raises(governed.Refused):
        governed.run_governed(eng, tpc_work, deadline_s=5, cap=3)
    out = governed.run_governed(eng, lambda s: pids.append(s.execute(text("SELECT pg_backend_pid()")).scalar()),
                                deadline_s=5, cap=3)
    record(pids=pids, outcome=out.outcome)
    assert pids[0] != pids[1]                      # the refused connection was invalidated, not reused


def test_e2_p1_no_named_prepared_statements(make_engine, proxy, cluster, record):
    eng, p = _proxied(make_engine, proxy)
    mark = p.mark()
    governed.run_governed(eng, lambda s: [s.execute(text("SELECT 'e2-repeat'")) for _ in range(12)],
                          deadline_s=5, cap=3)
    governed_parses = [m for t, m in frontend(p, mark) if t == "P"]
    ctrl = psycopg.connect(**harness.tcp_params(p.port, "control-e2p1"))
    mark2 = p.mark()
    for _ in range(8):
        ctrl.execute("SELECT 'e2-repeat-control'")
    control_parses = [m for t, m in frontend(p, mark2) if t == "P"]
    ctrl.close()
    record(governed_parses=governed_parses, control_parses=control_parses)
    assert governed_parses and all(m.startswith("name=''") for m in governed_parses)
    assert any(not m.startswith("name=''") for m in control_parses)   # the default threshold does prepare

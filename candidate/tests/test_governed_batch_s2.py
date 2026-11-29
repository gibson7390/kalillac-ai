"""Phase 4C.3B S2: the batch cases the assignment names that the ported ND-5F suites do not cover directly.

* An empty batch: nothing is sent, the attempt stays eligible, and a later row commits normally.
* Cancellation between rows (caught and propagated): the first row reached the server, no COMMIT is sent, the
  ROLLBACK is acknowledged, nothing is durable, and the original `Cancelled` (499) is raised.

The deadline between rows, stale rows, unsupported result modes, later-row server errors and client conversion
errors are covered by the ported suites (b1-b9, r4, c11, c12). Independent evidence: the PostgreSQL statement log
and an observer connection.
"""
import threading

import pytest
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures
from test_governed_batch_atomicity import INSERT, _batch, _facts


def test_s2_empty_batch_sends_nothing_and_keeps_the_attempt_eligible(make_engine, log, observer, record):
    eng, note, seen = make_engine(), "s2-empty", {}

    def work(s):
        a = seen["attempt"] = governed.current_attempt()
        connection = s.connection()
        cursor = connection.connection.cursor()                   # a GovernedCursor of the attempt's connection
        before = log.offset()
        eng.sa.dialect.do_executemany(cursor, "INSERT INTO items (note) VALUES (%(n)s)", [], None)
        seen["empty_rowcount"] = cursor._kalillac_many_rowcount
        seen["empty_sent"] = harness.statements(log, before, eng.app)
        seen["eligible_after_empty"] = a.commit_ineligible is None
        s.execute(text(INSERT), {"n": note})
        return True

    off = log.offset()
    out = governed.run_governed(eng, work, deadline_s=5, cap=3)
    f = _facts(log, off, eng, observer, note, seen, None)
    record(outcome=out.outcome, **f)
    assert seen["empty_rowcount"] == 0 and seen["empty_sent"] == [] and seen["eligible_after_empty"]
    assert out.outcome == "committed" and f["commit_sent"] and f["durable_rows"] == 1


@pytest.mark.parametrize("catch", [True, False], ids=["caught", "propagated"])
def test_s2_cancellation_between_rows_never_commits_and_keeps_499(make_engine, proxy, log, observer, catch, record):
    p = proxy()
    eng, seen, note = make_engine(port=p.port), {}, f"s2-cancel-{catch}"
    flag = threading.Event()

    def arm(s):
        # The first row's reply is delayed; the request is cancelled while it is in flight, so the cancellation is
        # seen at the second row's admission.
        p.rules.append(harness.sql_rule(r"INSERT INTO items", ("delay_reply", 0.4)))
        threading.Timer(0.15, flag.set).start()

    work = _batch(note, "second", catch=catch, seen=seen, before=arm)
    off = log.offset()
    try:
        governed.run_governed(eng, work, deadline_s=5, cap=3, cancelled=flag.is_set)
        err = None
    except BaseException as e:                             # noqa: BLE001
        err = e
    f = _facts(log, off, eng, observer, note, seen, err)
    record(**f)
    assert f["inserts_admitted"] == 1 and not f["commit_sent"] and f["durable_rows"] == 0
    assert f["original"] == "Cancelled" and isinstance(err, governed.Cancelled)        # 499 preserved
    assert f["rollback_acknowledged"]
    if catch:
        assert f["raised_is_original"] and f["ineligible"] is not None

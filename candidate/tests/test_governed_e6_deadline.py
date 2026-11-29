"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e6_deadline.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 6: the absolute deadline is enforced separately from the per-statement cap.

import re
import time

import pytest
from governed_pg_support import statements
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


def _timeouts(got):
    """statement_timeout values in send order: the baseline SET LOCAL form and the one-round-trip refresh."""
    out = []
    for g in got:
        m = re.match(r"SET LOCAL statement_timeout = '(\d+)ms'", g) or             re.search(r"set_config\('statement_timeout', '(\d+)ms', true\)", g)
        if m:
            out.append(int(m.group(1)))
    return out


def test_e6_p1_cap_binds_when_the_deadline_is_far(make_engine, log, record):
    eng = make_engine()
    off = log.offset()
    t0 = time.monotonic()
    with pytest.raises(sa_exc.OperationalError) as err:
        governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_sleep(3)")), deadline_s=6, cap=1.0)
    elapsed = time.monotonic() - t0
    got = statements(log, off, eng.app)
    record(elapsed=elapsed, timeouts=_timeouts(got), error=str(err.value)[:160])
    assert _timeouts(got)[0] == 1000 and "statement timeout" in str(err.value) and 0.9 < elapsed < 2.0


def test_e6_p2_deadline_binds_when_shorter_than_the_cap(make_engine, log, record):
    eng = make_engine()
    off = log.offset()
    t0 = time.monotonic()
    with pytest.raises(sa_exc.OperationalError) as err:
        governed.run_governed(eng, lambda s: s.execute(text("SELECT pg_sleep(3)")), deadline_s=1.2, cap=3.0)
    elapsed = time.monotonic() - t0
    got = statements(log, off, eng.app)
    record(elapsed=elapsed, timeouts=_timeouts(got))
    assert 1000 <= _timeouts(got)[0] <= 1200 and 0.9 < elapsed < 1.8


def test_e6_p3_absolute_deadline_refuses_the_next_admission(make_engine, proxy, log, record):
    p = proxy()
    eng = make_engine(port=p.port)

    def work(s):
        p.rules.append(harness.sql_rule(r"e6p3-first", ("delay_reply", 0.8)))
        s.execute(text("SELECT 'e6p3-first'"))            # admitted in time; its reply arrives after the deadline
        s.execute(text("SELECT 'e6p3-second'"))

    off = log.offset()
    with pytest.raises(governed.DeadlineExceeded) as err:
        governed.run_governed(eng, work, deadline_s=0.5, cap=3.0)
    got = statements(log, off, eng.app)
    record(error=str(err.value), public=governed.DeadlineExceeded.public, server_statements=got)
    assert "SELECT 'e6p3-first'" in got and "SELECT 'e6p3-second'" not in got and "COMMIT" not in got


def test_e6_nc_without_absolute_check_the_late_statement_is_sent(make_engine, proxy, log, record):
    """Negative control: with only the per-statement cap, the second statement is sent after the deadline."""
    p = proxy()
    eng = make_engine(port=p.port)
    governed.CONTROLS["absolute_deadline"] = False

    def work(s):
        p.rules.append(harness.sql_rule(r"e6nc-first", ("delay_reply", 0.8)))
        s.execute(text("SELECT 'e6nc-first'"))
        s.execute(text("SELECT 'e6nc-second'"))

    off = log.offset()
    try:
        governed.run_governed(eng, work, deadline_s=0.5, cap=3.0)
    except Exception:                                     # noqa: BLE001
        pass
    got = statements(log, off, eng.app)
    record(server_statements=got)
    assert "SELECT 'e6nc-second'" in got


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.mark.parametrize("remaining,admitted", [(0.0005, False), (0.0015, True)], ids=["0.5ms", "1.5ms"])
def test_e6_p4_sub_millisecond_remainder(make_engine, log, remaining, admitted, record):
    eng = make_engine()
    clock = FakeClock()
    seen = {}

    def work(s):
        clock.t = 1000.0 + 10.0 - remaining              # the absolute deadline is 10 s after the fake start
        a = governed.current_attempt()
        seen["remaining"] = a.remaining()
        seen["baseline_ensure_open_would_pass"] = a.remaining() > 0
        s.execute(text("SELECT 'e6p4-probe'"))
        clock.t = 1000.0                                  # let the closing steps run

    off = log.offset()
    try:
        out = governed.run_governed(eng, work, deadline_s=10.0, cap=3.0, clock=clock)
        seen["outcome"] = out.outcome
    except governed.DeadlineExceeded as e:
        seen["refused"] = str(e)
    got = statements(log, off, eng.app)
    record(seen=seen, server_statements=got)
    assert ("SELECT 'e6p4-probe'" in got) is admitted
    assert seen["baseline_ensure_open_would_pass"]
    if not admitted:
        assert governed.DeadlineExceeded.public == (504, "request_timeout")


def _stale_then_query(p, delay, marker):
    def work(s):
        time.sleep(0.05)                                  # the closing SET LOCAL values are now stale by >2 ms
        p.rules.append(harness.sql_rule(r"set_config\('lock_timeout'", ("delay_reply", delay)))
        s.execute(text(f"SELECT '{marker}'"))
    return work


def test_e6_p5_delayed_refresh_reply_past_the_deadline(make_engine, proxy, log, record):
    p = proxy()
    eng = make_engine(port=p.port)
    off = log.offset()
    with pytest.raises(governed.DeadlineExceeded):
        governed.run_governed(eng, _stale_then_query(p, 1.0, "e6p5"), deadline_s=1.0, cap=3.0)
    got = statements(log, off, eng.app)
    record(server_statements=got, timeouts=_timeouts(got))
    assert len(_timeouts(got)) >= 2 and "SELECT 'e6p5'" not in got


def test_e6_p6_delayed_refresh_reply_is_resampled(make_engine, proxy, log, record, monkeypatch):
    """A delayed refresh reply (200 ms) is re-sampled and refreshed again before the statement (2 ms tolerance)."""
    p = proxy()
    eng = make_engine(port=p.port)
    off = log.offset()
    out = governed.run_governed(eng, _stale_then_query(p, 0.2, "e6p6"), deadline_s=2.5, cap=3.0)
    got = statements(log, off, eng.app)
    # S2 port: trace notes carry only the statement keyword (redaction); the work's statement is the only SELECT.
    approvals = [t[4] for t in out.attempt.trace if t[2] == "approve" and t[3] == "SELECT"]
    record(server_statements=got, timeouts=_timeouts(got), approval_note=approvals)
    t = _timeouts(got)
    assert "SELECT 'e6p6'" in got and len(t) >= 3 and t[1] > t[2]     # a second refresh after the delayed reply
    lim, tgt = map(int, re.findall(r"(\d+)ms", approvals[0]))
    assert lim <= tgt + governed.REFRESH_TOLERANCE_MS


def test_e6_nc2_without_resampling_a_stale_limit_is_used(make_engine, proxy, log, record, monkeypatch):
    monkeypatch.setattr(governed, "REFRESH_TOLERANCE_MS", 10)
    p = proxy()
    eng = make_engine(port=p.port)
    governed.CONTROLS["refresh_resample"] = False
    out = governed.run_governed(eng, _stale_then_query(p, 0.2, "e6nc2"), deadline_s=2.5, cap=3.0)
    approvals = [t[4] for t in out.attempt.trace if t[2] == "approve" and t[3] == "SELECT"]   # S2 port: redaction
    lim, tgt = map(int, re.findall(r"(\d+)ms", approvals[0]))
    record(approval_note=approvals)
    assert lim > tgt + governed.REFRESH_TOLERANCE_MS                  # the hazard the re-sampling removes


def test_e6_p7_cancellation_refuses_the_next_admission(make_engine, log, record):
    eng = make_engine()
    flag = {"cancelled": False}

    def work(s):
        s.execute(text("SELECT 'e6p7-before'"))
        flag["cancelled"] = True
        s.execute(text("SELECT 'e6p7-after'"))

    off = log.offset()
    with pytest.raises(governed.Cancelled):
        governed.run_governed(eng, work, deadline_s=5, cap=3, cancelled=lambda: flag["cancelled"])
    got = statements(log, off, eng.app)
    record(server_statements=got, public=governed.Cancelled.public)
    assert "SELECT 'e6p7-before'" in got and "SELECT 'e6p7-after'" not in got and "ROLLBACK" in got

"""Phase 4C.3B S2 correction (S2-4): governed diagnostics never carry SQL text, parameter values, credentials,
customer content or private connection information, on expiry, cancellation, refusal and exception paths.

Each case plants distinct synthetic canaries (in the SQL text, in a parameter value, in customer-like content, in
the password and in the TLS host name) and inspects every governed diagnostic: the opt-in trace (this process runs
with KALILLAC_GOVERNED_TRACE=1), refusal records, the messages and reprs of every governed exception in the raised
chain, and the reprs of the attempt, its approval and the outcome. The non-sensitive evidence a diagnosis needs
(phase, keyword, kind of refusal, timings and limits) must still be present.

Scope: errors raised by the database or driver themselves (for example a PostgreSQL error, or libpq's connection
failure) are the original failures the contract raises unchanged; the governed engine adds nothing to them, records
only their type names, and SQLAlchemy is created with hide_parameters=True.
"""
import pytest
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls, tcp_params)  # fixtures

SQL = "zzsqlcanary4c3b"
PARAM = "zz-param-canary-4c3b"
CONTENT = "zz-customer-content-canary-4c3b"
SECRET = "zz-password-canary-4c3b"
HOST = "zz-host-canary-4c3b.invalid"
CANARIES = (SQL, PARAM, CONTENT, SECRET, HOST)


def _engine(make_engine, cluster):
    # hostaddr is what is connected; host is only the TLS name, so a canary host name still connects (no TLS here).
    params = tcp_params(cluster.port, "privacy", host=HOST, password=SECRET)
    return make_engine(params=params)


def _exception_chain(error):
    seen, out = set(), []
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        out.append(error)
        error = error.__cause__ or error.__context__
    return out


def _diagnostics(attempt, error=None, outcome=None):
    """Every governed diagnostic surface, rendered as text."""
    parts = [repr(attempt.trace), repr(attempt), repr(attempt.refusals), repr(attempt.post_ack_failures)]
    if attempt.approval is not None:
        parts.append(repr(attempt.approval))
    for e in _exception_chain(error):
        if isinstance(e, governed.GovernedError):
            parts += [str(e), repr(e), repr(e.args)]
    if outcome is not None:
        parts.append(repr(outcome))
    return "\n".join(parts)


def _clean(text_, record, **evidence):
    leaks = [c for c in CANARIES if c in text_]
    record(leaks=leaks, **evidence)
    assert leaks == []


def _run(engine, work, **kw):
    seen = {}

    def wrapped(s):
        seen["attempt"] = governed.current_attempt()
        return work(s, seen)
    try:
        out = governed.run_governed(engine, wrapped, **kw)
        return seen, out, None
    except BaseException as e:                              # noqa: BLE001
        return seen, None, e


@pytest.mark.parametrize("stop", ["deadline", "cancellation"])
def test_s2c_expired_or_cancelled_g1_command_refusal_is_content_free(make_engine, cluster, log, stop, record):
    """The reviewer's case: a connection command stopped at G1 admission (expiry), and the same on cancellation."""
    engine = _engine(make_engine, cluster)
    now, flag = [1000.0], {"cancelled": False}
    command = f"SET application_name = '{SQL}-{CONTENT}'".encode()

    def work(s, seen):
        a = seen["attempt"]
        if stop == "deadline":
            now[0] += 6
        else:
            flag["cancelled"] = True
        with pytest.raises((governed.DeadlineExceeded, governed.Cancelled)) as err:
            a.current.wait(a.current._exec_command(command))
        seen["inner"] = err.value
        raise err.value
    off = log.offset()
    seen, _, error = _run(engine, work, clock=lambda: now[0], cancelled=lambda: flag["cancelled"])
    a = seen["attempt"]
    sent = [t for t in harness.statements(log, off, engine.app) if SQL in t]
    diag = _diagnostics(a, seen["inner"]) + _diagnostics(a, error)
    _clean(diag, record, stop=stop, wire_sends_of_the_command=sent, refusal_notes=[t[2:] for t in a.trace
                                                                                    if t[2] == "refuse"])
    assert sent == []                                           # refused before the wire
    reason = "deadline" if stop == "deadline" else "cancelled"
    assert any(t[2] == "refuse" and t[3] == "command SET" and t[4] == reason for t in a.trace)   # still diagnosable


@pytest.mark.parametrize("stop", ["deadline", "cancellation"])
def test_s2c_expired_or_cancelled_statement_admission_is_content_free(make_engine, cluster, stop, record):
    engine = _engine(make_engine, cluster)
    now, flag = [1000.0], {"cancelled": False}

    def work(s, seen):
        if stop == "deadline":
            now[0] += 6
        else:
            flag["cancelled"] = True
        s.execute(text(f"SELECT :p AS {SQL}, '{CONTENT}' AS c"), {"p": PARAM})
    seen, _, error = _run(engine, work, clock=lambda: now[0], cancelled=lambda: flag["cancelled"])
    a = seen["attempt"]
    _clean(_diagnostics(a, error), record, stop=stop, error=type(error).__name__)
    assert isinstance(error, governed.DeadlineExceeded if stop == "deadline" else governed.Cancelled)
    assert any(t[2] == "refuse" and t[3] == "admission" for t in a.trace)


@pytest.mark.parametrize("case", ["not-allow-listed", "free-text-first-word", "client-cursor", "pipeline",
                                  "connection-command", "unapproved-send"])
def test_s2c_execution_refusals_are_content_free(make_engine, cluster, case, record):
    engine = _engine(make_engine, cluster)

    def work(s, seen):
        a = seen["attempt"]
        raw = a.current
        if case == "not-allow-listed":
            s.execute(text(f"NOTIFY {SQL}, '{CONTENT}'"))
        elif case == "free-text-first-word":
            s.execute(text(f"{SQL} {CONTENT} :p"), {"p": PARAM})
        elif case == "client-cursor":
            import psycopg
            psycopg.ClientCursor(raw).execute(f"SELECT '{CONTENT}' AS {SQL}")
        elif case == "pipeline":
            with raw.pipeline():
                raw.cursor().execute(f"SELECT '{CONTENT}' AS {SQL}")
        elif case == "connection-command":
            raw.wait(raw._exec_command(f"LISTEN {SQL}_{CONTENT}".encode()))
        else:
            raw.cursor().execute(f"SELECT %s AS {SQL}", (PARAM,))
    seen, _, error = _run(engine, work)
    a = seen["attempt"]
    _clean(_diagnostics(a, error), record, case=case, error=type(error).__name__, refusals=list(a.refusals))
    assert isinstance(error, governed.Refused) and a.refusals


def test_s2c_batch_failure_and_unknown_commit_paths_are_content_free(make_engine, cluster, proxy, record):
    """A caught client-side conversion failure in a batch (COMMIT refused, the original failure re-raised), and a
    lost COMMIT acknowledgement (UnknownCommit), both with canaries in the SQL text and parameters."""
    engine = _engine(make_engine, cluster)

    class Canary:
        def __repr__(self):
            return CONTENT

    def batch(s, seen):
        try:
            s.execute(text(f"INSERT INTO items (note) VALUES (:n) /* {SQL} */"), [{"n": PARAM}, {"n": Canary()}])
        except Exception:                                    # noqa: BLE001
            pass                                             # the application catches the batch failure
    seen, _, error = _run(engine, batch)
    batch_diag = _diagnostics(seen["attempt"], error)

    p = proxy()
    lost = make_engine(params=tcp_params(p.port, "privacy-lost", host=HOST, password=SECRET))
    p.rules.append(harness.sql_rule(r"^COMMIT", "forward_swallow"))

    def commit(s, seen):
        s.execute(text(f"INSERT INTO items (note) VALUES (:n) /* {SQL} */"), {"n": PARAM})
    seen2, _, error2 = _run(lost, commit)
    lost_diag = _diagnostics(seen2["attempt"], error2)
    _clean(batch_diag + lost_diag, record, batch_error=type(error).__name__, lost_error=type(error2).__name__)
    assert seen["attempt"].commit_ineligible is not None and isinstance(error2, governed.UnknownCommit)


def test_s2c_connection_failure_path_is_content_free(make_engine, cluster, record):
    """A connect that fails at libpq (closed port): the governed diagnostics carry no host, address or secret."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()
    engine = make_engine(params=tcp_params(closed_port, "privacy-closed", host=HOST, password=SECRET), warm=False)
    attempt = governed.Attempt(engine, kind="startup", deadline_s=3, cap=3)
    with pytest.raises(BaseException) as err:
        with attempt:
            attempt.checkout()
    _clean(_diagnostics(attempt, err.value), record, error=type(err.value).__name__,
           trace_kinds=[t[2] for t in attempt.trace])


def test_s2c_reprs_of_attempt_approval_and_outcome_are_content_free(make_engine, cluster, record):
    engine = _engine(make_engine, cluster)
    captured = {}

    def work(s, seen):
        a = seen["attempt"]
        a.approval = governed.Approval(lambda: None, f"SELECT '{CONTENT}' AS {SQL}", {"p": PARAM}, None)
        captured["approval"] = repr(a.approval)
        a.approval = None
        return s.execute(text(f"SELECT :p AS {SQL}"), {"p": PARAM}).scalar_one()
    seen, out, error = _run(engine, work)
    assert error is None and out.result == PARAM
    diag = _diagnostics(seen["attempt"], outcome=out) + captured["approval"]
    _clean(diag, record, approval=captured["approval"], outcome=repr(out), attempt=repr(seen["attempt"]))
    assert "SELECT" in captured["approval"] and "committed" in repr(out)

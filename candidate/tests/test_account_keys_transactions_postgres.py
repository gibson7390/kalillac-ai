"""Stage S4 (F2): the owned-transaction layer every S4 write uses (kalillac_keys.owned on the accepted governed engine).

On real disposable PostgreSQL 16, with the server's statement log as protocol evidence, the four outcome classes:

* committed: the server acknowledged COMMIT, and only then is the result returned;
* confirmed rollback: COMMIT was never admitted (a lock wait ended by the limit set from the remaining time, a
  deadline, a cancellation): KeyUnavailable with retryable set, and the server saw ROLLBACK;
* definitive refusal: a fixed KL SQLSTATE raised before COMMIT: KeyUnavailable, not retryable;
* unknown: COMMIT admitted and its acknowledgement lost (the accepted proxy forwards it and swallows the reply):
  KeyOutcomeUnknown, while the server did commit.

And no new command after cancellation or the deadline: once the caller cancels, the next statement and COMMIT are
never sent (the log shows nothing after the cancelled point but ROLLBACK).
"""
from __future__ import annotations

import os
import threading
import time
import uuid

import pytest
from sqlalchemy import text

from account_keys_support import admin_owned, admin_url
from governed_pg_support import Proxy, ServerLog
from kalillac_keys import KeyOutcomeUnknown, KeyUnavailable
from kalillac_keys.owned import deadline_after, run
from test_account_keys_postgres import closure
from test_v1_login_postgres import world  # noqa: F401

APP = "kalillac-s4-test-owned"


@pytest.fixture
def log():
    return ServerLog(os.environ["KALILLAC_GOVERNED_SERVER_LOG"])


def ending(lines, marker):
    """The statements after the one containing `marker` on its backend (the transaction's end and anything later)."""
    found = ServerLog.statements(lines, app=APP)
    for index, (pid, statement) in enumerate(found):
        if marker in statement:
            return [s for p, s in found[index + 1:] if p == pid]
    return None


def test_committed_rollback_refusal_and_unknown_are_told_apart(world, log):  # noqa: F811
    w = world
    engine = admin_owned(w, APP)
    marker = uuid.uuid4().hex
    try:
        # Committed: the result only after the acknowledged COMMIT.
        offset = log.offset()
        assert run(engine, lambda s: s.execute(text(f"SELECT '{marker}-ok'")).scalar_one(),
                   deadline=deadline_after(5.0)) == f"{marker}-ok"
        assert ending(log.since(offset), f"{marker}-ok")[:1] == ["COMMIT"], "S4-OWNED-COMMITTED"
        # Confirmed rollback: the gate held past the limit set from the remaining time (55P03 before COMMIT).
        holder = closure(w)
        try:
            offset = log.offset()
            with pytest.raises(KeyUnavailable) as failed:
                run(engine, lambda s: s.execute(text(f"SELECT 1 FROM kalillac.service_gate WHERE '{marker}-lock' <> ''"
                                                     " FOR UPDATE")).all(), deadline=deadline_after(1.0))
        finally:
            holder.rollback()
            holder.close()
        assert failed.value.retryable and failed.value.code in ("rolled_back", "deadline_exceeded")
        assert "COMMIT" not in ending(log.since(offset), f"{marker}-lock"), "S4-OWNED-ROLLBACK"
        # Definitive refusal: a guard's fixed SQLSTATE before COMMIT; nothing to retry.
        offset = log.offset()
        with pytest.raises(KeyUnavailable) as failed:
            run(engine, lambda s: s.execute(text(f"DELETE FROM kalillac.service_gate WHERE '{marker}-refuse' <> ''")),
                deadline=deadline_after(5.0))
        assert failed.value.code == "refused_kl050" and not failed.value.retryable, "S4-OWNED-REFUSAL"
        assert "COMMIT" not in ending(log.since(offset), f"{marker}-refuse")
    finally:
        engine.close()
    # Unknown: the COMMIT reaches the server; its acknowledgement does not reach the caller.
    proxy = Proxy(admin_url(w).port)
    engine = admin_owned(w, APP, port=proxy.port)
    try:
        def rule(st, mtype, payload):
            data = payload.decode(errors="replace")
            if mtype in ("P", "Q") and f"{marker}-unknown" in data:
                rule.armed = st["id"]
            elif mtype == "Q" and data.rstrip("\0").strip() == "COMMIT" and getattr(rule, "armed", None) == st["id"]:
                rule.armed = None
                return "forward_swallow"
            return None
        proxy.rules.append(rule)
        offset = log.offset()
        try:
            run(engine, lambda s: s.execute(text("UPDATE kalillac.service_gate SET changed_at = changed_at"
                                                 f" WHERE '{marker}-unknown' <> ''")), deadline=deadline_after(5.0))
            told = "committed"
        except Exception as raised:                                  # classified below, never swallowed
            told = type(raised).__name__ + ":" + str(getattr(raised, "code", ""))
        assert told.startswith(KeyOutcomeUnknown.__name__ + ":"), "S4-OWNED-UNKNOWN-CLASS " + told
        assert ending(log.since(offset), f"{marker}-unknown")[:1] == ["COMMIT"], "S4-OWNED-UNKNOWN"
    finally:
        engine.close()
        proxy.close()


def test_nothing_is_sent_after_a_cancellation_or_the_deadline(world, log):  # noqa: F811
    w = world
    engine = admin_owned(w, APP)
    marker = uuid.uuid4().hex
    cancel = threading.Event()
    try:
        offset = log.offset()

        def work(session):
            session.execute(text(f"SELECT '{marker}-first'"))
            cancel.set()                                       # the caller cancels between two statements
            session.execute(text(f"SELECT '{marker}-second'"))
        with pytest.raises(KeyUnavailable) as failed:
            run(engine, work, deadline=deadline_after(5.0), cancelled=cancel.is_set)
        assert failed.value.code == "cancelled"
        after = ending(log.since(offset), f"{marker}-first")
        assert after == ["ROLLBACK"], ("S4-NO-SEND-AFTER-CANCEL", after)
        # The deadline passes between two statements: the second and COMMIT are never sent.
        offset = log.offset()

        def slow(session):
            session.execute(text(f"SELECT '{marker}-third'"))
            time.sleep(1.2)
            session.execute(text(f"SELECT '{marker}-fourth'"))
        with pytest.raises(KeyUnavailable) as failed:
            run(engine, slow, deadline=deadline_after(1.0))
        assert failed.value.code == "deadline_exceeded"
        assert ending(log.since(offset), f"{marker}-third") == ["ROLLBACK"], "S4-NO-SEND-AFTER-DEADLINE"
        # Cold: with the deadline already past, no connection is attempted at all.
        cold = admin_owned(w, APP + "-cold")
        try:
            offset = log.offset()
            with pytest.raises(KeyUnavailable) as failed:
                run(cold, lambda s: s.execute(text("SELECT 1")), deadline=time.monotonic() - 0.001)
            assert failed.value.code == "deadline_exceeded"
            assert not [line for line in log.since(offset) if APP + "-cold" in line], "S4-NO-COLD-CONNECT"
        finally:
            cold.close()
    finally:
        engine.close()

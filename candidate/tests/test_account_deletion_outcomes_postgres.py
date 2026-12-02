"""Stage S4 (AL-3, AL-4, AL-8; F1): the deletion request's five answers and its status authority, on real PostgreSQL 16.

The request is the accepted V1 authority (migration 0023): proven by the current password and the exact original
session, it commits the pending deletion and ends every session in one transaction, with no operation lock. From 0031
it takes the service gate first and records, in that same transaction, its durable outcome (its identity, the account,
when) and every session binding it ended. Its identity is stable: derived from the session that asks, so a repeat with
the same binding is the same request.

The five answers, never merged (accepted contract, NR-R5): a new request refused (nothing durable); pending (this
request, now, or found durable after an earlier attempt); already pending (an earlier request); already erased; and
unknown. Each durable answer carries its follow-up state: interrupted (durable; to be driven again) or complete. The
follow-up and erasure themselves are a later stage (S9b): here their durable states are written synthetically by the
disposable superuser, standing in for that stage, to show every answer through HTTP.

The status (GET) is read-only, through `v1_deletion_status` as the V1 service role: the gate, the account row shared,
then what is durable. Only two kinds of binding may ask: a binding a deletion ended (it outlives its session and the
account) and a live, unexpired session. Unrelated revoked, expired and unknown bindings get 401.

Lost COMMIT acknowledgements are real protocol faults: the governed V1 authority (S4's enabled mode) talks to the
cluster through the accepted wire-protocol proxy, which drops the COMMIT ('before') or forwards it and swallows the
reply ('after'); the server log shows which. Every account is synthetic.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time

import pytest
from sqlalchemy import text

from account_keys_support import owned_params
from governed_pg_support import Proxy, ServerLog
from test_account_keys_postgres import KEYS, closure, migrate, waiting
from test_account_profiles_postgres import tables
from test_v1_authority_postgres import DEPLOYMENT, credential
from test_v1_login_postgres import (COOKIE, PASSWORD, customer, http, login, me, operator_request, rows,  # noqa: F401
                                    signed_in, world)
from test_v1_revocation_postgres import admin_sql


def request(w, token, password=PASSWORD):
    with http(w) as client:
        return client.post("/api/account/deletion-request", headers={"Cookie": f"{COOKIE}={token}"},
                           json={"current_password": password})


def status(w, token=None):
    with http(w) as client:
        headers = {} if token is None else {"Cookie": f"{COOKIE}={token}"}
        response = client.get("/api/account/deletion-request", headers=headers)
        return response.status_code, response.json()


def answer(response):
    return response.status_code, response.json()


def pending(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT deletion_requested_at IS NOT NULL FROM kalillac.users WHERE id=:u"), {"u": user})


def events(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT count(*) FROM kalillac.account_security_events WHERE user_id=:u"
                             " AND event_type='account_deletion_request'"), {"u": user})


def outcome_rows(w, user):
    with w.admin_engine.connect() as c:
        return [tuple(r) for r in c.execute(text(
            "SELECT origin, follow_up, completed_at IS NOT NULL, requested_by_session IS NOT NULL"
            " FROM kalillac.account_deletion_outcomes WHERE account_id=:u"), {"u": user})]


def follow_up(w, user, state):
    """Stands in for the follow-up stage (S9b): records its durable state for the account's deletion."""
    admin_sql(w, "UPDATE kalillac.account_deletion_outcomes SET follow_up=:s, follow_up_at=clock_timestamp()"
                 " WHERE account_id=:u", s=state, u=user)


def erase(w, user, physically=False):
    """Stands in for erasure (S9b): records it complete; physically, removes the account's sessions and row too."""
    admin_sql(w, "UPDATE kalillac.account_deletion_outcomes SET follow_up='complete', follow_up_at=clock_timestamp()"
                 " WHERE account_id=:u AND follow_up <> 'complete'", u=user)
    admin_sql(w, "UPDATE kalillac.account_deletion_outcomes SET completed_at=clock_timestamp() WHERE account_id=:u"
                 " AND completed_at IS NULL", u=user)
    if physically:
        # The account's sessions and row are removed (the synthetic stand-in replays no erasure order: foreign-key and
        # guard triggers are suspended for this one disposable transaction only).
        admin_sql(w, "SET LOCAL session_replication_role = replica",
                  "DELETE FROM kalillac.account_sessions WHERE user_id=:u",
                  "DELETE FROM kalillac.users WHERE id=:u", u=user)


INTERRUPTED = {"ok": True, "deletion": "pending", "follow_up": "interrupted"}


def test_the_five_answers_through_http(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    other_session = signed_in(w, email)                      # a second live session of the same account
    assert status(w, token) == (200, {"deletion": "none", "follow_up": "not_applicable"})
    # (1) Refused, nothing durable: a wrong current password. The answer says so.
    assert answer(request(w, token, "not the password")) == (403, {"error": "invalid_current_password",
                                                                   "deletion": "refused"}), "S4-ANSWER-REFUSED"
    assert pending(w, user) is False and me(w, token) == 200 and outcome_rows(w, user) == []
    # Durable now: pending, its follow-up not yet driven (interrupted). Every session ended, this one too.
    accepted = request(w, token)
    assert answer(accepted) == (200, INTERRUPTED), "S4-ANSWER-PENDING"
    assert "set-cookie" in accepted.headers
    assert pending(w, user) is True and me(w, token) == 401 and all(row[2] is not None for row in rows(w, user))
    assert outcome_rows(w, user) == [("customer", "required", False, True)]
    # The durable request's identity is the one derived from the session that made it, so a repeat of that request
    # is recognisably the same request.
    from kalillac_accounts.router import deletion_request_id
    with w.admin_engine.connect() as c:
        recorded = c.execute(text("SELECT request_id, requested_by_session FROM kalillac.account_deletion_outcomes"
                                  " WHERE account_id=:u"), {"u": user}).all()
    assert len(recorded) == 1 and recorded[0][0] == deletion_request_id(recorded[0][1]), \
        "S4-STABLE-IDENTITY-RECORDED"
    # The same binding asks again: the same request (stable identity), found durable, never applied twice.
    assert answer(request(w, token)) == (200, INTERRUPTED), "S4-STABLE-IDENTITY"
    assert events(w, user) == 1
    assert status(w, token) == (200, {"deletion": "pending", "follow_up": "interrupted",
                                      "requested_by_this_session": True})
    # (2) Another binding the same deletion ended: an earlier request, already pending.
    assert answer(request(w, other_session)) == (200, {"ok": True, "deletion": "already_pending",
                                                       "follow_up": "interrupted"}), "S4-ANSWER-ALREADY-PENDING"
    assert status(w, other_session) == (200, {"deletion": "pending", "follow_up": "interrupted",
                                              "requested_by_this_session": False})
    # (5) and (2) with a complete follow-up: the durable state the follow-up stage records.
    follow_up(w, user, "complete")
    assert answer(request(w, other_session)) == (200, {"ok": True, "deletion": "already_pending",
                                                       "follow_up": "complete"})
    assert status(w, token)[1]["follow_up"] == "complete"
    # (3) Erased: reported as such, also after the account's sessions and row are physically gone.
    erase(w, user)
    assert answer(request(w, token)) == (200, {"ok": True, "deletion": "already_erased",
                                               "follow_up": "not_applicable"}), "S4-ANSWER-ERASED"
    assert status(w, token) == (200, {"deletion": "erased", "follow_up": "not_applicable"})
    erase(w, user, physically=True)
    assert status(w, token) == (200, {"deletion": "erased", "follow_up": "not_applicable"}), "S4-ERASED-SURVIVES"
    assert answer(request(w, other_session))[1]["deletion"] == "already_erased"
    assert outcome_rows(w, user)[0][2] is True
    # Only one deletion was ever committed for the account.
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_deletion_outcomes WHERE account_id=:u"),
                        {"u": user}) == 1


def test_who_may_ask_for_the_status(world):
    """Live, deletion-ended, restored, unrelated revoked, expired and missing bindings, and another account's."""
    w = world
    user, email = customer(w)
    signed_out = signed_in(w, email)
    expired = signed_in(w, email)
    token = signed_in(w, email)
    bystander_user, bystander_email = customer(w)
    bystander = signed_in(w, bystander_email)
    # An unrelated revocation (sign-out) before the deletion, and a session that expired before it.
    with http(w) as client:
        assert client.post("/api/account/logout", headers={"Cookie": f"{COOKIE}={signed_out}"}).status_code == 200
    digest = hashlib.sha256(expired.encode()).hexdigest()
    admin_sql(w, "UPDATE kalillac.account_sessions SET expires_at = created_at + interval '1 second'"
                 " WHERE token_hash=:t", t=digest)
    time.sleep(1.1)
    assert status(w, signed_out) == (401, {"error": "not_authenticated"}), "S4-STATUS-UNRELATED-REVOKED"
    assert status(w, expired) == (401, {"error": "not_authenticated"}), "S4-STATUS-EXPIRED"
    assert answer(request(w, token))[0] == 200
    # Deletion-ended: may ask. Unrelated revoked and expired bindings of the same account: still may not.
    assert status(w, token)[1]["deletion"] == "pending"
    assert status(w, signed_out) == (401, {"error": "not_authenticated"})
    assert status(w, expired) == (401, {"error": "not_authenticated"})
    assert answer(request(w, signed_out)) == (401, {"error": "not_authenticated", "deletion": "refused"})
    # Missing bindings: none at all, a malformed cookie, a well-formed cookie bound to nothing.
    assert status(w) == (401, {"error": "not_authenticated"})
    assert status(w, "A" * 43)[0] == 401 and status(w, "not-a-token")[0] == 401
    # Restored: the deletion-ended session row comes back live (as a backup restore would bring it). The answer is
    # still the durable deletion, and the binding authorizes nothing else.
    digest = hashlib.sha256(token.encode()).hexdigest()
    admin_sql(w, "UPDATE kalillac.account_sessions SET revoked_at = NULL WHERE token_hash=:t", t=digest)
    assert status(w, token) == (200, {"deletion": "pending", "follow_up": "interrupted",
                                      "requested_by_this_session": True}), "S4-STATUS-RESTORED"
    assert me(w, token) == 401
    # Another account's live binding reports only its own account, unchanged by this deletion.
    assert status(w, bystander) == (200, {"deletion": "none", "follow_up": "not_applicable"}), "S4-STATUS-OWN-ACCOUNT"
    assert pending(w, bystander_user) is False


def test_the_status_writes_nothing_and_admits_nothing(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert answer(request(w, token))[0] == 200
    before = tables(w)
    versions_sql = ("SELECT 'u', xmin::text, ctid::text FROM kalillac.users WHERE id=:u UNION ALL"
                    " SELECT 's', xmin::text, ctid::text FROM kalillac.account_sessions WHERE user_id=:u UNION ALL"
                    " SELECT 'o', xmin::text, ctid::text FROM kalillac.account_deletion_outcomes WHERE account_id=:u"
                    " ORDER BY 1, 2, 3")
    with w.admin_engine.connect() as c:
        versions = [tuple(r) for r in c.execute(text(versions_sql), {"u": user})]
    for _ in range(3):
        assert status(w, token)[0] == 200
        assert answer(request(w, token))[0] == 200            # answered from the status: nothing applied
    assert tables(w) == before, "S4-STATUS-WRITES-NOTHING"
    with w.admin_engine.connect() as c:
        assert [tuple(r) for r in c.execute(text(versions_sql), {"u": user})] == versions


def test_the_status_waits_for_a_request_in_flight_and_then_reports_it(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    results = {}
    holder = w.admin_engine.connect()
    try:
        # The operator's request, not yet committed: it holds the account row.
        holder.begin()
        holder.exec_driver_sql("SET LOCAL ROLE " + w.names["operator"])
        assert tuple(holder.execute(text("SELECT * FROM kalillac.v1_request_deletion(gen_random_uuid(), :u)"),
                                    {"u": user}).one()) == ("requested", False)
        thread = threading.Thread(target=lambda: results.update(status=status(w, token)))
        thread.start()
        waiting(w, "v1_deletion_status")                          # on the account row, after the gate
        holder.commit()
        thread.join(60)
    finally:
        holder.close()
    # Decided on the committed state, not before it: the operator's deletion ended this binding.
    assert results["status"] == (200, {"deletion": "pending", "follow_up": "interrupted",
                                       "requested_by_this_session": False}), "S4-STATUS-WAITS"


def test_a_gate_held_past_the_lock_timeout_is_a_known_refusal(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    holder = closure(w)
    try:
        response = request(w, token)
    finally:
        holder.rollback()
        holder.close()
    # COMMIT was never sent: refused, nothing durable, and the customer may ask again.
    assert response.status_code == 503 and response.json()["deletion"] == "refused"
    assert pending(w, user) is False and outcome_rows(w, user) == [] and me(w, token) == 200
    assert answer(request(w, token)) == (200, INTERRUPTED)


# --- lost COMMIT acknowledgements: real protocol faults, through the governed V1 authority -----------------------------

def after_statement(lines, fragment):
    """The statements the server received on the backend that ran `fragment`, after it (None if it never ran)."""
    found = ServerLog.statements(lines, app="kalillac-v1-authority")
    for index, (pid, statement) in enumerate(found):
        if fragment in statement:
            return [s for p, s in found[index + 1:] if p == pid]
    return None


def commit_after(statement_fragment, action):
    """A proxy rule: the COMMIT of the transaction that ran `statement_fragment` on that connection gets `action`."""
    seen = {}

    def rule(st, mtype, payload):
        data = payload.decode(errors="replace")
        if mtype in ("P", "Q") and statement_fragment in data:
            seen[st["id"]] = True
            return None
        if mtype == "Q" and data.rstrip("\0").strip().upper() == "COMMIT" and seen.pop(st["id"], False):
            rule.fired = True
            return action
        return None
    rule.fired = False
    return rule


@pytest.fixture
def governed(world):  # noqa: F811
    """The world with its V1 authority built in S4's enabled mode (the accepted governed engine), through a proxy."""
    from kalillac_accounts.v1_authority import build_v1_authority
    w = world
    proxy = Proxy(w.runtime_engine.url.port)
    authority = build_v1_authority(
        w.runtime_engine.url, role=w.names["service"], executor=w.names["executor"], credential=credential(w),
        database_instance_id=w.instance, deployment_id=DEPLOYMENT, production=False,
        governed_params=owned_params(w.runtime_engine.url, "kalillac-s4-test-v1", port=str(proxy.port)))
    assert authority.governed
    w.built.append(authority)
    w.authority, w.proxy = authority, proxy
    try:
        yield w
    finally:
        proxy.close()


@pytest.mark.parametrize("mode", ["before", "after"])
def test_a_lost_commit_acknowledgement_is_answered_unknown_and_resolved_by_the_same_request(governed, mode):
    w = governed
    log = ServerLog(os.environ["KALILLAC_GOVERNED_SERVER_LOG"])
    user, email = customer(w)
    token = signed_in(w, email)
    rule = commit_after("v1_request_own_deletion", "drop_close" if mode == "before" else "forward_swallow")
    w.proxy.rules.append(rule)
    offset = log.offset()
    response = request(w, token)
    w.proxy.rules.remove(rule)
    assert rule.fired
    # Unknown: not refused, not done; the cookie is kept for the status or a repeat.
    assert answer(response) == (503, {"error": "deletion_outcome_unknown", "deletion": "unknown"}), "S4-ANSWER-UNKNOWN"
    assert "set-cookie" not in response.headers
    # Protocol evidence: whether the server received the COMMIT of that transaction (on its backend, after it).
    after = after_statement(log.since(offset), "v1_request_own_deletion")
    assert after is not None and ("COMMIT" in after) is (mode == "after"), "S4-PROTOCOL-COMMIT"
    committed = mode == "after"
    time.sleep(0.2)
    assert pending(w, user) is committed
    # The status tells the truth, and a repeat of the same request (the same binding) resolves it.
    expected_status = ({"deletion": "pending", "follow_up": "interrupted", "requested_by_this_session": True}
                       if committed else {"deletion": "none", "follow_up": "not_applicable"})
    assert status(w, token) == (200, expected_status)
    assert answer(request(w, token)) == (200, INTERRUPTED), "S4-UNKNOWN-RESOLVED"
    assert events(w, user) == 1 and pending(w, user) is True


def test_the_governed_authority_sends_nothing_after_its_deadline(governed, monkeypatch):
    """Enabled mode: one absolute deadline before acquisition, checked at every admission. The deletion statement's
    reply arrives after the deadline (the proxy delays it): the server has executed it, but COMMIT is never sent;
    the transaction ends by ROLLBACK and nothing is durable."""
    import kalillac_accounts.v1_authority as module
    from governed_pg_support import sql_rule
    w = governed
    log = ServerLog(os.environ["KALILLAC_GOVERNED_SERVER_LOG"])
    user, email = customer(w)
    token = signed_in(w, email)
    monkeypatch.setattr(module, "GOVERNED_DEADLINE_SECONDS", 1.0)
    rule = sql_rule("v1_request_own_deletion", ("delay_reply", 1.5))
    w.proxy.rules.append(rule)
    offset = log.offset()
    response = request(w, token)
    w.proxy.rules.remove(rule)
    assert rule.fired["done"]
    assert response.status_code == 503 and response.json()["deletion"] == "refused"
    after = after_statement(log.since(offset, settle=0.5), "v1_request_own_deletion")
    assert after is not None and "COMMIT" not in after and "ROLLBACK" in after, "S4-NO-COMMIT-AFTER-DEADLINE"
    assert pending(w, user) is False and me(w, token) == 200


# --- the durable evidence itself ---------------------------------------------------------------------------------------

def _state_of(c, statement, **parameters):
    try:
        with c.begin_nested():
            c.execute(text(statement), parameters)
        return None
    except Exception as error:                                    # noqa: BLE001
        return getattr(getattr(error, "orig", None), "sqlstate", None)


def test_the_evidence_is_written_only_with_the_deletion_and_never_rewritten(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    second = signed_in(w, email)
    assert answer(request(w, token))[0] == 200
    with w.admin_engine.connect() as c:
        bindings = {r[0] for r in c.execute(text("SELECT b.token_hash FROM kalillac.account_deletion_bindings b JOIN"
                                                 " kalillac.account_deletion_outcomes o USING (request_id)"
                                                 " WHERE o.account_id=:u"), {"u": user})}
    assert bindings == {hashlib.sha256(t.encode()).hexdigest() for t in (token, second)}
    with w.admin_engine.connect() as c:
        for statement in ("UPDATE kalillac.account_deletion_outcomes SET account_id=gen_random_uuid() WHERE account_id=:u",
                          "UPDATE kalillac.account_deletion_outcomes SET requested_at=now() WHERE account_id=:u",
                          "DELETE FROM kalillac.account_deletion_outcomes WHERE account_id=:u",
                          "UPDATE kalillac.account_deletion_bindings SET session_id=gen_random_uuid()",
                          "DELETE FROM kalillac.account_deletion_bindings",
                          "TRUNCATE kalillac.account_deletion_bindings, kalillac.account_deletion_outcomes"):
            assert _state_of(c, statement, u=user) == "KL050", statement
    # The follow-up only moves forward; erasure only after a complete follow-up.
    follow_up(w, user, "interrupted")
    with w.admin_engine.connect() as c:
        assert _state_of(c, "UPDATE kalillac.account_deletion_outcomes SET follow_up='required', follow_up_at=NULL"
                            " WHERE account_id=:u", u=user) == "KL050"
        assert _state_of(c, "UPDATE kalillac.account_deletion_outcomes SET completed_at=now() WHERE account_id=:u",
                         u=user) == "23514"


def test_a_deletion_made_before_the_evidence_existed_is_recorded_at_the_upgrade(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    migrate(w, KEYS, "downgrade")
    assert operator_request(w, user) == ("requested", False)     # 0023's body: no evidence written at 0030
    migrate(w, "0031_v1_service_gate")
    assert outcome_rows(w, user) == [("recorded", "required", False, False)]
    assert status(w, token) == (200, {"deletion": "pending", "follow_up": "interrupted",
                                      "requested_by_this_session": False}), "S4-BACKFILL"


def test_the_downgrade_never_discards_follow_up_or_erasure_state(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert answer(request(w, token))[0] == 200
    follow_up(w, user, "complete")
    with pytest.raises(RuntimeError, match="V1_DELETION_OUTCOMES_DOWNGRADE_REFUSED"):
        migrate(w, KEYS, "downgrade")
    assert outcome_rows(w, user)[0][1] == "complete"

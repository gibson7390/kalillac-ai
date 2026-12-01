"""Stage S4 (AL-3, AL-4, AL-8): the deletion request's answers through HTTP, on real disposable PostgreSQL 16.

The request itself is the accepted V1 authority (migration 0023), unchanged but for taking the service gate first:
proven by the current password and the exact original session, it commits the pending deletion and ends every
session in one transaction, with no operation lock. This file checks the answers a customer can get, each distinct:

* a new request that cannot be accepted (nothing durable);
* a request accepted now (durable);
* an earlier request reported as pending, read-only, with the ended session's binding;
* an outcome that is not known (a failure at COMMIT), never reported as refused or as done.

"Completed" and "follow-up interrupted" need erasure and its follow-up, which are a later stage (S9b); nothing here
claims them. Every account is synthetic.
"""
from __future__ import annotations

import hashlib
import threading

import pytest
from sqlalchemy import text

from test_account_keys_postgres import closure, waiting
from test_account_profiles_postgres import tables
from test_v1_login_postgres import (COOKIE, PASSWORD, customer, http, login, me, operator_request, rows,  # noqa: F401
                                    signed_in, world)


def request(w, token, password=PASSWORD):
    with http(w) as client:
        return client.post("/api/account/deletion-request", headers={"Cookie": f"{COOKIE}={token}"},
                           json={"current_password": password})


def status(w, token=None):
    with http(w) as client:
        headers = {} if token is None else {"Cookie": f"{COOKIE}={token}"}
        response = client.get("/api/account/deletion-request", headers=headers)
        return response.status_code, response.json()


def pending(w, user):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT deletion_requested_at IS NOT NULL FROM kalillac.users WHERE id=:u"), {"u": user})


class LostCommit:
    """The authority's own session factory, with COMMIT failing before it is sent or after the server applied it."""

    def __init__(self, authority, mode):
        self.authority, self.mode = authority, mode
        self.real = authority._V1Authority__factory

    def __enter__(self):
        real, mode = self.real, self.mode

        def factory():
            session = real()
            commit, execute = session.commit, session.execute

            def lost():
                if mode == "after":
                    commit()
                raise ConnectionError("synthetic: the acknowledgement of COMMIT was lost")

            def watched(statement, *arguments, **keywords):
                # Only the deletion request's own transaction loses its COMMIT (not the credential read before it).
                if "v1_request_own_deletion" in str(statement):
                    session.commit = lost
                return execute(statement, *arguments, **keywords)
            session.execute = watched
            return session
        self.authority._V1Authority__factory = factory
        return self

    def __exit__(self, *exc):
        self.authority._V1Authority__factory = self.real


def test_a_new_request_is_durable_and_an_earlier_one_is_reported_pending_read_only(world):
    w = world
    user, email = customer(w)
    other, other_email = customer(w)
    token, bystander = signed_in(w, email), signed_in(w, other_email)
    assert status(w, token) == (200, {"deletion": "none"})
    # Refused, nothing durable: a wrong current password.
    refused = request(w, token, "not the password")
    assert (refused.status_code, refused.json()) == (403, {"error": "invalid_current_password"})
    assert pending(w, user) is False and me(w, token) == 200
    # Accepted now: durable, and every session of the account ended (this one too).
    accepted = request(w, token)
    assert (accepted.status_code, accepted.json()) == (200, {"ok": True})
    assert pending(w, user) is True and me(w, token) == 401
    assert all(row[2] is not None for row in rows(w, user))
    # The earlier request, reported with the ended session's binding. Reporting writes nothing.
    before = tables(w)
    assert status(w, token) == (200, {"deletion": "pending"})
    assert status(w, token) == (200, {"deletion": "pending"})
    assert tables(w) == before
    # A new request for the same account is refused (its session is ended), never mistaken for the pending one,
    # and never applied twice.
    again = request(w, token)
    assert (again.status_code, again.json()) == (401, {"error": "not_authenticated"})
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_security_events WHERE user_id=:u"
                             " AND event_type='account_deletion_request'"), {"u": user}) == 1
    # No session is ever issued for the account again.
    with http(w) as client:
        assert login(client, email).status_code == 401
    # Another account sees only its own state; no cookie, or a cookie bound to nothing, is told nothing.
    assert status(w, bystander) == (200, {"deletion": "none"}) and pending(w, other) is False
    assert status(w) == (401, {"error": "not_authenticated"})
    assert status(w, "A" * 43) == (401, {"error": "not_authenticated"})
    # The operator's request for the other account is reported the same way.
    assert operator_request(w, other) == ("requested", False)
    assert status(w, bystander) == (200, {"deletion": "pending"})


@pytest.mark.parametrize("mode", ["before", "after"])
def test_a_failure_at_commit_is_answered_unknown_and_the_status_tells_the_truth(world, mode):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    with LostCommit(w.authority, mode):
        response = request(w, token)
    # Unknown: not "refused", not "done", and the cookie is kept so the status can be asked with it.
    assert (response.status_code, response.json()) == (503, {"error": "deletion_outcome_unknown"})
    assert "set-cookie" not in response.headers
    # Nothing was assumed. The read-only status reports what the database holds.
    committed = mode == "after"
    assert pending(w, user) is committed
    assert status(w, token) == (200, {"deletion": "pending" if committed else "none"})
    if committed:
        assert me(w, token) == 401 and all(row[2] is not None for row in rows(w, user))
    else:
        # It never happened: the session still works and the customer can ask again, once.
        assert me(w, token) == 200
        assert request(w, token).status_code == 200 and pending(w, user) is True
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_security_events WHERE user_id=:u"
                             " AND event_type='account_deletion_request'"), {"u": user}) == 1


def test_a_failure_before_commit_is_a_known_refusal_not_an_unknown(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    holder = closure(w)                                           # the gate is held past the authority's lock timeout
    try:
        response = request(w, token)
    finally:
        holder.rollback()
        holder.close()
    # The transaction never reached COMMIT: a known rollback, answered as "cannot answer", nothing durable.
    assert response.status_code == 503 and response.json()["error"] in ("account_unavailable", "security_unavailable")
    assert pending(w, user) is False and me(w, token) == 200


def test_the_status_waits_for_a_request_in_flight_and_then_reports_it(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert [row for row in rows(w, user) if row[1] == digest]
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
        waiting(w, "deletion_requested_at IS NOT NULL")           # the status read, on the account row
        holder.commit()
        thread.join(60)
    finally:
        holder.close()
    assert results["status"] == (200, {"deletion": "pending"})   # decided on the committed state, not before it

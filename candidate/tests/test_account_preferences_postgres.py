"""Phase 4C.3 account preferences on disposable PostgreSQL 16: migration 0029 on representative synthetic accounts (the
names and every other row unchanged), its constraints, unchanged grants and V1 catalog, and the preference route in V1
account-security mode through real HTTP (V1-01's authorization as the runtime role), with the expected-account contract,
ended and restricted sessions, two accounts and concurrency.

The fixture is test_v1_login_postgres's world (the head, V1 prepared). Every account and value is synthetic."""
from __future__ import annotations

import threading
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from kalillac_accounts import v1_schema
from kalillac_accounts.expected_account import ExpectedAccountMiddleware
from kalillac_accounts.router import build_account_router
from test_account_profiles_postgres import OTHER_ROLES, RIGHTS, migrate, profiles, seed, tables, users, version
from test_v1_login_postgres import COOKIE, SETTINGS, customer, operator_request, signed_in, world  # noqa: F401
from test_v1_revocation_postgres import admin_sql
from test_v1_session_end_postgres import head_world

# The head is 0031 since Phase 4C.3B stage S4; 0029 is still the migration this file is about.
BEFORE, HEAD = "0028_account_profiles", "0031_v1_service_gate"


def preferences(w):
    with w.admin_engine.connect() as c:
        present = c.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid="
                                "to_regclass('kalillac.account_profiles') AND attname='response_length')"))
        if not present:
            return None
        return {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT user_id, reasoning_mode, response_length FROM kalillac.account_profiles"))}


async def _modes(request, allowed=frozenset({"quick", "balanced"})):
    return allowed, None


def http(w, modes=_modes):
    """The real account router in V1 mode, with the expected-account middleware and a stand-in for the chat's mode rule
    (the application's own rule is checked end to end on the integration stage)."""
    api = FastAPI()
    api.include_router(build_account_router(lambda: w.runtime_factory, SETTINGS, v1_security=w.security,
                                            v1_authority=w.authority, reasoning_modes_for=modes))
    api.add_middleware(ExpectedAccountMiddleware)
    return TestClient(api, base_url="https://testserver")


def put(w, token, body, account=None):
    headers = {"Cookie": f"{COOKIE}={token}"}
    if account is not None:
        headers["X-Kalillac-Account"] = account
    with http(w) as client:
        return client.put("/api/account/preferences", headers=headers, json=body)


def me(w, token):
    with http(w) as client:
        return client.get("/api/account/me", headers={"Cookie": f"{COOKIE}={token}"})


# --- the migration ------------------------------------------------------------------------------------------------------

def test_the_migration_gives_every_account_todays_behaviour_and_changes_nothing_else(world):
    w = world
    migrate(w, BEFORE, "downgrade")
    assert version(w) == BEFORE and preferences(w) is None
    seed(w)
    names, before = profiles(w), tables(w, across_versions=True)
    migrate(w, HEAD)
    assert version(w) == HEAD
    assert tables(w, across_versions=True) == before             # Every other table, row and column: unchanged.
    assert profiles(w) == names                                  # Every display name: unchanged.
    # Every profile row (accounts seeded at 0028 that never signed in have none yet) gets today's behaviour.
    assert names and preferences(w) == {account: (None, "standard") for account in names}


def test_the_rollback_discards_the_preferences_and_keeps_the_names(world):
    w = world
    token = signed_in(w, customer(w)[1])
    assert put(w, token, {"response_length": "concise", "reasoning_mode": "quick"}).status_code == 200
    names = profiles(w)
    migrate(w, BEFORE, "downgrade")
    assert preferences(w) is None and profiles(w) == names
    assert set(me(w, token).json()) == {"user"}                  # A database below 0029: the account, no preferences.
    migrate(w, HEAD)
    assert set(preferences(w).values()) == {(None, "standard")} and profiles(w) == names


def test_the_database_refuses_any_other_value(world):
    w = world
    user, _ = customer(w)
    admin_sql(w, "INSERT INTO kalillac.account_profiles(user_id, display_name) VALUES (:u, 'SyntheticName')", u=user)
    for column, value in (("response_length", "brief"), ("response_length", "Standard"), ("reasoning_mode", "xhigh"),
                          ("reasoning_mode", "")):
        with pytest.raises(IntegrityError):
            admin_sql(w, f"UPDATE kalillac.account_profiles SET {column}=:v WHERE user_id=:u", v=value, u=user)
    with pytest.raises(IntegrityError):
        admin_sql(w, "UPDATE kalillac.account_profiles SET response_length=NULL WHERE user_id=:u", u=user)
    with w.admin_engine.connect() as c:
        defs = dict(c.execute(text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN "
                                   "('ck_account_profiles_reasoning_mode', 'ck_account_profiles_response_length')")).all())
    assert set(defs) == {"ck_account_profiles_reasoning_mode", "ck_account_profiles_response_length"}


def test_grants_triggers_and_the_v1_catalog_are_unchanged(monkeypatch):
    with head_world(monkeypatch) as w:
        assert version(w) == HEAD
        with w.admin_engine.connect() as c:
            def held(role):
                return {r for r in RIGHTS if c.scalar(text("SELECT has_table_privilege(:r, 'kalillac.account_profiles', :p)"),
                                                      {"r": w.names[role], "p": r})}
            assert held("app") == {"SELECT", "INSERT", "UPDATE"}
            for role in OTHER_ROLES:
                assert held(role) == set(), role
            assert not c.scalar(text("SELECT count(*) FROM pg_trigger t WHERE t.tgrelid='kalillac.account_profiles'::regclass"
                                     " AND NOT t.tgisinternal"))
        with w.owner_factory() as session, session.begin():
            assert v1_schema.classify(session) == v1_schema.PREPARED


# --- the route in V1 mode -----------------------------------------------------------------------------------------------

def test_a_v1_account_saves_its_preferences_and_reads_them_on_every_session(world):
    w = world
    user, email = customer(w)
    first, second = signed_in(w, email), signed_in(w, email)
    response = put(w, first, {"response_length": "detailed", "reasoning_mode": "balanced"}, account=str(user))
    assert response.status_code == 200
    assert response.json() == {"preferences": {"reasoning_mode": "balanced", "response_length": "detailed"}}
    assert me(w, second).json()["preferences"] == {"reasoning_mode": "balanced", "response_length": "detailed"}
    assert preferences(w)[user] == ("balanced", "detailed")


def test_another_expected_account_or_a_refused_mode_changes_nothing(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert put(w, token, {"response_length": "concise"}, account=str(uuid.uuid4())).status_code == 409
    assert put(w, token, {"response_length": "concise"}, account="anonymous").status_code == 409
    refused = put(w, token, {"reasoning_mode": "deep", "response_length": "concise"})
    assert (refused.status_code, refused.json()) == (403, {"error": "reasoning_mode_not_allowed"})
    assert preferences(w).get(user, (None, "standard")) == (None, "standard")


def test_an_ended_or_restricted_session_cannot_save(world):
    w = world
    ended_user, ended_email = customer(w)
    ended = signed_in(w, ended_email)
    admin_sql(w, "UPDATE kalillac.account_sessions SET revoked_at=clock_timestamp() WHERE user_id=:u", u=ended_user)
    assert put(w, ended, {"response_length": "concise"}).status_code == 401
    held_user, held_email = customer(w)
    held = signed_in(w, held_email)
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["operator"])
        assert c.execute(text("SELECT outcome FROM kalillac.v1_quarantine(:o,:u)"),
                         {"o": uuid.uuid4(), "u": held_user}).scalar() == "quarantined"
    assert put(w, held, {"response_length": "concise"}).status_code in (401, 403)
    deleting_user, deleting_email = customer(w)
    deleting = signed_in(w, deleting_email)
    assert operator_request(w, deleting_user) == ("requested", False)
    assert put(w, deleting, {"response_length": "concise"}).status_code in (401, 403)
    stored = preferences(w)
    for user in (ended_user, held_user, deleting_user):
        assert stored.get(user, (None, "standard")) == (None, "standard")


def test_one_account_never_changes_or_sees_another_accounts_preferences(world):
    w = world
    first_user, first_email = customer(w)
    second_user, second_email = customer(w)
    first, second = signed_in(w, first_email), signed_in(w, second_email)
    assert put(w, second, {"response_length": "detailed"}).status_code == 200
    assert me(w, first).json()["preferences"]["response_length"] == "standard"
    assert preferences(w)[second_user] == (None, "detailed")
    assert preferences(w).get(first_user, (None, "standard")) == (None, "standard")


def test_concurrent_saves_leave_exactly_one_value_per_field_and_keep_the_name(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    name = profiles(w)[user]
    values = ["concise", "standard", "detailed"] * 3
    results, barrier = [], threading.Barrier(len(values))

    def save(value):
        barrier.wait()
        results.append(put(w, token, {"response_length": value}).status_code)

    threads = [threading.Thread(target=save, args=(value,)) for value in values]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert results and set(results) <= {200, 429} and 200 in results
    with w.admin_engine.connect() as c:
        rows = c.execute(text("SELECT display_name, response_length FROM kalillac.account_profiles WHERE user_id=:u"),
                         {"u": user}).all()
    assert len(rows) == 1 and rows[0][0] == name and rows[0][1] in ("concise", "standard", "detailed")


def test_reading_the_account_with_preferences_never_writes(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    statements = []
    from sqlalchemy import event

    def record(connection, cursor, statement, parameters, context, many):
        statements.append(statement.strip().split()[0].upper())

    event.listen(w.runtime_engine, "before_cursor_execute", record)
    try:
        response = me(w, token)
    finally:
        event.remove(w.runtime_engine, "before_cursor_execute", record)
    assert response.status_code == 200 and response.json()["preferences"] == {"reasoning_mode": None,
                                                                              "response_length": "standard"}
    assert set(statements) <= {"SET", "SELECT"}

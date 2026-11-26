"""Phase 4C.3 account preferences: the default reasoning mode and the response length, through real HTTP on the account
router (legacy mode, SQLite), with the expected-account contract. V1 mode, the 0029 migration and concurrent saves on
PostgreSQL are in test_account_preferences_postgres.py; the chat's use of the response length in
test_response_length.py; the interface in test_account_dashboard.py and test_frontend_error_contract.py."""
from __future__ import annotations

import os
import uuid

import pytest

os.environ.setdefault("GROQ_API_KEY", "test-not-real")
os.environ.pop("KALILLAC_ACCOUNTS_ENABLED", None)

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from kalillac_accounts.expected_account import ExpectedAccountMiddleware
from kalillac_accounts.profile import ProfileAccess, ProfileLimiter
from kalillac_accounts.router import AccountSettings, build_account_router
from kalillac_db.models import AccountProfile, Base, User

from account_test_db import make_session_factory, make_sqlite_engine

PASSWORD = "correct horse battery staple"
SETTINGS = AccountSettings(cookie_secure=True, session_days=14)
COOKIE = SETTINGS.cookie_name
DEFAULTS = {"reasoning_mode": None, "response_length": "standard"}


@pytest.fixture
def db():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


class Modes:
    """A stand-in for the application's rule (paid modes only with the verified paid entitlement): the allowed modes
    are set by the test; None means reasoning modes are off; a refusal is answered as given."""

    def __init__(self, allowed=frozenset({"quick", "balanced"}), refusal=None):
        self.allowed, self.refusal, self.asked = allowed, refusal, 0

    async def __call__(self, request):
        self.asked += 1
        if self.refusal is not None:
            return None, JSONResponse(status_code=self.refusal[0], content={"error": self.refusal[1]})
        return self.allowed, None


def _client(db, modes=None, limiter=None, middleware=True):
    api = FastAPI()
    profiles = ProfileAccess(lambda: db, None, limiter=limiter) if limiter else None
    api.include_router(build_account_router(session_factory=lambda: db, settings=SETTINGS, profiles=profiles,
                                            reasoning_modes_for=modes))
    if middleware:
        api.add_middleware(ExpectedAccountMiddleware)
    return TestClient(api, base_url="https://testserver")


@pytest.fixture
def modes():
    return Modes()


@pytest.fixture
def client(db, modes):
    with _client(db, modes) as c:
        yield c


def _signed_in(client, email="person@example.com"):
    assert client.post("/api/account/register", json={"email": email, "password": PASSWORD}).status_code == 201
    response = client.post("/api/account/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200
    return response.cookies[COOKIE]


def _as(token, account=None):
    headers = {"Cookie": f"{COOKIE}={token}"}
    if account is not None:
        headers["X-Kalillac-Account"] = account
    return headers


def _me(client, token):
    response = client.get("/api/account/me", headers=_as(token))
    assert response.status_code == 200
    return response.json()


def _row(db, email="person@example.com"):
    with db() as session:
        return session.execute(select(AccountProfile.reasoning_mode, AccountProfile.response_length,
                                      AccountProfile.display_name, AccountProfile.updated_at)
                               .join(User, User.id == AccountProfile.user_id).where(User.email == email)).one_or_none()


def _put(client, token, body, account=None):
    return client.put("/api/account/preferences", headers=_as(token, account), json=body)


# --- reading -----------------------------------------------------------------------------------------------------------

def test_the_account_read_carries_the_preferences_beside_the_user_whose_keys_are_unchanged(client):
    token = _signed_in(client)
    me = _me(client, token)
    assert set(me) == {"user", "preferences"}
    assert set(me["user"]) == {"id", "email", "created_at", "display_name"}      # The pinned key set, unchanged.
    assert me["preferences"] == DEFAULTS                                        # Today's behaviour.


def test_signed_out_reads_and_saves_are_refused_without_detail(client):
    assert client.get("/api/account/me").json() == {"error": "not_authenticated"}
    response = client.put("/api/account/preferences", json={"response_length": "concise"})
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})


# --- saving ------------------------------------------------------------------------------------------------------------

def test_a_response_length_is_saved_for_the_account_and_read_on_every_session(client, db):
    first_device = _signed_in(client)
    response = _put(client, first_device, {"response_length": "detailed"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"preferences": {"reasoning_mode": None, "response_length": "detailed"}}
    # Another device: a second session of the same account sees the same preference.
    second_device = client.post("/api/account/login", json={"email": "person@example.com", "password": PASSWORD}
                                ).cookies[COOKIE]
    assert second_device != first_device
    assert _me(client, second_device)["preferences"]["response_length"] == "detailed"
    assert _row(db)[:2] == (None, "detailed")


def test_each_field_changes_alone_and_the_display_name_is_untouched(client, db):
    token = _signed_in(client)
    name = _row(db)[2]
    assert _put(client, token, {"reasoning_mode": "balanced"}).json()["preferences"] == {
        "reasoning_mode": "balanced", "response_length": "standard"}
    assert _put(client, token, {"response_length": "concise"}).json()["preferences"] == {
        "reasoning_mode": "balanced", "response_length": "concise"}
    assert _put(client, token, {"reasoning_mode": None}).json()["preferences"] == {
        "reasoning_mode": None, "response_length": "concise"}
    assert _row(db)[2] == name


def test_saving_the_values_already_stored_writes_nothing(client, db):
    token = _signed_in(client)
    _put(client, token, {"response_length": "concise"})
    before = _row(db)
    assert _put(client, token, {"response_length": "concise"}).status_code == 200
    assert _row(db) == before


@pytest.mark.parametrize("body,status,code", [
    ({"response_length": "brief"}, 422, "invalid_response_length"),
    ({"response_length": None}, 422, "invalid_response_length"),
    ({"response_length": 1}, 422, "invalid_response_length"),
    ({"response_length": "Standard"}, 422, "invalid_response_length"),
    ({"reasoning_mode": "xhigh"}, 422, "invalid_reasoning_mode"),
    ({"reasoning_mode": 3}, 422, "invalid_reasoning_mode"),
    ({}, 400, "invalid_body"),
    ({"response_length": "concise", "display_name": "Other"}, 400, "invalid_body"),
    ({"custom_instructions": "always answer in French"}, 400, "invalid_body"),
])
def test_only_the_two_preferences_with_their_exact_values_are_accepted(client, db, body, status, code):
    token = _signed_in(client)
    before = _row(db)
    response = _put(client, token, body)
    assert (response.status_code, response.json()) == (status, {"error": code})
    assert _row(db) == before


def test_a_body_that_is_not_json_or_repeats_a_key_is_refused(client, db):
    token = _signed_in(client)
    form = client.put("/api/account/preferences", headers={**_as(token), "Content-Type": "application/x-www-form-urlencoded"},
                      content="response_length=concise")
    assert (form.status_code, form.json()) == (415, {"error": "json_required"})
    repeated = client.put("/api/account/preferences", headers={**_as(token), "Content-Type": "application/json"},
                          content='{"response_length": "concise", "response_length": "detailed"}')
    assert (repeated.status_code, repeated.json()) == (400, {"error": "invalid_body"})
    assert _row(db)[1] == "standard"


# --- the reasoning mode: never one the account may not use -------------------------------------------------------------

def test_a_mode_the_account_may_not_use_is_refused_and_nothing_changes(client, db, modes):
    token = _signed_in(client)
    response = _put(client, token, {"reasoning_mode": "deep"})
    assert (response.status_code, response.json()) == (403, {"error": "reasoning_mode_not_allowed"})
    assert _row(db)[0] is None
    # A combined save is refused as a whole.
    response = _put(client, token, {"reasoning_mode": "deep", "response_length": "concise"})
    assert response.status_code == 403 and _row(db)[:2] == (None, "standard")
    # Once the account may use it (a Premium plan), it is accepted.
    modes.allowed = frozenset({"quick", "balanced", "deep"})
    assert _put(client, token, {"reasoning_mode": "deep"}).json()["preferences"]["reasoning_mode"] == "deep"


def test_without_reasoning_modes_only_the_default_can_be_saved(db):
    for modes in (None, Modes(allowed=None)):
        with _client(db, modes) as client:
            token = _signed_in(client, f"{uuid.uuid4().hex[:8]}@example.com")
            response = _put(client, token, {"reasoning_mode": "quick"})
            assert (response.status_code, response.json()) == (409, {"error": "reasoning_modes_unavailable"})
            assert _put(client, token, {"reasoning_mode": None}).status_code == 200
            assert _put(client, token, {"response_length": "detailed"}).status_code == 200


def test_the_mode_rule_is_asked_only_for_a_mode_and_its_refusal_is_answered_as_is(db):
    modes = Modes(refusal=(409, "account_changed"))
    with _client(db, modes) as client:
        token = _signed_in(client)
        assert _put(client, token, {"response_length": "concise"}).status_code == 200 and modes.asked == 0
        response = _put(client, token, {"reasoning_mode": "quick"})
        assert (response.status_code, response.json(), modes.asked) == (409, {"error": "account_changed"}, 1)


# --- account binding and isolation -------------------------------------------------------------------------------------

def test_a_save_for_another_expected_account_is_refused_and_changes_nothing(client, db):
    token = _signed_in(client)
    me = _me(client, token)["user"]
    response = _put(client, token, {"response_length": "concise"}, account=str(uuid.uuid4()))
    assert (response.status_code, response.json()) == (409, {"error": "account_changed"})
    assert _put(client, token, {"response_length": "concise"}, account="anonymous").status_code == 409
    assert _row(db)[1] == "standard"
    assert _put(client, token, {"response_length": "concise"}, account=me["id"]).status_code == 200
    assert _row(db)[1] == "concise"


def test_one_account_never_changes_or_sees_another_accounts_preferences(client, db):
    first = _signed_in(client, "first@example.com")
    second = _signed_in(client, "second@example.com")
    with db() as session:
        first_id = session.scalar(select(User.id).where(User.email == "first@example.com"))
    # Nothing in the request can name an account: the query is ignored, the session decides.
    response = client.put(f"/api/account/preferences?user_id={first_id}", headers=_as(second),
                          json={"response_length": "detailed"})
    assert response.status_code == 200
    assert _row(db, "first@example.com")[1] == "standard" and _row(db, "second@example.com")[1] == "detailed"
    assert _me(client, first)["preferences"]["response_length"] == "standard"


def test_an_account_without_a_profile_row_gets_one_with_its_preference(client, db):
    token = _signed_in(client)
    with db() as session, session.begin():
        session.execute(text("DELETE FROM kalillac.account_profiles"))
    assert _me(client, token)["preferences"] == DEFAULTS                       # No row: the defaults.
    assert _put(client, token, {"response_length": "concise"}).status_code == 200
    row = _row(db)
    assert row[1] == "concise" and row[2]                                       # Named, as at a sign-in.


def test_saves_are_limited_per_account(db):
    limiter = ProfileLimiter({"save": 10, "suggest": 60, "preferences": 3})
    with _client(db, Modes(), limiter=limiter) as client:
        token = _signed_in(client)
        for value in ("concise", "detailed", "standard"):
            assert _put(client, token, {"response_length": value}).status_code == 200
        response = _put(client, token, {"response_length": "concise"})
        assert response.status_code == 429 and response.json() == {"error": "too_many_operations"}
        assert int(response.headers["Retry-After"]) >= 1


def test_a_database_below_0029_still_reads_the_account_without_preferences(db):
    with db() as session, session.begin():
        session.execute(text("DROP TABLE kalillac.account_profiles"))
        session.execute(text(
            "CREATE TABLE kalillac.account_profiles (user_id CHAR(32) NOT NULL PRIMARY KEY, display_name VARCHAR(32) "
            "NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"))
    with _client(db, Modes()) as client:
        token = _signed_in(client)
        me = _me(client, token)
        assert "preferences" not in me and set(me["user"]) == {"id", "email", "created_at", "display_name"}
        # Naming the account at its sign-in still works there: no insert names a preference column.
        assert me["user"]["display_name"]

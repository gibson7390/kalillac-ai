"""Phase 4C.2 account personalization: generated display names, the authoritative validation, and the profile
routes through real HTTP on the account router (legacy mode, SQLite). V1 mode, the migration and concurrency on
PostgreSQL are in test_account_profiles_postgres.py; the interface in test_account_ui.py and
test_frontend_error_contract.py."""
from __future__ import annotations

import inspect
import itertools
import os
from pathlib import Path
import re
import unicodedata
import uuid

import pytest

os.environ.setdefault("GROQ_API_KEY", "test-not-real")
os.environ.pop("KALILLAC_ACCOUNTS_ENABLED", None)

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from kalillac_accounts import profile_names
from kalillac_accounts.profile import ProfileAccess, ProfileBusy, ProfileLimiter
from kalillac_accounts.profile_names import (ANIMALS, FIRST_WORDS, generate_display_name,
                                             validate_display_name)
from kalillac_accounts.router import AccountSettings, build_account_router
from kalillac_db.models import AccountEntitlement, AccountProfile, AccountSession, Base, User

from account_test_db import make_session_factory, make_sqlite_engine

CANDIDATE = Path(__file__).resolve().parents[1]
PASSWORD = "correct horse battery staple"
SETTINGS = AccountSettings(cookie_secure=True, session_days=14)
COOKIE = SETTINGS.cookie_name

# Fragments no generated name may form where its two words meet (each word itself was chosen by hand; the
# words' own letters are checked against the stricter WORD_FRAGMENTS below).
BOUNDARY_FRAGMENTS = (
    "ass", "anal", "anus", "arse", "butt", "cock", "coon", "crap", "cum", "cunt", "damn", "dick", "die", "dyke",
    "fag", "fuck", "gay", "god", "gook", "gun", "hell", "hoe", "homo", "jap", "jew", "jizz", "kike", "kill",
    "kkk", "nazi", "negro", "nig", "nip", "paki", "pee", "penis", "piss", "poo", "porn", "pus", "rape",
    "sex", "shit", "slut", "spic", "tard", "tit", "twat", "wank", "whore",
)
WORD_FRAGMENTS = tuple(f for f in BOUNDARY_FRAGMENTS if f not in ("nig",))   # "Midnight" is a word.


# --- the generator -------------------------------------------------------------------------------------------

def test_the_vocabulary_is_curated_distinct_and_large_enough():
    assert len(FIRST_WORDS) == len(set(FIRST_WORDS)) >= 140
    assert len(ANIMALS) == len(set(ANIMALS)) >= 130
    assert not set(FIRST_WORDS) & set(ANIMALS)                 # Never "FoxFox".
    assert len(FIRST_WORDS) * len(ANIMALS) >= 18_000
    for word in FIRST_WORDS + ANIMALS:
        assert re.fullmatch(r"[A-Z][a-z]{1,10}", word), word
        assert not any(fragment in word.lower() for fragment in WORD_FRAGMENTS), word


def test_every_combination_is_a_valid_short_name_with_no_offensive_join():
    longest = 0
    for first, animal in itertools.product(FIRST_WORDS, ANIMALS):
        name = first + animal
        longest = max(longest, len(name))
        assert validate_display_name(name) == (name, None)
        joined = name.lower()
        for fragment in BOUNDARY_FRAGMENTS:
            # Only a fragment that spans the join is new: each word was checked on its own.
            start = joined.find(fragment)
            while start != -1:
                assert not (start < len(first) < start + len(fragment)), (name, fragment)
                start = joined.find(fragment, start + 1)
    assert longest <= 20


def test_the_owner_approved_examples_are_in_the_style():
    for example in ("FoxTrout", "LunarWolf", "ArcticFalcon", "SilverOtter", "NovaRaven", "MidnightHawk",
                    "CopperBear", "QuantumFox"):
        assert validate_display_name(example) == (example, None)
    for first, animal in (("Lunar", "Wolf"), ("Arctic", "Falcon"), ("Silver", "Otter"), ("Nova", "Raven"),
                          ("Midnight", "Hawk"), ("Copper", "Bear"), ("Quantum", "Fox")):
        assert first in FIRST_WORDS and animal in ANIMALS


def test_generation_takes_nothing_about_the_customer_and_uses_the_system_generator(monkeypatch):
    # The only input is the name to avoid; there is no email, address, device or account parameter.
    assert list(inspect.signature(generate_display_name).parameters) == ["avoid"]
    calls = []
    real = profile_names.secrets.choice
    monkeypatch.setattr(profile_names.secrets, "choice", lambda seq: calls.append(len(seq)) or real(seq))
    name = generate_display_name()
    assert calls == [len(FIRST_WORDS), len(ANIMALS)]
    assert validate_display_name(name) == (name, None)


def test_generated_names_vary_and_avoid_the_current_name():
    names = [generate_display_name() for _ in range(400)]
    assert len(set(names)) >= 380                                     # ~25,000 equally likely names.
    assert not any(re.search(r"\d", name) for name in names)          # No numeric suffix.
    picks = iter(["Lunar", "Wolf", "Lunar", "Wolf", "Nova", "Raven"])
    from unittest import mock
    with mock.patch.object(profile_names.secrets, "choice", lambda seq: next(picks)):
        assert generate_display_name(avoid="LunarWolf") == "NovaRaven"


# --- validation ----------------------------------------------------------------------------------------------

VALID = {
    "FoxTrout": "FoxTrout",
    "  Ana   María  ": "Ana María",
    "Jose\u0301": "José",                                              # NFC: one character, not two.
    "Zoë": "Zoë",
    "O’Brien": "O’Brien",
    "O'Brien": "O'Brien",
    "Jean-Luc": "Jean-Luc",
    "Dr. Rivera": "Dr. Rivera",
    "Sam Jr.": "Sam Jr.",
    "pixel_fox": "pixel_fox",
    "R2D2": "R2D2",
    "007Bond": "007Bond",
    "李小龙": "李小龙",
    "伟": "伟",                                                         # One character is a name in Chinese.
    "محمد": "محمد",
    "דוד": "דוד",
    "Владимир": "Владимир",
    "Ὀδυσσεύς": "Ὀδυσσεύς",
    "हिन्दी नाम": "हिन्दी नाम",
    "می\u200cخواهم": "می\u200cخواهم",                                # Persian zero-width non-joiner.
    "สมชาย": "สมชาย",
    "김민준": "김민준",
    "さくら": "さくら",
    "A" * 32: "A" * 32,
    "\tFoxTrout\n": "FoxTrout",
}

INVALID = {
    "": "display_name_required",
    "    ": "display_name_required",
    "\t\n ": "display_name_required",
    "A" * 33: "display_name_length",
    "Ab " * 20: "display_name_length",
    "x" * 300: "display_name_length",
    "<script>alert(1)</script>": "display_name_characters",
    "Fox<b>Trout</b>": "display_name_characters",
    "Fox&amp;Trout": "display_name_characters",
    '"FoxTrout"': "display_name_characters",
    "Fox\u202eTrout": "display_name_characters",                    # Right-to-left override.
    "\u2066FoxTrout\u2069": "display_name_characters",               # Directional isolates.
    "Fox\u200fTrout": "display_name_characters",                     # Right-to-left mark.
    "Fox\u200bTrout": "display_name_characters",                     # Zero-width space.
    "Fox\u200d": "display_name_characters",                          # A joiner not between letters.
    "\u200dFox": "display_name_characters",
    "Fox\x00Trout": "display_name_characters",
    "Fox\x07Trout": "display_name_characters",
    "Fox\nTrout": "display_name_characters",
    "Fox Trout": "display_name_characters",                     # No-break space.
    "Fox　Trout": "display_name_characters",                     # Ideographic space.
    "🦊Fox": "display_name_characters",
    "Fox🦊": "display_name_characters",
    "Fox™": "display_name_characters",
    "----": "display_name_characters",
    "1234": "display_name_characters",
    "Fox--Trout": "display_name_characters",
    "-Fox": "display_name_characters",
    "Fox-": "display_name_characters",
    "Fox'": "display_name_characters",
    ".Fox": "display_name_characters",
    "q\u0316\u0317\u0318\u0319\u031a": "display_name_characters",   # More than four marks in a row.
    "javascript:alert(1)": "display_name_characters",
    "Fox\\Trout": "display_name_characters",
    "Fox/Trout": "display_name_characters",
    "Fox@Trout": "display_name_characters",
}


@pytest.mark.parametrize("raw,expected", VALID.items(), ids=[repr(k)[:30] for k in VALID])
def test_a_legitimate_name_is_accepted_normalized(raw, expected):
    assert validate_display_name(raw) == (expected, None)
    assert unicodedata.is_normalized("NFC", expected)


@pytest.mark.parametrize("raw,code", INVALID.items(), ids=[repr(k)[:30] for k in INVALID])
def test_an_unsafe_or_malformed_name_is_refused(raw, code):
    assert validate_display_name(raw) == (None, code)


@pytest.mark.parametrize("value", [None, 123, 1.5, True, ["FoxTrout"], {"name": "FoxTrout"}])
def test_a_name_that_is_not_text_is_refused(value):
    assert validate_display_name(value) == (None, "display_name_characters")


# --- the limiter ---------------------------------------------------------------------------------------------

def test_the_limiter_counts_per_account_and_kind_and_frees_after_its_window():
    now = [1000.0]
    limiter = ProfileLimiter({"save": 3, "suggest": 2}, window=60, clock=lambda: now[0])
    for _ in range(3):
        limiter.admit("save", "a")
    with pytest.raises(ProfileBusy) as busy:
        limiter.admit("save", "a")
    assert 1 <= busy.value.retry_after <= 61
    limiter.admit("save", "b")                                       # Another account is unaffected,
    limiter.admit("suggest", "a")                                    # and so is another kind.
    now[0] += 61
    limiter.admit("save", "a")


def test_the_limiter_memory_is_bounded():
    now = [0.0]
    limiter = ProfileLimiter({"save": 5, "suggest": 5}, window=10, max_accounts=50, clock=lambda: now[0])
    for i in range(500):
        now[0] += 0.001
        limiter.admit("save", i)
    assert len(limiter._seen) <= 50


# --- the routes (legacy mode) --------------------------------------------------------------------------------

@pytest.fixture
def db():
    engine = make_sqlite_engine()
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


def _client(db, limiter=None):
    api = FastAPI()
    profiles = ProfileAccess(lambda: db, None, limiter=limiter) if limiter else None
    api.include_router(build_account_router(session_factory=lambda: db, settings=SETTINGS, profiles=profiles))
    return TestClient(api, base_url="https://testserver")


@pytest.fixture
def client(db):
    with _client(db) as c:
        yield c


def _signed_in(client, email="person@example.com", read=True):
    """Registers and signs in; then, as the account pages do after every sign-in, reads the account."""
    assert client.post("/api/account/register", json={"email": email, "password": PASSWORD}).status_code == 201
    response = client.post("/api/account/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200
    token = response.cookies[COOKIE]
    if read:
        assert client.get("/api/account/me", headers=_as(token)).status_code == 200
    return token


def _as(token):
    return {"Cookie": f"{COOKIE}={token}"}


def _stored(db, email="person@example.com"):
    with db() as session:
        return session.execute(select(AccountProfile.display_name, AccountProfile.updated_at)
                               .join(User, User.id == AccountProfile.user_id).where(User.email == email)).one_or_none()


def _account_state(db, email="person@example.com"):
    with db() as session:
        user = session.scalar(select(User).where(User.email == email))
        entitlement = session.get(AccountEntitlement, user.id)
        return (user.id, user.email, user.password_hash, user.is_active, user.email_verified_at, user.created_at,
                entitlement.tier, entitlement.source, entitlement.expires_at)


def test_a_new_account_is_named_at_its_first_sign_in_and_keeps_that_name(client, db):
    assert client.post("/api/account/register", json={"email": "Person@Example.com", "password": PASSWORD}).status_code == 201
    assert _stored(db) is None                                       # Registration itself is unchanged.
    token = client.post("/api/account/login", json={"email": "person@example.com", "password": PASSWORD}).cookies[COOKIE]
    name, _ = _stored(db)                                            # Named by the sign-in.
    assert validate_display_name(name) == (name, None)
    assert "person" not in name.lower() and "example" not in name.lower()
    first = client.get("/api/account/me", headers=_as(token))
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    assert first.json()["user"]["display_name"] == name
    assert set(first.json()["user"]) == {"id", "email", "created_at", "display_name"}
    for _ in range(3):                                               # A refresh, and another sign-in.
        assert client.get("/api/account/me", headers=_as(token)).json()["user"]["display_name"] == name
    again = client.post("/api/account/login", json={"email": "person@example.com", "password": PASSWORD}).cookies[COOKIE]
    assert client.get("/api/account/me", headers=_as(again)).json()["user"]["display_name"] == name
    with db() as session:
        assert session.scalar(select(func.count()).select_from(AccountProfile)) == 1


def test_reading_the_account_never_writes_and_a_later_sign_in_names_an_unnamed_account(client, db):
    token = _signed_in(client)
    with db() as session, session.begin():
        session.query(AccountProfile).delete()                       # As if naming had failed at that sign-in.
    for _ in range(2):
        response = client.get("/api/account/me", headers=_as(token))
        assert response.status_code == 200 and response.json()["user"]["display_name"] is None
    assert _stored(db) is None                                       # GET /me is a read: it assigns nothing.
    again = client.post("/api/account/login", json={"email": "person@example.com", "password": PASSWORD}).cookies[COOKIE]
    named = _stored(db)[0]
    assert validate_display_name(named) == (named, None)
    for t in (token, again):
        assert client.get("/api/account/me", headers=_as(t)).json()["user"]["display_name"] == named


def test_signed_out_and_anonymous_answers_are_unchanged(client):
    response = client.get("/api/account/me")
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    token = _signed_in(client)
    assert client.post("/api/account/logout", headers=_as(token)).status_code == 200
    response = client.get("/api/account/me", headers=_as(token))
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})


def test_saving_a_name_changes_only_the_name(client, db):
    token = _signed_in(client)
    before = _account_state(db)
    response = client.put("/api/account/profile", headers=_as(token), json={"display_name": "  Ana   María "})
    assert (response.status_code, response.json()) == (200, {"profile": {"display_name": "Ana María"}})
    assert response.headers["cache-control"] == "no-store"
    assert _stored(db)[0] == "Ana María"
    assert client.get("/api/account/me", headers=_as(token)).json()["user"]["display_name"] == "Ana María"
    assert _account_state(db) == before
    with db() as session:
        assert session.scalar(select(func.count()).select_from(AccountSession)) == 1


def test_saving_the_same_name_again_writes_nothing(client, db):
    token = _signed_in(client)
    assert client.put("/api/account/profile", headers=_as(token), json={"display_name": "NovaRaven"}).status_code == 200
    stamp = _stored(db)[1]
    again = client.put("/api/account/profile", headers=_as(token), json={"display_name": "NovaRaven"})
    assert (again.status_code, again.json()) == (200, {"profile": {"display_name": "NovaRaven"}})
    assert _stored(db)[1] == stamp


@pytest.mark.parametrize("raw,code", [("", "display_name_required"), ("A" * 33, "display_name_length"),
                                      ("<img src=x onerror=alert(1)>", "display_name_characters"),
                                      ("Fox\u202eTrout", "display_name_characters")])
def test_an_invalid_name_is_refused_and_nothing_changes(client, db, raw, code):
    token = _signed_in(client)
    before = _stored(db)
    response = client.put("/api/account/profile", headers=_as(token), json={"display_name": raw})
    assert (response.status_code, response.json()) == (422, {"error": code})
    assert _stored(db) == before


@pytest.mark.parametrize("body", [
    {"display_name": "NovaRaven", "user_id": str(uuid.uuid4())},
    {"display_name": "NovaRaven", "email": "other@example.com"},
    {"display_name": "NovaRaven", "tier": "paid"},
    {"display_name": "NovaRaven", "entitlement": "paid", "is_active": False},
    {"name": "NovaRaven"},
    {},
])
def test_only_the_name_can_be_sent(client, db, body):
    token = _signed_in(client)
    before, state = _stored(db), _account_state(db)
    response = client.put("/api/account/profile", headers=_as(token), json=body)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_body"})
    assert _stored(db) == before and _account_state(db) == state


def test_malformed_requests_are_refused_before_any_work(client, db):
    token = _signed_in(client)
    before = _stored(db)
    cases = [
        ({"content": b'{"display_name": "A", "display_name": "B"}'}, 400, "invalid_body"),
        ({"content": b"{not json", "headers": {"Content-Type": "application/json"}}, 400, "invalid_json"),
        ({"content": b'{"display_name": "NovaRaven"}', "headers": {"Content-Type": "text/plain"}}, 415, "json_required"),
        ({"content": b'{"display_name": "' + b"A" * 5000 + b'"}'}, 413, "body_too_large"),
        ({"content": b'["NovaRaven"]'}, 400, "invalid_body"),
    ]
    for kwargs, status, code in cases:
        headers = {"Content-Type": "application/json", **kwargs.pop("headers", {}), **_as(token)}
        response = client.put("/api/account/profile", headers=headers, **kwargs)
        assert (response.status_code, response.json()) == (status, {"error": code}), kwargs
    assert _stored(db) == before


def test_without_a_live_session_nothing_can_be_read_or_saved(client, db):
    response = client.put("/api/account/profile", json={"display_name": "NovaRaven"})
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    assert client.get("/api/account/profile/suggestion").status_code == 401
    token = _signed_in(client)
    before = _stored(db)
    client.post("/api/account/logout", headers=_as(token))           # The session ends...
    for request in (lambda: client.put("/api/account/profile", headers=_as(token), json={"display_name": "NovaRaven"}),
                    lambda: client.get("/api/account/profile/suggestion", headers=_as(token))):
        response = request()                                          # ...and its cookie can do nothing.
        assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    assert _stored(db) == before
    other = _signed_in(client, "inactive@example.com")
    with db() as session, session.begin():
        session.execute(update(User).where(User.email == "inactive@example.com").values(is_active=False))
    assert client.put("/api/account/profile", headers=_as(other), json={"display_name": "NovaRaven"}).status_code == 401


def test_one_account_can_never_change_or_see_another_accounts_name(client, db):
    first = _signed_in(client, "first@example.com")
    second = _signed_in(client, "second@example.com")
    first_name = _stored(db, "first@example.com")[0]
    with db() as session:
        first_id = session.scalar(select(User.id).where(User.email == "first@example.com"))
    # Nothing in the request can name an account: the query and any id are ignored, the session decides.
    response = client.put(f"/api/account/profile?user_id={first_id}", headers=_as(second),
                          json={"display_name": "SecondChoice"})
    assert response.status_code == 200
    assert _stored(db, "first@example.com")[0] == first_name
    assert _stored(db, "second@example.com")[0] == "SecondChoice"
    seen = client.get("/api/account/me", headers=_as(second)).json()["user"]
    assert seen["display_name"] == "SecondChoice" and seen["email"] == "second@example.com"
    assert client.get("/api/account/me", headers=_as(first)).json()["user"]["display_name"] == first_name


def test_a_suggestion_is_valid_different_and_never_saved(client, db):
    token = _signed_in(client)
    current = _stored(db)
    for _ in range(10):
        response = client.get("/api/account/profile/suggestion", headers=_as(token))
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        suggestion = response.json()["suggestion"]
        assert set(response.json()) == {"suggestion"}
        assert validate_display_name(suggestion) == (suggestion, None) and suggestion != current[0]
    assert _stored(db) == current


def test_saves_and_suggestions_are_limited_per_account(db):
    with _client(db, ProfileLimiter({"save": 3, "suggest": 2})) as client:
        token = _signed_in(client)
        other = _signed_in(client, "other@example.com")
        for i in range(3):
            assert client.put("/api/account/profile", headers=_as(token), json={"display_name": f"Name {i}"}).status_code == 200
        refused = client.put("/api/account/profile", headers=_as(token), json={"display_name": "Name 9"})
        assert (refused.status_code, refused.json()) == (429, {"error": "too_many_operations"})
        assert int(refused.headers["retry-after"]) >= 1
        assert _stored(db)[0] == "Name 2"
        assert client.put("/api/account/profile", headers=_as(other), json={"display_name": "Other"}).status_code == 200
        for _ in range(2):
            assert client.get("/api/account/profile/suggestion", headers=_as(token)).status_code == 200
        assert client.get("/api/account/profile/suggestion", headers=_as(token)).status_code == 429


def test_a_name_never_reaches_the_logs(client, db, capsys):
    token = _signed_in(client)
    client.put("/api/account/profile", headers=_as(token), json={"display_name": "Zebulon Quixote"})
    client.get("/api/account/me", headers=_as(token))
    client.get("/api/account/profile/suggestion", headers=_as(token))
    out = capsys.readouterr()
    assert "Zebulon" not in out.out + out.err


def test_a_database_below_0028_still_signs_in_and_reads_the_account_without_a_name(client, db, capsys):
    """New code on an unmigrated database: sign-in and /me work as before (no name), a save is refused as
    unavailable, and nothing else fails."""
    from sqlalchemy import text
    with db() as session, session.begin():
        session.execute(text("DROP TABLE kalillac.account_profiles"))
    token = _signed_in(client)
    response = client.get("/api/account/me", headers=_as(token))
    assert response.status_code == 200 and response.json()["user"]["display_name"] is None
    saved = client.put("/api/account/profile", headers=_as(token), json={"display_name": "NovaRaven"})
    assert (saved.status_code, saved.json()) == (503, {"error": "account_unavailable"})
    assert "ACCOUNT_PROFILE_UNAVAILABLE" in capsys.readouterr().out


# --- privacy: the profile stays out of the chat and its providers ---------------------------------------------

PROFILE_MARKERS = re.compile(r"AccountProfile|account_profiles|repositories\.profiles|profile_names|kalillac_accounts\.profile\b|from \.profile\b")
PROFILE_USERS = {
    "kalillac_accounts/profile.py", "kalillac_accounts/router.py",
    "kalillac_db/models/__init__.py", "kalillac_db/models/account_profile.py", "kalillac_db/repositories/profiles.py",
    "migrations/versions/0028_account_profiles.py",
    # Phase 4C.3: the preference columns. The chat still never reads a profile: the response length arrives with
    # each chat request, from the signed-in customer's own page.
    "migrations/versions/0029_account_preferences.py",
}


def test_only_the_account_routes_read_or_write_a_profile():
    """The chat pipeline, Spaces context, files and every provider client never touch a profile, so a name
    cannot reach OpenAI, Brave or Tavily: nothing that builds a prompt can read one."""
    users = set()
    for path in CANDIDATE.rglob("*.py"):
        relative = path.relative_to(CANDIDATE).as_posix()
        if relative.startswith(("tests/", "tools/")) or "/node_modules/" in relative:
            continue
        if PROFILE_MARKERS.search(path.read_text(encoding="utf-8", errors="replace")):
            users.add(relative)
    assert users == PROFILE_USERS
    chat = (CANDIDATE / "app_fastapi_candidate.py").read_text(encoding="utf-8")
    assert "display_name" not in re.sub(r"#.*", "", chat).replace("intake.display_name", "")

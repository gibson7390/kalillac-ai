"""Spaces admission for every verified account (KALILLAC_SPACES_ACCESS=verified).

The access mode widens only who may use Spaces at all. It keeps everything else: a signed-in account with
a verified email address, per-account isolation (another account's Space is indistinguishable from a missing
one), the account usage limits charged in the save transaction, and fail-closed configuration (unset or blank
means the allowlist; any other value refuses startup without echoing it). Provider-free; no network or
database server."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

import app_fastapi_candidate as app
from kalillac_accounts.usage_limits import UsageLimits
from kalillac_db.models import AccountUsageDaily, Message, Space
from kalillac_spaces import config as spaces_config
from kalillac_spaces.config import SpacesConfig, SpacesConfigError, load_spaces_config, parse_access
from spaces_test_support import ORIGIN, build_app, client, headers, make_world
from test_spaces_chat import (  # noqa: F401  (pytest fixtures)
    LEASE_SECONDS,
    SETTINGS,
    new_conversation,
    new_space,
    provider,
    send,
    world,
)
from test_spaces_config import FULL, refused, started

ID_1 = "00000000-0000-4000-8000-000000000001"


def verified(world_, ids=()):  # noqa: F811
    return SpacesConfig(beta_account_ids=frozenset(world_.users[k] for k in ids), site_origin=ORIGIN,
                        access=spaces_config.ACCESS_VERIFIED)


# --- configuration -------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_or_blank_access_is_the_allowlist(value):
    assert parse_access(value) == "allowlist"
    config = load_spaces_config({"KALILLAC_SITE_ORIGIN": "https://kalillac.test", **(
        {} if value is None else {"KALILLAC_SPACES_ACCESS": value})})
    assert config.access == "allowlist" and not config.admits(uuid.uuid4())
    assert repr(config) == "SpacesConfig(beta_accounts=0)"


def test_allowlist_mode_admits_exactly_the_listed_accounts():
    config = load_spaces_config({"KALILLAC_SPACES_ACCESS": "allowlist", "KALILLAC_SPACES_BETA_ACCOUNT_IDS": ID_1,
                                 "KALILLAC_SITE_ORIGIN": "https://kalillac.test"})
    assert config.admits(uuid.UUID(ID_1)) and not config.admits(uuid.uuid4())


def test_verified_mode_admits_every_account_and_keeps_the_list_valid():
    config = load_spaces_config({"KALILLAC_SPACES_ACCESS": " verified ", "KALILLAC_SPACES_BETA_ACCOUNT_IDS": ID_1,
                                 "KALILLAC_SITE_ORIGIN": "https://kalillac.test"})
    assert config.access == "verified" and config.admits(uuid.uuid4()) and config.admits(uuid.UUID(ID_1))
    assert repr(config) == "SpacesConfig(access=verified, beta_accounts=1)"
    with pytest.raises(SpacesConfigError, match="KALILLAC_SPACES_BETA_ACCOUNT_IDS"):
        load_spaces_config({"KALILLAC_SPACES_ACCESS": "verified", "KALILLAC_SPACES_BETA_ACCOUNT_IDS": "person@example.com",
                            "KALILLAC_SITE_ORIGIN": "https://kalillac.test"})


@pytest.mark.parametrize("value", ["Verified", "VERIFIED", "anybody", "everyone", "true", "on", "public", "premium",
                                   "verified,allowlist", "person@example.com"])
def test_any_other_access_value_fails_and_never_echoes_it(value):
    with pytest.raises(SpacesConfigError) as error:
        parse_access(value)
    assert str(error.value) == "KALILLAC_SPACES_ACCESS must be allowlist or verified."
    assert value not in str(error.value)
    with pytest.raises(SpacesConfigError):
        SpacesConfig(beta_account_ids=frozenset(), site_origin="https://kalillac.test", access=value)


# --- the API under verified access ---------------------------------------------------------------


@pytest.fixture
def open_api(world):  # noqa: F811
    with client(build_app(world, generate=app._space_generate, lease_seconds=LEASE_SECONDS,
                          config=verified(world))) as c:
        yield c


def test_a_verified_account_outside_the_allowlist_is_admitted(open_api):
    # Account c is verified and was never allowlisted (404 under the allowlist: test_spaces_api.py).
    response = open_api.get("/api/spaces", headers=headers("c"))
    assert response.status_code == 200 and response.json() == {"spaces": [], "next_cursor": None}
    assert response.headers["cache-control"] == "no-store" and response.headers["vary"] == "Cookie"
    assert new_space(open_api, key="c")


def test_an_unverified_account_must_still_verify_and_writes_nothing(open_api, world):  # noqa: F811
    for method, path in (("GET", "/api/spaces"), ("POST", "/api/spaces")):
        response = open_api.request(method, path, json={"name": "x"} if method == "POST" else None,
                                    headers=headers("d"))
        assert (response.status_code, response.json()) == (403, {"error": "email_verification_required"}), method
    assert world.count(Space) == 0


def test_signed_out_and_unknown_sessions_are_still_refused(open_api):
    assert open_api.get("/api/spaces").status_code == 401
    assert open_api.get("/api/spaces", headers={"Cookie": "__Host-kalillac_visitor=" + "A" * 43}).status_code == 401


def test_accounts_stay_isolated_when_everyone_is_admitted(open_api, world):  # noqa: F811
    space_a = new_space(open_api, key="a", name="A only")
    conversation_a = new_conversation(open_api, space_a, key="a")
    missing_space, missing_conversation = str(uuid.uuid4()), str(uuid.uuid4())
    for method, suffix, body in (
        ("GET", "", None),
        ("PATCH", "", {"name": "x", "expected_version": 1}),
        ("GET", "/conversations", None),
        ("GET", "/conversations/{cid}", None),
        ("POST", "/conversations/{cid}/messages", {"message": "x", "client_request_id": str(uuid.uuid4())}),
        ("DELETE", "/conversations/{cid}", None),
        ("DELETE", "", None),
    ):
        foreign = open_api.request(method, f"/api/spaces/{space_a}" + suffix.format(cid=conversation_a), json=body,
                                   headers=headers("c"))
        absent = open_api.request(method, f"/api/spaces/{missing_space}" + suffix.format(cid=missing_conversation),
                                  json=body, headers=headers("c"))
        assert (foreign.status_code, foreign.json()) == (absent.status_code, absent.json()) == (
            404, {"error": "not_found"}), (method, suffix)
    assert open_api.get("/api/spaces", headers=headers("c")).json()["spaces"] == []
    names = [s["name"] for s in open_api.get("/api/spaces", headers=headers("a")).json()["spaces"]]
    assert names == ["A only"] and world.count(Space) == 1


def test_the_account_usage_limit_still_applies_to_a_newly_admitted_account(world, monkeypatch):  # noqa: F811
    from kalillac_accounts.quota import UsageQuota
    monkeypatch.setattr(app, "_usage_quota", UsageQuota(
        UsageLimits(1, 3), session_factory=lambda: world.factory, settings=SETTINGS, clock=world.clock))
    with client(build_app(world, generate=app._space_generate, lease_seconds=LEASE_SECONDS,
                          config=verified(world))) as api:
        space_id = new_space(api, key="c")
        conversation_id = new_conversation(api, space_id, key="c")
        assert send(api, space_id, conversation_id, "First question", key="c").status_code == 200
        refused_send = send(api, space_id, conversation_id, "Second question", key="c")
    assert refused_send.status_code == 429 and refused_send.json() == {"error": "daily_limit_reached"}
    assert world.count(Message) == 2
    with world.factory() as session:
        rows = session.scalars(select(AccountUsageDaily)).all()
        assert [(row.user_id, row.successful_chats) for row in rows] == [(world.users["c"], 1)]


def test_the_allowlist_default_is_unchanged_for_the_same_accounts(tmp_path):
    w = make_world(tmp_path)
    try:
        with client(build_app(w)) as api:
            assert api.get("/api/spaces", headers=headers("a")).status_code == 200
            assert api.get("/api/spaces", headers=headers("c")).status_code == 404
            assert api.get("/api/spaces", headers=headers("d")).status_code == 403
    finally:
        w.engine.dispose()


# --- startup ---------------------------------------------------------------------------------------


def test_enabled_with_verified_access_starts_without_touching_the_database():
    facts = started({**FULL, "KALILLAC_SPACES_ACCESS": "verified", "KALILLAC_SPACES_BETA_ACCOUNT_IDS": ""})
    assert facts["spaces_paths"] and facts["engine"] is False and facts["outbound"] == 0
    assert facts["probe"] == [401, "application/json"]


def test_a_mistyped_access_mode_refuses_startup_without_echoing_it():
    stderr = refused({**FULL, "KALILLAC_SPACES_ACCESS": "everyone-please"})
    assert "KALILLAC_SPACES_ACCESS must be allowlist or verified." in stderr
    assert "everyone-please" not in stderr


def test_the_access_mode_is_ignored_while_spaces_is_off():
    facts = started({**FULL, "KALILLAC_SPACES_ENABLED": "false", "KALILLAC_SPACES_ACCESS": "everyone-please"})
    assert facts["spaces_paths"] == [] and facts["imported"] == []


def test_gates_keep_their_order_for_a_newly_admitted_account(open_api, world):  # noqa: F811
    hostile = {"origin": "https://evil.example", "Content-Type": "text/plain"}
    for key, status, code in (
        (None, 401, "not_authenticated"),
        ("d", 403, "email_verification_required"),      # admitted by mode, email not verified
        ("c", 403, "origin_rejected"),                  # admitted by mode: the origin check is next
    ):
        response = open_api.post("/api/spaces", content=b"not json", headers={**headers(key, origin=None), **hostile})
        assert (response.status_code, response.json()) == (status, {"error": code}), key
    assert world.count(Space) == 0

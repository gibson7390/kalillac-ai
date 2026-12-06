"""Phase 4C.2 account personalization on disposable PostgreSQL 16: migration 0028 on representative synthetic
accounts, its grants and the V1 catalog, and the profile routes in V1 account-security mode through real HTTP
(V1-01's read path and authorization as the runtime role R, the authorities as S), including the email-first
registration authority, ended and restricted sessions, two accounts, and concurrency.

The fixture is test_v1_login_postgres's world (the head, V1 prepared). Every account, password and name is
synthetic."""
from __future__ import annotations

import hashlib
import threading
import uuid

import pytest
from alembic import command
from sqlalchemy import text

from kalillac_accounts import v1_schema
from kalillac_accounts.profile_names import validate_display_name
from kalillac_accounts.registration_authority import RegistrationAuthority
from test_account_migration import _config
from test_v1_login_postgres import (COOKIE, STORED, customer, http, login, operator_request, signed_in,  # noqa: F401
                                    world)
from test_v1_revocation_postgres import admin_sql
from test_v1_session_end_postgres import head_world

# The head is 0029 since Phase 4C.3 (preference columns on this same table): upgrading from 0027 to it still names
# every account, and rolling back below 0028 still discards every name.
BEFORE, HEAD = "0027_space_files", "0029_account_preferences"
# The release head the shared worlds migrate to, and the (empty) tables its commercial revisions 0030-0032 add:
# rolling back below 0028 from it also removes those, and nothing else besides the names.
RELEASE_HEAD = "0039_billing_closure_guard"
LATER_TABLES = frozenset({"admin_audit_events", "finance_account_buckets", "finance_spending_holds",
                          "support_request_notes", "support_requests"})
# The columns those revisions add to existing tables. Removing them discards data only where they hold some, so
# the rollback test requires every one to be NULL first and compares every other column of every row (L: 0034's
# two were missing from the projection, hosted run 47587973905).
LATER_COLUMNS = {
    "account_billing": ("checkout_reference", "closure_operation_id", "closure_backend_pid", "closure_proof_id",
                        "checkout_session_deadline", "checkout_escalation"),        # 0030, then 0034
    "finance_reservations": ("account_id",),                                      # 0031
}
LATER_BILLING_COLUMNS = LATER_COLUMNS["account_billing"]
OTHER_ROLES = ("registration", "service", "executor", "operator")
RIGHTS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def cookie(token):
    return {"Cookie": f"{COOKIE}={token}"}


def migrate(w, target, direction="upgrade"):
    with w.migration.begin() as c:
        getattr(command, direction)(_config(connection=c), target)


def version(w):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT version_num FROM kalillac.alembic_version"))


def tables(w, *, before_commercial_billing=False):
    """Every kalillac table but the profiles and the version: (row count, digest of every row's every column, by
    name). before_commercial_billing: without the columns LATER_COLUMNS lists, as the rollback leaves them."""
    with w.admin_engine.connect() as c:
        names = [r[0] for r in c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='kalillac' ORDER BY 1"))]
        rows = {}
        for table in names:
            if table in ("account_profiles", "alembic_version"):
                continue
            later = list(LATER_COLUMNS.get(table, ())) if before_commercial_billing else []
            value = "(to_jsonb(x) - CAST(:later AS text[]))::text"
            rows[table] = tuple(c.execute(text(f"""
                SELECT count(*), md5(coalesce(string_agg({value}, '|' ORDER BY {value}), ''))
                FROM kalillac."{table}" x
            """), {"later": later}).one())
        return rows


def later_values(w):
    """{table.column: rows holding a value} for every column LATER_COLUMNS lists."""
    with w.admin_engine.connect() as c:
        return {f"{table}.{column}":
                c.scalar(text(f'SELECT count(*) FROM kalillac."{table}" WHERE "{column}" IS NOT NULL'))
                for table, columns in LATER_COLUMNS.items() for column in columns}


def columns(w):
    with w.admin_engine.connect() as c:
        return set(c.execute(text("SELECT table_name, column_name FROM information_schema.columns"
                                  " WHERE table_schema = 'kalillac'")).tuples())


def differing(now, expected):
    """The tables whose rows differ (names only: the digests carry no data)."""
    return sorted(name for name in set(now) | set(expected) if now.get(name) != expected.get(name))


def billing_confirmation_columns(w):
    with w.admin_engine.connect() as connection:
        return set(connection.scalars(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'kalillac' AND table_name = 'account_billing'
              AND column_name = ANY(CAST(:later_columns AS text[]))
        """), {"later_columns": list(LATER_BILLING_COLUMNS)}))


def profiles(w):
    with w.admin_engine.connect() as c:
        if not c.scalar(text("SELECT to_regclass('kalillac.account_profiles') IS NOT NULL")):
            return None
        return dict(c.execute(text("SELECT user_id, display_name FROM kalillac.account_profiles")).all())


def users(w):
    with w.admin_engine.connect() as c:
        return [r[0] for r in c.execute(text("SELECT id FROM kalillac.users ORDER BY id"))]


def me(w, token):
    with http(w) as client:
        return client.get("/api/account/me", headers=cookie(token))


def put(w, token, name, **kwargs):
    with http(w) as client:
        return client.put("/api/account/profile" + kwargs.get("query", ""), headers=cookie(token),
                          json={"display_name": name})


def seed(w):
    """Synthetic accounts in every lifecycle state, with sessions, plans, billing, usage and saved Spaces."""
    free, free_email = customer(w)
    signed_in(w, free_email), signed_in(w, free_email)                   # Two live sessions.
    paid, _ = customer(w)
    admin_sql(w, "UPDATE kalillac.account_entitlements SET tier='paid', source='billing' WHERE user_id=:u", u=paid)
    admin_sql(w, "INSERT INTO kalillac.account_billing(user_id, stripe_customer_id, subscription_status)"
                 " VALUES (:u, 'cus_synthetic4c2', 'active')", u=paid)
    unverified = uuid.uuid4()
    admin_sql(w, "INSERT INTO kalillac.users(id,email,password_hash,is_active) VALUES (:i,:e,:h,true)",
              i=unverified, e=f"unverified-{unverified.hex[:8]}@example.test", h=STORED)
    inactive, _ = customer(w)
    admin_sql(w, "UPDATE kalillac.users SET is_active=false WHERE id=:u", u=inactive)
    quarantined, _ = customer(w)
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["operator"])
        assert c.execute(text("SELECT outcome FROM kalillac.v1_quarantine(:o,:u)"),
                         {"o": uuid.uuid4(), "u": quarantined}).scalar() == "quarantined"
    deleting, deleting_email = customer(w)
    signed_in(w, deleting_email)
    assert operator_request(w, deleting) == ("requested", False)
    admin_sql(w, "INSERT INTO kalillac.account_usage_daily(user_id, usage_date, successful_chats, request_chars,"
                 " response_chars) VALUES (:u, current_date, 3, 120, 900)", u=free)
    space, conversation = uuid.uuid4(), uuid.uuid4()
    admin_sql(w, "INSERT INTO kalillac.spaces(id, user_id, name) VALUES (:s, :u, 'Synthetic Space')", s=space, u=paid)
    admin_sql(w, "INSERT INTO kalillac.conversations(id, space_id, user_id, title, message_count)"
                 " VALUES (:c, :s, :u, 'Synthetic conversation', 2)", c=conversation, s=space, u=paid)
    admin_sql(w, "INSERT INTO kalillac.messages(id, conversation_id, user_id, seq, role, content, client_request_id)"
                 " VALUES (:m, :c, :u, 1, 'user', 'A synthetic question', :r)",
              m=uuid.uuid4(), c=conversation, u=paid, r=uuid.uuid4())
    admin_sql(w, "INSERT INTO kalillac.messages(id, conversation_id, user_id, seq, role, content)"
                 " VALUES (:m, :c, :u, 2, 'assistant', 'A synthetic answer')", m=uuid.uuid4(), c=conversation, u=paid)
    return {"free": free, "paid": paid, "unverified": unverified, "inactive": inactive, "quarantined": quarantined,
            "deleting": deleting}


# --- the migration --------------------------------------------------------------------------------------------

def test_the_migration_names_every_existing_account_and_changes_nothing_else(world):
    w = world
    migrate(w, BEFORE, "downgrade")
    assert version(w) == BEFORE and profiles(w) is None
    accounts = seed(w)
    before = tables(w)
    assert before["users"][0] == 6 and before["account_sessions"][0] == 3 and before["messages"][0] == 2

    migrate(w, HEAD)
    assert version(w) == HEAD
    assert tables(w) == before                                   # Every other row, every column, unchanged.
    named = profiles(w)
    assert set(named) == set(users(w))                           # Every account, in every lifecycle state.
    for name in named.values():
        assert validate_display_name(name) == (name, None)

    # Nothing was reactivated: the restricted accounts still cannot sign in, the deleting one's session is dead.
    with http(w) as client:
        for key in ("inactive", "quarantined", "deleting", "unverified"):
            with w.admin_engine.connect() as c:
                email = c.scalar(text("SELECT email FROM kalillac.users WHERE id=:u"), {"u": accounts[key]})
            assert login(client, email).status_code == 401, key


def test_the_rollback_discards_every_name_and_nothing_else(world):
    w = world
    accounts = seed(w)
    with w.admin_engine.connect() as c:
        email = c.scalar(text("SELECT email FROM kalillac.users WHERE id=:u"), {"u": accounts["free"]})
    token = signed_in(w, email)
    assert put(w, token, "Chosen By Me").status_code == 200
    before = tables(w)
    assert all(before[name][0] == 0 for name in LATER_TABLES)
    assert billing_confirmation_columns(w) == set(LATER_BILLING_COLUMNS)
    assert {name: rows for name, rows in later_values(w).items() if rows} == {}  # The columns that go hold nothing.
    below = {name: value for name, value in tables(w, before_commercial_billing=True).items()
             if name not in LATER_TABLES}
    head_columns = columns(w)
    migrate(w, BEFORE, "downgrade")
    assert billing_confirmation_columns(w) == set()
    gone = {(table, column) for table, column in head_columns if table in LATER_TABLES | {"account_profiles"}}
    assert head_columns - columns(w) == gone | {(t, c) for t, cs in LATER_COLUMNS.items() for c in cs}
    assert columns(w) <= head_columns
    assert profiles(w) is None
    assert differing(tables(w), below) == []                     # Only the names (and the empty later tables) went.
    assert me(w, token).status_code == 200                       # The account works; it greets without a name.
    assert me(w, token).json()["user"]["display_name"] is None
    refused = put(w, token, "While Rolled Back")                 # And a save is refused, changing nothing.
    assert (refused.status_code, refused.json()) == (503, {"error": "account_unavailable"})
    assert differing(tables(w), below) == []
    migrate(w, RELEASE_HEAD)
    assert billing_confirmation_columns(w) == set(LATER_BILLING_COLUMNS)
    renamed = profiles(w)
    assert set(renamed) == set(users(w)) and renamed[accounts["free"]] != "Chosen By Me"
    assert differing(tables(w), before) == []


def test_only_the_runtime_role_may_read_and_write_profiles(world):
    w = world
    with w.admin_engine.connect() as c:
        def held(role):
            return {r for r in RIGHTS if c.scalar(text("SELECT has_table_privilege(:r, 'kalillac.account_profiles', :p)"),
                                                  {"r": w.names[role], "p": r})}
        assert held("app") == {"SELECT", "INSERT", "UPDATE"}
        for role in OTHER_ROLES:
            assert held(role) == set(), role
        assert not c.scalar(text("SELECT count(*) FROM pg_trigger t WHERE t.tgrelid='kalillac.account_profiles'::regclass"
                                 " AND NOT t.tgisinternal"))
        assert c.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname="
                             "'fk_account_profiles_user_id_users'")) == \
            "FOREIGN KEY (user_id) REFERENCES kalillac.users(id) ON DELETE CASCADE"
        assert c.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname="
                             "'ck_account_profiles_display_name_length'")) == \
            "CHECK (((length((display_name)::text) >= 1) AND (length((display_name)::text) <= 32)))"


def test_the_v1_catalog_and_the_registration_roles_exact_privileges_still_accept_the_head(monkeypatch):
    """The plain head world (S without a login, as prepared): the V1 classifier (no new trigger or function,
    exact grants) and the registration role's exact privileges accept 0028."""
    from kalillac_accounts.registration_startup import effective_privileges
    with head_world(monkeypatch) as w:
        assert version(w) == RELEASE_HEAD
        with w.owner_factory() as session, session.begin():
            assert v1_schema.classify(session) == v1_schema.PREPARED
        with w.owner_factory() as session, session.begin():
            assert effective_privileges(session, w.names["registration"], w.names["app"], w.names["owner"]) == "legacy"


def test_the_database_refuses_an_empty_or_overlong_name_and_cascades_with_its_account(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert me(w, token).status_code == 200
    for bad in ("", "x" * 33):
        with pytest.raises(Exception):
            admin_sql(w, "UPDATE kalillac.account_profiles SET display_name=:n WHERE user_id=:u", n=bad, u=user)
    admin_sql(w, "DELETE FROM kalillac.users WHERE id=:u", u=user)    # The account's own erasure, when it comes.
    assert user not in (profiles(w) or {})


# --- V1 routes --------------------------------------------------------------------------------------------------

def test_an_email_first_account_is_named_at_its_first_sign_in_and_keeps_the_name(world):
    w = world
    registration = RegistrationAuthority(w.factory, w.ring, w.gateway, "https://registration.invalid/account/create/confirm",
                                         role=w.names["registration"], production=False, limits=w.limits,
                                         markers=w.markers, monotonic=lambda: w.mono[0])
    email = f"first-{uuid.uuid4().hex[:10]}@example.test"
    registration.issue_after_response(email)
    registration.confirm_after_hash(registration.prevalidate(w.token()), STORED)
    with w.admin_engine.connect() as c:
        user = c.scalar(text("SELECT id FROM kalillac.users WHERE email=:e"), {"e": email})
    assert user is not None and user not in profiles(w)            # The authority wrote identity only.
    token = signed_in(w, email)
    assert user in profiles(w)                                     # Named by the sign-in, before any read.
    answer = me(w, token)
    assert answer.status_code == 200
    name = answer.json()["user"]["display_name"]
    assert validate_display_name(name) == (name, None) and profiles(w)[user] == name
    assert email.split("@")[0] not in name.lower()
    again = signed_in(w, email)
    for t in (token, again, again):
        assert me(w, t).json()["user"]["display_name"] == name
    assert list(profiles(w)).count(user) == 1


def test_a_v1_account_saves_its_name_and_nothing_else_changes(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert me(w, token).status_code == 200
    before = tables(w)
    response = put(w, token, "  Ana   María ")
    assert (response.status_code, response.json()) == (200, {"profile": {"display_name": "Ana María"}})
    assert profiles(w)[user] == "Ana María" and me(w, token).json()["user"]["display_name"] == "Ana María"
    assert tables(w) == before                                    # No account, session or plan row changed.
    with http(w) as client:
        suggestion = client.get("/api/account/profile/suggestion", headers=cookie(token))
    assert suggestion.status_code == 200
    assert validate_display_name(suggestion.json()["suggestion"])[1] is None
    assert suggestion.json()["suggestion"] != "Ana María" and profiles(w)[user] == "Ana María"


def test_an_ended_or_restricted_session_can_neither_see_nor_change_a_name(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert put(w, token, "Original Name").status_code == 200
    with http(w) as client:
        assert client.post("/api/account/logout", headers=cookie(token)).status_code == 200
    response = put(w, token, "After Sign Out")
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})

    token = signed_in(w, email)
    with w.admin_engine.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["operator"])
        assert c.execute(text("SELECT outcome FROM kalillac.v1_quarantine(:o,:u)"),
                         {"o": uuid.uuid4(), "u": user}).scalar() == "quarantined"
    response = put(w, token, "While Quarantined")                  # Quarantine ends every session.
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    with http(w) as client:
        assert client.get("/api/account/profile/suggestion", headers=cookie(token)).status_code == 401
        assert login(client, email).status_code == 401              # And no new one can begin.

    other, other_email = customer(w)
    live = signed_in(w, other_email)
    assert put(w, live, "Before Deletion").status_code == 200
    assert operator_request(w, other) == ("requested", False)
    assert put(w, live, "After Deletion").status_code == 401
    assert me(w, live).status_code == 401
    assert profiles(w)[user] == "Original Name" and profiles(w)[other] == "Before Deletion"


def test_one_account_can_never_change_or_see_another_accounts_name(world):
    w = world
    first, first_email = customer(w)
    second, second_email = customer(w)
    a, b = signed_in(w, first_email), signed_in(w, second_email)
    first_name = me(w, a).json()["user"]["display_name"]
    assert put(w, b, "Second Only", query=f"?user_id={first}").status_code == 200
    assert profiles(w)[first] == first_name and profiles(w)[second] == "Second Only"
    seen = me(w, b).json()["user"]
    assert (seen["id"], seen["display_name"]) == (str(second), "Second Only")
    assert me(w, a).json()["user"]["display_name"] == first_name


def _together(count, work):
    barrier, results = threading.Barrier(count), [None] * count

    def run(i):
        barrier.wait()
        results[i] = work(i)
    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results


def test_reading_the_account_never_writes_even_without_a_name(world):
    """GET /me is one authorized read in V1 (V1-01's contract): an account without a name is answered with
    display_name null, concurrently or not, and nothing is inserted."""
    w = world
    user, email = customer(w)
    tokens = [signed_in(w, email) for _ in range(3)]
    admin_sql(w, "DELETE FROM kalillac.account_profiles WHERE user_id=:u", u=user)
    answers = _together(6, lambda i: me(w, tokens[i % 3]))
    assert [a.status_code for a in answers] == [200] * 6
    assert {a.json()["user"]["display_name"] for a in answers} == {None}
    assert user not in profiles(w)


def test_concurrent_sign_ins_assign_exactly_one_name(world):
    """Eight sessions of one account, each naming it at once: exactly one name is stored, and every session
    reads that name."""
    from kalillac_accounts.profile import ProfileAccess
    w = world
    user, email = customer(w)
    tokens = [signed_in(w, email) for _ in range(8)]
    admin_sql(w, "DELETE FROM kalillac.account_profiles WHERE user_id=:u", u=user)
    access = ProfileAccess(lambda: w.runtime_factory, w.security)
    _together(8, lambda i: access.assign_at_sign_in(hashlib.sha256(tokens[i].encode()).hexdigest()))
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_profiles WHERE user_id=:u"), {"u": user}) == 1
    stored = profiles(w)[user]
    assert validate_display_name(stored) == (stored, None)
    assert {me(w, t).json()["user"]["display_name"] for t in tokens} == {stored}


def test_concurrent_saves_leave_exactly_one_of_them(world):
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert me(w, token).status_code == 200
    names = [f"Concurrent {i}" for i in range(8)]
    answers = _together(8, lambda i: put(w, token, names[i]))
    assert [a.status_code for a in answers] == [200] * 8
    assert profiles(w)[user] in names
    assert me(w, token).json()["user"]["display_name"] == profiles(w)[user]
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_profiles WHERE user_id=:u"), {"u": user}) == 1


def test_a_save_racing_sign_out_everywhere_never_commits_after_it(world):
    """The save's authorization locks the account row, as revoking every session does: either the save
    committed first (and is kept) or it sees the ended session and refuses. It never writes afterwards."""
    w = world
    user, email = customer(w)
    token = signed_in(w, email)
    assert put(w, token, "Before The Race").status_code == 200

    def work(i):
        if i == 0:
            with http(w) as client:
                return client.post("/api/account/sessions/revoke-all", headers=cookie(token), json={}).status_code
        return put(w, token, f"Racing {i}").status_code
    results = _together(4, work)
    assert results[0] == 200 and set(results[1:]) <= {200, 401}
    final = profiles(w)[user]
    assert put(w, token, "After The Race").status_code == 401 and profiles(w)[user] == final

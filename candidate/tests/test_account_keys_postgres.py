"""Stage S4 on real disposable PostgreSQL 16: migrations 0030 and 0031 as the database enforces them.

The schema and its guards, effective privileges, the first key (ND-4), generation fencing (ND-8), and the service
gate's place in the lock order with the real V1 authorities. Every statement runs as the role that would run it:
the runtime login R, the key-maintenance role K (through the operator's owner->K SET edge), the V1 service login S
(through the real authority) or the disposable superuser standing in for a closure. The wrapped key bytes here are
opaque synthetic values: the database stores and fences them and never looks inside (the cryptographic side is
test_account_keys_service_postgres). Every account is synthetic.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import threading
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from kalillac_accounts import v1_schema
from kalillac_keys import schema as key_schema
from test_account_profiles_postgres import migrate, version
from test_v1_login_postgres import (COOKIE, customer, customer_request, http, login, me, operator_request, rows,  # noqa: F401
                                    signed_in, world)
from test_v1_revocation_postgres import admin_sql, set_user
from test_v1_session_end_postgres import head_world

HEAD, KEYS, BEFORE = "0031_v1_service_gate", "0030_service_gate_key_state", "0029_account_preferences"
VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
KEY_TABLES = key_schema.KEY_TABLES
ENSURE = "SELECT * FROM kalillac.ensure_account_key(:u, :k, :e, :n, :w)"
CREATE = "SELECT * FROM kalillac.create_account_key(:r, :u, :v, :reason, :k, :e, :n, :w)"
SWITCH = "SELECT * FROM kalillac.switch_write_version(:r, :u, :g, :f, :t)"
CHECK = "SELECT * FROM kalillac.ensure_account_key(:u, NULL, NULL, NULL, NULL)"
REWRAP = "SELECT * FROM kalillac.rewrap_account_key(:u, :v, :x, :k, :e, :n, :w)"
RETIRE = "SELECT * FROM kalillac.retire_account_key(:u, :v)"


def _migration(name):
    spec = importlib.util.spec_from_file_location("s4_test_" + name[:4], VERSIONS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sqlstate(error):
    return getattr(error.orig, "sqlstate", None)


def refused(connection, statement, **parameters):
    """The SQLSTATE a statement is refused with, in its own savepoint; None when it is accepted."""
    try:
        with connection.begin_nested():
            connection.execute(text(statement), parameters)
    except DBAPIError as error:
        return sqlstate(error)
    return None


def as_maintenance(w):
    """A connection acting as K, exactly as an operator tool reaches it: migration login -> owner -> K, SET only."""
    connection = w.migration.connect()
    connection.exec_driver_sql("SET ROLE " + w.names["owner"])
    connection.exec_driver_sql("SET ROLE " + w.names["maintenance"])
    connection.commit()
    return connection


def material(seed=None):
    seed = os.urandom(8) if seed is None else seed
    return {"e": hashlib.sha256(b"e" + seed).digest()[:16], "n": hashlib.sha256(b"n" + seed).digest()[:12],
            "w": hashlib.sha256(b"w" + seed).digest() + hashlib.sha256(b"x" + seed).digest()[:16]}


def register(c, kek):
    return c.execute(text("SELECT * FROM kalillac.register_key_version(:k, :c, :p)"),
                     {"k": kek, "c": hashlib.sha256(kek.encode()).digest()[:16], "p": uuid.uuid4()}).scalar_one()


def deployment(w, kek="kek-v1"):
    """The synthetic deployment row and one active KEK version, registered as K."""
    with as_maintenance(w) as c:
        assert c.execute(text("SELECT * FROM kalillac.initialize_content_deployment(:d)"),
                         {"d": uuid.uuid4()}).scalar_one() == "initialized"
        assert register(c, kek) == "registered"
        c.commit()


def ensure(w, user, kek="kek-v1", m=None, connection=None):
    """ensure_account_key as the runtime login, committed (or inside the caller's open connection)."""
    parameters = {"u": user, "k": kek, **(material() if m is None else m)}
    if connection is not None:
        return tuple(connection.execute(text(ENSURE), parameters).one())
    with w.runtime_engine.begin() as c:
        return tuple(c.execute(text(ENSURE), parameters).one())


def key_rows(w, user):
    with w.admin_engine.connect() as c:
        state = [tuple(r) for r in c.execute(text("SELECT write_dek_version, key_state_generation FROM"
                                                  " kalillac.account_key_state WHERE user_id=:u"), {"u": user})]
        keys = [tuple(r) for r in c.execute(text("SELECT dek_version, state, kek_version, wrapped_dek FROM"
                                                 " kalillac.account_data_keys WHERE user_id=:u ORDER BY 1"), {"u": user})]
    return state, [(v, s, k, None if d is None else bytes(d)) for v, s, k, d in keys]


def waiting(w, fragment, seconds=20):
    """Block until some backend is waiting for a lock inside a statement containing `fragment`."""
    deadline = time.monotonic() + seconds
    with w.admin_engine.connect() as c:
        while time.monotonic() < deadline:
            if c.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                             " AND query LIKE :q AND pid <> pg_backend_pid()"), {"q": f"%{fragment}%"}):
                return
            c.rollback()
            time.sleep(0.02)
    pytest.fail(f"{fragment} never waited for a lock")


@pytest.fixture
def plain(monkeypatch):
    """The head exactly as the migrations leave it (V1 prepared, no login for the service role): what the exact
    catalog classifier accepts. The `world` fixture additionally gives the V1 service role its login."""
    with head_world(monkeypatch) as w:
        yield w


# --- the migrations ---------------------------------------------------------------------------------------------------

def test_the_head_installs_the_reviewed_inventory_and_every_startup_check_accepts_it(plain):
    w = plain
    keys, gate = _migration("0030_service_gate_and_key_state.py"), _migration("0031_v1_service_gate_admission.py")
    assert version(w) == HEAD
    # The pins the application checks at startup are the migrations' own bodies.
    assert key_schema.FUNCTIONS == {keys.signature(n).replace(", ", ","): keys.source_sha256(n) for n in keys.FUNCTIONS}
    assert key_schema.GUARD_FUNCTIONS == {n: hashlib.sha256(b.encode()).hexdigest() for n, b in keys.GUARD_FUNCTIONS.items()}
    assert v1_schema.GATED_SOURCE_SHA256 == gate.GATED_SHA256 and set(gate.REVIEWED) == set(gate.GATED_SHA256)
    for name in gate.REVIEWED:
        # Each gated body is its reviewed body plus exactly the one gate statement, first; the two deletion requests
        # also record their durable outcome (F1): one block of two INSERTs at one anchor, on the success path only.
        reviewed, gated = gate.reviewed_body(name), gate.gated_body(name)
        delta = gated.replace(gate.GATE_STATEMENT, "", 1)
        if name in gate.RECORDED:
            anchor, record = gate.RECORDED[name]
            assert delta.count(anchor + record) == 1 and record.count("INSERT INTO") == 2
            assert "account_deletion_outcomes" in record and "account_deletion_bindings" in record
            assert not any(word in record for word in ("UPDATE", "DELETE", "RETURN", "outcome :=", "RAISE"))
            assert delta.count(anchor + record + "  outcome := 'requested';") == 1
            delta = delta.replace(anchor + record, anchor, 1)
        assert delta == reviewed and gated.count("service_gate_shared") == 1
        assert gated.index("PERFORM kalillac.service_gate_shared();") < gated.index("outcome :=")
    with w.admin_engine.connect() as c:
        stored = {r[0]: hashlib.sha256(r[1].encode()).hexdigest() for r in c.execute(text(
            "SELECT p.oid::regprocedure::text, p.prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = 'kalillac'"))}
        assert {s: d for s, d in stored.items() if s in key_schema.FUNCTIONS} == key_schema.FUNCTIONS
        assert {n: stored[gate.REVIEWED[n][0]] for n in gate.REVIEWED} == gate.GATED_SHA256
        assert stored["kalillac.v1_credential(text)"] == v1_schema.CREDENTIAL_SOURCE_SHA256   # no lock: unchanged
        tables = {r[0] for r in c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'kalillac'"))}
        assert {"service_gate", *KEY_TABLES} <= tables
        assert c.scalar(text("SELECT count(*) FROM kalillac.service_gate")) == 1
        columns = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
            " WHERE table_schema = 'kalillac' AND table_name = 'account_key_state'"))}
        # ND-8: the generation counter is a bigint named key_state_generation; no column is named epoch.
        assert columns == {"user_id": ("uuid", "NO"), "write_dek_version": ("integer", "NO"),
                           "key_state_generation": ("bigint", "NO"), "updated_at": ("timestamp with time zone", "NO")}
    # The V1 classifier (exact catalog) and the key schema check, as the roles that run them at startup.
    with w.owner_factory() as session, session.begin():
        assert v1_schema.classify(session) == v1_schema.PREPARED
    with w.runtime_factory() as session, session.begin():
        key_schema.verify_key_schema(session, gated_executor=True)
    with w.runtime_factory() as session, session.begin():
        with pytest.raises(Exception):
            key_schema.verify_key_schema(session, gated_executor=False)


def test_each_step_down_is_exact_and_the_database_comes_back_up(plain):
    w = plain
    migrate(w, KEYS, "downgrade")
    with w.owner_factory() as session, session.begin():
        assert v1_schema.classify(session) == v1_schema.PREPARED          # keyed, not gated: still exact
    with w.runtime_factory() as session, session.begin():
        key_schema.verify_key_schema(session, gated_executor=False)
    with w.admin_engine.connect() as c:
        assert not c.scalar(text("SELECT has_function_privilege(:e, 'kalillac.service_gate_shared()', 'EXECUTE')"),
                            {"e": w.names["executor"]})
        assert hashlib.sha256(c.scalar(text("SELECT prosrc FROM pg_proc WHERE proname = 'v1_issue_session'")).encode()
                              ).hexdigest() == v1_schema.ISSUANCE_SOURCE_SHA256
    migrate(w, BEFORE, "downgrade")
    with w.admin_engine.connect() as c:
        assert not c.execute(text("SELECT 1 FROM pg_tables WHERE schemaname = 'kalillac' AND tablename = ANY(:t)"),
                             {"t": ["service_gate", *KEY_TABLES]}).all()
        assert not c.execute(text("SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
                                  " WHERE n.nspname = 'kalillac' AND p.proname = ANY(:f)"),
                             {"f": sorted(key_schema.FUNCTION_NAMES)}).all()
        # K holds nothing at all in this database again.
        assert not c.execute(text("SELECT 1 FROM pg_shdepend d WHERE d.refobjid = CAST(:k AS regrole) AND d.dbid ="
                                  " (SELECT oid FROM pg_database WHERE datname = current_database())"),
                             {"k": w.names["maintenance"]}).all()
    with w.owner_factory() as session, session.begin():
        assert v1_schema.classify(session) == v1_schema.PREPARED          # 0029's catalog, exactly as before
    migrate(w, HEAD)
    assert version(w) == HEAD
    with w.owner_factory() as session, session.begin():
        assert v1_schema.classify(session) == v1_schema.PREPARED


def test_the_current_session_reader_decides_the_gate_once_and_never_reads_a_changed_catalog_ungated(plain):
    """F2: the checked current-session reader decides once, from the catalog it qualified, whether the gate is
    required. Required: taken on every read, and a missing gate fails the read. Not required (a catalog below 0030):
    the gate must stay absent, so a catalog that gains the gate under a running process is refused, never read
    ungated."""
    from kalillac_accounts.v1_security import V1AccountSecurity, V1SecurityUnavailable
    w = plain
    factory = lambda: w.runtime_factory  # noqa: E731
    at_head = V1AccountSecurity(factory)
    at_head.validate()
    assert at_head.gated is True
    migrate(w, BEFORE, "downgrade")
    below = V1AccountSecurity(factory)
    below.validate()
    assert below.gated is False
    with pytest.raises(DBAPIError) as failed:
        at_head.validate()                                   # the gate it requires is gone: the read fails
    assert failed.value.orig.sqlstate == "42883"
    migrate(w, HEAD)
    with pytest.raises(V1SecurityUnavailable):
        below.validate()
        pytest.fail("S4-UNGATED-REFUSED")
    at_head.validate()
    assert (at_head.gated, below.gated) == (True, False)     # never re-decided from what a request found


def test_the_downgrade_refuses_while_any_key_exists(plain):
    w = plain
    deployment(w)
    with pytest.raises(RuntimeError, match="S4_KEY_STATE_DOWNGRADE_REFUSED"):
        migrate(w, BEFORE, "downgrade")
    assert version(w) == HEAD                                             # one transaction: nothing stepped down


def test_the_migration_refuses_a_key_maintenance_role_that_is_not_exactly_as_provisioned(plain):
    w = plain
    migrate(w, BEFORE, "downgrade")
    k, owner = w.names["maintenance"], w.names["owner"]
    wrong = {"login": (f"ALTER ROLE {k} LOGIN", f"ALTER ROLE {k} NOLOGIN"),
             "inherit": (f"ALTER ROLE {k} INHERIT", f"ALTER ROLE {k} NOINHERIT"),
             "edge-missing": (f"REVOKE {k} FROM {owner}", f"GRANT {k} TO {owner} WITH INHERIT FALSE, SET TRUE"),
             "edge-inherit": (f"GRANT {k} TO {owner} WITH INHERIT TRUE", f"GRANT {k} TO {owner} WITH INHERIT FALSE"),
             "edge-admin": (f"GRANT {k} TO {owner} WITH ADMIN OPTION", f"GRANT {k} TO {owner} WITH ADMIN FALSE"),
             "extra-member": (f"GRANT {k} TO {w.names['app']}", f"REVOKE {k} FROM {w.names['app']}")}
    for name, (break_it, mend_it) in wrong.items():
        admin_sql(w, break_it)
        with pytest.raises(DBAPIError, match="S4_KEY_STATE_PREREQUISITE_INVALID"):
            migrate(w, HEAD)
        admin_sql(w, mend_it)
        assert version(w) == BEFORE, name
    migrate(w, HEAD)
    assert version(w) == HEAD


# --- constraints and guards: the database refuses, whoever asks ----------------------------------------------------------

def test_the_constraints_refuse_every_malformed_row(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    other, _ = customer(w)
    m = material()
    key = ("INSERT INTO kalillac.account_data_keys(user_id,dek_version,state,kek_version,wrap_epoch,wrap_nonce,wrapped_dek)"
           " VALUES (:u,:v,:s,:k,:e,:n,:w)")
    good = {"u": user, "v": 1, "s": "writable", "k": "kek-v1", **m}
    with w.admin_engine.connect() as c:
        for change, expected in (({"v": 0}, "23514"), ({"s": "active"}, "23514"), ({"k": "kek-v9"}, "23503"),
                                 ({"e": m["e"][:15]}, "23514"), ({"n": m["n"] + b"x"}, "23514"),
                                 ({"w": m["w"][:47]}, "23514"), ({"w": None}, "23514"), ({"n": None}, "23514"),
                                 ({"e": None}, "23514"), ({"k": None}, "23514"),
                                 ({"s": "retired"}, "23514"),                     # retired but holding material
                                 ({"s": "readable", "k": None, "e": None, "n": None, "w": None}, "23514"),
                                 ({"u": uuid.uuid4()}, "23503")):
            assert refused(c, key, **{**good, **change}) == expected, change
        for statement, expected in (
                ("INSERT INTO kalillac.account_key_state(user_id,write_dek_version,key_state_generation) VALUES (:u,0,1)", "23514"),
                ("INSERT INTO kalillac.account_key_state(user_id,write_dek_version,key_state_generation) VALUES (:u,1,0)", "23514"),
                ("INSERT INTO kalillac.content_key_versions(kek_version,kcv,state,provisioning_id) VALUES"
                 " ('kek-1',decode(repeat('00',16),'hex'),'decrypt',gen_random_uuid())", "23514"),
                ("INSERT INTO kalillac.content_key_versions(kek_version,kcv,state,provisioning_id) VALUES"
                 " ('kek-v2',decode(repeat('00',15),'hex'),'decrypt',gen_random_uuid())", "23514"),
                ("INSERT INTO kalillac.content_key_versions(kek_version,kcv,state,provisioning_id) VALUES"
                 " ('kek-v2',decode(repeat('00',16),'hex'),'active',gen_random_uuid())", "23505"),   # a second active
                ("INSERT INTO kalillac.content_key_versions(kek_version,kcv,state,provisioning_id) VALUES"
                 " ('kek-v2',decode(repeat('00',16),'hex'),'retired',gen_random_uuid())", "23514"),  # no retired_at
                ("INSERT INTO kalillac.content_deployment(singleton,deployment_id) VALUES (false,gen_random_uuid())", "23514"),
                ("INSERT INTO kalillac.content_deployment(deployment_id) VALUES (gen_random_uuid())", "23505"),
                ("INSERT INTO kalillac.service_gate(id) VALUES (2)", "KL050"),
                ("INSERT INTO kalillac.account_key_rotations(rotation_id,user_id,from_version,to_version,reason,phase,"
                 "started_at,updated_at) VALUES (gen_random_uuid(),:u,1,3,'policy','created',now(),now())", "23514"),
                ("INSERT INTO kalillac.account_key_rotations(rotation_id,user_id,from_version,to_version,reason,phase,"
                 "started_at,updated_at) VALUES (gen_random_uuid(),:u,1,2,'because','created',now(),now())", "23514")):
            assert refused(c, statement, u=user) == expected, statement
    # Atomic or not at all: a key row without its generation row, or the reverse, cannot commit.
    state = "INSERT INTO kalillac.account_key_state(user_id,write_dek_version,key_state_generation) VALUES (:u,1,1)"
    for statements, expected in (((key,), "23503"), ((state,), "23503"),
                                 ((key.replace(":s", "'readable'"), state), "KL051")):   # the named key is not writable
        with pytest.raises(DBAPIError) as raised:
            with w.admin_engine.begin() as c:
                for statement in statements:
                    c.execute(text(statement), good)
        assert sqlstate(raised.value) == expected
    assert key_rows(w, user) == ([], [])
    # A second writable key for one account, and a key far ahead of the write version.
    assert ensure(w, user)[0] == "provisioned" and ensure(w, other)[0] == "provisioned"
    with w.admin_engine.connect() as c:
        assert refused(c, key, **{**good, "v": 2}) == "23505"
    with pytest.raises(DBAPIError) as raised:
        with w.admin_engine.begin() as c:
            c.execute(text(key.replace(":s", "'readable'")), {**good, "v": 3})
    assert sqlstate(raised.value) == "KL051"


def test_the_guards_refuse_every_change_but_the_reviewed_transitions(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user)[0] == "provisioned"
    m = material()
    with w.admin_engine.connect() as c:                     # even a superuser's statement fires the guards
        for statement in (
                "UPDATE kalillac.account_key_state SET key_state_generation = key_state_generation + 1 WHERE user_id=:u",
                "UPDATE kalillac.account_key_state SET write_dek_version = 2 WHERE user_id=:u",
                "UPDATE kalillac.account_key_state SET write_dek_version = 3, key_state_generation = 2 WHERE user_id=:u",
                "UPDATE kalillac.account_key_state SET key_state_generation = 1 WHERE user_id=:u",
                "UPDATE kalillac.account_key_state SET updated_at = now() WHERE user_id=:u",
                "DELETE FROM kalillac.account_key_state WHERE user_id=:u",
                "DELETE FROM kalillac.account_data_keys WHERE user_id=:u",
                "UPDATE kalillac.account_data_keys SET dek_version = 2 WHERE user_id=:u",
                "UPDATE kalillac.account_data_keys SET user_id = gen_random_uuid() WHERE user_id=:u",
                "UPDATE kalillac.account_data_keys SET created_at = now() WHERE user_id=:u",
                "UPDATE kalillac.account_data_keys SET state='retired', kek_version=NULL, wrap_epoch=NULL, wrap_nonce=NULL,"
                " wrapped_dek=NULL WHERE user_id=:u",                           # writable straight to retired
                "UPDATE kalillac.account_data_keys SET state='readable', wrapped_dek=:w WHERE user_id=:u",
                "UPDATE kalillac.account_data_keys SET wrapped_dek=:w, state_changed_at=now() WHERE user_id=:u",
                "UPDATE kalillac.content_deployment SET deployment_id = gen_random_uuid()",
                "DELETE FROM kalillac.content_deployment",
                "UPDATE kalillac.content_key_versions SET kcv = decode(repeat('11',16),'hex')",
                "UPDATE kalillac.content_key_versions SET state='retired', retired_at=now()",      # active -> retired
                "DELETE FROM kalillac.content_key_versions",
                "DELETE FROM kalillac.service_gate",
                *(f"TRUNCATE kalillac.{table} CASCADE" for table in ("service_gate", *KEY_TABLES))):
            assert refused(c, statement, u=user, w=m["w"]) == "KL050", statement
    assert key_rows(w, user)[0] == [(1, 1)]


# --- effective privileges ---------------------------------------------------------------------------------------------

def test_the_runtime_role_reads_and_calls_exactly_what_it_was_given(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user)[0] == "provisioned"
    m = material()
    with w.runtime_engine.connect() as c:
        for table in KEY_TABLES:
            assert refused(c, f"SELECT count(*) FROM kalillac.{table}") is None
        denied = [
            "SELECT * FROM kalillac.service_gate",
            "SELECT 1 FROM kalillac.service_gate FOR SHARE",
            # A locking read needs UPDATE on a column: the runtime role cannot hold the generation row.
            *(f"SELECT 1 FROM kalillac.account_key_state WHERE user_id=:u {mode}"
              for mode in ("FOR UPDATE", "FOR NO KEY UPDATE", "FOR SHARE", "FOR KEY SHARE")),
            "SELECT 1 FROM kalillac.account_data_keys WHERE user_id=:u FOR UPDATE",
            "UPDATE kalillac.account_key_state SET write_dek_version = 2, key_state_generation = 2 WHERE user_id=:u",
            "INSERT INTO kalillac.account_key_state(user_id,write_dek_version,key_state_generation) VALUES (:u,1,1)",
            "DELETE FROM kalillac.account_key_state WHERE user_id=:u",
            "UPDATE kalillac.account_data_keys SET wrapped_dek = :w WHERE user_id=:u",
            "INSERT INTO kalillac.account_data_keys(user_id,dek_version,state) VALUES (:u,2,'retired')",
            "DELETE FROM kalillac.account_data_keys WHERE user_id=:u",
            "INSERT INTO kalillac.content_key_versions(kek_version,kcv,state,provisioning_id) VALUES"
            " ('kek-v2',decode(repeat('00',16),'hex'),'decrypt',gen_random_uuid())",
            "UPDATE kalillac.content_key_versions SET state='decrypt'",
            "INSERT INTO kalillac.content_deployment(deployment_id) VALUES (gen_random_uuid())",
            "INSERT INTO kalillac.account_key_rotations(rotation_id,user_id,from_version,to_version,reason,phase,"
            "started_at,updated_at) VALUES (gen_random_uuid(),:u,1,2,'policy','created',now(),now())",
            "SELECT * FROM kalillac.switch_write_version(gen_random_uuid(), :u, 1, 1, 2)",
            "SELECT * FROM kalillac.create_account_key(gen_random_uuid(), :u, 2, 'policy', 'kek-v1', :e, :n, :w)",
            "SELECT * FROM kalillac.rewrap_account_key(:u, 1, 'kek-v1', 'kek-v1', :e, :n, :w)",
            "SELECT * FROM kalillac.retire_account_key(:u, 1)",
            "SELECT * FROM kalillac.initialize_content_deployment(gen_random_uuid())",
            "SELECT * FROM kalillac.register_key_version('kek-v2', decode(repeat('00',16),'hex'), gen_random_uuid())",
            *(f"ALTER TABLE kalillac.{table} DISABLE TRIGGER ALL" for table in ("account_key_state", "account_data_keys")),
            "DROP TRIGGER trg_account_key_state_guard ON kalillac.account_key_state",
            "SET session_replication_role = replica",
            "ALTER FUNCTION kalillac.ensure_account_key(uuid,text,bytea,bytea,bytea) RESET search_path",
            "CREATE FUNCTION kalillac.shadow() RETURNS void LANGUAGE sql AS 'SELECT 1'",
            "SET ROLE " + w.names["maintenance"]]
        for statement in denied:
            assert refused(c, statement, u=user, **m) == "42501", statement
        assert refused(c, "SELECT kalillac.service_gate_shared()") is None
    assert key_rows(w, user)[0] == [(1, 1)]


def test_no_other_role_holds_anything_and_k_is_reachable_only_through_the_owner(world):
    w = world
    names = w.names
    others = [names[n] for n in ("registration", "service", "operator", "executor")] + ["public"]
    signatures = sorted(key_schema.FUNCTIONS)
    with w.admin_engine.connect() as c:
        for role in others:
            for table in ("service_gate", *KEY_TABLES):
                for right in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    assert not c.scalar(text("SELECT has_table_privilege(:r, :t, :p)"),
                                        {"r": role, "t": "kalillac." + table, "p": right}), (role, table, right)
                for right in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                    assert not c.scalar(text("SELECT has_any_column_privilege(:r, :t, :p)"),
                                        {"r": role, "t": "kalillac." + table, "p": right})
            held = {s for s in signatures if c.scalar(text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"),
                                                      {"r": role, "f": s})}
            # The V1 executor holds exactly the gate; nobody else here holds any key function.
            assert held == ({key_schema.GATE} if role == names["executor"] else set()), role
        runtime_functions = {s for s in signatures if c.scalar(text(
            "SELECT has_function_privilege(:r, :f, 'EXECUTE')"), {"r": names["app"], "f": s})}
        assert runtime_functions == set(key_schema.RUNTIME_FUNCTIONS)
        k = names["maintenance"]
        assert tuple(c.execute(text("SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole, rolreplication,"
                                    " rolbypassrls FROM pg_roles WHERE rolname = :k"), {"k": k}).one()) == (False,) * 7
        assert [tuple(r) for r in c.execute(text(
            "SELECT pg_get_userbyid(roleid), pg_get_userbyid(member), admin_option, inherit_option, set_option"
            " FROM pg_auth_members WHERE pg_get_userbyid(roleid) = :k OR pg_get_userbyid(member) = :k"), {"k": k})] == [
            (k, names["owner"], False, False, True)]
        assert not c.scalar(text("SELECT has_schema_privilege(:k, 'kalillac', 'CREATE')"), {"k": k})
        # K's own rights are exactly what its functions use (nothing on sessions, nothing else on users).
        users = {(r[0], r[1]) for r in c.execute(text(
            "SELECT a.attname::text, x.privilege_type FROM pg_attribute a, aclexplode(a.attacl) x"
            " WHERE a.attrelid = 'kalillac.users'::regclass AND pg_get_userbyid(x.grantee) = :k"), {"k": k})}
        assert users == {("id", "SELECT"), ("is_active", "SELECT"), ("email_verified_at", "SELECT"),
                         ("quarantined_at", "SELECT"), ("deletion_requested_at", "SELECT"),
                         ("row_lock_anchor", "UPDATE")}
        assert not c.scalar(text("SELECT has_table_privilege(:k, 'kalillac.account_sessions', 'SELECT')"), {"k": k})
        assert not c.scalar(text("SELECT has_table_privilege(:k, 'kalillac.users', 'SELECT')"), {"k": k})
    for engine in (w.runtime_engine, w.engine):                   # neither application login can become K
        with engine.connect() as c:
            assert refused(c, "SET ROLE " + names["maintenance"]) == "42501"


# --- the first key (ND-4) ---------------------------------------------------------------------------------------------

def test_the_first_key_is_created_once_and_every_refusal_writes_nothing(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    first = material(b"first")
    assert ensure(w, user, m=first) == ("provisioned", 1, 1)
    assert key_rows(w, user) == ([(1, 1)], [(1, "writable", "kek-v1", first["w"])])
    # Idempotent: a repeat with other material reports the existing key and replaces nothing.
    assert ensure(w, user, m=material(b"second")) == ("exists", 1, 1)
    assert key_rows(w, user) == ([(1, 1)], [(1, "writable", "kek-v1", first["w"])])
    fresh, _ = customer(w)
    good = {"u": fresh, "k": "kek-v1", **material()}
    with w.runtime_engine.connect() as c:
        for change in ({"u": None}, {"k": None}, {"e": None}, {"n": None}, {"w": None}, {"e": good["e"][:15]},
                       {"n": good["n"] + b"x"}, {"w": good["w"][:47]}, {"w": good["w"] + b"x"}):
            assert tuple(c.execute(text(ENSURE), {**good, **change}).one()) == ("invalid", None, None), change
        assert tuple(c.execute(text(ENSURE), {**good, "u": uuid.uuid4()}).one()) == ("account_not_found", None, None)
        assert tuple(c.execute(text(ENSURE), {**good, "k": "kek-v7"}).one()) == ("kek_not_active", None, None)
        c.rollback()
        # Read Committed only: a stale snapshot must not decide an admission.
        for level in ("REPEATABLE READ", "SERIALIZABLE"):
            c.execute(text("SET TRANSACTION ISOLATION LEVEL " + level))
            with pytest.raises(DBAPIError) as raised:
                c.execute(text(ENSURE), good)
            assert sqlstate(raised.value) == "KL006"
            c.rollback()
    assert key_rows(w, fresh) == ([], [])
    # A key version that is no longer the active one is refused for new keys.
    with as_maintenance(w) as c:
        assert register(c, "kek-v2") == "registered"
        c.commit()
    assert ensure(w, fresh, kek="kek-v1")[0] == "kek_not_active"
    assert ensure(w, fresh, kek="kek-v2") == ("provisioned", 1, 1)


CONVERGENCE_ROUNDS = 120


def test_concurrent_callers_converge_on_one_key(world):
    """Eight callers at once, for one account after another: every caller gets an answer (one provisions, seven
    find its key), never an error. A writable key row is in two unique indexes, so the insert must let every
    unique index arbitrate; with one named, a loser that has passed the first check can fail on the other. That
    window is narrow, which is why the rounds are repeated and why the statement itself is also pinned here."""
    w = world
    deployment(w)
    body = _migration("0030_service_gate_and_key_state.py").FUNCTIONS["ensure_account_key"][2]
    first_key = body[body.index("INSERT INTO kalillac.account_data_keys"):]
    assert first_key[:first_key.index(";")].endswith("ON CONFLICT DO NOTHING")
    with w.admin_engine.connect() as c:
        unique = c.execute(text("SELECT count(*) FROM pg_index WHERE indrelid='kalillac.account_data_keys'::regclass"
                                " AND indisunique")).scalar_one()
    assert unique == 2                                  # the primary key and the one-writable-key index
    for round_number in range(CONVERGENCE_ROUNDS):
        user, _ = customer(w)
        candidates = [material(bytes([i])) for i in range(8)]
        barrier, results = threading.Barrier(8), [None] * 8

        def call(i):
            barrier.wait()
            try:
                results[i] = ensure(w, user, m=candidates[i])
            except DBAPIError as error:
                results[i] = ("error", sqlstate(error), None)
        threads = [threading.Thread(target=call, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        outcomes = sorted(r[0] for r in results)
        assert outcomes == ["exists"] * 7 + ["provisioned"], (round_number, results)
        assert {r[1:] for r in results} == {(1, 1)}
        winner = candidates[[r[0] for r in results].index("provisioned")]
        assert key_rows(w, user) == ([(1, 1)], [(1, "writable", "kek-v1", winner["w"])])


@pytest.mark.parametrize("first_ends", ["commit", "rollback"])
def test_an_interrupted_first_key_is_all_or_nothing_and_the_waiting_caller_resolves_it(world, first_ends):
    w = world
    deployment(w)
    user, _ = customer(w)
    a, b = material(b"a"), material(b"b")
    holder = w.runtime_engine.connect()
    result = {}
    try:
        assert ensure(w, user, m=a, connection=holder) == ("provisioned", 1, 1)       # not committed
        assert key_rows(w, user) == ([], [])                                           # invisible until COMMIT
        thread = threading.Thread(target=lambda: result.update(second=ensure(w, user, m=b)))
        thread.start()
        waiting(w, "ensure_account_key")                                               # on the first caller's key row
        getattr(holder, first_ends)()
        thread.join(60)
    finally:
        holder.close()
    if first_ends == "commit":
        assert result["second"] == ("exists", 1, 1)
        assert key_rows(w, user)[1] == [(1, "writable", "kek-v1", a["w"])]
    else:
        # The interrupted attempt left nothing; the waiting caller's key is the account's one key.
        assert result["second"] == ("provisioned", 1, 1)
        assert key_rows(w, user)[1] == [(1, "writable", "kek-v1", b["w"])]


@pytest.mark.parametrize("requester", ["operator", "customer"])
@pytest.mark.parametrize("first", ["request", "ensure"])
def test_a_pending_deletion_and_a_first_key_are_serialized_on_the_account(world, requester, first):
    w = world
    deployment(w)
    user, email = customer(w)
    proof = signed_in(w, email) if requester == "customer" else None
    results = {}

    def request():
        results["request"] = (operator_request(w, user)[0] if requester == "operator"
                              else customer_request(w, user, proof))

    def provision():
        results["ensure"] = ensure(w, user)
    threads = {"request": threading.Thread(target=request), "ensure": threading.Thread(target=provision)}
    functions = {"request": "v1_request_deletion" if requester == "operator" else "v1_request_own_deletion",
                 "ensure": "ensure_account_key"}
    holder = w.admin_engine.connect()
    try:
        holder.begin()
        holder.execute(text("SELECT 1 FROM kalillac.users WHERE id=:u FOR UPDATE"), {"u": user})
        for name in (first, "ensure" if first == "request" else "request"):
            threads[name].start()
            waiting(w, functions[name])
        holder.rollback()
    finally:
        holder.close()
    for thread in threads.values():
        thread.join(60)
    assert results["request"] == "requested"
    if first == "request":
        # Decided on the committed account state: nothing was provisioned for an account being deleted.
        assert results["ensure"] == ("deletion_pending", None, None) and key_rows(w, user) == ([], [])
    else:
        assert results["ensure"] == ("provisioned", 1, 1)
    # Afterwards the account is pending either way: no new key is ever provisioned for it.
    assert ensure(w, user) == ("deletion_pending", None, None)


# --- generation fencing (ND-8) ----------------------------------------------------------------------------------------

def rotation(user, version):
    """The rotation that creates `version` of `user`'s key (a stable identity, so a repeat is the same rotation)."""
    return uuid.uuid5(uuid.NAMESPACE_OID, f"s4-test-rotation:{user}:{version}")


def rotate(c, user, version, kek="kek-v1", reason="policy", rotation_id=None):
    return c.execute(text(CREATE), {"r": rotation_id or rotation(user, version), "u": user, "v": version,
                                    "reason": reason, "k": kek, **material()}).scalar_one()


def switch(c, user, generation, source, target, rotation_id=None):
    return tuple(c.execute(text(SWITCH), {"r": rotation_id or rotation(user, target), "u": user, "g": generation,
                                          "f": source, "t": target}).one())


def audit(w, user):
    """The account's rotation records: (from, to, phase, switched generation)."""
    with w.admin_engine.connect() as c:
        return [tuple(r) for r in c.execute(text(
            "SELECT from_version, to_version, phase, switched_generation FROM kalillac.account_key_rotations"
            " WHERE user_id = :u ORDER BY to_version"), {"u": user})]


def test_the_switch_is_a_compare_and_set_and_stale_callers_are_refused(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user) == ("provisioned", 1, 1)
    with as_maintenance(w) as c:
        # Only the next version can be created, once, by one rotation; a repeat of that rotation is reported.
        assert rotate(c, user, 3) == "stale_version" and rotate(c, user, 1) == "stale_version"
        assert rotate(c, user, 2) == "created" and rotate(c, user, 2) == "exists"
        assert rotate(c, user, 2, rotation_id=uuid.uuid4()) == "conflict"    # version 2 belongs to another rotation
        assert rotate(c, user, 2, reason="budget") == "conflict"              # the same rotation, other values
        assert rotate(c, uuid.uuid4(), 2) == "account_not_found"
        c.commit()
        assert switch(c, user, 2, 1, 2) == ("stale", None)        # a generation that is not the committed one
        assert switch(c, user, 1, 2, 3) == ("stale", None)        # a write version that is not the committed one
        assert switch(c, user, None, 1, 2) == ("invalid", None)
        c.commit()
        assert key_rows(w, user)[0] == [(1, 1)]
        with pytest.raises(DBAPIError) as raised:                 # the target is not the next version
            c.execute(text(SWITCH), {"r": rotation(user, 5), "u": user, "g": 1, "f": 1, "t": 5})
        assert sqlstate(raised.value) == "KL050"
        c.rollback()
        assert key_rows(w, user)[0] == [(1, 1)]                   # the whole switch rolled back
        assert switch(c, user, 1, 1, 2) == ("switched", 2)
        c.commit()
        state, keys = key_rows(w, user)
        assert state == [(2, 2)] and [(v, s) for v, s, _k, _d in keys] == [(1, "readable"), (2, "writable")]
        assert switch(c, user, 1, 1, 2) == ("stale", None)        # the same switch again: refused, nothing moves
        c.commit()
        # The next version does not exist yet: the switch is refused as a whole (KL053) and nothing moves.
        with pytest.raises(DBAPIError) as raised:
            c.execute(text(SWITCH), {"r": rotation(user, 3), "u": user, "g": 2, "f": 2, "t": 3})
        assert sqlstate(raised.value) == "KL053"
        c.rollback()
        assert key_rows(w, user)[0] == [(2, 2)]
        assert rotate(c, user, 2, rotation_id=uuid.uuid4()) == "stale_version" and rotate(c, user, 3) == "created"
        assert switch(c, user, 2, 2, 3) == ("switched", 3)
        c.commit()
    assert key_rows(w, user)[0] == [(3, 3)]
    assert ensure(w, user) == ("exists", 3, 3)                    # the first-key path never moves a generation
    # Every successful transition, and only those, is audited with exactly the generation it produced.
    assert audit(w, user) == [(1, 2, "switched", 2), (2, 3, "switched", 3)], "S4-SWITCH-AUDIT"


def test_concurrent_switches_have_exactly_one_winner(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user) == ("provisioned", 1, 1)
    with as_maintenance(w) as c:
        assert rotate(c, user, 2) == "created"
        c.commit()
    barrier, results = threading.Barrier(6), [None] * 6

    def call(i):
        with as_maintenance(w) as c:
            barrier.wait()
            results[i] = switch(c, user, 1, 1, 2)
            c.commit()
    threads = [threading.Thread(target=call, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(results, key=str) == sorted([("switched", 2)] + [("stale", None)] * 5, key=str)
    state, keys = key_rows(w, user)
    assert state == [(2, 2)] and [(v, s) for v, s, _k, _d in keys] == [(1, "readable"), (2, "writable")]
    # One winner, one audit record; the five losers wrote nothing.
    assert audit(w, user) == [(1, 2, "switched", 2)], "S4-SWITCH-AUDIT"


def test_a_held_generation_row_makes_the_second_switch_wait_then_lose(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user) == ("provisioned", 1, 1)
    with as_maintenance(w) as c:
        assert rotate(c, user, 2) == "created"
        c.commit()
    first, result = as_maintenance(w), {}
    try:
        assert switch(first, user, 1, 1, 2) == ("switched", 2)

        def second():
            with as_maintenance(w) as c:
                result["second"] = switch(c, user, 1, 1, 2)
                c.commit()
        thread = threading.Thread(target=second)
        thread.start()
        waiting(w, "switch_write_version")
        first.commit()
        thread.join(60)
    finally:
        first.close()
    assert result["second"] == ("stale", None) and key_rows(w, user)[0] == [(2, 2)]


def test_rewrap_and_retirement_follow_the_reviewed_transitions(world):
    w = world
    deployment(w)
    user, _ = customer(w)
    first = material(b"one")
    assert ensure(w, user, m=first) == ("provisioned", 1, 1)
    with as_maintenance(w) as c:
        def rewrap(version, expected, kek, m):
            return c.execute(text(REWRAP), {"u": user, "v": version, "x": expected, "k": kek, **m}).scalar_one()

        def retire(version):
            return c.execute(text(RETIRE), {"u": user, "v": version}).scalar_one()
        assert rewrap(1, "kek-v1", "kek-v2", material()) == "kek_not_active"       # not registered
        assert register(c, "kek-v2") == "registered" and register(c, "kek-v1") == "conflict"
        assert register(c, "kek-v2") == "conflict"                                 # the same name, another provisioning
        assert rewrap(1, "kek-v2", "kek-v2", material()) == "stale"                # compare-and-swap on the old KEK
        second = material(b"two")
        assert rewrap(1, "kek-v1", "kek-v2", second) == "rewrapped"
        assert rewrap(1, "kek-v1", "kek-v2", material()) == "stale"                # already moved
        c.commit()
        # A rewrap changes no write version and no generation.
        assert key_rows(w, user) == ([(1, 1)], [(1, "writable", "kek-v2", second["w"])])
        assert retire(1) == "not_retirable"                                        # the writable key is never retired
        assert rotate(c, user, 2, kek="kek-v2") == "created"
        assert switch(c, user, 1, 1, 2) == ("switched", 2)
        assert retire(2) == "not_retirable"
        assert retire(1) == "retired" and retire(1) == "not_retirable"             # terminal
        c.commit()
        state, keys = key_rows(w, user)
        assert state == [(2, 2)] and keys[0] == (1, "retired", None, None) and keys[1][1] == "writable"
        assert rewrap(1, "kek-v2", "kek-v2", material()) == "stale"                # a retired key holds no wrap
        c.commit()
    # With any ciphertext column in the schema, this stage's retirement refuses outright (KL052).
    admin_sql(w, "CREATE TABLE kalillac.s4_probe (id integer, body_enc bytea)")
    with as_maintenance(w) as c:
        with pytest.raises(DBAPIError) as raised:
            c.execute(text(RETIRE), {"u": user, "v": 1})
        assert sqlstate(raised.value) == "KL052"
        c.rollback()
    admin_sql(w, "DROP TABLE kalillac.s4_probe")


# --- the service gate in the lock order ---------------------------------------------------------------------------------

def closure(w):
    """The disposable superuser standing in for a closure (a later stage): the gate, exclusively."""
    connection = w.admin_engine.connect()
    connection.begin()
    connection.execute(text("SELECT 1 FROM kalillac.service_gate WHERE id = 1 FOR UPDATE"))
    return connection


def account_is_free(w, user):
    """Whether nobody holds or queues ahead on the account row (a NOWAIT lock by a second connection succeeds)."""
    with w.admin_engine.connect() as c:
        try:
            c.execute(text("SELECT 1 FROM kalillac.users WHERE id=:u FOR UPDATE NOWAIT"), {"u": user})
            return True
        except DBAPIError as error:
            assert sqlstate(error) == "55P03"
            return False
        finally:
            c.rollback()


def _paths(w, user, email, token):
    """Every admission path this stage gates: (statement fragment to watch, the call, its normal result)."""
    def session_id():
        digest = hashlib.sha256(token.encode()).hexdigest()
        return [r[0] for r in rows(w, user) if r[1] == digest][0], digest

    def sign_in():
        with http(w) as client:
            return login(client, email).status_code

    def revoke():
        sid, digest = session_id()
        return w.authority.revoke_sessions(operation_id=uuid.uuid4(), session_id=sid, token_hash=digest,
                                           scope="others").outcome

    def sign_out():
        sid, digest = session_id()
        return w.authority.end_session(session_id=sid, token_hash=digest)

    def suspend():
        with w.admin_engine.begin() as c:
            c.exec_driver_sql("SET LOCAL ROLE " + w.names["operator"])
            return c.execute(text("SELECT outcome FROM kalillac.v1_quarantine(:o,:u)"),
                             {"o": uuid.uuid4(), "u": user}).scalar_one()
    return {"sign-in": ("v1_issue_session", sign_in, 200),
            "current-session": ("service_gate_shared", lambda: me(w, token), 200),
            "revocation": ("v1_revoke_sessions", revoke, "revoked"),
            "sign-out": ("v1_end_session", sign_out, "ended"),
            "first-key": ("ensure_account_key", lambda: ensure(w, user), ("provisioned", 1, 1)),
            "suspension": ("v1_quarantine", suspend, "quarantined"),
            "operator-deletion": ("v1_request_deletion", lambda: operator_request(w, user), ("requested", False)),
            "own-deletion": ("v1_request_own_deletion", lambda: customer_request(w, user, token), "requested")}


PATHS = ["sign-in", "current-session", "revocation", "sign-out", "first-key", "suspension", "operator-deletion",
         "own-deletion"]


@pytest.mark.parametrize("path", PATHS)
def test_an_admission_waits_at_the_gate_holding_no_lower_class_lock(world, path):
    """A closure holds the gate. The admission waits for the gate itself and holds or queues for nothing below it:
    the account row stays free the whole time. When the gate is released the admission completes normally."""
    w = world
    deployment(w)
    user, email = customer(w)
    token = signed_in(w, email)
    fragment, call, expected = _paths(w, user, email, token)[path]
    result = {}
    holder = closure(w)
    holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
    try:
        thread = threading.Thread(target=lambda: result.update(value=call()))
        thread.start()
        waiting(w, fragment)
        assert account_is_free(w, user)
        with w.admin_engine.connect() as c:                       # and it is the closure (the gate) it waits for
            assert c.scalar(text("SELECT count(*) FROM pg_stat_activity a WHERE a.wait_event_type = 'Lock'"
                                 " AND :holder = ANY (pg_blocking_pids(a.pid))"), {"holder": holder_pid}) >= 1
        holder.rollback()
        thread.join(60)
    finally:
        holder.close()
    assert result["value"] == expected


@pytest.mark.parametrize("path", [p for p in PATHS if p != "sign-out"])
def test_an_admitted_request_below_the_gate_makes_a_closure_wait(world, path):
    """The account row is held. The admission has taken the gate and waits for the account, so a closure cannot take
    the gate exclusively until the admission ends: whatever was admitted commits before the closure. (Sign-out locks
    only its own session row and never the account, so the held account does not stop it.)"""
    w = world
    deployment(w)
    user, email = customer(w)
    token = signed_in(w, email)
    fragment, call, expected = _paths(w, user, email, token)[path]
    result = {}
    holder = w.admin_engine.connect()
    try:
        holder.begin()
        holder.execute(text("SELECT 1 FROM kalillac.users WHERE id=:u FOR UPDATE"), {"u": user})
        thread = threading.Thread(target=lambda: result.update(value=call()))
        thread.start()
        waiting(w, "kalillac.users" if path == "current-session" else fragment)
        with w.admin_engine.connect() as c:
            c.execute(text("SET lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError) as raised:
                c.execute(text("SELECT 1 FROM kalillac.service_gate WHERE id = 1 FOR UPDATE"))
            assert sqlstate(raised.value) == "55P03"              # the admitted request holds the gate, shared
            c.rollback()
        holder.rollback()
        thread.join(60)
    finally:
        holder.close()
    assert result["value"] == expected
    with closure(w) as c:                                         # afterwards the closure takes the gate at once
        c.rollback()


def test_a_gate_held_past_the_lock_timeout_refuses_and_leaves_nothing(world):
    w = world
    deployment(w)
    user, email = customer(w)
    token = signed_in(w, email)
    before = rows(w, user)
    holder = closure(w)
    try:
        with http(w) as client:
            response = login(client, email)
        assert response.status_code == 503 and "set-cookie" not in response.headers
        assert me(w, token) == 503
        with w.runtime_engine.connect() as c:
            c.execute(text("SET lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError) as raised:
                c.execute(text(ENSURE), {"u": user, "k": "kek-v1", **material()})
            assert sqlstate(raised.value) == "55P03"
            c.rollback()
    finally:
        holder.rollback()
        holder.close()
    assert rows(w, user) == before and key_rows(w, user) == ([], [])
    assert me(w, token) == 200                                    # released: the same session works again


def test_many_admissions_and_a_repeated_closure_never_deadlock(world):
    """Bounded stress: sign-ins, session checks, first keys and deletion requests on several accounts while a
    closure repeatedly takes and releases the gate. No deadlock (40P01) is reported and every call ends."""
    w = world
    deployment(w)
    accounts = [customer(w) for _ in range(4)]
    tokens = [signed_in(w, email) for _user, email in accounts]
    stop, errors, done = threading.Event(), [], []

    def closures():
        while not stop.is_set():
            try:
                with w.admin_engine.connect() as c:
                    c.execute(text("SET lock_timeout = '2s'"))
                    c.execute(text("SELECT 1 FROM kalillac.service_gate WHERE id = 1 FOR UPDATE"))
                    time.sleep(0.01)
                    c.rollback()
            except DBAPIError as error:
                if sqlstate(error) != "55P03":
                    errors.append(sqlstate(error))
            time.sleep(0.01)

    def work(i):
        user, email = accounts[i]
        try:
            for _ in range(6):
                with http(w) as client:
                    login(client, email)
                me(w, tokens[i])
                ensure(w, user)
            if i % 2:
                operator_request(w, user)
            done.append(i)
        except DBAPIError as error:
            errors.append(sqlstate(error))
    closer = threading.Thread(target=closures)
    workers = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    closer.start()
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(120)
    stop.set()
    closer.join(30)
    assert sorted(done) == [0, 1, 2, 3] and "40P01" not in errors and not [e for e in errors if e != "55P03"]
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_key_state")) >= 2



# --- the generation audit (ND-8, F7) -----------------------------------------------------------------------------------

def test_a_switch_commits_with_its_audit_record_or_not_at_all(world):
    """The CAS and the rotation record of exactly that transition commit together. A switch without its rotation is
    refused (KL054) and nothing moves; a rolled-back switch leaves no audit; a generation advanced by any other means,
    even by a superuser bypassing the function, cannot commit without an audit record (KL051 at commit)."""
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user) == ("provisioned", 1, 1)
    with as_maintenance(w) as c:
        assert rotate(c, user, 2) == "created"
        c.commit()
        assert audit(w, user) == [(1, 2, "created", None)]
        # Another rotation's identity: the CAS would succeed, the audit cannot be bound: refused as a whole.
        try:
            switch(c, user, 1, 1, 2, rotation_id=uuid.uuid4())
            state = None                                             # the switch was accepted
        except DBAPIError as raised:
            state = sqlstate(raised)
        assert state == "KL054", "S4-SWITCH-NEEDS-ROTATION"
        c.rollback()
        assert key_rows(w, user)[0] == [(1, 1)] and audit(w, user) == [(1, 2, "created", None)]
        # A switch rolled back by its caller: neither the transition nor its audit survives.
        assert switch(c, user, 1, 1, 2) == ("switched", 2)
        c.rollback()
        assert key_rows(w, user)[0] == [(1, 1)] and audit(w, user) == [(1, 2, "created", None)]
    # The rotation record cannot be forged: created only as 'created', moved only forward, bound to the real state.
    with w.admin_engine.connect() as c:
        for statement in (
                "INSERT INTO kalillac.account_key_rotations(rotation_id,user_id,from_version,to_version,reason,phase,"
                "started_at,updated_at,switched_generation,switched_at) VALUES (gen_random_uuid(),:u,1,2,'policy',"
                "'switched',now(),now(),2,now())",
                "UPDATE kalillac.account_key_rotations SET phase='switched', switched_generation=2, switched_at=now()"
                " WHERE user_id=:u",                                   # the account is still at generation 1
                "UPDATE kalillac.account_key_rotations SET phase='done' WHERE user_id=:u",
                "UPDATE kalillac.account_key_rotations SET to_version=3, from_version=2 WHERE user_id=:u",
                "DELETE FROM kalillac.account_key_rotations WHERE user_id=:u"):
            assert refused(c, statement, u=user) == "KL050", statement
    # A superuser moving the generation by hand, guards and all, still cannot commit an unaudited transition.
    with pytest.raises(DBAPIError) as raised:
        with w.admin_engine.begin() as c:
            c.execute(text("UPDATE kalillac.account_data_keys SET state='readable' WHERE user_id=:u AND dek_version=1"),
                      {"u": user})
            c.execute(text("UPDATE kalillac.account_data_keys SET state='writable' WHERE user_id=:u AND dek_version=2"),
                      {"u": user})
            c.execute(text("UPDATE kalillac.account_key_state SET write_dek_version=2, key_state_generation=2"
                           " WHERE user_id=:u"), {"u": user})
    assert sqlstate(raised.value) == "KL051", "S4-UNAUDITED-TRANSITION"
    assert key_rows(w, user)[0] == [(1, 1)]
    with as_maintenance(w) as c:
        assert switch(c, user, 1, 1, 2) == ("switched", 2)
        c.commit()
    assert audit(w, user) == [(1, 2, "switched", 2)]
    # A record can claim only the generation the account has now: where the account's version already matches the
    # record's target, a forged generation is still refused (and the real one is already recorded, so it is unique).
    with w.admin_engine.connect() as c:
        forged = uuid.uuid4()
        c.execute(text("INSERT INTO kalillac.account_key_rotations(rotation_id,user_id,from_version,to_version,reason,"
                       "phase,started_at,updated_at) VALUES (:r,:u,1,2,'policy','created',now(),now())"),
                  {"r": forged, "u": user})
        assert refused(c, "UPDATE kalillac.account_key_rotations SET phase='switched', switched_generation=7,"
                          " switched_at=now() WHERE rotation_id=:r", r=forged) == "KL050", "S4-FORGED-GENERATION"
        assert refused(c, "UPDATE kalillac.account_key_rotations SET phase='switched', switched_generation=2,"
                          " switched_at=now() WHERE rotation_id=:r", r=forged) == "23505"
        c.rollback()
    assert audit(w, user) == [(1, 2, "switched", 2)]
    # The audit record moves forward only, and keeps the generation it recorded.
    with w.admin_engine.connect() as c:
        assert refused(c, "UPDATE kalillac.account_key_rotations SET switched_generation=3 WHERE user_id=:u",
                       u=user) == "KL050"
        assert refused(c, "UPDATE kalillac.account_key_rotations SET phase='converting', updated_at=now()"
                          " WHERE user_id=:u", u=user) is None


# --- the lifecycle decision in every branch of ensure_account_key (F3) -------------------------------------------------

def test_every_branch_of_the_first_key_decides_the_account_lifecycle(world):
    """Check mode (no material) and provisioning alike: an account that is not found, pending deletion, suspended,
    inactive or unverified is refused, for an existing key as for a new one, and nothing is written."""
    w = world
    deployment(w)
    keyed, _ = customer(w)
    fresh, _ = customer(w)
    assert ensure(w, keyed) == ("provisioned", 1, 1)
    with w.runtime_engine.begin() as c:
        assert tuple(c.execute(text(CHECK), {"u": keyed}).one()) == ("exists", 1, 1)
        assert tuple(c.execute(text(CHECK), {"u": fresh}).one()) == ("no_key", None, None)
        assert tuple(c.execute(text(CHECK), {"u": uuid.uuid4()}).one()) == ("account_not_found", None, None)
        # Part of a wrap is never a check: invalid.
        assert tuple(c.execute(text("SELECT * FROM kalillac.ensure_account_key(:u, 'kek-v1', NULL, NULL, NULL)"),
                               {"u": fresh}).one()) == ("invalid", None, None)
    states = {"account_suspended": ("quarantined_at = clock_timestamp()", "quarantined_at = NULL"),
              "account_inactive": ("is_active = false", "is_active = true")}
    for expected, (enter, leave) in states.items():
        for account in (keyed, fresh):
            set_user(w, account, enter)
            with w.runtime_engine.begin() as c:
                assert tuple(c.execute(text(CHECK), {"u": account}).one()) == (expected, None, None), expected
            assert ensure(w, account) == (expected, None, None), "S4-LIFECYCLE-REFUSED"
            set_user(w, account, leave)
    unverified, _ = customer(w)
    set_user(w, unverified, "email_verified_at = NULL")
    assert ensure(w, unverified) == ("account_inactive", None, None)
    assert key_rows(w, fresh) == ([], []) and key_rows(w, unverified) == ([], [])
    assert key_rows(w, keyed)[0] == [(1, 1)]
    # Pending deletion: refused for the existing key too (the request locks the account; the check waits for it).
    assert operator_request(w, keyed) == ("requested", False)
    with w.runtime_engine.begin() as c:
        assert tuple(c.execute(text(CHECK), {"u": keyed}).one()) == ("deletion_pending", None, None), \
            "S4-EXISTING-KEY-PENDING"
    # Rotation refuses a pending deletion as well.
    with as_maintenance(w) as c:
        assert rotate(c, keyed, 2) == "deletion_pending"
        c.rollback()


def test_the_lifecycle_decision_holds_the_account_until_the_caller_ends(world):
    """The check's account lock (shared) lasts as long as the caller's transaction: a deletion request waits for it, so
    a key row the caller reads in that transaction belongs to a state the deletion cannot change meanwhile."""
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user) == ("provisioned", 1, 1)
    holder, result = w.runtime_engine.connect(), {}
    try:
        holder.begin()
        assert tuple(holder.execute(text(CHECK), {"u": user}).one()) == ("exists", 1, 1)
        thread = threading.Thread(target=lambda: result.update(request=operator_request(w, user)))
        thread.start()
        waiting(w, "v1_request_deletion")
        assert holder.execute(text("SELECT count(*) FROM kalillac.account_data_keys WHERE user_id = :u"),
                              {"u": user}).scalar_one() == 1
        holder.commit()
        thread.join(60)
    finally:
        holder.close()
    assert result["request"] == ("requested", False)


# --- gate first in every function (F2) ---------------------------------------------------------------------------------

@pytest.mark.parametrize("call", ["initialize", "register", "retire", "rewrap", "create", "switch"])
def test_every_maintenance_function_waits_at_the_gate_before_any_lower_lock(world, call):
    """Behind an exclusive fixture gate, each maintenance function waits for the gate itself and holds no lock on any
    key table or account row while it waits; released, it completes."""
    w = world
    user, _ = customer(w)
    if call != "initialize":
        deployment(w)
        assert ensure(w, user) == ("provisioned", 1, 1)
        if call == "switch":
            with as_maintenance(w) as c:
                assert rotate(c, user, 2) == "created"
                c.commit()
    statements = {
        "initialize": ("SELECT * FROM kalillac.initialize_content_deployment(:d)", {"d": uuid.uuid4()},
                       "initialize_content_deployment"),
        "register": ("SELECT * FROM kalillac.register_key_version('kek-v2', :c, :p)",
                     {"c": b"\x01" * 16, "p": uuid.uuid4()}, "register_key_version"),
        "retire": (RETIRE, {"u": user, "v": 1}, "retire_account_key"),
        "rewrap": (REWRAP, {"u": user, "v": 1, "x": "kek-v1", "k": "kek-v1", **material()}, "rewrap_account_key"),
        "create": (CREATE, {"r": uuid.uuid4(), "u": user, "v": 2, "reason": "policy", "k": "kek-v1", **material()},
                   "create_account_key"),
        "switch": (SWITCH, {"r": rotation(user, 2), "u": user, "g": 1, "f": 1, "t": 2}, "switch_write_version"),
    }
    statement, parameters, fragment = statements[call]
    holder, result = closure(w), {}
    holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
    try:
        def run():
            with as_maintenance(w) as c:
                result["value"] = c.execute(text(statement), parameters).all()
                c.commit()
        thread = threading.Thread(target=run)
        thread.start()
        waiting(w, fragment)
        with w.admin_engine.connect() as c:
            waiter = c.scalar(text("SELECT a.pid FROM pg_stat_activity a WHERE a.wait_event_type = 'Lock'"
                                   " AND :holder = ANY (pg_blocking_pids(a.pid))"), {"holder": holder_pid})
            assert waiter is not None, "S4-GATE-FIRST"
            # Nothing of any lower class is held or queued by the waiting function.
            held = c.execute(text(
                "SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                " WHERE l.pid = :p AND l.locktype IN ('relation', 'tuple') AND c.relname = ANY (:t)"),
                {"p": waiter, "t": [*KEY_TABLES, "users"]}).all()
            # (A waiter holds the heavyweight tuple lock of the row it waits for: the gate row, and only that.)
            tuples = c.execute(text("SELECT count(*) FROM pg_locks l WHERE l.pid = :p AND l.locktype = 'tuple'"
                                    " AND l.relation <> 'kalillac.service_gate'::regclass"), {"p": waiter}).scalar_one()
            assert [r for r in held if r[1] not in ("AccessShareLock",)] == [] and tuples == 0, "S4-GATE-FIRST"
            assert account_is_free(w, user)
        holder.rollback()
        thread.join(60)
    finally:
        holder.close()
    assert result.get("value"), call

"""Stage S4 (F5): the enabled-mode startup binds the service to the effective database boundary, not to names.

On real disposable PostgreSQL 16, with the real startup checks (AccountKeys.startup_checks: the runtime login through
the governed engine) and real roles:

* the catalog description of a fresh head is exactly the reviewed one (tests/fixtures/s4_catalog_*.txt) and its
  digest is the pinned one, at both levels;
* each representative misconfiguration of the enforcement objects, the role shape, the effective rights and the
  session identity is refused at startup, and the canonical catalog starts again once it is reverted;
* every principal can do exactly what the reviewed matrix allows, executed as that principal.

The misconfigurations are made by the disposable superuser and reverted in the same test. This is a misconfiguration
and drift boundary: an operator already entitled to replace trusted code is outside it.
"""
from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from account_keys_support import key_service, register_keyring, runtime_owned, write_keyring
from kalillac_keys import KeyStartupRefused
from kalillac_keys import schema as key_schema
from test_account_keys_postgres import KEYS, deployment, ensure, migrate, refused, sqlstate  # noqa: F401
from test_v1_login_postgres import customer, world  # noqa: F401
from test_v1_revocation_postgres import admin_sql
from test_v1_session_end_postgres import head_world

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SWITCH_SIGNATURE = "kalillac.switch_write_version(uuid,uuid,bigint,integer,integer)"
ENSURE_SIGNATURE = "kalillac.ensure_account_key(uuid,text,bytea,bytea,bytea)"


@pytest.fixture
def plain(monkeypatch):
    with head_world(monkeypatch) as w:
        yield w


@pytest.fixture
def keyed(world, tmp_path):  # noqa: F811
    """The head with a registered synthetic keyring, and the real key service (not activated) on R."""
    w = world
    keyring, _path = write_keyring(w, tmp_path)
    assert register_keyring(w, keyring) == [("deployment", "initialized"), ("kek-v1", "registered")]
    service = key_service(w, keyring)
    try:
        yield w, service
    finally:
        service._engine.close()


def expected_lines(level):
    return (FIXTURES / f"s4_catalog_{level}.txt").read_text(encoding="utf-8").splitlines()


def test_the_head_catalog_is_exactly_the_reviewed_description_at_both_levels(plain):
    w = plain
    with w.admin_engine.connect() as c:
        gated = key_schema.describe_catalog(c, "gated")
    assert gated == expected_lines("gated")
    assert key_schema.catalog_digest(gated) == key_schema.CATALOG_SHA256["gated"]
    migrate(w, KEYS, "downgrade")
    with w.admin_engine.connect() as c:
        keyed = key_schema.describe_catalog(c, "keyed")
    assert keyed == expected_lines("keyed")
    assert key_schema.catalog_digest(keyed) == key_schema.CATALOG_SHA256["keyed"]
    # What the description binds, made visible: every trigger names its function, timing and events; every foreign
    # key its source columns, target relation and columns, and deferral; the single-writable index its predicate.
    lines = "\n".join(expected_lines("gated"))
    for fragment in (
            "trg_account_key_state_guard BEFORE DELETE OR UPDATE ON kalillac.account_key_state FOR EACH ROW EXECUTE"
            " FUNCTION kalillac.account_key_state_guard()",
            "trg_account_key_state_consistency AFTER INSERT OR UPDATE ON kalillac.account_key_state DEFERRABLE"
            " INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION kalillac.account_key_consistency()",
            "fk_account_key_state_write_key|f|FOREIGN KEY (user_id, write_dek_version) REFERENCES"
            " kalillac.account_data_keys(user_id, dek_version) DEFERRABLE INITIALLY DEFERRED|true|true|true",
            "uq_account_data_keys_writable ON kalillac.account_data_keys USING btree (user_id) WHERE"
            " (state = 'writable'::text)"):
        assert fragment in lines, fragment


def test_startup_accepts_the_canonical_catalog_as_the_runtime_login(keyed):
    _w, service = keyed
    service.startup_checks()


def _check(service, code):
    with pytest.raises(KeyStartupRefused) as refused_:
        service.startup_checks()
    assert refused_.value.code == code, "S4-CATALOG-REFUSED"


# Each case: (what is wrong, the statements that make it so, the statements that revert it).
def _cases(names):
    r, k, owner, reg, svc = names["app"], names["maintenance"], names["owner"], names["registration"], names["service"]
    return {
        "guard-misbound": (
            ["CREATE OR REPLACE TRIGGER trg_account_key_state_guard BEFORE UPDATE OR DELETE ON kalillac.account_key_state"
             " FOR EACH ROW EXECUTE FUNCTION kalillac.key_table_immutable_guard()"],
            ["CREATE OR REPLACE TRIGGER trg_account_key_state_guard BEFORE UPDATE OR DELETE ON kalillac.account_key_state"
             " FOR EACH ROW EXECUTE FUNCTION kalillac.account_key_state_guard()"]),
        "guard-timing": (
            ["CREATE OR REPLACE TRIGGER trg_account_data_keys_guard AFTER UPDATE OR DELETE ON kalillac.account_data_keys"
             " FOR EACH ROW EXECUTE FUNCTION kalillac.account_data_keys_guard()"],
            ["CREATE OR REPLACE TRIGGER trg_account_data_keys_guard BEFORE UPDATE OR DELETE ON kalillac.account_data_keys"
             " FOR EACH ROW EXECUTE FUNCTION kalillac.account_data_keys_guard()"]),
        "guard-events": (
            ["CREATE OR REPLACE TRIGGER trg_account_data_keys_guard BEFORE UPDATE ON kalillac.account_data_keys"
             " FOR EACH ROW EXECUTE FUNCTION kalillac.account_data_keys_guard()"],
            ["CREATE OR REPLACE TRIGGER trg_account_data_keys_guard BEFORE UPDATE OR DELETE ON kalillac.account_data_keys"
             " FOR EACH ROW EXECUTE FUNCTION kalillac.account_data_keys_guard()"]),
        "guard-disabled": (
            ["ALTER TABLE kalillac.account_key_state DISABLE TRIGGER trg_account_key_state_guard"],
            ["ALTER TABLE kalillac.account_key_state ENABLE TRIGGER trg_account_key_state_guard"]),
        "deferral": (
            ["ALTER TABLE kalillac.account_data_keys ALTER CONSTRAINT fk_account_data_keys_state NOT DEFERRABLE"],
            ["ALTER TABLE kalillac.account_data_keys ALTER CONSTRAINT fk_account_data_keys_state DEFERRABLE"
             " INITIALLY DEFERRED"]),
        "foreign-key-target": (
            ["ALTER TABLE kalillac.account_key_state DROP CONSTRAINT fk_account_key_state_write_key",
             "ALTER TABLE kalillac.account_key_state ADD CONSTRAINT fk_account_key_state_write_key FOREIGN KEY"
             " (user_id) REFERENCES kalillac.account_key_state (user_id) DEFERRABLE INITIALLY DEFERRED"],
            ["ALTER TABLE kalillac.account_key_state DROP CONSTRAINT fk_account_key_state_write_key",
             "ALTER TABLE kalillac.account_key_state ADD CONSTRAINT fk_account_key_state_write_key FOREIGN KEY"
             " (user_id, write_dek_version) REFERENCES kalillac.account_data_keys (user_id, dek_version)"
             " DEFERRABLE INITIALLY DEFERRED"]),
        "index-predicate": (
            ["DROP INDEX kalillac.uq_account_data_keys_writable",
             "CREATE UNIQUE INDEX uq_account_data_keys_writable ON kalillac.account_data_keys (user_id)"
             " WHERE state = 'readable'"],
            ["DROP INDEX kalillac.uq_account_data_keys_writable",
             "CREATE UNIQUE INDEX uq_account_data_keys_writable ON kalillac.account_data_keys (user_id)"
             " WHERE state = 'writable'"]),
        "index-columns": (
            ["DROP INDEX kalillac.uq_account_data_keys_writable",
             "CREATE UNIQUE INDEX uq_account_data_keys_writable ON kalillac.account_data_keys (user_id, dek_version)"
             " WHERE state = 'writable'"],
            ["DROP INDEX kalillac.uq_account_data_keys_writable",
             "CREATE UNIQUE INDEX uq_account_data_keys_writable ON kalillac.account_data_keys (user_id)"
             " WHERE state = 'writable'"]),
        "extra-trigger": (
            ["CREATE TRIGGER trg_extra AFTER INSERT ON kalillac.account_data_keys FOR EACH ROW EXECUTE FUNCTION"
             " kalillac.key_table_immutable_guard()"],
            ["DROP TRIGGER trg_extra ON kalillac.account_data_keys"]),
        "row-security": (
            ["ALTER TABLE kalillac.account_data_keys ENABLE ROW LEVEL SECURITY"],
            ["ALTER TABLE kalillac.account_data_keys DISABLE ROW LEVEL SECURITY"]),
        "function-search-path": (
            [f"ALTER FUNCTION {ENSURE_SIGNATURE} SET search_path = public, pg_catalog"],
            [f"ALTER FUNCTION {ENSURE_SIGNATURE} SET search_path = pg_catalog, pg_temp"]),
        "function-owner": (
            [f"ALTER FUNCTION {SWITCH_SIGNATURE} OWNER TO {owner}"],
            [f"ALTER FUNCTION {SWITCH_SIGNATURE} OWNER TO {k}"]),
        "public-execute": (
            [f"GRANT EXECUTE ON FUNCTION {SWITCH_SIGNATURE} TO PUBLIC"],
            [f"REVOKE EXECUTE ON FUNCTION {SWITCH_SIGNATURE} FROM PUBLIC"]),
        "runtime-write": (
            [f"GRANT INSERT ON kalillac.account_key_state TO {r}"],
            [f"REVOKE INSERT ON kalillac.account_key_state FROM {r}"]),
        "runtime-column": (
            [f"GRANT UPDATE (updated_at) ON kalillac.account_key_state TO {r}"],
            [f"REVOKE UPDATE (updated_at) ON kalillac.account_key_state FROM {r}"]),
        "service-deletion-read": (
            [f"GRANT SELECT ON kalillac.account_deletion_outcomes TO {svc}"],
            [f"REVOKE SELECT ON kalillac.account_deletion_outcomes FROM {svc}"]),
        "runtime-inherits-owner": (
            [f"GRANT {owner} TO {r}"],
            [f"REVOKE {owner} FROM {r}"]),
        "registration-reaches-maintenance": (
            [f"GRANT {k} TO {reg} WITH INHERIT FALSE, SET TRUE"],
            [f"REVOKE {k} FROM {reg}"]),
        "maintenance-login": (
            [f"ALTER ROLE {k} LOGIN"],
            [f"ALTER ROLE {k} NOLOGIN"]),
        "maintenance-inherit": (
            [f"ALTER ROLE {k} INHERIT"],
            [f"ALTER ROLE {k} NOINHERIT"]),
        "maintenance-edge": (
            [f"GRANT {k} TO {owner} WITH INHERIT TRUE"],
            [f"GRANT {k} TO {owner} WITH INHERIT FALSE"]),
        "runtime-superuser-like": (
            [f"ALTER ROLE {r} BYPASSRLS"],
            [f"ALTER ROLE {r} NOBYPASSRLS"]),
    }


CASES = ["guard-misbound", "guard-timing", "guard-events", "guard-disabled", "deferral", "foreign-key-target",
         "index-predicate", "index-columns", "extra-trigger", "row-security", "function-search-path", "function-owner",
         "public-execute", "runtime-write", "runtime-column", "service-deletion-read", "runtime-inherits-owner",
         "registration-reaches-maintenance", "maintenance-login", "maintenance-inherit", "maintenance-edge",
         "runtime-superuser-like"]


@pytest.mark.parametrize("case", CASES)
def test_startup_refuses_each_misconfiguration_and_starts_again_once_reverted(keyed, case):
    w, service = keyed
    service.startup_checks()
    break_it, mend_it = _cases(w.names)[case]
    admin_sql(w, *break_it)
    try:
        # A role attribute that makes the runtime login itself privileged is the session identity's refusal.
        _check(service, "key_session_identity" if case == "runtime-superuser-like" else "key_schema_invalid")
    finally:
        admin_sql(w, *mend_it)
    service.startup_checks()


def test_startup_refuses_a_session_that_is_not_the_runtime_login(keyed, tmp_path):
    w, service = keyed
    # The service told to expect another login than the one it is connected as.
    from kalillac_keys.service import AccountKeys
    other = AccountKeys(service._keyring, None, service._engine, login=w.names["registration"])
    try:
        other.startup_checks()
        code = None                                                  # not refused at all
    except KeyStartupRefused as refused_:
        code = refused_.code
    assert code == "key_session_identity", "S4-SESSION-IDENTITY"
    # Connected as the registration login while expecting the runtime login: refused too.
    from account_keys_support import owned_params
    from kalillac_db.governed import create_owned_engine
    engine = create_owned_engine(owned_params(w.engine.url, "kalillac-s4-test-registration"), pool_size=1)
    try:
        impostor = AccountKeys(service._keyring, None, engine, login=w.names["app"])
        with pytest.raises(KeyStartupRefused) as refused_:
            impostor.startup_checks()
        assert refused_.value.code == "key_session_identity", "S4-SESSION-IDENTITY-LOGIN"
    finally:
        engine.close()


# --- the effective-rights matrix, executed as each principal ------------------------------------------------------------

def _as(w, role):
    """A connection acting as `role`: its own login for the runtime and registration logins, otherwise SET ROLE from
    the disposable superuser (the effective rights of a NOLOGIN or not-yet-activated role)."""
    if role == "app":
        return w.runtime_engine.connect()
    if role == "registration":
        return w.engine.connect()
    connection = w.admin_engine.connect()
    connection.exec_driver_sql("SET ROLE " + w.names[role])
    return connection


@pytest.mark.parametrize("role", ["app", "registration", "service", "operator", "executor"])
def test_each_principal_is_refused_everything_outside_its_reviewed_rights(world, role):  # noqa: F811
    w = world
    deployment(w)
    user, _ = customer(w)
    assert ensure(w, user)[0] == "provisioned"
    m = {"e": b"\x01" * 16, "n": b"\x02" * 12, "w": b"\x03" * 48}
    connection = _as(w, role)
    try:
        denied = [
            "INSERT INTO kalillac.account_key_state(user_id,write_dek_version,key_state_generation) VALUES (:u,1,1)",
            "UPDATE kalillac.account_key_state SET write_dek_version = 2, key_state_generation = 2 WHERE user_id = :u",
            "DELETE FROM kalillac.account_data_keys WHERE user_id = :u",
            *(f"SELECT 1 FROM kalillac.account_key_state WHERE user_id = :u {mode}"
              for mode in ("FOR UPDATE", "FOR NO KEY UPDATE", "FOR SHARE", "FOR KEY SHARE")),
            "SELECT 1 FROM kalillac.service_gate FOR SHARE",
            "SELECT * FROM kalillac.switch_write_version(gen_random_uuid(), :u, 1, 1, 2)",
            "SELECT * FROM kalillac.create_account_key(gen_random_uuid(), :u, 2, 'policy', 'kek-v1', :e, :n, :w)",
            "SELECT * FROM kalillac.retire_account_key(:u, 1)",
            "SELECT * FROM kalillac.initialize_content_deployment(gen_random_uuid())",
            "INSERT INTO kalillac.account_deletion_outcomes(request_id,account_id,origin,requested_at)"
            " VALUES (gen_random_uuid(), gen_random_uuid(), 'operator', now())",
            "ALTER TABLE kalillac.account_key_state DISABLE TRIGGER trg_account_key_state_guard",
            "SET session_replication_role = replica",
        ]
        deletion_insert = [s for s in denied if s.startswith("INSERT INTO kalillac.account_deletion_outcomes")]
        if role == "executor":
            # E may add deletion evidence (its functions do); everything else here is refused.
            denied.remove(deletion_insert[0])
        for statement in denied:
            assert refused(connection, statement, u=user, **m) == "42501", (role, statement)
        if role in ("app", "registration"):
            # Its own login: SET ROLE to the maintenance role is refused by the server itself.
            assert refused(connection, "SET ROLE " + w.names["maintenance"]) == "42501", role
        # By any path (membership, inheritance, SET), no principal here can reach the maintenance role or the owner.
        for target in ("maintenance", "owner"):
            for mode in ("MEMBER", "USAGE", "SET"):
                assert not connection.scalar(text("SELECT pg_has_role(:r, :t, :m)"), {
                    "r": w.names[role], "t": w.names[target], "m": mode}), (role, target, mode)
        key_read = refused(connection, "SELECT count(*) FROM kalillac.account_data_keys")
        assert key_read == (None if role == "app" else "42501"), (role, "key read")
        status = refused(connection, "SELECT * FROM kalillac.v1_deletion_status(repeat('0', 64))")
        assert status == (None if role in ("service", "executor") else "42501"), (role, "status")
        gate = refused(connection, "SELECT kalillac.service_gate_shared()")
        assert gate == (None if role in ("app", "executor") else "42501"), (role, "gate")
    finally:
        connection.rollback()
        connection.close()


def test_the_effective_rights_are_exactly_the_matrix_for_every_principal(world):  # noqa: F811
    w = world
    roles = key_schema._roles()
    with w.admin_engine.connect() as c:
        held = key_schema.effective_rights(c, roles, "gated")
    for place in ("runtime", "maintenance", "registration", "executor", "service", "operator"):
        assert held[place] == (key_schema.expected_table_rights("gated")[place],
                               key_schema.expected_column_rights("gated")[place],
                               key_schema.expected_execute("gated")[place]), place

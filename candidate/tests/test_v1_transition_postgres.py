"""E1 and E2 on real disposable PostgreSQL 16: the row-lock anchor (0025), the runtime login's final grants
(E1a), and the operator transition with its rollback (tools/v1_security_transition.py).

The disposable superuser stands in for the operator's administrative login. S's and P's credentials are
generated here and handed to the tool as file bytes; nothing touches a real deployment."""
from __future__ import annotations

import base64
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

import kalillac_accounts.v1_schema as v1_schema
from kalillac_accounts.registration_crypto import RegistrationUnavailable
from kalillac_accounts.registration_startup import effective_privileges
from kalillac_accounts.v1_authority import V1Operator, build_v1_authority
from kalillac_accounts.v1_final_grants import FINAL, LEGACY, runtime_account_state
from kalillac_accounts.v1_security import FLAG, load_v1_startup
from test_v1_issuance_postgres import account, issue, key
from test_v1_revocation_postgres import admin_sql
from test_v1_schema_postgres import classify, migrate, sqlstate, version
from test_v1_session_end_postgres import head_world

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import v1_security_transition as transition  # noqa: E402

HEAD = "0039_billing_closure_guard"
PREVIOUS = "0024_v1_recovery_credential"
DEPLOYMENT = "e2-test"
RELEASE = "a" * 40


def secret():
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


@pytest.fixture
def world(monkeypatch, tmp_path):
    with head_world(monkeypatch) as w:
        with w.admin_engine.connect() as c:
            w.instance = c.scalar(text("SELECT database_instance_id FROM kalillac.account_registration_activation"))
            w.registration_role = json.loads(c.scalar(text(
                "SELECT obj_description('kalillac.account_registration_activation'::regclass,'pg_class')")))[
                "registration_role"]
        w.passwords = {"service": secret(), "operator": secret()}
        w.record = tmp_path / "record.jsonl"
        w.environ = {"KALILLAC_DEPLOYMENT_ID": DEPLOYMENT, transition.RECORD_FILE_ENV: str(w.record),
                     transition.SERVICE_FILE_ENV: "service", transition.OPERATOR_FILE_ENV: "operator",
                     "KALILLAC_RELEASE_SHA": RELEASE, FLAG: "true", "KALILLAC_ACCOUNTS_ENABLED": "true",
                     "KALILLAC_DB_ENABLED": "true"}
        w.engines = []
        yield w
        for engine in w.engines:
            engine.dispose()
        # Leave the shared cluster's roles as the migrations expect them.
        admin_sql(w, *[f"ALTER ROLE {w.names[r]} NOLOGIN PASSWORD NULL" for r in ("service", "operator")])


def credential(w, which, **changes):
    body = {"format_version": 1, "role": w.names[which], "database_instance_id": str(w.instance),
            "deployment_id": DEPLOYMENT, "password": w.passwords[which], **changes}
    return json.dumps(body).encode()


def run(w, *argv, verify_service=None, overrides=None, read_file=None, admin_url=None, expect_target=None):
    """The tool as the operator runs it. rebind and refence name the qualified restore target: this test database's
    own identity unless expect_target says otherwise; admin_url substitutes the administrative connection."""
    files = {"service": credential(w, "service", **(overrides or {}).get("service", {})),
             "operator": credential(w, "operator", **(overrides or {}).get("operator", {}))}

    def admin():
        engine = create_engine(admin_url or w.admin_engine.url, hide_parameters=True, pool_size=1, max_overflow=0)
        return engine
    argv = list(argv)
    if argv and argv[0] in ("rebind", "refence") and "--expect-target" not in argv:
        argv += ["--expect-target", expect_target or transition._target_identity(w.admin_engine)]
    return transition.run(argv, admin_engine_factory=admin, environ=w.environ,
                          read_file=read_file or (lambda path, ceiling: files[path]), verify_service=verify_service)


def latch(w):
    with w.admin_engine.connect() as c:
        return tuple(c.execute(text("SELECT state, authority_version, deployment_id, release_sha"
                                    " FROM kalillac.account_security_activation")).one())


def runtime_state(w):
    with w.admin_engine.connect() as c:
        return (effective_privileges(c, w.registration_role, w.names["app"], w.names["owner"]),
                runtime_account_state(c, w.names["app"]))


def logins(w):
    with w.admin_engine.connect() as c:
        return {r[0]: r[1] for r in c.execute(text("SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname = ANY(:r)"),
                                              {"r": [w.names["service"], w.names["operator"], w.names["executor"]]})}


def privileges(w):
    """Every effective right R, A, S and P hold on every Kalillac table and column, for exact comparison."""
    with w.admin_engine.connect() as c:
        return sorted(tuple(r) for r in c.execute(text("""
            SELECT p, c.relname, a.attname::text, r FROM unnest(CAST(:p AS text[])) p
            CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) r
            WHERE n.nspname = 'kalillac' AND c.relkind = 'r' AND has_column_privilege(p, c.oid, a.attnum, r)
            UNION ALL SELECT p, c.relname, '', r FROM unnest(CAST(:p AS text[])) p
            CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN unnest(ARRAY['DELETE','TRUNCATE','TRIGGER']) r
            WHERE n.nspname = 'kalillac' AND c.relkind = 'r' AND has_table_privilege(p, c.oid, r)"""),
            {"p": [w.names["app"], w.registration_role, w.names["service"], w.names["operator"]]}))


def as_runtime(w, sql, **params):
    with w.runtime_engine.connect() as c:
        return sqlstate(c, sql, params)


def qualifies(w, environ=None):
    return load_v1_startup(lambda: w.runtime_factory, {**w.environ, **(environ or {})})


# --- 0025, the anchor --------------------------------------------------------------------------------

def test_the_anchor_is_inert_and_grants_nothing(world):
    w = world
    assert version(w) == HEAD and classify(w.owner_factory) == v1_schema.PREPARED
    assert runtime_state(w) == (LEGACY, LEGACY)
    user, _ = account(w)
    with w.admin_engine.begin() as c:
        assert sqlstate(c, "UPDATE kalillac.users SET row_lock_anchor = 1 WHERE id = :u", {"u": user}) == "23514"
    for role in ("app", "registration", "service", "operator"):
        with w.admin_engine.connect() as c:
            assert not c.scalar(text("SELECT has_column_privilege(:p,'kalillac.users','row_lock_anchor','UPDATE')"),
                                {"p": w.names[role] if role != "registration" else w.registration_role})


def test_0025_downgrades_to_0024_exactly_and_upgrades_again(world):
    w = world
    before = privileges(w)
    migrate(w, PREVIOUS, down=True)
    with w.admin_engine.connect() as c:
        assert not c.scalar(text("SELECT count(*) FROM pg_attribute WHERE attrelid='kalillac.users'::regclass"
                                 " AND attname='row_lock_anchor' AND NOT attisdropped"))
    assert classify(w.owner_factory) == v1_schema.PREPARED
    migrate(w, HEAD)
    assert privileges(w) == before and classify(w.owner_factory) == v1_schema.PREPARED


@pytest.mark.parametrize("tamper", [
    "ALTER TABLE kalillac.users DROP CONSTRAINT ck_users_row_lock_anchor_null",
    "ALTER TABLE kalillac.users ALTER COLUMN row_lock_anchor SET DEFAULT 1",
    "GRANT UPDATE (row_lock_anchor) ON kalillac.users TO {app}",       # E1a's grant without the latch.
])
def test_a_tampered_anchor_or_an_early_grant_is_refused(world, tamper):
    w = world
    admin_sql(w, tamper.format(**w.names))
    with pytest.raises(v1_schema.V1SchemaRefused):
        classify(w.owner_factory)


# --- E2: activate, verify, roll back ------------------------------------------------------------------

def test_check_and_a_dry_run_change_nothing(world, capsys):
    w = world
    before = (privileges(w), latch(w), logins(w))
    assert run(w, "check") == 0
    assert run(w, "activate", "--release-sha", RELEASE) == 0
    assert '"applied": false' in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before and not w.record.exists()


def test_activation_applies_e1a_binds_the_latch_and_qualifies_startup(world):
    w = world
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    assert latch(w) == ("active", v1_schema.AUTHORITY_VERSION, DEPLOYMENT, RELEASE)
    assert logins(w) == {w.names["service"]: True, w.names["operator"]: True, w.names["executor"]: False}
    assert runtime_state(w) == (FINAL, FINAL)
    assert classify(w.owner_factory) == v1_schema.ACTIVE
    assert qualifies(w) is not None                                  # The startup gate now qualifies.
    for change in ({"KALILLAC_RELEASE_SHA": "b" * 40}, {"KALILLAC_DEPLOYMENT_ID": "elsewhere"},
                   {"KALILLAC_RELEASE_SHA": ""}):
        with pytest.raises(Exception, match="authority_binding_mismatch"):
            qualifies(w, change)
    # S and P log in with their own credentials, each only within its boundary.
    s = build_v1_authority(w.runtime_engine.url, role=w.names["service"], executor=w.names["executor"],
                           credential=credential(w, "service"), database_instance_id=w.instance,
                           deployment_id=DEPLOYMENT)
    p = build_v1_authority(w.runtime_engine.url, role=w.names["operator"], executor=w.names["executor"],
                           credential=credential(w, "operator"), database_instance_id=w.instance,
                           deployment_id=DEPLOYMENT, authority_class=V1Operator)
    try:
        user, stored = account(w)
        assert s.credential(email=f"v102c-{user.hex[:16]}@example.test") == (user, stored)
        assert p.operate("quarantine", operation_id=uuid.uuid4(), account_id=user).outcome == "quarantined"
    finally:
        s.dispose()
        p.dispose()
    records = [json.loads(line) for line in w.record.read_text().splitlines()]
    assert [r["phase"] for r in records] == ["intent", "outcome"] and records[1]["outcome"] == "applied"
    assert w.passwords["service"] not in w.record.read_text() and w.passwords["operator"] not in w.record.read_text()


def test_under_e1a_the_runtime_login_reads_and_locks_but_cannot_write_any_account_state(world):
    w = world
    user, stored = account(w)
    k = key()
    assert issue(w, *k, user, stored)[0] == "issued"
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    accepted = {
        "SELECT id, email, created_at, quarantined_at FROM kalillac.users WHERE id = :u": {"u": user},
        "SELECT id FROM kalillac.users WHERE id = :u FOR UPDATE": {"u": user},
        "SELECT id FROM kalillac.users WHERE id = :u FOR SHARE": {"u": user},
        "UPDATE kalillac.users SET row_lock_anchor = NULL WHERE id = :u": {"u": user},
        "SELECT token_hash, revoked_at FROM kalillac.account_sessions WHERE user_id = :u": {"u": user},
        "SELECT token_hash FROM kalillac.account_recovery_tokens WHERE user_id = :u": {"u": user},
    }
    for sql, params in accepted.items():
        assert as_runtime(w, sql, **params) == "accepted", sql
    refused = {
        "SELECT password_hash FROM kalillac.users WHERE id = :u": "42501",
        "SELECT * FROM kalillac.users WHERE id = :u": "42501",
        "UPDATE kalillac.users SET row_lock_anchor = 1 WHERE id = :u": "23514",
        "UPDATE kalillac.users SET password_hash = 'x' WHERE id = :u": "42501",
        "UPDATE kalillac.users SET is_active = false WHERE id = :u": "42501",
        "DELETE FROM kalillac.users WHERE id = :u": "42501",
        "INSERT INTO kalillac.users(id,email,password_hash) VALUES (gen_random_uuid(),'x@y.z','h')": "42501",
        "UPDATE kalillac.account_sessions SET revoked_at = now() WHERE user_id = :u": "42501",
        "INSERT INTO kalillac.account_sessions(id,user_id,token_hash,created_at,expires_at)"
        " VALUES (gen_random_uuid(),:u,'t',now(),now())": "42501",
        "DELETE FROM kalillac.account_sessions WHERE user_id = :u": "42501",
        "UPDATE kalillac.account_recovery_tokens SET consumed_at = now() WHERE user_id = :u": "42501",
        "SELECT 1 FROM kalillac.account_email_verification_tokens": "42501",
    }
    for sql, state in refused.items():
        assert as_runtime(w, sql, u=user) == state, sql


def test_under_e1a_every_runtime_read_of_an_account_still_works_without_the_hash(world):
    """The usage meter, quota, billing and files read the signed-in account through get_signed_in_user
    as R. Under E1a R cannot read password_hash; the User model defers it, so those reads keep working
    and only an access to the hash itself (legacy password paths, never run in V1) is refused."""
    from datetime import datetime, timezone
    from sqlalchemy.exc import ProgrammingError
    from kalillac_db.models import User
    from kalillac_db.repositories.accounts import get_signed_in_user
    w = world
    user, stored = account(w)
    k = key()
    assert issue(w, *k, user, stored)[0] == "issued"
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    with w.runtime_factory() as session, session.begin():
        found = get_signed_in_user(session, k[1], datetime.now(timezone.utc))
        assert found is not None and found.id == user and found.is_active
        assert session.get(User, user) is found
    with w.runtime_factory() as session, session.begin():
        found = get_signed_in_user(session, k[1], datetime.now(timezone.utc))
        with pytest.raises(ProgrammingError) as refused:
            found.password_hash
        assert refused.value.orig.sqlstate == "42501"


def test_rollback_restores_exactly_the_legacy_state(world):
    w = world
    before = (privileges(w), latch(w), logins(w))
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    assert run(w, "rollback", "--apply") == 0
    assert (privileges(w), latch(w), logins(w)) == before
    assert classify(w.owner_factory) == v1_schema.PREPARED and runtime_state(w) == (LEGACY, LEGACY)
    # Back to legacy grants, R cannot even read the latch: the gate refuses before classifying it.
    with pytest.raises(Exception, match="authority_state_unreadable"):
        qualifies(w)


def test_a_failed_service_login_after_commit_rolls_back_automatically(world, capsys):
    w = world
    before = (privileges(w), latch(w), logins(w))
    assert run(w, "activate", "--release-sha", RELEASE, "--apply", verify_service=lambda: False) == 1
    assert "rolling back" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before
    assert json.loads(w.record.read_text().splitlines()[-1])["outcome"] == "failed_and_rolled_back"


def test_open_ingress_refuses_and_changes_nothing(world, capsys):
    w = world
    before = (privileges(w), latch(w), logins(w))
    with w.runtime_engine.connect() as held:                       # An application session is still open.
        held.execute(text("SELECT 1"))
        assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 2
    assert "close ingress" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before


@pytest.mark.parametrize("argv, overrides, message", [
    (("activate", "--release-sha", "abc", "--apply"), None, "40-character"),
    (("activate", "--release-sha", RELEASE, "--apply"), {"service": {"deployment_id": "other"}}, "credential"),
    (("activate", "--release-sha", RELEASE, "--apply"), {"operator": {"role": "kalillac_x"}}, "credential"),
    (("rollback", "--apply"), None, "rollback needs active"),
])
def test_refusals_before_any_change(world, argv, overrides, message, capsys):
    w = world
    before = (privileges(w), latch(w), logins(w))
    assert run(w, *argv, overrides=overrides) == 2
    assert message in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before


def test_s_and_p_may_not_share_a_password(world, capsys):
    w = world
    w.passwords["operator"] = w.passwords["service"]
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 2
    assert latch(w)[0] == "prepared"


def test_activating_twice_is_refused_and_tampering_while_active_stops_startup(world):
    w = world
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 2
    admin_sql(w, f"GRANT INSERT (email) ON kalillac.users TO {w.names['app']}")
    with pytest.raises(Exception, match="inconsistent_schema"):
        qualifies(w)
    admin_sql(w, f"REVOKE INSERT (email) ON kalillac.users FROM {w.names['app']}")
    assert qualifies(w) is not None
    admin_sql(w, f"ALTER ROLE {w.names['service']} NOLOGIN")            # A half-undone activation.
    with pytest.raises(Exception, match="inconsistent_schema"):
        qualifies(w)


@pytest.mark.parametrize("grant", ["SELECT (id) ON kalillac.spaces", "INSERT ON kalillac.spaces"])
def test_under_e1a_a_grant_to_the_registration_role_on_an_unrelated_table_is_still_refused(world, grant):
    w = world
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    assert runtime_state(w)[0] == "final"
    admin_sql(w, f"GRANT {grant} TO {w.registration_role}")
    with pytest.raises(RegistrationUnavailable):
        runtime_state(w)
    admin_sql(w, f"REVOKE {grant} FROM {w.registration_role}")
    assert runtime_state(w)[0] == "final"


def test_a_migration_cannot_run_down_past_an_active_latch(world):
    w = world
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    with pytest.raises(DBAPIError):
        migrate(w, PREVIOUS, down=True)
    assert version(w) == HEAD and latch(w)[0] == "active"


# --- rebind: recovery of a restored database whose latch was active (B3) ----------------------------------------

RECOVERY = "e2-recovery"
RECOVERED_RELEASE = "b" * 40


@pytest.fixture
def restored(world):
    """An ACTIVATED database as a restore leaves it under the fence (deploy/release/restorecheck.py): the latch
    active and bound to the deployment it was taken from, E1a's grants, S and P NOLOGIN but still carrying the
    verifiers they had (a restored credential), no application session. R and A are as the release window leaves
    them before the service starts (rotated, LOGIN behind the traffic fence)."""
    w = world
    assert run(w, "activate", "--release-sha", RELEASE, "--apply") == 0
    w.restored_passwords = dict(w.passwords)
    w.runtime_engine.dispose()
    admin_sql(w, *[f"ALTER ROLE {w.names[role]} NOLOGIN" for role in ("service", "operator")])
    w.passwords = {"service": secret(), "operator": secret()}
    w.environ = {**w.environ, "KALILLAC_DEPLOYMENT_ID": RECOVERY, "KALILLAC_RELEASE_SHA": RECOVERED_RELEASE}
    yield w


def recovery_files(w, **changes):
    return {role: {"deployment_id": RECOVERY, **changes.get(role, {})} for role in ("service", "operator")}


def can_log_in(w, role, password):
    engine = create_engine(w.runtime_engine.url.set(username=w.names[role], password=password),
                           hide_parameters=True, poolclass=__import__("sqlalchemy.pool", fromlist=["NullPool"]).NullPool)
    try:
        with engine.connect() as c:
            return c.scalar(text("SELECT current_user")) == w.names[role]
    except DBAPIError:
        return False
    finally:
        engine.dispose()


def test_a_fenced_restore_of_an_active_latch_is_refused_by_the_classifier_and_every_other_command(restored, capsys):
    # The incompatibility this command resolves: the classifier accepts an active latch only with S and P logins,
    # so the fenced restore is refused by startup, check, activate and rollback alike, and stays refused.
    w = restored
    with pytest.raises(Exception, match="inconsistent_schema"):
        classify(w.owner_factory)
    for argv in (("check",), ("activate", "--release-sha", RECOVERED_RELEASE, "--apply"), ("rollback", "--apply")):
        assert run(w, *argv, overrides=recovery_files(w)) == 2
    assert "the classifier refuses the catalog (inconsistent_schema)" in capsys.readouterr().out
    with pytest.raises(Exception):
        qualifies(w)


def test_rebind_binds_the_restore_to_the_recovery_deployment_with_new_credentials_only(restored, capsys):
    w = restored
    before = (privileges(w), latch(w), logins(w))
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, overrides=recovery_files(w)) == 0    # dry run
    assert (privileges(w), latch(w), logins(w)) == before
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w)) == 0
    assert latch(w) == ("active", v1_schema.AUTHORITY_VERSION, RECOVERY, RECOVERED_RELEASE)
    assert logins(w) == {w.names["service"]: True, w.names["operator"]: True, w.names["executor"]: False}
    assert privileges(w) == before[0] and runtime_state(w) == (FINAL, FINAL)       # E1a untouched
    assert classify(w.owner_factory) == v1_schema.ACTIVE
    for role in ("service", "operator"):
        assert can_log_in(w, role, w.passwords[role])
        assert not can_log_in(w, role, w.restored_passwords[role])                 # the restored credential is dead
    assert qualifies(w) is not None                                                # the recovery binding qualifies
    for change in ({"KALILLAC_DEPLOYMENT_ID": DEPLOYMENT}, {"KALILLAC_RELEASE_SHA": RELEASE}):
        with pytest.raises(Exception, match="authority_binding_mismatch"):        # the restored binding does not
            qualifies(w, change)
    records = [json.loads(line) for line in w.record.read_text().splitlines()]
    assert records[-1]["action"] == "v1_transition_rebind" and records[-1]["outcome"] == "applied"
    assert records[-1]["deployment_id"] == RECOVERY and records[-1]["release_sha"] == RECOVERED_RELEASE
    assert not any(p in w.record.read_text() for p in (*w.passwords.values(), *w.restored_passwords.values()))


@pytest.mark.parametrize("case, message", [
    ("same_deployment", "recovery deployment"),
    ("restored_service_password", "restored with the database"),
    ("restored_password_in_the_other_file", "restored with the database"),
    ("service_login_open", "restore fence"),
    ("operator_login_open", "restore fence"),
    ("application_session_open", "close ingress"),
    ("credential_for_another_deployment", "credential"),
])
def test_rebind_refusals_change_nothing(restored, case, message, capsys):
    w = restored
    overrides = recovery_files(w)
    if case == "same_deployment":
        w.environ = {**w.environ, "KALILLAC_DEPLOYMENT_ID": DEPLOYMENT}
        overrides = {}
    elif case == "restored_service_password":
        w.passwords["service"] = w.restored_passwords["service"]
    elif case == "restored_password_in_the_other_file":
        w.passwords["operator"] = w.restored_passwords["service"]
    elif case == "service_login_open":
        admin_sql(w, f"ALTER ROLE {w.names['service']} LOGIN")
    elif case == "operator_login_open":
        admin_sql(w, f"ALTER ROLE {w.names['operator']} LOGIN")
    elif case == "credential_for_another_deployment":
        overrides = recovery_files(w, operator={"deployment_id": DEPLOYMENT})
    before = (privileges(w), latch(w), logins(w))
    if case == "application_session_open":
        with w.runtime_engine.connect() as held:
            held.execute(text("SELECT 1"))
            assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=overrides) == 2
    else:
        assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=overrides) == 2
    assert message in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before
    assert json.loads(w.record.read_text().splitlines()[-1])["outcome"] == "refused"


def test_rebind_refuses_a_latch_that_was_never_active(world, capsys):
    w = world
    w.runtime_engine.dispose()
    w.environ = {**w.environ, "KALILLAC_DEPLOYMENT_ID": RECOVERY}
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply",
               overrides={r: {"deployment_id": RECOVERY} for r in ("service", "operator")}) == 2
    assert "rebind needs a restored active latch" in capsys.readouterr().out
    assert latch(w)[0] == "prepared" and not any(logins(w).values())


def test_a_rebind_whose_service_login_then_fails_is_fenced_again(restored, capsys):
    w = restored
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
               verify_service=lambda: False) == 1
    assert "NOLOGIN again" in capsys.readouterr().out
    assert logins(w) == {w.names["service"]: False, w.names["operator"]: False, w.names["executor"]: False}
    for role in ("service", "operator"):
        assert not can_log_in(w, role, w.passwords[role])
    with pytest.raises(Exception, match="inconsistent_schema"):                    # nothing V1 can start
        classify(w.owner_factory)
    assert json.loads(w.record.read_text().splitlines()[-1])["outcome"] == "failed_and_refenced"


# --- rebind interrupted, then resumed (the restore handoff, deploy/release/restore-handoff.sh) ---------------------


class Interrupted(BaseException):
    """The operator's process ends after the rebind committed, before its service login was verified."""


def interrupted_rebind(w):
    def die():
        raise Interrupted()
    with pytest.raises(Interrupted):
        run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w), verify_service=die)
    assert latch(w) == ("active", v1_schema.AUTHORITY_VERSION, RECOVERY, RECOVERED_RELEASE)
    assert logins(w)[w.names["service"]] and logins(w)[w.names["operator"]]
    assert "outcome" not in json.loads(w.record.read_text().splitlines()[-1])       # no outcome was recorded


def test_a_rebind_interrupted_after_its_commit_is_resumed_and_verified(restored, capsys):
    w = restored
    interrupted_rebind(w)
    before = (privileges(w), latch(w), logins(w))
    verified = []
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
               verify_service=lambda: verified.append(1) or True) == 0
    assert '"resumed": true' in capsys.readouterr().out and verified == [1]
    assert (privileges(w), latch(w), logins(w)) == before                           # nothing changed
    assert json.loads(w.record.read_text().splitlines()[-1])["outcome"] == "resumed"
    assert qualifies(w) is not None


def test_a_resumed_rebind_whose_service_login_fails_is_fenced_again_and_can_then_be_redone(restored, capsys):
    w = restored
    interrupted_rebind(w)
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
               verify_service=lambda: False) == 1
    assert not any(logins(w).values())
    with pytest.raises(Exception, match="inconsistent_schema"):
        classify(w.owner_factory)
    # Fenced again (no password at all): the same deployment rebinds it once more with its own files.
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
               verify_service=lambda: True) == 0
    assert latch(w) == ("active", v1_schema.AUTHORITY_VERSION, RECOVERY, RECOVERED_RELEASE)
    for role in ("service", "operator"):
        assert can_log_in(w, role, w.passwords[role])
        assert not can_log_in(w, role, w.restored_passwords[role])
    assert json.loads(w.record.read_text().splitlines()[-1])["outcome"] == "applied"


def test_an_interrupted_rebind_is_not_resumed_with_other_credentials(restored, capsys):
    w = restored
    interrupted_rebind(w)
    before = (privileges(w), latch(w), logins(w))
    w.passwords = {"service": secret(), "operator": secret()}                      # not the ones it bound
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
               verify_service=lambda: True) == 2
    assert "not as this deployment's interrupted rebind left them" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before


def test_an_interrupted_rebind_is_not_resumed_for_another_release(restored, capsys):
    w = restored
    interrupted_rebind(w)
    assert run(w, "rebind", "--release-sha", "c" * 40, "--apply", overrides=recovery_files(w),
               verify_service=lambda: True) == 2
    assert "not as this deployment's interrupted rebind left them" in capsys.readouterr().out


def test_the_restored_binding_is_never_taken_for_an_interrupted_rebind(restored, capsys):
    """A rebind intent recorded under the RESTORED deployment's name does not let that binding be reused: its S
    and P still carry the restored verifiers."""
    w = restored
    w.environ = {**w.environ, "KALILLAC_DEPLOYMENT_ID": DEPLOYMENT}
    with w.record.open("a") as record:
        record.write(json.dumps({"action": "v1_transition_rebind", "phase": "intent", "deployment_id": DEPLOYMENT})
                     + "\n")
    before = (privileges(w), latch(w), logins(w))
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides={}) == 2
    # B4: an intent without this rebind's bindings (release, target, credential files) never authorizes it.
    assert "not as this deployment's interrupted rebind left them" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w)) == before


# --- refence: a halted restore handoff fences S and P of its own committed rebind (B3) ---------------------------


def stored_verifiers(w):
    with w.admin_engine.connect() as c:
        return dict(c.execute(text("SELECT rolname, rolpassword FROM pg_authid WHERE rolname = ANY(:r)"),
                              {"r": [w.names["service"], w.names["operator"]]}).all())


def test_refence_never_erases_the_verifiers_restored_with_s_and_p(restored, capsys):
    # The latch is still the restored binding: refence refuses, so rebind can still compare new passwords against
    # the restored verifiers (a restored password is never accepted as a new one).
    w = restored
    before = (latch(w), logins(w), stored_verifiers(w))
    assert all(before[2].values())
    assert run(w, "refence", "--apply") == 2
    assert "latch is not bound to it" in capsys.readouterr().out
    assert (latch(w), logins(w), stored_verifiers(w)) == before
    assert json.loads(w.record.read_text().splitlines()[-1])["outcome"] == "refused"


def test_refence_fences_this_deployments_committed_rebind(restored, capsys):
    w = restored
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w)) == 0
    assert run(w, "refence") == 0                                                   # dry run: nothing changes
    assert logins(w)[w.names["service"]] and logins(w)[w.names["operator"]]
    assert run(w, "refence", "--apply") == 0
    assert not any(logins(w).values()) and not any(stored_verifiers(w).values())
    for role in ("service", "operator"):
        assert not can_log_in(w, role, w.passwords[role])
    with pytest.raises(Exception, match="inconsistent_schema"):                    # nothing V1 can start
        classify(w.owner_factory)
    assert latch(w) == ("active", v1_schema.AUTHORITY_VERSION, RECOVERY, RECOVERED_RELEASE)



# --- B4: after S and P are fenced again, only the same release, target and credential files may redo the rebind -


def refenced_rebind(w):
    """A rebind of the recovery deployment interrupted after its commit, then fenced again (a halted handoff)."""
    interrupted_rebind(w)
    assert run(w, "refence", "--apply") == 0
    assert not any(logins(w).values()) and not any(stored_verifiers(w).values())


@pytest.mark.parametrize("case", ["restored_passwords", "restored_password_in_one_file", "substituted_credentials",
                                  "changed_release", "previously_refused_operation"])
def test_a_refenced_rebind_is_redone_only_on_its_own_authority(restored, case, capsys):
    w = restored
    refenced_rebind(w)
    release = RECOVERED_RELEASE
    if case == "restored_passwords":
        w.passwords = dict(w.restored_passwords)       # the verifiers that could have refused them are gone
    elif case == "restored_password_in_one_file":
        w.passwords["operator"] = w.restored_passwords["operator"]
    elif case == "substituted_credentials":
        w.passwords = {"service": secret(), "operator": secret()}
    elif case == "changed_release":
        release = "c" * 40
    elif case == "previously_refused_operation":
        # The committed rebind's own outcome recorded as refused: it no longer authorizes anything.
        entries = [json.loads(line) for line in w.record.read_text().splitlines()]
        intent = next(e for e in reversed(entries) if e["action"] == "v1_transition_rebind" and e["phase"] == "intent")
        with w.record.open("a") as record:
            record.write(json.dumps({**intent, "phase": "outcome", "outcome": "refused"}) + chr(10))
    before = (privileges(w), latch(w), logins(w), stored_verifiers(w))
    assert run(w, "rebind", "--release-sha", release, "--apply", overrides=recovery_files(w),
               verify_service=lambda: True) == 2
    assert "not as this deployment's interrupted rebind left them" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w), stored_verifiers(w)) == before
    for role in ("service", "operator"):
        assert not can_log_in(w, role, w.passwords[role])
        assert not can_log_in(w, role, w.restored_passwords[role])


def test_a_refenced_rebind_is_redone_with_its_own_files_and_records_no_credential(restored, capsys):
    w = restored
    refenced_rebind(w)
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
               verify_service=lambda: True) == 0
    assert latch(w) == ("active", v1_schema.AUTHORITY_VERSION, RECOVERY, RECOVERED_RELEASE)
    for role in ("service", "operator"):
        assert can_log_in(w, role, w.passwords[role])
        assert not can_log_in(w, role, w.restored_passwords[role])
    text_ = w.record.read_text()
    entries = [json.loads(line) for line in text_.splitlines()]
    rebinds = [e for e in entries if e["action"] == "v1_transition_rebind"]
    assert all(e.get("target") and e.get("credential_digest") and e.get("operation_id") for e in rebinds)
    assert not any(p in text_ for p in (*w.passwords.values(), *w.restored_passwords.values()))
    assert "SCRAM-SHA-256" not in text_ and "postgresql" not in text_


# --- the qualified restore target; one read of each credential file; refence without --apply --------------------


def _no_restore_command_recorded(w):
    return all(json.loads(line)["action"] == "v1_transition_activate" for line in w.record.read_text().splitlines())


def test_a_substituted_database_or_cluster_is_refused_before_anything_is_recorded_or_changed(restored, capsys):
    w = restored
    before = (privileges(w), latch(w), logins(w), stored_verifiers(w))
    qualified = transition._target_identity(w.admin_engine)
    elsewhere = w.admin_engine.url.set(database="postgres")              # another database of the same cluster
    probe = create_engine(elsewhere, hide_parameters=True)
    try:
        assert transition._target_identity(probe) != qualified
    finally:
        probe.dispose()
    for argv in (("rebind", "--release-sha", RECOVERED_RELEASE, "--apply"), ("refence", "--apply"),
                 ("rebind", "--release-sha", RECOVERED_RELEASE), ("refence",)):
        assert run(w, *argv, overrides=recovery_files(w), admin_url=elsewhere, expect_target=qualified) == 2
        assert "does not reach the qualified restore target" in capsys.readouterr().out
    system, oid = qualified.split(":")
    for other in (f"{system}:{int(oid) + 1}", f"{int(system) + 1}:{oid}"):          # another database; cluster
        assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w),
                   expect_target=other) == 2
        assert "does not reach the qualified restore target" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w), stored_verifiers(w)) == before
    assert _no_restore_command_recorded(w)


def test_refence_without_apply_leaves_every_live_session_and_login(restored, capsys):
    from sqlalchemy.pool import NullPool
    w = restored
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", overrides=recovery_files(w)) == 0
    capsys.readouterr()
    engine = create_engine(w.runtime_engine.url.set(username=w.names["service"], password=w.passwords["service"]),
                           hide_parameters=True, poolclass=NullPool)
    try:
        with engine.connect() as held:
            pid = held.scalar(text("SELECT pg_backend_pid()"))
            before = (latch(w), logins(w), stored_verifiers(w))
            assert run(w, "refence") == 0                                     # dry run
            assert json.loads(capsys.readouterr().out.splitlines()[-1])["sessions_to_end"] >= 1
            assert held.scalar(text("SELECT pg_backend_pid()")) == pid        # the session was not ended
            assert (latch(w), logins(w), stored_verifiers(w)) == before
            assert can_log_in(w, "service", w.passwords["service"])
            assert run(w, "refence", "--apply") == 0
            assert json.loads(capsys.readouterr().out.splitlines()[-1])["sessions_ended"] >= 1
            with pytest.raises(DBAPIError):
                held.scalar(text("SELECT 1"))
    finally:
        engine.dispose()
    assert not any(logins(w).values()) and not any(stored_verifiers(w).values())


def swapping_reader(first, later):
    """read_file whose first read of each file returns `first`, every later read `later` (the file replaced)."""
    served = set()

    def read(path, ceiling):
        if path in served:
            return later[path]
        served.add(path)
        return first[path]
    return read


def _files(w, passwords):
    return {role: credential(w, role, deployment_id=RECOVERY, password=passwords[role])
            for role in ("service", "operator")}


def test_a_credential_file_replaced_during_the_rebind_is_never_installed(restored):
    w = restored
    substitute = {"service": secret(), "operator": secret()}
    reader = swapping_reader(_files(w, w.passwords), _files(w, substitute))
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", read_file=reader,
               verify_service=lambda: True) == 0
    for role in ("service", "operator"):
        assert can_log_in(w, role, w.passwords[role])
        assert not can_log_in(w, role, substitute[role])


def test_a_retry_installs_exactly_the_credential_files_its_authority_was_checked_on(restored, capsys):
    w = restored
    refenced_rebind(w)
    substitute = {"service": secret(), "operator": secret()}
    # Checked on this deployment's own files, then the files replaced: the own files are installed.
    reader = swapping_reader(_files(w, w.passwords), _files(w, substitute))
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", read_file=reader,
               verify_service=lambda: True) == 0
    for role in ("service", "operator"):
        assert can_log_in(w, role, w.passwords[role])
        assert not can_log_in(w, role, substitute[role])


def test_a_retry_whose_files_are_substituted_before_the_check_is_refused_whatever_follows(restored, capsys):
    w = restored
    refenced_rebind(w)
    substitute = {"service": secret(), "operator": secret()}
    before = (privileges(w), latch(w), logins(w), stored_verifiers(w))
    # Substituted files at the check, the own files only afterwards: refused, nothing installed.
    reader = swapping_reader(_files(w, substitute), _files(w, w.passwords))
    assert run(w, "rebind", "--release-sha", RECOVERED_RELEASE, "--apply", read_file=reader,
               verify_service=lambda: True) == 2
    assert "not as this deployment's interrupted rebind left them" in capsys.readouterr().out
    assert (privileges(w), latch(w), logins(w), stored_verifiers(w)) == before

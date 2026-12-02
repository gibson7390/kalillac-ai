"""The V1 account authorities take the service gate first, and a deletion request leaves durable outcome evidence
(Phase 4C.3B stage S4: admission boundary AL-1/AL-2; deletion answers AL-3, AL-4, AL-8).

Revision ID: 0031_v1_service_gate
Revises: 0030_service_gate_key_state

PostgreSQL only. Additive: two tables, their guards, one read-only status function, function bodies and grants.

**Deletion outcomes.** Both deletion requests (the customer's `v1_request_own_deletion`, the operator's
`v1_request_deletion`) additionally record, in their own transaction and only on their success path, one row in
`kalillac.account_deletion_outcomes` (the request's identity: its operation id, the account, when, who asked) and one
row per session the request ended in `kalillac.account_deletion_bindings`. Neither table refers to `users` or
`account_sessions`, so the evidence outlives the erasure of both (account ids are never reused, AL-7). The follow-up
state (`required`, then `interrupted` or `complete`) and the completion of erasure are written by the follow-up stage
(S9b); here they start as `required`. `kalillac.v1_deletion_status(token_hash)` (owner E, executable by S only) reads
them, after the gate and the account row (shared, so a request in flight is decided first), and writes nothing. A
binding that no deletion ended is answered only while it is a live, unexpired session.

Existing pending deletions are recorded from what the V1 tables already hold (their deletion event and the sessions
it ended), so every durable deletion has its evidence at this revision.

The accepted lock order is: service gate, then account, recovery state, key state and session rows. Ten V1
authorities lock an account or a session row: sign-in (`v1_issue_session`), session revocation and sign-out, password
reset and change, reset-token issuance, the operator's suspension and reinstatement, and both deletion requests. Each
is replaced by exactly its reviewed body with one statement added at the start:

    PERFORM kalillac.service_gate_shared();

so the gate is held, shared, before the function waits for or holds any of those rows, and every decision it takes
(account state, quarantine, pending deletion, the session insert) is taken with the gate held. Nothing else in any
body changes: the same outcomes, the same account lock, the same order after it. `v1_credential` takes no row lock
and is unchanged. A gate that cannot be taken within the caller's lock timeout raises as any lock timeout does, and
the whole call rolls back.

The V1 executor E gets EXECUTE on the gate function (granted by its owner, the key-maintenance role), which is the
only new right. The functions keep their owner E and their exact ACL (E and S, or E and P). The latch, the runtime
grants and every login are untouched, so this revision applies to a prepared or an active database alike.

Downgrade restores the ten reviewed bodies and removes E's grant and the deletion evidence; it refuses while any
outcome records follow-up or erasure state (written by a later stage), which cannot be rebuilt.
"""
from __future__ import annotations

import hashlib
import importlib.util
import re
from pathlib import Path

from alembic import op

from kalillac_db.migration_roles import (key_maintenance_role, migration_owner_role, v1_security_executor_role,
                                         v1_security_operator_role, v1_security_service_role)

revision = "0031_v1_service_gate"
down_revision = "0030_service_gate_key_state"
branch_labels = depends_on = None

GATE_SIGNATURE = "kalillac.service_gate_shared()"
GATE_STATEMENT = (" -- Stage S4: the service gate, shared, before any account, key-state or session lock.\n"
                  " PERFORM kalillac.service_gate_shared();\n")


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_issuance = _load("v1_0014_for_0031", "0014_v1_session_issuance_epoch.py")
_ending = _load("v1_0018_for_0031", "0018_v1_session_end_authority.py")
_reset = _load("v1_0019_for_0031", "0019_v1_password_reset_authority.py")
_change = _load("v1_0020_for_0031", "0020_v1_password_change_authority.py")
_quarantine = _load("v1_0022_for_0031", "0022_v1_quarantine_authority.py")
_deletion = _load("v1_0023_for_0031", "0023_v1_deletion_request_authority.py")
_credential = _load("v1_0024_for_0031", "0024_v1_recovery_issuance_and_credential.py")
_keys = _load("s4_0030_for_0031", "0030_service_gate_and_key_state.py")

# name -> (regprocedure signature, the reviewed CREATE statement at 0029's head, who else may execute it).
REVIEWED = {
    "v1_revoke_sessions": ("kalillac.v1_revoke_sessions(uuid,uuid,text,text)", _issuance.REVOCATION_FUNCTION, "service"),
    "v1_issue_session": ("kalillac.v1_issue_session(uuid,text,uuid,text,integer)", _issuance.FUNCTION, "service"),
    "v1_end_session": ("kalillac.v1_end_session(uuid,text)", _ending.FUNCTION, "service"),
    "v1_reset_password": ("kalillac.v1_reset_password(uuid,text,text)", _reset.FUNCTION, "service"),
    "v1_change_password": ("kalillac.v1_change_password(uuid,uuid,text,text,text)", _change.FUNCTION, "service"),
    "v1_quarantine": ("kalillac.v1_quarantine(uuid,uuid)", _quarantine.QUARANTINE_FUNCTION, "operator"),
    "v1_reinstate": ("kalillac.v1_reinstate(uuid,uuid)", _quarantine.REINSTATE_FUNCTION, "operator"),
    "v1_request_deletion": ("kalillac.v1_request_deletion(uuid,uuid)", _deletion.REQUEST_FUNCTION, "operator"),
    "v1_request_own_deletion": ("kalillac.v1_request_own_deletion(uuid,uuid,text,text)", _deletion.OWN_FUNCTION,
                                "service"),
    "v1_issue_reset_token": ("kalillac.v1_issue_reset_token(uuid,text,text)", _credential.ISSUE_RESET_FUNCTION,
                             "service"),
}
# The deletion requests' recorded block (AL-4): the request's durable identity and the bindings it ended.
_RECORD = """  -- Stage S4 (AL-4): this request's durable outcome and every live session binding it ended, in this transaction.
  INSERT INTO kalillac.account_deletion_outcomes (request_id, account_id, origin, requested_by_session, requested_at)
   VALUES (p_operation_id, {account}, '{origin}', {session}, v_at);
  INSERT INTO kalillac.account_deletion_bindings (token_hash, request_id, session_id)
   SELECT s.token_hash, p_operation_id, s.id FROM kalillac.account_sessions s
   WHERE s.user_id = {account} AND s.revoked_at = v_at AND s.expires_at > v_at;
"""
RECORDED = {
    "v1_request_own_deletion": (
        "   VALUES (p_operation_id, v_user, 'account_deletion_request', v_at);\n",
        _RECORD.format(account="v_user", origin="customer", session="p_session_id")),
    "v1_request_deletion": (
        "   VALUES (p_operation_id, p_user_id, 'account_deletion_request', v_at);\n",
        _RECORD.format(account="p_user_id", origin="operator", session="NULL")),
}
_STATEMENT = re.compile(r"CREATE (?:OR REPLACE )?FUNCTION (.*? AS )(\$[a-z0-9_]+\$)(.*)\2", re.S)


def _parts(statement):
    match = _STATEMENT.fullmatch(statement)
    if match is None:
        raise RuntimeError("V1_SERVICE_GATE_DEFINITION_INVALID")
    return match.group(1), match.group(2), match.group(3)


def reviewed_body(name):
    return _parts(REVIEWED[name][1])[2]


def gated_body(name):
    body = reviewed_body(name)
    # Exactly one outermost BEGIN (inner blocks are indented): the gate is the function's first statement.
    if body.count("\nBEGIN\n") != 1 or "service_gate" in body:
        raise RuntimeError("V1_SERVICE_GATE_DEFINITION_INVALID")
    body = body.replace("\nBEGIN\n", "\nBEGIN\n" + GATE_STATEMENT, 1)
    if name in RECORDED:
        # The deletion requests: the outcome evidence, immediately after the reviewed body's own audit event and
        # before 'requested' is set, inside the same block (a unique violation there is the body's existing answer).
        anchor, record = RECORDED[name]
        if body.count(anchor) != 1 or "account_deletion_outcomes" in body:
            raise RuntimeError("V1_SERVICE_GATE_DEFINITION_INVALID")
        body = body.replace(anchor, anchor + record, 1)
    return body


def _replace(name, body):
    head, tag, _body = _parts(REVIEWED[name][1])
    return "CREATE OR REPLACE FUNCTION " + head + tag + body + tag


def sha256(body):
    return hashlib.sha256(body.encode()).hexdigest()


REVIEWED_SHA256 = {name: sha256(reviewed_body(name)) for name in REVIEWED}
GATED_SHA256 = {name: sha256(gated_body(name)) for name in REVIEWED}

DELETION_TABLES = ("account_deletion_outcomes", "account_deletion_bindings")
DELETION_TABLE_STATEMENTS = [
    """CREATE TABLE kalillac.account_deletion_outcomes (
 request_id uuid NOT NULL CONSTRAINT pk_account_deletion_outcomes PRIMARY KEY,
 account_id uuid NOT NULL CONSTRAINT uq_account_deletion_outcomes_account UNIQUE,
 origin text NOT NULL CONSTRAINT ck_account_deletion_outcomes_origin
  CHECK ((origin IN ('customer', 'operator', 'recorded')) IS TRUE),
 requested_by_session uuid,
 requested_at timestamptz NOT NULL,
 follow_up text NOT NULL DEFAULT 'required' CONSTRAINT ck_account_deletion_outcomes_follow_up
  CHECK ((follow_up IN ('required', 'interrupted', 'complete')) IS TRUE),
 follow_up_at timestamptz,
 completed_at timestamptz,
 CONSTRAINT ck_account_deletion_outcomes_session CHECK (((origin = 'customer') = (requested_by_session IS NOT NULL)) IS TRUE),
 CONSTRAINT ck_account_deletion_outcomes_follow_up_at CHECK (((follow_up = 'required') = (follow_up_at IS NULL)) IS TRUE),
 CONSTRAINT ck_account_deletion_outcomes_completed CHECK ((completed_at IS NULL OR follow_up = 'complete') IS TRUE))""",
    """CREATE TABLE kalillac.account_deletion_bindings (
 token_hash character varying(64) NOT NULL CONSTRAINT pk_account_deletion_bindings PRIMARY KEY
  CONSTRAINT ck_account_deletion_bindings_token CHECK ((token_hash ~ '^[0-9a-f]{64}$') IS TRUE),
 request_id uuid NOT NULL CONSTRAINT fk_account_deletion_bindings_request
  REFERENCES kalillac.account_deletion_outcomes (request_id) ON DELETE RESTRICT,
 session_id uuid NOT NULL)""",
    "CREATE INDEX ix_account_deletion_bindings_request ON kalillac.account_deletion_bindings (request_id)",
]
# An outcome's identity never changes and it is never removed; its follow-up only moves forward, and erasure is
# recorded once, after a complete follow-up. Bindings never change (0030's immutable guard).
DELETION_GUARD = ("account_deletion_outcomes_guard", """
BEGIN
 IF TG_OP = 'UPDATE' AND NEW.request_id IS NOT DISTINCT FROM OLD.request_id
    AND NEW.account_id IS NOT DISTINCT FROM OLD.account_id AND NEW.origin IS NOT DISTINCT FROM OLD.origin
    AND NEW.requested_by_session IS NOT DISTINCT FROM OLD.requested_by_session
    AND NEW.requested_at IS NOT DISTINCT FROM OLD.requested_at
    AND (OLD.completed_at IS NULL OR NEW.completed_at IS NOT DISTINCT FROM OLD.completed_at)
    AND ((NEW.follow_up = OLD.follow_up AND NEW.follow_up_at IS NOT DISTINCT FROM OLD.follow_up_at)
         OR (OLD.follow_up = 'required' AND NEW.follow_up IN ('interrupted', 'complete'))
         OR (OLD.follow_up = 'interrupted' AND NEW.follow_up IN ('interrupted', 'complete'))) THEN
  RETURN NEW;
 END IF;
 RAISE EXCEPTION USING ERRCODE = 'KL050', MESSAGE = 'KL050';
END
""")
DELETION_TRIGGER_STATEMENTS = [
    "CREATE TRIGGER trg_account_deletion_outcomes_guard BEFORE UPDATE OR DELETE ON kalillac.account_deletion_outcomes"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.account_deletion_outcomes_guard()",
    "CREATE TRIGGER trg_account_deletion_bindings_guard BEFORE UPDATE OR DELETE ON kalillac.account_deletion_bindings"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.key_table_immutable_guard()",
    *(f"CREATE TRIGGER trg_{table}_truncate_guard BEFORE TRUNCATE ON kalillac.{table}"
      " FOR EACH STATEMENT EXECUTE FUNCTION kalillac.key_table_immutable_guard()" for table in DELETION_TABLES),
]
DELETION_TRIGGERS = {"trg_account_deletion_outcomes_guard", "trg_account_deletion_bindings_guard",
                     "trg_account_deletion_outcomes_truncate_guard", "trg_account_deletion_bindings_truncate_guard"}

# The read-only status authority (NR-C9, NR-L6): the gate, then the account row shared, then what is durable.
STATUS_SIGNATURE = "kalillac.v1_deletion_status(text)"
STATUS_BODY = """
DECLARE
 v_account uuid;
 v_deletion timestamptz;
 v_session uuid;
 v_by uuid;
 v_follow text;
 v_completed timestamptz;
BEGIN
 outcome := 'not_authenticated';
 account_id := NULL;
 follow_up := NULL;
 this_session_requested := NULL;
 IF p_token_hash IS NULL OR p_token_hash !~ '^[0-9a-f]{64}$' THEN
  RETURN NEXT;
  RETURN;
 END IF;
 PERFORM kalillac.service_gate_shared();
 -- The account behind the binding: a binding a deletion ended (it outlives the session and the account), or a session.
 SELECT o.account_id INTO v_account FROM kalillac.account_deletion_bindings b
  JOIN kalillac.account_deletion_outcomes o ON o.request_id = b.request_id WHERE b.token_hash = p_token_hash;
 IF NOT FOUND THEN
  SELECT s.user_id INTO v_account FROM kalillac.account_sessions s WHERE s.token_hash = p_token_hash;
  IF NOT FOUND THEN
   RETURN NEXT;
   RETURN;
  END IF;
 END IF;
 -- The account row, shared, while it exists: a transaction that holds it (a request in flight) ends first.
 SELECT u.deletion_requested_at INTO v_deletion FROM kalillac.users u WHERE u.id = v_account FOR SHARE;
 -- What is durable for this binding, read after that lock.
 SELECT b.session_id, o.requested_by_session, o.follow_up, o.completed_at INTO v_session, v_by, v_follow, v_completed
  FROM kalillac.account_deletion_bindings b JOIN kalillac.account_deletion_outcomes o ON o.request_id = b.request_id
  WHERE b.token_hash = p_token_hash;
 IF FOUND THEN
  account_id := v_account;
  this_session_requested := v_by IS NOT NULL AND v_by = v_session;
  IF v_completed IS NOT NULL THEN
   outcome := 'erased';
  ELSE
   outcome := 'pending';
  END IF;
  follow_up := v_follow;
  RETURN NEXT;
  RETURN;
 END IF;
 -- No deletion ended this binding: it may ask only while it is a live, unexpired session of an existing account.
 PERFORM 1 FROM kalillac.account_sessions s WHERE s.token_hash = p_token_hash AND s.user_id = v_account
  AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp();
 IF NOT FOUND THEN
  RETURN NEXT;
  RETURN;
 END IF;
 account_id := v_account;
 this_session_requested := false;
 IF v_deletion IS NULL THEN
  outcome := 'none';
  RETURN NEXT;
  RETURN;
 END IF;
 -- A live session of an account whose deletion is durable but did not end it (restored, or made outside V1).
 SELECT o.follow_up, o.completed_at INTO v_follow, v_completed FROM kalillac.account_deletion_outcomes o
  WHERE o.account_id = v_account;
 outcome := CASE WHEN v_completed IS NOT NULL THEN 'erased' ELSE 'pending' END;
 follow_up := coalesce(v_follow, 'required');
 RETURN NEXT;
 RETURN;
END
"""
STATUS_FUNCTION = ("CREATE FUNCTION kalillac.v1_deletion_status(p_token_hash text)"
                   " RETURNS TABLE(outcome text, account_id uuid, follow_up text, this_session_requested boolean)"
                   " LANGUAGE plpgsql VOLATILE SECURITY DEFINER PARALLEL UNSAFE SET search_path = pg_catalog, pg_temp"
                   " AS $v1_deletion_status$" + STATUS_BODY + "$v1_deletion_status$")
STATUS_SHA256 = sha256(STATUS_BODY)

# Every deletion already durable before this revision: its outcome from the deletion event the body recorded, and
# the sessions it ended (revoked at exactly that time). Recorded as 'recorded': who asked is not known.
BACKFILL_STATEMENTS = [
    """INSERT INTO kalillac.account_deletion_outcomes (request_id, account_id, origin, requested_by_session, requested_at)
 SELECT e.operation_id, u.id, 'recorded', NULL, u.deletion_requested_at FROM kalillac.users u
 JOIN kalillac.account_security_events e ON e.user_id = u.id AND e.event_type = 'account_deletion_request'
  AND e.occurred_at = u.deletion_requested_at
 WHERE u.deletion_requested_at IS NOT NULL""",
    """INSERT INTO kalillac.account_deletion_bindings (token_hash, request_id, session_id)
 SELECT s.token_hash, o.request_id, s.id FROM kalillac.account_deletion_outcomes o
 JOIN kalillac.account_sessions s ON s.user_id = o.account_id AND s.revoked_at = o.requested_at
  AND s.expires_at > o.requested_at""",
]

# Before: every function is exactly its reviewed (or, for the downgrade, gated) body, owned by E and executable by
# E and its one caller; the gate is the reviewed function, owned by the key-maintenance role; E holds (downgrade) or
# does not hold (upgrade) EXECUTE on it. After: the same with the bodies and the grant exchanged.
CHECK = """DO $v1_service_gate_check$
DECLARE
 executor oid := pg_catalog.to_regrole(pg_catalog.quote_ident(%(executor)s));
 maintenance oid := pg_catalog.to_regrole(pg_catalog.quote_ident(%(maintenance)s));
 gate oid := pg_catalog.to_regprocedure('kalillac.service_gate_shared()');
 expected CONSTANT text[] := %(expected)s;
 item text;
 fn oid;
 caller oid;
BEGIN
 IF executor IS NULL OR maintenance IS NULL OR gate IS NULL
  OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid = gate AND p.proowner = maintenance AND p.prosecdef
      AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
      AND pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex') = %(gate_sha256)s)
  OR pg_catalog.has_function_privilege(executor, gate, 'EXECUTE') IS DISTINCT FROM %(granted)s
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x
             WHERE p.oid = gate AND x.grantee = executor AND (x.is_grantable OR x.grantor <> maintenance))
 THEN RAISE EXCEPTION USING MESSAGE = %(message)s;
 END IF;
 IF (pg_catalog.to_regprocedure(%(status)s) IS NOT NULL) IS DISTINCT FROM %(granted)s
  OR (%(granted)s AND (
      NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%(status)s)
       AND p.proowner = executor AND p.prosecdef AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
       AND pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex') = %(status_sha256)s)
      OR EXISTS ((SELECT x.grantee, x.privilege_type, x.is_grantable, x.grantor
                  FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x
                  WHERE p.oid = pg_catalog.to_regprocedure(%(status)s))
                 EXCEPT (VALUES (executor, 'EXECUTE', false, executor),
                                (pg_catalog.to_regrole(pg_catalog.quote_ident(%(service)s))::oid, 'EXECUTE', false, executor)))
      OR (SELECT pg_catalog.count(*) FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x
          WHERE p.oid = pg_catalog.to_regprocedure(%(status)s)) <> 2))
 THEN RAISE EXCEPTION USING MESSAGE = %(message)s;
 END IF;
 FOREACH item IN ARRAY expected LOOP
  fn := pg_catalog.to_regprocedure(pg_catalog.split_part(item, '|', 1));
  caller := pg_catalog.to_regrole(pg_catalog.quote_ident(pg_catalog.split_part(item, '|', 3)));
  IF fn IS NULL OR caller IS NULL
   OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid = fn AND p.proowner = executor AND p.prosecdef
       AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
       AND pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex')
           = pg_catalog.split_part(item, '|', 2))
   OR EXISTS ((SELECT x.grantee, x.privilege_type, x.is_grantable, x.grantor
               FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x WHERE p.oid = fn)
              EXCEPT (VALUES (executor, 'EXECUTE', false, executor), (caller, 'EXECUTE', false, executor)))
   OR (SELECT pg_catalog.count(*) FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x WHERE p.oid = fn) <> 2
  THEN RAISE EXCEPTION USING MESSAGE = %(message)s;
  END IF;
 END LOOP;
END $v1_service_gate_check$"""


def _names():
    return {"owner": migration_owner_role(), "executor": v1_security_executor_role(),
            "service": v1_security_service_role(), "operator": v1_security_operator_role(),
            "maintenance": key_maintenance_role()}


def _check(names, digests, granted, message):
    expected = ", ".join("'" + REVIEWED[name][0] + "|" + digests[name] + "|" + names[REVIEWED[name][2]] + "'"
                         for name in REVIEWED)
    return CHECK % {"executor": "'" + names["executor"] + "'", "maintenance": "'" + names["maintenance"] + "'",
                    "expected": "ARRAY[" + expected + "]::text[]", "granted": "true" if granted else "false",
                    "gate_sha256": "'" + _keys.source_sha256("service_gate_shared") + "'",
                    "status": "'" + STATUS_SIGNATURE + "'", "status_sha256": "'" + STATUS_SHA256 + "'",
                    "service": "'" + names["service"] + "'",
                    "message": "'" + message + "'"}


def upgrade_statements(names):
    """Every statement 0031 runs, in order, for validated role names."""
    executor, owner, maintenance = names["executor"], names["owner"], names["maintenance"]
    return [
        _check(names, REVIEWED_SHA256, False, "V1_SERVICE_GATE_PREREQUISITE_INVALID"),
        # Only its owner may grant the gate; the chain M->O->K is SET-only.
        f"SET ROLE {maintenance}",
        f"GRANT EXECUTE ON FUNCTION {GATE_SIGNATURE} TO {executor}",
        f"SET ROLE {owner}",
        # The deletion evidence: the owner's tables and guards; E may read and add rows, nobody else anything.
        *DELETION_TABLE_STATEMENTS,
        f"CREATE FUNCTION kalillac.{DELETION_GUARD[0]}() RETURNS trigger LANGUAGE plpgsql"
        f" SET search_path = pg_catalog, pg_temp AS $s4_guard${DELETION_GUARD[1]}$s4_guard$",
        f"REVOKE ALL ON FUNCTION kalillac.{DELETION_GUARD[0]}() FROM PUBLIC",
        *DELETION_TRIGGER_STATEMENTS,
        *(f"GRANT SELECT, INSERT ON kalillac.{table} TO {executor}" for table in DELETION_TABLES),
        *BACKFILL_STATEMENTS,
        # Temporary: E needs CREATE to replace its functions.
        f"GRANT CREATE ON SCHEMA kalillac TO {executor}",
        f"SET ROLE {executor}",
        *(_replace(name, gated_body(name)) for name in REVIEWED),
        STATUS_FUNCTION,
        f"REVOKE ALL ON FUNCTION {STATUS_SIGNATURE} FROM PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {STATUS_SIGNATURE} TO {names['service']}",
        f"SET ROLE {owner}",
        f"REVOKE CREATE ON SCHEMA kalillac FROM {executor}",
        _check(names, GATED_SHA256, True, "V1_SERVICE_GATE_POSTCONDITION_INVALID"),
    ]


def downgrade_statements(names):
    executor, owner, maintenance = names["executor"], names["owner"], names["maintenance"]
    return [
        _check(names, GATED_SHA256, True, "V1_SERVICE_GATE_DOWNGRADE_INVALID"),
        f"GRANT CREATE ON SCHEMA kalillac TO {executor}",
        f"SET ROLE {executor}",
        f"DROP FUNCTION {STATUS_SIGNATURE}",
        *(_replace(name, reviewed_body(name)) for name in REVIEWED),
        f"SET ROLE {owner}",
        *(f"DROP TABLE kalillac.{table}" for table in reversed(DELETION_TABLES)),
        f"DROP FUNCTION kalillac.{DELETION_GUARD[0]}()",
        f"REVOKE CREATE ON SCHEMA kalillac FROM {executor}",
        f"SET ROLE {maintenance}",
        f"REVOKE EXECUTE ON FUNCTION {GATE_SIGNATURE} FROM {executor}",
        f"SET ROLE {owner}",
        _check(names, REVIEWED_SHA256, False, "V1_SERVICE_GATE_DOWNGRADE_INVALID"),
    ]


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    for statement in upgrade_statements(_names()):
        op.execute(statement)


def downgrade():
    if op.get_context().as_sql:
        # Offline SQL cannot see the catalog it would change.
        raise RuntimeError("V1_SERVICE_GATE_OFFLINE_DOWNGRADE_UNSUPPORTED")
    if op.get_context().dialect.name != "postgresql":
        return
    import sqlalchemy as sa
    # Follow-up and erasure state belong to a later stage and cannot be rebuilt from the V1 tables: never discarded.
    if op.get_bind().execute(sa.text("SELECT count(*) FROM kalillac.account_deletion_outcomes"
                                     " WHERE follow_up <> 'required' OR completed_at IS NOT NULL")).scalar_one():
        raise RuntimeError("V1_DELETION_OUTCOMES_DOWNGRADE_REFUSED")
    for statement in downgrade_statements(_names()):
        op.execute(statement)

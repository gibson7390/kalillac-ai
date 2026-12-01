"""The V1 account authorities take the service gate first (Phase 4C.3B stage S4, admission boundary AL-1/AL-2).

Revision ID: 0031_v1_service_gate
Revises: 0030_service_gate_key_state

PostgreSQL only; functions and one grant only (no table, column, index, trigger, role, membership or data).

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

Downgrade restores the ten reviewed bodies and removes E's grant.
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
    return body.replace("\nBEGIN\n", "\nBEGIN\n" + GATE_STATEMENT, 1)


def _replace(name, body):
    head, tag, _body = _parts(REVIEWED[name][1])
    return "CREATE OR REPLACE FUNCTION " + head + tag + body + tag


def sha256(body):
    return hashlib.sha256(body.encode()).hexdigest()


REVIEWED_SHA256 = {name: sha256(reviewed_body(name)) for name in REVIEWED}
GATED_SHA256 = {name: sha256(gated_body(name)) for name in REVIEWED}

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
        # Temporary: E needs CREATE to replace its functions.
        f"GRANT CREATE ON SCHEMA kalillac TO {executor}",
        f"SET ROLE {executor}",
        *(_replace(name, gated_body(name)) for name in REVIEWED),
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
        *(_replace(name, reviewed_body(name)) for name in REVIEWED),
        f"SET ROLE {owner}",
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
    for statement in downgrade_statements(_names()):
        op.execute(statement)

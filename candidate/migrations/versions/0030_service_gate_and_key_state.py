"""Service gate, account key state and the fixed key functions (Phase 4C.3B stage S4). No content is encrypted.

Revision ID: 0030_service_gate_key_state
Revises: 0029_account_preferences

PostgreSQL only; additive. It installs:

* `kalillac.service_gate`: one row. Every admission takes it shared before any lower-class lock (account, key state,
  session rows) through `kalillac.service_gate_shared()`; a closure takes it exclusively (later stages).
* `kalillac.content_deployment`, `content_key_versions`, `account_key_state` (the monotonic bigint
  `key_state_generation`, never the 16-byte process key epoch), `account_data_keys` (with `wrap_epoch`) and
  `account_key_rotations`: the reviewed inventory, without the reservation columns the resolution removed.
* Guards the database enforces whatever a caller does: every CHECK is `(...) IS TRUE`; two deferred foreign keys make
  an account's first key row and its generation row commit together or not at all; a deferred consistency trigger
  requires exactly the version the generation row names to be the account's `writable` key; update guards allow only
  the reviewed transitions (versions and the generation move forward by exactly one step, key identity never changes,
  `retired` is terminal and holds no material); nothing is deleted.
* Eight SECURITY DEFINER functions with `search_path = pg_catalog, pg_temp`, owned by the operator-provisioned
  key-maintenance role K (KALILLAC_KEY_MAINTENANCE_ROLE: NOLOGIN, NOINHERIT, reachable only through the operator's
  single owner->K SET edge, as the V1 executor is) and executable by nobody else unless granted below:
  `service_gate_shared`, `ensure_account_key`, `create_account_key`, `switch_write_version`, `rewrap_account_key`,
  `retire_account_key`, `initialize_content_deployment`, `register_key_version`.

Grants. The runtime role gets SELECT on the five key tables and EXECUTE on `service_gate_shared` and
`ensure_account_key` only: no INSERT, UPDATE or DELETE anywhere here, so it cannot write a key table, lock the
generation row (a locking read needs UPDATE on a column), call the switch, or touch a trigger. K gets exactly what its
functions use. PUBLIC, the registration role and the V1 roles get nothing (0031 gives the V1 executor the gate).

Expected refusals are returned as outcomes, never raised. Raised, with a fixed SQLSTATE and no detail:
KL006 (the transaction is not Read Committed), KL040 (the gate row is missing), KL050 (a change the guards refuse),
KL051 (key state inconsistent at commit), KL052 (retirement while a ciphertext column exists: the reference scan of
the later stage is required first), KL053 (the switch's target version is not the account's readable key).

Downgrade drops everything, and refuses while any key row exists (keys are never deleted to step down).
"""
from __future__ import annotations

import hashlib

from alembic import op
import sqlalchemy as sa

from kalillac_db.migration_roles import key_maintenance_role, migration_app_role, migration_owner_role

revision = "0030_service_gate_key_state"
down_revision = "0029_account_preferences"
branch_labels = depends_on = None

KEY_TABLES = ("content_deployment", "content_key_versions", "account_key_state", "account_data_keys",
              "account_key_rotations")
TABLES = ("service_gate",) + KEY_TABLES

TABLE_STATEMENTS = [
    """CREATE TABLE kalillac.service_gate (
 id smallint NOT NULL CONSTRAINT pk_service_gate PRIMARY KEY CONSTRAINT ck_service_gate_single CHECK ((id = 1) IS TRUE),
 gate_anchor smallint CONSTRAINT ck_service_gate_anchor_null CHECK ((gate_anchor IS NULL) IS TRUE),
 changed_at timestamptz NOT NULL DEFAULT now())""",
    "INSERT INTO kalillac.service_gate (id) VALUES (1)",
    """CREATE TABLE kalillac.content_deployment (
 singleton boolean NOT NULL DEFAULT true CONSTRAINT pk_content_deployment PRIMARY KEY
  CONSTRAINT ck_content_deployment_singleton CHECK ((singleton) IS TRUE),
 deployment_id uuid NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE kalillac.content_key_versions (
 kek_version text NOT NULL CONSTRAINT pk_content_key_versions PRIMARY KEY
  CONSTRAINT ck_content_key_versions_name CHECK ((kek_version ~ '^kek-v[1-9][0-9]{0,8}$') IS TRUE),
 kcv bytea NOT NULL CONSTRAINT ck_content_key_versions_kcv CHECK ((octet_length(kcv) = 16) IS TRUE),
 state text NOT NULL CONSTRAINT ck_content_key_versions_state CHECK ((state IN ('active', 'decrypt', 'retired')) IS TRUE),
 provisioning_id uuid NOT NULL CONSTRAINT uq_content_key_versions_provisioning UNIQUE,
 created_at timestamptz NOT NULL DEFAULT now(),
 retired_at timestamptz,
 CONSTRAINT ck_content_key_versions_retired CHECK (((state = 'retired') = (retired_at IS NOT NULL)) IS TRUE))""",
    "CREATE UNIQUE INDEX uq_content_key_versions_active ON kalillac.content_key_versions ((true)) WHERE state = 'active'",
    """CREATE TABLE kalillac.account_key_state (
 user_id uuid NOT NULL CONSTRAINT pk_account_key_state PRIMARY KEY
  CONSTRAINT fk_account_key_state_user REFERENCES kalillac.users (id) ON DELETE RESTRICT,
 write_dek_version integer NOT NULL CONSTRAINT ck_account_key_state_version CHECK ((write_dek_version >= 1) IS TRUE),
 key_state_generation bigint NOT NULL
  CONSTRAINT ck_account_key_state_generation CHECK ((key_state_generation >= 1) IS TRUE),
 updated_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE kalillac.account_data_keys (
 user_id uuid NOT NULL CONSTRAINT fk_account_data_keys_user REFERENCES kalillac.users (id) ON DELETE RESTRICT,
 dek_version integer NOT NULL CONSTRAINT ck_account_data_keys_version CHECK ((dek_version >= 1) IS TRUE),
 state text NOT NULL CONSTRAINT ck_account_data_keys_state CHECK ((state IN ('writable', 'readable', 'retired')) IS TRUE),
 kek_version text CONSTRAINT fk_account_data_keys_kek REFERENCES kalillac.content_key_versions (kek_version),
 wrap_epoch bytea,
 wrap_nonce bytea,
 wrapped_dek bytea,
 created_at timestamptz NOT NULL DEFAULT now(),
 state_changed_at timestamptz NOT NULL DEFAULT now(),
 CONSTRAINT pk_account_data_keys PRIMARY KEY (user_id, dek_version),
 CONSTRAINT ck_account_data_keys_retired CHECK (((state = 'retired') = (wrapped_dek IS NULL)) IS TRUE),
 CONSTRAINT ck_account_data_keys_material CHECK (((wrapped_dek IS NULL) = (wrap_nonce IS NULL)
  AND (wrapped_dek IS NULL) = (wrap_epoch IS NULL) AND (wrapped_dek IS NULL) = (kek_version IS NULL)) IS TRUE),
 CONSTRAINT ck_account_data_keys_lengths CHECK ((wrapped_dek IS NULL OR (octet_length(wrapped_dek) = 48
  AND octet_length(wrap_nonce) = 12 AND octet_length(wrap_epoch) = 16)) IS TRUE))""",
    "CREATE UNIQUE INDEX uq_account_data_keys_writable ON kalillac.account_data_keys (user_id) WHERE state = 'writable'",
    # An account's key rows and its generation row exist together or not at all (checked at commit).
    """ALTER TABLE kalillac.account_data_keys ADD CONSTRAINT fk_account_data_keys_state
 FOREIGN KEY (user_id) REFERENCES kalillac.account_key_state (user_id) DEFERRABLE INITIALLY DEFERRED""",
    """ALTER TABLE kalillac.account_key_state ADD CONSTRAINT fk_account_key_state_write_key
 FOREIGN KEY (user_id, write_dek_version) REFERENCES kalillac.account_data_keys (user_id, dek_version)
 DEFERRABLE INITIALLY DEFERRED""",
    """CREATE TABLE kalillac.account_key_rotations (
 rotation_id uuid NOT NULL CONSTRAINT pk_account_key_rotations PRIMARY KEY,
 user_id uuid NOT NULL CONSTRAINT fk_account_key_rotations_user REFERENCES kalillac.users (id) ON DELETE RESTRICT,
 from_version integer NOT NULL CONSTRAINT ck_account_key_rotations_from CHECK ((from_version >= 1) IS TRUE),
 to_version integer NOT NULL,
 reason text NOT NULL CONSTRAINT ck_account_key_rotations_reason
  CHECK ((reason IN ('budget', 'compromise', 'policy', 'post_unlock', 'compaction')) IS TRUE),
 phase text NOT NULL CONSTRAINT ck_account_key_rotations_phase
  CHECK ((phase IN ('created', 'switched', 'converting', 'retiring', 'done', 'abandoned')) IS TRUE),
 started_at timestamptz NOT NULL,
 updated_at timestamptz NOT NULL,
 switched_generation bigint,
 switched_at timestamptz,
 CONSTRAINT ck_account_key_rotations_order CHECK ((to_version = from_version + 1) IS TRUE),
 CONSTRAINT ck_account_key_rotations_times CHECK ((updated_at >= started_at) IS TRUE),
 CONSTRAINT ck_account_key_rotations_switched CHECK (((switched_generation IS NULL) = (switched_at IS NULL)
  AND (switched_generation IS NULL) = (phase IN ('created', 'abandoned'))
  AND (switched_generation IS NULL OR switched_generation >= 2)) IS TRUE))""",
    # One audit record per generation of an account: a successful switch is recorded exactly once.
    "CREATE UNIQUE INDEX uq_account_key_rotations_generation ON kalillac.account_key_rotations (user_id, switched_generation)"
    " WHERE switched_generation IS NOT NULL",
]

# Guards: ordinary (not SECURITY DEFINER) trigger functions owned by the tables' owner, executable by nobody directly.
GUARD_FUNCTIONS = {
    "account_key_state_guard": """
BEGIN
 IF TG_OP = 'UPDATE' AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id
    AND NEW.write_dek_version = OLD.write_dek_version + 1
    AND NEW.key_state_generation = OLD.key_state_generation + 1 THEN
  RETURN NEW;
 END IF;
 RAISE EXCEPTION USING ERRCODE = 'KL050', MESSAGE = 'KL050';
END
""",
    "account_data_keys_guard": """
BEGIN
 IF TG_OP = 'UPDATE' AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id
    AND NEW.dek_version IS NOT DISTINCT FROM OLD.dek_version
    AND NEW.created_at IS NOT DISTINCT FROM OLD.created_at THEN
  -- A state step that keeps the material: readable <-> writable only by the switch's two statements.
  IF NEW.state IS DISTINCT FROM OLD.state AND OLD.state <> 'retired' AND NEW.state <> 'retired'
     AND NEW.kek_version IS NOT DISTINCT FROM OLD.kek_version AND NEW.wrap_epoch IS NOT DISTINCT FROM OLD.wrap_epoch
     AND NEW.wrap_nonce IS NOT DISTINCT FROM OLD.wrap_nonce AND NEW.wrapped_dek IS NOT DISTINCT FROM OLD.wrapped_dek THEN
   RETURN NEW;
  END IF;
  -- Retirement: only a readable key, and its material goes in the same statement.
  IF OLD.state = 'readable' AND NEW.state = 'retired' AND NEW.wrapped_dek IS NULL THEN
   RETURN NEW;
  END IF;
  -- A rewrap: the same state, complete new material.
  IF NEW.state IS NOT DISTINCT FROM OLD.state AND OLD.state <> 'retired' AND NEW.wrapped_dek IS NOT NULL
     AND NEW.state_changed_at IS NOT DISTINCT FROM OLD.state_changed_at
     AND (NEW.wrap_nonce IS DISTINCT FROM OLD.wrap_nonce OR NEW.wrapped_dek IS DISTINCT FROM OLD.wrapped_dek) THEN
   RETURN NEW;
  END IF;
 END IF;
 RAISE EXCEPTION USING ERRCODE = 'KL050', MESSAGE = 'KL050';
END
""",
    "content_key_versions_guard": """
BEGIN
 IF TG_OP = 'UPDATE' AND NEW.kek_version IS NOT DISTINCT FROM OLD.kek_version AND NEW.kcv IS NOT DISTINCT FROM OLD.kcv
    AND NEW.provisioning_id IS NOT DISTINCT FROM OLD.provisioning_id
    AND NEW.created_at IS NOT DISTINCT FROM OLD.created_at
    AND ((OLD.state = 'active' AND NEW.state = 'decrypt') OR (OLD.state = 'decrypt' AND NEW.state = 'retired')) THEN
  RETURN NEW;
 END IF;
 RAISE EXCEPTION USING ERRCODE = 'KL050', MESSAGE = 'KL050';
END
""",
    "key_table_immutable_guard": """
BEGIN
 RAISE EXCEPTION USING ERRCODE = 'KL050', MESSAGE = 'KL050';
END
""",
    # Deferred: at commit, the version the generation row names is the account's writable key, it has one, and every
    # generation after the first was reached by a switch that recorded itself (the audit of ND-8, F7): an unaudited
    # transition cannot commit, whoever made it.
    "account_key_consistency": """
DECLARE
 v_user uuid := NEW.user_id;
BEGIN
 IF EXISTS (SELECT 1 FROM kalillac.account_key_state s WHERE s.user_id = v_user
            AND NOT EXISTS (SELECT 1 FROM kalillac.account_data_keys k WHERE k.user_id = s.user_id
                            AND k.dek_version = s.write_dek_version AND k.state = 'writable'))
    OR EXISTS (SELECT 1 FROM kalillac.account_data_keys k WHERE k.user_id = v_user AND k.state = 'writable'
               AND NOT EXISTS (SELECT 1 FROM kalillac.account_key_state s WHERE s.user_id = k.user_id
                               AND s.write_dek_version = k.dek_version))
    OR EXISTS (SELECT 1 FROM kalillac.account_data_keys k WHERE k.user_id = v_user
               AND k.dek_version > (SELECT pg_catalog.max(s.write_dek_version) + 1 FROM kalillac.account_key_state s
                                    WHERE s.user_id = v_user))
    OR EXISTS (SELECT 1 FROM kalillac.account_key_state s WHERE s.user_id = v_user AND s.key_state_generation > 1
               AND NOT EXISTS (SELECT 1 FROM kalillac.account_key_rotations r WHERE r.user_id = s.user_id
                               AND r.switched_generation = s.key_state_generation
                               AND r.to_version = s.write_dek_version)) THEN
  RAISE EXCEPTION USING ERRCODE = 'KL051', MESSAGE = 'KL051';
 END IF;
 RETURN NULL;
END
""",
    # The rotation record: created only as 'created'; then only forward, its identity never changes, and the switch
    # step records exactly the generation the account now has (bound to the committed CAS, never a claimed value).
    "account_key_rotations_guard": """
BEGIN
 IF TG_OP = 'INSERT' THEN
  IF NEW.phase = 'created' AND NEW.switched_generation IS NULL THEN
   RETURN NEW;
  END IF;
 ELSIF TG_OP = 'UPDATE' AND NEW.rotation_id IS NOT DISTINCT FROM OLD.rotation_id
    AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id AND NEW.from_version IS NOT DISTINCT FROM OLD.from_version
    AND NEW.to_version IS NOT DISTINCT FROM OLD.to_version AND NEW.reason IS NOT DISTINCT FROM OLD.reason
    AND NEW.started_at IS NOT DISTINCT FROM OLD.started_at THEN
  IF OLD.phase = 'created' AND NEW.phase = 'switched' AND EXISTS (
      SELECT 1 FROM kalillac.account_key_state s WHERE s.user_id = NEW.user_id
      AND s.write_dek_version = NEW.to_version AND s.key_state_generation = NEW.switched_generation) THEN
   RETURN NEW;
  END IF;
  IF NEW.switched_generation IS NOT DISTINCT FROM OLD.switched_generation
     AND NEW.switched_at IS NOT DISTINCT FROM OLD.switched_at
     AND ((OLD.phase = 'created' AND NEW.phase = 'abandoned') OR (OLD.phase = 'switched' AND NEW.phase = 'converting')
          OR (OLD.phase = 'converting' AND NEW.phase = 'retiring') OR (OLD.phase = 'retiring' AND NEW.phase = 'done')) THEN
   RETURN NEW;
  END IF;
 END IF;
 RAISE EXCEPTION USING ERRCODE = 'KL050', MESSAGE = 'KL050';
END
""",
}

TRIGGER_STATEMENTS = [
    "CREATE TRIGGER trg_account_key_state_guard BEFORE UPDATE OR DELETE ON kalillac.account_key_state"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.account_key_state_guard()",
    "CREATE TRIGGER trg_account_data_keys_guard BEFORE UPDATE OR DELETE ON kalillac.account_data_keys"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.account_data_keys_guard()",
    "CREATE TRIGGER trg_content_key_versions_guard BEFORE UPDATE OR DELETE ON kalillac.content_key_versions"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.content_key_versions_guard()",
    "CREATE TRIGGER trg_content_deployment_guard BEFORE UPDATE OR DELETE ON kalillac.content_deployment"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.key_table_immutable_guard()",
    "CREATE TRIGGER trg_service_gate_guard BEFORE INSERT OR DELETE ON kalillac.service_gate"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.key_table_immutable_guard()",
    "CREATE TRIGGER trg_account_key_rotations_guard BEFORE INSERT OR UPDATE OR DELETE ON kalillac.account_key_rotations"
    " FOR EACH ROW EXECUTE FUNCTION kalillac.account_key_rotations_guard()",
    *(f"CREATE TRIGGER trg_{table}_truncate_guard BEFORE TRUNCATE ON kalillac.{table}"
      " FOR EACH STATEMENT EXECUTE FUNCTION kalillac.key_table_immutable_guard()" for table in TABLES),
    "CREATE CONSTRAINT TRIGGER trg_account_key_state_consistency AFTER INSERT OR UPDATE ON kalillac.account_key_state"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION kalillac.account_key_consistency()",
    "CREATE CONSTRAINT TRIGGER trg_account_data_keys_consistency AFTER INSERT OR UPDATE ON kalillac.account_data_keys"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION kalillac.account_key_consistency()",
]

_MATERIAL = ("p_kek_version IS NULL OR p_wrap_epoch IS NULL OR p_wrap_nonce IS NULL OR p_wrapped_dek IS NULL"
             " OR octet_length(p_wrap_epoch) <> 16 OR octet_length(p_wrap_nonce) <> 12"
             " OR octet_length(p_wrapped_dek) <> 48")

# name -> (arguments, result, body). Static SQL only; every relation is schema-qualified.
FUNCTIONS = {
    "service_gate_shared": ("", "void", """
BEGIN
 -- An admission decides on what it reads after this lock: a snapshot taken earlier would be stale.
 IF current_setting('transaction_isolation') <> 'read committed' THEN
  RAISE EXCEPTION USING ERRCODE = 'KL006', MESSAGE = 'KL006';
 END IF;
 PERFORM 1 FROM kalillac.service_gate g WHERE g.id = 1 FOR SHARE;
 IF NOT FOUND THEN
  RAISE EXCEPTION USING ERRCODE = 'KL040', MESSAGE = 'KL040';
 END IF;
END
"""),
    "ensure_account_key": (
        "p_user_id uuid, p_kek_version text, p_wrap_epoch bytea, p_wrap_nonce bytea, p_wrapped_dek bytea",
        "TABLE(outcome text, dek_version integer, key_state_generation bigint)", """
DECLARE
 v_active boolean;
 v_verified timestamptz;
 v_quarantined timestamptz;
 v_deletion timestamptz;
 v_check boolean;
 v_state text;
 v_rows integer;
BEGIN
 outcome := 'invalid';
 dek_version := NULL;
 key_state_generation := NULL;
 -- No material at all: a check-only call (no key is created); otherwise every part of one wrap.
 v_check := p_kek_version IS NULL AND p_wrap_epoch IS NULL AND p_wrap_nonce IS NULL AND p_wrapped_dek IS NULL;
 IF p_user_id IS NULL OR (NOT v_check AND (""" + _MATERIAL + """)) THEN
  RETURN NEXT;
  RETURN;
 END IF;
 -- Gate, then the account, then key state: the accepted order. The account row stays locked (shared) until the
 -- caller's transaction ends, so a lifecycle change (deletion request, suspension) waits for it, and whatever the
 -- caller reads of the key state in the same transaction is the state this decision admitted.
 PERFORM kalillac.service_gate_shared();
 SELECT u.is_active, u.email_verified_at, u.quarantined_at, u.deletion_requested_at
  INTO v_active, v_verified, v_quarantined, v_deletion FROM kalillac.users u WHERE u.id = p_user_id FOR SHARE;
 IF NOT FOUND THEN
  outcome := 'account_not_found';
  RETURN NEXT;
  RETURN;
 END IF;
 IF v_deletion IS NOT NULL THEN
  outcome := 'deletion_pending';
  RETURN NEXT;
  RETURN;
 END IF;
 -- Interim policy (owner decision open): a suspended account is refused, for an existing key as for a new one.
 IF v_quarantined IS NOT NULL THEN
  outcome := 'account_suspended';
  RETURN NEXT;
  RETURN;
 END IF;
 IF v_active IS NOT TRUE OR v_verified IS NULL THEN
  outcome := 'account_inactive';
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT s.write_dek_version, s.key_state_generation INTO dek_version, key_state_generation
  FROM kalillac.account_key_state s WHERE s.user_id = p_user_id;
 IF FOUND THEN
  outcome := 'exists';
  RETURN NEXT;
  RETURN;
 END IF;
 IF v_check THEN
  outcome := 'no_key';
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT k.state INTO v_state FROM kalillac.content_key_versions k WHERE k.kek_version = p_kek_version FOR SHARE;
 IF NOT FOUND OR v_state <> 'active' THEN
  outcome := 'kek_not_active';
  RETURN NEXT;
  RETURN;
 END IF;
 -- A concurrent caller's uncommitted first key makes this insert wait; once it commits, nothing is inserted here.
 -- No single arbiter is named. A writable row is in two unique indexes (the primary key and the one writable key
 -- per account); with only one of them named, a concurrent loser could fail on the other instead of converging.
 INSERT INTO kalillac.account_data_keys (user_id, dek_version, state, kek_version, wrap_epoch, wrap_nonce, wrapped_dek)
  VALUES (p_user_id, 1, 'writable', p_kek_version, p_wrap_epoch, p_wrap_nonce, p_wrapped_dek)
  ON CONFLICT DO NOTHING;
 GET DIAGNOSTICS v_rows = ROW_COUNT;
 IF v_rows = 1 THEN
  INSERT INTO kalillac.account_key_state (user_id, write_dek_version, key_state_generation) VALUES (p_user_id, 1, 1);
  outcome := 'provisioned';
  dek_version := 1;
  key_state_generation := 1;
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT s.write_dek_version, s.key_state_generation INTO dek_version, key_state_generation
  FROM kalillac.account_key_state s WHERE s.user_id = p_user_id;
 IF NOT FOUND THEN
  RAISE EXCEPTION USING ERRCODE = 'KL051', MESSAGE = 'KL051';
 END IF;
 outcome := 'exists';
 RETURN NEXT;
 RETURN;
END
"""),
    "create_account_key": (
        "p_rotation_id uuid, p_user_id uuid, p_dek_version integer, p_reason text, p_kek_version text,"
        " p_wrap_epoch bytea, p_wrap_nonce bytea, p_wrapped_dek bytea", "TABLE(outcome text)", """
DECLARE
 v_deletion timestamptz;
 v_current integer;
 v_state text;
 v_rows integer;
 v_user uuid;
 v_from integer;
 v_to integer;
 v_reason text;
BEGIN
 outcome := 'invalid';
 IF p_rotation_id IS NULL OR p_user_id IS NULL OR p_dek_version IS NULL OR p_reason IS NULL
    OR p_reason NOT IN ('budget', 'compromise', 'policy', 'post_unlock', 'compaction') OR """ + _MATERIAL + """ THEN
  RETURN NEXT;
  RETURN;
 END IF;
 PERFORM kalillac.service_gate_shared();
 SELECT u.deletion_requested_at INTO v_deletion FROM kalillac.users u WHERE u.id = p_user_id FOR SHARE;
 IF NOT FOUND THEN
  outcome := 'account_not_found';
  RETURN NEXT;
  RETURN;
 END IF;
 IF v_deletion IS NOT NULL THEN
  outcome := 'deletion_pending';
  RETURN NEXT;
  RETURN;
 END IF;
 -- The generation row, shared: a switch (which updates it) is serialized with this read.
 SELECT s.write_dek_version INTO v_current FROM kalillac.account_key_state s WHERE s.user_id = p_user_id FOR SHARE;
 -- A repeat of this rotation is reported, never applied twice; the same id with other values is a conflict.
 SELECT r.user_id, r.from_version, r.to_version, r.reason INTO v_user, v_from, v_to, v_reason
  FROM kalillac.account_key_rotations r WHERE r.rotation_id = p_rotation_id;
 IF FOUND THEN
  outcome := CASE WHEN v_user = p_user_id AND v_to = p_dek_version AND v_reason = p_reason
                  THEN 'exists' ELSE 'conflict' END;
  RETURN NEXT;
  RETURN;
 END IF;
 IF v_current IS NULL OR p_dek_version <> v_current + 1 THEN
  outcome := 'stale_version';
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT k.state INTO v_state FROM kalillac.content_key_versions k WHERE k.kek_version = p_kek_version FOR SHARE;
 IF NOT FOUND OR v_state <> 'active' THEN
  outcome := 'kek_not_active';
  RETURN NEXT;
  RETURN;
 END IF;
 INSERT INTO kalillac.account_data_keys (user_id, dek_version, state, kek_version, wrap_epoch, wrap_nonce, wrapped_dek)
  VALUES (p_user_id, p_dek_version, 'readable', p_kek_version, p_wrap_epoch, p_wrap_nonce, p_wrapped_dek)
  ON CONFLICT DO NOTHING;
 GET DIAGNOSTICS v_rows = ROW_COUNT;
 IF v_rows <> 1 THEN
  -- The next version already exists under another rotation: never a second claim on it.
  outcome := 'conflict';
  RETURN NEXT;
  RETURN;
 END IF;
 INSERT INTO kalillac.account_key_rotations (rotation_id, user_id, from_version, to_version, reason, phase,
                                            started_at, updated_at)
  VALUES (p_rotation_id, p_user_id, v_current, p_dek_version, p_reason, 'created', clock_timestamp(), clock_timestamp());
 outcome := 'created';
 RETURN NEXT;
 RETURN;
END
"""),
    "switch_write_version": (
        "p_rotation_id uuid, p_user_id uuid, p_expected_generation bigint, p_expected_version integer,"
        " p_new_version integer", "TABLE(outcome text, key_state_generation bigint)", """
DECLARE
 v_rows integer;
BEGIN
 outcome := 'invalid';
 key_state_generation := NULL;
 IF p_rotation_id IS NULL OR p_user_id IS NULL OR p_expected_generation IS NULL OR p_expected_version IS NULL
    OR p_new_version IS NULL THEN
  RETURN NEXT;
  RETURN;
 END IF;
 PERFORM kalillac.service_gate_shared();
 -- One compare-and-swap of the generation row. A concurrent switch waits here, then matches nothing.
 UPDATE kalillac.account_key_state s
  SET write_dek_version = p_new_version, key_state_generation = s.key_state_generation + 1,
      updated_at = clock_timestamp()
  WHERE s.user_id = p_user_id AND s.write_dek_version = p_expected_version
    AND s.key_state_generation = p_expected_generation
  RETURNING s.key_state_generation INTO key_state_generation;
 IF NOT FOUND THEN
  outcome := 'stale';
  key_state_generation := NULL;
  RETURN NEXT;
  RETURN;
 END IF;
 -- A leaf: after the generation row, only this account's key rows.
 UPDATE kalillac.account_data_keys k SET state = 'readable', state_changed_at = clock_timestamp()
  WHERE k.user_id = p_user_id AND k.dek_version = p_expected_version AND k.state = 'writable';
 GET DIAGNOSTICS v_rows = ROW_COUNT;
 IF v_rows <> 1 THEN
  RAISE EXCEPTION USING ERRCODE = 'KL051', MESSAGE = 'KL051';
 END IF;
 UPDATE kalillac.account_data_keys k SET state = 'writable', state_changed_at = clock_timestamp()
  WHERE k.user_id = p_user_id AND k.dek_version = p_new_version AND k.state = 'readable';
 GET DIAGNOSTICS v_rows = ROW_COUNT;
 IF v_rows <> 1 THEN
  RAISE EXCEPTION USING ERRCODE = 'KL053', MESSAGE = 'KL053';
 END IF;
 -- The audit of this exact transition, in the same transaction: the rotation that created the new version records
 -- the generation the CAS just produced. Without that rotation the switch is refused and nothing commits.
 UPDATE kalillac.account_key_rotations r
  SET phase = 'switched', switched_generation = key_state_generation, switched_at = clock_timestamp(),
      updated_at = clock_timestamp()
  WHERE r.rotation_id = p_rotation_id AND r.user_id = p_user_id AND r.from_version = p_expected_version
    AND r.to_version = p_new_version AND r.phase = 'created';
 GET DIAGNOSTICS v_rows = ROW_COUNT;
 IF v_rows <> 1 THEN
  RAISE EXCEPTION USING ERRCODE = 'KL054', MESSAGE = 'KL054';
 END IF;
 outcome := 'switched';
 RETURN NEXT;
 RETURN;
END
"""),
    "rewrap_account_key": (
        "p_user_id uuid, p_dek_version integer, p_expected_kek text, p_kek_version text, p_wrap_epoch bytea,"
        " p_wrap_nonce bytea, p_wrapped_dek bytea", "TABLE(outcome text)", """
DECLARE
 v_state text;
BEGIN
 outcome := 'invalid';
 IF p_user_id IS NULL OR p_dek_version IS NULL OR p_expected_kek IS NULL OR """ + _MATERIAL + """ THEN
  RETURN NEXT;
  RETURN;
 END IF;
 PERFORM kalillac.service_gate_shared();
 SELECT k.state INTO v_state FROM kalillac.content_key_versions k WHERE k.kek_version = p_kek_version FOR SHARE;
 IF NOT FOUND OR v_state <> 'active' THEN
  outcome := 'kek_not_active';
  RETURN NEXT;
  RETURN;
 END IF;
 -- Compare-and-swap on the wrapping key version; no content, write version or generation changes.
 UPDATE kalillac.account_data_keys k
  SET kek_version = p_kek_version, wrap_epoch = p_wrap_epoch, wrap_nonce = p_wrap_nonce, wrapped_dek = p_wrapped_dek
  WHERE k.user_id = p_user_id AND k.dek_version = p_dek_version AND k.kek_version = p_expected_kek
    AND k.state <> 'retired';
 outcome := CASE WHEN FOUND THEN 'rewrapped' ELSE 'stale' END;
 RETURN NEXT;
 RETURN;
END
"""),
    "retire_account_key": ("p_user_id uuid, p_dek_version integer", "TABLE(outcome text)", """
BEGIN
 outcome := 'invalid';
 IF p_user_id IS NULL OR p_dek_version IS NULL THEN
  RETURN NEXT;
  RETURN;
 END IF;
 PERFORM kalillac.service_gate_shared();
 -- No ciphertext column exists at this stage, so no reference can. The stage that adds the first one replaces
 -- this function with the reviewed reference scan; until then it refuses outright.
 IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'kalillac' AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
            AND (a.attname LIKE '%\\_enc' OR a.attname = 'payload')) THEN
  RAISE EXCEPTION USING ERRCODE = 'KL052', MESSAGE = 'KL052';
 END IF;
 UPDATE kalillac.account_data_keys k
  SET state = 'retired', kek_version = NULL, wrap_epoch = NULL, wrap_nonce = NULL, wrapped_dek = NULL,
      state_changed_at = clock_timestamp()
  WHERE k.user_id = p_user_id AND k.dek_version = p_dek_version AND k.state = 'readable';
 outcome := CASE WHEN FOUND THEN 'retired' ELSE 'not_retirable' END;
 RETURN NEXT;
 RETURN;
END
"""),
    "initialize_content_deployment": ("p_deployment_id uuid", "TABLE(outcome text)", """
DECLARE
 v_rows integer;
 v_existing uuid;
BEGIN
 outcome := 'invalid';
 IF p_deployment_id IS NULL THEN
  RETURN NEXT;
  RETURN;
 END IF;
 -- Deployment metadata is a lower class than the gate: admitted with the gate held, like every other write here.
 PERFORM kalillac.service_gate_shared();
 INSERT INTO kalillac.content_deployment (singleton, deployment_id) VALUES (true, p_deployment_id)
  ON CONFLICT ON CONSTRAINT pk_content_deployment DO NOTHING;
 GET DIAGNOSTICS v_rows = ROW_COUNT;
 IF v_rows = 1 THEN
  outcome := 'initialized';
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT d.deployment_id INTO v_existing FROM kalillac.content_deployment d WHERE d.singleton;
 outcome := CASE WHEN v_existing = p_deployment_id THEN 'exists' ELSE 'mismatch' END;
 RETURN NEXT;
 RETURN;
END
"""),
    "register_key_version": ("p_kek_version text, p_kcv bytea, p_provisioning_id uuid", "TABLE(outcome text)", """
DECLARE
 v_kcv bytea;
 v_provisioning uuid;
 v_active text;
BEGIN
 outcome := 'invalid';
 IF p_kek_version IS NULL OR p_kek_version !~ '^kek-v[1-9][0-9]{0,8}$' OR p_kcv IS NULL
    OR octet_length(p_kcv) <> 16 OR p_provisioning_id IS NULL THEN
  RETURN NEXT;
  RETURN;
 END IF;
 PERFORM kalillac.service_gate_shared();
 -- One registration at a time (a rare maintenance step): writers of the version table wait, readers do not.
 LOCK TABLE kalillac.content_key_versions IN SHARE ROW EXCLUSIVE MODE;
 PERFORM 1 FROM kalillac.content_deployment d WHERE d.singleton;
 IF NOT FOUND THEN
  outcome := 'deployment_uninitialized';
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT k.kcv, k.provisioning_id INTO v_kcv, v_provisioning FROM kalillac.content_key_versions k
  WHERE k.kek_version = p_kek_version;
 IF FOUND THEN
  outcome := CASE WHEN v_kcv = p_kcv AND v_provisioning = p_provisioning_id THEN 'exists' ELSE 'conflict' END;
  RETURN NEXT;
  RETURN;
 END IF;
 SELECT k.kek_version INTO v_active FROM kalillac.content_key_versions k WHERE k.state = 'active';
 -- Versions only move forward: a new key takes over from the active one, which stays for decryption.
 IF FOUND THEN
  IF substring(p_kek_version from 6)::bigint <= substring(v_active from 6)::bigint THEN
   outcome := 'conflict';
   RETURN NEXT;
   RETURN;
  END IF;
  UPDATE kalillac.content_key_versions k SET state = 'decrypt' WHERE k.kek_version = v_active;
 END IF;
 INSERT INTO kalillac.content_key_versions (kek_version, kcv, state, provisioning_id)
  VALUES (p_kek_version, p_kcv, 'active', p_provisioning_id);
 outcome := 'registered';
 RETURN NEXT;
 RETURN;
END
"""),
}


def signature(name):
    arguments = FUNCTIONS[name][0]
    return "kalillac." + name + "(" + ", ".join(part.strip().split(" ", 1)[1] for part in arguments.split(",")
                                                if part.strip()) + ")"


def source_sha256(name):
    return hashlib.sha256(FUNCTIONS[name][2].encode()).hexdigest()


def create_function(name):
    arguments, result, body = FUNCTIONS[name]
    tag = "$s4_" + name + "$"
    return (f"CREATE FUNCTION kalillac.{name}({arguments}) RETURNS {result} LANGUAGE plpgsql VOLATILE"
            f" SECURITY DEFINER PARALLEL UNSAFE SET search_path = pg_catalog, pg_temp AS {tag}{body}{tag}")


RUNTIME_FUNCTIONS = ("service_gate_shared", "ensure_account_key")
# K's exact rights: what its functions read, lock and write. The two anchors are inert columns held NULL; a
# locking read needs UPDATE on a column, and these are the only UPDATE rights K has outside the key tables.
MAINTENANCE_GRANTS = [
    "SELECT, UPDATE (gate_anchor) ON kalillac.service_gate",
    "SELECT (id, is_active, email_verified_at, quarantined_at, deletion_requested_at), UPDATE (row_lock_anchor)"
    " ON kalillac.users",
    "SELECT, INSERT ON kalillac.content_deployment",
    "SELECT, INSERT, UPDATE ON kalillac.content_key_versions",
    "SELECT, INSERT, UPDATE ON kalillac.account_key_state",
    "SELECT, INSERT, UPDATE ON kalillac.account_data_keys",
    "SELECT, INSERT, UPDATE ON kalillac.account_key_rotations",
]

# K exactly as the operator provisions it, and none of this revision's objects present yet.
ROLE_CHECK = """DO $s4_key_role$
DECLARE
 keeper oid := (SELECT c.relowner FROM pg_catalog.pg_class c WHERE c.oid = 'kalillac.users'::pg_catalog.regclass);
 maintenance oid := pg_catalog.to_regrole(pg_catalog.quote_ident(%(maintenance)s));
 runtime oid := pg_catalog.to_regrole(pg_catalog.quote_ident(%(runtime)s));
BEGIN
 IF keeper IS DISTINCT FROM pg_catalog.to_regrole(pg_catalog.quote_ident(%(owner)s))
  OR keeper IS DISTINCT FROM (SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = CURRENT_USER)
  OR maintenance IS NULL OR runtime IS NULL OR maintenance IN (keeper, runtime)
  OR (SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = SESSION_USER) IN (maintenance, runtime)
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE r.oid = maintenance
             AND (r.rolcanlogin OR r.rolinherit OR r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                  OR r.rolreplication OR r.rolbypassrls))
  OR (SELECT pg_catalog.count(*) FROM pg_catalog.pg_auth_members m
      WHERE m.roleid = maintenance OR m.member = maintenance) <> 1
  OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.roleid = maintenance AND m.member = keeper
                 AND NOT m.admin_option AND NOT m.inherit_option AND m.set_option)
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_default_acl a WHERE a.defaclrole = maintenance
             OR EXISTS (SELECT 1 FROM pg_catalog.aclexplode(a.defaclacl) x WHERE x.grantee = maintenance))
 THEN RAISE EXCEPTION USING MESSAGE = %(message)s;
 END IF;
END $s4_key_role$"""

ABSENT = """DO $s4_key_state_absent$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'kalillac' AND c.relname = ANY (%(tables)s))
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'kalillac' AND p.proname = ANY (%(functions)s))
  OR EXISTS (SELECT 1 FROM pg_catalog.pg_shdepend d WHERE d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass
             AND d.refobjid = pg_catalog.to_regrole(pg_catalog.quote_ident(%(maintenance)s))
             AND d.dbid IN (0, (SELECT b.oid FROM pg_catalog.pg_database b WHERE b.datname = pg_catalog.current_database())))
 THEN RAISE EXCEPTION USING MESSAGE = %(message)s;
 END IF;
END $s4_key_state_absent$"""

# The result: every function owned by K with the fixed configuration and reviewed body, executable by K and (the two
# runtime functions) R only; the runtime role holding no write, lock or trigger right on any table of this revision.
POSTCONDITION = """DO $s4_key_state_postcondition$
DECLARE
 maintenance oid := pg_catalog.to_regrole(pg_catalog.quote_ident(%(maintenance)s));
 runtime oid := pg_catalog.to_regrole(pg_catalog.quote_ident(%(runtime)s));
 expected CONSTANT text[] := %(expected)s;
 item text;
 fn oid;
BEGIN
 FOREACH item IN ARRAY expected LOOP
  fn := pg_catalog.to_regprocedure(pg_catalog.split_part(item, '|', 1));
  IF fn IS NULL OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.oid = fn AND p.proowner = maintenance
      AND p.prosecdef AND p.proconfig = ARRAY['search_path=pg_catalog, pg_temp']
      AND pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex')
          = pg_catalog.split_part(item, '|', 2))
   OR EXISTS ((SELECT x.grantee, x.privilege_type, x.is_grantable
               FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x WHERE p.oid = fn)
              EXCEPT (SELECT g, 'EXECUTE', false FROM pg_catalog.unnest(
                      CASE WHEN pg_catalog.split_part(item, '|', 3) = 'runtime' THEN ARRAY[maintenance, runtime]
                           ELSE ARRAY[maintenance] END) g))
   OR (SELECT pg_catalog.count(*) FROM pg_catalog.pg_proc p, pg_catalog.aclexplode(p.proacl) x WHERE p.oid = fn)
      <> (CASE WHEN pg_catalog.split_part(item, '|', 3) = 'runtime' THEN 2 ELSE 1 END)
  THEN RAISE EXCEPTION USING MESSAGE = 'S4_KEY_STATE_POSTCONDITION_INVALID';
  END IF;
 END LOOP;
 IF EXISTS (SELECT 1 FROM pg_catalog.unnest(%(tables)s) t CROSS JOIN pg_catalog.unnest(
             ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) r
            WHERE pg_catalog.has_table_privilege(runtime, 'kalillac.' || t, r)
               OR (r IN ('INSERT', 'UPDATE', 'REFERENCES')
                   AND pg_catalog.has_any_column_privilege(runtime, 'kalillac.' || t, r)))
  OR pg_catalog.has_table_privilege(runtime, 'kalillac.service_gate', 'SELECT')
  OR pg_catalog.has_schema_privilege(maintenance, 'kalillac', 'CREATE')
  OR (SELECT pg_catalog.count(*) FROM kalillac.service_gate) <> 1
 THEN RAISE EXCEPTION USING MESSAGE = 'S4_KEY_STATE_POSTCONDITION_INVALID';
 END IF;
END $s4_key_state_postcondition$"""


def _names():
    return {"owner": migration_owner_role(), "runtime": migration_app_role(), "maintenance": key_maintenance_role()}


def _array(values):
    return "ARRAY[" + ", ".join("'" + value + "'" for value in values) + "]::text[]"


def _role_check(names, message):
    return ROLE_CHECK % {"message": "'" + message + "'", **{key: "'" + name + "'" for key, name in names.items()}}


def _absent(names, message):
    return ABSENT % {"message": "'" + message + "'", "tables": _array(TABLES),
                     "functions": _array([*FUNCTIONS, *GUARD_FUNCTIONS]), "maintenance": "'" + names["maintenance"] + "'"}


def postcondition(names):
    expected = [signature(name) + "|" + source_sha256(name) + "|" + ("runtime" if name in RUNTIME_FUNCTIONS else "none")
                for name in FUNCTIONS]
    return POSTCONDITION % {"expected": _array(expected), "tables": _array(TABLES),
                            **{key: "'" + name + "'" for key, name in names.items()}}


def upgrade_statements(names):
    """Every statement 0030 runs, in order, for validated role names."""
    maintenance, runtime = names["maintenance"], names["runtime"]
    guards = [f"CREATE FUNCTION kalillac.{name}() RETURNS trigger LANGUAGE plpgsql"
              f" SET search_path = pg_catalog, pg_temp AS $s4_guard${body}$s4_guard$"
              for name, body in GUARD_FUNCTIONS.items()]
    return [
        _role_check(names, "S4_KEY_STATE_PREREQUISITE_INVALID"),
        _absent(names, "S4_KEY_STATE_PREREQUISITE_INVALID"),
        *TABLE_STATEMENTS,
        *guards,
        *(f"REVOKE ALL ON FUNCTION kalillac.{name}() FROM PUBLIC" for name in GUARD_FUNCTIONS),
        *TRIGGER_STATEMENTS,
        f"GRANT USAGE ON SCHEMA kalillac TO {maintenance}",
        *(f"GRANT {grant} TO {maintenance}" for grant in MAINTENANCE_GRANTS),
        # Temporary: the owner can transfer ownership only to a role with CREATE.
        f"GRANT CREATE ON SCHEMA kalillac TO {maintenance}",
        *(statement for name in FUNCTIONS for statement in (
            create_function(name),
            f"REVOKE ALL ON FUNCTION {signature(name)} FROM PUBLIC",
            *([f"GRANT EXECUTE ON FUNCTION {signature(name)} TO {runtime}"] if name in RUNTIME_FUNCTIONS else []),
            # Through the operator's owner->K SET edge; the ACL is rewritten to K.
            f"ALTER FUNCTION {signature(name)} OWNER TO {maintenance}")),
        f"REVOKE CREATE ON SCHEMA kalillac FROM {maintenance}",
        *(f"GRANT SELECT ON kalillac.{table} TO {runtime}" for table in KEY_TABLES),
        postcondition(names),
    ]


def downgrade_statements(names):
    maintenance, owner = names["maintenance"], names["owner"]
    return [
        _role_check(names, "S4_KEY_STATE_DOWNGRADE_INVALID"),
        f"SET ROLE {maintenance}",
        *(f"DROP FUNCTION {signature(name)}" for name in reversed(list(FUNCTIONS))),
        f"SET ROLE {owner}",
        *(f"DROP TABLE kalillac.{table} CASCADE" for table in reversed(TABLES)),
        *(f"DROP FUNCTION kalillac.{name}()" for name in GUARD_FUNCTIONS),
        f"REVOKE SELECT (id, is_active, email_verified_at, quarantined_at, deletion_requested_at),"
        f" UPDATE (row_lock_anchor) ON kalillac.users FROM {maintenance}",
        f"REVOKE USAGE ON SCHEMA kalillac FROM {maintenance}",
        _absent(names, "S4_KEY_STATE_DOWNGRADE_INVALID"),
    ]


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    for statement in upgrade_statements(_names()):
        op.execute(statement)


def downgrade():
    if op.get_context().as_sql:
        # Offline SQL cannot see whether key rows exist.
        raise RuntimeError("S4_KEY_STATE_OFFLINE_DOWNGRADE_UNSUPPORTED")
    if op.get_context().dialect.name != "postgresql":
        return
    bind = op.get_bind()
    for table in ("account_key_state", "account_data_keys", "account_key_rotations", "content_key_versions",
                  "content_deployment"):
        if bind.execute(sa.text(f"SELECT count(*) FROM kalillac.{table}")).scalar_one():
            raise RuntimeError("S4_KEY_STATE_DOWNGRADE_REFUSED")
    for statement in downgrade_statements(_names()):
        op.execute(statement)

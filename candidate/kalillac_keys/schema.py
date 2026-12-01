"""The key schema this release qualifies, checked from the catalog at startup (never trusted from migration text).

verify_key_schema(session) runs in a read-only transaction as the runtime login and raises
KeyStartupRefused("key_schema_invalid") unless:

* each of the eight reviewed functions exists exactly once, is SECURITY DEFINER, owned by the key-maintenance role,
  has `search_path = pg_catalog, pg_temp`, has the reviewed body (by SHA-256) and is executable by exactly its owner,
  the V1 executor (the gate only) and, for the two runtime functions, the runtime role;
* the runtime role holds SELECT on the five key tables and nothing else on them: no INSERT, UPDATE, DELETE, TRUNCATE,
  REFERENCES or TRIGGER, on the table or on any column (so it cannot write a key row or take a locking read on the
  generation row), nothing at all on the gate table, and EXECUTE on none of the maintenance functions;
* every guard trigger is present and enabled, and the two deferred foreign keys and the single-writable index exist.

The gate row itself is not readable by the runtime role; startup takes the gate once through its function instead.

Effective rights are read with has_*_privilege, so PUBLIC and every inherited grant count.
"""
from __future__ import annotations

import hashlib

from .errors import KeyStartupRefused

# The reviewed bodies of migration 0030 (a test recomputes them from the migration itself).
FUNCTIONS = {
    "kalillac.service_gate_shared()": "a889709063388c4a014935933be7979f5c0ea24cc84912b01dbbd05c9a652e74",
    "kalillac.ensure_account_key(uuid,text,bytea,bytea,bytea)":
        "352a7847ac3f423ebc3fec2f5e3abb30214cf682e9415273edabb6568bdaa796",
    "kalillac.create_account_key(uuid,integer,text,bytea,bytea,bytea)":
        "d27bbd3224a66f1c436ad5bf910dcd29b141000f2df8abbb1c2db40f67bb08b4",
    "kalillac.switch_write_version(uuid,bigint,integer,integer)":
        "68ad10ef6eddddebe7f5d3a024521752966c7093abb51ad57b48c957dfd172ee",
    "kalillac.rewrap_account_key(uuid,integer,text,text,bytea,bytea,bytea)":
        "e02d4ccdfb6734514dfde3064ae9cc3983f4a17eb59a5107b693e4ffde0492f1",
    "kalillac.retire_account_key(uuid,integer)": "eaea5c3fb9bc4428e5360c921a18948937490f647f5ca12ff5bdfaee56bc8fbc",
    "kalillac.initialize_content_deployment(uuid)": "21028555dfa4e3b789e545c2ec278f412e228d7f54596382e55ffd64de089c8c",
    "kalillac.register_key_version(text,bytea,uuid)": "d3d6698878c1ee5eab3d0874a0be79cb097f2add0bb9007bbea9abe77345c74e",
}
# The guard trigger functions: ordinary (not SECURITY DEFINER), owned by the tables' owner, executable by nobody else.
GUARD_FUNCTIONS = {
    "account_key_state_guard": "8788a3fc6d0e008b505ea5566d609ff6003905e7ad6d594658c6941c5592ef15",
    "account_data_keys_guard": "f728ecc1453a3f01dc9304b4dc63ebf62d41793d2e14603d4410dfaabd0cef9c",
    "content_key_versions_guard": "b12a40b3895810fb6e7032b0cddf21336633474aa46fb39fae6fea67c789adc3",
    "key_table_immutable_guard": "06bccac4ccdf39c3cacbb2c9200887d48aadc4b093b26080bc04a86aa91a86fc",
    "account_key_consistency": "44d434865396ae78584b215972d93dade49d4b225bffb1157dc68cd7897befcc",
}
GATE = "kalillac.service_gate_shared()"
RUNTIME_FUNCTIONS = frozenset({GATE, "kalillac.ensure_account_key(uuid,text,bytea,bytea,bytea)"})
KEY_TABLES = ("content_deployment", "content_key_versions", "account_key_state", "account_data_keys",
              "account_key_rotations")
GATE_TABLE = "service_gate"
TRIGGERS = {
    "account_key_state": {"trg_account_key_state_guard", "trg_account_key_state_truncate_guard",
                          "trg_account_key_state_consistency"},
    "account_data_keys": {"trg_account_data_keys_guard", "trg_account_data_keys_truncate_guard",
                          "trg_account_data_keys_consistency"},
    "content_key_versions": {"trg_content_key_versions_guard", "trg_content_key_versions_truncate_guard"},
    "content_deployment": {"trg_content_deployment_guard", "trg_content_deployment_truncate_guard"},
    "account_key_rotations": {"trg_account_key_rotations_truncate_guard"},
    "service_gate": {"trg_service_gate_guard", "trg_service_gate_truncate_guard"},
}
DEFERRED_KEYS = {"fk_account_data_keys_state", "fk_account_key_state_write_key"}
# Every function and trigger name this stage adds to the schema (the V1 classifier's inventory is exact).
FUNCTION_NAMES = frozenset(signature.split(".", 1)[1].split("(", 1)[0] for signature in FUNCTIONS) | frozenset(GUARD_FUNCTIONS)
TRIGGER_NAMES = frozenset(name for names in TRIGGERS.values() for name in names)
WRITE_RIGHTS = ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_RIGHTS = ("INSERT", "UPDATE", "REFERENCES")


def _rows(session, sql, **parameters):
    from sqlalchemy import text
    return [tuple(row) for row in session.execute(text(sql), parameters).all()]


def _roles(environ):
    from kalillac_db.migration_roles import key_maintenance_role, migration_app_role, v1_security_executor_role
    try:
        maintenance, runtime = key_maintenance_role(), migration_app_role()
    except ValueError:
        raise KeyStartupRefused("key_roles_unconfigured") from None
    try:
        executor = v1_security_executor_role()
    except ValueError:
        executor = None
    return maintenance, runtime, executor


def verify_key_schema(session, *, gated_executor: bool | None = None) -> None:
    """Raises KeyStartupRefused. gated_executor: whether the V1 executor must (True), must not (False) or may (None:
    as found, the state before or after migration 0031) hold EXECUTE on the gate."""
    import os
    invalid = KeyStartupRefused("key_schema_invalid")
    try:
        maintenance, runtime, executor = _roles(os.environ)
        # 1. The eight reviewed functions.
        functions = {row[0]: row[1:] for row in _rows(session, """SELECT s.signature, p.prosecdef, p.proconfig, p.prosrc,
            pg_catalog.pg_get_userbyid(p.proowner),
            ARRAY(SELECT pg_catalog.pg_get_userbyid(a.grantee) || ':' || a.privilege_type || ':'
                         || a.is_grantable::text FROM pg_catalog.aclexplode(p.proacl) a ORDER BY 1),
            pg_catalog.has_function_privilege(:r, p.oid, 'EXECUTE')
            FROM pg_catalog.unnest(CAST(:f AS text[])) s(signature)
            JOIN pg_catalog.pg_proc p ON p.oid = pg_catalog.to_regprocedure(s.signature)""",
            r=runtime, f=sorted(FUNCTIONS))}
        if set(functions) != set(FUNCTIONS):
            raise invalid
        for signature, digest in FUNCTIONS.items():
            definer, config, source, owner, acl, runtime_may = functions[signature]
            allowed = {maintenance} | ({runtime} if signature in RUNTIME_FUNCTIONS else set())
            held = set(acl)
            executor_entry = f"{executor}:EXECUTE:false" if executor else None
            if signature == GATE and executor_entry in held:
                if gated_executor is False:
                    raise invalid
                allowed.add(executor)
            elif signature == GATE and gated_executor is True:
                raise invalid
            if (definer is not True or list(config or []) != ["search_path=pg_catalog, pg_temp"]
                    or owner != maintenance or hashlib.sha256(source.encode()).hexdigest() != digest
                    or held != {f"{role}:EXECUTE:false" for role in allowed}
                    or runtime_may != (signature in RUNTIME_FUNCTIONS)):
                raise invalid
        # 2. The runtime role's effective rights on every table of this stage: SELECT on the key tables, nothing
        # else anywhere (table-wide or on any column), nothing at all on the gate.
        tables = (*KEY_TABLES, GATE_TABLE)
        held_rights = {(row[0], row[1]) for row in _rows(session, """SELECT t.name, r.name
            FROM pg_catalog.unnest(CAST(:t AS text[])) t(name)
            CROSS JOIN pg_catalog.unnest(CAST(:r AS text[])) r(name)
            WHERE pg_catalog.has_table_privilege(:role, 'kalillac.' || t.name, r.name)
               OR (r.name = ANY (CAST(:c AS text[]))
                   AND pg_catalog.has_any_column_privilege(:role, 'kalillac.' || t.name, r.name))""",
            t=list(tables), r=["SELECT", *WRITE_RIGHTS], c=["SELECT", *COLUMN_RIGHTS], role=runtime)}
        if held_rights != {(table, "SELECT") for table in KEY_TABLES}:
            raise invalid
        # 3. Every guard trigger, present and enabled, and no other trigger on these tables.
        triggers = {}
        for table, name in _rows(session, """SELECT c.relname, t.tgname FROM pg_catalog.pg_trigger t
            JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'kalillac' AND c.relname = ANY (CAST(:t AS text[])) AND NOT t.tgisinternal
            AND t.tgenabled = 'O'""", t=list(tables)):
            triggers.setdefault(table, set()).add(name)
        if triggers != TRIGGERS:
            raise invalid
        # 4. The guard functions: ordinary, owned by the tables' owner, the reviewed body, executable by nobody else.
        guards = {row[0]: row[1:] for row in _rows(session, """SELECT p.proname, p.prosecdef, p.proconfig, p.prosrc,
            p.proowner = (SELECT c.relowner FROM pg_catalog.pg_class c
                          WHERE c.oid = pg_catalog.to_regclass('kalillac.users')),
            pg_catalog.pg_get_function_result(p.oid), pg_catalog.pg_get_function_identity_arguments(p.oid),
            p.proacl IS NOT NULL AND NOT EXISTS (SELECT 1 FROM pg_catalog.aclexplode(p.proacl) a
                                                 WHERE a.grantee <> p.proowner),
            (SELECT pg_catalog.count(*) FROM pg_catalog.pg_proc q WHERE q.pronamespace = p.pronamespace
             AND q.proname = p.proname)
            FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'kalillac' AND p.proname = ANY (CAST(:g AS text[]))""", g=sorted(GUARD_FUNCTIONS))}
        if set(guards) != set(GUARD_FUNCTIONS):
            raise invalid
        for name, digest in GUARD_FUNCTIONS.items():
            definer, config, source, owned, result, arguments, private, overloads = guards[name]
            if (definer is not False or list(config or []) != ["search_path=pg_catalog, pg_temp"]
                    or hashlib.sha256(source.encode()).hexdigest() != digest or owned is not True
                    or result != "trigger" or arguments != "" or private is not True or overloads != 1):
                raise invalid
        # 5. The two deferred foreign keys and the single-writable index.
        structure = _rows(session, """SELECT
            ARRAY(SELECT c.conname::text FROM pg_catalog.pg_constraint c WHERE c.conname = ANY (CAST(:n AS text[]))
                  AND c.contype = 'f' AND c.condeferrable AND c.condeferred AND c.convalidated ORDER BY 1),
            (SELECT pg_catalog.count(*) FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
             WHERE c.relname = 'uq_account_data_keys_writable' AND i.indisunique AND i.indisvalid
             AND i.indrelid = pg_catalog.to_regclass('kalillac.account_data_keys'))""", n=sorted(DEFERRED_KEYS))
        if set(structure[0][0]) != DEFERRED_KEYS or structure[0][1] != 1:
            raise invalid
    except KeyStartupRefused:
        raise
    except Exception:
        raise KeyStartupRefused("key_schema_unreadable") from None

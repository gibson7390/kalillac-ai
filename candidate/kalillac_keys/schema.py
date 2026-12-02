"""The S4 catalog this release qualifies, checked at startup from what PostgreSQL enforces (never from migration text).

verify_key_schema(session, ...) raises KeyStartupRefused("key_schema_invalid") unless all three hold:

1. **The enforcement objects are exactly the reviewed ones.** A canonical description of every object stage S4 adds is
   built from the catalog and its SHA-256 compared with the pinned value for the database's level (0030 alone, or
   0030 with 0031). It contains, for every S4 table: kind, persistence, owner, row-security flags and every ACL entry
   (grantee, right, grant option, grantor); every column (number, name, type, NOT NULL, default, collation, column
   ACL); every constraint as PostgreSQL renders it (`pg_get_constraintdef`: CHECK expressions, primary and unique
   keys, and each foreign key's source columns, target relation, target columns, actions and deferral) with its
   deferrable, deferred and validated flags, and every foreign key elsewhere that refers to an S4 table; every index
   as rendered (`pg_get_indexdef`: key columns, uniqueness and predicate) with valid, ready and live; every trigger
   as rendered (`pg_get_triggerdef`: timing, events, row or statement, the function it executes, constraint
   deferral) with its enabled state; that there is no rule and no policy; and for every S4 function its identity,
   owner, SECURITY DEFINER, configuration (the fixed search_path), volatility, strictness, leakproofness, language,
   body (SHA-256), result and ACL, and that no overload of its name exists; and the maintenance role's column
   rights on `kalillac.users` (the lifecycle columns it reads and the inert row-lock anchor). Role names are replaced by their place
   (owner, runtime, maintenance, executor, service, operator, registration, PUBLIC), so the value does not depend
   on a deployment's names; any other role appears by name and so cannot match.
2. **The roles are exactly shaped.** The maintenance role K: no attribute (NOLOGIN, NOINHERIT), exactly one membership
   edge (owner -> K, SET only), member of nothing. No application login (runtime, registration, V1 service, V1
   operator) is a superuser, can bypass row security, create roles or replicate, or can reach the owner, K or the V1
   executor by membership, inheritance or SET ROLE. The **effective** rights of each principal on every S4 table and
   function (has_table_privilege, has_any_column_privilege, has_function_privilege: PUBLIC and every inherited
   grant counted) are exactly the reviewed matrix.
3. **The session is who it must be** (when `login` is given): session_user and current_user are that login, which is
   none of the owner, K or the V1 executor, and holds no superuser, row-security bypass or role creation.

What this does not claim: protection against an operator who may already replace trusted code or administer the
owner role. It detects a misconfigured or drifted catalog, not a hostile superuser.
"""
from __future__ import annotations

import hashlib

from .errors import KeyStartupRefused

# The reviewed bodies of migration 0030 (a test recomputes them from the migration itself).
FUNCTIONS = {
    "kalillac.service_gate_shared()": "a889709063388c4a014935933be7979f5c0ea24cc84912b01dbbd05c9a652e74",
    "kalillac.ensure_account_key(uuid,text,bytea,bytea,bytea)": "0ceb415fd09cdc5255a526b03a38d859df0dd4876ed52ab56ff4043b46a35cf8",
    "kalillac.create_account_key(uuid,uuid,integer,text,text,bytea,bytea,bytea)": "f439dfd79f06127656735187be99b8cd7b1eaef1a1079fe94ba68f1d80e49a94",
    "kalillac.switch_write_version(uuid,uuid,bigint,integer,integer)": "cdfb4e2f028748ffaaa2db6525f29ef86f5298435d8f3c05c3589ee51b3c5249",
    "kalillac.rewrap_account_key(uuid,integer,text,text,bytea,bytea,bytea)":
        "e02d4ccdfb6734514dfde3064ae9cc3983f4a17eb59a5107b693e4ffde0492f1",
    "kalillac.retire_account_key(uuid,integer)": "52775743bb15f838f632f1eb173ad0a04041ac57d164af693498789441d8abe8",
    "kalillac.initialize_content_deployment(uuid)": "fae0f8f7d12965da1000fd2d88f933294f2a0861825ac4ff8cc2e79ca6db6432",
    "kalillac.register_key_version(text,bytea,uuid)": "d3d6698878c1ee5eab3d0874a0be79cb097f2add0bb9007bbea9abe77345c74e",
}
# The guard trigger functions: ordinary (not SECURITY DEFINER), owned by the tables' owner, executable by nobody else.
GUARD_FUNCTIONS = {
    "account_key_state_guard": "8788a3fc6d0e008b505ea5566d609ff6003905e7ad6d594658c6941c5592ef15",
    "account_data_keys_guard": "f728ecc1453a3f01dc9304b4dc63ebf62d41793d2e14603d4410dfaabd0cef9c",
    "content_key_versions_guard": "b12a40b3895810fb6e7032b0cddf21336633474aa46fb39fae6fea67c789adc3",
    "key_table_immutable_guard": "06bccac4ccdf39c3cacbb2c9200887d48aadc4b093b26080bc04a86aa91a86fc",
    "account_key_consistency": "e98450c18142120020869289d2014b530d322ec5c8b39688ac914a06413e9aa5",
    "account_key_rotations_guard": "4832d9299f2f81db7dc1d98c8637d1e86cc15c0aaee22280642d26521abb9d2a",
}
GATE = "kalillac.service_gate_shared()"
ENSURE = "kalillac.ensure_account_key(uuid,text,bytea,bytea,bytea)"
RUNTIME_FUNCTIONS = frozenset({GATE, ENSURE})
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
    "account_key_rotations": {"trg_account_key_rotations_guard", "trg_account_key_rotations_truncate_guard"},
    "service_gate": {"trg_service_gate_guard", "trg_service_gate_truncate_guard"},
}
# Every function and trigger name 0030 adds to the schema (the V1 classifier's inventory is exact).
FUNCTION_NAMES = frozenset(signature.split(".", 1)[1].split("(", 1)[0] for signature in FUNCTIONS) | frozenset(GUARD_FUNCTIONS)
TRIGGER_NAMES = frozenset(name for names in TRIGGERS.values() for name in names)

# 0031's objects: the deletion evidence and the read-only status authority (V1 executor's, the V1 service may run it).
DELETION_TABLES = ("account_deletion_outcomes", "account_deletion_bindings")
STATUS = "kalillac.v1_deletion_status(text)"
DELETION_FUNCTIONS = (STATUS, "kalillac.account_deletion_outcomes_guard()")

# SHA-256 of the canonical description (describe_catalog) of a correct database at each level.
CATALOG_SHA256 = {"keyed": "17ec63d07be75e44fcc83e2c29cd7c5060ec66ae692917694f2c6545c0ad049a",
                  "gated": "18380d78240c0592111ab7efebf6bd603dfffb6d0b17741b16398a7ebd7b4683"}

TABLE_RIGHTS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_RIGHTS = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
PLACES = ("owner", "runtime", "maintenance", "registration", "executor", "service", "operator")


def _rows(session, sql, **parameters):
    from sqlalchemy import text
    return [tuple(row) for row in session.execute(text(sql), parameters).all()]


def _roles():
    """{place: role name} for every principal this check knows. Raises KeyStartupRefused when a required name is not
    configured or two places share a name."""
    import os
    from kalillac_db.migration_roles import (key_maintenance_role, migration_app_role, migration_owner_role,
                                             v1_security_executor_role, v1_security_operator_role,
                                             v1_security_service_role, validate_role_name)
    try:
        roles = {"maintenance": key_maintenance_role(), "runtime": migration_app_role(),
                 "owner": migration_owner_role(),
                 "registration": validate_role_name(os.environ.get("KALILLAC_MIGRATION_REGISTRATION_ROLE",
                                                                   "kalillac_registration"), "registration role")}
    except ValueError:
        raise KeyStartupRefused("key_roles_unconfigured") from None
    for place, read in (("executor", v1_security_executor_role), ("service", v1_security_service_role),
                        ("operator", v1_security_operator_role)):
        try:
            roles[place] = read()
        except ValueError:
            pass
    if len(set(roles.values())) != len(roles):
        raise KeyStartupRefused("key_roles_unconfigured")
    return roles


def level_objects(level: str):
    """(tables, function signatures) of S4 at `level`."""
    tables = (GATE_TABLE, *KEY_TABLES) + (DELETION_TABLES if level == "gated" else ())
    functions = (*FUNCTIONS, *(f"kalillac.{name}()" for name in GUARD_FUNCTIONS)) + (
        DELETION_FUNCTIONS if level == "gated" else ())
    return tables, functions


_DESCRIBE = """
WITH named(place, oid) AS (
  SELECT p.place, r.oid FROM unnest(CAST(:places AS text[]), CAST(:names AS text[])) p(place, name)
  JOIN pg_catalog.pg_roles r ON r.rolname = p.name),
 label(oid, name) AS (
  SELECT r.oid, coalesce((SELECT n.place FROM named n WHERE n.oid = r.oid), r.rolname) FROM pg_catalog.pg_roles r
  UNION ALL SELECT 0, 'PUBLIC'),
 rels AS (SELECT c.oid, c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'kalillac' AND c.relname = ANY (CAST(:tables AS text[])))
SELECT 'relation|' || c.relname || '|' || c.relkind::text || '|' || c.relpersistence::text || '|'
       || (SELECT l.name FROM label l WHERE l.oid = c.relowner) || '|' || c.relrowsecurity || '|'
       || c.relforcerowsecurity || '|' || c.relhasrules || '|'
       || coalesce((SELECT pg_catalog.string_agg(g.name || ':' || a.privilege_type || ':' || a.is_grantable || ':'
                    || o.name, ',' ORDER BY g.name, a.privilege_type)
                    FROM pg_catalog.aclexplode(c.relacl) a JOIN label g ON g.oid = a.grantee
                    JOIN label o ON o.oid = a.grantor), 'DEFAULT')
  FROM pg_catalog.pg_class c JOIN rels r ON r.oid = c.oid
UNION ALL
SELECT 'column|' || r.relname || '|' || a.attnum || '|' || a.attname || '|'
       || pg_catalog.format_type(a.atttypid, a.atttypmod) || '|' || a.attnotnull || '|'
       || coalesce(pg_catalog.pg_get_expr(d.adbin, d.adrelid), '') || '|' || a.attidentity::text || a.attgenerated::text || '|'
       || coalesce(a.attcollation::pg_catalog.regcollation::text, '') || '|'
       || coalesce((SELECT pg_catalog.string_agg(g.name || ':' || x.privilege_type || ':' || x.is_grantable || ':'
                    || o.name, ',' ORDER BY g.name, x.privilege_type)
                    FROM pg_catalog.aclexplode(a.attacl) x JOIN label g ON g.oid = x.grantee
                    JOIN label o ON o.oid = x.grantor), '')
  FROM pg_catalog.pg_attribute a JOIN rels r ON r.oid = a.attrelid
  LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
  WHERE a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT 'constraint|' || r.relname || '|' || k.conname || '|' || k.contype::text || '|'
       || pg_catalog.pg_get_constraintdef(k.oid, true) || '|' || k.condeferrable || '|' || k.condeferred || '|'
       || k.convalidated || '|' || k.connoinherit
  FROM pg_catalog.pg_constraint k JOIN rels r ON r.oid = k.conrelid WHERE k.contype <> 'n'
UNION ALL
SELECT 'referenced-by|' || f.relname || '|' || k.conname || '|' || n.nspname || '.' || s.relname
  FROM pg_catalog.pg_constraint k JOIN rels f ON f.oid = k.confrelid JOIN pg_catalog.pg_class s ON s.oid = k.conrelid
  JOIN pg_catalog.pg_namespace n ON n.oid = s.relnamespace WHERE k.contype = 'f'
UNION ALL
SELECT 'index|' || r.relname || '|' || i.relname || '|' || pg_catalog.pg_get_indexdef(i.oid) || '|' || x.indisvalid
       || '|' || x.indisready || '|' || x.indislive || '|' || x.indimmediate
  FROM pg_catalog.pg_index x JOIN rels r ON r.oid = x.indrelid JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid
UNION ALL
SELECT 'trigger|' || r.relname || '|' || t.tgname || '|' || pg_catalog.pg_get_triggerdef(t.oid, true) || '|'
       || t.tgenabled::text || '|' || t.tgdeferrable || '|' || t.tginitdeferred
  FROM pg_catalog.pg_trigger t JOIN rels r ON r.oid = t.tgrelid WHERE NOT t.tgisinternal
UNION ALL
SELECT 'rule|' || r.relname || '|' || w.rulename FROM pg_catalog.pg_rewrite w JOIN rels r ON r.oid = w.ev_class
UNION ALL
SELECT 'policy|' || r.relname || '|' || p.polname FROM pg_catalog.pg_policy p JOIN rels r ON r.oid = p.polrelid
UNION ALL
SELECT 'function|' || s.signature || '|' || coalesce(p.oid::pg_catalog.regprocedure::text, 'MISSING') || '|'
       || coalesce((SELECT l.name FROM label l WHERE l.oid = p.proowner), '') || '|' || coalesce(p.prosecdef::text, '')
       || '|' || coalesce(pg_catalog.array_to_string(p.proconfig, ';'), '') || '|' || coalesce(p.provolatile::text, '')
       || '|' || coalesce(p.proisstrict::text, '') || '|' || coalesce(p.proleakproof::text, '') || '|'
       || coalesce(p.proparallel::text, '') || '|' || coalesce(g.lanname::text, '') || '|'
       || coalesce(pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex'), '') || '|'
       || coalesce(pg_catalog.pg_get_function_result(p.oid), '') || '|'
       || coalesce((SELECT pg_catalog.string_agg(e.name || ':' || a.privilege_type || ':' || a.is_grantable || ':'
                    || o.name, ',' ORDER BY e.name)
                    FROM pg_catalog.aclexplode(p.proacl) a JOIN label e ON e.oid = a.grantee
                    JOIN label o ON o.oid = a.grantor), 'DEFAULT')
  FROM pg_catalog.unnest(CAST(:functions AS text[])) s(signature)
  LEFT JOIN pg_catalog.pg_proc p ON p.oid = pg_catalog.to_regprocedure(s.signature)
  LEFT JOIN pg_catalog.pg_language g ON g.oid = p.prolang
UNION ALL
SELECT 'users-column|' || a.attname || '|' || pg_catalog.string_agg(x.privilege_type || ':' || x.is_grantable || ':'
       || o.name, ',' ORDER BY x.privilege_type)
  FROM pg_catalog.pg_attribute a CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) x
  JOIN label g ON g.oid = x.grantee JOIN label o ON o.oid = x.grantor
  WHERE a.attrelid = 'kalillac.users'::pg_catalog.regclass AND a.attnum > 0 AND NOT a.attisdropped
    AND g.name = 'maintenance'
  GROUP BY a.attname
UNION ALL
SELECT 'overloads|' || s.name || '|' || (SELECT pg_catalog.count(*) FROM pg_catalog.pg_proc p
       JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'kalillac' AND p.proname = s.name)
  FROM pg_catalog.unnest(CAST(:function_names AS text[])) s(name)
"""


def describe_catalog(session, level: str, roles: dict | None = None) -> list[str]:
    """The canonical description of every S4 object at `level` ('keyed': 0030; 'gated': 0030 and 0031), sorted."""
    roles = _roles() if roles is None else roles
    tables, functions = level_objects(level)
    places = sorted(roles)
    names = sorted({signature.split(".", 1)[1].split("(", 1)[0] for signature in functions})
    return sorted(row[0] for row in _rows(session, _DESCRIBE, places=places, names=[roles[p] for p in places],
                                          tables=list(tables), functions=list(functions), function_names=names))


def catalog_digest(lines) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# --- effective rights: the reviewed matrix -----------------------------------------------------------------------
def expected_table_rights(level: str) -> dict:
    """{place: {(table, right)}} of effective table-level rights of every principal but the owner."""
    written = ("content_key_versions", "account_key_state", "account_data_keys", "account_key_rotations")
    expected = {
        "runtime": {(table, "SELECT") for table in KEY_TABLES},
        "maintenance": {(table, right) for table in written for right in ("SELECT", "INSERT", "UPDATE")}
                       | {("content_deployment", "SELECT"), ("content_deployment", "INSERT"), ("service_gate", "SELECT")},
        "registration": set(), "executor": set(), "service": set(), "operator": set(),
    }
    if level == "gated":
        expected["executor"] = {(table, right) for table in DELETION_TABLES for right in ("SELECT", "INSERT")}
    return expected


def expected_column_rights(level: str) -> dict:
    """{place: {(table, right)}}: column-level rights beyond the table-level ones (has_any_column_privilege)."""
    expected = {place: set() for place in ("runtime", "registration", "executor", "service", "operator")}
    expected["maintenance"] = {("service_gate", "UPDATE")}
    return expected


def expected_execute(level: str) -> dict:
    """{place: the S4 functions it may execute}."""
    expected = {"runtime": set(RUNTIME_FUNCTIONS), "maintenance": set(FUNCTIONS), "registration": set(),
                "executor": set(), "service": set(), "operator": set()}
    if level == "gated":
        expected["executor"] = {GATE, STATUS}
        expected["service"] = {STATUS}
    return expected


def effective_rights(session, roles: dict, level: str) -> dict:
    """{place: (table rights, column-only rights, executable functions)} as PostgreSQL decides them now."""
    tables, functions = level_objects(level)
    present = {place: name for place, name in roles.items() if place != "owner"
               and _rows(session, "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r", r=name)}
    held = {place: (set(), set(), set()) for place in present}
    places, names = list(present), list(present.values())
    for place, table, right in _rows(session, """SELECT p.place, t.name, r.name
        FROM unnest(CAST(:places AS text[]), CAST(:names AS text[])) p(place, name)
        CROSS JOIN pg_catalog.unnest(CAST(:tables AS text[])) t(name)
        CROSS JOIN pg_catalog.unnest(CAST(:rights AS text[])) r(name)
        WHERE pg_catalog.has_table_privilege(p.name, 'kalillac.' || t.name, r.name)""",
            places=places, names=names, tables=list(tables), rights=list(TABLE_RIGHTS)):
        held[place][0].add((table, right))
    for place, table, right in _rows(session, """SELECT p.place, t.name, r.name
        FROM unnest(CAST(:places AS text[]), CAST(:names AS text[])) p(place, name)
        CROSS JOIN pg_catalog.unnest(CAST(:tables AS text[])) t(name)
        CROSS JOIN pg_catalog.unnest(CAST(:rights AS text[])) r(name)
        WHERE pg_catalog.has_any_column_privilege(p.name, 'kalillac.' || t.name, r.name)
          AND NOT pg_catalog.has_table_privilege(p.name, 'kalillac.' || t.name, r.name)""",
            places=places, names=names, tables=list(tables), rights=list(COLUMN_RIGHTS)):
        held[place][1].add((table, right))
    for place, signature in _rows(session, """SELECT p.place, f.signature
        FROM unnest(CAST(:places AS text[]), CAST(:names AS text[])) p(place, name)
        CROSS JOIN pg_catalog.unnest(CAST(:functions AS text[])) f(signature)
        WHERE pg_catalog.to_regprocedure(f.signature) IS NOT NULL
          AND pg_catalog.has_function_privilege(p.name, pg_catalog.to_regprocedure(f.signature), 'EXECUTE')""",
            places=places, names=names, functions=list(functions)):
        held[place][2].add(signature)
    return held


def _rights(session, roles: dict, level: str) -> None:
    held = effective_rights(session, roles, level)
    if not {"runtime", "maintenance"} <= set(held) or (level == "gated" and not {"executor", "service"} <= set(held)):
        raise KeyStartupRefused("key_schema_invalid")
    tables, columns, executes = expected_table_rights(level), expected_column_rights(level), expected_execute(level)
    if any(held[place] != (tables[place], columns[place], executes[place]) for place in held):
        raise KeyStartupRefused("key_schema_invalid")


def _role_shape(session, roles: dict) -> None:
    maintenance, owner = roles["maintenance"], roles["owner"]
    attributes = _rows(session, """SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
        rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = :k""", k=maintenance)
    if attributes != [(False, False, False, False, False, False, False)]:
        raise KeyStartupRefused("key_schema_invalid")
    edges = _rows(session, """SELECT pg_catalog.pg_get_userbyid(m.roleid), pg_catalog.pg_get_userbyid(m.member),
        m.admin_option, m.inherit_option, m.set_option FROM pg_catalog.pg_auth_members m
        WHERE m.roleid = pg_catalog.to_regrole(:k) OR m.member = pg_catalog.to_regrole(:k)""", k=maintenance)
    if edges != [(maintenance, owner, False, False, True)]:
        raise KeyStartupRefused("key_schema_invalid")
    # No application login reaches a privileged role, by any path, or holds a dangerous attribute.
    existing = {row[0] for row in _rows(session, "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = ANY (:r)",
                                        r=list(roles.values()))}
    logins = [roles[place] for place in ("runtime", "registration", "service", "operator")
              if roles.get(place) in existing]
    privileged = [roles[place] for place in ("owner", "maintenance", "executor") if roles.get(place) in existing]
    reach = _rows(session, """SELECT 1 FROM pg_catalog.unnest(CAST(:logins AS text[])) l(name)
        JOIN pg_catalog.pg_roles r ON r.rolname = l.name
        CROSS JOIN pg_catalog.unnest(CAST(:privileged AS text[])) p(name)
        WHERE r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolreplication
           OR pg_catalog.pg_has_role(l.name, p.name, 'MEMBER') OR pg_catalog.pg_has_role(l.name, p.name, 'USAGE')
           OR pg_catalog.pg_has_role(l.name, p.name, 'SET')""", logins=logins, privileged=privileged)
    if reach:
        raise KeyStartupRefused("key_schema_invalid")


def _identity(session, login: str, roles: dict) -> None:
    found = _rows(session, """SELECT session_user, current_user, r.rolsuper, r.rolbypassrls, r.rolcreaterole
        FROM pg_catalog.pg_roles r WHERE r.rolname = current_user""")
    if (len(found) != 1 or found[0][0] != login or found[0][1] != login or any(found[0][2:])
            or login != roles["runtime"]):
        raise KeyStartupRefused("key_session_identity")


def database_level(session) -> str | None:
    """'gated' when 0031's objects exist, 'keyed' when only 0030's do, None below 0030."""
    found = _rows(session, """SELECT pg_catalog.to_regprocedure('kalillac.service_gate_shared()') IS NOT NULL,
        pg_catalog.to_regclass('kalillac.account_deletion_outcomes') IS NOT NULL""")[0]
    return ("gated" if found[1] else "keyed") if found[0] else None


def verify_key_schema(session, *, gated_executor: bool | None = None, login: str | None = None) -> None:
    """Raises KeyStartupRefused. gated_executor: whether the database must be at 0031 (True), must be at 0030 only
    (False), or may be at either (None: the level found). login: the role the session must be (the runtime login,
    for the key service)."""
    invalid = KeyStartupRefused("key_schema_invalid")
    try:
        roles = _roles()
        if login is not None:
            _identity(session, login, roles)
        level = database_level(session)
        if level is None or (gated_executor is True and level != "gated") or (
                gated_executor is False and level != "keyed"):
            raise invalid
        if catalog_digest(describe_catalog(session, level, roles)) != CATALOG_SHA256[level]:
            raise invalid
        _role_shape(session, roles)
        _rights(session, roles, level)
    except KeyStartupRefused:
        raise
    except Exception:
        raise KeyStartupRefused("key_schema_unreadable") from None

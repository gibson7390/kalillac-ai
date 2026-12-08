"""0020 without a database: its place in the graph, the exact statements it runs, the session proof
and admission it reuses, the widened event types, and the classifier's knowledge of all of it."""
from __future__ import annotations

import hashlib
import importlib.util
import re
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text as sql_text

import kalillac_accounts.v1_schema as v1_schema
from test_account_migration import _config

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
NAMES = {"service": "kalillac_s", "executor": "kalillac_e", "owner": "kalillac_o", "runtime": "kalillac_r"}


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _module():
    return _load("v1_0020_password_change", "0020_v1_password_change_authority.py")


def test_0020_sits_directly_after_0019_below_0021():
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision("0021_registration_activation").down_revision == "0020_v1_password_change"
    assert script.get_revision("0020_v1_password_change").down_revision == "0019_v1_password_reset"
    module = _module()
    assert (module.revision, module.down_revision, module.branch_labels, module.depends_on) == (
        "0020_v1_password_change", "0019_v1_password_reset", None, None)


def test_the_classifier_knows_the_exact_body_event_types_and_unchanged_grants():
    module = _module()
    assert hashlib.sha256(module.BODY.encode()).hexdigest() == v1_schema.CHANGE_PASSWORD_SOURCE_SHA256
    assert v1_schema.CHANGE_PASSWORD_SIGNATURE == module.SIGNATURE.replace(", ", ",")
    assert "SECURITY DEFINER" in module.FUNCTION and "SET search_path = pg_catalog, pg_temp" in module.FUNCTION
    assert module.EVENT_TYPES == v1_schema.EVENT_TYPES_V2 and module.EVENT_TYPES_BEFORE == v1_schema.EVENT_TYPES
    reserved = _load("v1_0012_for_0020", "0012_v1_account_security.py")
    assert reserved.EVENT_TYPES == v1_schema.EVENT_TYPES                  # 0012's list, unchanged.
    assert module.EXECUTOR_COLUMN_GRANTS == _load("v1_0019_for_0020", "0019_v1_password_reset_authority.py") \
        .EXECUTOR_COLUMN_GRANTS                                            # No new grant to E.
    assert module._rendered(v1_schema.EVENT_TYPES_V2) == v1_schema._among("event_type", v1_schema.EVENT_TYPES_V2)


def test_the_session_proof_and_admission_are_revocations_own():
    module = _module()
    revocation = _load("v1_0013_for_0020", "0013_v1_session_revocation_authority.py")
    assert module.ADMISSION in revocation.BODY and module.ADMISSION in module.BODY
    for clause in ("SELECT s.user_id INTO v_user FROM kalillac.account_sessions s\n"
                   "   WHERE s.id = p_session_id AND s.token_hash = p_token_hash;",
                   "WHERE s.id = p_session_id AND s.token_hash = p_token_hash AND s.user_id = v_user FOR UPDATE;"):
        assert clause in revocation.BODY and clause in module.BODY
    body = module.BODY
    assert body.index("FROM kalillac.users u WHERE u.id = v_user FOR UPDATE") < body.index("AND s.user_id = v_user FOR UPDATE")
    assert "v_hash IS DISTINCT FROM p_verified_password_hash" in body and "OR v_reset" in body
    # The presented session stays; the epoch does not move; only the hash column is written on users.
    assert "AND id <> p_session_id" in body and "sessions_valid_after =" not in body
    assert "UPDATE kalillac.users SET password_hash = p_new_password_hash WHERE id = v_user;" in body
    assert "RAISE" not in body and body.count("p_verified_password_hash") == 3


def test_the_upgrade_proves_0019_widens_the_event_types_installs_one_function_and_proves_the_result():
    module = _module()
    statements = module.upgrade_statements(NAMES)
    assert "V1_PASSWORD_CHANGE_PREREQUISITE_INVALID" in statements[0] and "v1_reset_password" in statements[0]
    assert "V1_PASSWORD_CHANGE_PREREQUISITE_INVALID" in statements[1] and "v1_change_password" in statements[1]
    assert "''password_reset''::character varying])" in statements[1]      # 0012's constraint, exactly.
    assert statements[2:-1] == [
        "ALTER TABLE kalillac.account_security_events DROP CONSTRAINT ck_account_security_events_type",
        "ALTER TABLE kalillac.account_security_events ADD CONSTRAINT ck_account_security_events_type CHECK "
        "(event_type IN ('session_revoke_others','session_revoke_all','password_reset','password_change'))",
        "GRANT CREATE ON SCHEMA kalillac TO kalillac_e",
        module.FUNCTION,
        "REVOKE ALL ON FUNCTION kalillac.v1_change_password(uuid, uuid, text, text, text) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION kalillac.v1_change_password(uuid, uuid, text, text, text) TO kalillac_s",
        "ALTER FUNCTION kalillac.v1_change_password(uuid, uuid, text, text, text) OWNER TO kalillac_e",
        "REVOKE CREATE ON SCHEMA kalillac FROM kalillac_e",
    ]
    post = statements[-1]
    assert "V1_PASSWORD_CHANGE_POSTCONDITION_INVALID" in post
    assert post.count("(fn, issue, ending, resetting, changing)") == 6
    assert "<> 10" in post and "AND d.deptype = 'o') <> 5" in post
    assert hashlib.sha256(module.BODY.encode()).hexdigest() in post
    assert "''password_change''::character varying])" in post
    assert not any(word in " ".join(statements[2:-1]).replace(module.FUNCTION, "") for word in ("ROLE ", " ON kalillac.users"))


def test_the_downgrade_refuses_while_change_history_exists_and_restores_0019():
    statements = _module().downgrade_statements(NAMES)
    assert "V1_PASSWORD_CHANGE_POSTCONDITION_INVALID" in statements[0]
    assert "V1_PASSWORD_CHANGE_DOWNGRADE_REFUSED" in statements[1] and "event_type = 'password_change'" in statements[1]
    assert statements[2:9] == [
        "GRANT CREATE ON SCHEMA kalillac TO kalillac_e", "SET ROLE kalillac_e",
        "DROP FUNCTION kalillac.v1_change_password(uuid, uuid, text, text, text)", "SET ROLE kalillac_o",
        "REVOKE CREATE ON SCHEMA kalillac FROM kalillac_e",
        "ALTER TABLE kalillac.account_security_events DROP CONSTRAINT ck_account_security_events_type",
        "ALTER TABLE kalillac.account_security_events ADD CONSTRAINT ck_account_security_events_type CHECK "
        "(event_type IN ('session_revoke_others','session_revoke_all','password_reset'))"]
    assert all("V1_PASSWORD_CHANGE_DOWNGRADE_INVALID" in statement for statement in statements[9:])
    assert len(statements) == 11


def test_offline_downgrade_is_refused(monkeypatch):
    module = _module()

    class Context:
        as_sql = True

        class dialect:
            name = "postgresql"
    monkeypatch.setattr(module.op, "get_context", lambda: Context())
    with pytest.raises(RuntimeError, match="V1_PASSWORD_CHANGE_OFFLINE_DOWNGRADE_UNSUPPORTED"):
        module.downgrade()


# What PostgreSQL 16 stored for 0012's constraint on a disposable cluster (pg_constraint.conbin, 2026-12-08): as the
# migration built it, as pg_restore rebuilt it from a dump of that, and as `IN (...)` is stored while an implicit
# character varying[] -> text[] cast resolves through a function, which prints exactly like the first.
def _constant(location, *header_then_bytes):
    return ("{CONST :consttype 1043 :consttypmod -1 :constcollid 100 :constlen -1 :constbyval false :constisnull false"
            f" :location {location} :constvalue {len(header_then_bytes)} [ " + " ".join(map(str, header_then_bytes)) + " ]}")


def _bytes(value):
    return ((len(value) + 4) * 4, 0, 0, 0, *value.encode())


def _comparison(relabelformat, location, array):
    return ("{SCALARARRAYOPEXPR :opno 98 :opfuncid 67 :hashfuncid 0 :negfuncid 0 :useOr true :inputcollid 100 :args"
            " ({RELABELTYPE :arg {VAR :varno 1 :varattno 3 :vartype 1043 :vartypmod 36 :varcollid 100 :varnullingrels (b)"
            " :varlevelsup 0 :varnosyn 1 :varattnosyn 3 :location 495} :resulttype 25 :resulttypmod -1 :resultcollid 100"
            f" :relabelformat {relabelformat} :location {location}}} {array}) :location 506}}")


def _literals(values):
    return ("{ARRAYEXPR :array_typeid 1015 :array_collid 100 :element_typeid 1043 :elements ("
            + " ".join(_constant(510 + 24 * i, *_bytes(v)) for i, v in enumerate(values))
            + ") :multidims false :location -1}")


def stored_as_built(values):
    return _comparison(2, -1, (
        "{ARRAYCOERCEEXPR :arg " + _literals(values) + " :elemexpr {RELABELTYPE :arg {CASETESTEXPR :typeId 1043"
        " :typeMod -1 :collation 0} :resulttype 25 :resulttypmod -1 :resultcollid 100 :relabelformat 2 :location -1}"
        " :resulttype 1009 :resulttypmod -1 :resultcollid 100 :coerceformat 2 :location -1}"))


def stored_as_restored(values):
    return _comparison(1, 272, (
        "{ARRAYEXPR :array_typeid 1009 :array_collid 100 :element_typeid 25 :elements ("
        + " ".join("{RELABELTYPE :arg " + _constant(293 + 44 * i, *_bytes(v)) + " :resulttype 25 :resulttypmod -1"
                   " :resultcollid 100 :relabelformat 1 :location -1}" for i, v in enumerate(values))
        + ") :multidims false :location 287}"))


def stored_through_a_function(values):
    return _comparison(2, -1, (
        "{FUNCEXPR :funcid 16897 :funcresulttype 1009 :funcretset false :funcvariadic false :funcformat 2"
        " :funccollid 100 :inputcollid 100 :args (" + _literals(values) + ") :location -1}"))


def _matches(pattern, stored):
    # PostgreSQL's bracket expressions as Python reads them: only its `[[]` needs another spelling.
    return re.search(pattern.replace("[[]", r"\["), stored) is not None


def test_the_fixtures_are_what_postgresql_16_stored():
    built = stored_as_built(v1_schema.EVENT_TYPES)
    assert built.startswith("{SCALARARRAYOPEXPR :opno 98 :opfuncid 67 ") and built.count("{CONST ") == 3
    assert (":constvalue 25 [ 100 0 0 0 115 101 115 115 105 111 110 95 114 101 118 111 107 101 95 111 116 104 101 114 115 ]"
            in built)                                                      # session_revoke_others
    assert ":constvalue 18 [ 72 0 0 0 112 97 115 115 119 111 114 100 95 114 101 115 101 116 ]}) :multidims" in built
    restored = stored_as_restored(v1_schema.EVENT_TYPES)
    assert restored.count("{RELABELTYPE :arg {CONST ") == 3 and "ARRAYCOERCEEXPR" not in restored
    assert "{FUNCEXPR " in stored_through_a_function(v1_schema.EVENT_TYPES)


def test_the_prerequisite_accepts_0012s_constraint_as_built_or_as_restored_each_with_its_stored_expression():
    module = _module()
    before = module.EVENT_TYPES_BEFORE
    assert module._rendered(before) == v1_schema._among("event_type", v1_schema.EVENT_TYPES)
    assert module._rendered_restored(before) == v1_schema._among_restored("event_type", v1_schema.EVENT_TYPES)
    absent = module.upgrade_statements(NAMES)[1]

    def literal(value):
        return "'" + value.replace("'", "''") + "'"
    one = ("(pg_catalog.pg_get_constraintdef(c.oid, false) = " + literal(module._rendered(before)) + "\n"
           "              AND c.conbin::pg_catalog.text OPERATOR(pg_catalog.~) " + literal(module._stored(before)) + ")")
    other = ("(pg_catalog.pg_get_constraintdef(c.oid, false) = " + literal(module._rendered_restored(before)) + "\n"
             "              AND c.conbin::pg_catalog.text OPERATOR(pg_catalog.~) "
             + literal(module._stored_restored(before)) + ")")
    # One validated CHECK of that name on that table, in one of exactly two forms; each form is a pair.
    assert ("    OR (SELECT pg_catalog.count(*) FROM pg_catalog.pg_constraint c\n"
            "        WHERE c.conrelid = 'kalillac.account_security_events'::pg_catalog.regclass\n"
            "        AND c.conname = 'ck_account_security_events_type' AND c.contype = 'c' AND c.convalidated\n"
            "        AND (" + one + "\n          OR " + other + ")) <> 1 THEN\n"
            "  RAISE EXCEPTION USING MESSAGE = 'V1_PASSWORD_CHANGE_PREREQUISITE_INVALID';") in absent
    assert absent.count("pg_get_constraintdef") == 2 and absent.count("conbin") == 2 and absent.count(" OR ") == 2
    assert absent.startswith("DO $v1_password_change_absent$\nBEGIN\n IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc p")
    # Nothing the statement's two readers would take for their own: alembic binds `:name`, and a backslash's
    # meaning inside a literal is a server setting.
    assert not sql_text(absent)._bindparams and "\\" not in absent and "%" not in absent
    # The downgrade ends on the same proof, under its own message.
    again = module.downgrade_statements(NAMES)[-1]
    assert again == absent.replace("V1_PASSWORD_CHANGE_PREREQUISITE_INVALID", "V1_PASSWORD_CHANGE_DOWNGRADE_INVALID")


def test_each_stored_expression_is_matched_whole_and_only_by_its_own_form():
    module = _module()
    before = module.EVENT_TYPES_BEFORE
    built, restored = stored_as_built(before), stored_as_restored(before)
    as_built, as_restored = module._stored(before), module._stored_restored(before)
    for pattern in (as_built, as_restored):
        assert pattern.startswith("^[{]SCALARARRAYOPEXPR [:]opno 98 [:]opfuncid 67 ") and pattern.endswith("[}]$")
        assert " :" not in pattern and "." not in pattern and "*" not in pattern and "|" not in pattern
        assert "FUNCEXPR" not in pattern
    assert _matches(as_built, built) and not _matches(as_built, restored)
    assert _matches(as_restored, restored) and not _matches(as_restored, built)
    # Parse locations, the column's position and its length modifier are free; nothing else is.
    for form, pattern in ((built, as_built), (restored, as_restored)):
        assert _matches(pattern, form.replace(":location 495", ":location 7").replace(":varattno 3 ", ":varattno 5 ")
                        .replace(":varattnosyn 3 ", ":varattnosyn 5 ").replace(":vartypmod 36 ", ":vartypmod 68 "))
    # A cast resolved through a function prints like the constraint as built and is neither form.
    through = stored_through_a_function(before)
    assert not _matches(as_built, through) and not _matches(as_restored, through)
    for form, pattern in ((built, as_built), (restored, as_restored)):
        for old, new in ((":opno 98 ", ":opno 99 "), (":opfuncid 67 ", ":opfuncid 68 "),
                         (":useOr true", ":useOr false"),
                         (":inputcollid 100 :args", ":inputcollid 950 :args"), (":vartype 1043 ", ":vartype 25 "),
                         (":varcollid 100 ", ":varcollid 950 "), (":constisnull false", ":constisnull true"),
                         (" 114 101 115 101 116 ]", " 114 101 115 97 116 ]"),          # password_resat
                         (":constvalue 18 [ 72 0 0 0 ", ":constvalue 19 [ 76 0 0 0 32 "),
                         (":multidims false", ":multidims true"), (":resulttype 25 ", ":resulttype 1042 ")):
            assert old in form and not _matches(pattern, form.replace(old, new)), old
        assert not _matches(pattern, form + " " + form) and not _matches(pattern, "{BOOLEXPR :args (" + form + ")}")
        assert not _matches(pattern, form[:-1]) and not _matches(pattern, " " + form)
    # Other values, another order, one more and one fewer are other constraints.
    for values in (before[::-1], before + ("x",), before[:2], ("session_revoke_others", "session_revoke_all", "x")):
        assert not _matches(as_built, stored_as_built(values))
        assert not _matches(as_restored, stored_as_restored(values))
    assert _matches(module._stored(module.EVENT_TYPES), stored_as_built(module.EVENT_TYPES))


def test_the_result_is_still_proved_only_as_this_migration_builds_it():
    module = _module()
    post = module.upgrade_statements(NAMES)[-1]
    assert ("pg_catalog.pg_get_constraintdef(c.oid, false) = '"
            + module._rendered(module.EVENT_TYPES).replace("'", "''")) in post
    assert "AND NOT c.condeferrable" in post and "conbin" not in post
    assert module._rendered_restored(module.EVENT_TYPES).replace("'", "''") not in post
    # 0022 reads 0020's rendering and postcondition; both are what they were.
    assert module._rendered(("a", "b")) == ("CHECK (((event_type)::text = ANY ((ARRAY['a'::character varying,"
                                            " 'b'::character varying])::text[])))")
    assert hashlib.sha256(module.POSTCONDITION.encode()).hexdigest() == (
        "b892042d6deca5e77118d0831a23aa00e1a008e010f31cc13b11d94c94becdfb")

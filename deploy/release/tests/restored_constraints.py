"""Launch-schema rehearsal only: the reviewed renderings of every IN-list check the V1 classifier and the commercial
catalog compare exactly, read from a real database, and negative controls proving that any other definition is
refused. Never part of a release: each control alters one constraint inside a transaction it always rolls back.

    restored_constraints.py <candidate dir> <admin url file> <as_built|reviewed> [controls]

Run from the candidate directory with the migration environment (role names). One line per reviewed check:
`rendering <catalog> <table> <constraint> <as_built|restored>`, or `unreviewed <shape>` (the rendering with every
word and literal outside the reviewed vocabulary replaced: never other text) or `missing`. `as_built` requires
every check as the migrations build it (a database never restored); `reviewed` either reviewed rendering.

With `controls`, against the same database (V1: the outbox and audit event checks; commercial: the case kinds
and audit actions): an added, altered or reordered value, a dropped, unreviewed or unvalidated check must each be
refused, naming the altered check (V1: `catalog.<table>.constraints`; commercial:
`<component>.<table>.constraint.<name>.<aspect>`), and a check rebuilt exactly as built must change nothing. An
altered value needs a value no row holds (existing rows must still satisfy the check): a check without one reports
it `unavailable`, and each catalog must try it at least once. One line per control:
`control <catalog> <constraint> <case> ok|unavailable|FAILED <fixed identifier>`.

The last line is RENDERINGS_OK or RENDERINGS_FAILED; the exit status is 0 only after RENDERINGS_OK. Output holds
fixed identifiers and reviewed values only: no URL, credential, row or unreviewed text."""
import os
import re
import sys

NAME = re.compile(r"[a-z_][a-z0-9_]*")
TOKEN = re.compile(r"'(?:[^']|'')*'|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|\s+|.", re.S)
WORDS = frozenset({"CHECK", "ANY", "ARRAY", "AND", "OR", "NOT", "IS", "NULL", "IN", "text", "character", "varying"})
SHAPE_LIMIT = 600


def shape(definition, words):
    """The rendering with only reviewed tokens kept: any other word `unlisted`, literal 'unlisted', number 0 and
    character ?; whitespace single spaces; bounded."""
    out = []
    for token in TOKEN.findall(definition):
        if len(token) >= 2 and token[0] == token[-1] == "'":
            out.append(token if token[1:-1] in words else "'unlisted'")
        elif token[0].isalpha() or token[0] == "_":
            out.append(token if token in words else "unlisted")
        elif token.isdigit():
            out.append("0")
        elif token.isspace():
            out.append(" ")
        else:
            out.append(token if token in "()[]:,=<>." else "?")
    rendered = "".join(out)
    return rendered if len(rendered) <= SHAPE_LIMIT else rendered[:SHAPE_LIMIT] + f"...(+{len(rendered) - SHAPE_LIMIT})"


def reviewed(v1_schema, catalog):
    """[(catalog, table, constraint, column, [(values, as built, as restored)])]: every IN-list check compared
    exactly, with each reviewed value list (the V1 audit event types widened at 0020, 0022 and 0023)."""
    m30 = catalog.migration("0030_commercial_billing_closure")
    m34 = catalog.migration(catalog.FENCE_REVISION)

    def v1(table, name, column, *value_lists):
        if not value_lists:     # the pinned spec itself; its values read back from its own rendering
            value_lists = (tuple(re.findall(r"'([a-z_]+)'::character varying", v1_schema.CONSTRAINTS[table][name][1])),)
        return "v1", table, name, column, [(values, *v1_schema._in_list(column, values)[1:]) for values in value_lists]

    def commercial(table, name, column, value_lists, render=None):
        return "commercial", table, name, column, [
            (values, *((render(c) for c in (catalog.any_check, catalog.any_check_restored)) if render
                       else catalog.any_checks(column, values))) for values in value_lists]
    return [
        v1("account_outbox", "ck_account_outbox_task_type", "task_type"),
        v1("account_security_admission_aggregate", "ck_account_security_admission_aggregate_class", "admission_class"),
        v1("account_security_events", "ck_account_security_events_type", "event_type", v1_schema.EVENT_TYPES,
           v1_schema.EVENT_TYPES_V2, v1_schema.EVENT_TYPES_V3, v1_schema.EVENT_TYPES_V4),
        commercial("billing_cases", catalog.KIND_CHECK, "kind", [m30.KINDS_BEFORE, m30.KINDS]),
        commercial("account_billing", m34.ESCALATION_CHECK, m34.ESCALATION, [m34.ESCALATIONS], catalog.fence_check),
        commercial("admin_audit_events", catalog.ACTION_CHECK, "action",
                   [catalog.migration(name).ACTIONS for name in ("0032_commercial_support_admin",
                                                                 "0033_commercial_closure_terminal")]),
    ]


def judge(entry, definition):
    """(form, values): as_built, restored, unreviewed or missing, and the reviewed value list it carries."""
    for values, built, restored in entry[4]:
        if definition == built:
            return "as_built", values
        if definition == restored:
            return "restored", values
    return ("missing" if definition is None else "unreviewed"), None


def in_list(column, values, suffix=""):
    assert NAME.fullmatch(column) and all(NAME.fullmatch(v) for v in values), "unreviewed identifier"
    return f"CHECK ({column} IN ({', '.join(repr(v) for v in values)})){suffix}"


def main(argv):
    candidate, url_file, expect, extra = argv[1], argv[2], argv[3], argv[4:]
    if expect not in ("as_built", "reviewed") or extra not in ([], ["controls"]):
        print("RENDERINGS_FAILED usage")
        return 2
    sys.path.insert(0, os.path.abspath(candidate))
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import NullPool
    from kalillac_accounts import v1_schema
    from kalillac_db import commercial_catalog as catalog
    owner = os.environ.get("KALILLAC_MIGRATION_OWNER_ROLE", "")
    assert NAME.fullmatch(owner), "owner role"
    with open(url_file, encoding="utf-8") as handle:
        engine = create_engine(handle.read().strip(), poolclass=NullPool, hide_parameters=True)
    entries = reviewed(v1_schema, catalog)
    words = WORDS | {e[3] for e in entries} | {v for e in entries for values, *_ in e[4] for v in values}
    ok = True

    with Session(engine) as session:
        found = dict(((table, name), definition) for table, name, definition in session.execute(text("""
            SELECT t.relname, c.conname, pg_catalog.pg_get_constraintdef(c.oid, false)
              FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class t ON t.oid = c.conrelid
              JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
             WHERE n.nspname = 'kalillac' AND c.contype = 'c' AND c.conname = ANY(:names)"""),
            {"names": [e[2] for e in entries]}).all())
        session.rollback()
    current = {}
    for entry in entries:
        definition = found.get((entry[1], entry[2]))
        form, values = judge(entry, definition)
        current[entry[2]] = values
        good = form == "as_built" if expect == "as_built" else form in ("as_built", "restored")
        ok &= good
        print("rendering", *entry[:3], form, *((shape(definition, words),) if form == "unreviewed" else ()))

    if extra:
        def v1_details(*statements):
            with Session(engine) as session:
                try:
                    for statement in statements:
                        session.execute(text(statement))
                    session.execute(text("SET LOCAL ROLE " + owner))
                    try:
                        v1_schema.classify(session)
                        return ()
                    except v1_schema.V1SchemaRefused as refused:
                        return tuple(refused.details) or (refused.reason,)
                finally:
                    session.rollback()

        def commercial_details(*statements):
            with Session(engine) as session:
                try:
                    for statement in statements:
                        session.execute(text(statement))
                    session.execute(text("SET LOCAL ROLE " + owner))
                    revisions = [r for (r,) in session.execute(
                        text("SELECT version_num FROM kalillac.alembic_version"))]
                    fingerprint = catalog.fingerprint(session, revisions)
                    return (fingerprint.classification, *fingerprint.details)
                finally:
                    session.rollback()

        def used(table, column):
            with Session(engine) as session:
                try:
                    return {v for (v,) in session.execute(
                        text(f"SELECT DISTINCT {column}::text FROM kalillac.{table}"))}
                finally:
                    session.rollback()

        def rebuild(table, name, check):
            return f"ALTER TABLE kalillac.{table} DROP CONSTRAINT {name}, ADD CONSTRAINT {name} {check}"

        def altered(entry):
            """The check with one value no row holds replaced (so existing rows still satisfy it), or None."""
            values = current[entry[2]]
            spare = [v for v in values if v not in used(entry[1], entry[3])]
            return None if not spare else [v + "_altered" if v == spare[0] else v for v in values]

        by_name = {e[2]: e for e in entries}

        def controls(kind, details, entry, target):
            """Each control against `entry`'s check, refused when `target(case)` is named; (all held, whether an
            altered value could be tried: it needs a value no row holds, so existing rows still satisfy the check)."""
            table, name, column, values = entry[1], entry[2], entry[3], current[entry[2]]
            if values is None:
                print("control", kind, name, "all", "FAILED", "unreviewed_baseline")
                return False, False
            changed = altered(entry)
            cases = {
                "additional_value": [rebuild(table, name, in_list(column, (*values, "unreviewed_value")))],
                "altered_value": changed and [rebuild(table, name, in_list(column, changed))],
                "dropped_check": [f"ALTER TABLE kalillac.{table} DROP CONSTRAINT {name}"],
                "reordered_values": [rebuild(table, name, in_list(column, tuple(reversed(values))))],
                "unreviewed_rendering": [rebuild(table, name, f"CHECK (({column})::text = ANY (ARRAY["
                                                 + ", ".join(f"'{v}'::text" for v in values) + "]))")],
                "not_validated": [rebuild(table, name, in_list(column, values, " NOT VALID"))],
            }
            baseline = details()
            good = True
            for case, statements in cases.items():
                if not statements:
                    print("control", kind, name, case, "unavailable")
                    continue
                got = details(*statements)
                refused = target(name, case) in got and target(name, case) not in baseline
                good &= refused
                print("control", kind, name, case, "ok" if refused else "FAILED " + target(name, case))
            same = details(rebuild(table, name, in_list(column, values))) == baseline
            good &= same
            print("control", kind, name, "rebuilt_as_built", "ok" if same else "FAILED changed")
            return good, bool(changed)

        components = {catalog.KIND_CHECK: "c0030", catalog.ACTION_CHECK: "audit_actions"}
        for kind, details, names, target in (
                ("v1", v1_details, ("ck_account_outbox_task_type", "ck_account_security_events_type"),
                 lambda name, case: f"catalog.{by_name[name][1]}.constraints"),
                ("commercial", commercial_details, (catalog.KIND_CHECK, catalog.ACTION_CHECK),
                 lambda name, case: f"{components[name]}.{by_name[name][1]}.constraint.{name}."
                 + ("missing" if case == "dropped_check" else "definition"))):
            runs = [controls(kind, details, by_name[name], target) for name in names]
            ok &= all(good for good, _altered in runs)
            if not any(tried for _good, tried in runs):     # every catalog proves an altered value refused once
                print("control", kind, "altered_value", "FAILED", "no_unused_value")
                ok = False
    print("RENDERINGS_OK" if ok else "RENDERINGS_FAILED", "expect=" + expect, *extra)
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except SystemExit:
        raise
    except BaseException as exc:      # the class only: a message could carry a URL or SQL text
        print("RENDERINGS_FAILED error=" + type(exc).__name__)
        sys.exit(3)

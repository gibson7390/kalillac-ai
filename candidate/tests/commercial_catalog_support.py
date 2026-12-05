"""Catalog facts for judging the commercial fingerprint without PostgreSQL (kalillac_db.commercial_catalog.judge).

head_facts() is this release's head as the reviewed expectation and the migrations describe it, in the shape
commercial_catalog._facts() reads from pg_catalog: the tables, columns, constraints and indexes of 0031 and 0032,
the closure columns and case kinds of 0030, 0034's Checkout fence, 0039's guard body with 0030's trigger, the hold
routine, and the grants of the owner, the runtime role and an isolated administration role. MUTATIONS are named,
independent departures from it, each one mismatch the hosted catalog could show; mutated() applies several at once.
Used by test_commercial_catalog_unit.py and by deploy/release/tests/test_commercialcheck.py (through the real
commercialcheck.py catalog child, with its database driver replaced).
"""
from __future__ import annotations

import copy

from kalillac_db import commercial_catalog as catalog
from kalillac_db.admin_privileges import HOLD_NAME, HOLD_SOURCE_SHA256

KEEPER, APP, ADMIN = "kalillac_owner", "kalillac_app", "kalillac_admin"
OWNER_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
RUNTIME = {"finance_spending_holds": ("SELECT",), "finance_account_buckets": ("SELECT", "INSERT", "UPDATE"),
           "support_requests": ("SELECT", "INSERT")}
# Values a hostile or unexpected catalog may hold: none may ever reach a diagnostic.
HOLD_ARGUMENTS = "p_paused boolean, p_revision bigint, p_now timestamp with time zone"
SECRETS = ("hunter2", "customer@example.com", "postgresql://kalillac_app:hunter2@db.internal/kalillac",
           "sk_live_secretvalue")


def _routine(name, result, arguments, digest, hold_arguments):
    return {"name": name, "arguments": arguments, "result": result, "language": "plpgsql", "volatility": "v",
            "strict": False, "leakproof": False, "parallel": "u", "kind": "f", "definer": True,
            "config": list(catalog.GUARD_CONFIG), "digest": digest, "owner": KEEPER, "acl_null": False,
            "hold_arguments": hold_arguments}


def head_facts() -> dict:
    m30 = catalog.migration("0030_commercial_billing_closure")
    m33 = catalog.migration("0033_commercial_closure_terminal")
    m34 = catalog.migration(catalog.FENCE_REVISION)
    tables = catalog.BASE_TABLES + catalog.FINANCE_TABLES + catalog.SUPPORT_TABLES
    columns = {(table, name): (*shape, "") for table, spec in catalog.COLUMNS.items() for name, shape in spec.items()}
    columns.update({("account_billing", name): (kind, False, False, "", "") for name, kind in catalog.CLOSURE_COLUMNS})
    columns[("account_billing", m34.DEADLINE)] = (catalog.TIMESTAMPTZ, False, False, "", "")
    columns[("account_billing", m34.ESCALATION)] = ("character varying(40)", False, False, "", "")
    columns[("finance_reservations", "account_id")] = ("uuid", False, False, "", "")
    constraints = {table: {name: (kind, f"reviewed {name}") for name, kind in spec.items()}
                   for table, spec in catalog.CONSTRAINTS.items()}
    constraints["admin_audit_events"][catalog.ACTION_CHECK] = ("c", catalog.any_check("action", m33.ACTIONS))
    constraints["billing_cases"] = {catalog.KIND_CHECK: ("c", catalog.any_check("kind", m30.KINDS))}
    constraints["account_billing"] = {m34.ESCALATION_CHECK: ("c", catalog.fence_check())}
    constraints["finance_reservations"] = {catalog.RESERVATION_FK: ("f", "reviewed foreign key")}
    indexes = {table: set(names) for table, names in catalog.INDEXES.items()}
    indexes["finance_reservations"] = {catalog.RESERVATION_INDEX}
    relation_acl = []
    for table in catalog.FINANCE_TABLES + catalog.SUPPORT_TABLES:
        relation_acl += [(table, "", KEEPER, KEEPER, privilege, False, KEEPER) for privilege in OWNER_PRIVILEGES]
    for table, privileges in RUNTIME.items():
        relation_acl += [(table, "", APP, KEEPER, privilege, False, KEEPER) for privilege in privileges]
    schema_acl = [(KEEPER, KEEPER, "USAGE", False), (KEEPER, KEEPER, "CREATE", False), (APP, KEEPER, "USAGE", False)]
    function_acl = [(catalog.GUARD, KEEPER, KEEPER, "EXECUTE", False, KEEPER),
                    (HOLD_NAME, KEEPER, KEEPER, "EXECUTE", False, KEEPER)]
    for entry in sorted(catalog.corrected_admin_grants(fenced=True)):
        if entry[0] == "table":
            relation_acl.append((entry[1], "", ADMIN, KEEPER, entry[2], False, KEEPER))
        elif entry[0] == "column":
            relation_acl.append((entry[1], entry[2], ADMIN, KEEPER, entry[3], False, KEEPER))
        elif entry[0] == "schema":
            schema_acl.append((ADMIN, KEEPER, entry[2], False))
        else:
            function_acl.append((entry[1], ADMIN, KEEPER, entry[2], False, KEEPER))
    return {
        "relations": {table: ("r", KEEPER) for table in tables},
        "schema_owner": KEEPER,
        "columns": columns,
        "constraints": constraints,
        "indexes": indexes,
        "functions": {
            catalog.GUARD: [_routine(catalog.GUARD, "trigger", "", catalog.guard_digests()[catalog.COMPLETE], False)],
            HOLD_NAME: [_routine(HOLD_NAME, "text", HOLD_ARGUMENTS, HOLD_SOURCE_SHA256, True)],
        },
        "function_acl": function_acl,
        "relation_acl": relation_acl,
        "schema_acl": schema_acl,
        "triggers": [(catalog.GUARD_TRIGGER, catalog.SCHEMA, "account_security_events", "O", m30.TRIGGER_DEFINITION,
                      True)],
        "roles": {ADMIN: True, KEEPER: False},
    }


# --- independent departures ------------------------------------------------------------------------------
# name: (mutation, details it must produce). Each is a mismatch the A7 assumptions or a damaged catalog could show.

def _hold(facts):
    return facts["functions"][HOLD_NAME][0]


def _drop_constraint(table, name, *, rename=None):
    def mutate(facts):
        value = facts["constraints"][table].pop(name)
        if rename:
            facts["constraints"][table][rename] = value
    return mutate


def _set(path, value):
    def mutate(facts):
        target = facts
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return mutate


def _add_acl(row):
    return lambda facts: facts["relation_acl"].append(row)


def _remove_acl(row):
    return lambda facts: facts["relation_acl"].remove(row)


MONTH = "ck_finance_account_buckets_month_start_valid"
MONTH_TWICE = "ck_finance_account_buckets_ck_finance_account_buckets_month_start_valid"
ESCALATION_CHECK = "ck_account_billing_checkout_escalation"
MUTATIONS = {
    # The hold routine's argument types read as anything but (boolean, bigint, timestamptz).
    "hold_arguments": (lambda facts: _hold(facts).update(hold_arguments=False),
                       ["c0032.function.commercial_change_spending_hold.arguments"]),
    "hold_body": (lambda facts: _hold(facts).update(digest="0" * 64),
                  ["c0032.function.commercial_change_spending_hold.body"]),
    "hold_config": (lambda facts: _hold(facts).update(config=None),
                    ["c0032.function.commercial_change_spending_hold.config"]),
    # 0031's month_start_valid under another name than the naming convention's (here: prefixed twice).
    "month_start_name": (_drop_constraint("finance_account_buckets", MONTH, rename=MONTH_TWICE),
                         [f"c0031.finance_account_buckets.constraint.{MONTH}.missing",
                          "c0031.finance_account_buckets.constraint_unexpected"]),
    # The identity column with a default expression, and without its identity.
    "identity_default": (_set(("columns", ("finance_spending_holds", "id")), ("bigint", True, True, "d", "")),
                         ["c0031.finance_spending_holds.column.id.default"]),
    "identity_missing": (_set(("columns", ("finance_spending_holds", "id")), ("bigint", True, False, "", "")),
                         ["c0031.finance_spending_holds.column.id.identity"]),
    # 0034's escalation CHECK and 0030's kind CHECK rendered otherwise.
    "escalation_rendering": (_set(("constraints", "account_billing", ESCALATION_CHECK), ("c", "CHECK (other)")),
                             [f"c0034.account_billing.constraint.{ESCALATION_CHECK}.definition"]),
    "kind_rendering": (_set(("constraints", "billing_cases", catalog.KIND_CHECK), ("c", "CHECK (other)")),
                       [f"c0030.billing_cases.constraint.{catalog.KIND_CHECK}.definition"]),
    "action_rendering": (_set(("constraints", "admin_audit_events", catalog.ACTION_CHECK), ("c", "CHECK (other)")),
                         [f"audit_actions.admin_audit_events.constraint.{catalog.ACTION_CHECK}.definition"]),
    # Runtime grants: a second grantee on 0032's table, an extra privilege on 0031's, a grant option.
    "second_runtime_grantee": (_add_acl(("support_requests", "", "kalillac_registration", KEEPER, "SELECT", False,
                                         KEEPER)),
                               ["c0032.runtime.grantees"]),
    "runtime_privilege": (_add_acl(("finance_account_buckets", "", APP, KEEPER, "DELETE", False, KEEPER)),
                          ["c0031.runtime.finance_account_buckets.privileges"]),
    "runtime_grant_option": (lambda facts: facts["relation_acl"].__setitem__(
        facts["relation_acl"].index(("finance_spending_holds", "", APP, KEEPER, "SELECT", False, KEEPER)),
        ("finance_spending_holds", "", APP, KEEPER, "SELECT", True, KEEPER)),
        ["c0031.runtime.finance_spending_holds.grant_option"]),
    # The guard: its trigger disabled, its body 0033's (out of place at the head), its ACL widened.
    "trigger_disabled": (lambda facts: facts.__setitem__("triggers", [
        (*facts["triggers"][0][:3], "D", *facts["triggers"][0][4:])]),
        ["c0030.trigger.trg_account_closure_billing_guard.enabled"]),
    "guard_acl": (lambda facts: facts["function_acl"].append((catalog.GUARD, "PUBLIC", KEEPER, "EXECUTE", False,
                                                              KEEPER)),
                  ["c0030.function.commercial_billing_closure_guard.acl_entries"]),
    "guard_body_terminal": (lambda facts: facts["functions"][catalog.GUARD][0].update(
        digest=catalog.guard_digests()[catalog.TERMINAL]), []),
    # Tables: a column's type, a missing index, a missing table.
    "column_type": (_set(("columns", ("support_requests", "subject")), ("character varying(201)", True, False, "", "")),
                    ["c0032.support_requests.column.subject.type"]),
    "index_missing": (lambda facts: facts["indexes"]["support_requests"].discard("ix_support_requests_user_id"),
                      ["c0032.support_requests.index.ix_support_requests_user_id.missing"]),
    "reservation_index": (lambda facts: facts["indexes"].pop("finance_reservations"),
                          ["c0031.finance_reservations.index.ix_finance_reservations_account_id.missing"]),
    # The administration role: not isolated, short of a reviewed grant.
    "admin_not_isolated": (_set(("roles", ADMIN), False), ["admin.role_not_isolated"]),
    "admin_grant_missing": (_remove_acl(("support_request_notes", "", ADMIN, KEEPER, "INSERT", False, KEEPER)),
                            ["admin.grant_missing.table.support_request_notes.insert"]),
    # The 0034 fence column with another type.
    "fence_column": (_set(("columns", ("account_billing", "checkout_escalation")),
                          ("character varying(64)", False, False, "", "")),
                     ["c0034.account_billing.column.checkout_escalation.type"]),
}


def mutated(names) -> dict:
    facts = head_facts()
    for name in names:
        MUTATIONS[name][0](facts)
    return facts


def hostile(facts=None) -> dict:
    """Unexpected objects and roles named with credentials and customer data: a diagnostic must name none."""
    facts = copy.deepcopy(facts or head_facts())
    for secret in SECRETS:
        facts["constraints"]["support_requests"][secret] = ("c", f"CHECK (contact_email = '{secret}')")
        facts["columns"][("support_requests", secret)] = ("text", False, False, "", "")
        facts["indexes"]["support_requests"].add(secret)
        facts["relation_acl"].append(("support_requests", "", secret, KEEPER, "SELECT", False, KEEPER))
        facts["function_acl"].append((HOLD_NAME, secret, KEEPER, "EXECUTE", False, KEEPER))
    facts["relations"]["finance_spending_holds"] = ("r", SECRETS[0])
    return facts

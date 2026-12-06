"""Databases migrated with superseded commercial definitions, on real disposable PostgreSQL 16.

0030 and 0032 were redefined under the same revision ids. Each predecessor is rebuilt here from the world's
head: down to 0029, then the definitions exactly as their commits shipped them (0030 at 91fcfcc and 0032 at
eef5026, vendored in fixtures/commercial_predecessors; 0031 never changed), recorded as revision 0032; or
the placeholder revisions alone (dfc28b5). The catalog fingerprint names each exactly; 0033 refuses the
original definitions and leaves the revision; tools/commercial_schema_repair.py brings exactly the reviewed
predecessors to the corrected definitions in one transaction, preserving every row and the audit history,
and refuses anything tampered with untouched; the ordinary upgrade then reaches the head, which the release
preflight accepts. Synthetic data only; no network.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

import kalillac_accounts.v1_schema as v1_schema
from kalillac_db import commercial_catalog as catalog
from kalillac_db.admin_privileges import ADMIN_COLUMN_GRANTS_0034
from kalillac_db.models import Base
from test_billing_closure_postgres import (  # noqa: F401  (world is a fixture)
    BEFORE, HEAD, operate, requested_at, set_billing, signed_in, world,
)
from test_commercial_release_preflight import preflight
from test_v1_issuance_postgres import account
from test_v1_revocation_postgres import admin_sql
from test_v1_schema_postgres import classify, migrate, version

CANDIDATE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "commercial_predecessors"
CLOSURE, FINANCE, SUPPORT = catalog.COMMERCIAL_REVISIONS
CLOSURE_COLUMNS = [name for name, _ in catalog.CLOSURE_COLUMNS]
FENCE_COLUMNS = ["checkout_session_deadline", "checkout_escalation"]

_spec = importlib.util.spec_from_file_location("commercial_schema_repair",
                                               CANDIDATE / "tools" / "commercial_schema_repair.py")
tool = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = tool
_spec.loader.exec_module(tool)


def _fixture(name):
    spec = importlib.util.spec_from_file_location(f"commercial_predecessor_{name}", FIXTURES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_definition(w, module):
    """One migration module's upgrade(), as the owner, under alembic's own operations (the naming convention
    of the real environment included), without touching the recorded revision."""
    with w.migration.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["owner"])
        context = MigrationContext.configure(connection=c, opts={"target_metadata": Base.metadata})
        with Operations.context(context):
            module.upgrade()


def stamp(w, revision):
    admin_sql(w, "UPDATE kalillac.alembic_version SET version_num = :r", r=revision)


def original(w, finance=True, support=True):
    """A database migrated while 0030 (and 0032) were their original definitions, recorded as 0032."""
    migrate(w, BEFORE, down=True)
    run_definition(w, _fixture("original_0030_91fcfcc"))
    if finance:
        run_definition(w, catalog.load_migration(FINANCE))
    if support:
        run_definition(w, _fixture("original_0032_eef5026"))
    stamp(w, SUPPORT)


def fingerprint(w):
    with w.admin_engine.begin() as c:
        return catalog.fingerprint(c, catalog.read_revisions(c), app_role=w.names["app"])


def repair(w, *argv):
    out = io.StringIO()
    code = tool.run(list(argv), factory=sessionmaker(bind=w.migration), out=out)
    return code, out.getvalue()


def rows(w, table, drop=()):
    """A table's rows without the `drop` columns, in an order those columns cannot affect."""
    with w.admin_engine.connect() as c:
        found = c.scalars(text(f"SELECT row_to_json(x)::text FROM kalillac.{table} x")).all()
    kept = [{k: v for k, v in json.loads(row).items() if k not in drop} for row in found]
    return sorted(kept, key=lambda row: json.dumps(row, sort_keys=True))


def history(w):
    """Every kalillac row except the tables the repair (or 0034) may change, which are compared column-wise."""
    with w.admin_engine.connect() as c:
        tables = c.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'kalillac' ORDER BY 1")).all()
    return {table: rows(w, table) for table in tables
            if table not in ("account_billing", "account_entitlements", "alembic_version")}


def seed(w):
    """Synthetic billing, support and audit history; returns (capped user, its period end, closed user)."""
    end = datetime.now(timezone.utc) + timedelta(days=2)
    capped, _ = account(w)
    set_billing(w, capped, stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=True,
                current_period_end=end)
    admin_sql(w, "INSERT INTO kalillac.account_entitlements (user_id, tier, source, expires_at)"
                 " VALUES (:u, 'paid', 'stripe', :e)", u=capped, e=end + timedelta(days=7))
    # Closed under the original guard, which needed no confirmation for an ending subscription.
    closed, _stored, _k = signed_in(w)
    set_billing(w, closed, stripe_subscription_id="sub", subscription_status="active", cancel_at_period_end=True,
                current_period_end=end)
    assert operate(w, uuid.uuid4(), closed)[0] == "requested" and requested_at(w, closed) is not None
    request = uuid.uuid4()
    admin_sql(w, "INSERT INTO kalillac.support_requests (id, signed_in, contact_email, category, subject, body)"
                 " VALUES (:i, false, 'former@example.test', 'billing_after_closure', 'Refund', 'After closure')",
              "INSERT INTO kalillac.support_request_notes (id, request_id, author, note)"
              " VALUES (gen_random_uuid(), :i, 'owner', 'Synthetic note')",
              "INSERT INTO kalillac.admin_audit_events (id, operation_id, attempt, phase, actor, action, target_kind,"
              " target_id) VALUES (gen_random_uuid(), gen_random_uuid(), 1, 'intent', 'owner', 'support_note',"
              " 'support_request', 'x')", i=request)
    return capped, end, closed


@pytest.fixture
def admin_role(world, monkeypatch):
    role = world.names["owner"].replace("_owner_", "_adminrole_")
    admin_sql(world, f"CREATE ROLE {role} NOLOGIN NOINHERIT")
    monkeypatch.setenv("KALILLAC_ADMIN_ROLE", role)
    yield role
    admin_sql(world, f"DROP OWNED BY {role}", f"DROP ROLE {role}")


@pytest.fixture
def version_login(world):
    """The release preflight's separate read-only version login (as test_commercial_recovery_postgres)."""
    reader = "kalillac_commercial_dev_version_" + uuid.uuid4().hex[:12]
    password = uuid.uuid4().hex
    database = world.runtime_engine.url.database
    admin_sql(world, f"CREATE ROLE {reader} LOGIN PASSWORD '{password}'",
              f"GRANT CONNECT ON DATABASE {database} TO {reader}", f"GRANT USAGE ON SCHEMA kalillac TO {reader}",
              f"GRANT SELECT ON kalillac.alembic_version TO {reader}")
    url = make_url(os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"])
    yield {"KALILLAC_DB_PORT": str(url.port), "KALILLAC_DB_NAME": database,
           "KALILLAC_DB_USER": world.runtime_engine.url.username,
           "KALILLAC_COMMERCIAL_DB_VERSION_USER": reader, "KALILLAC_COMMERCIAL_DB_VERSION_PASSWORD": password}
    admin_sql(world, f"DROP OWNED BY {reader}", f"DROP ROLE {reader}")


def provision(w, role, fenced=True):
    """The operator's provisioning of the administration role after the migrations (docs/OWNER_ADMIN_API.md)."""
    statements = list(catalog.migration(SUPPORT).admin_grant_statements(role))
    if fenced:
        statements += [f"GRANT {p} ON TABLE kalillac.{t} TO {role}" for t, p in ADMIN_COLUMN_GRANTS_0034.items()]
    with w.migration.begin() as c:
        c.exec_driver_sql("SET LOCAL ROLE " + w.names["owner"])
        for statement in statements:
            c.exec_driver_sql(statement)


# --- the fingerprint of each reviewed state ------------------------------------------------------------------

def test_the_head_is_fingerprinted_exactly_and_the_preflight_accepts_it(world, version_login):
    w = world
    found = fingerprint(w)
    assert (found.classification, found.revision, found.installed) == (catalog.HEAD, HEAD, HEAD)
    # The head's guard is 0039's body (complete); terminal is 0033's, valid only before GUARD_REVISION.
    assert (found.c0030, found.c0031, found.c0032, found.audit_actions, found.c0034, found.admin_grants) == (
        catalog.COMPLETE, catalog.PRESENT, catalog.CORRECTED, catalog.ACTIONS_0033, catalog.PRESENT, catalog.NONE)
    assert found.runtime_role == w.names["app"] and found.reasons == ()
    assert preflight.check_database_head({**version_login, "KALILLAC_DB_HOST": "127.0.0.1"}) == HEAD
    assert repair(w, "--apply") == (0, (
        f"commercial_schema classification=head revision={HEAD} installed={HEAD}\n"
        "components c0030=complete c0031=present c0032=corrected audit_actions=0033 c0034=present admin_grants=none\n"
        "no_repair_needed head\n"))


def test_the_reviewed_predecessors_need_no_repair(world):
    w = world
    migrate(w, SUPPORT, down=True)
    assert fingerprint(w).classification == catalog.CORRECTED_0032
    code, out = repair(w, "--apply")
    assert code == 0 and "no_repair_needed corrected_0032\nnext alembic upgrade head\n" in out
    migrate(w, FINANCE, down=True)
    assert (fingerprint(w).classification, fingerprint(w).installed) == (catalog.CORRECTED_PARTIAL, FINANCE)
    migrate(w, BEFORE, down=True)
    assert fingerprint(w).classification == catalog.BEFORE_COMMERCIAL
    migrate(w, HEAD)
    assert fingerprint(w).classification == catalog.HEAD


def test_the_original_definitions_are_fingerprinted_and_0033_refuses_them(world, admin_role):
    w = world
    original(w)
    found = fingerprint(w)
    assert (found.classification, found.c0030, found.c0031, found.c0032, found.audit_actions, found.c0034) == (
        catalog.ORIGINAL_0032, catalog.ORIGINAL, catalog.PRESENT, catalog.ORIGINAL, catalog.ACTIONS_0032,
        catalog.ABSENT)
    assert (found.admin_grants, found.admin_role, found.admin_isolated) == (catalog.ORIGINAL, admin_role, True)
    with pytest.raises(DBAPIError, match="COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID"):
        migrate(w, HEAD)
    assert version(w) == SUPPORT and fingerprint(w) == found


# --- repairing the original definitions -----------------------------------------------------------------------

@pytest.mark.parametrize("with_admin", [False, True])
def test_the_repair_preserves_history_and_the_upgrade_then_reaches_the_head(
        world, request, version_login, tmp_path, with_admin):
    w = world
    role = request.getfixturevalue("admin_role") if with_admin else None
    original(w)
    capped, end, closed = seed(w)
    before = fingerprint(w)
    assert before.classification == catalog.ORIGINAL_0032
    kept, billing = history(w), rows(w, "account_billing")
    entitlements = rows(w, "account_entitlements")
    report = tmp_path / "caps.json"

    # Without a place for the cap report nothing is changed.
    assert repair(w, "--apply") == (tool.EXIT_REFUSED, "refused report_required\n")
    assert fingerprint(w) == before and history(w) == kept and rows(w, "account_billing") == billing

    code, out = repair(w, "--apply", "--report", str(report))
    assert code == 0, out
    assert "plan add_closure_columns\nplan cap_scheduled_cancellation_entitlements\nplan replace_closure_guard_body\n" \
           "plan create_spending_hold_function\n" in out
    assert ("plan grant_reviewed_admin_privileges\n" in out) == with_admin
    assert "closed_with_live_subscription 1\nclosed_with_pending_checkout 0\n" in out
    assert f"repaired classification=corrected_0032 revision={SUPPORT}\nentitlements_capped 1\nreport_written\n" \
           "next alembic upgrade head\nnext billing_reconcile_all\n" in out
    assert str(capped) not in out and str(closed) not in out
    caps = json.loads(report.read_text(encoding="utf-8"))["entitlement_caps"]
    assert [(c["user_id"], datetime.fromisoformat(c["previous_expires_at"]),
             datetime.fromisoformat(c["capped_expires_at"])) for c in caps] == [(str(capped), end + timedelta(days=7), end)]

    after = fingerprint(w)
    assert (after.classification, after.revision, after.c0030, after.c0032) == (
        catalog.CORRECTED_0032, SUPPORT, catalog.CORRECTED, catalog.CORRECTED)
    assert after.admin_grants == (catalog.CORRECTED if with_admin else catalog.NONE)
    assert history(w) == kept and rows(w, "account_billing", drop=CLOSURE_COLUMNS) == billing
    assert all(row[name] is None for row in rows(w, "account_billing") for name in CLOSURE_COLUMNS)
    capped_rows = [row for row in rows(w, "account_entitlements") if row["user_id"] == str(capped)]
    assert len(capped_rows) == 1 and datetime.fromisoformat(capped_rows[0]["expires_at"]) == end
    assert [row for row in rows(w, "account_entitlements") if row["user_id"] != str(capped)] == \
        [row for row in entitlements if row["user_id"] != str(capped)]

    # A second run finds nothing to do; the ordinary upgrade continues to the head.
    assert repair(w, "--apply")[1].endswith("no_repair_needed corrected_0032\nnext alembic upgrade head\n")
    migrate(w, HEAD)
    head = fingerprint(w)
    assert (version(w), head.classification) == (HEAD, catalog.HEAD)
    assert head.admin_grants == (catalog.CORRECTED if with_admin else catalog.NONE) and head.admin_role == role
    assert history(w) == kept and rows(w, "account_billing", drop=CLOSURE_COLUMNS + FENCE_COLUMNS) == billing
    assert preflight.check_database_head({**version_login, "KALILLAC_DB_HOST": "127.0.0.1"}) == HEAD
    if not with_admin:
        assert classify(w.owner_factory) == v1_schema.PREPARED
    assert repair(w, "--apply")[1].endswith("no_repair_needed head\n")


def test_the_dry_run_changes_nothing(world, admin_role):
    w = world
    original(w)
    seed(w)
    before, kept, billing = fingerprint(w), history(w), rows(w, "account_billing")
    entitlements = rows(w, "account_entitlements")
    code, out = repair(w)
    assert code == 0 and out.endswith("expected_after corrected_0032\nclosed_with_live_subscription 1\n"
                                      "closed_with_pending_checkout 0\ndry_run nothing_changed\n")
    assert "plan grant_reviewed_admin_privileges\n" in out
    assert (fingerprint(w), history(w), rows(w, "account_billing"), rows(w, "account_entitlements")) == (
        before, kept, billing, entitlements)


@pytest.mark.parametrize("finance, installed", [(False, CLOSURE), (True, FINANCE)])
def test_a_placeholder_era_original_0030_is_repaired_and_restamped(world, tmp_path, finance, installed):
    """91fcfcc (0031 and 0032 placeholders) and d96edf8 (0032 a placeholder), both recorded as 0032."""
    w = world
    original(w, finance=finance, support=False)
    assert fingerprint(w).classification == catalog.ORIGINAL_PARTIAL
    code, out = repair(w, "--apply", "--report", str(tmp_path / "caps.json"))
    assert code == 0 and f"plan restamp_revision {installed}\n" in out, out
    assert (version(w), fingerprint(w).classification) == (installed, catalog.CORRECTED_PARTIAL)
    migrate(w, HEAD)
    assert fingerprint(w).classification == catalog.HEAD


@pytest.mark.parametrize("recorded", catalog.COMMERCIAL_REVISIONS)
def test_placeholder_revisions_are_restamped_and_upgraded(world, recorded):
    """dfc28b5: the revisions were recorded but installed nothing."""
    w = world
    migrate(w, BEFORE, down=True)
    stamp(w, recorded)
    assert fingerprint(w).classification == catalog.STUB_ONLY
    if recorded == SUPPORT:
        with pytest.raises(DBAPIError, match="COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID"):
            migrate(w, HEAD)
    code, out = repair(w)
    assert code == 0 and f"plan restamp_revision {BEFORE}\n" in out and version(w) == recorded
    code, out = repair(w, "--apply")
    assert code == 0 and f"repaired classification=before_commercial revision={BEFORE}\n" in out
    assert version(w) == BEFORE
    migrate(w, HEAD)
    assert fingerprint(w).classification == catalog.HEAD


def test_incomplete_admin_grants_at_the_head_are_completed(world, admin_role, monkeypatch, version_login):
    """A role provisioned after 0034 with 0032's statements alone lacks 0034's column grants."""
    w = world
    provision(w, admin_role, fenced=False)
    found = fingerprint(w)
    assert (found.classification, found.admin_grants) == (catalog.EARLY_ADMIN_GRANTS, catalog.EARLY)
    with pytest.raises(preflight.PreflightError, match="commercial_schema_repair"):
        preflight.check_database_head({**version_login, "KALILLAC_DB_HOST": "127.0.0.1"})
    monkeypatch.setenv("KALILLAC_ADMIN_ROLE", w.names["owner"].replace("_owner_", "_otheradmin_"))
    assert repair(w, "--apply") == (tool.EXIT_REFUSED, "refused admin_role_mismatch\n")
    monkeypatch.setenv("KALILLAC_ADMIN_ROLE", admin_role)
    code, out = repair(w, "--apply")
    assert code == 0 and out.endswith(f"repaired classification=head revision={HEAD}\n"), out
    assert fingerprint(w).admin_grants == catalog.CORRECTED
    assert preflight.check_database_head({**version_login, "KALILLAC_DB_HOST": "127.0.0.1"}) == HEAD


# --- refusals ------------------------------------------------------------------------------------------------------

TAMPERING = {
    "body": "CREATE OR REPLACE FUNCTION kalillac.commercial_billing_closure_guard() RETURNS trigger LANGUAGE plpgsql"
            " SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$BEGIN RETURN NEW; END$$",
    "public_execute": "GRANT EXECUTE ON FUNCTION kalillac.commercial_billing_closure_guard() TO PUBLIC",
    "disabled_trigger": ("ALTER TABLE kalillac.account_security_events"
                         " DISABLE TRIGGER trg_account_closure_billing_guard"),
    "extra_admin_grant": "GRANT SELECT ON kalillac.users TO {role}",
    "public_notes": "GRANT SELECT ON kalillac.support_request_notes TO PUBLIC",
    "closure_column": "ALTER TABLE kalillac.account_billing ADD COLUMN closure_proof_id uuid",
}


@pytest.mark.parametrize("tamper", sorted(TAMPERING))
def test_a_tampered_predecessor_is_refused_untouched(world, admin_role, tmp_path, tamper):
    w = world
    original(w)
    seed(w)
    admin_sql(w, TAMPERING[tamper].format(role=admin_role))
    before, kept, billing = fingerprint(w), history(w), rows(w, "account_billing")
    assert before.classification == catalog.UNKNOWN_STATE and before.reasons
    report = tmp_path / "caps.json"
    code, out = repair(w, "--apply", "--report", str(report))
    assert code == tool.EXIT_UNSUPPORTED and out.endswith(
        "refused unsupported_state nothing_changed\nrecovery docs/COMMERCIAL_MIGRATION_RECOVERY.md\n")
    assert not report.exists()
    assert (fingerprint(w), history(w), rows(w, "account_billing"), version(w)) == (before, kept, billing, SUPPORT)


def test_a_non_isolated_admin_role_is_refused_untouched(world, admin_role, tmp_path):
    w = world
    original(w)
    admin_sql(w, f"GRANT {w.names['app']} TO {admin_role}")
    before = fingerprint(w)
    assert (before.classification, before.admin_isolated) == (catalog.ORIGINAL_0032, False)
    assert repair(w, "--apply", "--report", str(tmp_path / "caps.json")) == (
        tool.EXIT_REFUSED, "refused admin_role_not_isolated\n")
    assert fingerprint(w) == before and not (tmp_path / "caps.json").exists()

"""Suite catalogue for commercial-backend-verification (stdlib only): every pytest selection and tool check the
workflow runs, the job each belongs to, the environment each requires, and the PostgreSQL sharding.

Paths are relative to the pytest rootdir `candidate/`. Selections are explicit file lists (no keyword filter);
manifest.py turns each suite's files into the committed mandatory-test manifest ci/commercial/manifests/<suite>.txt.

Requirements and where they are verified:
  commercial unit (billing, finance, provider controls, deletion, owner admin/report, support, closure,
    entitlement, paid access, usage, quota, allowance, request budget, unsafe-request guard)   commercial-unit
  closure and billing wiring                                                                   closure-wiring
  owner admin and its database privileges                                                      admin-privileges
  migration and recovery                                                                       migration-recovery
  PostgreSQL security and lifecycle: every tests/test_*_postgres.py, exactly once (PARTITION)  postgres-shard-1..4
                                                                                               (+ the fixed jobs)
  provider ceilings on PostgreSQL (+ billing/provider concurrency in commercial-unit)          provider-ceilings
  governed verification, as encryption-s2-governed-verification configures it                  governed-*, spaces-*
  source trust (Node 22, browser)                                                              source-trust
  subscription foundation, as subscription-foundation-verification configures it               sf-* suites and tools

Usage:
  python ci/commercial/catalogue.py list SUITE [--root candidate]   # selection args, one per line; exit 3 if missing
  python ci/commercial/catalogue.py verify [--root candidate]       # partition + placement checks; exit 1 on any
  python ci/commercial/catalogue.py plan [--root candidate]         # human-readable plan
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

SHARDS = 4
PROVIDER_FILE = "tests/test_provider_controls_postgres.py"

V1_ROLES_COMMERCIAL = {"KALILLAC_V1_SECURITY_SERVICE_ROLE": "kalillac_v1_service",
                       "KALILLAC_V1_SECURITY_EXECUTOR_ROLE": "kalillac_v1_executor",
                       "KALILLAC_V1_SECURITY_OPERATOR_ROLE": "kalillac_v1_operator"}
PG_REQUIRED = {"KALILLAC_REGISTRATION_REQUIRE_POSTGRES": "true"}
GOVERNED_ON = {"KALILLAC_GOVERNED_TEST_CONTROLS": "1", "KALILLAC_GOVERNED_TRACE": "1"}
# subscription-foundation-verification.yml, job billing-postgres (job-level env), with per-run passwords.
SF_POSTGRES_ENV = {"KALILLAC_MIGRATION_REGISTRATION_ROLE": "kalillac_staging_registration",
                   "KALILLAC_V1_SECURITY_SERVICE_ROLE": "kalillac_v1_security_service",
                   "KALILLAC_V1_SECURITY_EXECUTOR_ROLE": "kalillac_v1_security_executor",
                   "KALILLAC_V1_SECURITY_OPERATOR_ROLE": "kalillac_v1_security_operator",
                   "KALILLAC_REGISTRATION_REQUIRE_POSTGRES": "true",
                   "KALILLAC_DB_HOST": "127.0.0.1", "KALILLAC_DB_PORT": "5432", "KALILLAC_DB_NAME": "kalillac_staging"}

# The old keyword filter's terms. Every tests/test_*.py whose module name contains one (other than *_postgres.py and
# the governed files, which the partition places) must be placed in a suite or excluded below with a reason, so a new
# commercial test file cannot be silently left out.
COMMERCIAL_KEYWORDS = ("billing", "finance", "financial", "provider_controls", "deletion", "v1_schema",
                       "owner_report", "account_support", "entitle", "paid", "usage", "quota", "allowance",
                       "request_budget", "owner_admin", "support", "unsafe_request_guard", "closure",
                       "account_migration", "commercial")
KEYWORD_EXCLUSIONS: dict[str, str] = {}

# The program's new acceptance tests: each must exist and be placed; none of their cases may ever be skipped.
REQUIRED_FILES = ("tests/test_billing_checkout_resolution.py", "tests/test_billing_deadlines.py",
                  "tests/test_billing_closure_terminal_postgres.py", "tests/test_owner_admin_privileges_postgres.py",
                  "tests/test_billing_operation_binding.py", "tests/test_billing_elapsed_bounds.py",
                  "tests/test_billing_isolation_postgres.py", "tests/test_commercial_catalog_unit.py",
                  "tests/test_commercial_migration_repair_postgres.py", "tests/test_billing_closure_account_wide.py",
                  "tests/test_billing_admission.py", "tests/test_billing_signin_contention_postgres.py",
                  "tests/test_billing_closure_guard_postgres.py", "tests/test_billing_dispatch_authority.py",
                  "tests/test_billing_dispatch_authority_postgres.py")
# Acceptance requirements whose cases may never be skipped, whatever skip-allowlist.txt says.
NO_SKIP_FILES = frozenset(REQUIRED_FILES + (
    "tests/test_billing.py", "tests/test_billing_closure.py", "tests/test_billing_concurrency.py",
    "tests/test_billing_reconciliation.py", "tests/test_provider_controls.py", PROVIDER_FILE,
    "tests/test_owner_admin.py", "tests/test_owner_admin_postgres.py", "tests/test_billing_closure_postgres.py",
    "tests/test_finance_spending_controls.py", "tests/test_finance_ledger.py", "tests/test_usage_enforcement.py",
    "tests/test_source_trust_behavior.py"))


@dataclass(frozen=True)
class Suite:
    name: str
    job: str
    files: tuple[str, ...] = ()          # explicit; empty for computed suites (shards)
    pg: str = "none"                     # none | disposable | external (a cluster the job started on 5432)
    env: dict = field(default_factory=dict)   # exact values the suite requires (recorded and checked)
    secret_env: tuple[str, ...] = ()     # names whose presence (never value) is required and recorded
    deselect: tuple[str, ...] = ()
    no_skip: bool = True                 # skips fail even when allowlisted
    isolated: bool = False               # python -I (as encryption-s2-governed-verification runs pytest)
    sudo: bool = False                   # pytest as root (subscription-foundation's local reset step)
    partition: bool = False              # counts in the PostgreSQL partition


COMMERCIAL_UNIT_FILES = (
    "tests/test_account_allowance.py", "tests/test_anonymous_quota.py", "tests/test_billing.py",
    "tests/test_billing_admission.py", "tests/test_billing_cases.py", "tests/test_billing_checkout_resolution.py", "tests/test_billing_closure_account_wide.py",
    "tests/test_billing_concurrency.py", "tests/test_billing_dispatch_authority.py",
    "tests/test_billing_deadlines.py", "tests/test_billing_elapsed_bounds.py", "tests/test_billing_operation_binding.py",
    "tests/test_billing_reconcile_tool.py", "tests/test_commercial_catalog_unit.py",
    "tests/test_billing_reconciliation.py", "tests/test_entitlements.py", "tests/test_file_allowance.py", "tests/test_files_physical_quota.py",
    "tests/test_finance_allowance.py", "tests/test_finance_budgets.py", "tests/test_finance_ledger.py",
    "tests/test_finance_spending_controls.py", "tests/test_financial_pricing.py", "tests/test_owner_admin.py",
    "tests/test_owner_business.py", "tests/test_owner_report.py", "tests/test_paid_access.py", "tests/test_paid_scope_integration.py",
    "tests/test_provider_controls.py", "tests/test_provider_usage_observation.py", "tests/test_reasoning_modes.py",
    "tests/test_request_budget.py", "tests/test_request_budget_integration.py", "tests/test_spaces_quota.py",
    "tests/test_support_requests.py", "tests/test_unsafe_request_guard.py", "tests/test_usage_enforcement.py",
    "tests/test_usage_limits.py", "tests/test_usage_metering.py", "tests/test_v1_account_support.py",
    "tests/test_v1_deletion_request.py", "tests/test_v1_schema.py",
    "tests/test_v1_schema_diagnostics.py",
)

FIXED_PG = {
    "closure-wiring": (
        "tests/test_billing_closure.py", "tests/test_billing_closure_postgres.py",
        "tests/test_billing_closure_terminal_postgres.py", "tests/test_billing_isolation_postgres.py",
        "tests/test_billing_signin_contention_postgres.py", "tests/test_billing_closure_guard_postgres.py",
        "tests/test_billing_dispatch_authority_postgres.py", "tests/test_v1_account_routes.py",
        "tests/test_expected_account_postgres.py", "tests/test_v1_account_routes_postgres.py",
        "tests/test_v1_premium_journey_postgres.py", "tests/test_v1_lifecycle_postgres.py",
        "tests/test_v1_recovery_credential_postgres.py", "tests/test_v1_issuance_postgres.py"),
    "admin-privileges": ("tests/test_owner_admin_postgres.py", "tests/test_owner_admin_privileges_postgres.py"),
    "migration-recovery": ("tests/test_commercial_recovery_postgres.py", "tests/test_commercial_release_preflight.py",
                           "tests/test_commercial_migration_repair_postgres.py",
                           "tests/test_account_migration.py", "tests/test_v1_transition_postgres.py"),
}

GOVERNED_STATIC = ("tests/test_governed_default_off.py", "tests/test_governed_static_boundary.py",
                   "tests/test_governed_ci_checks.py")
GOVERNED_PG = (
    "tests/test_governed_e1_approval.py", "tests/test_governed_e2_protocol.py", "tests/test_governed_e3_endpoint.py",
    "tests/test_governed_e4_commit.py", "tests/test_governed_e5_ownership.py", "tests/test_governed_e6_deadline.py",
    "tests/test_governed_e7_outcomes.py", "tests/test_governed_compat.py", "tests/test_governed_r_correction.py",
    "tests/test_governed_batch_atomicity.py", "tests/test_governed_batch_s2.py",
    "tests/test_governed_spaces_postgres.py", "tests/test_governed_cold_start.py",
    "tests/test_governed_shutdown.py", "tests/test_governed_shutdown_sync.py",
    "tests/test_governed_admission_decision.py", "tests/test_governed_trace_privacy.py")
SPACES_PG = ("tests/test_spaces_v1_postgres.py", "tests/test_v1_premium_spaces_postgres.py",
             "tests/test_space_file_operation_lock.py")

# subscription-foundation-verification.yml, verbatim file lists.
SF_SUITES = (
    "tests/test_billing.py", "tests/test_billing_cases.py", "tests/test_billing_concurrency.py",
    "tests/test_billing_reconciliation.py", "tests/test_billing_reconcile_tool.py", "tests/test_stripe_gateway.py",
    "tests/test_accounts.py", "tests/test_account_profiles.py", "tests/test_login_rate_limit.py",
    "tests/test_account_recovery.py", "tests/test_recovery_rate_limit.py",
    "tests/test_account_recovery_concurrency.py", "tests/test_account_recovery_migration.py",
    "tests/test_recovery_postgres_verifier.py", "tests/test_email_verification.py",
    "tests/test_email_verification_rate_limit.py", "tests/test_email_verification_concurrency.py",
    "tests/test_email_verification_migration.py", "tests/test_email_verification_postgres_verifier.py",
    "tests/test_resend_gateway.py", "tests/test_email_provider.py", "tests/test_session_end.py",
    "tests/test_chat_error_integrity.py", "tests/test_entitlements.py", "tests/test_expected_account.py",
    "tests/test_chat_expected_account.py", "tests/test_usage_limits.py", "tests/test_usage_metering.py",
    "tests/test_usage_enforcement.py", "tests/test_anonymous_quota.py", "tests/test_anonymous_chat.py",
    "tests/test_account_migration.py", "tests/test_db_foundation.py", "tests/test_db_engine_concurrency.py",
    "tests/test_owner_report.py", "tests/test_account_attempts.py", "tests/test_account_allowance.py",
    "tests/test_account_storage.py", "tests/test_account_preferences.py", "tests/test_response_length.py")
SF_SLICE2 = ("tests/test_password_work.py", "tests/test_password_work_routes.py",
             "tests/test_registration_rate_limit.py", "tests/test_kalillac_server.py")
SF_SLICE3 = ("tests/test_registration_v2.py", "tests/test_registration_security.py", "tests/test_registration_rebind.py",
             "tests/test_unsafe_request_guard.py")
SF_V1_02D = (
    "tests/test_v1_authority.py", "tests/test_v1_authority_postgres.py", "tests/test_v1_session_end.py",
    "tests/test_v1_session_end_postgres.py", "tests/test_v1_password_reset.py",
    "tests/test_v1_password_reset_postgres.py", "tests/test_v1_password_change.py",
    "tests/test_v1_password_change_postgres.py", "tests/test_registration_activation_guard.py",
    "tests/test_registration_email_guarantees_postgres.py", "tests/test_v1_quarantine.py",
    "tests/test_v1_quarantine_postgres.py", "tests/test_v1_deletion_request.py",
    "tests/test_v1_deletion_request_postgres.py", "tests/test_v1_login.py", "tests/test_v1_login_postgres.py",
    "tests/test_v1_account_routes.py", "tests/test_v1_account_routes_postgres.py",
    "tests/test_v1_recovery_credential.py", "tests/test_v1_recovery_credential_postgres.py",
    "tests/test_v1_account_support.py", "tests/test_v1_account_support_postgres.py", "tests/test_v1_transition.py",
    "tests/test_v1_transition_postgres.py", "tests/test_v1_lifecycle_postgres.py",
    "tests/test_v1_premium_journey_postgres.py", "tests/test_provision_deployment_postgres.py",
    "tests/test_staging_files.py", "tests/test_staging_preflight.py", "tests/test_data_lifecycle_postgres.py",
    "tests/test_account_attempts_postgres.py", "tests/test_local_staging.py", "tests/test_dev_preview_isolation.py",
    "tests/test_dev_preview_process_isolation.py", "tests/test_preview_supervisor.py", "tests/test_local_reset.py",
    "tests/test_independent_final_f1.py", "tests/test_spaces_v1_postgres.py",
    "tests/test_v1_billing_usage_quota_postgres.py", "tests/test_owner_report_postgres.py",
    "tests/test_v1_premium_spaces_postgres.py", "tests/test_v1_premium_files_postgres.py",
    "tests/test_v1_file_allowance_postgres.py", "tests/test_account_profiles_postgres.py",
    "tests/test_expected_account_postgres.py", "tests/test_chat_expected_account_postgres.py",
    "tests/test_chat_upload_expected_account_postgres.py", "tests/test_account_accounting_postgres.py",
    "tests/test_account_preferences_postgres.py")

_SFPG = dict(job="subscription-postgres", pg="external", env=SF_POSTGRES_ENV,
             secret_env=("KALILLAC_REGISTRATION_TEST_POSTGRES_URL",))

_EXPLICIT = [
    Suite("commercial-unit", "commercial-unit", COMMERCIAL_UNIT_FILES, pg="disposable",
          env={**PG_REQUIRED, **V1_ROLES_COMMERCIAL}, no_skip=False),
    *(Suite(name, name, files, pg="disposable", env={**PG_REQUIRED, **V1_ROLES_COMMERCIAL}, partition=True,
            no_skip=name != "migration-recovery") for name, files in FIXED_PG.items()),
    Suite("provider-ceilings", "provider-ceilings", (PROVIDER_FILE,), pg="external",
          env={"CEILING_PG_DISPOSABLE": "github-actions-service-container", "CEILING_PG_HOST": "127.0.0.1",
               "CEILING_PG_PORT": "5432", "CEILING_PG_ADMIN_USER": "postgres"},
          secret_env=("CEILING_PG_ADMIN_PASSWORD", "CEILING_PG_MIGRATE_PASSWORD", "CEILING_PG_APP_PASSWORD"),
          partition=True),
    Suite("governed-static", "governed", GOVERNED_STATIC, isolated=True),
    Suite("governed", "governed", GOVERNED_PG, env=GOVERNED_ON, isolated=True, partition=True),
    Suite("spaces-ungoverned", "governed", SPACES_PG, pg="disposable", env=PG_REQUIRED, isolated=True),
    Suite("spaces-governed", "governed", SPACES_PG, pg="disposable",
          env={**PG_REQUIRED, "KALILLAC_TEST_GOVERNED_SPACES": "1"}, isolated=True),
    Suite("source-trust", "source-trust", ("tests/test_source_trust_behavior.py",)),
    Suite("sf-suites", "subscription-suites", SF_SUITES),
    Suite("sf-slice2", "subscription-suites", SF_SLICE2),
    Suite("sf-slice3", "subscription-suites", SF_SLICE3),
    Suite("sf-registration-postgres", files=("tests/test_registration_postgres.py",
                                             "tests/test_registration_postgres_boundaries.py"), **_SFPG),
    Suite("sf-v1-01", files=("tests/test_account_session_security.py",
                             "tests/test_account_session_security_postgres.py"), **_SFPG),
    Suite("sf-v1-02a", files=("tests/test_v1_schema.py", "tests/test_v1_schema_postgres.py"), **_SFPG),
    Suite("sf-v1-02b", files=("tests/test_v1_revocation.py", "tests/test_v1_revocation_postgres.py"), **_SFPG),
    Suite("sf-v1-02c", files=("tests/test_v1_issuance.py", "tests/test_v1_issuance_postgres.py"), **_SFPG),
    Suite("sf-v1-02d", files=SF_V1_02D, deselect=(
        "tests/test_local_reset.py::test_as_root_an_ancestor_another_user_owns_is_refused_and_its_exchange_deletes_nothing",),
        **_SFPG),
    # As root, without the job environment (sudo resets it), exactly as subscription-foundation runs it.
    Suite("sf-local-reset-root", "subscription-postgres", ("tests/test_local_reset.py",
                                                           "tests/test_independent_final_f1.py"),
          deselect=("tests/test_local_reset.py::test_pg_running_reads_a_real_pg_ctl_status",), sudo=True),
]
_SHARD_SUITES = [Suite(f"postgres-shard-{k}", f"postgres-shard-{k}", pg="disposable",
                       env={**PG_REQUIRED, **V1_ROLES_COMMERCIAL}, no_skip=False, partition=True)
                 for k in range(1, SHARDS + 1)]
SUITES: dict[str, Suite] = {s.name: s for s in _EXPLICIT + _SHARD_SUITES}

# Optional exact totals (cases collected) per suite, pinned by hand after a hosted run has shown them; the manifest's
# per-test minimums apply in any case. Empty until then: the minimums below a non-literal parametrization are only
# lower bounds (see manifest.py).
EXPECTED_TOTALS: dict[str, int] = {}

# Tool checks (subscription-foundation's non-pytest verifications). The expectation lives here, not in the YAML.
#   exit0                     the command exits 0
#   line  (where any|last)    exit 0 and the given exact line appears (anywhere | as the last non-empty line)
#   json-last-line            exit 0 and the last line is JSON with the given values and truthy keys
TOOLS: dict[str, dict] = {
    "sf-protected-files": {"job": "subscription-suites", "kind": "line", "where": "any",
                           "line": "RESULT: 26/26 protected-file checks passed"},
    "sf-provision": {"job": "subscription-postgres", "kind": "exit0"},
    "sf-migrate-head": {"job": "subscription-postgres", "kind": "exit0"},
    "sf-roundtrip-recovery": {"job": "subscription-postgres", "kind": "exit0"},
    "sf-roundtrip-email": {"job": "subscription-postgres", "kind": "exit0"},
    "sf-billing-postgres": {"job": "subscription-postgres", "kind": "line", "where": "any",
                            "line": "RESULT: 17/17 checks passed"},
    "sf-recovery-postgres": {"job": "subscription-postgres", "kind": "line", "where": "last",
                             "line": "RESULT: 14/14 checks passed"},
    "sf-email-postgres": {"job": "subscription-postgres", "kind": "line", "where": "last",
                          "line": "RESULT: 15/15 checks passed"},
    "sf-registration-bootstrap": {"job": "subscription-postgres", "kind": "json-last-line",
                                  "equals": {"tests": 27, "failures": 0}, "truthy": ["synthetic_only"]},
    "sf-provisioned-boot": {"job": "subscription-postgres", "kind": "json-last-line",
                            "equals": {"tests": 16, "failures": 0}, "truthy": ["synthetic_only"]},
}

JOBS: tuple[str, ...] = tuple(dict.fromkeys([s.job for s in SUITES.values()] + [t["job"] for t in TOOLS.values()]))


def job_suites(job: str) -> list[Suite]:
    return [s for s in SUITES.values() if s.job == job]


def job_tools(job: str) -> list[str]:
    return [name for name, t in TOOLS.items() if t["job"] == job]


def all_postgres(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").glob("test_*_postgres.py"))


def _fixed_partition_files() -> set[str]:
    return {p for s in SUITES.values() if s.partition and s.files for p in s.files if p.endswith("_postgres.py")}


def shard_pool(root: Path) -> list[str]:
    return [p for p in all_postgres(root) if p not in _fixed_partition_files()]


def shard_files(root: Path, k: int) -> list[str]:
    if not 1 <= k <= SHARDS:
        raise ValueError(f"shard {k} is not one of 1..{SHARDS}")
    return [p for i, p in enumerate(shard_pool(root)) if i % SHARDS == k - 1]


def suite_files(name: str, root: Path) -> list[str]:
    suite = SUITES[name]
    if name.startswith("postgres-shard-"):
        return shard_files(root, int(name.rsplit("-", 1)[1]))
    return list(suite.files)


def suite_args(name: str, root: Path) -> tuple[list[str], list[str]]:
    """(pytest selection args, missing listed paths) for a suite."""
    files = suite_files(name, root)
    missing = [p for p in files if not (root / p).is_file()]
    args = [p for p in files if p not in missing]
    for nid in SUITES[name].deselect:
        args += ["--deselect", nid]
    return args, missing


def verify(root: Path) -> list[str]:
    """Placement violations: the PostgreSQL partition, required files, governed files, the commercial keyword guard,
    duplicates inside a suite. Empty when everything is placed."""
    problems = []
    full = set(all_postgres(root))
    if not full:
        problems.append("no tests/test_*_postgres.py found (wrong --root?)")
    placed: dict[str, list[str]] = {}
    for s in SUITES.values():
        if s.partition:
            for p in suite_files(s.name, root):
                if p.endswith("_postgres.py"):
                    placed.setdefault(p, []).append(s.name)
    for p in sorted(full):
        where = placed.get(p, [])
        if len(where) != 1:
            problems.append(f"{p}: placed in {where or 'no partition suite'} (must be exactly one)")
    for p in sorted(set(placed) - full):
        problems.append(f"{p}: placed in the partition but not a PostgreSQL test file at this commit")
    every = {p for s in SUITES.values() for p in suite_files(s.name, root)}
    for s in SUITES.values():
        files = suite_files(s.name, root)
        if len(files) != len(set(files)):
            problems.append(f"{s.name}: lists a file twice")
        if not files:
            problems.append(f"{s.name}: empty selection")
        for p in files:
            if not (root / p).is_file():
                problems.append(f"{s.name}: listed test file is missing: {p}")
    for p in REQUIRED_FILES:
        if not (root / p).is_file():
            problems.append(f"required acceptance test file is missing: {p}")
        elif p not in every:
            problems.append(f"required acceptance test file is in no suite: {p}")
    governed = sorted(p.relative_to(root).as_posix() for p in (root / "tests").glob("test_governed_*.py"))
    for p in governed:
        if p not in GOVERNED_STATIC + GOVERNED_PG:
            problems.append(f"{p}: governed test file in neither governed-static nor governed")
    for path in sorted((root / "tests").glob("test_*.py")):
        rel = path.relative_to(root).as_posix()
        stem = path.stem.lower()
        if rel.endswith("_postgres.py") or path.name.startswith("test_governed_"):
            continue
        if any(k in stem for k in COMMERCIAL_KEYWORDS) and rel not in every and rel not in KEYWORD_EXCLUSIONS:
            problems.append(f"{rel}: commercial test file (module name matches the commercial keywords) is in no "
                            "suite and not in KEYWORD_EXCLUSIONS")
    for rel, reason in KEYWORD_EXCLUSIONS.items():
        if len(reason) < 20:
            problems.append(f"{rel}: exclusion reason too short")
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("list", "verify", "plan"))
    parser.add_argument("suite", nargs="?")
    parser.add_argument("--root", default="candidate", type=Path)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "list":
        if args.suite not in SUITES:
            parser.error(f"unknown suite {args.suite!r}")
        selection, missing = suite_args(args.suite, root)
        print("\n".join(selection))
        for p in missing:
            print(f"::error::listed test path is missing at this commit: {p}", file=sys.stderr)
        return 3 if missing else 0
    problems = verify(root)
    if args.command == "plan":
        for job in JOBS:
            print(f"job {job}:")
            for s in job_suites(job):
                print(f"  suite {s.name} ({len(suite_files(s.name, root))} files, pg={s.pg}, "
                      f"no_skip={s.no_skip}): " + " ".join(suite_files(s.name, root)))
            for t in job_tools(job):
                print(f"  tool {t}")
    for line in problems:
        print(f"::error::catalogue: {line}")
    print(f"postgres files: {len(all_postgres(root))}; shard pool: {len(shard_pool(root))}; "
          f"violations: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

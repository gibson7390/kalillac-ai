# Commercial migration recovery (A7)

During development, migrations `0030_commercial_billing_closure` and `0032_commercial_support_admin`
were redefined under the same revision ids, and `0031_finance_spending_controls` started as an empty
placeholder. A database records only the revision id, so the same id can stand for different objects.
`0033_commercial_closure_terminal` first runs the corrected 0030 postcondition. On a database built with
the original 0030, the whole `alembic upgrade head` transaction fails closed with
`COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID`, and the database keeps revision 0032.

This document lists every predecessor, which ones have a supported forward path, how that path works,
and how to recover the others. The migration files are not edited again; the history stays as it is.

## Predecessors

| Built at | 0030 | 0031 | 0032 | Recorded after `upgrade head` | Classification | Path |
| --- | --- | --- | --- | --- | --- | --- |
| `dfc28b5` | placeholder | placeholder | placeholder | 0032 (or 0030/0031 if stopped early) | `stub_only` | Repair: record 0029, then upgrade |
| `91fcfcc` | original | placeholder | placeholder | 0032 | `original_partial` | Repair: correct 0030 in place, record 0030, then upgrade |
| `d96edf8` | original | real | placeholder | 0032 | `original_partial` | Repair: correct 0030 in place, record 0031, then upgrade |
| `eef5026` | original | real | original | 0032 | `original_0032` | Repair: correct 0030 and 0032 in place, keep 0032, then upgrade |
| `d96edf8`/`eef5026` at 0031, then upgraded at `1d0e118` with no admin role | original | real | corrected | 0032 | `original_0032` | Repair: correct 0030 in place, then upgrade |
| `1d0e118` with an admin role | corrected | real | corrected; admin grants without `account_usage_daily` and `anonymous_usage_days` | 0032 | `early_admin_grants` | Repair: complete the grants, then upgrade |
| `fb18c32`, `0f07cb6` | corrected | real | corrected | 0032 | `corrected_0032` | Upgrade only |
| Any corrected build stopped at 0030 or 0031 | corrected | real or absent | absent | 0030/0031 | `corrected_partial` | Upgrade only |
| Original 0030 stopped at 0030 or 0031 | original | real or absent | absent | 0030/0031 | `original_partial` | Repair: correct 0030 in place, then upgrade |
| `28d31f2` | as head | as head | as head | 0033 | `terminal_predecessor` | Upgrade only |
| `a3cd3bb` (this head) | 0033's body | real | corrected | 0034 | `head` | Nothing to do |
| Head, admin role later provisioned with 0032's statements only | as head | as head | as head | 0034 | `early_admin_grants` | Repair: add 0034's column grants |
| No commercial object; this release's revision up to 0029 | — | — | — | 0029 or earlier | `before_commercial` | Upgrade only |

The original definitions differ from the corrected ones as follows. Check these with
`git diff 91fcfcc 1d0e118 -- …0030…` and `git diff eef5026 0f07cb6 -- …0032…`.

* **0030.** The original version has a different guard body. It needs no operation-bound Stripe
  confirmation (KLB02), and it allows closure once a Checkout attempt is more than 48 hours old. The
  function has the same shape: owner, SECURITY DEFINER, configuration, ACL and the one trigger. The
  original also lacks the `account_billing` columns `checkout_reference`, `closure_operation_id`,
  `closure_backend_pid` and `closure_proof_id`, and it never ran the entitlement cap. The two versions
  share the same `closed_account` case kind.
* **0032.** The original version has no `kalillac.commercial_change_spending_hold(boolean,bigint,timestamptz)`.
  It grants the admin role only SELECT and UPDATE(status, updated_at) on `support_requests`, and
  SELECT and INSERT on `support_request_notes` and `admin_audit_events`. It grants no schema USAGE and
  requires only NOLOGIN, not full isolation. The tables, columns, constraints and indexes are the same.

Both original files are kept verbatim as test fixtures. See
`candidate/tests/fixtures/commercial_predecessors/README.md`.

### Unsupported states

These states are refused, and nothing is changed:

* `unsupported_mixed`: every object matches a reviewed definition, but the combination matches no history
  a build could produce. Examples:
  * the 0031 objects without 0030's, or 0032's without 0031's (a placeholder revision recorded and a
    later build upgraded from there);
  * a corrected 0030 beside an original 0032;
  * corrected objects under a higher recorded revision;
  * objects ahead of the recorded revision;
  * 0033's or 0034's objects at any other revision.
* `unknown`: an object matches no reviewed definition (a changed body, an extra or missing grant, PUBLIC
  access, a disabled trigger, an unexpected column), or the revision cannot be read.
* `revision_unrecognized`: the recorded revision is not in this release's graph, for example the S4
  branch's revision (see below).
* A non-isolated admin role on an otherwise repairable database is refused with
  `admin_role_not_isolated` until the operator isolates it. That means no LOGIN, SUPERUSER, CREATEDB,
  CREATEROLE, REPLICATION or BYPASSRLS, and no membership in any role. Then run the tool again.

## Invariants

* **No history rewrite.** The files for 0030 to 0034 are unchanged. Each revision id keeps the meaning of
  its corrected definition, and every corrected database upgrades exactly as before.
* **Repaired means identical to a fresh migration.** A repaired database ends in the state that the
  corrected chain itself produces for its revision. Three checks prove this: the migrations' own
  postconditions (0030's, or 0033's at the head), `admin_privileges.hold_function_verified`, and a final
  catalog fingerprint that must equal the expected classification.
* **Single source of truth.** The repair takes every definition from the migration files: the guard
  function and postcondition, the hold routine, the admin grant statements and the closure column
  types. It also records the entitlement cap from a fresh copy of the corrected 0030 `upgrade()`.
  Nothing is copied.
* **One transaction.** The repair runs in a single transaction as the owner role
  (`SET LOCAL ROLE KALILLAC_MIGRATION_OWNER_ROLE`, as migrations do), with `lock_timeout` 5 s and
  `statement_timeout` 120 s. Before anything else it locks `kalillac.alembic_version` in ACCESS EXCLUSIVE
  mode, which serializes it with alembic, and then fingerprints the database again inside the
  transaction. Any failure rolls back everything.
* **Data and audit history are preserved.** No row is deleted. Support requests, notes, admin audit
  events and billing cases are untouched. Two changes remain: four nullable columns are added, and
  scheduled-cancellation entitlements are capped exactly as the corrected 0030 does it.
* **No secrets or customer identifiers in output.** Standard output holds fixed codes, revisions and
  counts only. Account ids appear only in the report file the operator names. The tool never prints
  connection details or exception text.
* **Fail closed.** Anything not exactly recognized is refused untouched.

## What the fingerprint checks

`candidate/kalillac_db/commercial_catalog.py` reads `pg_catalog` only, plus the recorded revision that its
caller reads. A read-only login therefore needs no extra grant.

* **0030 component.** One guard function with:
  * no arguments, returning trigger, plpgsql, VOLATILE, not STRICT or LEAKPROOF, PARALLEL UNSAFE;
  * SECURITY DEFINER, with exactly `search_path=pg_catalog, pg_temp`;
  * the same owner as `users`, `account_billing` and `account_security_events`;
  * an ACL that names only that owner and is not NULL;
  * a body digest that is the original (91fcfcc), the corrected (0030) or the terminal (0033) one.

  It also requires exactly one non-internal trigger, enabled `O`, with the reviewed rendering. The four
  closure columns must be absent for the original and present for the corrected and terminal bodies,
  as nullable, with no default, identity or generation, and with the exact types; other columns are
  ignored. The `billing_cases` kind check must have its exact rendering.
* **0031 component.** Both tables must have their exact columns, constraint names and indexes, with the
  owner. `finance_reservations.account_id` must exist with its foreign key and index. The runtime role
  must hold exactly 0031's grants. No PUBLIC grant, column grant, grant option or foreign grantor is
  allowed.
* **0032 component.** The three tables must be exact, as for 0031, and the runtime role must hold only
  SELECT and INSERT on `support_requests`. The notes and audit tables must have no grantee but the owner
  and the admin role. The hold routine must be either absent (original) or have:
  * the digest `HOLD_SOURCE_SHA256`;
  * the same function shape;
  * an ACL of the owner plus, at most, the admin role's EXECUTE (corrected).
* **Audit action check.** The check must match 0032's list or 0033's list.
* **0034 component.** The two Checkout fence columns and the escalation check must be present or absent
  together.
* **Admin grants.** The admin role is the single non-owner grantee of `admin_audit_events` or of the hold
  routine. Every privilege it holds in schema `kalillac` (tables, columns, routines and the schema
  itself) must equal one of these sets exactly:
  * the original set;
  * the corrected set (`ADMIN_TABLE_GRANTS`, USAGE, EXECUTE, plus `ADMIN_COLUMN_GRANTS_0034` beside
    0034);
  * a recognized incomplete subset (1d0e118's, or 0032's alone beside 0034).

  The role must be isolated for the corrected and incomplete sets. The runtime grantee must be the same
  role in 0031 and 0032, and it must be `KALILLAC_MIGRATION_APP_ROLE` when the repair runs.

The release preflight (`deploy/commercial/preflight.py`) runs this fingerprint in its existing read-only
REPEATABLE READ snapshot and accepts only `head`. Its message points to the repair tool.

## Alternatives considered

1. **Edit 0033 so it accepts or repairs the original 0030.** This changes a released migration's
   meaning under its id again, and it does not cover the 0032 differences. Rejected: no further history
   rewriting.
2. **A new repair revision placed after the head (0035).** It can never run on an affected database.
   Alembic runs 0033 first in the same transaction, and 0033 fails closed before 0035 is reached.
3. **An in-chain repair revision between 0032 and 0033.** This needs 0033's `down_revision` changed, which
   rewrites history for every database already at 0033 or 0034. Alembic also cannot route databases by
   catalog contents, because original and corrected databases share revision id 0032. A branch-and-merge
   layout fails for the same reason.
4. **Treat affected databases as disposable.** Excluded by the requirement. They may hold customer,
   billing, support and audit history.
5. **An explicit out-of-band operator repair (chosen).** It runs once, before the ordinary upgrade:
   * it recognizes exact predecessors from the catalog, not from the revision id;
   * it uses the migrations' own statements and postconditions;
   * it is transactional, idempotent (a second run finds nothing to do) and reviewable as a dry run;
   * it leaves the migration graph untouched.

## Operator procedure

Run everything from `candidate/` with the migration login's database environment, the one alembic uses,
including `KALILLAC_MIGRATION_OWNER_ROLE`, `KALILLAC_MIGRATION_APP_ROLE` and, if used,
`KALILLAC_ADMIN_ROLE`.

1. **Stop writers.** Stop the application, the owner admin server and workers. The repair takes ACCESS
   EXCLUSIVE locks on `alembic_version` and, to add columns, on `account_billing`. It gives up after
   5 seconds (exit 5).
2. **Back up.** For example `pg_dump --format=custom --file commercial-pre-repair.dump <db>`. Check it
   with `pg_restore --list` and keep its SHA-256 with the change record. Restore it once into an
   isolated database and rehearse steps 3 to 7 there first.
3. **Dry run.** Run `python tools/commercial_schema_repair.py`. Read the output:
   * the classification and component states;
   * the reasons for a refusal;
   * the planned steps (`plan …`, `expected_after …`);
   * `closed_with_live_subscription` and `closed_with_pending_checkout`.

   The dry run is READ ONLY and changes nothing.
4. **Apply.** Run
   `python tools/commercial_schema_repair.py --apply --report /restricted/path/commercial-repair.json`.
   The report path must not exist, and it is required when the plan caps entitlements. The report holds
   account ids, so keep it with the backup under the same access rules. If the transaction does not
   commit, the tool deletes the report.
5. **Confirm.** Run the dry run again. Expect `no_repair_needed …`.
6. **Upgrade.** Run `alembic upgrade head`.
7. **Verify.** Run the release preflight. It must report `database_migration_head` and accept the
   `head` catalog.
8. **Reconcile.** If either closure count was above 0, run `python tools/billing_reconcile_all.py`, then
   run it again with `--apply --expect-stripe-mode …`. The original guard let those accounts close while
   a subscription could still bill, or while a Checkout attempt was still stored.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Done |
| 1 | Unexpected error, rolled back |
| 2 | Refused: arguments, report path, database not enabled, admin role mismatch, invalid role or role not isolated |
| 3 | Unsupported or unknown state, or a revision this release does not have; nothing changed |
| 4 | Insufficient privilege |
| 5 | Busy (lock or statement timeout), rolled back |
| 6 | Postcondition failed, rolled back |

## Irreversible transformations

* **Entitlement cap.** For paid Stripe entitlements whose subscription is active or trialing and set to
  cancel at period end, `expires_at` is lowered to `current_period_end`. This is the corrected 0030's own
  data change, and its downgrade does not restore it either. The previous values survive only in the
  report and the backup.
* **Guard body.** The original, weaker body is replaced. Nothing puts it back, and nothing should.
* **Closure columns.** The four columns stay. Only the corrected 0030 downgrade removes them, together
  with the guard and the `closed_account` kind, and it is refused while closed-account cases exist.
* **Hold routine and admin grants.** These are now the corrected 0032 objects. Only the corrected 0032
  downgrade removes them, and it also drops the support and audit tables, so it is not a rollback path
  for a production database.
* **Restamp.** This is metadata only (`placeholder` → the revision actually installed).

To return to the exact pre-repair state, restore the backup from step 2. Before commit, every failure
rolls back the whole repair automatically.

## Recovering unsupported states

Never apply an improvised fix to production first.

* **Preferred.** Restore the backup taken before the commercial migrations (revision 0029 or earlier) into
  a new database. Run `alembic upgrade head`, verify with the preflight, and switch over. If data was
  written after that backup (support requests, admin audit, billing changes), export those rows from the
  affected database and re-apply them on the restored copy. Then run billing reconciliation.
* **Otherwise, an isolated reviewed repair.** Restore a copy of the affected database into an isolated
  database, and run the dry run there to get the fixed reasons. Write a reviewed one-off SQL script that
  brings the copy to a supported state, for example to `original_0032` or `corrected_0032`. Check that
  state with the fingerprint, and rehearse the full procedure above on the copy. Only then apply the
  same script and procedure to production, in a maintenance window, after a fresh backup. Keep the
  script and its evidence with the change record. Never edit a migration file to make a database pass.
* **An `unknown` caused by an unexpected grant, body or disabled trigger may be tampering.** Find out who
  changed it and why before repairing anything.

## The S4 revision collision

The unfinished branch `feat/encryption-s4` (backed up as `backup/unfinished/s4-recovery-20261202`, commit
`18feff2`) adds `0030_service_gate_and_key_state.py` (revision `0030_service_gate_key_state`) and
`0031_v1_service_gate_admission.py` (revision `0031_v1_service_gate`). The first also revises
`0029_account_preferences`, which would give the graph a second head.

Before S4 can be integrated, its first revision must be re-parented after the commercial head (today
`0034_commercial_checkout_fence`), and its files renumbered. Its catalog expectations (the V1
classifier) must then be reviewed against the commercial objects.

A database migrated on that branch records a revision this release does not have. The repair tool
refuses it (`revision_unrecognized`), and alembic cannot upgrade it. Recover by restoring a backup from
before S4, or by downgrading with the S4 branch's own code to 0029 before switching. That branch is not
changed here.

## Verification

* `candidate/tests/test_commercial_catalog_unit.py` needs no database. It covers:
  * the vendored fixtures' git blob ids, and the digests and grant sets against the migrations;
  * the full classification table and the repair plans;
  * the command's refusals.
* `candidate/tests/test_commercial_migration_repair_postgres.py` runs on disposable PostgreSQL 16. It
  covers:
  * the fingerprint of every state;
  * 0033 failing closed on the original definitions;
  * repair with and without an admin role, preserving every row and producing the cap report, followed
    by upgrade, preflight and the V1 classifier;
  * idempotence, the placeholder eras, incomplete admin grants and the dry run;
  * tampered variants refused untouched.

### Assumptions not yet confirmed on PostgreSQL

Nothing above has run against a database yet; hosted CI (`migration-recovery`) is the first check. If
an assumption is wrong, the fingerprint classifies the head as `unknown`. The preflight then refuses
(fail-closed), and the one fixed string is corrected:

* 0031's `op.create_check_constraint("month_start_valid", …)` is named
  `ck_finance_account_buckets_month_start_valid` by the metadata naming convention
  (`ck_%(table_name)s_%(constraint_name)s`, the same rule that produced 0017's
  `ck_billing_cases_ck_billing_cases_kind`).
* 0034's escalation check renders as
  `CHECK (((checkout_escalation IS NULL) OR ((checkout_escalation)::text = ANY ((ARRAY[…])::text[]))))`.
  0017's original kind check renders like 0030's downgrade.
* Identity columns have `atthasdef = false`.
* The hold routine's argument types: corrected after hosted run 47521666710. That run refused the head
  with no reason shown. Its routine step had resolved `to_regprocedure('…(boolean,bigint,timestamptz)')`,
  so the migration installed the reviewed signature. The expectation was wrong: `proargtypes` is an
  `oidvector` subscripted from 0, the `oid[]` cast keeps that lower bound, and array equality compares
  lower bounds, so it never equalled `ARRAY[…]`. The count and each position are compared now.
  Confirmation is the next hosted run.
* The fingerprint requires exactly one runtime grantee on the 0031 and 0032 tables. An environment that
  granted them to extra roles is classified `unknown`. This is stricter than before, and deliberate.
* The repair records 0030's column list by running the corrected `upgrade()` against a recording
  stand-in for `op`. It refuses if that list differs from `CLOSURE_COLUMNS`.
* A dry run does not count the entitlements the cap would change, because that needs a read-write
  transaction. `--apply` reports the count, and `--report` lists each capped entitlement.

### Reading a refusal

A refusal of the head names every mismatch, not only the first. The fingerprint's `details` (and the
`commercialcheck.py catalog` refusal, which prints `commercial_catalog.diagnostic()` after `failed=` and
`routines=`) are fixed identifiers built only from the expectation's own names and fixed aspect words.
No role, value, URL or credential read from the database appears; anything else prints as `unlisted`.
The states and the classification do not depend on the details, and only `head` is accepted. Each
assumption above, if wrong, shows as:

| Assumption | Detail identifier |
| --- | --- |
| 0031's constraint name | `c0031.finance_account_buckets.constraint.ck_finance_account_buckets_month_start_valid.missing` (and `…constraint_unexpected`) |
| 0034's check rendering | `c0034.account_billing.constraint.ck_account_billing_checkout_escalation.definition` |
| The kind or action check rendering | `c0030.billing_cases.constraint.ck_billing_cases_ck_billing_cases_kind.definition`, `audit_actions.admin_audit_events.constraint.ck_admin_audit_events_action.definition` |
| Identity columns | `c0031.finance_spending_holds.column.id.default` or `….identity` |
| The hold routine's argument types | `c0032.function.commercial_change_spending_hold.arguments` |
| One runtime grantee | `c0031.runtime.grantees`, `c0032.runtime.grantees`, `….runtime.<table>.privileges` |

Some details follow from others: an unrecognized 0034 fence judges the administration grants without
0034's columns (`admin.grant_unexpected`). Read the first detail of each component first.

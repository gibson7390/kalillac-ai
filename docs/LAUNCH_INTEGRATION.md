# Launch release candidate: integration, readiness, verification and the path to production

For the reviewer (Codex), the overseer and the owner. Nothing here has been run on a host, pushed, merged into
`main` or dispatched. Branch `release/launch-0034` exists locally only.

* **Release candidate:** the commit that adds §0a below, superseding `eb1cb09` (its full SHA accompanies its hand-over; call it `$V`). It
  corrects every launch-blocking finding of the independent audit of `b0c01415a3ddf20775e4ead26ebb9440b0883bf9`,
  which it supersedes. Every hosted run and the N1 `RELEASE_COMMIT` use exactly `$V`.
* **Launch schema:** 0034 (`0034_commercial_checkout_fence`), migrated from production's 0015 (`54e38ecf`). The
  requirement files are identical to production's: the venv `/opt/kalillac-venv-440924a9` is kept.
* **Not at launch:** MFA (0035/0036), S4 keys (0037/0038) and the file assistant (profile F1, protected AI
  behaviour, owner-supervised). Their work is preserved untouched in its own checkpoints and worktrees.

## 0. Final release defect correction (audit of `b0c0141`)

Every row below is corrected **in code with a regression test** in `$V`. Documentation changes alone count for
nothing here. "Runtime" is what only a real host (hosted runner, staging or production) can still show.

| Id | Source files | Safety invariant | Regression tests (local result) | Remaining runtime verification |
| --- | --- | --- | --- | --- |
| 1 Migration window | `deploy/release/window.sh`, `lib.sh` (`migration_settle`, `migration_outcome`, `unfence_only`, `writer_may_run_new`, `old_release_processes`, `db_identity`, `schema_digest`, traffic fence), `migrationcheck.py` | The previous release runs again only when the exact migration unit has ended, no migration process or session or prepared transaction remains, and the database is this cluster at exactly the source revision and schema digest. `migrated` requires exactly the rehearsed release digest. Anything else is `unknown`: nothing starts, nothing unfences. The exit status decides nothing. After `migrated`, only `POST_MIGRATION_LOGIN_ROLES` log in again. No previous-release process or writer that references it may run. The migration login is proven to reach exactly the fenced database. Failure handling ignores INT/TERM/HUP. | `tests/test_migration_outcome.py`: interruption (stop → settle → read), the revision never read while unsettled, delayed commit → `migrated`, unknown outcome (processes, sessions, prepared transactions, identity, digest, revision), old writers kept stopped, only named roles unfenced (20 pass, 1 Linux-only). `test_window_scripts.py` order and outcome invariants (30 pass). | Hosted `launch-schema-rehearsal` (the fence before the migration, lock-timeout abort left in the source state). A staging window with a forced interruption and a forced failure, under real systemd. |
| 2 Closure (A3) | `candidate/kalillac_billing/service.py`, `closure.py`, `gateway.py`, `stripe_gateway.py`, `router.py`; `kalillac_accounts/router.py` | A customer is closed only after a complete customer-wide reading, taken under the billing gate, finds nothing they can still be charged for. The reading covers open Checkout Sessions (expired and read back), subscriptions, owed invoices and non-final PaymentIntents. Incomplete listings, provider failures, page limits, mismatched identities, unconfirmed expiries and no remaining time all refuse. A late subscription after closure is cancelled and opens a `closed_account` case. Cancellation, billing access and support are unchanged. No refund or dispute policy. Billing cannot be turned off again by a profile. | `test_billing_closure_account_wide.py` (rewritten: 64 cases; the unsafe "unreachable closes" expectations replaced); `test_billing_deadlines.py`; `test_billing_closure.py`; fakes in `test_billing.py`. With the other billing files: 444 + 251 pass (fork run); the changed set 490 pass here. | Hosted commercial V2 (PostgreSQL closure suites). Stripe test-mode probes for the customer invoice, PaymentIntent and open-session listings (extend P5). |
| 3 Recovery point binding | `deploy/release/recoverycheck.py`, `rehearsalcheck.py` (receipt v2), `lib.sh` (`dr_create_point`, `dr_inspect_point`, `dr_bound`, `dr_profile_user`, `filestore_bound`), `window.sh`, `backup-window.sh`; `deploy/recovery/recovery.py` (inspect reports the inventory's binding fields) | A point counts only when decrypted and bound to: this cluster's system id and database; this run's maintenance id; creation inside this run's fence window; the commit and revision; and the FileStore the application actually uses. The DR profile must name this cluster. The rehearsal receipt is signed and binds the source system id and both schema digests; equal digests are refused. Revision strings and timestamps alone are refused. | `test_rehearsalcheck.py` (26 pass, substitutions included); `test_window_helpers.py` recoverycheck binding cases (106 pass with the preflight file). | Hosted DR and launch-schema runs; the operator's real rehearsal receipt. |
| 4 Restore qualification | `deploy/release/restorecheck.py`; `deploy/release/tests/launch-schema-rehearsal.sh` | Per-revision queries for 0015 and 0034 that never name an absent relation. Activated commercial states are supported. A restore stays refused until fenced roles cannot log in and no session is open, no live authentication material remains, the latch is still `prepared`, credential changes are reconciled or every account is restricted, closures are preserved, and obligations are reconciled. All of this needs operator-signed evidence for this point and database, at most 72 h old. No 0035–0038, S4 or MFA. | `test_window_helpers.py` restorecheck section (fixed: the outcome line is not a check line). The rehearsal script qualifies 0015 and 0034, with negative controls for other-point evidence, tampering and an open login. | Hosted `launch-schema-rehearsal`. A support procedure for restored accounts while `post_backup_security` is unavailable (open, below). |
| 5 Commercial activation | `deploy/release/reconfigure.sh`, `commercialcheck.py`, `lib.sh` (`read_profile`: `PROFILE_V1_LATCH`, `PROFILE_IMPORTS`, `PROFILE_AI_BEHAVIOUR`), `envcheck.py --expect`, `profiles/C1`, `C2`, new `F1-files` | C1 applies the E2 latch transition itself, behind the traffic fence with the service and writers stopped, in the service's own context, and reads it back bound to `DEPLOYMENT_ID` and the release. The next start must carry exactly `KALILLAC_RELEASE_SHA` and `KALILLAC_DEPLOYMENT_ID`. The production preflight checks runtime imports, the catalog through the migration login on the same database, and the live process binding. On failure the latch is rolled back (E2 `rollback --apply`) before the previous policy starts behind the fence. The file assistant and other protected AI flags are refused outside an owner-supervised profile with the owner's approval file; C1 and C2 keep them off. | `test_profiles.py` (24 pass: C1/C2 keep protected AI off, F1 alone, latch and import validation); `test_commercialcheck.py` (8 pass, 1 Linux-only: usage, imports, fail-closed catalog, no value printed, unbound process refused); `test_window_scripts.py` activation order and rollback order. The rehearsal script runs `commercialcheck.py catalog` on the real 0034 schema. | Staging run of C1 (E2 under systemd with the service context, `LoadCredential` pass-through) including a forced failure after E2. Then C2 (recovery), and C3 (billing) after the Stripe probes (`deploy/release/STAGING_REHEARSAL.md`). |
| 6 Backup window | `deploy/release/backup-window.sh`, `lib.sh` (`restore_service` helpers, traffic fence, `dr_*`), `deploy/ops/kalillac-backup.service.template`, `.timer.template` | No traffic and no DB login reach an unverified process. A restarted service is verified by identity, configuration, approved environment and isolation behind the traffic fence. A failure stops it and re-fences, and the traffic fence stays. Every failure, preflight included, is recorded truthfully; success lines are never replayed. The recorder comes from the release being backed up. `--scheduled` refuses without the owner's per-release approval, and the timer stays disabled. | `test_window_scripts.py` (backup order, failure handling, recorder path, schedule approval). | Staging: one `BACKUP_VERIFIED`, and one forced failure showing `BACKUP_FAILED_SERVICE_RESTORED` and `MONITORING_FAILURE_RECORDED`; only then the owner's approval file. |
| 7 Storage and isolation | `deploy/release/volumecheck.py`, `lib.sh` (`storage_paths`, `verify_volume_encryption`, `verify_process_isolation`), `check.sh`, `stage.sh` | Production coverage is derived from the running processes: PostgreSQL data, WAL and tablespaces; the application's live `KALILLAC_*` storage; the ops state, rollback, FileStore and collection paths; and every swap area. A configured list only adds. Every member of a RAID, LVM or btrfs stack must reach `CRYPT-`. The application must run non-root, with all UIDs equal, no capabilities, a matching unit `User=`, a user distinct from the ops, recovery, DB and migration users, and quiet units running as their own users. | `test_volumecheck.py` (19 pass via the Windows path mapper; the direct run errors only on `:` in Windows paths): mixed stack, RAID, btrfs, swap, memory file systems. | Production host: the app as a non-root user; encrypted volumes and swap; `EDGE_USER` and nft. All three are blockers today. |
| 8 Billing deadlines (A4) | `candidate/kalillac_billing/deadlines.py`, `closure.py`, `service.py`, `router.py`; `kalillac_accounts/router.py` | One 120 s closure deadline covers the gate transaction, lock waits (limits reset after each), provider calls and closure admission (25 s left). Provider-uncertainty accounting and the 16 call slots are unchanged, and the slot-release defect is fixed. Billing HTTP work runs on its own threads (at most 6, refused at once past that), so billing exhaustion never blocks sign-in. | `test_billing_admission.py` (3, including real routes: billing exhausted, sign-in 200; negative control fails on the shared threadpool); `test_billing_deadlines.py`; `test_billing_elapsed_bounds.py`. | Hosted commercial V2 (PostgreSQL deadline behaviour). Connection acquisition stays bounded by billing's 2 s pool timeout, not the remaining deadline (documented). |
| 9 Spending display | `candidate/kalillac_admin/spending.py` (new), `app.py`, `dashboard/app.js`, `index.html` | The emergency control reports each fact separately: disabled, hold requested (and whether anything enforces it), admissions blocked, operations outstanding, or unknown. `provider_spending_stopped` is always `not_established`. | `test_owner_business.py` (65 pass), `test_owner_admin.py`. | Owner review of the dashboard on staging. |
| 10 Recovery monitoring | `candidate/kalillac_ops/recovery_status.py`, `checks.py`, `tools/ops_record_recovery.py` (`qualify`) | An isolated restore is data recovery only. Only an attested `restore_qualified` on a point with a recorded restore is a qualified rehearsal. `restore_refused` is a failed one. A restore never clears a failure. | `test_ops_recovery_evidence.py` (25 pass), `test_ops_checks.py`. | Hosted ops-monitoring (402 + 18 pinned cases). |
| 11 Hosted verification | `.github/workflows/*` (13 workflows), `.github/scripts/ops_junit_gate.py`, `.github/ops-tests/*.ids`, `ci/commercial/catalogue.py` and manifests, `deploy/release/tests/launch-schema-rehearsal.sh`, `test_preflight.py` | Deploy-tooling packages and checks the actual candidate (`APP_BLOB`, head, bundle, sums). Every `verify/<name>/**` branch triggers exactly its workflow, with no path filter, at `head_sha == $V`. The rehearsal fences before migrating, provisions every mandatory role (including `KALILLAC_ADMIN_ROLE`), and qualifies 0015 and 0034. The ops gates fail on a non-zero pytest status and pin exact test identities. All 24 commercial manifests regenerated, with negative controls and sanitization unchanged. | `ci/commercial/tests` (32 pass); `manifest.py check` (digest `22996a0e0a1b44ee03d4b987343d32fd78ddcfcf94d894e582c6b266baa950ba`); ops gate negative controls (status, missing, extra, skip); candidate packaging rehearsed locally; `test_preflight.py` fixed (it pinned head 0015, so hosted would have failed). | The hosted runs themselves (§6), not initiated. |

**A1–A7 and C0.**
* **A1/A2** (Checkout fencing and resolution): unchanged; the C0.3 audit is still open.
* **A3**: corrected in row 2. The earlier provider-unavailable rule is removed.
* **A4**: corrected in row 8.
* **A5** (operation binding): unchanged.
* **A6** (owner-admin privileges): unchanged; C1.3 follow-ups stay post-launch.
* **A7** (migration predecessors): unchanged; its PostgreSQL tests run in V2.

**C0 stays open:**
* C0.1, the hosted commercial run at `$V`;
* C0.2, the Stripe probes, now including the A3 listings;
* C0.3, Codex's verdict on A1–A7 including the A3/A4 corrections.

**Independent review required (inherited or Codex-authored components):**
* `deploy/recovery/recovery.py`: the DR tool generally, and this candidate's additive `inspect` fields;
* `kalillac_ops/recovery_attest.py` (F-2), still under independent review;
* `candidate/tools/v1_security_transition.py` (E2), which `reconfigure.sh` now runs in production;
* `deploy/release/restorecheck.py`, as rewritten here.

**Pre-existing test fixes found during this work:** `test_preflight.py` (head 0015) and the seven stale billing pins
the fork listed, each a test expectation, not code.

## 0a. Accelerated launch correction (audit of `eb1cb09`)

The commit that adds this section supersedes `eb1cb09` as `$V`. No migration beyond 0034, no AI behaviour, no
redesign change. "Hosted" means it can only be shown on a Linux runner, staging or production.

| Id | Source files | Correction | Local tests | Hosted or staging |
| --- | --- | --- | --- | --- |
| H1 Catalog role (V1 blocker) | `deploy/release/commercialcheck.py`, `migrationcheck.py`, `window.sh`, `reconfigure.sh`, `production.env` (`MIGRATION_OWNER_ROLE`), `tests/launch-schema-rehearsal.sh` | The migration login reads owner-protected catalog data only after `SET LOCAL ROLE <owner>` inside a READ ONLY transaction. It must not be a superuser or the owner itself. Both programs report `session_user` and `current_user`. `window.sh` and `reconfigure.sh` accept only exactly (migration login, configured owner). No privilege is granted. | `test_commercialcheck.py`: an invalid owner fails before connecting; ordering; the real `window.sh` predicate (8 cases) | Rehearsal step 5: the positive check, plus a direct read, a non-member, a superuser and other owner settings, all refused |
| M1 Obsolete workers | `deploy/release/lib.sh` (`runtime_credentials_ok`, `scram_verifier`, `rotate_runtime_credentials`), `window.sh`, `production.env` (`RUNTIME_CREDENTIALS`) | Before unfencing, each post-migration login role gets a new random password. The database receives only its SCRAM verifier, and the credential file is replaced atomically. Only the service and writers that pass `writer_may_run_new` may load it. A state line binds the role, release and `DEPLOYMENT_ID`. A worker holding the restored or old credential cannot log in. | `test_migration_outcome.py`: rotation, a refused change leaves the file in place, which units may load it (10 cases) | Rehearsal step 8 (the new password logs in, the old one is refused). A staging window with `LoadCredential` |
| CL1 Closure bypasses | `candidate/kalillac_billing/closure.py` (`billing_evidence`, `close_without_provider`, `closure_refusal`), `kalillac_admin/app.py` (closure block), `tools/v1_account_support.py`, `kalillac_accounts/router.py` | Without a billing adapter, the owner API, the support CLI and the customer route all take the billing gate and read the stored state. Any billing evidence (customer, subscription, Checkout Session or attempt) refuses the closure; only an account Stripe cannot know is closed. Obligation codes map to `billing_resolution_required` on every path, and a failure after the call is `outcome_unknown`. | `test_billing_closure.py`, `test_owner_admin.py` (the test asserting the bypass is replaced), `test_v1_account_routes.py`, `test_v1_account_support.py` | Hosted commercial V2. **Residual:** the 0033 guard alone does not refuse a direct SQL `v1_request_deletion` for an account with a Stripe customer and no live linked subscription. All application paths refuse it; enforcing it in the database needs a migration beyond 0034 (owner authorization) |
| BC1 Billing and sign-in contention | `candidate/kalillac_billing/service.py` (`_defer_account_lock`), `tools/verify_billing_postgres.py` | Webhooks, refund and dispute cases, operator reconciliation, the closure's customer-wide listing and attempt resolution take the billing gate first. They lock the account row only at commit, after Stripe. The commit is refused (rolled back and retried) if the account or its deletion state changed. The deletion decision is the state at transaction start, so no Stripe change is sent for a decision the commit refuses. Uncertainty accounting is unchanged. | `test_billing_reconciliation.py`, `test_billing_concurrency.py`, `test_billing_reconcile_tool.py` (mutation checks: removing either re-check fails the race test); new `test_billing_signin_contention_postgres.py` (7 cases, collected) | Hosted commercial V2 (closure-wiring, required and never skipped): sign-in during a webhook, reconciliation or closure on the same account; the old lock as a negative control (55P03). **Residual:** the customer's own cancel and resume still hold the row across Stripe, bounded by `SUBSCRIPTION_CHANGE_DEADLINE_SECONDS` |
| R1 Commercial recovery | `deploy/release/restorecheck.py`, `tests/launch-schema-rehearsal.sh`, `README.md` | From 0022, with complete evidence, a security-changed account is held recoverable: quarantined (epoch forward), the restore gate set, and the stored hash replaced by a marker nothing verifies. Accounts closed after the point must be inactive. The isolated restore prints the fenced statements and never runs them. Recovery runs only through the audited `v1_account_support.py reinstate` (P, `account_reinstate`), followed by a password reset. Closed accounts, revoked sessions and restored credentials are never revived. Without complete evidence, every account stays inactive. | `test_window_helpers.py` (closed never recoverable, pre-0022 form, unavailable evidence) | Rehearsal 5b and 7: a populated 0034 point, refused, invalidated under all guards, qualified; P reinstates the changed customer and is refused for the closed one |
| C2 Billing exposure | `deploy/release/reconfigure.sh` | Before the edge opens with billing on, the billing authority (release, deployment, profile) is appended durably. From then on (phase `exposed`), failure handling keeps the service and writers running and prints `RECONFIGURE_HALTED_BILLING_LIVE`. It never restores the previous profile. A later profile with billing off is refused. | `test_window_scripts.py`: a failure right after exposure (4 cases), the pre-exposure rollback kept, authority ordering and refusal | Staging: C3 (the billing profile since §0d B5) with a forced failure after exposure under systemd (`STAGING_REHEARSAL.md` §5) |
| BK Backup crediting | `deploy/release/backup-window.sh`; `candidate/tools/ops_record_recovery.py` | `contents_verified` is recorded only with the binding the window verified (system id, database, maintenance id, deployment). `backup_created` alone credits nothing. | `test_ops_recovery_evidence.py` | Hosted DR and ops |
| ST Storage | `deploy/release/volumecheck.py`, `lib.sh` (`storage_paths`, `launcher_expected`), `stage.sh` | Every mount nested below a checked path is checked too; pseudo file systems are skipped, memory file systems need `memory_ok`. Coverage adds the PostgreSQL log directory, temp directories, the service's State/Cache/Logs directories and the journal. The launcher is `root:<service group> 640` for a non-root service, and the group must have no other members. | `test_volumecheck.py` (22 via the Windows path mapper); launcher (7 cases) | Production host (E-1, E-2, ISO-1) |
| D1 Dashboard | `candidate/kalillac_admin/spending.py`, `app.py`, `dashboard/app.js`; `kalillac_ops/serving_controls.py` (new), `metrics.py`, `api.py` (`/ops/v1/spending`) | Protection comes only from the serving process's own evidence (release, deployment, time, at most 900 s old); anything else is `unknown`. Provider attempt ceilings are a separate row, never the hold. | `test_owner_business.py`, `test_owner_admin.py`, `test_ops_metrics_integration.py`, `test_ops_collect_api.py` | Hosted ops; owner review on staging |
| RM Recovery monitoring | `candidate/kalillac_ops/recovery_status.py`, `tools/ops_record_recovery.py` | Qualification is matched to the exact point and restore target, using digests (`point_ref`, `binding`), never time. Lines without a target are refused. | `test_ops_recovery_evidence.py`, including two points created in the same second | Hosted ops (441 + 18 pinned) |

**Local results (Windows, no database):**
* deploy/release: 304 passed, 5 skipped. The skips are Linux-only.
* `test_volumecheck.py`: 22 passed.
* ops-unit files plus owner admin: 655 passed, 7 skipped, 7 failed. The 7 failures (`grp` imports, the launcher lock and the monitoring-login test) fail identically at `eb1cb09` on Windows.
* The billing, closure, account-route, support and owner files: 985 passed.
* `ci/commercial/tests`: 32 passed. `manifest.py check`: digest `def60f3943f26d61b88e3c042e66ee41583e19def52f08c774b409f1c52d6f52`.

**Still open:**
* Moving production onto a restored cluster is a manual operator procedure.
* Without complete post-backup evidence, no restored account is recoverable.
* The restore target database name carries the first 16 hex characters of its id.
* The live launcher needs chgrp/chmod when `User=` is set.
* `RUNTIME_CREDENTIALS` and `MIGRATION_OWNER_ROLE` join the D-8/D-9 inventory.
* Production must publish ops evidence: ops metrics on, `ops_check` every 15 minutes.

## 0b. Commercial blocker corrections (Checkpoint B, after Checkpoint A `4ed4833`)

Checkpoint A (`4ed4833`) corrects only the hosted test and fixture defects found by V1 at `df002dd`. It verifies
none of the corrections below. Each Checkpoint B correction is its own commit on top of it.

| Id | Source files | Correction | Local tests | Hosted or staging |
| --- | --- | --- | --- | --- |
| B1 Governed listener | `candidate/kalillac_billing/service.py` (`_AccountSeal`) | The SQLAlchemy `before_commit` listener is gone. Each billing transaction that defers the account lock runs inside `with ... session.begin(), _AccountSeal(session) as seal:`. On a normal exit, still inside the transaction, the seal locks the account row and re-reads the deletion state. If the account is gone or its state changed, it raises `ReconciliationBusy` and the transaction rolls back. On an exception it does nothing. Concurrency protection and uncertainty accounting are unchanged. | `check_governed_boundary.py`: 0 violations (2 before). Billing: 921 passed. `test_governed_static_boundary.py`: 117 passed (its trigger-path assertion, which failed at HEAD, is fixed) | Hosted commercial V2 (closure-wiring) |
| B2 Database-enforced closure | `candidate/migrations/versions/0039_billing_closure_guard.py` (new; parent `0034_commercial_checkout_fence`), `kalillac_billing/closure.py`, `service.py` (closure branch), `kalillac_db/commercial_catalog.py`, `commercial_repair.py`, `kalillac_admin/queries.py`; head pins in `tools/v1_security_transition.py`, `deploy/commercial/preflight.py`, `deploy/release/restorecheck.py`, `releases/N1-0034.env.template`, `tests/launch-schema-rehearsal.sh`, `deploy-tooling-verification.yml` | 0039 replaces only the guard body, and only from 0033's exact installed guard. Any provider footprint (a Stripe customer, a subscription, a Checkout Session, a Checkout attempt or its customer snapshot) closes only on this operation's own confirmation: the operation id, and a backend that still holds the account's billing gate and the operation's proof lock. Missing, stale and mismatched proof are refused (KLB02). A footprint without a Stripe customer, a pending Checkout, and a subscription that can still charge are refused even with valid proof (KLB01). The confirmation is written only after the complete customer-wide reading finds nothing; a footprint without a customer id stops the reading (`customer_identity_missing`). Without Stripe, only an account with no footprint closes. An account with no footprint closes as before. The downgrade restores 0033's body. This closes the §0a CL1 residual. | `test_billing_closure.py` (0039 body, 0033 unchanged, the footprint matrix), `test_commercial_catalog_unit.py` (COMPLETE at 0039, TERMINAL before), `test_billing_deadlines.py`, `test_owner_admin.py`, V1 head pins | Hosted commercial V2: new `test_billing_closure_guard_postgres.py` (closure-wiring, required): both deletion authorities (S `v1_request_own_deletion`, P `v1_request_deletion`), no proof, a valid proof, stale, another operation's, an unheld proof lock, missing identity, pending and live obligations, the upgrade refused over a tampered 0033 guard. Launch-schema rehearsal now targets 0039 |
| B3 Recovery of an activated database | `deploy/release/restorecheck.py` (`v1_latch`, `v1_authority_logins`), `candidate/tools/v1_security_transition.py` (`rebind`), `deploy/release/README.md`, `tests/launch-schema-rehearsal.sh` (5c, 7) | The incompatibility: the V1 classifier accepts an `active` latch only while S and P are logins. A restore fences them NOLOGIN, so an activated C1/C2 restore was refused by `restorecheck` (`v1_latch_not_active`), by startup and by every transition command, with no audited way out. Now `restorecheck` accepts `active` only fenced: a new catalog check, valid at every revision, refuses if any non-superuser login can execute a `kalillac.v1_*` authority, whatever `--fenced-role` names. On qualification it names the one audited exit, `v1_security_transition.py rebind`. It runs after the release window has rotated and unfenced R and A behind the traffic fence, and before the service starts. It refuses unless the latch is active, the deployment is new, S and P are NOLOGIN, no application session is open, and the S and P files are bound to this instance and the new deployment. A restored S or P verifier (SCRAM or md5) that accepts either new password also refuses it. It gives S and P only new verifiers and binds the latch to the recovery deployment and release; the unchanged classifier must accept the result in the same transaction. A failed S login afterwards makes S and P NOLOGIN again. Closed accounts, revoked sessions and restored credentials stay dead: R, A, S and P are all rotated, and §0a R1's account rules are unchanged. Obligations are qualified only against signed evidence with exactly the restored counts. Incomplete evidence keeps every account inactive. | `test_window_helpers.py`: active latch qualified and the rebind printed after the fence line; refused with S/P able to log in; latch absent, mixed or legacy refused; the catalog-only SQL. `test_v1_transition.py`: restored-verifier recognition (SCRAM at any iteration count, md5, unknown forms never assumed harmless); a malformed release refused before any statement | Hosted: `test_v1_transition_postgres.py` (sf-v1-02d, commercial): the fenced active restore refused by the classifier, check, activate and rollback; rebind dry run and apply (latch, logins, E1a unchanged, startup qualifies only with the recovery binding, restored S/P passwords refused); refusals for the same deployment, a restored password in either file, S or P login open, an open session, another deployment's file, a latch never activated; a failed S login fenced again. Rehearsal: an activated 0039 point with a live subscription, a pending Checkout and an open dispute. It is restored with the source's roles and old verifiers, qualified with exact obligations (refused unreconciled, mismatched, with S able to log in), then recovered through rotation and the real `rebind` (refused with S's restored credential); P reinstates the changed customer over its new login. **Runtime:** before billing is exposed, `tools/reconcile_billing_account.py` or `billing_reconcile_all.py` against Stripe for the restored obligations |
| B4 Subscription changes and sign-in | `candidate/kalillac_billing/service.py` (`_authorize_change`, `_seat_entitlement`, `_mutate_subscription`), `tools/verify_billing_postgres.py` | The customer's cancel and resume and the owner's cancel no longer hold the users row while Stripe answers. They run as (1) a short authorization transaction: the V1 recheck, or the account's existence for the owner; (2) the entitlement row seated if it is missing; (3) the change transaction, which holds only the billing gate across Stripe and is sealed (`_AccountSeal`). The users row is locked only at the commit, which is refused if the deletion state changed. The resume-versus-closed decision uses the deletion state read under the gate. Under 0039 no closure of an account with a live subscription can commit while the gate is held. A first entitlement INSERT holds KEY SHARE on the users row until commit, which blocks sign-in's FOR UPDATE. It is now made before any transaction that calls Stripe: the change, webhooks, reconciliation and attempt resolution. Failure before sending gives `provider_unavailable`; failure after sending, including the seal's refusal, gives `outcome_unknown`. `check_operator_transaction_limits` now asserts the actual contract: per-transaction limits from `kalillac_billing.deadlines`, distinct from the connection's, with the connection's own settings restored after each operation. Before, it expected the connection's settings. This closes the §0a BC1 residual. | `test_billing_concurrency.py` (row taken only after Stripe, for cancel, cancel-now, resume and owner cancel; refused authorization sends nothing; closure before or during the change; the entitlement seated first, with a negative control without the seat), `test_billing_deadlines.py` (a row-lock failure after a sent change stays unknown). Governed gate: 0 violations | Hosted commercial V2 (closure-wiring): `test_billing_signin_contention_postgres.py`, with sign-in completing while a customer cancel, a customer resume, an owner cancel, or a transaction that wrote the first entitlement waits on a stalled Stripe call. Negative control: the first entitlement INSERT inside the billing transaction makes sign-in time out. Plus `verify_billing_postgres.py`. **Residual:** the first `account_billing` insert (webhook) and the `billing_cases` insert (closure cancellation) stay inside transactions that call Stripe; both happen only for accounts with deletion requested, which cannot sign in |
| B5 Runtime credentials | `deploy/release/lib.sh` (`runtime_credentials_ok`, `runtime_credential_units`, `runtime_credential_loaders_stopped`, `runtime_credentials_consumed`, `runtime_credential_writers_settled`), `window.sh`, `production.env`, `README.md`, `tests/launch-schema-rehearsal.sh` (step 8) | Preflight refuses a credential file that is not canonical (no symbolic link, `.` or `//`), is not a root 600/400 regular file with exactly one link, lies inside a credential store, or is shared by two roles (same path, or same device and inode). It finds the units that load a file under any alias systemd follows: symbolic links, credential-store names, or a containing directory. The service's loaded configuration (`systemctl show -p LoadCredential`) must load each file exactly once. The window refuses to rotate while anything that loads a credential runs. The edge stays fenced until the service is shown to run on the rotated files: it loads the path, its main process started after the rotation, and systemd's copy is byte-identical to the rotated file. Otherwise the window halts with every fenced role NOLOGIN. A running writer that cannot be shown to run on the rotated file is stopped. | `test_migration_outcome.py`: a duplicate file (same path, hard link, symbolic link), non-canonical paths, credential stores, alias discovery, consumption (start-time, pid, copy) and writer settlement. deploy/release: 201 passed, 9 skipped (Linux-only) | Rehearsal step 8 runs the real `rotate_runtime_credentials` for both post-migration roles. Per role: the new password logs in over TCP (libpq and psycopg); the previous password and the stored verifier are refused on both; the unix socket admits neither. **Staging only:** systemd's `LoadCredential` copy and the start-time check on a real unit |

## 0c. Targeted release corrections (`release/launch-0034`, after candidate `a224f25`)

V1 at `a224f25`: three workflows passed and launch-schema timed out. Its root cause is **not established**. The
leading hypothesis is that the unchanged-digest read waited on the step 4 holder's lock, but no evidence confirms
it. The corrections bound every wait and make the next run's evidence name the operation in flight. The earlier
verification evidence and checkpoints are kept. Each correction is its own local commit.

| Id | Source files | Correction | Local tests | Hosted or staging |
| --- | --- | --- | --- | --- |
| R1 Migration rehearsal | `deploy/release/tests/launch-schema-rehearsal.sh`, `.github/workflows/launch-schema-rehearsal.yml` | The step 4 holder runs under its own 10 s `lock_timeout` and is confirmed in `pg_locks` (granted, by its application name) before the negative-control migration starts. The migration is bounded (120 s, rc 124/137 recorded). The lock is confirmed still held, then released. The holder's exit and the end of its session are each awaited with a bound, before the revision and digest reads. The lock probes, the revision and digest reads, and every diagnostic query are bounded (`timeout` 90 s; `lock_timeout` 20 s, `statement_timeout` 60 s). Progress markers go to `progress.txt`, with `log_lock_waits` on. On any failure, sanitized diagnostics go to `failure/`: activity with blocking pids, ungranted locks, and filtered tails of the migration, holder and server logs. Uploads run on every outcome. The script stops itself at 20 min (TERM, then KILL 60 s later), inside the step's 23 and the job's 30, so diagnostics and the upload always have time. The job timeout is unchanged. The `billing_cases` dispute row gets its own UUID. Assertions and negative controls are unchanged. | `bash -n`; shellcheck runs hosted | Hosted launch-schema |
| R2 Payment authorization | `candidate/kalillac_billing/service.py` (`_authorize_dispatch`, `_start_checkout`, `_mutate_subscription`) | Immediately before each Stripe dispatch (creating a Checkout Session, handing out an open Checkout URL, each subscription change after its Stripe read), a short transaction reruns two checks: the V1 recheck of the same original session (revocation, expiry, epoch, activity, quarantine, verified email) and the account's deletion state. No account row lock is held across a provider call. A refusal there sends nothing. Uncertainty accounting is unchanged (failure before sending gives `provider_unavailable`; after sending, `outcome_unknown`). | `test_billing_dispatch_authority.py`, `test_billing_concurrency.py` (order) | Hosted: `test_billing_dispatch_authority_postgres.py` (closure-wiring, required): revoke or quarantine during a stalled Stripe read sends no change; the users row stays free during the stall; no Checkout Session is created after revocation or quarantine |
| R3 Account closure | `candidate/kalillac_billing/service.py` (`_keep_checkout_customer`, `_discard_session`) | An expired Checkout no longer erases the Stripe customer it created. The customer is kept as the account's identity, so a debt on it refuses the closure. A mismatched or foreign customer keeps its evidence and refuses (`ReconciliationRefused`). Incomplete identity or obligations prevent closure. Migration 0039 is unchanged. | `test_billing_closure.py` (the exact regression, parametrized), `test_billing_closure_account_wide.py` (4) | Hosted commercial V2 |
| R4 Runtime credentials | `deploy/release/credential_probe.py` (new), `lib.sh`, `reconfigure.sh`, `tests/fake_systemd_bus.py`, `tests/disposable-systemd.sh` | Replaces the B5 text parsing of `systemctl show -p LoadCredential`. The effective configuration is read as typed D-Bus properties (`busctl --json`). The checks: exactly one `LoadCredential=` of the path, under the name the application reads (`kalillac_db_password`); no other source of that name; no pending daemon-reload; no bypass variable (`KALILLAC_DATABASE_URL`, `KALILLAC_DB_PASSWORD`, `PG*`) in `Environment=`, `EnvironmentFile=` or `PassEnvironment=`; the database user is the rotated role. After the start: the process environment has no bypass, and the application's own configuration code, on that process's environment and systemd's copy, logs in as the role while the obsolete password is refused (28P01). The rotation checks the stored SCRAM verifier: the new password matches, the old one does not. A mounted copy alone is not evidence. | `test_credential_probe.py` (44); `test_migration_outcome.py` runs the real probe against typed properties (new typed refusals) | Hosted deploy-tooling: the disposable systemd section 14 (real units, typed properties). **Staging:** authentication on the production host |
| R5 Commercial recovery | `deploy/release/restorecheck.py`, `candidate/tools/v1_security_transition.py`, `deploy/release/restore-handoff.sh` (new) | Completes B3's handoff without a new architecture. `v1_authority_logins` also refuses SET ROLE-only membership. `rebind` is resumable for the same deployment from its own recorded intent: committed but unverified → verified unchanged (`resumed`); fenced again → redone. `restore-handoff.sh`: traffic fence on; rotation; rebind in the service's context; `billing_reconcile_all.py` dry run then `--apply --expect-stripe-mode`; qualified startup (`runtime_credentials_consumed`, the effective unit and process, the revision and the latch binding); only then exposure. Any failure halts fenced, and a rerun continues. | `test_v1_transition.py`, `test_window_helpers.py` (SQL), `test_window_scripts.py` (the handoff's helpers identical to reconfigure's, step order, halt stays fenced) | Hosted: `test_v1_transition_postgres.py` (interrupted rebind: resumed, refenced then redone, other credentials, other release, the restored binding). Rehearsal step 7 on the activated 0039 restore: SET ROLE-only refusal, interrupted rebind (refenced, redone, resumed), the dry-run reconciliation through R. **Runtime:** the Stripe `--apply` and the handoff itself on a recovery host |
| R6 Customer recovery | `deploy/release/profiles/C3-recovery.env.template` (new; since §0d B5 it is `C2-recovery`, before billing), `package.sh`, `README.md` | The C1/C2 conflict: both keep recovery off, so a reinstated customer could never reset the restored credential. C3 is C2 plus only `KALILLAC_ACCOUNT_RECOVERY_ENABLED` and the email settings, in V1 mode. A verified email is still required (`v1_issue_reset_token`). Closed accounts, old passwords and revoked sessions stay unusable. | `test_profiles.py` (C3 = C2 + recovery only; packaged) | Rehearsal step 7, as S: no session while gated; a token only for the reinstated, verified customer; one reset; replay `invalid_token`; a session with the new hash only. **Runtime:** the email provider and the reset page |
| R7 Verification readiness | `ci/commercial/catalogue.py`, `manifests/*` | The new identities are placed; earlier identities are unchanged and the shards do not move. Manifest digest `7a628c99…e9fc`. V1/V2/V3 budgets were recomputed from the workflow files (unchanged). Hosted monitoring needs no jq (§6). | `manifest.py check`; `ci/commercial/tests` (32) | — |

### The 0039 lineage and the reserved 0035–0038

0039 is the release head: `0033 → 0034_commercial_checkout_fence → 0039_billing_closure_guard`. The reserved
migrations (`0035_v1_mfa_authority` → `0036_v1_security_journal` → `0037_s4_service_gate_key_state` →
`0038_s4_v1_service_gate`, branch `feat/crypto-account-security-integration`) still name
`0034_commercial_checkout_fence` as 0035's parent. They are not imported into this release.

Before any of them is activated, they need a reviewed change, not an Alembic merge revision:

1. Set 0035's `down_revision` to `0039_billing_closure_guard`.
2. Update 0035's precondition. It currently requires 0033's exact guard (`_terminal.postcondition()`, digest
   `041170306e71…`). With 0039 installed, that check refuses, so a merge of the two heads would fail at 0035's
   first statement. It must require 0039's guard: `0039_billing_closure_guard.postcondition()`, digest
   `d2b4373b55f5…`. 0035's downgrade then returns to 0039.
3. Add `0035`–`0038` after 0039 in `commercial_catalog.TERMINAL_REVISIONS`, `restorecheck.REVISIONS` and the
   V1 head pins.

None of these steps is taken here. No 0035–0038 code, S4 or MFA is part of this release.

## 0d. Commercial corrections (Checkpoint B, after Checkpoint A `9388b74`)

Checkpoint A only unblocks the launch-schema gate; it certifies none of the corrections below. Each is its own local
commit on `release/launch-0034`. "Local" means run on Windows; PostgreSQL and Linux-only cases are collected here and
run only hosted.

| Id | Source files | Correction | Local tests | Hosted or staging |
| --- | --- | --- | --- | --- |
| B1 Checkout release | `candidate/kalillac_billing/service.py` (`_start_checkout`) | A newly created payable Checkout URL is released only after the dispatch authority is read again: a sign-out, revocation, quarantine or deletion request committed while Stripe ran refuses it. The session stays stored with its attempt (a `checkout_pending` obligation) and is served again only on a later request's own authority. | `test_billing_dispatch_authority.py` (revoked, quarantined, deletion requested during creation; served again only on its own authority) | `test_billing_dispatch_authority_postgres.py` (closure-wiring, required): revoke or quarantine committed during the Stripe call |
| B2 Closure identity | `service.py` (`_keep_checkout_customer`) | The attempt's customer snapshot is evidence too: an expired report without a customer keeps it as the account's customer; a report naming another customer, or a snapshot conflicting with the linked customer, refuses with nothing cleared, so closure refuses until reconciled. 0039 unchanged. A concurrency test that replaced a conflicting snapshot now expects it held. | `test_billing_closure.py` (6 cases), `test_billing_closure_account_wide.py` (3), `test_billing_concurrency.py` (held, and a fresh snapshot without a conflict) | Hosted commercial V2 |
| B3 Recovery qualification | `deploy/release/restore-handoff.sh`, `restore_binding.py` (new), `restorecheck.py` (`target_identity`, `--fence`), `candidate/tools/billing_reconcile_all.py`, `v1_security_transition.py` (`refence`) | No receipt line, revision grep, file age or exit code is authority. The handoff runs `restorecheck.py` live and judges every check line, the exact outcome and the target identity (cluster system identifier, database oid). The binding (point, target, database, revision, deployment, release) is recorded; a rerun continues only that binding. The live fence is read before rotation and before the rebind, and the target before startup. `billing_reconcile_all` reports held accounts as `pending` (7) or `escalated` (8) and unknown results as `outcome_unknown`; the handoff judges each account. A halt after this deployment's rebind fences S and P again (`refence` refuses any other latch, so restored verifiers are never erased). | `test_window_helpers.py` (judge: 14 tamperings, fence breaks, other targets, held reconciliations), `test_window_scripts.py` (no receipt trust, order, halt), `test_billing_closure.py` (13 hold classifications) | `test_v1_transition_postgres.py` (`refence`). **Staging:** the handoff itself on a recovery host |
| B4 Interrupted rebinding | `candidate/tools/v1_security_transition.py` (`_rebind_authorized`) | A rebind resumes only from a recorded intent with the same deployment, release, restore target and a salted PBKDF2 fingerprint of the S and P credential files, whose outcome may have committed (applied, resumed, failed and fenced again, or interrupted). Refused or rolled-back intents never authorize. No credential, password or verifier is recorded. | `test_v1_transition.py` (17: each binding, refused, rolled back, unbound intents, the salted fingerprint) | `test_v1_transition_postgres.py`: after a refence, restored passwords (both, or one file), substituted credentials, a changed release and a refused operation are refused; the same files redo it; the record holds no credential |
| B5 Recovery before payments | `deploy/release/profiles/C2-recovery`, `C3-billing` (renamed and reordered), `F1-files`, `reconfigure.sh` (`recovery_gate`, `verify_recovery_route`), `recovery_staging.py` (new) | Order C1 → C2 (recovery on, billing off) → C3 (billing). A profile with billing on must keep recovery on. Billing is turned on only with recovery already in force, a readiness record for this release and deployment (written only after the restarted process served the reset route), and the owner's attestation of the staging exercise for this commit. The route is probed again before and after the restart. The recovery behaviour itself is unchanged (verified email, one-time token, sessions ended, closed accounts refused). | `test_profiles.py` (order, billing never without recovery), `test_window_scripts.py` (the real gate: 4 passes, 10 refusals), `test_recovery_staging.py` (15: the full flow; a broken rule fails it) | **Staging:** `recovery_staging.py` against staging with the email provider (owner) |

Manifests: additions only (`manifest.py check`).

## 0e. Workflow and recovery corrections (after `69f11d5`)

Hosted run 47514528488 at `69f11d5` was rejected before any job started. The cause was `${{ runner.temp }}` in the
launch-schema job's `env`, where GitHub does not provide the runner context. So 0 jobs ran, using about 0 runner
minutes, and no evidence was produced. Each correction below is its own local commit; nothing was pushed.

| Id | Source files | Correction | Local tests | Hosted or staging |
| --- | --- | --- | --- | --- |
| W1 Workflow | `.github/workflows/launch-schema-rehearsal.yml`, `deploy/release/tests/test_workflow_contexts.py` (new) | The first step, before the checkout, sets `EVIDENCE` from `RUNNER_TEMP` through `GITHUB_ENV`. A failing unit test keeps its sanitized output and pytest's exit status. The outcome record falls back to `RUNNER_TEMP`. The limits are unchanged: job 30 minutes, rehearsal step 23, script 20. A guard checks every workflow's expression contexts against GitHub's availability table and catches the original defect. **It is not actionlint**, which is not installed here and was not run. | `test_workflow_contexts.py` (18: all 15 workflows, the defect, the launch workflow's order and limits) | actionlint in an approved environment before the next hosted run |
| R1 Target binding | `candidate/tools/v1_security_transition.py`, `candidate/tools/billing_reconcile_all.py`, `deploy/release/restore-handoff.sh`, `restorecheck.py` | `rebind` and `refence` require `--expect-target` (the qualified `target_identity`). The administrative connection's own cluster and database are read first. The reconciliation's `--expect-target` reads the application connection's target. Another target is refused before anything is recorded, read or changed. The handoff passes its qualified identity to all four. | `test_v1_transition.py` (another cluster or database, unidentifiable target, malformed identity), `test_billing_closure.py` (mismatch, unidentifiable, malformed; nothing sent to Stripe) | `test_v1_transition_postgres.py` (a substituted database of the cluster, another cluster or database named); `test_billing_closure_postgres.py` (the runtime login reads its target; another database refused); rehearsal step 7 (rebind on another database, another target; reconciliation on another target) |
| R2 Exhaustive reconciliation | `billing_reconcile_all.py` (`survey`), `restore_binding.py` (`reconciled --identity`) | The silent 1,000-account limit is gone. The tool reads pages of at most 500 accounts, keyed on account id, in one REPEATABLE READ snapshot on PostgreSQL. Each run ends with `enumeration: complete scanned=N total=N pages=P target=I`. A limit that leaves an account out is `incomplete`, exit 9. The judge refuses an incomplete enumeration or another target in either run, and refuses input over 64 MiB instead of reading part of it. The traffic fence stays on. | `test_billing_closure.py` (1,505 accounts, 1,205 reconciled over 4 pages; limits; every page boundary), `test_window_helpers.py` (1,500-account judgement; 13 incomplete-evidence refusals; no partial read) | Rehearsal step 7 (the dry run's complete enumeration through R) |
| R3 Interrupted rebinding | `v1_security_transition.py` (`_capture_credentials`, `refence`) | The S and P files are read once, through the protected handle. The installed credentials, the intent's fingerprint and the retry authorization all use those bytes. `refence` without `--apply` ends no session; it only counts them. With `--apply` it commits `NOLOGIN` first and then ends the sessions. | `test_v1_transition.py` (one read per file, a replaced file neither authorizes nor is installed, dry-run `refence` ends no session, sessions ended only after the commit) | `test_v1_transition_postgres.py` (a file replaced during the rebind and during a retry; files substituted before the check refused; a live S session kept by the dry run, ended by `--apply`) |
| R4 Recovery activation | `deploy/release/reconfigure.sh` (`verify_recovery_route <pid>`) | The probe sends the running process's own `KALILLAC_SITE_ORIGIN` (an exact https origin, else refused) and expects `400 invalid_or_expired_token`. A foreign Origin and no Origin must both still answer `403 origin_rejected`. The guard and the C1 → C2 → C3 order are unchanged. | `test_window_scripts.py` (the real function: passes; 7 refusals, including a removed guard and an unmounted route), `test_unsafe_request_guard.py` (the exact probe through the real guard and route) | **Staging:** C2 then C3 on a host (RS-1) |

Manifests: additions only (`manifest.py check`, digest `0b224bda`).

## 0f. V1 rebind diagnostics (after `d03865d`)

Hosted run 47550018784 at `d03865d` accepted the commercial catalog and qualified both restores. It then failed at
step 7: the dry-run `rebind` on the restored, activated 0039 database returned only
`the classifier refused the result (inconsistent_schema)`. That reason stands for about forty separate checks.

**Source inspection.** Every requirement was traced against the steps that lead to the rebind: the source setup,
`pg_dumpall --roles-only`, `pg_dump --schema=kalillac` / `pg_restore`, the fence, the R and A rotation and the rebind
itself. No requirement is conclusively broken by a correct restore, so no correction is made. The restore target
does differ from the source in two places, and the classifier permits both: the OS superuser owns the target
database, and PUBLIC keeps its default CONNECT. The probe role from the SET ROLE negative control is dropped before
the rebind. The cause therefore needs the hosted evidence below.

| Id | Source files | Change | Local tests |
| --- | --- | --- | --- |
| D1 Classifier diagnostics | `candidate/kalillac_accounts/v1_schema.py` | Every requirement has a fixed identifier, and compound ones are split into their parts. `classify()` keeps judging after the first unmet requirement and refuses with all of them in `V1SchemaRefused.details`. Those reads run after a savepoint, which is rolled back before the refusal. Accept and refuse decisions and refusal reasons are unchanged. `mismatches()` renders the details from the classifier's own vocabulary, and shows anything else as `unlisted`. | `tests/test_v1_schema_diagnostics.py` (new) |
| D2 Registration boundary | `candidate/kalillac_accounts/registration_startup.py` | `effective_privileges` names the check that refused (`RegistrationUnavailable.check`), for example `registration_not_login`. The exception class, its message and the control flow are unchanged. | same |
| D3 Restored or introduced | `candidate/tools/v1_security_transition.py` | Each refusal appends `mismatches=…`. A refused rebind rolls back to a savepoint taken before its own changes, then classifies the restored state again: `rebound=…` and `restored=…`. Anything in `restored` was already present after the restore; anything only in `rebound` was introduced by the rebind. The whole transaction is still rolled back. | same; `tests/test_v1_transition.py` still passes |
| D4 Stages | `deploy/release/tests/launch-schema-rehearsal.sh` | The `check` command records what the classifier finds before the backup, after the restore and after the rotation (`v1-stage-*.txt`). These records never gate the rehearsal. | `bash -n` only (the rehearsal runs hosted) |

Expected by design: on an active latch, the restored, fenced state lists `principals.service.login` and
`principals.operator.login`, and it lists `authority.registration_boundary.registration_not_login` while A is fenced.

## 0g. Restored IN-list checks (after `866e7fb`)

Hosted run 47585051942 at `866e7fb` recorded the classifier at each stage. Before the backup it named only the
fence (`registration_not_login`). After the restore, and still after the rotation and in the refused rebind's
restored state, it also named `catalog.account_outbox.constraints`,
`catalog.account_security_admission_aggregate.constraints` and `catalog.account_security_events.constraints`. The
rebound state named those three alone. So the restore introduced the inconsistency; the rebind added nothing.

**Cause.** These are exactly the three V1 tables with an IN-list check on a `character varying` column (`_among`).
The classifier pinned the rendering the migration produces, `(ARRAY['a'::character varying, …])::text[]`. pg_dump
writes that text, and when pg_restore's server parses it again it applies the explicit `::text[]` of an `ARRAY[…]`
to each element instead. The identical restriction (the same column compared as text with the same values, in the same
order) then renders as `ARRAY[('a'::character varying)::text, …]`, which the classifier refused. The commercial
catalog compares three checks built the same way (`any_check`: 0030's case kinds, 0034's escalation fence and the
audit actions). The rehearsal never read it after a restore, but the deploy preflight would refuse a restored
database the same way.

| Id | Source files | Change | Local tests |
| --- | --- | --- | --- |
| C1 V1 classifier | `candidate/kalillac_accounts/v1_schema.py` | An IN-list check's spec (`_in_list`) carries exactly two reviewed renderings: as built (`_among`, unchanged) and as restored (`_among_restored`), both derived from the reviewed values. The observed rendering must equal one of them, with the same flags and nothing else; any other check is unchanged (`_judge_constraints`, one requirement per table as before). | `tests/test_v1_schema_diagnostics.py`: both renderings pinned; as built, restored and mixed accepted; an added, altered, removed or reordered value, another column, a dropped or additional check, an unreviewed or half-converted rendering, `NOT VALID`, a weakened check, and unvalidated, deferrable or no-inherit flags each refused and named |
| C2 Commercial catalog | `candidate/kalillac_db/commercial_catalog.py` | `any_check_restored`, `any_checks` and `fence_checks`; the three exact comparisons (0030 kinds, including the before-0030 kinds that mean "absent", the 0034 fence and the audit actions) accept those two renderings only. No other requirement changes. | `tests/test_commercial_catalog_unit.py`: restored head (all three or any one) is `head`; restored before-0030 kinds still `absent`; for each check, an added, altered, removed or reordered value, an unreviewed rendering, `NOT VALID` and a dropped check are each refused and named |
| C3 Rehearsal | `deploy/release/tests/launch-schema-rehearsal.sh`, `deploy/release/tests/restored_constraints.py` (new) | Reads the six checks on the real databases: every one as built on the source (before the backup), and a reviewed rendering after the restore. Each line records which rendering matched, or a sanitized shape if neither did. On the restored database, negative controls run inside transactions that are always rolled back: an added, altered (a value no row holds) or reordered value, a dropped, unreviewed or unvalidated check must each be refused, and a check rebuilt as built must change nothing (V1: outbox and audit event checks; commercial: case kinds). The commercial catalog is checked on the restored database as in step 5: the migration login acting as the owner, given LOGIN for that check only, then its restored state verified back. Failures are reported after step 7. | helper: vocabulary, judgement and sanitized shape (`tests/test_v1_schema_diagnostics.py`); script: `bash -n` |

**Hypothesis until confirmed.** The restored rendering is derived from PostgreSQL's parser behaviour. The hosted
evidence showed only that the as-built rendering no longer matched, not the text. The next run's
`renderings-after-rotation.txt` records which rendering each check has.

## 0h. Consolidated commercial acceptance corrections (after `62c22813`)

**Hosted runs at `62c22813` (first attempts, preserved):**
* launch-schema 47587194873: **success** in 110 s. Steps 1 to 8 all completed, including every step 7 addition (the
  SET ROLE-only refusal, the interrupted rebind, the dry-run reconciliation and the customer reset). After the
  rotation, all six IN-list checks matched the reviewed `restored` rendering (three V1, three commercial), with
  `RENDERINGS_OK` and 28 negative controls `ok`. The commercial catalog read `head` on the restored database
  (`commercial-catalog-restored.txt`). This closes LS-1 to LS-3.
* deploy-tooling 47587954686: 201 passed, 2 failed (H, M).
* commercial V2 47587973905: B, C, D, E, I, J, K and L failed; F timed out. G was a source-trust refusal.

Each correction below is its own local commit. Its "local evidence" ran on this machine; a case marked *hosted* runs
only on PostgreSQL or real systemd and has been collected, not run.

| Id | Finding | Correction | Local evidence |
| --- | --- | --- | --- |
| RH-2 | After a failure, `restore-handoff.sh` said the service was stopped and fenced without checking. | The halt fences the edge first and stops the unit, escalating to SIGKILL. It stops transient units, refences S/P through the V1 tool, and sets NOLOGIN on the login roles with their sessions ended. Each step is time-bounded and its failure is recorded. It then verifies seven conditions: edge fence, service stopped, transient units ended, no `SVC_USER` process, database fence, S/P fenced with zero logins, and zero login-role sessions. `RESTORE_HANDOFF_HALTED` is printed only when every condition holds. Otherwise `RESTORE_HANDOFF_HALTED_UNVERIFIED` names what was not established, the unit is disabled, and a mode-600 marker makes every rerun's preflight refuse until an operator intervenes. The tool's `refence` now polls until logins and sessions reach 0 and otherwise fails (`refence_unverified`). | `test_window_scripts.py`: 3 verified and 19 unverified cases (each partial failure, plus complete failure); `test_v1_transition.py` |
| A | The diagnostic savepoint broke the classifier's SET/SELECT-only contract. | The savepoint is removed. Classification issues only SET and SELECT; mismatch reporting and fail-closed behaviour are unchanged. | `test_v1_schema_diagnostics.py` |
| B | Test fixtures granted 0032's privileges, not the head's. | The fixtures grant exactly 0032's plus 0034's column grants (`head_column_grants`). | `test_owner_admin.py` (*hosted*: 11 cases) |
| C | `text \|\| "char"` was ambiguous. | `tgenabled::text`. | *hosted* (2 cases) |
| D | Closure guard expectation | A3's refusal codes are expected (`customer_listing_unavailable` / `provider_unavailable`). The refusal and its financial protection are unchanged. | *hosted* |
| E | The repair fingerprint expected less than 0039. | Expects `catalog.COMPLETE` and `c0030=complete`. | *hosted* |
| F | governed-static timed out at its internal 8-minute deadline. | The internal deadline is 25 minutes (rerun 5), inside the unchanged 80-minute job. The 71 identities are unchanged and no production timeout changed. | actionlint 1.7.12 |
| G | Source trust refused the collector's finance import. | The collector may import exactly `kalillac_finance.limits.load_limits`, and the imports of `limits.py`, `money.py` and `scopes.py` are pinned. | `test_financial_pricing.py` |
| H | The wrong-name control used a file the unit never loads, so it was refused for having no entry. | The unit loads that file as `kalillac_db_password_other` (confirmed typed). The control requires the name refusal itself. The probe is unchanged. | *hosted* (real systemd) |
| I | The repair failed with ProgrammingError. | Cause: psycopg parsed the `%` of `%ROWTYPE` as a placeholder, client-side (no SQLSTATE), in `replace_closure_guard_body`. The DDL is now sent with `no_parameters`. Every step is tagged, and an unexpected failure prints only its class, step and SQLSTATE. | `test_commercial_catalog_unit.py` |
| J | A stalled provider returned `provider_unavailable`, and a teardown error followed. | **Production defect.** A subscription change holds its gate connection while the dispatch boundary takes a second, and a closure refresh does the same. With a 3-connection pool, three stalled changes waited for each other until the pool timeout refused one. `service.two_connection_slot` admits at most capacity − 1 such operations per engine. Beyond that, an operation is refused before it takes a connection (busy; nothing sent). No deadline, pool size or timeout changed. Teardown: the account had no entitlement, so the webhook's seat (INSERT) waited for the held row before reading Stripe. The test seats it first, waits for the Stripe read, and joins its thread on every path. | `test_billing_elapsed_bounds.py` (admission, release, per engine, unbounded and SQLite); billing unit suites (789) |
| K | Closure with no result | Under A3, an unreachable Stripe never closes an account. The test expects `provider_unavailable` with no result, `billing_unavailable`, nothing requested and the session kept. Refusal still holds while obligations are unresolved. | *hosted* |
| L | Rollback digest mismatch | **Projection defect, not a mutation.** 0034's two `account_billing` columns were missing from the projection. All later-added columns are listed (0030, 0031, 0034). Each must be NULL before the rollback, the removed columns must be exactly those, every other column of every row must be unchanged, and a mismatch names the tables. | *hosted* |
| M | The pending-reload control was accepted. | An idle unit is unloaded after daemon-reload, and `LoadUnit` re-reads it from disk: no reload is pending, and the configuration read is the file. That state is safe. The control now keeps the unit running (loaded), records the typed `NeedDaemonReload` (`need-daemon-reload.txt`), requires `b true`, then requires the refusal. Every probe refusal is kept (`credential-probe-refusals.txt`). The probe also asks again after reading the sources. | `test_credential_probe.py` (45) |

The manifest digest is now `42c59bb53cbaada5bd701047bc1f492d0391ce2091675056d4a8305126686463`; the only additions are
identities, none removed.

## 0i. Hosted V1 + V2 at `40b30cd9` and the three test corrections

All five runs were pushes of `40b30cd9`, first attempt only, with no rerun. Runner time was 105 billed minutes; the
evidence is kept outside the repository, with a sha256 record.

| Run | Workflow | Result |
| --- | --- | --- |
| 47596448557 | ops-monitoring | success: 441/441 and 18/18 pinned identities |
| 47596454381 | disaster-recovery | success: 14 tests, plus rehearsal receipts at 0039 |
| 47596461875 | launch-schema | success: steps 1 to 8 completed; 6 restored renderings matched; 28 controls `ok`; catalog `head` after the restore |
| 47596442999 | deploy-tooling | failure: 204/205 real-systemd checks (H and M refusals passed, `NeedDaemonReload=b true`); shellcheck passed; 550/550 unit tests passed (RH-2: 25 halt cases); preflight passed |
| 47596468187 | commercial V2 | failure: 15 jobs ran, 23/24 suites accepted (11,059 cases, 0 skips, governed-static 71/71); admin-privileges 11/13 |

Every A to M correction passed hosted. The three failures were in tests; each refused an unsafe state that the
product also refuses:

| Test | Cause (established) | Correction |
| --- | --- | --- |
| disposable-systemd: "the unit loads the second file under another name (typed)" | The check compared the probe's entries in one fixed order. systemd lists a unit's credentials in its own order. | `loads_exactly`: exactly these name:path entries, each once, in any order. Missing, duplicate, unexpected and re-pathed entries all fail. The output and status are kept (`load-credentials-two-names.txt`). The probe is unchanged. |
| `test_support_and_administration_under_the_final_grants` | The fake gateway listed only subscriptions, so A3's customer-wide reading refused the closure (`customer_listing_unsupported`; reproduced in-process). `StripeGateway` implements all four listings. | The fake lists the customer's open sessions, invoices and PaymentIntents (none). The assertions are unchanged. |
| `test_an_executable_dblink_is_refused` | dblink 1.2 (PostgreSQL 16) installs `dblink_connect_u` SECURITY DEFINER, revoked from PUBLIC. The test's re-grant of every routine included it, so the SECURITY DEFINER routine rule refused before the connections rule. | The re-grant restores the installed privileges, and the connections refusal is asserted as before. Granting `dblink_connect_u` to PUBLIC is now also asserted refused. |

B had stopped both admin tests at their grants before. Test identities and the manifest digest are unchanged.

## 0j. V3 at `38d9b844` and the test-only corrections

V1 and V2 were accepted at `38d9b844` (tag `accepted-v1v2-38d9b844`). All eight V3 runs were pushes of `38d9b844`,
first attempt only, with no rerun. They used 138.1 actual and 142 billed runner-minutes. The evidence is kept outside the
repository, with a sha256 record.

| Run | Workflow | Result |
| --- | --- | --- |
| 47607693091 | safety-helpfulness | success: 820/820 passed, 0 skipped; 158 controls |
| 47607721131 | encryption-foundation | success: 618/618, no skips |
| 47607715461 | encryption-s2 | success: 290 + 220 + 23 + 23 cases, 0 skipped; boundary: 0 violations in 211 runtime files |
| 47607727834 | encryption-s3 | success: 207/207 against the pinned list; 98/98 controls detected |
| 47607734803 | spaces | success: 1274/1274 |
| 47607684932 | code-structure | failure: 2610 collected (as expected), 1 failed; the steps after the focused suite were skipped |
| 47607709517 | file-generation | failure: 1349 passed, 4 failed |
| 47607700897 | subscription-foundation | failure: every test that ran passed; both jobs stopped at stale exact counts (1819 ran against 1803 pinned, 193 against 192), so 12 later steps were skipped |

The causes were all in tests. The corrections change tests and workflows only:

| Workflow | Cause | Correction |
| --- | --- | --- |
| code-structure | `kalillac[.]com` had no boundary and matched PostgreSQL routines of schema `kalillac` (`kalillac.commercial_billing_closure_guard()`, `kalillac.commercial_change_spending_hold(...)`). | `FORMER_DOMAIN` matches the domain only where no letter, digit, `_` or `-` follows it. It has 17 genuine-reference controls (URLs, subdomains, ports, mail, punctuation, quotes, upper case) and 11 identifier controls. The three reviewed DOMAIN-MIGRATION sentences are still the only matches. |
| file-generation | The files-flag checks sliced the application text up to `/api/health`. Since `7880d597`, `/api/plan` imports `kalillac_files` behind `_file_chat_handoff`, which only the files block sets. The package checks also read comments and docstrings as references. | `tests/files_flag_isolation.py` reads the syntax tree. A reference is allowed only in the files-enabled block (not its `else`, and not the disabled `not in` block) or behind the module's own `_file_chat_handoff`, which must be bound once to None and set only in that block, with no function rebinding it. 11 controls show it refusing every way around the flag. Packages are refused any import, or any code string naming `kalillac_files`; 6 controls. With files disabled, `GET /api/plan` reports no files, loads nothing of `kalillac_files`, and `/api/files` paths return 404 (new test). |
| file-generation | The ledger of `test_space_file_recovery` was a separate database with no users. Since `d96edf8` (0031), `finance_reservations.account_id` references `kalillac.users`, so a signed-in reservation failed its foreign key (`PROVIDER_CEILING_DATABASE_FAILED IntegrityError`, then 502; reproduced). | The ledger database holds the Space world's accounts. Foreign keys stay enforced, and both reservations are now asserted charged to the signed-in account. |
| subscription-foundation | The exact counts were pinned at `6fbbcc37` and never updated. | Reconciled by collection at `6fbbcc37` (it reproduces every pinned count) and at the correction, identity by identity. The new counts are 1803 -> 1819, Slice 3 983 -> 1083 (+100 unsafe-request-guard cases), V1-02A 192 -> 193, and V1-02D 877 -> 973 (+96). The other counts are unchanged; the Linux-only files are unchanged since `6fbbcc37`. |

Every step after a job's setup now runs even when an earlier count gate fails, and the job still fails, so one
gate cannot hide other suites. These are `if: !cancelled() && <setup step> succeeded` conditions on the
subscription-foundation `suites` (after install) and `billing-postgres` (after the migrations) jobs, on code-structure
(after the browser check, which follows the site build) and on the file-generation gate. Exact counts remain;
no minimum-count checks were introduced.

The suites job removed no test without a reviewed successor. Random parameter ids (generated UUIDs and passwords)
regenerate at every collection, and two transition refusal cases were renamed by their expected message. The 9
removed tests belong to behaviour that the commercial corrections changed:

| Removed (at `6fbbcc37`) | Commit | Successor |
| --- | --- | --- |
| `test_billing.py::test_scheduled_cancellation_is_paid_only_through_period_plus_grace` | `1d0e118` | `test_scheduled_cancellation_is_paid_only_through_period_end` |
| `test_billing_reconciliation.py::test_billing_row_without_subscription_or_session_is_nothing_to_reconcile` | `1d0e118` | `test_billing_row_with_only_an_unknown_checkout_attempt_is_escalated_not_cleared` |
| `test_billing_concurrency.py::test_reconciliation_locks_before_fetching_stripe_truth` | `df002dd` | `test_reconciliation_takes_the_gate_before_stripe_and_the_account_row_only_at_commit` |
| `test_billing_reconciliation.py::test_reconcile_locks_the_account_before_reading_or_calling_stripe` | `df002dd` | `test_reconcile_takes_the_gate_before_reading_or_calling_stripe_and_the_row_lock_after` |
| `test_billing_reconciliation.py::test_limits_precede_the_lock_and_the_lock_precedes_reads_stripe_and_writes` | `df002dd` | `test_limits_and_the_gate_precede_reads_and_stripe_and_the_row_lock_follows_stripe` |
| `test_billing_reconciliation.py::test_a_database_timeout_on_the_lock_is_busy_before_any_read_or_stripe_call[lock-timeout, statement-timeout]` | `df002dd` | `..._on_the_gate_is_busy_before_any_read_or_stripe_call[both]`, plus `..._on_the_account_row_at_commit_is_busy_and_keeps_nothing[both]` |
| `test_billing_reconcile_tool.py::test_a_database_timeout_is_reconciliation_busy[lock-lock-timeout, lock-statement-timeout]` | `df002dd` | `[gate-*]` and `[account-row-at-commit-*]` |

**Hosted at the corrected candidate `d0ff3dad`** (local tag `v3-corrections-d0ff3dad`). The owner authorized
these three runs only. Each was one push of the exact commit, on its first attempt, with no rerun, and all met G1:

| Run | Workflow | Result | Runner minutes (limit) |
| --- | --- | --- | --- |
| 47614621120 | code-structure | success: 2638 = 2609 passed + 29 allowed skips; 46/46 and 2/2 contract gates; all 20 steps ran | 55.85 (90) |
| 47614627759 | file-generation | success: 1371/1371, 0 skipped | 6.17 (15) |
| 47614634421 | subscription-foundation | success: every exact gate (1819, 113, 1083, 53, 96, 193, 117, 154, 973, 66, 27, 16), 0 skipped; all 45 steps ran | 28.04 (75) |

That is 90.0 runner-minutes actual and 92 billed (limit 180). The evidence and its sha256 record are kept outside
the repository. V3 is therefore green at `d0ff3dad`, with the five V3 workflows green at `38d9b844` and these
three at its test-only correction. This is not acceptance of a later integrated candidate, which needs the full G1
at its own SHA.

## 0k. Commercial operational readiness (operations checkpoint after `d0ff3dad`)

This checkpoint is on `ops/commercial-readiness-20261206`, branched from the frozen verification candidate
`d0ff3dad`. It changes tooling, tests, templates, workflows and documents only, and no application code. Nothing
contacted Stripe, an email provider, a staging server or production. The candidate's hosted evidence (§0j) is
evidence for `d0ff3dad` only. It does not cover this checkpoint.

| Area | Change | Local verification | Still needed |
| --- | --- | --- | --- |
| Stripe probes (C0.2) | `candidate/tools/stripe_probes.py`: P1a–c, P2a–d, P3, P5a–b and the A3 listings P6a–d (subscriptions, open Checkout Sessions, invoices, PaymentIntents, each paged). Positive test-mode identification before anything is sent: a `sk_test_` key from a file only, `--expect-mode test`, `--i-am-authorized`, and the first answer must be `livemode:false`. Any live object stops the run. It refuses under CI. The evidence holds no key, id or body. `ci/commercial/stripe_probes.md` | `tests/test_stripe_probes.py` and `test_stripe_webhook_check.py`: 96 passed, 1 skipped (POSIX file mode), also with CI markers set | The owner's test key and authorization, then the run (C0.2) |
| Webhook verification | `candidate/tools/stripe_webhook_check.py`. W1–W4: the route refuses a missing signature, a wrong secret, a stale timestamp and live mode. W5: a correct test-mode event is accepted as `ignored`. W6: two signatures, as during rotation. Checked against the application's real billing route in process. W7 (duplicate delivery and reconciliation) is a recorded manual procedure | as above | Staging endpoint |
| Production Stripe secrets | Systemd credentials only. `profiles/C3-billing.env.template` names neither secret. With billing on, `reconfigure.sh` (`stripe_credentials_ready`) requires `LoadCredential=stripe_secret_key:` and `stripe_webhook_secret:` exactly once each, as root-only regular files, and neither name in any environment file. It never reads them | `deploy/release/tests/test_stripe_credentials.py`: 12 passed, 1 skipped (symbolic links on Windows) | Hosted deploy-tooling |
| Stripe documents | `docs/STRIPE_TEST_MODE_SETUP.md`: head `0039`, C1 → C2 → C3 with billing in C3, one secret location per environment, probe and webhook commands, and §5 webhook-secret rotation (owner-authorized). Its pointer is in `INCIDENT_RESPONSE.md` | n/a | Rotation rehearsed on staging |
| Staging environment kind | `lib.sh`: `ENVIRONMENT_KIND=staging`, through `KALILLAC_DEPLOY_ENV` only (`staging_environment_ok`). It requires its own server (production's unit `not-found`), service, database, deployment, origin, files, credentials, recovery keys and signers. Every production safeguard is required (`strict_environment`: traffic fence, process isolation, verified encryption) | `test_staging_environment.py`: 38 passed. The deploy-tooling unit suites (11 files): 502 passed, 3 skipped | Hosted deploy-tooling |
| Real-server rehearsal | `deploy/release/STAGING_REHEARSAL.md` covers G4, RH-1 and RS-1. Every forced failure comes from a real condition (an unfenced session, a killed migration unit, a crash during verification), with independent confirmation of the fence. It includes a restore through `restore-handoff.sh` with a verified halt, then completion, real password recovery and recovery of a restored customer. `recovery_staging.py` can pass Cloudflare Access with a service token, sent but never printed | `test_recovery_staging.py`: 19 passed (it was in no workflow; now in deploy-tooling) | Owner: server, authorizations; operator run; Codex reviews the logs |
| Owner dashboard | `deploy/admin/`: a service template (its own user, loopback only, the database URL as a credential, the application's directories inaccessible), an environment template and README (login, grants, private access through an SSH tunnel, token rotation). `docs/OWNER_DASHBOARD_ACCEPTANCE.md` covers finance, customers and subscriptions, spending controls, support and health, and separates Stripe's actual collections (not stored by the dashboard), projected revenue (an estimate) and estimated provider costs (the ledger, from configured prices) | n/a | ADM-1, ADM-2; acceptance on staging |
| External API ceilings | `deploy/staging/settings.env.template`: `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true` with the four account ceilings. `candidate/FINANCIAL_SAFEGUARDS.md`: the obsolete 0016 / `54e38ecf` drop-in activation is replaced by the C1 profile, which stays fail-closed | `test_staging_files`, `test_staging_preflight`, `test_ops_access_boundaries`: pass (the Linux-only cases run hosted) | The owner's ceiling amounts |
| Email | `candidate/EMAIL_DELIVERY.md`: the Resend domain, a sending-only key per environment, settings and the RS-1 exercise. `candidate/ACCOUNT_RECOVERY.md`: the in-memory throttles match production's topology (one process; `--workers 1` is enforced by the release tooling's argument check). `OPERATIONS_MONITORING.md` defines OPS-13 | n/a | EMAIL-1 (domain and sender), EMAIL-2 (DMARC), EMAIL-3 (bounce and complaint policy) |
| Workflow | `deploy-tooling-verification.yml` adds the three release-tooling tests above and a `stripe-verification-tools` job | actionlint 1.7.12 clean | One authorized hosted run |

Recorded and not changed here (engineering follow-ups, none blocks the procedures; the first, third and fifth are
corrected in §0l):
* the dashboard calls the ledger "authoritative" for provider cost, although it is an estimate from configured
  prices;
* the revenue estimate applies one monthly price to every active subscription;
* the application has no start-up refusal of a second worker (only the release tooling and `check.sh` catch one);
* the admin server is stopped by the windows only when it is listed in `WRITER_UNITS` and `BACKUP_QUIET_UNITS`
  and its login in `DB_FENCE_ROLES` (D-8). Otherwise its session makes them refuse;
* the Resend key reaches the service as an environment variable (C2), not as a systemd credential.

## 0l. Staging readiness corrections (after `1d480134`)

Same branch, the same limits as §0k: tooling, tests, workflows and documents, with no change to the application's
request handling, AI behaviour or authentication. Nothing contacted Stripe, Cloudflare, an email provider, a
staging server or production. The successor checkpoint and its hosted results are recorded at the end of this
section.

| Item | Correction | Commit |
| --- | --- | --- |
| 1. Staging edge | Every edge probe (`verify_public`, the fence proof) goes through `edge_get`: HTTPS only, `--max-redirs 0`, and on staging the Cloudflare Access service token from `EDGE_ACCESS_CREDENTIAL`, a root-only two-line header file passed as `curl -H @file` (never on a command line, in the environment, a log or evidence). Staging requires it; production refuses it, so there is no public bypass. A redirect (the Access login) fails the check and is never followed; `verify_public` requires 200. `recovery_staging.py` reads the same file through `--access-credential`, refuses the former environment variables and refuses every 3xx. **The fence is proven on the real proxy path**: `traffic_fence_proven` requires a request through the public path to answer an edge 5xx while the reject rule's own nft counter rises, and (when the service runs) a local answer before and after. An installed rule or a stopped service is not proof. `window.sh`, `reconfigure.sh`, `restore-handoff.sh` and `backup-window.sh` require it before lifting the fence; the restore halt records `edge_fence verified` only on that proof | `99c1371`, `a9d93e2` |
| 2. Recovery rehearsal | Staging accepts the name deploy/recovery creates, `kalillac_dr_<16 hex>`, only with `RECOVERY_TARGET` (under the staging files) whose identity file registers exactly that database, device and inode (`restore_binding.py target`), and `RECOVERY_FILES_ROOT`. Every other name is refused as before; production refuses a staging recovery target. `restore-handoff.sh` binds the database and FileStore to one point: its preflight requires the receipt to be this point's complete restore into this target and the served FileStore to hold exactly the entries and bytes of `restore/files` (`restore_binding.py restored`); after the start, the process must use that very copy (device:inode). `STAGING_REHEARSAL.md` §5–§6: D's Checkout is expired and reconciled before the positive point; the intended startup failure is deterministic (the service left on the lost system's FileStore), giving `RESTORE_HANDOFF_HALTED in phase started` with the fence verified, then completion; a payable Checkout at a later point P2 (target T2) is the separate financial refusal control and must halt `in phase reconciliation` | `0c89f42` |
| 3. Stripe credentials | `credential_probe.py stripe-unit` reads the effective unit: each secret from exactly one typed `LoadCredential=` with an absolute path; no `LoadCredentialEncrypted=`, `SetCredential*=` or `ImportCredential=` for either name; no fallback in `Environment=`, `PassEnvironment=` or any line of any `EnvironmentFile=` in any spelling. `reconfigure.sh` requires the typed view to name the same files it found. `stripe-process`, after the restart and before the billing authority is recorded and the fence lifted: the process is in the unit's cgroup, has no fallback in its environment, uses systemd's credential directory, runs `KALILLAC_STRIPE_MODE` and a key of the expected mode (staging test, production live), and the mounted copies equal their sources (digests, never printed). Staging requires positive test-mode confirmation: `stripe_probes.py` evidence (`test_mode_identified`, a domain-separated key fingerprint) root-only at `$ROLLBACK_PARENT/stripe-test-mode.json`, matched against the mounted key. Webhook rotation: `stripe_webhook_check.py --retired-secret-file`; W8 signs with the retired secret only and must be refused; `ROTATION: VERIFIED` requires W5 and W6 to accept the replacement and W8 to refuse the retired secret. The disposable systemd job exercises stripe-unit and stripe-process on real units with placeholder files | `9c9ae6a` |
| 4. files_flag_isolation | The guard is recognized only by the application's enabled-value semantics: `os.getenv("KALILLAC_FILES_ENABLED", "").strip().lower()` tested with `in` against the literal `{"1", "true", "yes", "on"}`. 12 refusal controls (disabled values, the empty default added, `not in`, without strip or lower, another variable, a non-literal set). The file-generation gate is 1383 | `ec230e8` |
| 5. Operations | `/revenue` reports `authoritative.provider_cost = "provider_invoices"` (revenue: the Stripe Dashboard) and `estimated_from` (the ledger at configured prices; active subscriptions times the configured price); the dashboard header and documents say the same. Single worker: `load_all_conf` requires `PROCESS_ARGV` to carry exactly `--workers 1` and no other worker or reload setting, and refuses `UVICORN_*` and `WEB_CONCURRENCY` in the launcher's environment (the application itself still has no start-up refusal; a hand edit between tool runs is the remaining gap, `ACCOUNT_RECOVERY.md`). Resend: `credential_probe.py env-secret`, required by `reconfigure.sh` for every profile with recovery on in strict environments, refuses the key in `Environment=` or `PassEnvironment=` and requires every `EnvironmentFile=` naming it to be a root-owned 600/400 regular file (`EMAIL_DELIVERY.md`). Authentication is unchanged | `99c1371`, `00b32a9` |
| 6. Workflows | deploy-tooling capped at 40 runner-minutes (18 + 12 + 10, from the measured `40b30cd9` durations) and runs `test_edge_fence.py` and `test_recovery_target.py`; file-generation stays at 15. actionlint 1.7.12 clean; `verify/deploy-tooling/**` and `verify/file-generation/**` each trigger only their own workflow | `acb9342` |

Local verification (Windows, lightweight): `deploy/release/tests` 713 passed, 20 skipped (POSIX-only cases), and
`test_volumecheck.py` cannot run here (its fixture directory `253:1` is not a valid Windows name; the file is
unchanged since `d0ff3dad` and runs hosted); the Stripe tool tests 101 passed, 1 skipped; `test_file_worker.py` 65
passed, 1 skipped; `bash -n` clean on every release script; the commercial manifest digest unchanged
(`42c59bb5…6686463`).

**Hosted at the successor checkpoint `cd388a4b`** (local tag `staging-corrections-cd388a4b`). Each workflow ran once,
from a push of the exact commit to its own `verify/<workflow>/launch-cd388a4b` branch, on its first attempt, with
no rerun. Together they used 15.17 actual and 18 billed runner-minutes (cap 55). The evidence and its sha256 record
are kept outside the repository.

| Run | Workflow | Result | Runner minutes (cap) |
| --- | --- | --- | --- |
| 47624471938 | file-generation | success, G1 met: 1383/1383, 0 skipped; all 10 steps ran | 6.47 (15) |
| 47624468965 | deploy-tooling | failure. disposable-systemd passed on real systemd (219/219 and 17/17, including the new Stripe and Resend unit checks). preflight: 730 passed, 7 failed. stripe-verification-tools: 101 passed, 1 failed | 8.70 (40) |

All 8 failures were POSIX-only tests (skipped on Windows), and in each the product refused correctly. The
confirmation and Resend EnvironmentFile checks require owner uid 0, and the runner is not root. The §0k probe test
wrote the key 0644, which the tool refuses. The correction (`fcbd05e`) changes tests only, plus
`credential_probe.ROOT_UID` (still 0) so that the tests can name the owner. It adds refusal controls for another
owner and for a group- or world-readable confirmation.

**Deploy-tooling acceptance at the corrected candidate `3e5231abfba3c4a5e717b236374fb868af83d216`.** The owner
authorized one run (cap 40). Run 47625491327 was a push of the exact commit to `verify/deploy-tooling/launch-3e5231a8`
on its first attempt, with no rerun, and it was the only run for that commit. It succeeded, with G1 met, in 8.10
actual and 9 billed runner-minutes:
* disposable-systemd: 219/219 and 17/17 on real systemd, in 6.52 minutes. This includes the Stripe and Resend unit
  checks and no secret value in any output.
* preflight: 742 passed, 0 skipped, in 0.97 minutes. These are the 730, the 7 corrected and 5 new ownership and mode
  controls.
* stripe-verification-tools: 102 passed, 0 skipped, in 0.62 minutes.

Preflight before the push:
* `ROOT_UID` is a literal 0 that production cannot override: every call is `python -I -B credential_probe.py`.
* No file-generation implementation or verification change since `cd388a4b`.
* The trigger and caps are unchanged, the manifest digest is unchanged, and the secret and private-data scan was
  clean.

file-generation (green at `cd388a4b`) and the other workflows were not repeated. The evidence is kept outside the
repository with a sha256 record.

## 1. What was integrated

| Commit | What | Notes |
| --- | --- | --- |
| `6ed3816` | Merge of the DR checkpoint `0255f64` (`deploy/recovery`) | Clean |
| `9f451d8` | Merge of operational monitoring `645698d` | Clean. Adds the inert `kalillac_ops.integration.install` hook (8 lines) to `app_fastapi_candidate.py` |
| `88853a7` | `docs/launch-patches/ops-645698d-F1-F2-F3.patch` applied | Ops runs as its own user; recovery outcomes need evidence; alert delivery outbox |
| `6524435` | Merge of the customer FAQ `6d1e58e` | Clean against the release. It touches `site/` and a `frontend/index.html` footer link. N1 keeps the live web root (`WEBROOT_POLICY=unchanged`), so the FAQ is served when the website workstream ships. It still conflicts with the redesign head `4769f3b` (`site/src/App.tsx`, `candidate/tests/test_public_identity.py`): the redesign owner resolves that. |
| `1a4812c` | N1 regenerated; configuration profiles C1 and C2 with `reconfigure.sh` | `APP_BLOB 44eda9c6…` |
| `b0c0141` | Owner dashboard; scheduled verified backups; encryption monitoring; rehearsal gate; release-safety fixes | This document, §3–§5 |

**Not integrated: PR #40 `1588d2e`.** It is a local Windows/WSL upgrade and cold-backup tool for the staging
install at schema 0025/0026 (`deploy/local`). It does not touch production, the release tooling or the
application. It is not release-relevant.

**Protected areas.** No change to AI prompts, model selection, reasoning, response generation, formatting,
streaming, retries, context construction, search, tools or website generation. Since the commercial base
`9a29737`, the only runtime changes outside `kalillac_admin`, `kalillac_ops` and tools are:
* the B-1/B-2 billing transaction bounds (`daf9c1c`);
* the monitoring merge (`kalillac_db/engine.py` pool metrics, the inert app hook);
* ops package 6 (`kalillac_server.py`, not used by N1's launcher).

The redesign workspace, port 8060, the recovered preview and every encryption checkpoint are untouched.

**Release contents** (present and behind their flags): accounts and V1 account security, subscriptions and Stripe
billing (`kalillac_billing`), financial safeguards and the spending hold (`kalillac_finance`), usage metering and
enforcement, Spaces, file management, and document, spreadsheet and presentation generation
(`kalillac_files`: docx, xlsx, pptx and decks), support requests, owner administration, monitoring and
disaster recovery. `kalillac_files`, `kalillac_spaces` and `kalillac_accounts` are unchanged since `9a29737`.

**Activation path.** N1 is a dormant migration release (every new flag off). Then C1 turns on accounts with the
V1 latch transition, Spaces, usage, support and safeguards, with billing still off. C2 turns on customer account
recovery, still without billing. C3 turns on billing after the Stripe verification, with Stripe's secrets loaded as
systemd credentials only. All three go through `reconfigure.sh`, which has automatic rollback. The file assistant (F1) is a separate,
owner-supervised profile and not part of the launch (§0, row 5).

## 2. Integration defects found and fixed in `b0c0141` (earlier; see §0 for the audit corrections)

1. **`window.sh` could never accept a recovery point.** It ran `recovery.py inspect` as root, and the DR tool
   refuses root (`root_execution_refused`) and any collection not private to its user. It now runs as
   `RECOVERY_OS_USER`, the collection's owner (checked by `recovery_user_ok`).
2. **The operator package was incomplete.** `package.sh` shipped neither `window.sh` nor `reconfigure.sh`, nor the
   helpers they call (`volumecheck.py`, `recoverycheck.py`, `restorecheck.py`, `provision_roles.py`). Now it
   ships every script, every helper they call and the profile templates; a test pins the list.

## 3. Owner dashboard readiness (Package 2)

`docs/OWNER_DASHBOARD.md`, `docs/OWNER_ADMIN_API.md`.
* **Where.** `/admin/dashboard` on the private admin server (`127.0.0.1:8070`, reached through an SSH tunnel).
  The files are static and hold no data. The CSP is strict. Tokens stay in page memory only, and values are
  rendered as text.
* **Panels.** Revenue, provider cost and estimated margin (new `GET /admin/v1/revenue`, labelled an estimate:
  Stripe is authoritative for revenue, the ledger for cost). Customers, subscriptions and usage. Financial
  limits, ledger and latches. The emergency spending hold (pause and resume, confirmed, audited,
  revision-checked). Anomalies, billing cases and support requests. Health, incidents, backups, recovery
  readiness, encryption at rest and release (new `GET /admin/v1/operations/{name}`, through the loopback ops API
  with the ops token the owner types). One-account lookup.
* **Least privilege.** The admin login is unchanged: it cannot read conversations, messages, Spaces, uploads or
  instructions. Tests check the source, the dashboard files and the SQL executed. No password, secret, key or
  token is shown. The admin server stores no ops token.
* **Owner settings:**
  * `KALILLAC_ADMIN_PLAN_PRICE_USD` (the list price for the estimate);
  * `KALILLAC_ADMIN_OPS_URL=http://127.0.0.1:8071`.
* **Ready:** yes, subject to hosted verification. The tests are in `test_owner_admin.py` and
  `test_owner_business.py`; the latter passes 26/26 locally (the former needs FastAPI, which this machine
  lacks).

## 4. Operational automation readiness (Package 3)

| Requirement | Mechanism | State |
| --- | --- | --- |
| Scheduled encrypted backups | `deploy/release/backup-window.sh` with `deploy/ops/kalillac-backup.{service,timer}.template` (daily 04:30 UTC, proposed). Writer fence, read-only FileStore mount, DR point (age-encrypted, signed) as `RECOVERY_OS_USER`, service restored and verified by content | Built. Static tests 26/26 locally. Needs the staging rehearsal under real systemd, and the owner decisions in the table below. |
| Backup verification | `recovery.py inspect --identity --custody` (decrypts every artifact, checks key versions), attested with `BACKUP_ATTESTATION_KEY` | Built |
| No false success | `BACKUP_VERIFIED` is printed only after `ops_record_recovery.py` accepted both outcomes. The recorder itself checks the point's producer signature, its `COMPLETE` marker and the attestation (F-2). Every failure records a failure (an empty one counts as `interrupted`). | Built and tested |
| Backup failure alerts | `backup_failed`, `backup_verified_missing`, `backup_age_excessive`, `recovery_rehearsal_failed`, `recovery_rehearsal_overdue` | Existing; fed by the window |
| Availability monitoring | `ops-check` every minute: `app_unavailable`, `database_unavailable`, `error_rate_elevated`, storage capacity | Existing (ops units) |
| Financial safeguard monitoring | `financial_safeguard_failure`, `spending_hold_active`, `provider_cost_anomaly`, `billing_reconciliation_failure` | Existing |
| Encryption at rest | New `encryption` component (`volumecheck.py` evidence only) and `/ops/v1/encryption`; alerts `storage_not_encrypted` (critical) and `storage_encryption_unverifiable` | Built. `test_ops_encryption_at_rest.py` passes 21/21 locally (plus 1 Linux-only test). |
| Incident alerts | Alert rules into the outbox, then `ops-forward`; `KALILLAC_OPS_DELIVERY=none` | SMTP and webhook are prepared, off; no provider has been selected and nothing has been sent |

**Owner decisions:**
* the backup schedule and its downtime (expect one to three minutes; measure it in the rehearsal);
* enrolling the automated attestation key as `kalillac-recovery-operator`;
* the age identity on the host for automated content verification;
* the alert channel (OPS-1);
* off-host replication.

## 5. Release safety (Package 4)

As integrated in `b0c0141`. Where §0 corrects a mechanism (the window's outcome and fence, point binding,
encryption coverage, restore qualification, the backup window), §0 is what holds in `$V`.

| Requirement | Mechanism | State |
| --- | --- | --- |
| Verified encrypted storage | `volumecheck.py`. `window.sh`, `reconfigure.sh` and `backup-window.sh` refuse an empty `ENCRYPTED_PATHS` in production; `check.sh` reports it | Enforced. Volumes still to be provisioned (E-1, E-2). |
| Matched DB and FileStore recovery points | One DR point holds both, taken under one fence; the FileStore mount identity is bound in the profile | Enforced |
| Safe 0015→0034 migration | `window.sh`: one Alembic transaction, lock and statement timeouts, a recovery point after the fence, the typed `MIGRATE <point>` | Enforced. Hosted DB half in `launch-schema-rehearsal`. |
| Complete writer fencing | `WRITER_UNITS` and the service stopped. No process left in the release directories. Fenced roles NOLOGIN and their sessions ended. No non-superuser session (shared `lib.sh` helpers) | Enforced |
| No old-worker DB access | Fence; the previous release is never restarted after the migration commits; `rollback.sh` refuses across schemas | Enforced (B-5) |
| Correct DB-role provisioning | `provision_roles.py plan/apply`; the admin role before 0032 | Tool exists; the owner runs `plan` on the production inventory |
| Schema-compatible application rollback | Same schema: `rollback.sh`, and `reconfigure.sh` automatic rollback for C1/C2. Across 0015→0034: never the old binary; recovery is the window's verified point (D-27) | Enforced |
| Rehearsal **before** production migration | New `rehearsalcheck.py`: `window.sh` refuses in preflight, before any fence, without an operator-signed receipt of this exact transition. The receipt covers a real producer-signed point, restored, qualified, migrated to 0034 with N1's migrations and qualified again, within 14 days | Enforced |
| Unqualified restore never serves | The DR tool never starts anything; `restorecheck.py` requires NOLOGIN roles and no live authentication material; the rehearsal environment is discarded | Enforced |
| Explicit owner authorization before cutover | The typed `MIGRATE <point>`, after `READY_FOR_WINDOW` | Enforced |

## 6. Hosted verification, all at `$V`

**Rules:**
* Nothing is pushed or dispatched without the owner's authorization.
* First attempts only. A failure means a fix, a new commit, and every wave again at that commit.
* Runners are `ubuntu-24.04` (1x minutes).
* *Expected* is a recorded median or an estimate (E). *Maximum* is the sum of `timeout-minutes`.

**Exact attribution.**
* Every workflow below runs from a push of `$V` to its own `verify/<name>/**` branch. Its run's `head_sha` is `$V`
  itself, never a pull-request merge commit.
* No other workflow listens on those branches. `feat/**` and `ops/**` do not match `verify/**`.
* Push triggers carry no path filter. After the first push, `$V` is already on the remote and later pushes carry no
  new commits, so a path filter would have skipped those runs silently.
* No pull request is needed: V3 is thirteen pushes in total, not a draft PR.

```
V=<full SHA of the candidate>; S=${V:0:8}
```

### Wave V1: changed areas, isolated

| Workflow | Command | Expected / max (min) |
| --- | --- | --- |
| `deploy-tooling-verification` | `git push origin $V:refs/heads/verify/deploy-tooling/launch-$S` | 10 (9 at `62c22813`) / 40 |
| `ops-monitoring-verification` | `git push origin $V:refs/heads/verify/ops-monitoring/launch-$S` | 10 / 60 |
| `disaster-recovery-verification` | `git push origin $V:refs/heads/verify/disaster-recovery/launch-$S` | 6 / 20 |
| `launch-schema-rehearsal` | `git push origin $V:refs/heads/verify/launch-schema/launch-$S` | 12 (E) / 30 |

**V1 total:** 38 / 150 (was 32 / 140: two restores and a 0015 point added to the rehearsal).

### Wave V2: the commercial backend

| Workflow | Command | Expected / max (min) |
| --- | --- | --- |
| `commercial-backend-verification` (15 jobs, 4 PostgreSQL shards) | `git push origin $V:refs/heads/verify/commercial-backend/launch-$S` | 150 (E; 102 at `62c22813`, where governed-static stopped at its former 8-minute deadline) / 815 |

### Wave V3: previously accepted functionality, regression

| Workflow | Command | Expected / max (min) |
| --- | --- | --- |
| `code-structure-frontend-verification` | `git push origin $V:refs/heads/verify/code-structure/launch-$S` | 12 / 90 |
| `safety-helpfulness-regression` | `git push origin $V:refs/heads/verify/safety-helpfulness/launch-$S` | 2 / 30 |
| `subscription-foundation-verification` | `git push origin $V:refs/heads/verify/subscription-foundation/launch-$S` | 16 / 75 |
| `file-generation-verification` | `git push origin $V:refs/heads/verify/file-generation/launch-$S` | 10 / 15 |
| `encryption-s2-governed-verification` | `git push origin $V:refs/heads/verify/encryption-s2/launch-$S` | 15 / 45 |
| `encryption-foundation-verification` | `git push origin $V:refs/heads/verify/encryption-foundation/launch-$S` | 1 / 20 |
| `encryption-s3-verification` | `git push origin $V:refs/heads/verify/encryption-s3/launch-$S` | 46 / 90 |
| `spaces-verification` | `git push origin $V:refs/heads/verify/spaces/launch-$S` | 4 / 30 |

**V3 total:** 106 / 395. **Total:** about 294 expected, 1,360 maximum (V1+V2+V3).

**Side effect of removing the push path filters.** `encryption-s2`, `spaces` and `file-generation` now also run on
every push to their `feat/**` branches, not only when their paths change. That costs at most 45 + 30 + 15 minutes per
such push. It does not affect this release.

**Gate G1 per run:** `gh run list --workflow <file> --branch verify/<name>/launch-$S --json headSha,event,conclusion,attempt`
must show `headSha == $V`, `event == push`, `conclusion == success` and `attempt == 1`.

**Hosted monitoring (no jq).** The operator machine has no `jq` binary, and nothing here needs one. Filters use
`gh`'s own `-q`/`--jq`, which is built into `gh`; anything else uses Python's standard library. Run these only after
the push for that wave was authorized.

```
W=launch-schema-rehearsal.yml; B=verify/launch-schema/launch-$S        # per workflow, from the wave tables
# 1. the run of this exact commit (the newest first); nothing listed yet means it has not been queued
gh run list --workflow "$W" --branch "$B" --limit 5 --json databaseId,headSha,event,status,conclusion,attempt \
  -q '.[] | [.databaseId, .headSha, .event, .status, (.conclusion // "-"), .attempt] | @tsv'
R=<databaseId whose headSha is $V>
# 2. wait without polling by hand (one API call per interval; exit status non-zero unless it succeeded)
gh run watch "$R" --interval 60 --exit-status
# 3. per-job outcome and duration (runner minutes actually used)
gh run view "$R" --json jobs -q '.jobs[] | [.name, .status, (.conclusion // "-"), .startedAt, .completedAt] | @tsv'
# 4. Gate G1, as one verdict
gh run view "$R" --json headSha,event,conclusion,attempt -q \
  "if .headSha == \"$V\" and .event == \"push\" and .conclusion == \"success\" and .attempt == 1 then \"G1_PASS\" else \"G1_FAIL\" end"
# 5. evidence (uploaded on every outcome; launch-schema: progress.txt, steps.txt and failure/ on a failure)
gh run download "$R" --dir "verification-evidence/$S/${W%.yml}"
```

The same G1 verdict without `gh -q`:
`gh run view "$R" --json headSha,event,conclusion,attempt | python -c "import json,sys; r=json.load(sys.stdin); print('G1_PASS' if (r['headSha'], r['event'], r['conclusion'], r['attempt']) == (sys.argv[1], 'push', 'success', 1) else 'G1_FAIL')" "$V"`.
A run that times out or fails is never rerun (`attempt == 1` only). Read its uploaded evidence, then fix, commit, and
push again at the new commit, with authorization.

### Mandatory coverage (the gates fail closed)

* **commercial:**
  * every suite's JUnit equals its committed manifest (24 suites; earlier identities unchanged, additions only):
    * the A3/A4 tests, with `test_billing_admission.py` in commercial-unit and the required files;
    * the release corrections: `test_billing_dispatch_authority.py` (commercial-unit) and
      `test_billing_dispatch_authority_postgres.py` (closure-wiring, outside the shard pool, so no shard moves),
      both required and never skipped;
    * the expired-checkout closure tests (`test_billing_closure_account_wide.py`, `test_billing_closure.py`);
    * the interrupted-rebind tests (`test_v1_transition.py`, `test_v1_transition_postgres.py`: migration-recovery,
      sf-v1-02d);
  * manifest digest `8f0783fab61e4aeba2d4ae4ea4c337686de07f673e7a725962c011d9080789c5` (§0h, plus the password
    guard's four cases in closure-wiring and sf-v1-02d);
  * no skip in no-skip files or outside `skip-allowlist.txt`;
  * pytest exit 0;
  * negative controls and evidence sanitization as before.
* **ops:**
  * exactly the pinned identities in `.github/ops-tests/ops-unit.ids` (447) and `ops-pg.ids` (18): none missing, extra
    or duplicated;
  * pytest exit status 0, now recorded and gated; it was previously discarded;
  * no failure, error or skip.
* **deploy-tooling:**
  * the checked-out commit is `$V`;
  * N1's `APP_BLOB` and head are `$V`'s;
  * a package built for `$V` carries `$V` in `PACKAGE.txt` and its bundle, and its sums verify;
  * shellcheck;
  * git provenance;
  * the disposable systemd activation;
  * `test_preflight` (now at head 0034), `test_verifiers`, `test_window_helpers`, `test_volumecheck`, `test_profiles`,
    `test_rehearsalcheck`, `test_window_scripts`, `test_migration_outcome` (the real `credential_probe.py` on
    typed properties, `fake_systemd_bus.py`), `test_commercialcheck`, `test_credential_probe`.
* **DR:** `deploy/recovery/test_recovery.py`.
* **launch-schema** (`deploy/release/tests/launch-schema-rehearsal.sh`; steps as in `deploy/release/README.md`):
  1. every mandatory role, including the admin role 0032 needs;
  2. 0015 built by `54e38ecf`;
  3. the fence before anything changes, with an open session ended;
  4. a fenced 0015 point, bound;
  5. a lock-timeout abort left in the source state. The holder is confirmed to hold its lock before the migration
     starts; the migration, the holder's exit and the digest are each bounded. Then 0015 → 0039, with digests;
  6. `commercialcheck.py catalog`, three customers, a live subscription, a pending Checkout, an open dispute (its id
     supplied), and V1 activated;
  7. a fenced 0039 point, bound;
  8. both restores qualified with signed evidence, and refused for other-point evidence, tampered evidence and an
     open login. The activated 0039 restore is also refused for unreconciled or mismatched obligations, for S able
     to log in, and for a login reaching P by `SET ROLE` only. It is then recovered:
     * rotation;
     * the audited rebind, interrupted after its commit (fenced again, redone, then `resumed`);
     * the outstanding payments listed through R (no Stripe call);
     * P's reinstatement;
     * S's one-time password reset, then a new session with the new credential only;
  9. `rotate_runtime_credentials` against the real server.

  Progress markers and sanitized diagnostics are uploaded on every outcome. The script stops itself at 20 minutes,
  inside the step's 23 and the job's 30, so the upload always has time.

### Independent acceptance gates

| Gate | Condition | Owner of the verdict |
| --- | --- | --- |
| G1 | Every V1–V3 run green on its first attempt, from a push, with `head_sha == $V` | Codex |
| G2 | Commercial C0: C0.1 the hosted commercial run green (V2); C0.2 the Stripe test-mode probes P1, P2, P3, P5 match, plus the A3 customer listings (invoices, PaymentIntents, open sessions); C0.3 Codex reports no open finding on A1–A7, including the A3/A4 corrections in `$V` | Codex, owner |
| G3 | Independent review of the corrections (§0) and of the inherited components listed there | Codex |
| G4 | The staging rehearsal (§8, step 6) under real systemd | Operator, Codex reviews the logs |
| G5 | The owner's typed cutover authorization | Owner |

**The commercial backend is not accepted.** C0.1, C0.2 and C0.3 are all open. Nothing in this branch claims
otherwise.

## 7. Remaining launch blockers (genuinely unresolved)

| Id | Blocker | Needs |
| --- | --- | --- |
| RH-1 | `restore-handoff.sh` (§0d B3, §0h RH-2) and C2/C3 have never run on a host: the live qualification and fence, the verified halt, the Stripe `--apply`, the qualified startup under systemd and the email provider. Since §0l it also binds a `kalillac_dr_*` target and its FileStore to one point, which has likewise only run against fixtures | Staging recovery rehearsal (owner authorization; test-mode Stripe) (procedure: `deploy/release/STAGING_REHEARSAL.md`) |
| STG-1 | The staging edge (§0l item 1) has never met a real Access application. **Owner part done 2026-12-06:** both Access applications, the Service Auth policy, a 7-day service token (expires 2026-12-13) and the tunnel exist, created before the DNS name. Still open: the root-only `EDGE_ACCESS_CREDENTIAL` file and the fence proof's edge 5xx against the real edge | Operator: the file, then the rehearsal |
| STG-2 | Staging billing refuses without the test-mode confirmation evidence (§0l item 3), which needs one `stripe_probes.py` run with the staging key; the webhook rotation (`ROTATION: VERIFIED`) needs the staging endpoint and a rotated secret. **Owner part done 2026-12-06:** the $14.99 Price, the staging endpoint (16 events) and a restricted staging-only `rk_test_` key, which the tools accept since `f7670f6` | Operator: the run, the evidence file, the rotation |
| SEC-1 | **Security finding (2026-12-06):** production's origin address has been published since 2026-11-18 in `docs/STAGING-HOST-ASSESSMENT.md` (`7fd4438`) on pushed branches, although its DNS record is proxied to hide it. Exposure: a direct request to the origin bypasses Cloudflare. Mitigated, not removed: the origin drops non-Cloudflare traffic (measured 2026-11-18). New staging material keeps it out of source (operator record) | Owner: whether to move production to a new origin address after launch (the old one stays public in history); keep Authenticated Origin Pulls and the origin firewall; never repeat the address in source |
| SP-1 | Staging application settings, kept in a protected sheet outside the repository. Closed 2026-12-06: the owner approved the `<OWNER_...>` values, and the 21 `<PROD_...>` limits were read from production by the owner (exit 0, all numeric; accepted by the candidate's loader). Open: the `<PRICE_...>` rates reconfirmed on the day (Brave's exact prepaid rate), the Spaces beta account id after customer A registers, the image-token measurement, the phase C host values | Operator, at rehearsal time |
| SP-2 | One final hosted verification at the integrated candidate: all 14 mandatory runs, the 13 pushes of §6 (V1: deploy-tooling, ops-monitoring, disaster-recovery, launch-schema; V2: commercial-backend; V3: code-structure, safety-helpfulness, subscription-foundation, file-generation, encryption-s2, encryption-foundation, encryption-s3, spaces) and the anonymous-allowance-offline dispatch, each G1 at the exact SHA | Owner: website acceptance, then authorization; operator: the runs |
| SP-3 | The site build and release package for the candidate, with sha256 sums | Operator, once the owner has finished testing the local preview (it fails under host CPU load) |
| SP-4 | DigitalOcean: the spend alert (budget $5; 50/80/100%) before the droplet exists, then provisioning within 96 hours and before the 2026-12-13 credential expiries | Owner: the alert, then provisioning authorization |
| SP-5 | Two readable test mailboxes and one never-verified address | Owner, at rehearsal time (not in the repository) |
| SG-1 | **Codex FAIL 2026-12-06, credential installer.** Corrected in source: `install_credential.py` replaces `install-credential.sh`. The Access Client ID must be Cloudflare's `<32 hex>.access` (secret 64 hex, or `cfast_` + 40 alphanumerics + 8 hex for tokens created since 2026-08-26), inside what `lib.sh` and `recovery_staging.py` accept. Every directory from `/` to the parent is a real, root-owned directory nobody else can write, and the parent stays pinned by descriptor. The file is published by `link()` at the exact name: an existing file, directory or symlink refuses, and nothing is replaced. The temporary file is removed on Ctrl-C, SIGTERM and SIGHUP. No echoing `/dev/stdin` remains in the rehearsal procedures (`STAGING_REHEARSAL.md`, `deploy/staging/README.md`, the DigitalOcean README, `STRIPE_TEST_MODE_SETUP.md`). The tunnel token reaches cloudflared only as a systemd credential file (`units/cloudflared-staging.service`, `--token-file %d/...`) | Runtime: the installed cloudflared offers `--token-file` (step C4 stops otherwise); the installer's Linux-only tests run in deploy-tooling-verification (SP-2) |
| SG-2 | **Codex FAIL, production isolation.** Corrected in source: the application and the tunnel cannot start unless `staging_isolation.py check` finds every address of the protected root-only inventory refused, the IPv6 refusal loaded and IPv6 disabled (drop-in `10-staging-guards.conf`, `ExecStartPre=+`). Loading replaces only `inet staging_isolation`, with no ruleset flush, and `nftables.service` is masked, so the release fence survives every reload. Expectations come from the inventory, never from the rule. The server refuses agent and TCP forwarding, and the operator connects with `ssh -a -o IdentityAgent=none`. The probe counts a refusal only when that address's own counter rises, with a negative control (an unrelated failure must not count) and a positive control (an unrelated host connects) | Runtime: `ISOLATION_PROVEN` on the server (step C6); no production address in user data, the repository or the evidence |
| SG-3 | **Codex FAIL, financial exposure in N1 and rollbacks.** Corrected in source: no provider key is attached before C1b. Every start runs `provider_gate.py startcheck`, which refuses a billable key unless the safeguards are on with ceilings no higher than the approved ones (global $0.50; OpenAI 0.40, Brave and Tavily 0.05; free 0.20 and paid 0.25; accounts 0.10 and 0.20; per request 0.10 and 0.25) and prices no lower than the approved ones. `enable` attaches the keys only after the running process's environment shows those ceilings; `verify` confirms it after the verified restart. The accepted financial concurrency evidence is reused and is not retested | Runtime: `PROVIDERS_ENABLED_UNDER_SAFEGUARDS` after C1b; confirm that re-applying the active C1 profile performs the verified restart, as documented for C3 |
| SG-4 | **Codex FAIL, teardown.** Corrected in source: the clock decides (planned destroy at 72 hours, hard deadline at 96, both set at creation). Evidence is copied after every phase, so destruction never waits for the rehearsal. The droplet stops its own tunnel and application at the deadline (containment, not destruction). `teardown_check.py verify` accepts only a droplet ID that returns `not_found`, with every billable kind checked empty and production unchanged; an off or archived droplet and a billing alert are refused. No DigitalOcean API credential is introduced: the owner destroys by recorded ID from the dashboard | Owner, at the planned time: `TEARDOWN_VERIFIED`, then the final charge |
| SG-5 | Unchanged by SG-1 to SG-4, and still required: the independent reviews of spending-hold admission, the DR tooling, recovery attestation (F-2), E2 rebinding and restore qualification (G3, RH-1) | Codex |
| SG-6 | **Codex residual findings on SG-1 to SG-4, corrected in source.** SG-1: signals are held across publication, and the final line always says whether a file was installed (`INCOMPLETE ... WAS INSTALLED`, exit 3). SG-2: the whole effective ruleset is checked: the exact chain, priority and rules; no late address rewrite and no early queue; IPv6 checked per interface and by the probe; no raw ruleset in the evidence; no user-data placeholder. SG-3: keys are attached through the tooling's own verified restart with the staging-only `C1-staging-providers` profile (C1 itself; only the three key names may change; `envcheck` refuses them under C1's own list). `verify` proves a new process. `detach` runs before any rollback below C1, and the staging launcher may add no credential (`lib.sh staging_environment_ok`). SG-4: starts are refused after the deadline; containment is reported only once each service is verified down; impossible times and malformed records are refused; the owner's calendar alarms do not depend on the server; destruction stays manual, by droplet ID. Admin database password: generated and never displayed, with only its SCRAM verifier sent to PostgreSQL | Runtime: the Linux-only tests in deploy-tooling-verification (SP-2); on the server, `ISOLATION_PROVEN`, `PROVIDERS_ENABLED_UNDER_SAFEGUARDS` and `DEADLINE_ADMITTED`; whether re-applying C1 with an unchanged policy (`PROFILE_V1_LATCH=active`) passes reconfigure's E2 step |
| SG-7 | **Second residual review (SG-1 accepted, unchanged), corrected in source.** SG-2: fail closed. Any other chain on a hook a locally sent packet meets (output, postrouting, egress; any table or family) that holds a jump, goto, verdict map, queue, dup, NAT, mangle or fwd is refused, and so is a NAT chain on those hooks. Negative controls cover indirect rewrites and queues reached by jump, goto or vmap. SG-3: `verify` compares each of the three keys with the installed value (constant time, never shown). `detach` proves that systemd's whole next-start configuration (key file, `Environment=`, every `EnvironmentFile` and drop-in) names no key, and `verify-detached` proves a restarted process holds none. No rollback below C1: recovery is the fenced restore handoff, which runs with the safeguards. The full attach, restart, detach and recovery sequence is traced in a test. SG-4: the deadline is anchored to the droplet's recorded creation time (`staging_deadline.py record`, B4). It must be consistent with cloud-init's first-boot receipt, is never re-anchored, and is refused if missing, incomplete or inconsistent. Containment requires a successful `systemctl show` with inactive or failed, dead or failed, and `MainPID=0`. The calendar alarms and manual destruction by ID are unchanged. Admin login: `deploy/admin/db_login.py` reads every privileged file as root (no shell redirect). It removes the verifier SQL only after the login authenticates with its password over 127.0.0.1 and is refused with a wrong one. Rotation proves the new password and the refusal of the old one, restores and re-proves the old verifier on failure, and keeps `.previous` until the restarted service is verified. | Runtime: the Linux-only tests in deploy-tooling-verification (SP-2); on the server, `DEADLINE_RECORDED`, `ISOLATION_PROVEN` (an Ubuntu image whose output path holds a jump, such as an active ufw, is refused and blocks starts until reviewed), `PROVIDERS_ENABLED_UNDER_SAFEGUARDS` and `PROVIDER_KEYS_ABSENT`; `ADMIN_LOGIN_APPLIED` at the next owner-admin installation |
| SG-8 | **Third residual review (SG-1 and SG-4 accepted, unchanged), corrected in source; each defect first reproduced by a failing regression test (46 failed on 56384a0).** SG-2: the prohibited-statement list is replaced by an allowlist. Every other chain on an output, postrouting or egress hook must be a filter chain whose statements are all reviewed: matches of listed fields against literals, counter, accept, drop, return, continue, reject, log (no group) and limit. Unknown statements, iptables-nft `xt` targets and matches, and unsupported actions are refused. SG-3: `detach` and `verify-detached` compose the next start with `envcheck.next_start_environment`, which refuses PassEnvironment, UnsetEnvironment, PAMName and unreviewed ExecStartPre. Only the three exact guard commands are admitted, and the release tooling's default is unchanged. Systemd credentials naming a provider key or the key file, and any ImportCredential, are refused. Absence is established before success is recorded. Admin login: only PostgreSQL's explicit password-authentication failure counts as a rejection; a timeout or a failed connection proves nothing. `rotate` resumes after the verifier change, after keeping `.previous` and after promoting `.next`. `restore-previous` returns from each state, and `.previous` is removed only by `discard-previous` once the current password works and the previous one is explicitly rejected | Runtime: as SG-7. Rejection is recognised from PostgreSQL's English message: a server with localized `lc_messages` fails closed (`apply` and `rotate` refuse) |
| SG-9 | **Staging guard drop-in vs. release tooling, corrected in source; reproduced first (23 tests failed on 325ada1).** envcheck refused every `ExecStartPre=`, so each release-tooling start of the staging app (window.sh, reconfigure.sh, and the restart after the provider attach) would have stopped. `envcheck.py --reviewed-pre staging-guards` now admits exactly the three guard commands: that executable and argv, failure not ignored, for a `kalillac-rehearsal-*` service only. Unknown sets are refused. lib.sh's single `env_check` passes it only after `staging_environment_ok` has accepted the staging environment. Production passes nothing and still refuses every `ExecStartPre=`. `provider_gate.py detach` uses the same envcheck list. restore-handoff.sh never composes the next start; its start runs the guards themselves | Runtime: the first staging `window.sh` preflight shows `ENV_CHECK_OK`; deploy-tooling-verification runs the new tests (SP-2) |
| SG-10 | **Credential detachment, admin recovery on Linux, staging guard admission: corrected in source; reproduced first (30 tests failed on 428beca).** (1) `provider_gate.py` no longer tries to recognise provider-named credentials: detach and verify-detached refuse `LoadCredentialEncrypted=`, `SetCredential=`, `SetCredentialEncrypted=` and `ImportCredential=` outright and admit only the rehearsal unit's three `LoadCredential=` entries (database password, Stripe secret key, Stripe webhook secret), each under its own ID at its own root-only, single-link regular file. Directories, symbolic or hard-link aliases, credstore names and duplicates are refused. verify-detached repeats the check and refuses any other name in `/run/credentials/<unit>` after the restart. (2) `db_login.py restore_previous`: when `.previous` and the live name are one inode (interrupted after keep-previous), rename(2) does nothing, so the redundant name is now unlinked after authentication. A later rotation works; a failed authentication keeps both. (3) `envcheck.py` requires the exact complete ordered list of the three guards and reads their flags from the typed `ExecStartPreEx` (`a(sasasttttuii)`, exactly `privileged`). Missing or untyped data is refused; production is unchanged | deploy-tooling-verification: `real_systemd_guards.py` on ubuntu-24.04 systemd (job disposable-systemd) prints `REAL_SYSTEMD_GUARDS_OK`; the Linux-only tests in `test_rehearsal_guards.py` pass (SP-2) |
| SG-11 | **Credential detachment against the restarted process, corrected in source; reproduced first (19 tests failed on 4dc92c1).** `provider_gate.py` reused only the unit's configuration. It accepted a missing credential directory and read the host's `/run/credentials` instead of the process's own. It never compared copies with their sources. It also could not see a bind-mounted alias of the provider key file. Now detach and verify-detached also refuse a reviewed source that is (or lies under) a mount point in systemd's namespace, has the provider key file's identity, or holds a provider key. verify-detached uses `credential_probe.py`'s process-specific check (`handed_directory` / `handed_copy`, now shared with `stripe-process`): the process's `CREDENTIALS_DIRECTORY`, read through `/proc/<pid>/root`, must exist and hold exactly the reviewed names, each copy equal to its source by digest (never shown). The main process (PID, start time, cgroup) and the sources must not change from the first read to the last. B4 installs `credential_probe.py` beside the gate | Hosted: the Linux-only cases of `test_rehearsal_guards.py` and `test_credential_probe.py` (SP-2). Server: `PROVIDER_KEYS_DETACHED`, then `PROVIDER_KEYS_ABSENT` |
| SG-12 | **verify-detached races, corrected in source; reproduced first (4 tests failed on 95d10aa).** (1) Process identity: the main process's PID, start time and cgroup were captured only after its environment was read, so a PID reused in between went unseen. Now they are captured before the environment is read and revalidated after that read, after the credential listing, after each copy and immediately before success. A reused PID or a replaced process is refused. (2) Content stability: the source snapshots compared only file identities, so an in-place edit (same inode) passed. Both snapshots now also carry a SHA-256 of each source's content. Each copy must match the content reviewed in the first snapshot. An in-place change, a stale copy or a replaced source is refused. Values and digests are never printed. Alias checks, mounted-copy verification and the shared Stripe helpers are unchanged | Hosted: the Linux-only cases of `test_rehearsal_guards.py` (SP-2). Server: `PROVIDER_KEYS_ABSENT` |
| SG-13 | **SG-5 review findings at `5ff2d16`, corrected in source; reproduced first.** (1) Monitoring (`kalillac_ops/recovery_status.py`): a replayed `backup_created` of an already-credited point cleared `failed_since_success` after a newer backup failure, because any later success cleared it. The verification and rehearsal indicators had the same flaw. Now only fresh success evidence clears a failure. For a backup, that is a point never credited before, not older than the newest credited one. For a verification, it is an attestation newer than every credited one, for a point not older than the newest verified. For a rehearsal, it is a qualification attested after the last credited rehearsal. The signed creation times are kept as before. 3 replay tests failed on `5ff2d16`. (2) Recovery binding: the handoff never compared the live qualified identity (`system_id:oid`) with the cluster deploy/recovery registered for `RECOVERY_TARGET`, which enforces it with the target's data directory. So a same-named `kalillac_dr_*` database in another cluster could be qualified against this target's receipt and FileStore. `restore_binding.py restored` now requires `--identity` and refuses another cluster, a malformed identity and a registration without its `system_id`. `restore-handoff.sh` passes its qualified `IDENTITY`. Residual: the registration records the cluster, not the database oid; within the target's own single-use cluster the name identifies the database | Hosted: SP-2 (deploy-tooling, ops-monitoring); staging: RH-1 (G4) |
| SG-14 | **SG-5 execution review of `69896c9`: two residual defects, corrected in source; reproduced first.** (1) Monitoring (`kalillac_ops/recovery_status.py`): success evidence recorded after a failure cleared it even when its own signed time predated the failure (a late-delivered backup point, verification attestation or rehearsal qualification). Now each outstanding failure keeps its recorded time, and success evidence clears it only when its signed creation or attestation time is strictly later; an equal time is ambiguous and clears nothing. A failed restore and a refused or interrupted qualification both count as a failed rehearsal. SG-13's replay rule is unchanged. 3 delayed-evidence tests failed on `69896c9`; pinned in `ops-unit.ids` (447). (2) Restore identity: SG-13 bound the live identity to the registered cluster only, so another database oid of that cluster was accepted against the same receipt. `recovery.py restore` now reads the restored database's `system_id:oid` (`database.identity`), requires its cluster to be the registered one, and records it in `restore/restored.json` as `identity`; `restore_binding.py restored` requires it to equal `--identity` exactly (a receipt without it is refused). The verified point and the FileStore binding are unchanged. `hosted-rehearsal.sh` compares the receipt with the live restored database. 4 receipt tests (including the same-cluster, other-oid negative control) and the identity unit test failed on `69896c9`. The SG-13 residual (the registration names the cluster, not the oid) is closed by the receipt | Hosted: SP-2 (deploy-tooling, ops-monitoring, disaster-recovery); staging: RH-1 (G4) |
| W-1 | Settings `a152332`, Spaces `ebb5c9c` and the password form `5e099dc` remain intended for the 2026-12-10 launch but are not yet accepted; the staging candidate holds only the homepage. Each, once accepted, needs integration, hosted verification and rehearsal coverage | Owner acceptance; then the shortest path agreed with the website session |
| FAQ-1 | The FAQ is withheld from the commercial release until accepted (`5ff34be`); `6d1e58e` is preserved as tag `pending/faq-6d1e58e` | Owner acceptance; reverting `5ff34be` restores it |
| WK-1 | Single worker is enforced by the release tooling only (§0l item 5); a hand edit of the unit between tool runs is not caught until the next run | Engineering follow-up (an application start-up refusal); not a launch blocker while the tools are the only deployment path |
| RS-1 | The staging recovery exercise (§0d B5) has not run; C3 is refused without its attestation | Staging with the email provider; owner attestation (procedure: `deploy/release/STAGING_REHEARSAL.md`) |
| C0 | Commercial acceptance (G2) | Hosted run, Stripe probes (owner key, outside the repository), Codex verdict |
| E-1, E-2 | No encrypted volumes and no encrypted swap yet. Production now verifies the derived coverage, so `window.sh` refuses until they exist. | Operator maintenance window |
| ISO-1 | The production application must run as a dedicated non-root user (`verify_process_isolation` refuses otherwise in `window.sh`, `backup-window.sh` and `reconfigure.sh`) | Operator: unit `User=`, file ownership |
| EDGE-1 | `EDGE_USER` and nft on the host, for the traffic fence. Without them a failed restore handoff cannot verify its halt: it reports `RESTORE_HANDOFF_HALTED_UNVERIFIED`, disables the unit and blocks reruns until an operator intervenes (§0h RH-2) | Operator |
| E-3, E-4 | Backup custody (signing key, age identity, attestation key) and off-host copy | Owner decisions |
| B-18 | `window.sh`, `backup-window.sh` and the C1 path of `reconfigure.sh` (E2 in the service context) never ran end to end under systemd | Staging rehearsal (G4) (procedure: `deploy/release/STAGING_REHEARSAL.md`) |
| D-8, D-9 | Production inventory values: `WRITER_UNITS`, `DB_FENCE_ROLES`, `POST_MIGRATION_LOGIN_ROLES`, `MIGRATION_*`, `RECOVERY_*`, `REHEARSAL_*`, `BACKUP_*`, `OPS_*`, `DEPLOYMENT_ID`, `V1_TRANSITION_ENV_FILE` | Operator, owner |
| R-1 | With `post_backup_security: unavailable` every restored account stays inactive (§0a R1: with complete evidence they are held recoverable through the audited reinstate and reset) | Owner: keep the post-backup evidence complete |
| B-21 | External alert delivery | OPS-1 channel and OPS-11 outside check (owner) |
| Commercial report §Remaining | Admin role before 0032 on PostgreSQL (`provision_roles.py`); refund, grace and dispute policy (D-4); account ceilings with `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true` | Owner decisions; C1 and C2 only |
| AI-1 | The file assistant (F1) is not part of the launch; its activation is a protected AI-behaviour decision | Owner, separately supervised |

Closed with evidence:
* DT-1 (the 8 POSIX-only test failures of deploy-tooling at `cd388a4b`): run 47625491327 at `3e5231ab` succeeded,
  742 + 102 tests and 219 + 17 real-systemd checks, 0 skipped (§0l). The staging corrections are hosted-verified by
  file-generation at `cd388a4b` and deploy-tooling at `3e5231ab`; nothing in file-generation's scope differs.
* B-15 and CB-1: V1 and V2 were accepted at `38d9b844`, and V3 is green at `d0ff3dad` (§0j). That evidence covers
  `d0ff3dad` only; the §0k and §0l checkpoint is covered only by its own hosted runs (§0l).
* LS-1 (the launch-schema timeout), LS-2 and LS-3 (the restored IN-list rendering and the restored commercial
  catalog): run 47587194873 at `62c22813` succeeded in 110 s, with every step 7 addition completing and the
  renderings and catalog as recorded in §0h.
* WF-1: the launch-schema workflow ran on that push. actionlint 1.7.12, the standalone binary with its sha256
  verified, passed the launch-schema, commercial and deploy-tooling workflows.

Not blockers at 0034: B-3, B-4, B-6 to B-10, B-16, B-17, B-19, B-20 (they apply to 0035+), B-22 (redesign),
PR #40.

## 8. Remaining production preparation (in order)

1. **Owner decisions:** E-1 to E-4, OPS-1, OPS-11, OPS-12, OPS-B1 (backup schedule), D-4, the account ceilings,
   the dashboard price (ADM-2), R-1, ADM-1 (Stripe and closure actions on the admin host), EMAIL-1 to EMAIL-3
   (§0k).
2. **Hosted verification:** V1, then V2, then V3 at `$V` (§6). Then Codex gates G1 to G3 and the Stripe probes
   (C0.2).
3. **Host preparation** (operator; no application change):
   * dm-crypt volumes for the database (data, WAL, tablespaces), file store, state and backup collection, and
     encrypted swap, with data moved in its own window;
   * the application under its own non-root user; `EDGE_USER` and nft;
   * `RECOVERY_OS_USER`, owning a mode-700 collection, with the signing key, recipients, custody and identity;
     `RECOVERY_OPERATOR_SIGNERS` allowing `kalillac-restore-rehearsal`, `kalillac-recovery-outcome` and
     `kalillac-restore-reconciliation` for the recovery operator;
   * `<OPS_USER>` and its state directory;
   * `provision_roles.py plan`, then `apply` if needed (P and the admin role before 0032);
   * `production.env` completed, including the new keys.
4. **Package:** commit `deploy/release/releases/$S.env` from the N1 template, with `RELEASE_COMMIT=$V` (the
   deploy-tooling run already proved that file's facts for `$V`). Then run `package.sh $S <dir>`.
5. **Rehearsal before migration** (required by `window.sh`), on an isolated host:
   * take a point of production at 0015;
   * restore it, then run `restorecheck.py` at 0015 with signed reconciliation evidence;
   * record `source_schema`, migrate with `$V`'s migrations, run `restorecheck.py` at 0034, and record
     `release_schema`;
   * sign the v2 receipt (`deploy/release/README.md`) and set `REHEARSAL_RECEIPT`.
   * Both digests come from the restored copy, and the window compares them with the live database. This works
     because `schema_digest_sql` canonicalizes the one CHECK form that PostgreSQL prints differently after a restore
     (M1-08, found by the M1 staging rehearsal on 2026-12-08; `deploy/release/README.md`, "Why a restored copy
     digests like the live database"). The recovery preflight accepts Ubuntu's `/usr/bin/python3` symlink when it
     is root's alone; never replace that symlink by hand.
6. **Staging rehearsal** of the full sequence on a server of its own, with synthetic data only
   (`deploy/release/STAGING_REHEARSAL.md`; `ENVIRONMENT_KIND=staging`, enforced by `lib.sh`):
   * `stage.sh`, `check.sh` (`READY_FOR_WINDOW`), `window.sh` with `MIGRATE <point>`, and
     `KALILLAC_RELEASE_<S>_ACTIVATED_MIGRATED`;
   * `ABORT`, a forced failure before the migration (`WINDOW_ABORTED_RECOVERED`), and an interruption during the
     migration (settled to `migrated` or `not_migrated`, never a restart on an unsettled database);
   * `backup-window.sh --check`, then one real run (`BACKUP_VERIFIED`) and one forced failure
     (`BACKUP_FAILED_SERVICE_RESTORED`, `MONITORING_FAILURE_RECORDED`);
   * `reconfigure.sh` C1, including a forced failure after E2 (`RECONFIGURE_ROLLED_BACK`, latch back to
     `prepared`).
7. **Production cutover:**
   * `stage.sh`, then `check.sh`, which must give `READY_FOR_WINDOW`;
   * the release directories' Git `safe.directory` lines (`deploy/release/README.md`, "Git `safe.directory` for
     each release directory"): the running release's directory must be listed before `window.sh` (the window's own
     recovery point verifies its checkout); add the new release's directory after `STAGED_OK`. Confirm each with
     `git rev-parse HEAD` as `RECOVERY_OS_USER`; keep the previous `/etc/gitconfig`; never `safe.directory=*`;
   * the owner authorizes the cutover;
   * `window.sh`, typing `MIGRATE <point>`. A failure before the migration commits ends
     `WINDOW_ABORTED_RECOVERED` only after the traffic fence was proven on the public path; otherwise
     `WINDOW_ABORT_INCOMPLETE`, fenced, with the writers stopped.
8. **After activation:**
   * enable `ops-check`, `ops-api` and `ops-forward` (still `none` until OPS-1);
   * confirm the new release's `safe.directory` line (above) before the first scheduled or manual backup: without
     it the backup refuses `application_checkout_unverified` (M1, 2026-12-09); keep the previous release's line
     while `--live previous` points are taken;
   * run `backup-window.sh --live release --check`;
   * the owner writes `backup-schedule.approved` for `$V` only after step 6's backup results, then enable
     `kalillac-backup.timer`;
   * confirm the backup alerts close;
   * start the admin server with the dashboard settings.
9. **Commercial activation:**
   * `reconfigure.sh check|apply` with C1 (the E2 latch transition included). C1 allows the approved OpenAI
     long-context pricing: `KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS=272000` with its four
     `KALILLAC_PRICE_OPENAI_LONG_CONTEXT_*_USD_PER_MTOK` rates, all four required by the pricing loader with a
     numeric threshold. A failed C1 rolls back and lifts the traffic fence only once it is proven on the public path;
   * C2 (customer account recovery, billing still off), then the staging recovery attestation (RS-1);
   * after the Stripe verification and the owner's authorization to take payments, C3, with Stripe's secret key and
     webhook secret as `LoadCredential=` entries of the service (root 600 files), never in an environment file;
   * F1 (the file assistant) is not part of the launch.

Each applies with automatic rollback.

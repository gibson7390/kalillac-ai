# Incident response (Package 7)

Date: 2026-12-04. Branch `feat/ops-monitoring-reliability`, based on the commercial checkpoint `9a29737`.
Readers: the owner, the technical supervisor and the independent verifier (Codex).

This document is documentation only. Nothing in it is accepted, and writing it authorizes no action on
any environment. Every tool and command named here already exists at `9a29737`, with two exceptions that
are marked each time:

* **added on this branch:** the monitoring package (`candidate/kalillac_ops/`, `candidate/tools/ops_check.py`,
  `ops_record_recovery.py`, `ops_job.py`, `ops_api_server.py`, the launcher maintenance marker, the
  restart-policy drop-in, `deploy/ops/` and `docs/OPERATIONS_MONITORING.md`), equally unaccepted;
* **DR checkpoint:** `deploy/recovery/README.md` (disaster-recovery checkpoint `0255f64`, pending
  acceptance). It is on `feat/backup-disaster-recovery`, is not merged here, and is linked by section
  name, never copied.

Where no mechanism exists, the text says **Gap** (consolidated in section 7).

## 0. Scope

### 0.1 Which environment each runbook applies to

| Environment | What runs | Consequence for these runbooks |
| --- | --- | --- |
| Production | Release `54e38ecf`, database revision `0015_finance_ledger`. Accounts, billing, Spaces, usage, Financial Safeguards and V1 security are off. Provider attempt ceilings, the request budget and the anonymous daily limit are on (`deploy/release/releases/54e38ecf.env`). The unit `kalillac-ai-fastapi-staging.service` starts the root-only `launch-production.py`, which execs uvicorn directly (`PROCESS_ARGV` in `deploy/release/production.env`). | R1, R2, R5 (attempt ceilings only), R8 (provider keys, host access) and R10 apply. Production has no spending hold, no active ledger, no billing, no files and no backups. The maintenance marker, the singleton lease and the restart-policy drop-in belong to `candidate/kalillac_server.py`, not to production's launcher. That launcher is a deployment artifact and is not in the repository. |
| Commercial candidate | `9a29737`, migration head `0034_commercial_checkout_fence`. It is under Codex audit, has never been deployed, and hosted CI has not run. | Every runbook describes it. Use its tools exactly as audited. Never edit them to make a runbook work. |
| Staging | `deploy/staging/README.md`. It has never run (M9), and the host is undecided (decision 17). | The first place where these runbooks can be rehearsed. Stripe test mode only. |
| Isolated commercial development | `deploy/commercial/README.md` and `preflight.py` | The commercial preflight accepts only `kalillac-commercial-dev-*` deployments. It is not a production preflight. |
| Disaster recovery | `deploy/recovery/` at `0255f64` (DR checkpoint) | R3, R11 and R12 link to it. **No backup exists in any environment** (`docs/DATA-LIFECYCLE.md` §1). |

### 0.2 Monitoring vocabulary (added on this branch)

* **Health statuses:** `ok`, `degraded`, `unavailable`, `unsafe`, `maintenance`, `disabled`, `unknown`.
  In these runbooks, `unsafe` always means "contain first", and `unknown` is never read as healthy.
* **Components:** `app`, `database`, `db_pool`, `billing_pool`, `schema`, `configuration`, `filestore`,
  `storage`, `crypto`, `keys`, `billing`, `finance`, `jobs`, `backup`, `recovery`, `deployment`,
  `maintenance`, `alerting`, `monitoring`.
* **`candidate/tools/ops_check.py`:** a scheduled, read-only check that evaluates health and the alert
  rules. It writes sanitized operational events and alert notifications to a local outbox. No external
  delivery exists until the owner chooses a channel (IR-1), so today an alert reaches nobody unless the
  outbox is read. `python tools/ops_check.py run --json` prints the run's report; the latest report, open
  incidents and recent events are also served read-only by the owner operational API (`/ops/v1/...`,
  `tools/ops_api_server.py`, loopback only). Settings: `candidate/kalillac_ops/collect.py`.
* **Today's health endpoint:** `GET /api/health` returns only `{"status":"ok"}`
  (`candidate/app_fastapi_candidate.py:15502`). It shows liveness, not readiness.

### 0.3 Alert and component to runbook

| Alert rule id | Components | Runbook |
| --- | --- | --- |
| `app_unavailable` | `app`, `jobs` | R1 |
| `error_rate_elevated` | `app` | R1, then R5 or R6 by cause |
| `database_unavailable` | `database`, `db_pool`, `billing_pool` | R2 |
| (no rule) catalog or data damage | `schema` | R3 |
| `storage_capacity_low`, `storage_capacity_exhausted` | `storage`, `filestore` | R4 |
| (no rule) provider failures show as errors | `app`, `finance` | R5 |
| `billing_reconciliation_failure` | `billing`, `billing_pool` | R6 |
| `financial_safeguard_failure`, `spending_hold_active`, `provider_cost_anomaly` | `finance` | R7 |
| (no rule) credential compromise | any | R8 |
| `crypto_configuration_unsafe` | `crypto`, `keys` | R9, plus R10 when a setting is wrong |
| `deployment_configuration_unsafe` | `deployment`, `configuration`, `schema`, `maintenance`, `monitoring` | R10 (R8 when the monitoring login is over-privileged) |
| `backup_failed`, `backup_verified_missing`, `backup_age_excessive` | `backup` | R11 |
| `recovery_rehearsal_failed`, `recovery_rehearsal_overdue` | `recovery` | R12 |
| `alert_delivery_failing` | `alerting` | R13 |

## 1. Principles

### 1.1 No automatic destructive remediation

Monitoring observes and reports. It never deletes, truncates, restores, downgrades, rotates, clears a
latch, finalizes a reservation, cancels a subscription or restarts a service that refused to start. The
only automatic actions in the system are these:

* the safeguards' own refusals and latches (section 2);
* a bounded restart of a crashed process: `Restart=on-failure` in
  `deploy/staging/kalillac-staging.service.template:36-37`, and the drop-in
  `deploy/ops/kalillac-restart-policy.conf.template` (added on this branch). That drop-in never
  restarts after exit 2 (invalid configuration), 3 (duplicate instance) or 4 (maintenance);
* the automatic rollback of a failed activation (`deploy/release/activate.sh`).

Every other remediation is a manual, owner-authorized step. Run the dry run first wherever the tool has
one (`--apply` absent).

### 1.2 Never bypass a safeguard to restore availability

An outage caused by a safeguard is the safeguard working. Restore availability only by fixing the cause.

| Safeguard (where) | Never | Allowed instead |
| --- | --- | --- |
| Spending hold (`finance_ledger_admin.py`, `POST /admin/v1/spending-hold/*`) | Resume without understanding why it was paused. Write the hold table by SQL. | Owner-authorized resume after R7. |
| Unsafe latches (`candidate/FINANCIAL_SAFEGUARDS.md` §Unsafe latches) | Run `clear-latch` before the cause is corrected. Delete latch rows. Turn `KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED` off to get past a latch. That flag change is the feature's documented rollback (§Rollback), not an incident remedy. | Correct the cause, then `clear-latch` under the owner role. |
| Dollar and attempt ceilings (`kalillac_routing/provider_controls.py`, `provider_limits.py`) | Raise a ceiling, or turn `KALILLAC_PROVIDER_CEILINGS_ENABLED` off, so that refused traffic passes. Production policy requires the ceilings on (`envcheck.py`). | The owner changes budgets as a decision (decisions 1 and 2), outside the incident. |
| Closure guard (`trg_account_closure_billing_guard`, `docs/COMMERCIAL_BILLING.md`) | Disable the trigger. Write `subscription_status` by hand. Assert that a Checkout is absent. | Reconcile from Stripe. Use `checkout-attempt/resolve` with Stripe evidence. |
| Billing idempotency and unknown outcomes | Treat `outcome_unknown` as success. Retry with a new operation id or idempotency key. | Repeat the same operation id or command, which converges. |
| Migrations (`docs/COMMERCIAL_MIGRATION_RECOVERY.md`) | Edit a migration file. Run `alembic stamp` by hand. Downgrade 0030 or 0032 on a database with data. Apply improvised SQL to production first. | `commercial_schema_repair.py` (dry run first), or the reviewed isolated procedure. |
| Preflights, `envcheck.py` and the release facts | Edit the policy or the facts during an incident so that a check passes. | Fix the environment, or roll back (R10). |
| Launcher refusals (`kalillac_server.py`: exit 2 `LAUNCHER_CONFIG_INVALID`, `SINGLETON_LOCK_HELD`, the maintenance marker) | Start a second instance. Remove the singleton lease. Delete someone else's maintenance marker. Add workers. | Resolve the named setting, or the other instance. |
| Protected-file loaders (registration keyring, S and P credentials) | Loosen modes or owners so that startup passes. Substitute new key material under an old version. | Restore the exact file from custody (R9). |
| Encryption (`docs/ENCRYPTION_ACTIVATION_INVENTORY.md` §1, §17) | Enable `KALILLAC_GOVERNED_SPACES`, `KALILLAC_ACCOUNT_KEYS` or any encryption setting anywhere. | Nothing. Encryption is not active anywhere and must stay off. |
| AI response behaviour (protected) | Change the model, prompts, reasoning, retries, timeouts, search order (`KALILLAC_SEARCH_PRIMARY`/`FALLBACK`) or tool selection to work around an outage. | Wait for the provider (R5). |

### 1.3 Preserve evidence

Before any change, keep: the output and exit code of every read-only command; fixed journal markers
(codes only); `check.sh` output and `activate.sh` logs; `GET /admin/v1/audit-events`; the V1 operator
record file (`KALILLAC_V1_OPERATOR_RECORD_FILE`); the spending-hold history; and the `ops_check.py` outbox
(added on this branch). Leave in place: quarantined and rollback release directories (the release
tooling never deletes them), incomplete backup points and failed restore targets (DR checkpoint), and the
pre-repair dump (`docs/COMMERCIAL_MIGRATION_RECOVERY.md`, step 2). Never repair the only copy of a
damaged database (R3).

### 1.4 No customer content in incident records

| Allowed in the incident record | Never in the incident record |
| --- | --- |
| Alert rule ids, component and status codes, fixed markers, tool exit codes and outcome codes | Email addresses, names, message or file content, file names, prompts, responses |
| Counts, µUSD amounts from `finance_ledger_admin.py`, UTC timestamps | Stripe customer, subscription, charge or Session ids. `billing_cases.py show` prints them for dashboard lookup only. |
| Commit ids, migration revisions, deployment ids, recovery point ids | Keys, tokens, passwords, database URLs, credential file content |
| Opaque account, case or support UUIDs, **only** where a tool requires one as input (`reconcile_billing_account.py`, `v1_account_support.py`, `billing_cases.py`, `/admin/v1/accounts/{id}`) | Exception text, raw provider responses, request paths that contain ids |

Opaque ids go in a restricted operator annex. That annex has the same access rules as the repair report
in `docs/COMMERCIAL_MIGRATION_RECOVERY.md` step 4, and it never enters the review (section 5) or an
alert. `GET /admin/v1/accounts/{id}` and `v1_account_support.py export` show the email address: never
copy it.

### 1.5 Owner authorization points

The owner is the only operator today. The second column matters only once per-operator identities exist
(P2, IR-3).

| Action | Before reaching the owner? | Record that exists |
| --- | --- | --- |
| Read-only diagnosis (every dry run, report, `check.sh`, `GET` endpoint) | Yes | Tool output |
| Pause spending | Yes, as emergency containment, reported at once | Hold history (CLI) or `admin_audit_events` (API) |
| Stop a service, or place the maintenance marker (added on this branch) | Yes, for SEV1 containment, reported at once | Journal |
| Resume spending, clear a latch, `resolve-stale --apply` | No | Hold history, `finance_operator_actions` |
| Any billing `--apply`, cancellation, closure, Checkout resolution | No | Admin audit for the API. **Gap:** the CLI billing tools write no audit (`CORE_ENGINEERING_INVENTORY.md` §4.8). |
| Schema repair `--apply`, `alembic upgrade`, any restore or cutover | No | Repair report, DR receipts |
| Release activation or rollback | No ("owner go" in `deploy/release/README.md`) | Activation and rollback logs |
| Secret rotation or revocation at an issuer | No | **Gap:** no rotation record exists |
| Customer communication, refunds, counsel engagement | No | Owner's own records |

### 1.6 Relation to the frozen checkpoints

* **Commercial checkpoint `9a29737`** is frozen for Codex audit. This document changes none of its
  files, and commands that use commercial tools describe their behaviour at that commit. If audit
  corrections change a tool's usage, exit codes or outcomes, the matching runbook must be checked again.
  Under the audit rule (`CORE_ENGINEERING_INVENTORY.md` §7.3), no runbook may be "fixed" by editing
  `kalillac_billing/`, `kalillac_admin/`, `kalillac_finance/`, `kalillac_support/`, the commercial
  migrations or the preflight.
* **DR checkpoint `0255f64`** is pending acceptance. R3, R11 and R12 link to its sections by name. Until
  it is accepted and the owner decides E-8, no recovery point exists anywhere, so a step that says
  "restore" names a capability that does not exist yet, not an available remedy. Its README states that
  it grants no approval to activate production backups or restore a live environment.

## 2. Decision matrix

Postures: **CONTINUE** (serve normally), **DEGRADE** (serve with a function refused or slowed),
**REFUSE** (refuse the affected operations, fail closed), **OPERATOR** (requires operator intervention).

| # | Failure class | Posture | Automatic (where) | Manual | Gap |
| --- | --- | --- | --- | --- | --- |
| 1 | Process crash or unexpected exit 1 | CONTINUE after a bounded restart. OPERATOR once the bound is reached. | Staging unit `Restart=on-failure`, `RestartSec=5`. Bounded policy drop-in (added on this branch). | R1 | Production's restart setting is not recorded in the repository. |
| 2 | Invalid configuration | REFUSE start | `LAUNCHER_CONFIG_INVALID`, exit 2 (`kalillac_server.py`). Strict loaders and start-up checks: the registration keyring, the admin privilege check, `closure.guard_verified`, the V1 classifier. The journal names the setting, never its value. | R10 | — |
| 3 | Duplicate instance, or a lost singleton lease | REFUSE | `SINGLETON_LOCK_HELD`: exit 1 at `9a29737`, exit 3 with `KALILLAC_LAUNCHER_DISTINCT_EXITS=1` (added on this branch). `SINGLETON_LOCK_LOST` ends the process. | R1 | Production's launcher is outside the repository, so its singleton behaviour is unverified here. |
| 4 | Maintenance marker present | REFUSE start | Launcher exit 4, `MAINTENANCE_ACTIVE`, while `KALILLAC_MAINTENANCE_FILE` exists (added on this branch; `deploy/ops/maintenance.md`) | The operator removes the marker | Not used by production's launcher |
| 5 | Database unavailable | REFUSE every operation that uses the database, including provider calls | Ceiling or finance reservation impossible: `503`, no dispatch (`provider_controls.py` `CeilingUnavailable`; `FINANCIAL_SAFEGUARDS.md` failure table). Accounts: `503 account_unavailable`. Admin: `503 database_unavailable`. Webhook: `500`, left unrecorded, so Stripe redelivers. The database-held singleton lease can end the process. | R2 | — |
| 6 | Pool exhaustion | DEGRADE | Billing has its own pool of 3 and answers "busy" within 2 s. Billing transactions use `lock_timeout` 5 s and `statement_timeout` 30 s (`kalillac_billing/deadlines.py`). | R2 | — |
| 7 | Migration or catalog mismatch | REFUSE | Code refuses a database at 0030 to 0032. Migration 0033 fails closed (`COMMERCIAL_BILLING_CLOSURE_POSTCONDITION_INVALID`). The preflight accepts only `head`. The repair tool refuses `unknown` states. | R3 | — |
| 8 | Storage near full or full | OPERATOR | Per-account quota of 250 MB and 300 files. Hourly expired-file cleanup with the period D-9, 0 unless set (`docs/DATA-LIFECYCLE.md`). | R4 | No host capacity check at `9a29737` (`ops_check.py` is added on this branch). FileStore behaviour on a full disk is not documented. |
| 9 | Provider outage (OpenAI, Brave, Tavily) | DEGRADE, with responses failing as they do today | A failed response uses no customer allowance. Dispatched failures stay charged at the full reservation. | R5 | No per-provider kill switch outside protected response behaviour. |
| 10 | Spending hold paused, or unreadable | REFUSE every new paid provider admission (`503`). Admissions already in progress settle. | `finance_spending_hold` | The owner resumes (R7) | Production at 0015 has no hold |
| 11 | Unsafe latch (`overrun`, `bound_exceeded`, `headroom_exhausted`) | REFUSE the latched scope. A GLOBAL latch stops everything. | Inserted by the application, which cannot clear it. A restart does not clear it. | `clear-latch` (R7) | — |
| 12 | A day, month, provider, scope, request or account ceiling is reached | REFUSE before dispatch: `429 busy`, `422 processing_limit_reached` or `429 account_processing_limit_reached` | `provider_controls.py`, finance buckets | None. The owner decides budgets. | — |
| 13 | Ledger drift, stale reservations, provider bill above the ledger | CONTINUE, then OPERATOR | Stale reservations stay charged in full. `report` exits 3 on drift. `compare-provider` exits 6 or 7. | R7 | No automated provider-usage import and no schedule (`ops_check.py` is added on this branch). No tool repairs drifted buckets. |
| 14 | Stripe unreachable | DEGRADE billing. REFUSE uncertain changes. | `502 billing_unavailable`, `503 billing_outcome_unknown`. A closure that needs Stripe is refused with `503 billing_unavailable`. Fixed deadlines and the Checkout fence. Entitlement stays derived from the stored state. | R6 | — |
| 15 | Webhook silence | CONTINUE, then OPERATOR | Pull-only anomaly `webhook_silence` after 35 days. `period_end_passed`. | R6 | 35 days is the only built-in threshold (IR-13). |
| 16 | Closure with unresolved billing | REFUSE | Trigger SQLSTATE `KLB01` and `KLB02`; `409 billing_resolution_required` (A3) | Reconcile (R6) | — |
| 17 | Encryption or governed setting turned on | OPERATOR | **None:** `deploy/commercial/preflight.py` does not refuse `KALILLAC_GOVERNED_SPACES` (`ENCRYPTION_ACTIVATION_INVENTORY.md` §17). `crypto_configuration_unsafe` (added on this branch) only reports it. | R9, R10 | An enforced refusal (WP-9) |
| 18 | Registration key, or S or P credential, unavailable | REFUSE start | Fail-closed protected-file loader (`registration_startup.py:276`, `v1_authority.py`) | R9 | No custody or reissue procedure |
| 19 | Failed activation | CONTINUE on the previous release after the automatic rollback. OPERATOR on `ROLLBACK_INCOMPLETE`. | `activate.sh` | R10 | Rollback does not restore data |
| 20 | Backup failure | OPERATOR | DR tool fails closed and keeps the incomplete point (DR checkpoint) | R11 | No schedule. No backup exists. |
| 21 | Recovery or rehearsal failure | OPERATOR | Restores go to an isolated target only. A failed target is preserved (DR checkpoint). | R12 | No promotion or cutover procedure |
| 22 | Suspected credential compromise | OPERATOR | None | R8 | No rotation runbooks (`CORE_ENGINEERING_INVENTORY.md` §5.3) |
| 23 | Owner admin API down | DEGRADE: the CLI tools remain | Loopback-only server | R1 | — |
| 24 | Alert delivery failing | OPERATOR | Local outbox only (added on this branch) | R13 | No external channel, no uptime probe |

**Existing levers that reduce exposure without bypassing a safeguard:** the spending hold (immediate,
database-wide, no restart; it exists only from migration 0031 onward), stopping the unit (a full
outage), the maintenance marker (blocks the next start; added on this branch), and stopping the
owner admin server. Feature flags need a restart; in production they are fixed by the release facts and
`envcheck.py`, so changing one there is a release-level change. **Gap:** there is no reviewed
kill-switch procedure (`CORE_ENGINEERING_INVENTORY.md` §5.9).

## 3. Runbooks

Run every tool from `candidate/`, in the environment named. "Application environment" means the
service's own settings. "Migration environment" means the login Alembic uses. Each runbook has the same
parts: detection, containment, diagnosis (read-only first), recovery, verification, what not to do, and
the owner's part.

### R1. Application outage

**Detection.** `app_unavailable` or `error_rate_elevated`; the `app` or `jobs` component `unavailable` or
`unknown`; `/api/health` failing; or `activate.sh`'s health rule failing (3 consecutive
`{"status":"ok"}` 2 s apart, within 120 s).

**Containment.** If the outage began at an activation, go to R10. If the journal shows a refusal
(`LAUNCHER_CONFIG_INVALID`, `SINGLETON_LOCK_HELD`, `MAINTENANCE_ACTIVE`), do not force a start: the
refusal is the containment. If the process is restarting in a loop, stop the unit and record the time.

**Diagnosis.**

1. `systemctl status <unit> --no-pager`, then `journalctl -u <unit> --since <UTC time> --no-pager`. Look
   for the fixed markers `SINGLETON_LOCK_ACQUIRED`, `SINGLETON_LOCK_HELD`, `SINGLETON_LOCK_LOST`,
   `SINGLETON_LOSS_REASON`, `SINGLETON_START_FAILED`, `LAUNCHER_CONFIG_INVALID`, `REGISTRATION_V2_READY`
   (staging, `deploy/staging/README.md` §8) and `MAINTENANCE_ACTIVE` (added on this branch).
2. `curl -s http://127.0.0.1:<port>/api/health`.
3. Production only: `bash check.sh` from the release tooling package. It is read-only and reports the
   running release, flags, launcher hash and database revision. Expect `ACTIVE_54e38ecf`.
4. Run `ops_check.py` (added on this branch) and read each component. An outage is often R2 or R4.
5. The owner admin API: `GET /admin/v1/health`.

**Recovery.** Correct the named cause. In production, run `check.sh` again: anything other than
`ACTIVE_<recorded release>` is a configuration incident (R10). Then start or restart the unit once.

**Verification.** Health answers `ok` 3 times in a row; `SINGLETON_LOCK_ACQUIRED` appears in the
journal; `check.sh` reports `ACTIVE_<short>` (production); `ops_check.py` shows readiness with no
component `unknown`.

**Do not** start a second instance or use another port; delete the singleton lease; set
`WEB_CONCURRENCY` or worker flags (the launcher refuses them, `kalillac_server.py:55-66`); turn a flag
off so that start-up passes; or edit the unit or drop-ins by hand in production.

**Owner.** Notify for every unplanned outage. Customer communication is the owner's decision (section 4).

### R2. Database outage

**Detection.** `database_unavailable`; the `database`, `db_pool` or `billing_pool` component
`unavailable` and `schema` `unknown`; customers seeing `503 account_unavailable` and chat
`503 service_unavailable`; the admin API answering `503 database_unavailable`; webhook `500`s with
`WARN: STRIPE_WEBHOOK_FAILED <Type>`.

**What already happens** (fail-closed, matrix rows 5 and 6). No provider request is dispatched and no
billing write is made. Stripe redelivers failed webhooks. A killed request's reservation stays
outstanding and charged.

**Containment.** None is needed for correctness. Do not keep restarting the application: with the
database enabled the singleton lease lives in PostgreSQL, so the process exiting is expected.

**Diagnosis.**

1. The PostgreSQL service status and its server log.
2. `pg_isready -h 127.0.0.1 -p <port>`.
3. Free space on the data directory (`df -h`, `df -i`). A full volume is R4.
4. Connection pressure: `SELECT count(*) FROM pg_stat_activity`, through the deployment's
   administrative path (production: `sudo -u postgres psql`, `DB_CHECK=psql-peer`).

If the log shows checksum failures, "could not read block", invalid pages or failed crash recovery,
stop and go to R3. Do not restart again.

**Recovery.**

1. Restart PostgreSQL only when its log shows a clean stop, or normal crash recovery.
2. Start the application (R1).
3. Run `python tools/finance_ledger_admin.py report` (application environment). Outstanding
   reservations from killed processes are expected; finalize them only through R7.
4. Run `python tools/billing_reconcile_all.py` (dry run, no Stripe call). With the owner's approval,
   follow it with `--apply --expect-stripe-mode test|live`.

**Verification.** `schema`, `database` and the pools are `ok`; `alembic current` (migration environment)
shows the expected head; the finance `report` exits 0; `GET /admin/v1/health` is `ok`; the reconcile dry
run lists nothing unexplained.

**Do not** point the application at another database or a restored copy; raise pool sizes or timeouts
(the billing bounds are fixed in `deadlines.py`); widen the runtime login's grants; delete `pg_wal` files
to free space; or run `pg_resetwal`.

**Owner.** SEV1 if the database stays down. Customer communication is the owner's decision.

### R3. Database corruption, or an unexpected catalog state

**Detection.** `schema` `unsafe` or `unknown`; a preflight refusal (`database_migration_head` missing, or
a pointer to the repair tool); a repair dry run classifying the database `unknown` or
`unsupported_mixed`; `finance_ledger_admin.py report` exiting 3 (`ledger_drift`); corruption errors in
the PostgreSQL log; impossible billing states (`paying_subscription_free_entitlement` without a cause).

**Containment.**

1. Freeze writers: stop the application, the owner admin server and any operator timer. Place the
   maintenance marker (added on this branch).
2. If paid traffic is still flowing and the database is writable, pause spending first (R7).
3. Preserve evidence before any repair: a cold copy of the data directory with PostgreSQL stopped, or a
   `pg_dump --format=custom` if logical reads still work. Record its SHA-256.

**Diagnosis.**

* `python tools/commercial_schema_repair.py` (migration environment; dry run, READ ONLY): the
  classification, component states and planned steps.
* `python tools/v1_security_transition.py check`: the classifier state (`prepared` or `active`).
* The preflight for the environment: `tools/staging_preflight.py`, or
  `deploy/commercial/preflight.py --state-root …` for the isolated development profile only.
* `python tools/finance_ledger_admin.py report --json` and `python tools/owner_report.py report --json`.
* The PostgreSQL log.

An `unknown` caused by an unexpected grant, body or disabled trigger "may be tampering"
(`docs/COMMERCIAL_MIGRATION_RECOVERY.md`): open R8 in parallel.

**Recovery.**

* **A superseded migration definition** (a classified predecessor): follow the "Operator procedure" in
  `docs/COMMERCIAL_MIGRATION_RECOVERY.md`: stop writers; back up and rehearse on an isolated copy; dry
  run; `--apply --report <restricted path>`; confirm `no_repair_needed`; `alembic upgrade head`; run the
  preflight; reconcile billing if either closure count was above 0. For unsupported states, follow its
  "Recovering unsupported states".
* **Physical corruption or data loss:** follow the DR checkpoint, "Incident runbook → Database deletion
  or suspected data corruption" and "Isolated restoration procedure". **Gap:** no recovery point exists
  in any environment. Until E-8 is decided and L2 is accepted, the preserved copy is the only data.
* **After any restore, before reopening,** follow the DR checkpoint's "Erasure and credential recovery".
  Deletion requests, session revocations, password changes and support or audit rows written after the
  point are missing. Stripe is authoritative for billing: run `billing_reconcile_all.py`. The ledger
  misses post-point reservations: run `compare-provider` per provider and day.

**Verification.** The repair dry run reports `no_repair_needed`; the preflight reports
`database_migration_head` and the `head` classification; the V1 `check` reports `active` where V1 is on;
the finance `report` exits 0; the DR "Recovery verification checklist" is complete.

**Do not** edit a migration file or run `alembic stamp`; downgrade 0032 (it drops the support and audit
tables) or 0030 (it cannot restore entitlement expiries); disable the closure trigger; delete rows so
that a check passes; restore over the live database; or run any repair on the only copy.

**Owner.** Always SEV1. The owner authorizes every `--apply`, restore and cutover. Counsel is involved if
customer data was lost or altered (section 4.3).

### R4. Storage exhaustion

**Detection.** `storage_capacity_low` or `storage_capacity_exhausted`; the `storage` or `filestore`
component `degraded` or `unavailable`. A full PostgreSQL volume also shows as R2.

**Facts.** Each account is bounded at 250 MB and 300 files, expired files included. Expired files are
deleted by the application at start-up and every hour once expired for
`KALILLAC_FILES_DELETE_AFTER_EXPIRY_DAYS` (unset: 0, D-9). Production has no files feature. The release
tooling never deletes release or rollback directories under `/opt`.

**Containment.** If the PostgreSQL volume is full, also follow R2. Do not delete anything to make room.
Stopping uploads means a flag change and a restart, which is the owner's decision.

**Diagnosis.** `df -h` and `df -i` on the files root, the PostgreSQL data directory, `/opt` and `/var`;
`journalctl --disk-usage`; `python3 -B tools/data_lifecycle.py files --delete-after-expiry-days <N>`
(dry run, counts only, service identity). Report totals only: per-account folder names are opaque ids.

**Recovery,** in order of preference, each with the owner's approval:

1. Add capacity.
2. Apply the owner's retention period:
   `data_lifecycle.py files --delete-after-expiry-days <N> --apply --confirm-deployment <id>`
   (exit 3 means another cleanup holds the lock).
3. Trim the journal under the owner's log-retention decision (D-11).
4. Remove superseded release directories, keeping the active and the previous release. No tool does
   this, so it is a separate, owner-authorized change.

**Verification.** `storage` is `ok`; free space is above the alert threshold; a staging upload succeeds.

**Do not** delete customer files, folders or `*.tmp` uploads in progress by hand; delete `pg_wal`;
delete recovery points (the DR CLI has no deletion command by design); truncate `finance_reservations`;
or shorten a retention period without the owner.

**Owner.** Capacity spending and the retention periods (D-9, D-11).

### R5. Provider outage (OpenAI, Brave, Tavily)

**Detection.** `error_rate_elevated`; the provider's status page or notices to the owner; rising
`stale_reservation` or `provider_near_ceiling` in `GET /admin/v1/anomalies`.

**Frozen.** Model selection (`OPENAI_MODEL_ALLOWED=gpt-6-luna`), prompts, reasoning, retries, timeouts,
the search order Brave then Tavily (`FLAG_VALUES`) and response formatting. Nothing here changes them.

**What already happens.** A failed response uses no customer allowance. Each dispatched attempt stays
charged at its full reservation, so an outage raises ledger exposure without raising the provider's
bill. Attempt ceilings bound retries in production.

**Containment.** None is required for correctness. If charged failures are consuming the day's budget,
the owner may pause spending (R7; commercial and staging only). In production the only lever is
stopping the service.

**Diagnosis.** The provider's status page (owner, in a browser); journal codes;
`python tools/finance_ledger_admin.py report` (provider exposure, outstanding reservations);
`GET /admin/v1/finance`. Authentication failures from a provider point to a revoked or compromised key:
go to R8.

**Recovery.**

1. Wait for the provider.
2. Afterwards, with the owner's approval:
   `python tools/finance_ledger_admin.py resolve-stale --older-than-hours <N>` (dry run), then `--apply`.
   Choose N well above the longest request; a file request may take 600 s.
3. Once the provider's usage page has updated, run
   `compare-provider --provider <p> --day <YYYY-MM-DD> --provider-usd <amount>`. Exit 7 (ledger above the
   provider) is expected after an outage.

**Verification.** The error rate is back to normal; no stale reservations remain; `compare-provider` is
within tolerance, or the drift is explained in the review.

**Do not** change the model, prompts, retries, timeouts, search order or tool selection; raise ceilings
to absorb retries; or swap keys or provider accounts outside R8.

**Owner.** Whether to pause; customer communication.

### R6. Billing outage (Stripe unreachable, webhook silence)

**Detection.** `billing_reconciliation_failure`; the `billing` or `billing_pool` component; the anomalies
`webhook_silence`, `period_end_passed`, `paying_subscription_free_entitlement` and
`stale_pending_checkout`; the journal markers in `kalillac_billing/router.py`:
`WARN: STRIPE_CHECKOUT_FAILED`, `STRIPE_WEBHOOK_FAILED <Type>`, `STRIPE_WEBHOOK_CONFLICT`,
`STRIPE_WEBHOOK_MODE_MISMATCH`, `STRIPE_WEBHOOK_INVALID_SUBSCRIPTION_STATE`.

**What already happens** (`docs/COMMERCIAL_BILLING.md`). Checkout, cancel and resume answer
`502 billing_unavailable`; a change Stripe may have applied answers `503 billing_outcome_unknown`. A
closure that needs Stripe is refused with `billing_unavailable`. A failed webhook is left unrecorded, so
Stripe redelivers it; Kalillac adds no network retry of its own. Paid access still ends at the stored
period boundary.

**Containment.** None is needed for correctness. Classify the webhook answer: `400 invalid_signature` in
bulk suggests a wrong or rotated webhook secret (R8, R10); `400 livemode_mismatch` is a configuration
incident (R10).

**Diagnosis.**

* The Stripe dashboard (owner): API status, and the webhook endpoint's delivery attempts.
* `python tools/billing_reconcile_all.py [--include-active]`: a dry run with no Stripe call. It prints
  categories per account UUID, which go in the annex.
* `GET /admin/v1/anomalies` and `GET /admin/v1/subscriptions/summary`.
* Staging: the Cloudflare Access webhook exception (`deploy/staging/CLOUDFLARE-ACCESS.md`).

**Recovery** (after Stripe answers again).

1. Let Stripe redeliver.
2. `python tools/billing_reconcile_all.py --apply --expect-stripe-mode test|live` (exit 3 to 8 is the
   worst outcome; 7 pending and 8 escalated are holds, never success).
3. Per remaining account, `reconcile_billing_account.py <uuid> --expect-stripe-mode … --apply`. Repeat
   any `outcome_unknown` with the same operation id.
4. Resolve escalated Checkouts only through `POST /admin/v1/accounts/{id}/checkout-attempt/resolve`, with
   Stripe evidence. Review `python tools/billing_cases.py list`.

**Verification.** The reconcile dry run lists nothing unexplained; no critical billing anomaly remains;
the webhook endpoint shows successful deliveries.

**Do not** write `account_billing` or entitlements by SQL; grant paid access by hand as compensation
without the owner (manual grants surface as `paid_without_paying_subscription`); replay or forge webhook
payloads; weaken signature or mode checks; use a new operation id for an unknown outcome; or assert that
a Checkout is absent.

**Owner.** Refunds and final charges (D-4); disputes; customer communication.

### R7. Financial exposure anomaly

**Detection.** `financial_safeguard_failure`, `spending_hold_active` or `provider_cost_anomaly`; the
`finance` component; `GET /admin/v1/finance` and `GET /admin/v1/anomalies` (`source: finance`);
`finance_ledger_admin.py report` exit 3; `compare-provider` exit 6 or 7.

**Containment** (when exposure is not understood): pause spending. Admissions already in progress settle,
and every later one is refused with `503`. Use either path:

* `python tools/finance_ledger_admin.py pause-spending --apply` (migration environment, owner role);
* `GET /admin/v1/spending-hold`, then `POST /admin/v1/spending-hold/pause` with
  `{"operation_id": "<new uuid>", "expected_revision": <revision>}`.

Production (revision 0015) has no hold. There, the only lever is stopping the service (owner).

**Diagnosis and resolution by kind** (`kalillac_db/repositories/finance_admin.py`, `anomalies`):

| Kind or signal | Automatic state | Diagnosis | Resolution |
| --- | --- | --- | --- |
| `latch` (critical), with `overrun` (critical) | The scope refuses everything. GLOBAL stops all spending. | `report --json`: scope, reason, time. Check the configured prices, `KALILLAC_FINANCE_OPENAI_INPUT_OVERHEAD_TOKENS` and any non-default service tier. | Correct the cause by an owner-approved configuration change. Then run `clear-latch --scope global\|free\|paid --expect-reason overrun\|bound_exceeded\|headroom_exhausted --apply` (migration environment). Exit 5 means no such latch. |
| `ledger_drift` (critical); `report` exits 3 | None | Preserve the `report --json`. Treat it as a possible R3 (a bug or tampering). | Keep spending paused. **Gap:** no tool repairs buckets. Escalate to engineering and Codex. |
| `stale_reservation` (warning) | Already charged in full | Process deaths (R1) or a provider outage (R5) | `resolve-stale --older-than-hours <N>` dry run, then `--apply` with the owner's approval. Exposure is unchanged. |
| `scope_near_ceiling`, `provider_near_ceiling`, `account_near_ceiling` | Refusal at the ceiling is automatic | Is the traffic expected? | None. Budget changes are owner decisions 1 and 2. |
| `compare-provider` exit 6 (the provider bill is above the ledger) | None | Spend the ledger did not see: a key used outside Kalillac, or an unpriced path | Pause, then open R8 for the provider key |
| `compare-provider` exit 7 (the ledger is above the provider) | None | Expected with Tavily's worst-case pricing, unknown outcomes or usage not yet reported | Record it. No action. |
| `spending_hold` (warning) | Admits nothing | Was it intended? Check the hold history (CLI) and `GET /admin/v1/audit-events` (API). | An unexplained pause means R8. The owner resumes. |
| `configuration` (info, `ceilings_unavailable`) | — | The finance configuration cannot be loaded | R10 |

**Recovery.** Resume only with the owner's approval, by `resume-spending --apply` or
`POST /admin/v1/spending-hold/resume` with a fresh revision.

**Verification.** `report` exits 0; no critical finance anomaly remains; `compare-provider` is within
tolerance or explained; the hold is in the intended state.

**Do not** resume to restore availability; clear a latch before its cause is corrected; raise ceilings
during the incident; edit any `finance_*` table; turn Financial Safeguards off; or run `resolve-stale`
with a window shorter than the longest request.

**Owner.** Resume, `clear-latch`, `resolve-stale --apply` and budgets.

### R8. Suspected credential compromise

**Detection** (no single alert). `compare-provider` exit 6; an unexplained hold change or admin audit
event; a catalog `unknown` from grants or bodies; bursts of `invalid_signature`; a protected-file mode or
owner change reported by a preflight; notices from Stripe or a provider.

**Containment.**

1. Preserve the audit events, operator record, hold history, journal codes and the `stat` metadata of
   secret files (mode, owner, mtime; never content).
2. Limit the damage: pause spending (provider keys); stop the owner admin server (admin token); stop the
   unit when database logins or host access are suspected.
3. Revoke at the issuer. This is the owner's action in each dashboard.

If anything that can read customer data is suspected (the runtime, migration or registration logins,
the owner role, root on the host, a backup age identity), assume all content was readable:
conversations, messages, Space content, files and emails are stored in plaintext
(`ENCRYPTION_ACTIVATION_INVENTORY.md` §1). Go to section 4.3.

**Secret inventory** (`CORE_ENGINEERING_INVENTORY.md` §5.3, extended with the classes the deploy files
name):

| Secret class | Where it lives | Existing steps | Gap |
| --- | --- | --- | --- |
| Stripe secret key | Staging: `DIR/private/stripe_secret_key` (0600). Commercial settings. | Roll in the Stripe dashboard, install the file, restart. The application refuses a key of the wrong mode. | No rotation runbook |
| Stripe webhook secret | Staging: `DIR/private/stripe_webhook_secret`. Production: the root-only file named by `LoadCredential=stripe_webhook_secret:` in the service's drop-in | Rotation runbook: [`STRIPE_TEST_MODE_SETUP.md` §5](STRIPE_TEST_MODE_SETUP.md#5-webhook-signing-secret-rotation). It covers the roll with an overlap (Stripe signs with both secrets until the old one expires, and verification accepts any matching `v1`), the atomic install, the restart, verification with `tools/stripe_webhook_check.py` and a real event, the expiry, and rollback. An old secret alone produces `invalid_signature`. | Not yet rehearsed on staging. Each use needs the owner's authorization. |
| OpenAI, Brave, Tavily keys | Staging: `DIR/private/provider-keys.env`. Production: the service environment, with `BRAVE_API_KEY` set by the root-only launcher (`LAUNCHER_ENV_VARS`). | Revoke at the provider. Pause spending first. | No rotation runbook. How a changed value meets `envcheck.py`'s next-start equality and the pinned launcher hash is undocumented. |
| Resend API key | Staging: `provider-keys.env` (`KALILLAC_RESEND_API_KEY`) | Revoke at Resend | No rotation runbook |
| Runtime login password | `DIR/private/kalillac_db_password` (systemd `LoadCredential`) | None | No rotation runbook |
| Migration login | `DIR/private/migration-login.json` | None | No rotation runbook |
| Registration login and activation files | `DIR/protected/registration-credential.json`, `registration-activation.json` (+ evidence) | A rotation is exercised by `tools/verify_registration_bootstrap.py` ("matched restart rotation accepts fresh credential") | No operator runbook |
| S and P credentials | `DIR/protected/v1-service-credential.json`, `v1-operator-credential.json` (0440), bound to the database instance and deployment | `v1_security_transition.py rollback --apply` makes S and P NOLOGIN. That takes the account service down. Owner decision. | No reissue or rotation procedure |
| Registration keyring | `DIR/protected/registration-keyring.json` | Holds up to 8 versions (`registration_crypto.py:66-89`) | No re-encryption or rotation tool (`ENCRYPTION_ACTIVATION_INVENTORY.md` §7) |
| Admin token | Configured only as `KALILLAC_ADMIN_TOKEN_SHA256` | Configure a new digest, then restart `owner_admin_server.py` | No procedure beyond that. One shared token, no identities (§4.9). |
| Admin database URL | `KALILLAC_ADMIN_DATABASE_URL`, or `kalillac_admin_database_url` in `$CREDENTIALS_DIRECTORY` | None | No rotation runbook |
| Transition admin URL file | `DIR/protected/transition-admin-url`, deleted after step 7 (`deploy/staging/README.md`) | Its presence after the transition is itself a finding | — |
| Commercial version login | `KALILLAC_COMMERCIAL_DB_VERSION_PASSWORD` (isolated development) | None | No rotation runbook |
| DR age identity, signing key, `allowed_signers`, custody index | Outside the collection (DR checkpoint) | DR checkpoint, "Key loss" | Custody is undecided (E-8) |
| Host and edge access (SSH root, Cloudflare, DigitalOcean, the Stripe dashboard login) | Outside the repository | Issuer controls | Not in the repository |
| Content-encryption keys | **Do not exist** | — | — |

**Diagnosis.** `GET /admin/v1/audit-events`; the operator record file; `finance_ledger_admin.py report`;
`commercial_schema_repair.py` (dry run); `v1_security_transition.py check`; the issuers' own access logs
(owner).

**Recovery.** Rotate only by an owner-approved procedure. Where the table says "No rotation runbook",
write and review that runbook first, and rehearse it on staging unless the owner accepts the risk of an
unrehearsed rotation.

**Verification.** The old credential is refused; the new one works; preflights pass; `check.sh` shows no
drift (production).

**Do not** paste secrets into records or chat; loosen file modes; reuse old key versions; run
`provision_deployment.py` against a live deployment (it refuses anyway); delete audit or record files; or
enable encryption.

**Owner.** Every revocation and rotation. Counsel (section 4.3).

### R9. Cryptographic key unavailability

**Detection.** `crypto_configuration_unsafe`; the `crypto` component `unsafe` or `unavailable`; a
start-up refusal that names a protected-file setting.

| Key | Effect when unavailable | Recovery that exists | Gap |
| --- | --- | --- | --- |
| Registration keyring (`KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE`, `registration_startup.py:276`) | Start-up is refused with registration v2 on. Pending registration emails (at most 24 h, then deleted) cannot be read. | Restore the exact file from custody, with root:group 0440 | No custody or escrow procedure. Impact beyond pending intents is not analysed here. |
| S and P credentials | The V1 authorities, and start-up with V1 security on, are refused | Restore the exact file. The files are bound to the database instance and deployment. | No reissue procedure (R8) |
| Admin token | The admin API answers `401` | A new digest, then a restart | — |
| DR age identity, signing key, application keys | Points cannot be decrypted, trusted or verified | DR checkpoint, "Key loss" and "Encryption-aware recovery" | Custody (E-8) |
| Content-encryption keys | **Do not exist.** `KALILLAC_ACCOUNT_KEYS` is not read at this head. The synthetic keyring must never protect real data. | — | — |

**Containment.** Leave refused services refused. If `crypto_configuration_unsafe` reports an encryption
or governed setting turned on (`KALILLAC_GOVERNED_SPACES`, `KALILLAC_ACCOUNT_KEYS`,
`KALILLAC_CONTENT_KEYRING_*`), treat it as an unapproved configuration (R10) and, with the owner,
restore the approved configuration.

**Diagnosis.** The journal line names the setting; `stat` the file (owner, group, mode, mtime); compare
against `deploy/staging/README.md` §4 and `provision_deployment.py` (`PROTECTED`).

**Recovery.** Restore the exact file and version. Never generate replacement material under an existing
version, and never rewrap restored content blindly (DR checkpoint, "Key loss").

**Verification.** Start-up succeeds (`REGISTRATION_V2_READY`); the `crypto` component is `ok`.

**Do not** loosen modes; copy key material into a record; or enable encryption as a "fix".

**Owner.** Custody decisions. Any loss of key material also goes to counsel when customer data is
affected.

### R10. Failed deployment

**Detection.** `deployment_configuration_unsafe`; the `deployment`, `configuration` or `schema`
component; the output of `activate.sh` and `check.sh`.

| Outcome | Meaning | Action |
| --- | --- | --- |
| `FAILED_BEFORE_PRODUCTION_CHANGE` | Nothing changed | Read the log, fix, stage again. SEV4. |
| `ROLLBACK_RECOVERED` | The previous release is serving and fully verified | `check.sh` should show `ACTIVE_<previous>`. Investigate before retrying. |
| `ROLLBACK_INCOMPLETE` | The rollback restart was refused or failed verification, for example under configuration drift | **SEV1.** Stop. Do not retry. Preserve the logs. Run `check.sh` read-only. Owner. |
| `NOT_READY` from `check.sh` | Unverified state | Stop, and read its reason |
| A problem found after a successful activation | — | Owner go: `ROLLBACK_DIR=<printed by activate.sh> bash rollback.sh` |
| Staging or commercial V1 transition | — | `v1_security_transition.py rollback --apply` in the same context. Never start an older application (`deploy/staging/README.md` §7). |

**Rollback does not restore data.** The release tooling never migrates (`deploy/release/README.md`), and
the DR checkpoint states that service rollback restores neither PostgreSQL nor FileStore. Code from this
release refuses a database at 0030 to 0032, and an older binary refuses an active V1 latch, so a schema
change needs a forward migration or a verified restore (`deploy/commercial/README.md`). Downgrades lose
data: 0030's cannot restore entitlement expiries, 0032's drops the support and audit tables, and 0034's
is refused while attempts are fenced or escalated.

**Do not** edit `envcheck.py`, `production.env` or the release facts so that a check passes; edit
drop-ins by hand; restart under `NeedDaemonReload=yes`; delete quarantined or rollback directories; or
downgrade the database as part of a code rollback.

**Owner.** Every activation and rollback ("owner go").

### R11. Backup failure

**Detection.** `backup_failed`, `backup_verified_missing` or `backup_age_excessive`; the `backup`
component.

**Facts.** No backup exists in any environment. The tooling is at the DR checkpoint, pending acceptance.
The schedule, the RPO and therefore the age threshold are owner decisions (E-8, IR-6). Until those
exist, these alerts report the gap itself. Monitoring learns of a backup only when its outcome line is
recorded: every `create`, `inspect` and `restore` run of the DR tool is piped through
`tools/ops_record_recovery.py <operation>` (it passes the output through unchanged and records only the
fixed status code and times). A run whose output was not recorded is invisible to monitoring, so an
unrecorded success still shows as `backup_verified_missing`; record it, never edit the ledger.

**Procedure.** Follow the DR checkpoint:

* "Incident runbook → Backup failure": keep the incomplete point and the earlier verified points, record
  the fixed code, retry with a fresh point id, and treat an unavailable verifier or off-host receipt as
  a failed verification;
* "Operator procedure for backups", steps 3 (writer fence), 5 (dry run and authorized apply) and 6 (both
  inspections).

This document adds: a writer fence is a maintenance window, which needs the maintenance marker (added on
this branch) and the owner's approval; a capacity cause is R4; a key cause is R9.

**Do not** delete incomplete points; reuse a point id; keep the age identity in the collection; or copy
credential trees into FileStore.

**Owner.** Notify when the approved RPO is exceeded.

### R12. Recovery failure

**Detection.** `recovery_rehearsal_failed` or `recovery_rehearsal_overdue`; the `recovery` component.

**Procedure.** Follow the DR checkpoint: "Isolated restoration procedure" step 5 (preserve the failed
target, and start a new rehearsal with a new cluster and target id), "Recovery verification checklist",
"Key loss", "Erasure and credential recovery", "Encryption-aware recovery" and "Destructive operation
controls".

A failed or overdue rehearsal means the recovery capability is unproven; report it as such. **Gap:** the
DR checkpoint "does not automate promotion or production recovery", and no cutover procedure exists. A
real recovery therefore stops at a verified isolated restore until the owner authorizes a cutover.

**Do not** reuse or delete a failed target; restore into a live environment; or point a deployment at a
rehearsal root.

**Owner.** RTO and RPO, and every cutover.

### R13. Alert delivery failure

**Detection.** `alert_delivery_failing`; the `alerting` component.

**Facts.** `ops_check.py` (added on this branch) writes to a local outbox. No external channel
exists until IR-1, and no external uptime probe exists (L3).

**Response.** Run `ops_check.py` by hand and read the outbox. Check the timer that schedules it. Record
the period during which alerts were not seen.

**Do not** disable rules to silence them, or add customer data to alert text to debug them.

## 4. Severity and communication

### 4.1 Severity

Response-time targets are an owner decision (IR-2).

| Level | Criteria (any one) | Examples |
| --- | --- | --- |
| SEV1 | Uncontrolled money exposure. Suspected credential compromise or data exposure. Data loss or corruption. A full outage. `ROLLBACK_INCOMPLETE`. | A GLOBAL latch with exposure unexplained; `compare-provider` exit 6; R3; R8 |
| SEV2 | A core function is unavailable, or a safety capability is missing, with no data at risk yet | A Stripe outage; a provider outage; a backup failed beyond the RPO; a failed recovery rehearsal |
| SEV3 | Degraded, with a safe workaround or an automatic refusal in effect | Near-ceiling warnings; stale reservations; storage low; webhook silence without paying impact |
| SEV4 | Informational | `FAILED_BEFORE_PRODUCTION_CHANGE`; `compare-provider` exit 7 with a known cause |

### 4.2 Who is notified

* **The owner only**, until the owner decides otherwise (IR-1, IR-3). Alerts carry only fixed codes and
  counts (section 1.4).
* **Customer communication is the owner's decision:** whether to communicate, the channel and the
  wording. Until then nothing is said to customers, and nothing is promised: no cause, no timeline, no
  refund, no credit, no data statement. There is no status page, and support has no outbound reply to
  customers (`CORE_ENGINEERING_INVENTORY.md` §4.5).
* **Contact with Stripe, the AI providers, Resend, Cloudflare or the host** is made by the owner.

### 4.3 Possible notification duties (for counsel)

Flag to counsel, and record the UTC time the owner became aware, whenever any of these occurs:

* unauthorized access to customer data is suspected (all content is plaintext);
* customer data was lost or altered (R3 without a recovery point);
* a credential that reads customer data is compromised (R8);
* email was misdirected through Resend;
* identifiers were exposed through the public access log. Uvicorn's default access log records request
  paths that contain file, Space and conversation ids (`CORE_ENGINEERING_INVENTORY.md` §5.8).

This document draws no legal conclusion about whether, when or to whom notice is due. Some regimes
count deadlines from awareness, so record that time and preserve the evidence. The legal review is on
the unmerged `docs/legal-review-v1`. Kalillac stores no card details: the billing tools print none, and
payment runs through Stripe Checkout and the Stripe Portal. Whether Stripe-held data is in scope is also
for counsel.

## 5. Post-incident review template

Fill it with fixed values only (section 1.4). Opaque ids stay in the restricted annex, which this review
references only by its storage location.

```text
INCIDENT-ID:            IR-<YYYYMMDD>-<n>
SEVERITY:               SEV1 | SEV2 | SEV3 | SEV4   (initial -> final)
ENVIRONMENT:            production | staging | commercial-dev | other: <name>
RELEASE / COMMIT:       <short sha>        MIGRATION REVISION: <revision>
DETECTED (UTC):         <timestamp>        BY: <alert rule id | component | owner | provider notice>
OWNER AWARE (UTC):      <timestamp>
CONTAINED (UTC):        <timestamp>        RESOLVED (UTC): <timestamp>
ALERT RULES FIRED:      <ids>
COMPONENT STATUSES:     <component>=<status>, ...
RUNBOOK(S) USED:        R<n>, ...
DECISION-MATRIX ROW(S): <n>, ...
AUTOMATIC RESPONSES:    <refusal / latch / hold / restart / rollback codes observed>
MANUAL ACTIONS:         <time> <tool> <subcommand> <dry-run|apply> exit=<code> outcome=<code>
SAFEGUARDS TRIGGERED:   <hold | latch scope+reason | ceiling | closure guard | preflight | launcher exit>
SAFEGUARDS BYPASSED:    none   (anything else is a finding in itself)
COUNTS:                 accounts affected=<n>  requests refused=<n>  reservations finalized=<n>
MONEY (uUSD):           exposure delta=<n>  provider drift=<n> (compare-provider exit <code>)
DATA IMPACT:            none | unavailable | lost | altered | possibly exposed   (no content)
RECOVERY POINT USED:    none | <point id> (DR)   DATA LOST WINDOW: <from>-<to> UTC
EVIDENCE PRESERVED:     <list of evidence kinds and storage location, not content>
RESTRICTED ANNEX:       none | <storage location>
CUSTOMER COMMUNICATION: none | owner-decided on <date>   (no text here)
COUNSEL FLAGGED:        no | yes on <date>
ROOT CAUSE CODE:        <short fixed phrase>
CONTRIBUTING GAPS:      <gap ids from section 7>
FOLLOW-UPS:             <package or decision id> owner=<role> due=<date>
REVIEWED BY:            <role>   ACCEPTED BY OWNER: <date>
```

## 6. Open owner decisions specific to incident response

| # | Decision | Why it blocks |
| --- | --- | --- |
| IR-1 | The alert channel and recipient (L3, CORE §8) | Until then, alerts stay in a local outbox |
| IR-2 | On-call expectations and response targets per severity | Section 4.1 has none |
| IR-3 | Who besides the owner may contain (pause, stop, maintenance marker), and per-operator identities (P2) | Section 1.5 |
| IR-4 | The customer-communication policy and channel; the support contact shown when the portal fails (CORE §8) | No status page and no outbound support reply |
| IR-5 | Counsel engagement and the breach-assessment process; merging or replacing `docs/legal-review-v1` | Section 4.3 |
| IR-6 | RPO, RTO, backup schedule, retention, off-host location and key custody (E-8) | Thresholds for `backup_age_excessive` and `recovery_rehearsal_overdue`; R3, R11, R12 |
| IR-7 | Where incident records and annexes live, and how long they are kept; log retention (D-11); the public access log | Sections 1.3, 1.4 and 5 |
| IR-8 | Whether to build a reviewed per-provider kill switch that does not touch protected response behaviour | R5 has no lever other than the hold or a stop |
| IR-9 | Production's launcher and restart policy: whether production adopts `kalillac_server.py` with the maintenance marker and the restart-policy drop-in | Matrix rows 1, 3 and 4 |
| IR-10 | The order in which secret-rotation runbooks are written (R8 table), and custody of the registration keyring and the S and P credentials | R8, R9 |
| IR-11 | The standing `resolve-stale` window, and whether finalizing stale reservations needs per-incident approval | R5, R7 |
| IR-12 | The production data path (0015 to 0034, or fresh provisioning). Only then does production get the spending hold and the account ceilings. | Matrix row 10 |
| IR-13 | A shorter webhook-silence threshold for `ops_check.py` than the admin API's fixed 35 days | R6 |
| IR-14 | Whether a pre-restart `check.sh` and owner go are required for every plain restart in production | R1 |

## 7. Gaps consolidated

| Id | Gap | Where it bites | Package |
| --- | --- | --- | --- |
| G-1 | No backup and no restore capability in any environment. DR is pending acceptance. | R3, R11, R12 | L2 |
| G-2 | No rotation runbook for any secret class, and no compromise procedure | R8, R9 | L3, WP-2, WP-6 |
| G-3 | No enforced refusal of encryption or governed flags | Matrix row 17 | WP-9 |
| G-4 | No host-capacity check at `9a29737`, and FileStore behaviour on a full disk is undocumented | R4 | L3 (`ops_check.py`, added on this branch) |
| G-5 | No reviewed feature kill-switch procedure. Flags need a restart and a release-policy change in production. | Section 2 | L3 |
| G-6 | No tool repairs ledger drift | R7 | Engineering, after the audit |
| G-7 | The CLI billing tools write no audit row | Section 1.5 | C1.3, P1 |
| G-8 | No external alert channel and no uptime probe | R13 | L3, IR-1 |
| G-9 | Production's launcher and restart policy are not in the repository, so the singleton and the maintenance marker are unverified there | R1, matrix rows 1, 3 and 4 | IR-9 |
| G-10 | No promotion or cutover procedure after an isolated restore, and no erasure replay (L4) | R3, R12 | L2, L4 |
| G-11 | No per-operator identities or scopes, and one admin token | Sections 1.5 and R8 | P2 |
| G-12 | Production has no spending hold, ledger enforcement or account ceilings | R5, R7 | IR-12 |
| G-13 | No automated provider-usage import | R7 | L3 (scheduled checks only) |

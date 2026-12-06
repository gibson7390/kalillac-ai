# Operational monitoring, reliability and incident management

Date: 2026-12-04. Branch `feat/ops-monitoring-reliability`, based on commit `9a29737` (the commercial checkpoint,
reserved for its own verification and not modified). Readers: the owner, the technical supervisor and the
independent verifier.

Nothing here is accepted, activated or deployed. Every new behaviour is off by default, and nothing contacts
production, a provider, Stripe, an external alert service or an existing database. Incident procedures are in
[INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md). The security and privacy review is in
[OPS_SECURITY_REVIEW.md](OPS_SECURITY_REVIEW.md).

## 1. Base commit and isolation

| Item | Decision |
| --- | --- |
| Base | `9a29737` (commercial head, migration head `0034_commercial_checkout_fence`). Monitoring needs this commit's database head, billing pool (`get_billing_session_factory`, A4), admin privilege model and finance reads (`finance_admin.anomalies`). |
| Disaster recovery | Checkpoint `0255f64` (`feat/backup-disaster-recovery`) is **not** stacked under this branch. Monitoring consumes only its documented output contract: one JSON line per command, `{"status": <fixed code>, ...}`. It never imports or runs that code (see §6). |
| Worktree | `tmp/kalillac-ops-monitoring`, separate from both checkpoints' working trees, which are untouched. |
| Migrations | None. The monitoring login is a reviewed SQL template, not a migration, so it cannot collide with the commercial program's next revision number. |

## 2. What existed before (not duplicated)

* `GET /api/health` returns only `{"status":"ok"}`. The release tooling compares that exact body
  (`deploy/release/production.env`: `HEALTH_BODY`, `HEALTH_STABLE_CHECKS=3`), so it is **unchanged**. It shows
  liveness only.
* `/admin/v1/health`, `/overview`, `/finance`, `/anomalies`, `/spending-hold` and `/audit-events` belong to the owner
  administration API (`kalillac_admin`, under review). Monitoring links to them for detail and repeats none of them.
* `tools/owner_report.py` (counts) and `tools/finance_ledger_admin.py` (ledger report and drift) stay the operator's
  detailed tools.
* The launcher `candidate/kalillac_server.py` provides the singleton lease, `SingletonMonitor`, `FatalShutdown`, the
  `SINGLETON_*` and `LAUNCHER_CONFIG_INVALID` markers and exit statuses. The recovered preview's
  `tools/preview_supervisor.py` depends on those markers and statuses, so their defaults are unchanged (§7).
* The runtime role is denied `SELECT` on `alembic_version` by design. The schema check therefore needs its own login
  (§5).
* There were no metrics, alerts, structured operational events or incident runbooks. The access log recorded path
  ids (core inventory §4.6–4.9 and §5.8–5.11).

## 3. Architecture

```
 public application (flag-gated)            operator host                               owner (SSH)
 ─────────────────────────────────          ──────────────────────────────────          ───────────────
 MetricsMiddleware (pass-through) ─┐
 in-process readiness checks ──────┼─► <state>/metrics-snapshot.json ─┐
 GET /api/ready  {"status": word}  │                                  │
 GET /api/health (unchanged)       │   tools/ops_check.py (timer) ◄───┘
                                   │     ├─ GET /api/health on loopback
                                   │     ├─ monitoring DB login (verified, read-only)
                                   │     ├─ storage, job heartbeats, recovery ledger
                                   │     ├─ alert evaluation ─► <state>/outbox/*.json (local only)
                                   │     ├─ events ─► <state>/events.jsonl (bounded)
                                   │     └─ report ─► <state>/latest-report.json
                                   │   tools/ops_api_server.py (127.0.0.1:8071) ─────────────► /ops/v1/*
 DR tool output ─► tools/ops_record_recovery.py ─► <state>/recovery-ledger.jsonl
 scheduled job  ─► tools/ops_job.py ─► <state>/heartbeats/<job>.json
```

Modules (`candidate/kalillac_ops/`):

| Module | Role |
| --- | --- |
| `model.py` | Statuses, components, overall states. The sanitizer: only fixed codes, setting names, numbers, booleans and UTC timestamps can enter any record. Hex runs, digit-bearing tokens, emails, paths and free text are refused. |
| `health.py` | Bounded check runner (thread per check, per-check and total budgets, no restart of a check still in flight, exception text discarded), classification, `CachedReadiness`. |
| `checks.py` | The component checks (§4). |
| `metrics.py` | Closed-label registry, pass-through ASGI middleware, snapshot writer, error-ratio deltas. |
| `integration.py` | The only hook into the application (flags, `/api/ready`, middleware, snapshot). |
| `events.py` | Structured operational events and the bounded event log. |
| `alerts.py` | Rules, deduplication, incident grouping, flood control, delivery with retries, local outbox. |
| `jobs.py` | Job heartbeats. |
| `recovery_status.py` | DR outcome ledger and its interpretation. |
| `monitor_role.py` | The monitoring login's privilege verifier and admin-activity counts. |
| `collect.py` | One monitoring run (used by `tools/ops_check.py`). |
| `api.py` | Owner operational API documents, authorization and a minimal ASGI app. |
| `storefile.py` | Atomic JSON replace and bounded JSON-lines append in a private directory (mode 0600, links refused, torn lines skipped). |

## 3a. Monitoring user (finding F-1, closed)

Monitoring runs as its own system user `<OPS_USER>` (group `<OPS_GROUP>`), never as the application's service
user:
* monitoring's state (`/var/lib/<UNIT_NAME>-ops`, systemd `StateDirectory`, 0700) holds the alert state,
  outbox, events, recovery ledger, report and monitoring's own job heartbeats. The application cannot write it,
  so a compromised application can no longer suppress, forge or clear an alert;
* the application writes only its own outputs, its metrics snapshot and its jobs' heartbeats, into
  `<STATE_DIR>/ops` (owner `<SERVICE_USER>`, group `<OPS_GROUP>`, mode 2750), with
  `KALILLAC_OPS_SNAPSHOT_GROUP_READABLE=on` so they are written 0640 (no other mode can be requested);
  ops_check reads them through `KALILLAC_OPS_APP_SNAPSHOT_DIR`, read-only;
* the application can still lie about itself in its snapshot (its in-process readiness and counters). That is
  inherent to a self-report and is why the external probe, the database checks through the monitoring login,
  storage, backup evidence and the alert rules are all computed by monitoring itself;
* `ops_record_recovery.py` and `ops_forward_outbox.py` run as `<OPS_USER>` too
  (`runuser -u <OPS_USER> -- env KALILLAC_OPS_STATE_DIR=/var/lib/<UNIT_NAME>-ops ...`).

## 3b. External alert delivery (owner decision OPS-1)

`tools/ops_forward_outbox.py` (unit and timer templates `kalillac-ops-forward.*`, settings
`deploy/ops/alert-delivery.env.example`) sends each outbox notification once to ONE configured channel: an
HTTPS webhook or an SMTP relay. No provider is chosen or contacted: the default `KALILLAC_OPS_DELIVERY=none`
sends nothing. What leaves the host is rebuilt from an allowlist (ids, times, rule ids, severities, changes);
a file that does not fit is moved to `outbox-rejected/`. A failed send stays queued and the run exits 1;
wrapped in `ops_job.py --job alert_forward`, a failing channel also shows as a failed job.

The launch-minimum alerts: service unavailable (`app_unavailable`, `database_unavailable`), backup failure
(`backup_failed`, `backup_verified_missing`, `backup_age_excessive`) and financial safeguard failure
(`financial_safeguard_failure`, `spending_hold_active`, `provider_cost_anomaly`). A host that is down sends
nothing, so an external check of `/api/health` from outside the host is owner decision OPS-11.

## 4. Health model (package 1)

Statuses: `ok`, `degraded`, `unavailable`, `unsafe`, `maintenance`, `disabled`, `unknown`.
Overall: `unsafe` > `maintenance` > `not_ready` > `degraded` > `ready`.

* **Liveness** is `/api/health`: the process answers.
* **Readiness** means every critical component is `ok`, `degraded` or `disabled`, and none is `unsafe` or in
  `maintenance`. `unknown` on a critical component means not ready. A running process is never healthy by
  itself: `app` is only one component.
* Critical components: app, database, db_pool, schema, configuration, filestore, storage, crypto, keys,
  deployment, maintenance.
* Non-critical: billing_pool, billing, finance, jobs, backup, recovery, alerting, monitoring.

| Component | Where checked | Evidence (never content) | Notable codes |
| --- | --- | --- | --- |
| app | ops_check | Loopback `GET /api/health` body exactly `{"status":"ok"}` | `health_endpoint_ok`, `_unreachable`, `_error`, `_unexpected` |
| database | app (runtime pool) and ops_check (monitoring login) | `SELECT 1` under 1.5 s statement and lock timeouts | `database_reachable`, `database_slow`, `database_unreachable` |
| db_pool, billing_pool | app | Pool counters only, no checkout. The billing pool is never created for monitoring. | `pool_near_exhaustion` (≥80%), `pool_exhausted` |
| schema | ops_check | `alembic_version` equals this release's head | `schema_at_head`, `schema_mismatch` (unsafe), `not_permitted` |
| configuration | (factory provided; required names are a deployment choice) | Names of missing required settings | `required_settings_missing` (unsafe) |
| deployment | app | Deployment id format; `WEB_CONCURRENCY`, `UVICORN_WORKERS`, `UVICORN_RELOAD`, governed test controls and trace refused | `unsafe_settings_present`, `deployment_identity_invalid` |
| crypto | app | Encryption flags and keyring settings must be absent (gate G7) | `encryption_activation_refused` (unsafe) |
| keys | app | Registration keyring and V1 service credentials: `lstat` only (regular, nlink 1, not group/world-accessible, non-empty) | `key_file_problem` |
| filestore | app | Root is an absolute, non-link, writable directory (`os.access`, nothing written) | `files_root_*` |
| storage | app and ops_check | `disk_usage`: degraded at 85%, unavailable at 95% or under 1 GiB free | `capacity_low`, `capacity_exhausted` |
| billing | app | Required setting names present, or the systemd credentials; mode test or live. Stripe is never contacted. | `billing_settings_missing`, `billing_configured` |
| finance | ops_check | `finance_admin.anomalies` in one REPEATABLE READ READ ONLY snapshot, reduced to counts by kind | `financial_safeguard_failure` (drift or overrun: unsafe), `spending_restricted` (latch or hold), `provider_cost_anomaly` |
| jobs | ops_check | Heartbeats from `tools/ops_job.py` | `job_failed`, `job_stale` |
| backup, recovery | ops_check | DR outcome ledger (§6) | `backup_failed`, `backup_verification_failed`, `backup_verified_missing`, `backup_age_excessive`, `recovery_rehearsal_failed`, `recovery_rehearsal_overdue` |
| maintenance | app | `KALILLAC_MAINTENANCE_FILE` present | `maintenance_active` |
| monitoring | ops_check | Snapshot freshness; monitoring login verified | `app_snapshot_stale`, `monitoring_login_refused` (unsafe) |

Bounds:
* every check runs on its own daemon thread;
* the application's checks have 2 s each and 5 s in total, cached for 5 s;
* ops_check's checks have 5 s each and 15 s in total, plus the database login verification, bounded by a 3 s
  connect timeout and 1.5 s statement and lock timeouts;
* a timed-out check is reported `unknown`/`check_timeout` and abandoned;
* a check whose previous run is still running is not started again (`check_busy`), so a stuck dependency cannot
  accumulate threads or connections.

## 5. Database access

* The application's in-process checks use only the runtime pool, for `SELECT 1` and the pool counters.
* ops_check uses a dedicated **monitoring login** (`deploy/ops/monitor-role.sql.template`). It is NOINHERIT,
  default read-only, has 2 connections and short timeouts, and holds only these privileges:
  * SELECT on `kalillac.alembic_version`;
  * SELECT on the four finance tables without an account key, and column SELECT on every column of
    `finance_reservations` and `finance_account_buckets` EXCEPT `account_id` (finding F-3);
  * SELECT on four columns of `kalillac.admin_audit_events` (`action`, `phase`, `outcome`, `occurred_at`).
* Before every collection, `kalillac_ops.monitor_role.verify` runs as that login. A write privilege, a read beyond
  the allowlist, an audit column beyond the four, a role attribute, membership in a forbidden role, CREATE on the
  schema or EXECUTE on a SECURITY DEFINER function makes `monitoring` unsafe, and nothing but `SELECT 1` runs
  with that login.
* The monitoring subsystem never holds owner, runtime-owner, migration or administration privileges.
  `ops_check.py verify-role` prints the verdict.
* No account identifier is readable (finding F-3, closed). Monitoring computes its finance findings with
  `kalillac_ops.finance_view.anomalies`, which never references `account_id`: latch, spending hold, stale
  reservations, overrun, scope and provider ceilings, scope and provider ledger drift, and a count of accounts
  near a ceiling (from amounts alone). Per-account bucket reconciliation needs the identifier and stays in the
  operator's report (`tools/finance_ledger_admin.py`), which the incident runbook runs on any finance alert.
  `monitor_role.verify` refuses a login that can read `account_id` (`account_identifier_readable`), reads a
  column beyond the allowlist, or lacks one (`allowlisted_column_missing`). No database object is added.

## 6. Backup and recovery integration

The DR tool prints one JSON line per command. The operator, or the backup timer, pipes it through
`tools/ops_record_recovery.py <create|inspect|restore|qualify>`, run as the monitoring user (§3a):
* The output passes through unchanged.
* **A success counts only with evidence** (finding F-2, closed; `kalillac_ops.recovery_attest`):
  * every success must name a point that exists in the collection (`--collection`), is COMPLETE, and carries a
    valid backup-producer signature (`--allowed-signers`, the DR tool's own allowed-signers file). The recorded
    time is the signed manifest's `created_at`: replaying an old line moves nothing forward, and a new point
    needs the backup signing key;
  * `contents_verified` and `restored_isolated_review_required` also need the recovery operator's attestation:
    `ssh-keygen -Y sign -n kalillac-recovery-outcome` over `kalillac-recovery-outcome v1`, the operation, the
    attestation time and the exact outcome line, recorded within 15 minutes (`--attested-at`, `--attestation`,
    `--operator-signers`, principal `kalillac-recovery-operator`). The operator key is never on the service or
    monitoring user;
  * `contents_verified` also needs the binding the backup window verified: the line's `source_system_id`,
    `source_database`, `maintenance_id` and `deployment` must equal `--expect-system-id`, `--expect-database`,
    `--expect-maintenance-id` and `--expect-deployment` (backup-window.sh passes them). `backup_created` alone
    credits nothing: a point counts only once its bound, attested `contents_verified` is recorded;
  * a success without that evidence is refused (exit 2), recorded nowhere, and emits
    `recovery_outcome_refused`. Ledger entries written before this change are ignored for freshness, so after
    the upgrade the backup alerts stay open until the first evidenced backup and verification.
* Failures need no evidence: a forged failure can only raise an alert.
* Only `{operation, status, recorded_at, point_created_at, attested_at, evidence}` is kept, and only for the DR
  tool's fixed statuses:
  * success: `backup_created`, `contents_verified`, `restored_isolated_review_required`, `restore_qualified` (qualify);
  * failure: `incomplete_backup`, `refused`, `interrupted`, `failed`, `restore_refused` (qualify);
  * neutral: `dry_run`, `ciphertext_verified`, `target_registered`, `retention_plan`.
* An unknown status is refused. No outcome line at all is recorded as `interrupted`.
* `ciphertext_verified` alone is never counted as verified: only `contents_verified` counts.
* **An isolated restore is not a recovery.** `restored_isolated_review_required` records that data was restored
  in isolation (`restore_awaiting_qualification` while it is newer than the last qualified rehearsal). Only a
  `qualify` success, the `{"status": "restore_qualified", ...}` line `deploy/release/restorecheck.py` prints,
  attested like a restore and naming exactly the point AND the restore target (`target`, the restored database)
  of an attested restore recorded before, counts as a qualified recovery rehearsal (`last_rehearsal_at`). Matching
  is by those identities (kept as one-way digests, `point_ref` and `binding`), never by time: two points created
  in the same second, or another target, never credit each other. `restore` and `qualify` lines without a target
  are refused. `restore_refused` is a failed rehearsal, and only a later qualified
  rehearsal clears it. A restore alone never satisfies the rehearsal requirement and never clears a failure.

If the DR package changes its statuses, `recovery_status.SUCCESS/FAILURES/NEUTRAL` must follow. That is an
acceptance check for both packages.

## 7. Supervision and restart safety (package 6)

`candidate/kalillac_server.py` (commit `279402d`):
* **Maintenance marker.** With `KALILLAC_MAINTENANCE_FILE` set (an absolute path), the launcher refuses to start
  while the file exists. It prints `MAINTENANCE_ACTIVE` and exits 4, before any lease, import or database
  access. An unverifiable marker fails closed. Procedure: `deploy/ops/maintenance.md`.
* **Distinct exits.** With `KALILLAC_LAUNCHER_DISTINCT_EXITS=1`, a held singleton exits 3 instead of 1. Without
  it, every marker and exit status is exactly as before, which `tools/preview_supervisor.py` (the recovered
  preview) relies on.
* **Restart policy** (staging unit template and `deploy/ops/kalillac-restart-policy.conf.template`):
  * at most 5 starts in 15 minutes;
  * never restarted after 2 (configuration), 3 (duplicate) or 4 (maintenance);
  * a failing startup safety check exits 1 and consumes the limit, and is never bypassed.

Coverage of the brief:

| Concern | How it is handled |
| --- | --- |
| Duplicates and startup races | Singleton lease (existing), exit 3, and the ops_check run lock (`RunBusy`, exit 3) |
| Stale records | Heartbeat age, snapshot age and report age (`report_stale` in the API) |
| Unhealthy dependencies | Readiness, not restarts |
| Unbounded restart loops | Start limit |
| Unexpected termination | Exit 1, bounded restart |
| Incomplete initialization and failed schema validation | The existing launcher checks exit 1 and are never bypassed |
| Maintenance mode | Marker |

Production's launcher (`launch-production.py`, outside the repository) is not affected (incident doc G-13). No
preview or production service was restarted or changed.

## 8. Metrics (package 2)

`KALILLAC_OPS_METRICS_ENABLED=on` (and `KALILLAC_OPS_STATE_DIR`):
* `MetricsMiddleware` wraps the whole application as the outermost middleware. It counts requests by route
  family, method class (`GET`, `POST`, `other`) and status class, with duration buckets (0.05–120 s) and
  in-flight counts.
  * Route families: health, chat (including `/api/plan`), account, billing, spaces, files, support, api_other,
    web.
  * There are at most 9 × 3 × 6 = 162 series, fixed, whatever the traffic.
* It forwards every ASGI message unchanged and immediately: streaming is untouched. It never reads a body, header,
  query, cookie or address.
* The snapshot (every 15 s, atomic, mode 0600) adds the pool counters, the release and deployment identity, and
  the in-process readiness report.

Derived by ops_check: the server-error ratio over the interval, from snapshot deltas. A process restart starts the
count over, and health probes are excluded. Database failures appear as `database` and pool results. Background,
billing-reconciliation and backup failures come from heartbeats and the ledger. Financial reservation and
settlement health and the spending hold come from `finance`. Provider availability is inferred only from existing
evidence: server errors on the chat family and the finance anomalies. No provider is called.

## 9. Events (package 3)

Each event is one JSON line with these fields:
`event_id` (random, 32 hex), `kind` (closed set), `severity`, `component`, `code`, `occurred_at`, `deployment`,
`release`, `correlation` (one ops_check run, never a request or account), `incident`, `incident_state`
(open/resolved), `resolution` (recovered/superseded) and `facts` (sanitized).

Construction refuses anything else; events read back are re-validated, and invalid or torn lines are skipped.
Bounds: 1 MiB per file, 5 rotated files, rotated files older than 30 days pruned. All of these are configurable
(`KALILLAC_OPS_EVENT_*`) and are owner decision OPS-2.

## 10. Alerting (package 4)

Rules (`alerts.default_rules`):
* app_unavailable, database_unavailable, error_rate_elevated (≥5% over ≥50 requests, 3 runs);
* storage_capacity_low (2 runs), storage_capacity_exhausted;
* crypto_configuration_unsafe (crypto or keys);
* storage_not_encrypted (critical: a volume in `KALILLAC_OPS_ENCRYPTED_VOLUMES` is not on dm-crypt, as
  `deploy/release/volumecheck.py` reports it), storage_encryption_unverifiable (2 runs: the verifier could
  not prove either way; never treated as encrypted);
* financial_safeguard_failure, spending_hold_active, provider_cost_anomaly (2 runs);
* billing_reconciliation_failure (`billing_reconcile` job failed, or billing configuration unsafe);
* backup_failed, backup_verified_missing, backup_age_excessive;
* recovery_rehearsal_failed, recovery_rehearsal_overdue;
* deployment_configuration_unsafe (deployment, configuration, schema, maintenance-marker or monitoring-login
  unsafe);
* alert_delivery_failing.

Behaviour:
* An alert opens after its sustain count and resolves after 2 clean runs, which sends a recovery notification.
* An open alert is never re-announced except as a reminder every 6 h (7 days for an overdue rehearsal).
* Alerts in one group share an incident id.
* Each run sends at most one batched notification. There is a cap of 6 per hour, and held notifications are
  summarized when the window allows.
* A notification is queued with a stable id before delivery and retried after 60, 300, 900 and 3600 s with the
  same id. The queue holds at most 50.
* After 3 consecutive failures, `alert_delivery_failing` opens and is written to the fallback outbox.
* The alert state is guarded by a lock: a concurrent evaluator is refused. Corrupt state restarts empty and is
  recorded.

Delivery: `FileOutbox` (local files) is the only adapter. External delivery (email, chat, pager) is owner decision
OPS-1. It must implement `deliver(notification)` and raise `DeliveryFailed`; notifications contain only rule ids,
severities, incident ids, timestamps and the deployment id.

## 11. Owner operational API (package 5)

`tools/ops_api_server.py`:
* binds 127.0.0.1 only (default port 8071; 8060 is refused);
* has its own bearer token, stored as a SHA-256 digest; the admin token digest is refused;
* is GET only, answers 401 before anything else, and refuses unknown parameters (400);
* sends `Cache-Control: no-store`;
* uses no database: every document comes from the state directory and is re-validated on the way out.

| Endpoint | Contents |
| --- | --- |
| `/ops/v1/health` | overall, ready, status counts, components needing attention, report age and staleness |
| `/ops/v1/components` | every component result (status, code, facts, duration) |
| `/ops/v1/incidents?limit=` | open and recently resolved incidents (group, rules, times), active rules, pending/dropped notifications, delivery failures |
| `/ops/v1/events?limit=` | recent events |
| `/ops/v1/finance` | safeguard status and counts, plus links to `/admin/v1/finance`, `/anomalies` and `/spending-hold` |
| `/ops/v1/provider-cost` | anomaly flag and near-ceiling and latch counts |
| `/ops/v1/backup`, `/ops/v1/recovery` | backup health, rehearsal readiness |
| `/ops/v1/encryption` | volume encryption at rest (`encryption` component): `ok` only on the verifier's full evidence |
| `/ops/v1/admin-actions` | counts of administrative actions in 24 h by action and outcome code, plus a link to `/admin/v1/audit-events` |
| `/ops/v1/release` | release sha, deployment id, deployment and schema status |

**Integration boundary.** Mounting `/ops/v1` inside the admin server, which has per-operator identities, is
deferred until `kalillac_admin` is accepted. `api.handle` is framework-free so it can be mounted there unchanged.

## 12. Application integration and protected areas

The application file changes by one appended statement, `_install_operational_monitoring(api)`. With both flags off
it does nothing: no route, no middleware, no thread (tested on the real application).

`GET /api/ready` (`KALILLAC_OPS_READINESS_ENABLED=on`):
* returns `{"status": <overall>}` only;
* returns 200 for ready or degraded and 503 otherwise;
* is cached for 5 s, so probes cannot multiply checks.

Untouched: system prompts, model instructions and selection, reasoning, response generation and formatting,
streaming, retries, conversation context, search, tool selection and website generation. The middleware is a
transparent ASGI wrapper and forwards messages unchanged.

Deferred because it would touch protected paths:
* per-provider success and latency metrics (needs instrumenting the provider call path);
* a provider kill switch that leaves response behaviour intact (incident doc G-6);
* removing ids from the uvicorn access log (production's release argv owns that setting).

## 13. Activation (not authorized; for the owner's later decision)

1. Accept this package (independent verification, §15).
2. Create the monitoring user and group (§3a) and `<STATE_DIR>/ops` (`install -d -o <SERVICE_USER> -g <OPS_GROUP>
   -m 2750`, and the same for `<STATE_DIR>/ops/heartbeats`). Set `KALILLAC_OPS_STATE_DIR=<STATE_DIR>/ops`,
   `KALILLAC_OPS_SNAPSHOT_GROUP_READABLE=on` and the flags in the application's settings, staging first.
3. Provision the monitoring login from the template and store its URL as the `kalillac_ops_database_url` credential.
4. Run `python tools/ops_check.py verify-role` as the monitoring unit's user. It must print `monitoring_login=ok`.
5. Install the `kalillac-ops-check` service and timer, and `ops.env`. Run once by hand (`ops_check.py run --json`).
6. Pipe every DR command through `ops_record_recovery.py`, and wrap `billing_reconcile_all.py` in `ops_job.py`.
7. Optionally install `kalillac-ops-api` with its own token.
8. Choose an external channel (OPS-1) and install `kalillac-ops-forward` before relying on alerts: until then,
   nobody is notified unless the outbox is read.
9. Provision the recovery operator's signing key (principal `kalillac-recovery-operator`) where the DR tool runs,
   and its public key in the operator allowed-signers file readable by `<OPS_USER>` (OPS-12).

## 14. Owner decisions

| Id | Decision | Proposal |
| --- | --- | --- |
| OPS-1 | External alert channel and recipients | none until chosen; the outbox only |
| OPS-2 | Event retention | 1 MiB × 6 files, 30 days |
| OPS-3 | Monitoring cadence | every minute |
| OPS-4 | Thresholds | error 5% over 50 requests, sustained 3 runs; storage 85% and 95% or under 1 GiB free; pool 80% |
| OPS-5 | Backup and rehearsal ages (follow the RPO and DR schedule) | 26 h newest, 192 h verified, 35 days rehearsal |
| OPS-6 | Monitoring login breadth on account-keyed finance tables | decided by F-3: column grants without `account_id` |
| OPS-7 | Readiness probe exposure (`/api/ready` public, or loopback only via the proxy) | loopback only |
| OPS-8 | Whether production adopts the controlled launcher (maintenance marker, restart policy) | staging first |
| OPS-9 | Ops API token holders and rotation | owner only; rotate with the admin token |
| OPS-10 | Notification flood cap | 6 per hour |
| OPS-11 | External availability check from outside the host (the host down sends nothing) | any owner-controlled checker of `/api/health` |
| OPS-12 | Who holds the recovery operator key (attests verification and restore outcomes) | the owner, on the DR host only |
| OPS-13 | The e-mail provider for account recovery (profile C2) and any later e-mail verification: a Resend sending domain verified with SPF, DKIM and DMARC; one sending-only key per environment, installed outside the repository; `KALILLAC_EMAIL_FROM`; a bounce and complaint policy. Required before C2, and C3 needs C2. Procedure and staging pass criteria: [EMAIL_DELIVERY.md](../candidate/EMAIL_DELIVERY.md), "Configuration and verification (Resend)". Monitoring does not watch delivery: no provider webhook is processed. | Resend, staging verified first; the bounce and complaint policy (EMAIL-3) is still the owner's |

Incident-response decisions IR-1…IR-14 are in [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md) §6.

## 15. Independent acceptance requirements

1. Run `.github/workflows/ops-monitoring-verification.yml` at the exact head:
   * the unit job (≥260 tests) passes with no skip;
   * the PostgreSQL job (≥14 tests) passes with no skip.
2. Confirm the commercial verification is unaffected on this branch:
   * no `*_postgres.py` file was added and no test name matches the commercial keywords;
   * `ci/commercial/manifest.py check` and `test_kalillac_server.py` still pass.
3. Review the diff to `candidate/app_fastapi_candidate.py`: one appended hook, and `/api/health` byte-identical.
4. Confirm `tools/preview_supervisor.py` behaviour is unchanged when neither launcher variable is set.
5. Review the monitoring login template and verifier against the live catalog at head:
   * the PG suite provisions it from the template as written;
   * the finance check runs under it without `not_permitted`.
6. Re-confirm the DR status vocabulary against `deploy/recovery/recovery.py` at the accepted DR commit.
7. Review [OPS_SECURITY_REVIEW.md](OPS_SECURITY_REVIEW.md) findings and the incident runbooks' factual claims (its
   "statements to verify" list).
8. Keep in mind what verification does not establish: no local test ran against PostgreSQL, FastAPI or
   SQLAlchemy. Only standard-library checks ran locally (§16).

## 16. Checks actually executed locally

The local host has no pytest, SQLAlchemy, FastAPI or PostgreSQL, and nothing was installed. These were run:
* `py_compile` of every new and changed Python file;
* each new test file under a minimal standard-library pytest stand-in:
  * 206 pass;
  * 14 cases needing SQLAlchemy, FastAPI, anyio or POSIX permissions were skipped there and run only in hosted CI;
* a standard-library end-to-end smoke run (metrics, a monitoring run, alerts, the recovery ledger, the owner API)
  in a temporary directory.

No PostgreSQL, WSL, VirtualBox, network, provider or service was started.

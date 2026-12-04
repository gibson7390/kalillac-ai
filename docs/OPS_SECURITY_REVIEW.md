# Security and privacy review of the monitoring package (package 8)

Date: 2026-12-04. Branch `feat/ops-monitoring-reliability` (base `9a29737`). This is the implementer's
self-review. It is input to independent verification, not a substitute for it. Principle: **monitoring must not
become customer surveillance.** It observes the service, never a customer.

## 1. What monitoring can see

| Data | Seen? | Where the restriction is enforced |
| --- | --- | --- |
| Prompts, responses, conversation or Space content, files | No | No code path reads them. The middleware never reads bodies (`metrics.MetricsMiddleware`). The monitoring login cannot read the content tables (PG test `test_the_monitoring_login_cannot_read_customer_content`). |
| Emails, names, account ids, session ids, IPs, user agents | No | No header, path, query or client address is recorded. Paths reduce to 9 fixed families. Events, facts and notifications refuse identifiers (`model._is_code`: hex runs of 12 or more, digit-bearing long tokens, `@`, `/`, spaces, uppercase outside setting names). |
| Account-keyed finance rows | Amounts readable, account ids NOT readable | Column grants without `account_id`; `finance_view.anomalies` never references it; `monitor_role.verify` refuses a login that can read it (finding F-3, closed). |
| Administrative actions | Counts by action and outcome code only | Column-level grant: `action`, `phase`, `outcome`, `occurred_at`. Never `actor`, `target_id`, `detail` or `operation_id`. |
| Secrets, keys, credentials | No | Key files are checked by `lstat` only, never opened. Billing secrets are checked by name or credential-file existence. The monitoring DB URL is hidden from `repr`, absent from logs, and errors name only the setting. |
| Backup points | Status codes and times | `recovery_status.record` keeps 4 allowlisted fields. Point ids, paths, revisions and reasons are dropped. |
| Exception text | No | The runner keeps `check_failed`. Tools print only the exception class name. |

The end-to-end test `test_planted_sensitive_values_never_reach_state_or_api` plants secrets, an email, a prompt, an
account id and a database URL with password in the environment, the app identity, the recovery output and a
failing engine. It then asserts none of them appears in any state file or API answer.

## 2. Review by topic

| Topic | Assessment |
| --- | --- |
| **Least privilege** | The monitoring login is read-only (role default plus verifier), uses NOINHERIT, has 2 connections and short timeouts. Its grants are the minimum the checks need, and it is verified before every use. Over-privilege is refused: `monitoring` unsafe, an alert, and no collection. The API process needs no database and only reads the state directory (`ReadOnlyPaths`). ops_check never receives the application's settings or provider keys. |
| **Admin authorization** | `/ops/v1` uses a separate read-only token (digest only, constant-time comparison, a 512-byte header cap). It refuses the admin digest. 401 comes before routing, so an unauthenticated caller cannot even tell which routes exist. It binds loopback only. The API has no write route. |
| **Disclosure** | `/api/ready` returns one word. `/api/health` is unchanged. Detail exists only behind the ops token. Documents are re-validated on the way out, so a tampered state file cannot inject free text. |
| **Cross-account leakage** | No per-account value is produced anywhere, so there is nothing to leak across accounts. |
| **Sensitive logging** | Events and notifications use the closed sanitizer. Uvicorn's access log for the ops API is off. Raw CI output is never uploaded. |
| **Resource exhaustion** | Checks have per-check and total time budgets, never overlap themselves, and readiness is cached for 5 s. The event log, alert queue, incident history, recovery ledger and state files are all bounded. The ops units carry `MemoryMax` and `CPUQuota`. The snapshot thread swallows its failures and cannot disturb requests. |
| **Metric cardinality** | Fixed label sets, at most 162 series. Unknown values are dropped, never added (`test_series_cannot_grow_with_traffic`). |
| **Unauthorized configuration changes** | All monitoring settings come from root-owned unit files. Invalid values stop startup (fail closed) and name only the setting. Encryption or governed settings present make the service report unsafe (gate G7), but monitoring cannot turn them off (incident doc G-3). |
| **Alert manipulation** | The alert state, outbox and ledger sit in a 0700 directory owned by the separate monitoring user; the application writes only its own snapshot and heartbeats (0640, setgid group directory). Links are refused and writes are atomic. Corrupt state restarts empty, which is recorded (finding F-1, closed). |
| **Replay and duplicates** | Notification ids are stable across retries and the outbox ignores an existing id; the forwarder moves each sent notification aside. Concurrent runs are refused by a lock. A recovery success counts at its signed point's creation time and needs a fresh operator attestation, so a replayed line moves nothing forward (finding F-2, closed). |
| **Customer surveillance** | No per-customer signal exists: no per-account rates, no request logs, no content. Admin-action counts are by action and outcome only, so they cannot track an operator's targets. |

## 3. Findings and residual risks

| Id | Finding | Severity | Status |
| --- | --- | --- | --- |
| F-1 | The application, ops_check and the ops API shared the service user and state directory: a compromised application could edit the alert state. | Medium | **Fixed** (launch patch). ops_check, the ops API, the recorder and the forwarder run as `<OPS_USER>` with their own 0700 state; the application writes only its snapshot and heartbeats into a 2750 directory of the monitoring group (`KALILLAC_OPS_APP_SNAPSHOT_DIR`, `KALILLAC_OPS_SNAPSHOT_GROUP_READABLE`). Residual: the snapshot is still the application's self-report; every alert-deciding check that matters is computed by monitoring itself. Tests: `test_a_separate_monitoring_user_reads_the_app_directory_and_writes_only_its_own`, `test_ops_access_boundaries.py`. |
| F-2 | `ops_record_recovery.py` trusted the line piped to it: a forged `contents_verified` line cleared `backup_verified_missing`, and a replayed `backup_created` made a stale backup look fresh. | Medium | **Fixed** (launch patch). A success needs its point's signed manifest (COMPLETE, backup signature; the signed `created_at` is what counts) and, for verification and restore, the recovery operator's SSH attestation within 15 minutes. Unevidenced successes are refused; legacy entries are ignored. Tests: `test_ops_recovery_evidence.py`. Residual: whoever holds both the backup signing key and the operator key can still attest; they are the DR authority by definition. |
| F-3 | The monitoring login could read account ids in `finance_account_buckets` and `finance_reservations`. | Low | **Fixed** (launch patch). Column grants without `account_id`; `finance_view.anomalies` computes monitoring's findings without it; `monitor_role.verify` refuses a login that can read it. Per-account drift stays in the operator's report. Tests: `test_ops_monitor_role_pg.py` (PostgreSQL), `test_ops_access_boundaries.py`. |
| F-4 | `/api/ready`, if exposed publicly, reveals the coarse state (for example `maintenance` or `unsafe`). | Low | Flag off by default. OPS-7 proposes loopback only. |
| F-5 | No external alert channel exists, so alerts reach nobody until the outbox is read. | High (operational) | Owner decision OPS-1. |
| F-6 | The ops API has no Host-header check. DNS rebinding cannot succeed without the bearer token, which a browser does not send. | Low | Accepted. |
| F-7 | Database-login verification runs before the bounded runner. It is bounded only by the connect timeout (3 s) and statement and lock timeouts. | Low | Documented in `collect._database_checks`. |
| F-8 | The monitoring DB URL is read from a systemd credential or an environment variable. In the environment it is visible to the unit's own processes. | Low | The templates use the credential. |
| F-9 | The readiness snapshot is generated inside the application, so it reflects the application's view of its own configuration. A misconfigured process reports honestly only if its code is intact. | Info | Inherent; complemented by ops_check's external probe. |

## 4. Protected areas

No change to:
* system prompts, model instructions, model selection, reasoning, response generation or formatting;
* streaming, retries, conversation context construction or search;
* tool selection or website generation.

The only change to `app_fastapi_candidate.py` is the appended hook. The middleware is transparent (tests:
`test_streamed_messages_are_forwarded_unchanged_and_in_order`, `test_integration_never_imports_response_generation`).
Deferred items that would require touching protected paths are listed in
[OPERATIONS_MONITORING.md](OPERATIONS_MONITORING.md) §12.

# Owner administration API

A private JSON API for the owner's dashboard: subscriptions, provider expenses, anomalies, billing cases, account closures, support requests and the emergency spending hold. It is a separate application (`candidate/kalillac_admin`), run as its own process. It is never mounted in the public application. Routine administration never reads conversations, messages, Spaces, Space instructions or files, and a static test enforces this together with a test of the SQL the API executes.

## Run

From `candidate/`, in the private deployment context:

```
python tools/owner_admin_server.py
```

As a service: `deploy/admin/` holds the unit template and the settings template. Its README covers
installation, the database login (including the grants 0034 adds to 0032's) and token rotation. Acceptance on
staging: `docs/OWNER_DASHBOARD_ACCEPTANCE.md`.

| Setting | Meaning |
| --- | --- |
| `KALILLAC_ADMIN_TOKEN_SHA256` | Required. The SHA-256 hex digest (64 lowercase characters) of the owner token. The token itself is never configured. |
| `KALILLAC_ADMIN_DATABASE_URL` | Required. A `postgresql+psycopg://` URL for the administration login, or the file `kalillac_admin_database_url` in `$CREDENTIALS_DIRECTORY`. Startup is refused when this URL names the serving application's login or URL. |
| `KALILLAC_ADMIN_HOST`, `KALILLAC_ADMIN_PORT` | Default `127.0.0.1:8070`. A non-loopback host is refused unless `KALILLAC_ADMIN_ALLOW_NON_LOOPBACK=true`. |
| `KALILLAC_ADMIN_ALLOWED_HOSTS` | Extra accepted `Host` names, comma separated. The defaults are `127.0.0.1`, `localhost` and `[::1]`. |
| `KALILLAC_ADMIN_ACTOR` | The actor label in the audit. The default is `owner`. |
| `KALILLAC_ADMIN_PLAN_PRICE_USD` | Optional. The monthly list price, such as `20.00`, used only by the `/revenue` estimate. Unset: no revenue or margin figure. |
| `KALILLAC_ADMIN_OPS_URL` | Optional. The monitoring API on loopback (`http://127.0.0.1:8071`). Unset: `/operations/*` returns `ops_not_configured`. No ops token is configured here; the owner sends it per request. |
| `KALILLAC_BILLING_ENABLED` and the billing settings | These enable reconcile and cancel. Without them, those actions return `not_configured`. |
| `KALILLAC_V1_OPERATOR_CREDENTIALS_FILE` and the V1 role settings | These enable closure requests through the V1 operator authority. Without them, closure requests return `not_configured`. |

A missing or invalid setting refuses startup with exit code 2. The error names the setting, never its value. Startup is also refused when the database cannot be reached or the login lacks the administration grants below. Uvicorn's access log is off.

Create a token and its digest:

```
python -c "import secrets; print(secrets.token_urlsafe(32))"
printf %s "$TOKEN" | sha256sum
```

**Database roles.** The administration privileges belong to their own `NOLOGIN` role, never to the public runtime role, so a compromised public application can neither read internal notes nor forge audit and idempotency rows.

1. Before running migration 0032, create a `NOLOGIN` role (for example `CREATE ROLE kalillac_admin NOLOGIN NOINHERIT`) and set `KALILLAC_ADMIN_ROLE` to its name in the migration environment. The migration refuses a name that is not a simple lowercase identifier, names the runtime or owner role, does not exist or can log in.
2. Create a dedicated `LOGIN INHERIT` role with its own password and `CONNECT`. Grant membership only in the administration role. Set `KALILLAC_ADMIN_ROLE` for the admin server as well. Startup verifies both roles' effective privileges and their membership graph. Conversation, message and file tables are outside the grant list.

Before serving, the administration API checks that its login belongs only to the dedicated NOLOGIN admin role, and that inside schema `kalillac` the two together hold exactly the reviewed table, column and spending-hold grants, however granted, PUBLIC included. Outside `kalillac`, any grant that names the login or its role refuses start-up, as does owning a relation, function or schema, any CREATE right on the database or a schema, or a default privilege naming either. Privileges every role receives through PUBLIC are tolerated only when they confer nothing more: SELECT on ordinary relations, and EXECUTE on SECURITY INVOKER functions. Typical extensions in `public`, such as pgcrypto or pg_stat_statements, therefore do not block start-up. PUBLIC write rights, PUBLIC SECURITY DEFINER functions, PUBLIC foreign tables, and PUBLIC views or inheritance parents that reach `kalillac` data still refuse start-up. The login is never a member of the runtime role or the schema owner, and no conversation, message, Space or file table is readable.

Migration 0032 grants:

| Table | Runtime role (public application) | Administration role |
| --- | --- | --- |
| `support_requests` | `SELECT`, `INSERT` | `SELECT`, `UPDATE (status, updated_at)` |
| `support_request_notes` | nothing | `SELECT`, `INSERT` |
| `admin_audit_events` | nothing | `SELECT`, `INSERT` |

If `KALILLAC_ADMIN_ROLE` was unset when 0032 ran, no role holds the administration grants and the server refuses to start. Create the role later and run, as the owner role, the statements that `admin_grant_statements(role)` in `migrations/versions/0032_commercial_support_admin.py` returns.

The audit and notes are append-only. The admin role can execute a scoped, reviewed routine for the emergency hold. The hold change and its audit rows commit together. Supply the latest `revision` from the hold status as `expected_revision`. A superseded request returns `hold_revision_changed` and requires a fresh read and operation ID.

## Database privilege boundary

The administration process connects as its own login. That login is a member of one dedicated `NOLOGIN` role, which holds the reviewed grants in `kalillac_db/admin_privileges.py` (`ADMIN_TABLE_GRANTS` and `HOLD_FUNCTION`). Before serving, `kalillac_admin.config.verify_admin_grants` checks both roles. Any deviation refuses start-up with exit code 2 and a generic message that never names an object. The check runs once, at start-up. A grant made while the process is running takes effect at once and is caught only at the next start. Restart the process after any change to roles or grants.

### What the administration role can read and change

Readable in `kalillac` (the exact effective set, whether it is granted directly, through the role or through PUBLIC):

| Table | Readable |
| --- | --- |
| `users` | `id`, `email`, `created_at`, `is_active`, `email_verified_at`, `quarantined_at`, `deletion_requested_at` (no password hash, no security columns) |
| `account_sessions` | `user_id`, `revoked_at`, `expires_at` (no token material) |
| `account_usage_daily` | `usage_date`, `successful_chats` |
| `anonymous_usage_days` | `usage_date` |
| `account_registration_activation` | `singleton_id`, `database_instance_id` |
| `stripe_webhook_events` | `processed_at` |
| `account_billing`, `account_entitlements`, `billing_cases`, the six `finance_*` tables in the grant list (all but `finance_operator_actions`), `support_requests`, `support_request_notes`, `admin_audit_events` | every column |

`support_requests` holds what a customer wrote to support (`subject`, `body`, `contact_email`). It is readable on purpose. Nothing else in `kalillac` is readable. This includes all private content: `conversations`, `messages`, `spaces` (with their instructions), `space_message_files` (file references and names) and `space_file_operations` (pending reply text and file lists). It also includes `account_profiles`, the recovery and verification tokens, registration intents, usage slots, `provider_usage_pools`, `finance_operator_actions` and the V1 security tables. Uploaded and generated file content is never stored in the database. It lives in the file store on disk (`kalillac_files`), so keeping it private also depends on the administration host having no access to the file store directory.

Direct mutation authority (no `DELETE` and no `TRUNCATE` on any table):

| Table | `INSERT` | `UPDATE` |
| --- | --- | --- |
| `users` | no | `row_lock_anchor` only. This column lets the process take `SELECT … FOR UPDATE` account locks. |
| `account_billing` | no | the Stripe linkage, subscription, Checkout attempt and closure-confirmation columns, and `updated_at` |
| `account_entitlements` | yes | every column |
| `billing_cases` | yes | `review_status`, `updated_at`, `charge_id`, `customer_id`, `provider_status`, `reason`, `user_id`, `last_event_id` |
| `support_requests` | no | `status`, `updated_at` |
| `support_request_notes` | yes | no |
| `admin_audit_events` | yes | no |

The role may also execute `kalillac.commercial_change_spending_hold`, the reviewed `SECURITY DEFINER` hold routine, but cannot grant it to others. It may execute no other routine in `kalillac`.

### Start-up rules

Each rule applies to the login and to its dedicated role. The rules marked *new* were added with this section. The others were already enforced.

* **Role attributes.** Neither role has `SUPERUSER`, `CREATEDB`, `CREATEROLE`, `REPLICATION`, `BYPASSRLS` or `ADMIN OPTION` on any membership. The dedicated role cannot log in.
* **Memberships, as recorded.** Following `pg_auth_members` from the login, regardless of INHERIT or SET options, reaches exactly the login and its dedicated role. The dedicated role is therefore a member of nothing, including predefined roles (`pg_read_all_data`, `pg_write_all_data`, `pg_read_server_files`, `pg_write_server_files`, `pg_execute_server_program`, `pg_signal_backend`, `pg_monitor`, …), the runtime role and the schema owner. The hold routine's reviewed ACL check also refuses a grantee that has any membership.
* **Memberships, as PostgreSQL judges them** (*new*). `pg_has_role(…, 'MEMBER')` holds for no role other than the login's own dedicated role. This also catches the implicit `pg_database_owner` membership that comes with owning the database, which `pg_auth_members` does not record. The only possible `SET ROLE` target is the dedicated role.
* **No one else can become the administrator** (*new*). No role other than the login holds the dedicated role, and no role holds the login, with INHERIT or SET. On PostgreSQL 16 or later, an ADMIN-only grant is tolerated when its holder has `CREATEROLE`. PostgreSQL gives exactly such a grant to the role administrator that created a role. On older servers, any other member refuses. Superusers are not judged, because they can act as any role.
* **Inside `kalillac`.** The effective table, column, sequence and routine privileges are exactly the reviewed set above, from any grantor and PUBLIC included (`MAINTAIN` is also checked on PostgreSQL 17 or later; *new*). The process cannot create objects in the database or in any schema.
* **Outside `kalillac`: relations, columns, routines, schemas, default privileges.** Any grant naming either role refuses, and so does any object either role owns (a session's own temporary objects excepted) and any default privilege that either role defines or receives. A PUBLIC privilege is tolerated only when every role already has it and it confers nothing more: `SELECT` on an ordinary relation that does not reach `kalillac` data through views, rules or inheritance, and is not a foreign table; and `EXECUTE` on a `SECURITY INVOKER` routine. A PUBLIC-executable `SECURITY DEFINER` routine refuses in any non-system schema. It also refuses in `pg_catalog` or `information_schema` if it was created after initdb (*new*), as by an extension installed there or by a superuser. The built-in routines are exempt, and none of them is `SECURITY DEFINER`.
* **Foreign data and further connections** (*new*). The process may have no `USAGE` on any foreign-data wrapper or foreign server, from any grantor or through PUBLIC. No user mapping may exist for either role or for PUBLIC. No `dblink` routine may be executable. Together with the membership rules, this means the login cannot connect or act as any other login.
* **Large objects** (*new*). `lo_compat_privileges` must be `off`. No large object may be owned by either role or granted to either role or to PUBLIC.
* **Parameters** (*new*, PostgreSQL 15 or later). No `SET` or `ALTER SYSTEM` privilege may be granted to either role or to PUBLIC on any parameter in `pg_parameter_acl`. For example, `session_replication_role = replica` would stop ordinary triggers from firing.
* **Languages** (*new*). Neither role may own a language or be named in its ACL, and no untrusted language may carry an explicit PUBLIC grant. PostgreSQL never lets a non-superuser create a routine in an untrusted language, whatever its ACL. The default PUBLIC `USAGE` on trusted languages such as `plpgsql` and `sql` is tolerated, because creating any routine needs `CREATE` on a schema, which is refused.
* **Event triggers, publications** (*new*). Neither role may own one. Event triggers can only be owned by superusers in any case. Subscriptions are covered by the next rule.
* **Every other object class** (*new*). There may be no shared dependency (`pg_shdepend`: ownership, ACL entry or policy) on either role, in this database, in another database or in a shared catalog. This covers types and domains, `kalillac` types included; tablespaces; other databases (`CONNECT` on another database granted to either role); row security policies naming them; subscriptions; collations; statistics objects; extensions; and other classes. Only the following are tolerated: the memberships themselves, `CONNECT`/`TEMPORARY` on the current database, the reviewed `kalillac` relation, column, schema and routine grants (which are judged exactly above) and a session's temporary objects.
* **Future objects** (*new*). No default privilege may grant PUBLIC access to future `kalillac` tables or sequences, whether set in the schema or globally for the schema owner.

These remain allowed on purpose and do not refuse start-up:

* PUBLIC `CONNECT` on other databases (by default `postgres` and `template1`), where the login holds only what PUBLIC holds. Restrict this login in `pg_hba.conf` to the application database.
* `TEMPORARY` on the current database.
* PUBLIC-executable built-ins such as `pg_advisory_lock` and `lo_create`. A compromised process could use them to hold advisory locks, including the billing and hold locks, or to create large objects. The next start-up would refuse a large object it owns.
* Triggers and rules on the `kalillac` tables the process writes. They run as part of its writes, and they are reviewed by the V1 catalog classification (`kalillac_accounts/v1_schema.py`), not by this check.

### Which mutations belong at the database boundary

Today, the database restricts which tables and columns the process may write. Which values it writes, and whether every change is audited, is enforced only by the HTTP and service code. If the administration process or its credentials are compromised, the attacker holds the grants above. The following assessment is a recommendation only. None of it is implemented here, and it changes no grant or migration.

| Mutation | Enforced today | Risk if the process is compromised | Recommendation | Dependencies |
| --- | --- | --- | --- | --- |
| `account_billing` updates (reconcile, attempt resolution, cancel, closure refresh) | Column-limited `UPDATE` grant. Values come from Stripe re-reads under the per-account lock in `kalillac_billing.service`. Audit rows are written by `actions.Auditor`. | The closure guard (`commercial_billing_closure_guard`) trusts this row. Setting `subscription_status = 'canceled'` and clearing the Checkout columns makes a closure pass while Stripe still charges, which defeats KLB01. The process can also write its own backend id into `closure_backend_pid` and hold the matching advisory locks (`pg_advisory_lock` is PUBLIC), which forges the KLB02 confirmation. Rewriting `stripe_customer_id` or `stripe_subscription_id` re-points webhooks to another account. None of this needs an audit row. | Move these writes into reviewed `SECURITY DEFINER` routines with atomic audit: an "apply subscription state" routine that writes billing, the derived entitlement and the intent and outcome audit rows in one transaction, and refuses to re-link an account to an id already linked elsewhere; and a "record closure confirmation" routine that sets `closure_backend_pid = pg_backend_pid()` itself. Then revoke the column `UPDATE`. The database cannot verify Stripe's answer, but it can bound what changes and guarantee the audit. | A new migration. The webhook path (runtime role) shares `kalillac_billing.service`, so it needs its own routine or a shared one. The routines must be pinned like the hold routine (`hold_function_verified`) and classified in V1. `ADMIN_TABLE_GRANTS` and these checks must be updated. |
| `account_entitlements` `INSERT`/`UPDATE` | Table-wide grant. The tier is derived in `kalillac_billing.service`. No database rule ties the tier to billing. | Paid tier with any expiry for any account (lost revenue, plus the paid tier's larger provider budgets); downgrading paying customers; rewriting `user_id` or `created_at`. | Short term: restrict to column grants (tier, source, expiry, `updated_at`; `INSERT` without `created_at`). Then derive the entitlement inside the billing-state routine above: paid only for a paying status and never past `current_period_end`. | The same migration and routine. Registration creates entitlements through the runtime role. Any manual-grant tooling needs its own audited routine. |
| `billing_cases` `INSERT` and provider-field `UPDATE` | Grants. The transition rules (open → acknowledged → closed) live in `kalillac_admin/billing_cases.py`. | Close or forge cases to hide a dispute or refund; re-point a case to another account (`user_id`). | Confirm whether the administration path needs `INSERT` and the provider columns at all (they belong to webhook processing). If it does not, restrict to `UPDATE (review_status, updated_at)`. Better still, move acknowledge/close into a routine that enforces the transition and writes the audit row. | Removing columns is a grant change in a new migration and in `ADMIN_TABLE_GRANTS`, so the reconcile code paths need checking first. |
| `support_requests` status | `UPDATE (status, updated_at)` plus the table's status CHECK. The audit is written in the same local transaction by the HTTP code. | Mark customers' requests resolved or closed, hiding them from the queue. The financial impact is low. | Keep the column grant. Optionally add an owner-side status history (a trigger into an owner-only table) so status changes cannot be made silently. | A trigger needs V1 classification. Low priority. |
| `support_request_notes` `INSERT` | Append only: no `UPDATE` or `DELETE`. | Misleading internal notes, possibly backdated through `created_at`. Existing notes cannot be altered. | Keep. Restrict `INSERT` to the columns other than `created_at`, so the server default applies. | Column-grant change in a new migration. |
| `admin_audit_events` `INSERT` | Append only. Completeness depends on the HTTP code (`actions.Auditor`). | Forged or backdated rows (`occurred_at` is insertable). Operation ids can be claimed in advance to block real operations. Mutations can be made without any audit row. Existing rows cannot be erased or rewritten. | Restrict `INSERT` to exclude `occurred_at`, or force it with an owner-side trigger. Make audit completeness a database property by having the mutation routines above, and the hold routine, write their own audit rows. | New migration. `actions.Auditor` must adapt to routines that audit themselves. |
| Spending hold | Already a reviewed `SECURITY DEFINER` routine: an advisory lock, a revision check, `READ COMMITTED` required, a fixed `search_path`, source pinned by SHA-256, and an ACL limited to this role. The audit rows are inserted by the HTTP code in the same transaction. | Pause all paid generation (a service outage) or lift an emergency pause without any audit row, with a backdated `p_now`. | Keep the routine as the only write path. In a new reviewed version, take the operation id and actor, insert the intent and outcome audit rows inside the routine, and use the transaction time instead of the caller's `p_now` (or bound `p_now` to it). Hold changes are then audited by construction. | New migration, a new `HOLD_SOURCE_SHA256`, `hold_function_verified`, and changes in `actions.py`/`adapters.py`. |
| Closure requests | Through the separate V1 operator authority and login, judged by the closure guard trigger. | The guard is only as strong as the `account_billing` row it reads (see the first row). If the operator credentials file sits on the same host, compromising the administration host also exposes the operator authority. | Keep the authority. Harden `account_billing` as above. Keep the operator credentials readable only by a different service user where possible. | None beyond the first row. |
| `users.row_lock_anchor` | Column `UPDATE`, needed only for `SELECT … FOR UPDATE`. | Writes to an inert column, which fire the pinned `users` triggers. Lock contention. | Keep. | None. |

The most valuable first step is to put the `account_billing` and `account_entitlements` writes behind an audited routine, because the closure guard and paid access both depend on them. The hold routine should write its own audit next. Column restrictions on the audit and notes tables are cheap hardening that can be done along the way.

## Requests

* Every request needs `Authorization: Bearer <token>` and an allowed `Host`. A missing or wrong token gets `401 {"error":"not_authenticated"}` with `WWW-Authenticate: Bearer`, and a foreign host gets `400 host_not_allowed`. The token check is constant-time.
* Every response is JSON with `Cache-Control: no-store`, `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and a `default-src 'none'` CSP. The API has no docs or OpenAPI route.
* Query parameters are strict: an unknown parameter gets `400 unknown_parameter` and a repeated one gets `400 invalid_parameter`. `limit` accepts 1 to 200 and defaults to 50. Lists return `next_cursor`, which is `null` on the last page; pass it back as `cursor`.
* A mutating request is `POST` with `Content-Type: application/json`, a body of at most 16 KiB, no query string, and exactly the listed keys plus `operation_id`, which must be a canonical lowercase UUID. Choose a new `operation_id` per action and keep it for a retry; follow the response's `retry` field.

### Action response

```json
{"operation_id": "…", "action": "account_reconcile", "target": {"kind": "account", "id": "…"},
 "detail": null, "outcome": "subscription_reconciled", "completed": true, "replayed": false,
 "audit_recorded": true, "attempt": 1, "retry": null}
```

* **`outcome`** is a fixed code. **`completed`** is true only for a confirmed result. **`outcome_unknown`** is never success.
* **`retry`** says what a retry does:
  * `null`: the action completed.
  * `"same_operation_id"`: the outcome is not final (`outcome_unknown`, `provider_unavailable`, `reconciliation_busy` or `security_unavailable`). Send the same request again with the same `operation_id`; it runs as a new `attempt`.
  * `"new_operation_id"`: the outcome is final (for example `billing_resolution_required` or `ownership_mismatch`), or 10 attempts were used. The same `operation_id` only replays it; after fixing the cause, act with a new `operation_id`.
* **Retries with the same `operation_id`:**
  * A retry after a final outcome is recorded returns that outcome with `replayed: true`. The action does not run again.
  * A retry after an outcome that is not final runs a fresh attempt (at most 10 per operation). Each attempt is claimed by inserting its own intent row, so two concurrent retries never both run; the loser gets `409 operation_in_progress`.
  * A retry within 300 seconds of an unfinished attempt returns `409 operation_in_progress`. That is longer than any external operation's own deadline.
  * A retry after that starts a fresh attempt. It claims the attempt by inserting the attempt's intent row under the unique `(operation_id, attempt, phase)` key, so concurrent retries never both run. The abandoned attempt keeps its own record. Every external action is safe to repeat at the provider: Stripe idempotency keys, the V1 authority's own operation record, and the hold revision.
  * Uncertainty is sticky. While an earlier attempt's effect is unknown (it recorded `outcome_unknown`, or it recorded no outcome), a later attempt that sent nothing reports `outcome_unknown`. Such attempts end in `provider_unavailable`, `reconciliation_busy`, `security_unavailable` or `billing_unavailable`. Only an authoritative outcome settles it. Each attempt's audit row records its own result.
  * Reconciliation re-reads Stripe. Cancellation reuses the operation ID as Stripe's idempotency key, and the V1 authority replays its own operation ID. Support-note retries must supply the original note text. The audit keeps a keyed fingerprint without returning it in the API.
  * Reusing an `operation_id` for another action, target or parameter returns `409 operation_id_reused`.
* **`audit_recorded: false`** means the action ran but its outcome row could not be written.
* **Not audited:** a validation error, a missing target (`404 not_found`) and an unconfigured capability (`503 not_configured`, `not_available` or `operator_unavailable`). None of these changes anything.

## Endpoints (prefix `/admin/v1`)

| Method and path | Returns or does |
| --- | --- |
| `GET /health` | `ok`, `database`, `billing_actions`, `closure_requests`, `actor` |
| `GET /overview` | The owner report's sections (`tools/owner_report.py`) except saved work: accounts, plan, subscriptions, billing cases, usage, anonymous use and support. A section the login may not read is shown as `{"unavailable": reason}`. |
| `GET /subscriptions/summary?expiring_days=7` | `by_status`, `cancel_scheduled`, `past_due`, `pending_checkouts`, `paid_entitlements_now`, `paid_expiring_soon` |
| `GET /subscriptions?status=&cancel_scheduled=true\|false` | Items: `account_id`, `subscription_status`, `price_id`, `current_period_end`, `cancel_at_period_end`, `pending_checkout`, `entitlement_tier`, `entitlement_expires_at`, `entitlement_effective`, `deletion_requested`, `quarantined`. No email. Use `status=none` for rows without a status. |
| `GET /accounts/{id}` | The only view with the email: `account`, `billing` (Stripe ids and pending Checkout timing), `entitlement`, `billing_resolved`, `billing_cases`, `support_requests` and `admin_actions` |
| `POST /accounts/{id}/reconcile` `{}` | `reconcile_account`. Outcomes: `subscription_reconciled`, `checkout_recovered`, `checkout_open`, `checkout_expired`, `checkout_attempt_absent` (an unrecorded attempt Stripe proves produced no Session; cleared), `nothing_to_reconcile`, `account_not_found`, `checkout_attempt_pending` and `checkout_attempt_unresolved` (an unrecorded attempt still held; not completed), `provider_unavailable`, `reconciliation_busy`, `reconciliation_conflict`, `subscription_state_invalid`, `ownership_mismatch`, `owner_metadata_missing`, `owner_metadata_mismatch`, `checkout_state_unrecognized`, `subscription_state_unrecognized`, `reconciliation_refused` and `outcome_unknown` |
| `POST /accounts/{id}/checkout-attempt/resolve` `{"kind": "provider_session", "session_id": "cs_…", "attempt_id": "…"}` | For an attempt `/reconcile` reports as `checkout_attempt_escalated` (or `_unresolved`). `attempt_id` must be the account's current attempt, as `GET /accounts/{id}` shows it under `billing.pending_checkout.attempt_id`. If it differs, the request returns `checkout_attempt_changed`, so a request that was already applied is never applied again. Stripe's records are searched first and they win. A Session they find must be the named one. An absence they prove is applied only if the named Session is one they accounted for. A window that has not passed is never overridden. Otherwise the named Session is re-read from Stripe. It must carry this attempt's reference, this account and the pinned customer, with its creation time present and inside the attempt's window. It is then recorded only where the escalation allows: open or complete for `unfenced_attempt` or `listing_incomplete`; complete for `multiple_completed`, once every other completion's subscription has ended. No operator statement of absence is accepted. There is no `no_session` kind. The audit `detail` is a digest binding the attempt and the Session, never either id. Outcomes when completed: `checkout_recovered`, `checkout_open`, `checkout_expired`, `checkout_attempt_absent`, `no_unrecorded_attempt`. Outcomes when nothing was settled, where the attempt stays and any escalation is recorded: `checkout_attempt_changed`, `checkout_attempt_pending`, `checkout_attempt_escalated`, `checkout_attempt_unresolved`, `evidence_mismatch`, `evidence_insufficient`, `account_not_found`. Also `provider_unavailable`, `reconciliation_busy` and `outcome_unknown`. |
| `POST /accounts/{id}/cancel-subscription` `{"when": "period_end"\|"immediately"}` | `cancel_subscription`, with the operation id as the Stripe idempotency basis. The operation is bound to the subscription linked when it is issued. The audit `detail` is `<when>:<digest of the subscription id>`, or `<when>:none`. A retry after the account's subscription was replaced no longer matches the operation and returns `409 operation_id_reused`. The service re-checks the same subscription under the account lock before sending anything, and reports `target_changed` (final, nothing sent) if it differs. Outcomes: `scheduled` (with `access_until`), `canceled`, `already_canceled`, `no_subscription`, `target_changed`, `provider_unavailable`, `account_not_found` and `outcome_unknown`. |
| `POST /accounts/{id}/request-closure` `{"reason": …}` | First refreshes the account's billing from Stripe (the same reconciliation as `/reconcile`, as the customer's deletion route does), then uses the V1 operator authority, whose billing guard judges the refreshed state. For an account with a Stripe customer the refresh is a complete, customer-wide reading taken while the billing gate is held (open Checkout Sessions expired and read back, every subscription, every invoice still owed, every PaymentIntent not final); only when it finds nothing the customer can still be charged for, within the closure deadline, is the closure admitted. An incomplete or failed reading (provider failure, too many pages, a page without a cursor, another customer's item, an unconfirmed expiry, no time left) refuses with `billing_unavailable`, whatever the linked subscription's state; an outstanding obligation (another live subscription, an invoice still owed, a pending payment, a Checkout completed meanwhile) refuses too, and this server reports it as `billing_unavailable` with the specific code in the audit detail (the customer route answers 409 `billing_resolution_required`). An account Stripe never knew closes without a provider call. The reason is one of the codes in `tools/v1_account_support.py`, and the operation id is passed to the authority. Outcomes: `requested`, `already_requested`, `billing_resolution_required`, `billing_unavailable`, `not_found`, `security_unavailable` and `outcome_unknown`, plus `authority_replayed` and `billing_refresh` (a reconcile outcome code, `checkout_attempt_pending`, `provider_unavailable`, `failed`, or `not_configured` without billing) |
| `GET /closures` | Deletion-requested accounts with `subscription_status`, `cancel_at_period_end`, `current_period_end`, `pending_checkout`, `entitlement_effective`, `billing_resolved` and `unresolved_support_requests`, plus `unresolved_closure_support_requests` |
| `GET /finance` | `configuration` (`on`, `off` or `invalid`), the ledger `summary`, `account_exposure` and `spending_hold`, each read from one snapshot or reported as `{"unavailable": reason}` |
| `GET /revenue` | An **estimate**: `subscriptions` (`active`, `trialing`, `past_due`, `cancel_scheduled`), `estimated_monthly_revenue_usd` (active × `KALILLAC_ADMIN_PLAN_PRICE_USD`, or null), `provider_cost` (the ledger's settled charges this UTC month, in-flight reservations, a straight-line projection to month end, per provider; or `{"unavailable": reason}`, never zero), `estimated_monthly_margin_usd` (revenue minus projected cost, or null), with `basis`, `authoritative` (Stripe for revenue, the providers' invoices for provider cost), `estimated_from` (the configured price for revenue, the finance ledger at configured prices for provider cost) and `excludes` (Stripe fees, taxes, refunds, discounts, hosting, other costs). |
| `GET /operations/{health\|components\|incidents\|backup\|recovery\|encryption\|release}` with header `X-Kalillac-Ops-Token` | The monitoring API's document of that name (`docs/OPERATIONS_MONITORING.md`), fetched from `KALILLAC_ADMIN_OPS_URL` with the token the owner sent, as `{"source": "ops", "document": …}`. Errors: `ops_not_configured` (503), `ops_token_required` (400), `ops_token_refused` (502), `ops_unavailable` (502), `ops_unreachable` (503). A failure is never shown as a status. |
| `GET /anomalies?past_due_days=7&case_days=7&support_days=3&checkout_hours=24` | Items with `kind`, `severity` (`critical`, `warning` or `info`), `source` (`billing` or `finance`), `account_id` and `details`, plus `counts` and `sources` |
| `GET /spending-hold` | `paused`, `changed_at`, `revision`, and `control`: what the emergency control has established, each fact separately (`kalillac_admin/spending.py`). `state` is `unknown`, `protection_disabled`, `hold_requested_not_enforced` (Financial Safeguards off: nothing consults the hold), `open`, `admissions_blocked`, `admissions_blocked_operations_outstanding` (admitted operations still `reserved` may still spend) or `admissions_blocked_outstanding_unknown`; with `protection`, `hold`, `new_admissions`, `outstanding`, `provider_attempt_ceilings` (a separate control: per-provider attempt limits, never part of the hold's state) and `provider_spending_stopped`, which is always `not_established`: this view never claims that all provider spending stopped. `protection` and `provider_attempt_ceilings` come only from the SERVING application's own evidence (`serving_evidence`: the release, deployment and time the serving process published, fetched from the ops API's `GET /ops/v1/spending` with the owner's ops token, header `X-Kalillac-Ops-Token`); missing, stale (over 900 s), future-dated, unidentified or contradictory evidence makes them `unknown`, never enabled. This server's own configuration is shown only as `admin_configuration` with `admin_configuration_agrees`. `GET /finance` carries the same object as `spending_control`. |
| `POST /spending-hold/pause` and `POST /spending-hold/resume` `{"expected_revision":42}` | Outcomes are `paused`, `resumed`, `unchanged`, and `hold_revision_changed`. |
| `GET /billing-cases?status=open,acknowledged\|all` | Defaults to cases that are not closed, oldest first |
| `GET /billing-cases/{id}` | The case, with `charge_id`, `customer_id` and `last_event_id` |
| `POST /billing-cases/{id}/acknowledge` and `POST /billing-cases/{id}/close` `{}` | The same rules as `tools/billing_cases.py`. Outcomes: `acknowledged`, `closed` and `invalid_transition` |
| `GET /support-requests?status=&category=&account_id=&throttled=true\|false` | Newest first, with `throttled` (a signed-out request received past its address's limit). No email and no message. |
| `GET /support-requests/{id}` | Adds `contact_email`, `message`, `internal_notes` and `admin_actions` |
| `POST /support-requests/{id}/status` `{"status": …}` | Status is one of `open`, `in_progress`, `waiting_on_customer`, `resolved` and `closed`. Outcomes: `updated` and `unchanged` |
| `POST /support-requests/{id}/notes` `{"note": …}` | A note of 1 to 2000 characters with no control characters except newline and tab. The note is never shown to the customer and never written to the audit. Outcome: `added` |
| `GET /audit-events?target_kind=&target_id=&action=` | Newest first: `operation_id`, `attempt`, `phase` (`intent` or `outcome`), `actor`, `action`, `target_kind`, `target_id`, `detail`, `outcome`, `occurred_at` |

### Billing anomaly kinds

| Kind | Severity | Condition |
| --- | --- | --- |
| `paying_subscription_free_entitlement` | critical | An active or trialing subscription whose entitlement is free or expired |
| `closed_account_nonterminal_subscription` | critical | A deletion-requested account with a linked subscription the closure guard treats as unresolved: not `canceled` or `incomplete_expired`, not active or trialing with cancellation at period end, or with no status recorded |
| `stale_billing_case` | critical for a dispute, warning for a refund | The case has been open longer than `case_days` |
| `paid_without_paying_subscription` | warning | A paid entitlement without a paying subscription. Its `entitlement_source` shows manual grants. |
| `past_due_prolonged` | warning | `past_due` for more than `past_due_days` after the period end |
| `period_end_passed` | warning | Still active more than a day after the period end, which suggests a missed renewal event |
| `webhook_silence` | warning | Paying subscriptions exist, but no verified webhook was processed in 35 days |
| `stale_pending_checkout` | info | A pending Checkout older than `checkout_hours` |
| `stale_support_request` | info | A request still open after `support_days` |

## Errors

| Status | `error` |
| --- | --- |
| 400 | `host_not_allowed`, `unknown_parameter`, `invalid_parameter`, `invalid_json`, `invalid_body`, `query_not_allowed` |
| 401 | `not_authenticated` |
| 404 | `not_found`, which also covers an id that is not a UUID |
| 405 | `method_not_allowed` |
| 409 | `operation_id_reused`, `operation_in_progress` |
| 413 | `body_too_large` |
| 415 | `json_required` |
| 422 | `invalid_operation_id`, `invalid_limit`, `invalid_cursor`, `invalid_status`, `invalid_category`, `invalid_when`, `invalid_reason`, `invalid_note`, `invalid_throttled`, and `invalid_<parameter>` |
| 500 | `internal_error` |
| 503 | `database_unavailable`, `not_permitted_for_database_role`, `not_configured`, `not_available`, `operator_unavailable` |

## Customer support requests (public application)

This feature is off by default. Set `KALILLAC_SUPPORT_ENABLED=true`; it also requires accounts and the database.

* **`POST /api/support/requests`** is guarded like the other unsafe routes: an exact `Origin` and no query string.
  * **Body:** JSON of at most 32 KiB with exactly `category`, `subject` and `message`, plus an optional `contact_email`.
  * **Fields:** `category` is one of `billing`, `billing_after_closure`, `account_closure`, `technical` and `other`. `subject` is 1 to 200 characters on one line. `message` is 1 to 5000 characters.
  * **Signed in:** the request is linked to the account from the session cookie.
  * **Signed out:** `contact_email` is required. This covers a customer who can no longer sign in after closure. The request is never linked to an account by its address.
  * **Response:** `202 {"received": true}`, the same whether or not the address has an account.
  * **Errors:** `415 json_required`, `413 body_too_large`, `400 invalid_json`, `400 invalid_body`, and `422` with `invalid_category`, `invalid_subject`, `invalid_message`, `contact_email_required` or `invalid_email`. Rate limiting returns `429 too_many_requests` with `Retry-After`. When the database or session check is unavailable, the response is `503 support_unavailable` or `503 account_unavailable`.
* **Limits:** 5 requests per client per hour and 5 per signed-in account per hour (past either, `429`). A signed-out request past 3 per contact email per hour still gets the same 202 and is still stored, flagged `throttled` for the operator, so nobody can suppress another person's genuine requests by sending some with their address.
* **`GET /api/support/requests`** lists the signed-in customer's own requests, up to 50, newest first. Each has `id`, `category`, `status`, `subject`, `created_at` and `updated_at`, and internal notes are never included. Without a valid session the response is `401 not_authenticated`.

# Owner administration API

A private JSON API for the owner's dashboard: subscriptions, provider expenses, anomalies, billing cases, account closures, support requests and the emergency spending hold. It is a separate application (`candidate/kalillac_admin`), run as its own process. It is never mounted in the public application. Routine administration never reads conversations, messages, Spaces, Space instructions or files, and a static test enforces this together with a test of the SQL the API executes.

## Run

From `candidate/`, in the private deployment context:

```
python tools/owner_admin_server.py
```

| Setting | Meaning |
| --- | --- |
| `KALILLAC_ADMIN_TOKEN_SHA256` | Required. The SHA-256 hex digest (64 lowercase characters) of the owner token. The token itself is never configured. |
| `KALILLAC_ADMIN_DATABASE_URL` | Required. A `postgresql+psycopg://` URL for the administration login, or the file `kalillac_admin_database_url` in `$CREDENTIALS_DIRECTORY`. Startup is refused when this URL names the serving application's login or URL. |
| `KALILLAC_ADMIN_HOST`, `KALILLAC_ADMIN_PORT` | Default `127.0.0.1:8070`. A non-loopback host is refused unless `KALILLAC_ADMIN_ALLOW_NON_LOOPBACK=true`. |
| `KALILLAC_ADMIN_ALLOWED_HOSTS` | Extra accepted `Host` names, comma separated. The defaults are `127.0.0.1`, `localhost` and `[::1]`. |
| `KALILLAC_ADMIN_ACTOR` | The actor label in the audit. The default is `owner`. |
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
  * A retry within 120 seconds of an unfinished attempt returns `409 operation_in_progress`. A retry after that resumes that attempt once.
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
| `POST /accounts/{id}/checkout-attempt/resolve` `{"kind": "provider_session", "session_id": "cs_…"}` or `{"kind": "no_session", "attempt_id": …, "searched_from": …, "searched_to": …}` | Only for an attempt `/reconcile` reports as `checkout_attempt_unresolved`. Stripe's records are searched first and win: a Session they show, or an absence they prove, is applied as `/reconcile` would, and contradicting evidence is refused. Otherwise: `provider_session` names the Session found in the Stripe Dashboard; it is re-read and must name this account, this attempt's reference and fall inside the attempt's window, then is recorded and reconciled. `no_session` attests that the Dashboard shows no Session for this account over `[searched_from, searched_to]` (ISO 8601 with an offset); `attempt_id` must be the account's current attempt (shown by `GET /accounts/{id}`), the range must cover the attempt's window (creation minus 1 hour to plus 24 hours) and the window must be past; the attempt is then cleared. The audit `detail` binds the evidence (a digest, never the Session id). Outcomes: `checkout_recovered`, `checkout_open`, `checkout_expired`, `checkout_attempt_absent`, `checkout_attempt_attested_absent`, `no_unrecorded_attempt` (completed); `checkout_attempt_pending`, `evidence_mismatch`, `evidence_insufficient`, `account_not_found`, `provider_unavailable`, `reconciliation_busy`, `outcome_unknown` |
| `POST /accounts/{id}/cancel-subscription` `{"when": "period_end"\|"immediately"}` | `cancel_subscription`, with the operation id as the Stripe idempotency basis. Outcomes: `scheduled` (with `access_until`), `canceled`, `already_canceled`, `no_subscription`, `provider_unavailable`, `account_not_found` and `outcome_unknown` |
| `POST /accounts/{id}/request-closure` `{"reason": …}` | First refreshes the account's billing from Stripe (the same reconciliation as `/reconcile`, as the customer's deletion route does), then uses the V1 operator authority, whose billing guard judges the refreshed state. A failed refresh leaves the stored state for the guard to judge, so it can only leave a closure refused. The reason is one of the codes in `tools/v1_account_support.py`, and the operation id is passed to the authority. An account with no subscription, or one Stripe already ended, and nothing pending closes even when Stripe is unreachable (`billing_refresh: provider_unavailable`); any other account is then refused with `billing_unavailable`. Outcomes: `requested`, `already_requested`, `billing_resolution_required`, `billing_unavailable`, `not_found`, `security_unavailable` and `outcome_unknown`, plus `authority_replayed` and `billing_refresh` (a reconcile outcome code, `checkout_attempt_pending`, `provider_unavailable`, `failed`, or `not_configured` without billing) |
| `GET /closures` | Deletion-requested accounts with `subscription_status`, `cancel_at_period_end`, `current_period_end`, `pending_checkout`, `entitlement_effective`, `billing_resolved` and `unresolved_support_requests`, plus `unresolved_closure_support_requests` |
| `GET /finance` | `configuration` (`on`, `off` or `invalid`), the ledger `summary`, `account_exposure` and `spending_hold`, each read from one snapshot or reported as `{"unavailable": reason}` |
| `GET /anomalies?past_due_days=7&case_days=7&support_days=3&checkout_hours=24` | Items with `kind`, `severity` (`critical`, `warning` or `info`), `source` (`billing` or `finance`), `account_id` and `details`, plus `counts` and `sources` |
| `GET /spending-hold` | `paused`, `changed_at`, `revision` |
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

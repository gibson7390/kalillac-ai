# Commercial billing: closure, cancellation and reconciliation

Stripe is the authority for subscriptions; Kalillac records what signed webhooks and reconciliation
report, under the account lock (`users` row `FOR UPDATE`), and derives entitlement from that record.
Code: `candidate/kalillac_billing/` (`service.py`, `closure.py`, `router.py`, `stripe_gateway.py`),
migration `0030_commercial_billing_closure`.

## Closure policy (database-enforced)

A deletion request is refused while the account's billing is unresolved:

* a linked subscription that is not terminal (`canceled`, `incomplete_expired`) blocks, unless it is
  `active` or `trialing` with `cancel_at_period_end` (already set to end, nothing further is charged);
  `past_due`, `unpaid`, `incomplete`, `paused`, a missing or an unknown status all block;
* an unresolved Checkout blocks: any stored Checkout Session, whatever its recorded expiry (it may have
  been paid before expiring with its webhook delayed), until reconciliation clears it (Stripe reports it
  expired, or its subscription is linked); or, without a session, an attempt younger than 48 hours. The
  pre-closure refresh runs that reconciliation, so a dead session does not block for good.

Enforcement is a `BEFORE INSERT` trigger, `trg_account_closure_billing_guard`, on
`kalillac.account_security_events`, firing for the `account_deletion_request` event. Both deletion
authorities (`v1_request_own_deletion`, `v1_request_deletion`) insert that event in the same transaction
that marks the account, after locking its users row, so the refusal (SQLSTATE `KLB01`) rolls the whole
request back and sessions are kept. The function `kalillac.commercial_billing_closure_guard()` is
`SECURITY DEFINER`, owned by the schema owner (who owns `account_billing`), with a fixed `search_path` and
no EXECUTE grant. The V1 catalog classifier, the S and P authorities and startup with billing enabled
compare it exactly (owner, ACL, configuration, body SHA-256, a single enabled trigger with the reviewed
definition) through `closure.guard_verified`; any drift refuses. `closure.closure_blockers` mirrors the
policy in Python for status display and tools; tests check the two agree.

The trigger is on the event table rather than `users` because startup pins the exact set of triggers on
`kalillac.users`.

Before a customer or operator closure, Kalillac refreshes the account from Stripe once (bounded:
`reconcile_account`, the account's own ids). A failed refresh is reported and the database guard still
decides; it never bypasses it.

Closed-account safety net: if a subscription is found still live on an account whose deletion was
requested (a webhook, reconciliation, Checkout recovery, or a resume racing the closure, which then answers
`account_closed`), Kalillac never grants paid entitlement,
schedules the subscription's cancellation at period end (a fresh idempotency key per attempt, so a retry
is never a replay of an earlier failure; an unknown outcome is read back from Stripe), and opens a `closed_account` billing case (reason
`cancellation_scheduled`, `cancellation_unconfirmed` or `cancellation_refused`). The owner decides any
refund.

## HTTP contract

All routes need the signed-in session cookie and pass the request guard (Origin and CSRF as for the
other account routes). Errors are `{"error": "<code>"}`.

`POST /api/account/deletion-request` (password proof and rate limits unchanged)

| Status | Body | Meaning |
|---|---|---|
| 200 | `{"ok": true}` | Request recorded; the session cookie is cleared. |
| 409 | `billing_resolution_required` | Billing unresolved; nothing changed, the session is kept. Point to Manage billing or Cancel. |
| 503 | `closure_outcome_unknown` | Sent, but its commit was not confirmed. Not a success; the session may or may not be revoked. Retrying is safe. |
| other | as before | e.g. 401, 403, 429, 503 `account_unavailable`. |

`POST /api/account/billing/cancel` (always at period end) and `POST /api/account/billing/resume`; the
body is ignored.

| Status | Body |
|---|---|
| 200 | `{"cancellation": {"outcome": ..., "access_until": "<ISO 8601>" \| null}}`; cancel: `scheduled` (access until the period end) or `canceled`; resume: `resumed` or `not_scheduled` (nothing was scheduled) |
| 409 | `no_subscription`, `already_canceled` (the subscription has ended), `account_closed` (resume after a deletion request) |
| 502 | `billing_unavailable`: Stripe refused or was unreachable; nothing changed. |
| 503 | `billing_outcome_unknown`: Stripe may have applied it; retry, or reload `GET /api/account/billing`. |
| 401 / 403 / 503 | authentication, guard or `account_unavailable`, as for the other account routes. |

`GET /api/account/billing` returns
`{"billing": {subscription_status, cancel_at_period_end, current_period_end, portal_available,
cancellation_scheduled, access_until, closure_blocked}}`. `cancellation_scheduled` is true when a paying
subscription is set to end; `access_until` is then its period end, otherwise null. `closure_blocked` is
advisory (from the locally recorded state); the deletion request is authoritative.

## Webhooks handled

`checkout.session.completed`, `customer.subscription.created` / `updated` / `deleted` / `paused` /
`resumed`, `invoice.paid`, `invoice.payment_succeeded`, `invoice.payment_failed` (subscription id from
`invoice.parent.subscription_details.subscription` or the legacy `invoice.subscription`), and the refund
and dispute events (billing cases). Every subscription event is applied by re-reading the subscription
from Stripe, so duplicate and out-of-order deliveries converge on Stripe's current state.

## Operator tools (from `candidate/`)

| Tool | Use |
|---|---|
| `python tools/v1_account_support.py billing <uuid>` | Billing snapshot: status, Stripe ids, pending Checkout, entitlement, open cases, closure blockers. No email. |
| `python tools/v1_account_support.py request-deletion <uuid> --reason ... --operation-id <uuid> [--apply]` | Refreshes from Stripe first, then prints `requested`, `billing_resolution_required` or `outcome_unknown` (exit 1) distinctly. |
| `python tools/billing_reconcile_all.py [--include-active] [--limit N]` | Dry run: accounts needing attention and why. No Stripe call. |
| `python tools/billing_reconcile_all.py --apply --expect-stripe-mode test\|live` | Reconciles each listed account; per-account `reconciled`, `unchanged`, `busy`, `refused`, `provider_unavailable`, `outcome_unknown`. Exit 0, or 3 to 6 for the worst outcome. |
| `python tools/reconcile_billing_account.py <uuid> --expect-stripe-mode ... --apply` | One account. |
| `python tools/billing_cases.py list\|show\|acknowledge\|close` | Refund, dispute and `closed_account` cases. |
| `python tools/stripe_test_mode_verify.py --i-am-authorized ...` | Staging only; see [Stripe test-mode setup](STRIPE_TEST_MODE_SETUP.md). |

Interrupted operations: cancellation and resume use an idempotency key per operation and, when Stripe's
answer is lost, read the subscription back; an unconfirmed change is reported as `outcome_unknown`, never
as success. Repeating the same command converges.

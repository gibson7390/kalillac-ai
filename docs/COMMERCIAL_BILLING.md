# Commercial billing: closure, cancellation and reconciliation

Stripe is the authority for subscriptions. Cancel, resume, webhooks and reconciliation acquire the
same per-account provider gate before reading or changing Stripe. Kalillac records the current
subscription under the account row lock and derives entitlement from that state.
Code: `candidate/kalillac_billing/` (`service.py`, `closure.py`, `deadlines.py`, `router.py`,
`stripe_gateway.py`), migrations `0030_commercial_billing_closure`, `0033_commercial_closure_terminal` and
`0039_billing_closure_guard`.

## Closure policy (database-enforced)

A deletion request is refused while the account's billing is unresolved:

* a linked subscription that is not terminal (`canceled`, `incomplete_expired`) blocks, unless it is
  `active` or `trialing` with a provider-confirmed period-end cancellation.
  `past_due`, `unpaid`, `incomplete`, `paused`, a missing or an unknown status all block;
* an unresolved Checkout blocks regardless of age. A confirmed expired Session or an owned completed
  Session resolves the matching attempt. A signed Checkout event can recover an unrecorded Session
  when the provider's current Session carries the exact attempt reference. An attempt whose Session
  was never recorded is settled from Stripe's own records (see "Unrecorded Checkout attempts"), never
  by its age.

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

Customer, CLI and admin closure paths keep the provider gate through the deletion authority call.
Since migration 0039, any provider footprint requires an operation-specific confirmation from the current
gate holder: a Stripe customer, a subscription (terminal or not), a Checkout Session, a Checkout attempt
or its customer snapshot. Only `refresh_before_closure` writes that confirmation, and only after the
complete customer-wide reading finds nothing that can still charge. The database refuses missing, stale
and mismatched confirmations with SQLSTATE `KLB02`. A footprint without a Stripe customer id cannot be
read customer-wide and is refused with `KLB01` even with a confirmation (`customer_unknown`;
`customer_identity_missing` in the refresh).

Under 0033, a terminal subscription (`canceled`, `incomplete_expired`) or a bare customer needed no
confirmation. The application already refused that path, but a direct call to either V1 deletion
authority skipped the customer-wide reading; 0039 refuses it in the database. An account that has any
footprint is never closed while Stripe cannot be reached: it keeps its session and gets
`billing_unavailable`. Only an account Stripe cannot know (no billing row, or a row naming nothing)
closes without a provider call. The account with a live, past-due,
unpaid, paused, ending, unknown or missing-status subscription is never closed without a fresh,
operation-bound Stripe confirmation. Residual: the owner and runtime database roles
can write `subscription_status`; they are trusted as before.

Account-wide check (A3). Holding the billing gate, before any confirmation is written, the closure reads the
whole customer (each listing up to 5 pages of 100):
1. every open Checkout Session of the customer, and the account's own stored one, is expired and read back
   (one that completed meanwhile refuses: `customer_checkout_completed`);
2. every subscription: any other than the linked one that is not terminal refuses
   (`customer_subscription_live`);
3. every invoice that is draft, open or uncollectible with an amount still owed, or of an unknown status,
   refuses (`customer_invoice_outstanding`);
4. every PaymentIntent that is not succeeded or canceled refuses (`customer_payment_pending`).
These four answer 409 `billing_resolution_required`. Only a complete reading counts as evidence: a provider
failure, a malformed page, more than 5 pages or a page with more and no cursor, an item of another customer,
an unconfirmed expiry, a missing listing, or a reconciliation that wrote no confirmation refuses with its own
code and 503 `billing_unavailable`. The close step is admitted only while `CLOSURE_ADMISSION_SECONDS` (25 s)
of the 120 s closure deadline remain. After a closure, a subscription that conflicts with the linked one, or
arrives under a new customer naming the account, is cancelled and opens a `closed_account` case (the safety
net); it is never linked. No refund or dispute policy is implied. Billing is never turned off again by a
configuration profile (`deploy/release/reconfigure.sh`): with billing unconfigured, closure would rest on the
database guard alone, which sees only the linked subscription.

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
| 503 | `billing_unavailable` | Fresh billing confirmation could not be obtained. The session is kept. |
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
subscription is set to end. For active and trialing subscriptions, `access_until` and enforced paid
access end at the same period boundary, even if the ending webhook is delayed. The existing
failed-payment grace still applies to `past_due`. `closure_blocked` reflects the local record.

## Unrecorded Checkout attempts

The invariants, the lifecycle states, the proofs and the alternatives considered are in
`docs/COMMERCIAL_LIFECYCLE_DESIGN.md` (A1, A2). In summary:

* **Recording.** Kalillac persists a Checkout attempt before sending the create request, and records the
  Session only after Stripe answers.
  * The attempt's id is also the Stripe metadata `kalillac_checkout_attempt`, and the account is the
    Session's `client_reference_id`.
  * The attempt pins its parameters and a **fence deadline D**, `checkout_session_deadline`, set to the
    attempt's creation plus 4 hours.
* **The fence.** Every create of the attempt sends `expires_at = D`.
  * Stripe refuses to create a Session that expires less than 30 minutes after its creation.
  * So no Session of the attempt can be created after D minus 30 minutes, or completed after D.
  * This holds however late a suspended worker finally sends its request.
  * The local checks before sending only avoid doomed requests; they are not the fence.
* **URL delivery.** A customer gets a Checkout URL only for the Session recorded on the account's current
  attempt.
  * A worker whose attempt was replaced or settled while it was away never serves its Session.
  * If that Session is still open, the worker asks Stripe to expire it (`BILLING_CHECKOUT_LATE_SESSION`).
* **Retry window.** Within the 3 hour 20 minute retry window, the next request repeats the same
  idempotency key. Stripe answers it with the original Session. After the window, no create is sent for
  the attempt again.
* **Settling from Stripe's records.** The attempt is settled from Stripe's Checkout Session list over the
  window from its creation minus 1 hour to D.
  * The list is filtered by customer when the attempt pinned one, and read to at most 10 pages of 100.
  * Before D plus 1 hour, a single Session with the attempt's reference is recorded and handled like any
    recorded Session. Anything else is `checkout_attempt_pending`.
  * From D plus 1 hour, every matching Session is re-read on its own. Each must name this attempt, this
    account and the pinned customer, and have a creation time inside the window.
  * If every match is expired, or there are none, the attempt is cleared
    (`BILLING_CHECKOUT_ATTEMPT_ABSENT`).
  * If exactly one match is complete, it is recorded and reconciled.
* **Escalation.** Anything else is `checkout_attempt_escalated`. The attempt keeps every hold (no new
  Checkout, no closure), and `checkout_escalation` records why. The escalation reasons are:
  * an attempt from before the fence (`unfenced_attempt`);
  * an attempt from before references (`unreferenced_attempt`);
  * an incomplete listing (`listing_incomplete`);
  * conflicting account, customer or creation evidence (`identity_conflict`);
  * two completed Sessions (`multiple_completed`);
  * an open Session after the fence (`fence_contradicted`).
* **Provider failures.** A provider failure, or a gateway that cannot list, concludes nothing and writes
  nothing.
* **Where the search runs.** Checkout requests try this once per request, and the listing runs without
  any lock held. Reconciliation and the closure refresh run it inside their locked transaction.
* **Operator evidence.** An operator can supply a Session id for an escalated attempt through
  `POST /admin/v1/accounts/{id}/checkout-attempt/resolve`. The evidence names the exact `attempt_id`
  shown by `GET /accounts/{id}`. Stripe's own records always come first, and no operator statement
  establishes absence. A verified Session is recorded only where the escalation allows:
  * an open or complete Session of an unfenced attempt, or of one with an incomplete listing;
  * one of two completed Sessions, once the other's subscription has ended.

  Nothing else moves an escalated attempt. The owner sees escalations in `GET /anomalies`
  (`escalated_checkout_attempt`).

## Bounded billing work

`kalillac_billing/deadlines.py` fixes every bound; none is configurable.

* One Stripe call: 5 s to connect, 15 s to read, no automatic network retry (`max_network_retries=0`;
  stripe-python's retries would sleep on a `Retry-After` of up to a minute). A retry is the caller's:
  the customer resubmits, Stripe redelivers the webhook, an operator reruns, always under the same
  idempotency key.
* One operation: Checkout 60 s, webhook 90 s, cancel/resume 75 s, reconciliation and closure refresh 120 s.
  A provider call is started only while the remaining time covers its 20 s budget, and a subscription
  change only while it also covers the read-back. A call not started changed nothing
  (`BillingDeadlineExceeded` is a refusal); a started call keeps its own meaning, so an unknown outcome
  stays unknown and nothing Stripe did not answer is written.
* Every billing transaction (Checkout, webhooks, cases, cancel/resume, reconciliation, the closure gate)
  starts with `SET LOCAL lock_timeout = '5s'`, `statement_timeout = '30s'` and
  `idle_in_transaction_session_timeout = '180s'`. A lock timeout rolls back: a Checkout request answers
  "retry later", a webhook is redelivered, a cancel or resume that had not reached Stripe reports
  `provider_unavailable` (nothing changed), and one that had reports `outcome_unknown`. The idle limit
  ends a transaction whose worker stopped while holding the gate; a closure gate ended that way loses its
  locks, and the guard then refuses the closure.

* Every Stripe request is also capped in elapsed time (20 s, on its own thread): one that is still running is
  abandoned and treated as a lost connection (unknown outcome for a change). At most 16 requests may be in
  flight; past that nothing is sent (a refusal).
* Inside a billing operation every statement's `statement_timeout` and `lock_timeout` are lowered to the
  operation's remaining time, so no statement or lock wait outlives the operation.
* Billing has its own pool of 3 connections (`get_billing_session_factory`); a billing request that finds
  none free answers "busy" within 2 s. Billing therefore can never take the connections sign-in uses.
  Design and residual limits: `docs/COMMERCIAL_LIFECYCLE_DESIGN.md`, A4.

Account-row lock duration. Webhooks, reconciliation and cancel/resume hold the gate and the users row
while they call Stripe (bounded above). Every billing writer takes the gate first, so the users-row lock
could be shortened to the final write, with Stripe read under the gate alone. That needs a second
connection per operation (pool pressure) and a re-validation step, and it was not implemented untested;
the bounds above cap the hold instead. Checkout already calls Stripe without any lock.

## Migrations

* `0030_commercial_billing_closure` installed the guard and added the attempt-reference and confirmation
  columns. Its upgrade also capped existing paid Stripe entitlements of active or trialing subscriptions
  already set to end at the period end (`expires_at = current_period_end` where it was later). The
  downgrade does not restore the previous, longer expiries: the cap is the corrected entitlement policy,
  and the earlier value (period end plus the 7-day failed-payment grace) cannot be recovered from the
  database. Anyone rehearsing a downgrade must restore entitlements from a backup if the old expiries
  matter; a re-upgrade is idempotent.
* `0033_commercial_closure_terminal` replaces only the guard body (terminal subscriptions need no
  confirmation) and admits the `checkout_attempt_resolve` audit action. 0030 was not edited: it is in the
  commercial branch's history, may have been applied to persistent development or staging databases, and
  an edited 0030 would leave such a database with the old body under the same revision, which the exact
  body check would then refuse with no migration path. 0033 requires exactly 0030's reviewed guard before
  replacing it, verifies the result, and its downgrade restores 0030's body (refused while resolution audit
  rows exist). Code from this release refuses a database at 0030-0032 until it is upgraded.
* `0034_commercial_checkout_fence` adds the attempt's fence deadline (`checkout_session_deadline`) and its
  escalation (`checkout_escalation`, a checked set), both nullable, and grants the administration role UPDATE
  on exactly those two columns. Attempts already present have no fence and are escalated, never cleared
  automatically. The downgrade is refused while any attempt is fenced or escalated. Databases that ran the
  original 0030/0032 definitions: `docs/COMMERCIAL_MIGRATION_RECOVERY.md`.
* `0039_billing_closure_guard` (parent 0034) replaces only the guard body, and only after verifying 0033's
  exact installed guard: every provider footprint needs this operation's live confirmation (above). Its
  downgrade restores 0033's body. The commercial catalog reports the guard `complete` at 0039 and
  `terminal` before it. The reserved 0035-0038 must be re-parented onto 0039 before activation
  (`docs/LAUNCH_INTEGRATION.md` §0b).

## Webhooks handled

`checkout.session.completed` / `expired`, `customer.subscription.created` / `updated` / `deleted` / `paused` /
`resumed`, `invoice.paid`, `invoice.payment_succeeded`, `invoice.payment_failed` (subscription id from
`invoice.parent.subscription_details.subscription` or the legacy `invoice.subscription`), and the refund
and dispute events (billing cases). Every subscription event is applied by re-reading the subscription
from Stripe, so duplicate and out-of-order deliveries converge on Stripe's current state.

## Operator tools (from `candidate/`)

| Tool | Use |
|---|---|
| `python tools/v1_account_support.py billing <uuid>` | Billing snapshot: status, Stripe ids, pending Checkout, entitlement, open cases, closure blockers. No email. |
| `python tools/v1_account_support.py request-deletion <uuid> --reason ... --operation-id <uuid> [--apply]` | Refreshes from Stripe first, then prints `requested`, `billing_resolution_required` or `outcome_unknown` (exit 1) distinctly. |
| `python tools/billing_reconcile_all.py [--include-active] [--limit N] [--expect-target <identity>]` | Dry run: accounts needing attention and why. No Stripe call. Every account is examined (pages of 500, one snapshot on PostgreSQL; no default limit) and the run ends with `enumeration: complete scanned=N total=N pages=P`. A `--limit` that leaves an account out says `incomplete` and exits 9. |
| `python tools/billing_reconcile_all.py --apply --expect-stripe-mode test\|live` | Reconciles each listed account; per-account `reconciled`, `unchanged`, `pending`, `escalated`, `busy`, `refused`, `provider_unavailable`, `outcome_unknown`. Exit 0 only when every account was examined and every listed one is reconciled or unchanged with nothing held; otherwise 3 to 9 for the worst outcome. `--expect-target` (the restore handoff) refuses another cluster or database before anything is read. |
| `python tools/reconcile_billing_account.py <uuid> --expect-stripe-mode ... --apply` | One account. |
| `python tools/billing_cases.py list\|show\|acknowledge\|close` | Refund, dispute and `closed_account` cases. |
| `python tools/stripe_test_mode_verify.py --i-am-authorized ...` | Staging only; see [Stripe test-mode setup](STRIPE_TEST_MODE_SETUP.md). |

Interrupted operations: cancellation and resume use an idempotency key per operation and, when Stripe's
answer is lost, read the subscription back; an unconfirmed change is reported as `outcome_unknown`, never
as success. Repeating the same command converges.

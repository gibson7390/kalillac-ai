# Commercial operation lifecycle: invariants, alternatives and chosen design

Status: implementation candidate. Codex has not verified this design and the owner has not
accepted it. It answers the Phase A findings against checkpoint `b289a56` (A1 to A5). A7 is covered
in `docs/COMMERCIAL_MIGRATION_RECOVERY.md`, A6 in `docs/OWNER_ADMIN_API.md`.

The same rule applies throughout: **a local check made before an external call is never a fence.**
A worker can stop after any local check and resume an arbitrary time later. Only one of two things
may settle an obligation:

- a fence the provider itself enforces; or
- authoritative provider evidence read after every possible fenced action has become impossible.

Where neither exists, the obligation stays open and is escalated.

## Provider facts this design relies on

Each item is a documented Stripe API contract. Each must be confirmed by the test-mode probes in
"Acceptance blockers" before acceptance. Undocumented behaviour is not relied on.

| # | Fact | Used for |
|---|------|----------|
| P1 | Checkout Session `expires_at` must lie between 30 minutes and 24 hours after the session's creation. A create request carrying an `expires_at` outside that range is refused, so it creates nothing. | Checkout dispatch fence (A1) |
| P2 | An expired Checkout Session can never be completed. `POST /v1/checkout/sessions/{id}/expire` succeeds only for an `open` session; once it succeeds, the session cannot be completed. | Retiring sessions that were never delivered (A1) and pending sessions at closure (A3) |
| P3 | Idempotency keys are retained for at least 24 hours. A replay returns the first result. | Retrying a create within its window |
| P4 | Session `created` is Stripe's clock. The list endpoint filters on it and pages through `has_more` / `starting_after`. | Accounting for an attempt's sessions |

**Not assumed:**

- that a Stripe list is immediately consistent;
- that a key is retained for longer than 24 hours;
- any other provider-side ordering or fencing.

Listing consistency is covered by a settle margin and by the delivery invariant (I1), not by trust;
see "Residual risk".

## A1. Checkout attempt lifecycle

### Invariants

- **I1 (delivery):** a Checkout URL reaches a customer only when all of the following hold:
  - the session is recorded on the account's current attempt;
  - the record was written under the billing gate and account lock;
  - the session was then read from Stripe as `open`.

  A worker whose attempt was replaced or cleared never returns a URL. Because the URL is the only
  credential that lets someone complete a session, a session that was never delivered cannot be
  paid.
- **I2 (fence):** every attempt pins `checkout_session_deadline = D` before its first create. Every
  create carries `expires_at = D`. By P1, any session Stripe creates under this attempt:
  - is created no later than `D - 30 min` (Stripe's clock);
  - expires at `D`;
  - can never be completed after `D`.

  This holds however long a worker was suspended, and whether or not the idempotency key was
  pruned.
- **I3 (absence or settlement):** an attempt with no recorded session is cleared only when all of
  the following hold:
  - `D` is not null;
  - `now >= D + CHECKOUT_ATTEMPT_SETTLE_MARGIN`;
  - a complete listing covering `[created_at - margin, D]` was taken;
  - every session in that listing that names the attempt was re-read on its own;
  - every such session names this account;
  - every such session is `expired`; none is `complete` or `open`.

  If exactly one is `complete`, it is recorded and reconciled. Any other combination escalates.
- **I4 (obligation retention):** until I3 settles it, the attempt row stays. It keeps blocking:
  - a second attempt;
  - closure, through trigger KLB01, which refuses closure while `checkout_attempt_id` is set.

  Elapsed time, lease expiry, an empty listing or an interrupted worker never clear it on their own.
- **I5 (unfenced attempts):** an attempt with `D IS NULL` was made before migration 0034, and its
  creates carried no `expires_at`. A late dispatch for it remains possible indefinitely, so no
  automatic or operator action can prove it absent. It is escalated (`checkout_escalation =
  'unfenced_attempt'`). It can be settled only by recording a verified session of its own. Those
  attempts exist only in development and test databases: the commercial backend has never been
  deployed (`docs/ENCRYPTION_ACTIVATION_INVENTORY.md` records the only release).
- **I6 (late result):** a worker that receives a session for an attempt that is no longer current
  never stores it and never returns its URL. If the session is `open`, the worker asks Stripe to
  expire it (P2, best effort). Otherwise the session expires at `D` regardless.

### Lifecycle (persisted fields → state)

| State | Persisted evidence | Meaning | Leaves by |
|-------|--------------------|---------|-----------|
| planned / authorized / in flight / unknown | `checkout_attempt_id`, `D`, no session | A create may or may not have been sent, accepted or answered | A worker records the answer (I1). Or settlement after `D + margin` (I3). Or escalation. |
| recorded | `stripe_checkout_session_id` set | Stripe answered for this attempt | Open: URL served (I1). Expired: discarded, so a new attempt may start. Complete: reconciled. |
| settled | attempt columns cleared | Every session of the attempt accounted for | — |
| escalated | `checkout_escalation` set; attempt kept | Settling needs evidence that cannot be gathered automatically | Verified provider evidence (A2). Never an override. |

There is deliberately no separate persisted "dispatch authorized" or "in flight" state. A local
record of the dispatch cannot fence it: a worker can stop after writing the record and before
sending, or after sending. So those states are indistinguishable for safety. All of them mean
"outcome unknown until `D` has passed", and I2 makes that a finite wait.

### Proof sketches

- **Starting a new Checkout.** A new attempt can begin only when the account has no attempt (plan
  step), which needs I3 settlement or a recorded expired or replaceable session. By I2, after
  settlement:
  - no session of the old attempt can still be created (Stripe refuses past `D - 30 min`);
  - none can be completed (all expired by `D`).

  So the old and new attempts can never both be payable. A suspended old worker that resumes:
  - is refused by Stripe if it is past `D - 30 min`;
  - otherwise gets a session that is not stored and not delivered (I1), and is expired (I6).
- **Resolving an old attempt.** Settlement requires every matching session to be accounted for
  (I3). The fence guarantees that a listing taken after `D + margin` cannot miss a session created
  later. Within the margin's assumption about Stripe's own listing, it cannot miss one created
  earlier either.
- **Closure.** KLB01 refuses closure while an attempt or a recorded session exists. Settlement
  happens only under I3, so a closed account has no attempt that can still produce a payable
  session.

### Timings

| Quantity | Value |
|----------|-------|
| `CHECKOUT_SESSION_LIFETIME` | 4 h, so `D = attempt created_at + 4 h` |
| Retry window: automatic create retries are sent only while `now < D - 30 min - CHECKOUT_DISPATCH_MARGIN` (10 min) | about 3 h 20 min after the attempt is created |
| Settle margin, `CHECKOUT_ATTEMPT_SETTLE_MARGIN` | 1 h |
| Earliest automatic settlement | 5 h after the attempt is created (previously 25 h) |

Key retention (P3, 24 h) far exceeds the retry window.

### Alternatives considered

| Alternative | Rejected because |
|-------------|------------------|
| A local lease, a heartbeat or a final check before dispatch | A worker can stop after the check. Not a fence. |
| A "dispatch authorized" row with a fencing token | Stripe cannot check our token, so it is not a fence for the external call. |
| Never clearing unrecorded attempts (operator only) | Leaves customers blocked with no evidence path. And the A2 finding: an operator's statement is no proof. |
| Deriving `D` from `created_at` without a column | Cannot tell fenced attempts from attempts made before the fence. Silently treating old attempts as fenced violates I5. |

## A2. Operator Checkout resolution

The previous resolution path is replaced. That path cleared an attempt on an operator's
"no_session" attestation, and accepted a session whose creation time was missing.

- The **"no_session" attestation is removed.** An operator statement never establishes absence.
  Absence is established only by I3.
- **"provider_session" evidence** names a session id. It is accepted only when all of the
  following hold:
  - the session is re-read from Stripe;
  - it carries this attempt's reference;
  - it names this account;
  - its creation time is present and inside the attempt's window;
  - its customer is the attempt's pinned customer, when one was pinned;
  - every other session matching the attempt in a complete listing is accounted for.

  An incomplete listing, conflicting account or customer evidence, or a second completed session
  leaves the attempt unresolved and escalated.
- **Attempts made before attempt references** (no reference) cannot be identified by metadata. A
  session without a reference cannot be bound to the attempt. So these attempts are escalated, never
  resolved, by any path.
- **Idempotency and audit.** The admin route binds the request to the exact attempt id; the request
  is refused if the account's current attempt differs. Each operation records an intent row and an
  outcome row in `admin_audit_events`. Repeating an operation that was already applied returns
  `no_unrecorded_attempt` or `checkout_attempt_changed` and writes nothing new.
- **Escalation.** `checkout_escalation` records why automation stopped:
  - `unfenced_attempt`;
  - `listing_incomplete`;
  - `identity_conflict`;
  - `multiple_completed`;
  - `fence_contradicted`;
  - `unreferenced_attempt`.

  The attempt keeps blocking. The owner sees the reason in the account view. The only exits are
  verified evidence or a later automatic settlement once the condition clears.

## A3. Account-wide closure (design; implementation status in the report)

These four are separate obligations, each with its own state:

- **Closure acknowledgment:** the customer asked to close; the deletion request is recorded.
- **Authentication revocation:** sessions revoked; already atomic with the request (0023).
- **Billing resolution:** no live charging relationship remains at Stripe for this account's
  customer.
- **Erasure:** the data lifecycle (`docs/DATA-LIFECYCLE.md`); runs only after billing resolution.

A PostgreSQL lock does not stop Stripe-side changes. These can happen at any time:

- a portal session issued earlier being used;
- a cancellation being reversed in the Dashboard;
- an invoice being finalized or paid;
- a webhook arriving late.

So billing resolution is not a moment. It is a condition that is re-checked from provider evidence:

1. At closure:
   - every subscription of the customer is listed, not just the linked one;
   - each must be terminal, or set to cancel at period end with this operation's confirmation (KLB02);
   - the stored open Checkout session is expired through P2 instead of blocking for its lifetime.
2. After closure, the closed-account safety net (webhooks plus reconciliation) acts on any
   subscription of the customer that becomes live again. It schedules the cancellation again and
   opens a `closed_account` case. This exists for the linked subscription; it is to be extended to
   all of the customer's subscriptions.
3. Outstanding invoices, refunds, disputes, final charges and grace periods are **owner policy**.
   Kalillac records cases and makes no customer-facing promise. See the owner decisions in the
   report.

## A4. Bounded billing work and database availability

- **Isolation.** Billing transactions use their own engine and pool
  (`kalillac_db.engine.get_billing_session_factory`, `application_name=kalillac-billing`). A
  billing operation holding a connection while it waits on Stripe can never take one that
  authentication needs. The billing pool's size and timeout bound its own queue. A billing request
  that cannot get a connection fails fast, with "retry later" semantics.
- **Genuine elapsed bound for provider calls.** Each Stripe HTTP request runs with a wall-clock cap
  (`PROVIDER_CALL_BUDGET_SECONDS`). A request still running at the cap is abandoned. Its outcome is
  reported as unknown (`BillingOutcomeUnknown`) and never as success or refusal. The number of
  abandoned requests still in flight is capped. Past the cap, new provider calls are not started
  (nothing sent). Before each call, the operation deadline still checks that a whole call fits.
- **Genuine elapsed bound for database work.** Before every statement of a billing transaction,
  the billing engine sets `statement_timeout` and `lock_timeout` to the smaller of the fixed limit
  and the operation's remaining time. A statement can never run past the operation deadline. Once
  the deadline has passed, no statement starts.
- **Coordination is kept.** The per-account gate and the account row lock are still held across the
  provider calls that need them:
  - the closure confirmation (KLB02 proves the gate is held);
  - webhook reconciliation.

  These are now bounded by the genuine deadline, run in the isolated pool, and lock only the one
  account. Releasing them would need an equivalent fencing mechanism, which PostgreSQL cannot
  provide against Stripe.
- **After an interruption.** A rolled-back transaction leaves the durable obligations in place:
  - the attempt;
  - the linked subscription;
  - the webhook event not yet recorded, so Stripe redelivers it;
  - the closure gate, which is released.

  Reconciliation settles them later.

## A5. Administrative external operations

- **Atomic claim.** An operation id is claimed by inserting its intent row. Resuming an abandoned
  attempt uses an insert of the next attempt number under the unique `(operation_id, attempt,
  phase)` key, so concurrent retries cannot both execute.
- **Binding.** The intent row's detail records the provider object the operation targets:
  `<when>:<sha256 of the subscription id>`. A retry recomputes it. If the account now links another
  subscription, the operation no longer matches (`409 operation_id_reused`). The service also re-checks
  the bound id under the account lock before sending anything (`target_changed`). So a retry never acts
  on a replacement subscription. The abandoned-attempt timeout (300 s) exceeds every external
  operation's own deadline.
- **Uncertainty is sticky.** Once any attempt of an operation recorded `outcome_unknown`, a later
  attempt that sent nothing does not replace that state. The operation stays uncertain until an
  authoritative reconciliation records the provider state.
- The emergency spending hold keeps its revision check and atomic audit (0032's
  `commercial_change_spending_hold`).

## Acceptance blockers (provider guarantees to confirm in Stripe test mode)

1. P1: a create with `expires_at < now + 30 min` is refused and creates no session. Probe:
   `ci/commercial/stripe_probes.md`. Run only with owner authorization; no live mode.
2. P2: expiring an `open` session succeeds; expiring a `complete` one fails; an expired session
   cannot be completed.
3. List consistency: a session appears in `checkout.sessions.list` within the settle margin. Not
   documented by Stripe. The residual risk is bounded by I1: a session missed by a listing was never
   delivered, so it cannot be paid.

## Residual risk

If a listing misses a session that Stripe did create (a consistency lag longer than the margin), an
attempt can be cleared while that session exists. By I1 the session's URL was never delivered, and
by I2 it expires at `D`. Kalillac does not depend on the webhook: a `checkout.session.completed` for
an unknown reference is still reconciled through its subscription, whose metadata names the account.

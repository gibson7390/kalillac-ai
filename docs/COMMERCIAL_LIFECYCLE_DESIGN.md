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
| P5 | `GET /v1/subscriptions?customer=…` without a status filter returns every subscription of that customer that is not `canceled`, paged through `has_more` / `starting_after`. | The account-wide closure check (A3) |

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

## A3. Account-wide closure

**Implemented** (`service._customer_closure_blocker`, `tests/test_billing_closure_account_wide.py`): at closure,
under the billing gate, a complete customer-wide reading. Open Checkout Sessions (the stored one included) are
expired and read back; every subscription, every invoice still owed and every PaymentIntent not final is
read. Any obligation refuses (`billing_resolution_required`). Any incomplete evidence refuses
(`billing_unavailable`), whatever the linked subscription's state: the earlier provider-unavailable rule
that closed a known customer without a fresh reading is removed. The safety net now covers unlinked and
new-customer subscriptions naming a closed account: cancellation scheduled and a `closed_account` case
opened, never linked.

**Not implemented:** post-closure invoice, refund and dispute handling, which is owner policy.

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

Invariant: no billing operation can hold a database connection, a lock or a provider request longer than
its fixed deadline (plus one statement's cancellation), and billing alone can never take the connections
sign-in and the other account routes use. Unknown provider outcomes stay unknown.

- **Isolation.** The application builds the billing router on its own pool
  (`kalillac_db.engine.get_billing_session_factory`: the ordinary database and credentials, a separate
  engine of `BILLING_POOL_SIZE` = 3 connections, no overflow, `application_name=kalillac-v31-billing`). A
  billing operation stalled on Stripe holds one of those, never an ordinary one. A billing request that finds
  none free fails after `BILLING_POOL_TIMEOUT_SECONDS` (2 s) as "busy": the pool timeout is treated like a
  lock timeout (`deadlines.is_timeout`), so Checkout answers "retry later", cancel/resume
  `provider_unavailable` (nothing was sent), reconciliation `ReconciliationBusy`, and a webhook is redelivered.
  A non-PostgreSQL factory (test databases) is used as it is.
- **Elapsed bound for provider requests.** The HTTP client's connect and read timeouts bound each socket
  wait, not a whole request. `stripe_gateway._WallClockClient` runs every Stripe request through
  `deadlines.call_within`: on its own thread, waited for at most `PROVIDER_CALL_BUDGET_SECONDS` (20 s). A
  request still running at the cap is abandoned and raised as `stripe.APIConnectionError`, so every existing
  mapping applies unchanged: a subscription change becomes `outcome_unknown` (read back, never assumed), a
  read becomes a provider error, a Checkout create keeps its attempt and idempotency key. At most
  `PROVIDER_CALL_SLOTS` (16) requests, running or abandoned, exist at once; past that a request is not
  started (`ProviderCallsSaturated`, a `BillingRequestRefused`: nothing sent). The operation deadline still
  starts a call only while a whole call fits. Signature verification (`construct_event`) stays local.
- **Elapsed bound for database work.** Each billing operation (`start_checkout`, `process_webhook`,
  `_reconcile_account`, `resolve_checkout_attempt`, `_mutate_subscription`) runs under
  `deadlines.with_deadline`, which publishes its deadline in a context variable; a nested operation keeps
  the outer, earlier one. Every billing transaction sets its limits explicitly at its start
  (`service.apply_billing_limits`): the fixed `SET LOCAL` limits (5 s lock, 30 s statement, 180 s idle),
  then `deadlines.apply_deadline_limits`, which sets `set_config('statement_timeout' / 'lock_timeout', …,
  true)` to the smaller of the fixed limit and the remaining time (at least 1 ms, so once the deadline has
  passed every statement is cancelled at once). After every provider call, the limits of the operation's
  still-open transactions are set again to the time that is left (`deadlines.refresh_after_provider_call`).
  The settings are transaction-local and nothing is added outside an operation. No SQLAlchemy event
  listener is used: the governed driver-access boundary (`tools/check_governed_boundary.py`) admits none
  in billing. Between two provider calls a statement's limit is the time left at the transaction's start
  or at the last provider call, so a run of slow statements can end after the deadline by at most their
  own duration, each still under the fixed limits.
- **Coordination is kept.** The per-account gate and the account row lock are still held across the
  provider calls that need them (the closure confirmation, where KLB02 proves the gate is held; webhook
  reconciliation; cancel/resume). They are now bounded by the genuine deadline, held on the isolated pool,
  and lock only the one account. Releasing them would need an equivalent fence, which PostgreSQL cannot
  provide against Stripe-side changes.
- **After an interruption.** A rolled-back transaction leaves the durable obligations in place (the
  attempt, the linked subscription, the unrecorded webhook event, which Stripe redelivers); the closure gate
  is released and the guard then refuses the closure. Reconciliation settles them later.

Alternatives considered: (a) releasing the account lock around provider calls: rejected, it removes the
coordination closure and webhooks rely on, with no equivalent fence; (b) per-request asyncio timeouts:
the billing service is synchronous and runs in the threadpool, so a thread-based cap is the only one that
bounds the caller; (c) a larger shared pool: does not isolate, only delays exhaustion.

Residual limits: an abandoned request's thread keeps running until the HTTP client's own socket timeouts
end it (it holds a slot meanwhile, which is what `PROVIDER_CALL_SLOTS` bounds). Each capped request runs on
a fresh thread, so the client's per-thread HTTP session is not reused (a new TLS connection per call). The
closure refresh's own `close` step (the V1 authority) runs under its own fixed limits (3 s lock, 5 s per
statement) and is ADMITTED only while `CLOSURE_ADMISSION_SECONDS` (25 s) of the closure's 120 s deadline
remain, so the closure as a whole, refresh and close, ends within the deadline; the gate transaction itself
runs inside the deadline, and the statement and lock limits are reset to the remaining time after every
account or gate lock wait (`deadlines.checkpoint`). Billing HTTP work runs on billing's own worker threads
(`deadlines.run_billing`, at most `BILLING_ADMISSION_SLOTS` = 6 at once, refused at once past that with 503
`billing_busy`), never on the shared threadpool sign-in uses (`tests/test_billing_admission.py` exhausts
billing through the real routes and shows sign-in still answers). Connection acquisition is bounded by
billing's own 2 s pool timeout per transaction, not by the remaining deadline. Operator tools that build their own engines
(`tools/v1_account_support.py`, the reconciliation tool) keep the fixed limits and the per-call deadline
checks but not the per-statement listener.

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
3. P5: a customer's subscription listing without a status filter includes every non-canceled status
   (`incomplete`, `incomplete_expired`, `paused` included), and paging is complete.
4. List consistency: a session appears in `checkout.sessions.list` within the settle margin. Not
   documented by Stripe. The residual risk is bounded by I1: a session missed by a listing was never
   delivered, so it cannot be paid.

## Residual risk

If a listing misses a session that Stripe did create (a consistency lag longer than the margin), an
attempt can be cleared while that session exists. By I1 the session's URL was never delivered, and
by I2 it expires at `D`. Kalillac does not depend on the webhook: a `checkout.session.completed` for
an unknown reference is still reconciled through its subscription, whose metadata names the account.

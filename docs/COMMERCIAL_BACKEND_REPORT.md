# Commercial backend report (2026-12-02)

This is the consolidated result of the commercial backend assignment (sections 2–4). It is written for the owner and for an independent reviewer. Detailed references: [Commercial billing](COMMERCIAL_BILLING.md), [Financial safeguards](../candidate/FINANCIAL_SAFEGUARDS.md), [Owner administration API](OWNER_ADMIN_API.md), [Stripe test-mode setup](STRIPE_TEST_MODE_SETUP.md) and the [handoff](COMMERCIAL_BACKEND_HANDOFF.md).

## Branch and commits

- Worktree: `C:\Kalillac\kalillac-ai\tmp\kalillac-commercial-backend`
- Branch: `feat/commercial-backend-20261202`, local only. Nothing is pushed or merged.
- Base: accepted S1–S3 checkpoint `6fbbcc37a38327a366c9972789554f0d0448e999`

| Commit | Content |
| --- | --- |
| `d548e0f999a48df82c244e3664a22289753a67e7` | Codex's in-progress work, preserved as found. |
| `dfc28b5373097ad62b1ef39591543e675050fb5a` | Reserves migrations 0030–0032 and moves every head reference. |
| `91fcfccf24a8ee5289d5f527d55a76282a0ef707` | Billing: closure guard, cancellation and resume, lifecycle events and reconciliation. |
| `d96edf808ee6089bddc27268aa2533c9da76d1aa` | Finance: pricing-seam corrections, spending hold, per-account exposure, provider reconciliation. |
| `eef5026c3faa97b354c53c038d2a26a59aac4773` | Owner administration API and customer support requests. |
| `5306b28e2269bf32840e1d52b53c4261c6a30c49` | Test isolation fix (concurrent spending-control test). |
| `e66ecf17c7c884b717f3189742471d3935b8fc49` | Account suites expect the release head 0032. |

The final commit adds this report. Run `git log --oneline 6fbbcc3..HEAD` for the exact list.

AI behaviour is unchanged. The only edit to `app_fastapi_candidate.py` is 6 lines that mount the support router behind `KALILLAC_SUPPORT_ENABLED`. System prompts, self-knowledge, coding and research instructions, model selection, reasoning, safety instructions and routing are untouched; check with `git diff 6fbbcc3 HEAD -- candidate/app_fastapi_candidate.py`. Encryption stays disabled.

## Billing and account lifecycle (section 2)

**The reported defect is fixed.** An account with unresolved billing can no longer close and lose the Customer Portal while Stripe keeps charging. Closure is refused while either of these holds:
- a linked subscription is still live and not scheduled to end;
- a Checkout session is pending.

The customer keeps their session and the portal. The rule is enforced in three places:
- **Database.** Migration 0030 adds a SECURITY DEFINER trigger on the deletion event used by both V1 deletion authorities. It refuses with SQLSTATE `KLB01` and rolls back the whole request. Its body is pinned by SHA-256 and verified at startup and by the V1 classifier.
- **Application.** The customer route refreshes from Stripe before judging.
- **Operator tools and the admin API.** They also refresh first.

Other corrections:
- **Cancellation and resume.**
  - The customer can cancel at period end. Paid access continues until `access_until`.
  - Resume works until the period ends.
  - Every attempt carries a fresh Stripe idempotency key. An unknown outcome is read back from Stripe instead of reported as success.
  - A resume that races a closure answers `account_closed`.
- **After closure.** If a subscription is found live on a closed account, Kalillac schedules its cancellation at period end and opens a `closed_account` billing case for the owner. Any refund stays the owner's decision.
- **Billing help without signing in.** A support request with category `billing_after_closure` needs only a contact address.
- **Lifecycle.**
  - Renewals and failed payments are handled through `invoice.*` events.
  - Paused and resumed subscriptions, expiration, and remaining access after cancellation are all covered.
  - Every webhook is reconciled against the current Stripe subscription under the account lock, so duplicate and out-of-order deliveries converge on Stripe's state.
  - A stored Checkout session blocks closure until it is settled or cleared.
- **Recovery.** `tools/billing_reconcile_all.py` lists every account needing attention, and with `--apply` reconciles each one. Interrupted closures keep their operation id and can be retried safely.
- **Truthful outcomes.** Success, refusal (`billing_resolution_required`), provider failure (`billing_unavailable`, nothing changed) and unknown outcomes (`closure_outcome_unknown`, `billing_outcome_unknown`) are distinct everywhere.

## Provider financial safeguards (section 3)

- **The pricing-seam failure is fixed.** It had two parts:
  - The account-exposure settings were missing from the pricing allow-list, so startup refused once they were set.
  - Tavily was not priced per extracted URL.
- **Admission.**
  - Every OpenAI, Brave and Tavily dispatch reserves its worst-case cost in µUSD first, in one transaction under row locks in a fixed order.
  - Reservations count against the global, free and paid scope buckets, the provider's own day and month buckets, and now the signed-in account's day and month bucket (per-customer exposure).
  - Exceeding an account ceiling returns 429 `account_processing_limit_reached`.
- **Fail-closed.** All of these refuse admission:
  - an unreadable ledger or hold;
  - unknown pricing;
  - an unpriceable response, which settles at the full reservation;
  - an OpenAI payload outside the priced envelope.

  An overrun latches the scope.
- **Emergency shutdown.** `finance_ledger_admin.py pause-spending --apply`, or the admin API, sets a database-wide hold. Every instance then refuses new admissions until it is resumed.
- **Reconciliation.**
  - `finance_ledger_admin.py report` shows exposure, drift, stale reservations, latches and the hold.
  - `resolve-stale` settles abandoned reservations at the full reservation.
  - `compare-provider` checks a provider's bill against the ledger. It exits 6 if the bill is above the ledger and 7 if below.
- **Customer allowances stay separate from provider expenses.** A failed response consumes none of the customer's response allowance, while its provider expense is still charged to the ledger. Tests cover this.

## Commercial administration (section 4)

The owner API is `tools/owner_admin_server.py`.
- **Access.** It listens on loopback only (`127.0.0.1:8070`). Requests need a bearer token compared by SHA-256 digest. It uses its own database login, never the serving application's, through a dedicated `NOLOGIN` admin role (migration 0032).
- **What the owner can do:**
  - monitor subscriptions and expiring access;
  - see provider expenses and per-account exposure;
  - list anomalies across billing and finance, with severity;
  - reconcile an account;
  - cancel a subscription;
  - handle closure requests (refresh from Stripe first, then the V1 operator authority);
  - review and close billing cases;
  - manage support requests (status and private notes);
  - pause and resume spending;
  - read the audit trail.
- **Audit and retries.** Every action writes an intent record and an outcome record. A retry with the same operation id reports its `attempt`.
- **Privacy.** No admin route reads conversations, messages, Spaces content or files. Email appears only on the single-account view and in the support-request detail.
- **Customer support requests.** `POST /api/support/requests` and `GET /api/support/requests` are on the public app. They are disabled unless `KALILLAC_SUPPORT_ENABLED` is set. The public endpoint is rate-limited, and over-limit requests are stored flagged `throttled`, not dropped. The runtime role can only SELECT and INSERT support requests.

## Automated test results

All runs used disposable PostgreSQL 16 clusters created under `/tmp/kalillac-e0x-s2-*` on free ports, verified as disposable and removed afterwards. Provider and Stripe calls used synthetic fixtures. No real payment or paid AI request was made, and no existing database was touched.

| Run | Result |
| --- | --- |
| Baseline `6fbbcc3`, commercial unit selection (see below) | 3 failed, 1845 passed, 321 skipped (failures pre-exist) |
| Branch, same selection, after fixes | 3466 passed, 386 skipped, 0 failed; 1 setup error: a governed suite collected without its required controls, and it passes with them (row below) |
| Branch, every `tests/*_postgres.py` except the CI-only one | 895 passed; 3 failed and 14 setup errors, all resolved below |
| Rerun after the head-reference fix: account profile and preference suites | 23 passed |
| Governed S2 suite with its required controls set | 14 passed |
| Per-area runs during development (billing, finance, admin) | about 1,700 unit and 216 PostgreSQL tests passed, plus 16 migration tests |

Unit selection: `pytest tests -k 'billing or finance or financial or provider_controls or deletion or v1_schema or owner_report or account_support or entitle or paid or usage or quota or allowance or request_budget or owner_admin or support or unsafe_request_guard or closure or account_migration'`.

The three baseline failures fail on the untouched checkpoint. They were not modified, and all three passed in the final branch run, so treat them as intermittent:
- `test_financial_pricing::test_only_the_provider_control_seam_and_startup_use_the_financial_package`
- `test_spaces_search_grammar::...[Search; his biography.]`
- `test_usage_metering::test_expired_session_is_anonymous`

Two problems were found and fixed during integration:
1. **A test isolation bug.** A threaded test swapped a process-global per thread. That caused 108 order-dependent failures in later files and one false "6 of 5 admitted". The ceiling itself was correct.
2. **Two account suites** still expected head 0029.

Not run locally:
- `test_provider_controls_postgres.py` runs only in CI, against port 5432, which belongs to another service on this machine.
- `test_source_trust_behavior.py` needs Node, which is missing from the WSL test distribution.

## Remaining commercial launch blockers

1. **Stripe test-mode verification has not been run.** It needs your separate authorization. The procedure is ready: `tools/stripe_test_mode_verify.py --i-am-authorized` and the exercise table in the handoff. It must confirm:
   - real webhook signatures;
   - renewal, failure and expiry with test clocks;
   - that resume clears `cancel_at` (sent as `""`; not yet confirmed against real Stripe);
   - portal access after a refused closure.
2. **The CI-only PostgreSQL suite** `test_provider_controls_postgres.py` must pass in CI on the release commit.
3. **Admin role setup before migration 0032.** Create the `NOLOGIN` admin role, set `KALILLAC_ADMIN_ROLE`, then apply 0032. This path, with the role set, has not yet been exercised on PostgreSQL; check it on a disposable or staging database first.
4. **Owner policy decisions:**
   - refund policy for `closed_account` and dispute cases;
   - the support contact shown when the portal cannot open;
   - the daily and monthly account ceilings (`KALILLAC_FINANCE_ACCOUNT_*`), with `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true` in production.
5. **Single-process rate limiters.** The support-request rate limiter lives in memory. Running more than one serving process needs a shared limiter or a front proxy limit.
6. **Known conservative behaviours to accept or change:**
   - Tavily is reserved at worst case, because usage reporting is not requested.
   - A Checkout attempt blocks closure for up to 48 hours unless reconciled.
   - The Stripe SDK timeout is the default 80 s.
   - The closure trigger guards the deletion event, not the `users` table itself.
7. **Frontend** integration (below) and the published privacy and terms wording about closure and billing.

## Frontend integration requirements

- **`POST /api/account/deletion-request`:**

  | Response | Meaning |
  | --- | --- |
  | 200 `{"ok":true}` | Cookie cleared. |
  | 409 `{"error":"billing_resolution_required"}` | Session kept. Show **Manage billing** and **Cancel subscription**. |
  | 503 `{"error":"closure_outcome_unknown"}` | Unconfirmed. Do not say the account closed. |

- **`POST /api/account/billing/cancel`** always cancels at period end. **`POST /api/account/billing/resume`** undoes a scheduled cancellation.

  | Response | Meaning |
  | --- | --- |
  | 200 `{"cancellation":{"outcome":…,"access_until":…}}` | Cancel answers `scheduled` or `canceled`; resume answers `resumed` or `not_scheduled`. |
  | 409 `no_subscription`, `already_canceled` or `account_closed` | Nothing to change. |
  | 502 `billing_unavailable` | Nothing changed. |
  | 503 `billing_outcome_unknown` | Unconfirmed; a retry is safe. |

- **`GET /api/account/billing`** adds `cancellation_scheduled`, `access_until` and `closure_blocked`. `closure_blocked` is advisory: the server decides at request time.
- **`POST /api/support/requests`** takes:
  - `category`: `billing`, `billing_after_closure`, `account_closure`, `technical` or `other`;
  - `subject`;
  - `message`;
  - `contact_email`, required when signed out.

  It always answers 202 `{"received":true}`. **`GET /api/support/requests`** lists the signed-in customer's own requests and answers 401 when signed out. Both routes require a same-origin request (the existing request guard).
- **Wording rules:**
  - Never show provider ids, Checkout ids, case ids or diagnostics.
  - Refresh billing state after returning from Stripe. A return URL proves nothing.
  - Describe closure as a received request, not as completed erasure.

## Independent review instructions

1. **Check out the branch without disturbing other work.** Use `git worktree add <path> feat/commercial-backend-20261202`, then review `git diff 6fbbcc3..HEAD` (77 files). Do not use port 8060, port 5432 or any existing database.
2. **Read in this order:**
   - `candidate/migrations/versions/0030_*`, `0031_*`, `0032_*`: privileges, the trigger, downgrade refusals.
   - `candidate/kalillac_billing/closure.py` and `service.py`: cancellation, the idempotency keys, `_reconcile_subscription` under the lock.
   - `candidate/kalillac_db/repositories/finance_ledger.py`: lock order, account buckets, the hold.
   - `candidate/kalillac_routing/provider_controls.py`.
   - `candidate/kalillac_admin/*` and `candidate/kalillac_support/*`.
3. **Try to break these:**
   - closing an account with a live, past-due or pending-Checkout subscription through any path (customer, operator tool, admin API, direct SQL as the runtime role);
   - admitting more than an account or scope ceiling under concurrency;
   - charging a customer allowance for a failed response;
   - reading conversation content or an email through any admin listing;
   - support-request privilege escalation by the runtime role;
   - any change to prompts or routing.
4. **Run the tests in a Linux environment with PostgreSQL 16 binaries:**
   - The unit selection above, with `pytest -p no:cacheprovider -q -rf`.
   - The PostgreSQL suites through `candidate/tools/run_with_disposable_postgres.py`. Set:
     - `KALILLAC_GOVERNED_PGBIN`;
     - `KALILLAC_REGISTRATION_REQUIRE_POSTGRES=true`;
     - the three `KALILLAC_V1_SECURITY_*_ROLE` variables.

     For the governed suites, also set `KALILLAC_GOVERNED_TEST_CONTROLS=1` and `KALILLAC_GOVERNED_TRACE=1`.
   - The three baseline tests listed above are intermittent. A governed test collected without `KALILLAC_GOVERNED_TEST_CONTROLS=1` and `KALILLAC_GOVERNED_TRACE=1` fails at setup by design.

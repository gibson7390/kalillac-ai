# Financial Safeguards V1

Financial Safeguards stop Kalillac from dispatching a provider request it has not first paid for,
in its own ledger, out of a dollar budget the operator set. They run beside the provider attempt
ceilings (request counts) and never replace them.

Status: **development verified, off in production.** Nothing here is active until
`KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED=true`, and with the flag off the application reads no
financial setting and touches no financial table.

This document covers what is guaranteed, how it is configured, what happens on each failure, how
an operator audits and reconciles the ledger, and the proposed activation and rollback procedure.

## What is enforced

Every provider request goes through one of three protected seams (OpenAI Responses, Brave search,
Tavily search/extract). With the flag on, each attempt does this, in order:

1. **Price the worst case.** OpenAI: (request body bytes + configured overhead tokens) at the
   highest input rate, plus `max_output_tokens` at the output rate. Brave: one request. Tavily: the
   configured maximum credits for the operation and depth, times the number of URLs for an
   extraction; an absent depth (the provider's default) is priced at the dearer depth. An attempt
   that cannot be bounded is refused: another model, no `max_output_tokens`, a payload passed by
   keyword, anything billed outside the body (`previous_response_id`, `conversation`, `prompt`,
   `background`, `input_file`, `input_audio`, `item_reference`, non-inline images), a hosted tool
   (anything but `function` tools), a service tier other than `default`, an unknown Tavily argument
   or depth (`auto_parameters`, `include_usage`, `fast`, ...), more than 20 extraction URLs.
2. **Check the request's own ceiling.** The attempt's worst case is added to what this chat request
   has already authorized. Above the request ceiling for its scope, the attempt is refused before any
   ledger is touched (`422 processing_limit_reached`).
3. **Reserve, in one database transaction**, under row locks: the attempt-ceiling slot, then (unless
   the operator's spending hold is paused) the worst case in every bucket the attempt is charged to. The transaction commits before the request
   may be sent. If any bucket lacks room the whole transaction rolls back (`429 busy`) and no attempt
   slot is used.
4. **Dispatch**, only with both leases held.
5. **Settle or release.** Never dispatched: the whole reservation returns. Dispatched and usage
   reported: the actual cost is charged and the rest returns. Dispatched and the outcome is unknown
   (failure, timeout, unreadable usage): the full reservation stays charged.

An attempt is charged to these buckets, for the UTC day and the UTC month of its reservation:

| Bucket | Ceiling variable |
|---|---|
| GLOBAL | `KALILLAC_FINANCE_{DAY,MONTH}_GLOBAL_LIMIT_USD` |
| FREE (anonymous and signed-in non-paying) or PAID (verified paid entitlement) | `..._FREE_LIMIT_USD`, `..._PAID_LIMIT_USD` |
| Its provider | `..._OPENAI_LIMIT_USD`, `..._BRAVE_LIMIT_USD`, `..._TAVILY_LIMIT_USD` |
| Its signed-in account, in its scope (none for anonymous traffic) | `KALILLAC_FINANCE_ACCOUNT_{DAY,MONTH}_{FREE,PAID}_LIMIT_USD` (optional) |

Exposure is reserved plus settled. Admission requires exposure plus the new reservation to fit in
every one of those buckets.

### Guarantees

* No provider request is dispatched without a committed reservation for its worst-case cost.
* At admission, FREE, PAID and each provider never exceed their day and month ceilings, including
  under concurrent requests racing for the last dollars (row locks, verified with separate processes
  on PostgreSQL).
* FREE traffic can never use capacity reserved for PAID, and the reverse: FREE + PAID must be
  configured below GLOBAL, with a minimum headroom.
* One chat request can never have more than its request ceiling authorized across all of its model
  calls, tool-loop turns, searches and retries.
* Money whose outcome is unknown is always charged, never refunded on a guess. This includes a
  process death, a database failure at settlement and an operator reconciliation.
* Every release and settlement applies exactly once. A duplicate or late resolution of the same
  reservation changes nothing.
* With account ceilings configured, one account's exposure never exceeds its scope's account
  ceiling for the day and month, also under concurrent requests of that account (PostgreSQL), and
  a signed-in request whose account is unknown is refused.
* While the spending hold is paused nothing new is admitted; a hold that cannot be read admits
  nothing. Attempts admitted before the pause settle normally.
* A failed response (provider error, lost connection, timeout, refusal before dispatch) never uses
  the customer's response allowance; its provider expense stays charged in the ledger.
* Paid status is never inferred. A request is charged to PAID only with a request-bound entitlement
  issued from the verified entitlement record; no production code issues one yet.

### Limits of the guarantee

* The ledger is Kalillac's own conservative accounting from the configured prices. It is not the
  provider's invoice. A wrong configured price makes the ledger wrong.
* The OpenAI input bound depends on the configured overhead
  (`KALILLAC_FINANCE_OPENAI_INPUT_OVERHEAD_TOKENS`) covering tokens the provider adds itself. If a
  response ever reports more tokens than the bound, the actual cost is still charged in full, the
  excess is recorded as an overrun and the scope is latched (below). The GLOBAL headroom exists to
  absorb that case.
* Tavily usage is not requested from the provider, so each Tavily operation is charged its
  configured maximum credits (extraction: per URL, although Tavily bills per 5 URLs).
* Account ceilings bind signed-in accounts only. Anonymous traffic is bounded by FREE, the request
  ceiling and the anonymous quotas. Account buckets start at zero when 0031 is applied.
* A response reporting a service tier other than `default` is charged at least its reservation and
  latches its scope; its true cost at that tier is not priced.
* `finance_reservations` grows by one row per provider attempt and is never pruned by the
  application, which has no DELETE privilege. A retention procedure is a follow-up.

## Unsafe latches

A settlement above its reservation, or usage above the reserved bound, inserts a durable latch for
that scope. A latched scope admits nothing; a GLOBAL latch (overrun reaching the configured
headroom, or GLOBAL exposure reaching its ceiling during an overrun) stops everything. The
application can insert a latch but cannot update or delete one, so neither a restart nor
application code clears it. Clearing is an explicit operator action with the owner role, after the
cause is understood.

## Failure behaviour

| Situation | Result | Evidence (test) |
|---|---|---|
| Scope, GLOBAL or provider ceiling reached, including concurrent racers | Refused before dispatch, `429 busy`, no attempt slot used | `test_finance_concurrent_*`, `test_provider_day_ceiling_refuses_only_that_provider` |
| Request ceiling reached | Refused before any ledger, `422 processing_limit_reached` | `test_request_ceiling_bounds_all_attempts_of_one_request` |
| Database unavailable at reservation | No dispatch, `503` | `test_database_unavailable_means_no_dispatch` |
| Local rejection before dispatch | Both leases released | `test_failure_before_dispatch_releases_both_leases` |
| Provider failure or timeout after dispatch | Full reservation charged | `test_dispatched_failure_settles_at_the_full_reservation` |
| Usage missing, malformed or partial | Full reservation charged | `test_unpriceable_usage_keeps_the_full_reservation` |
| Provider retry | A new attempt with its own reservation, counted toward the same request ceiling | `test_request_ceiling_bounds_all_attempts_of_one_request` |
| Process killed before or after dispatch | Reservation stays outstanding and charged across a restart | `test_finance_killed_worker_stays_charged_across_a_restart` |
| Database failure at settlement | Reservation stays outstanding and charged; the request still counts it in full | `test_settlement_database_failure_stays_charged`, `test_unconfirmed_settlement_and_dispatched_failure_stay_authorized` |
| Duplicate or conflicting settlement or release | No change | `test_duplicate_and_conflicting_resolutions_apply_exactly_once` |
| Actual cost above the reservation | Charged in full, overrun recorded, scope latched | `test_free_overrun_latches_free_and_keeps_safe_paid_capacity` |
| Overrun reaching the GLOBAL headroom | GLOBAL latched, everything stops | `test_overrun_exhausting_global_headroom_stops_everything` |
| UTC day or month rollover during a request | Settled in the period it was reserved in | `test_utc_day_rollover_keeps_old_reservations_in_their_own_day` |
| Spending hold paused, or unreadable | Refused before dispatch, `503`, no attempt slot used | `test_a_paused_hold_admits_nothing_and_resume_reopens`, `test_an_unreadable_hold_refuses_admission` |
| Pause during an admission in progress | The pause waits; that attempt is admitted and settles; every later one is refused | `test_a_pause_waits_for_an_admission_in_progress_and_refuses_every_later_one` (PostgreSQL) |
| Account ceiling reached, including concurrent requests of one account | Refused before dispatch, `429 account_processing_limit_reached` | `test_each_account_is_bounded_by_its_own_ceiling`, `test_concurrent_admissions_of_one_account_never_pass_its_ceiling` (PostgreSQL) |
| Signed-in request without a known account (account ceilings on) | Refused, `503` | `test_a_signed_in_request_without_an_account_is_refused_when_account_ceilings_apply` |
| Cost outside the body, hosted tool, other tier, keyword payload, unknown Tavily argument | Refused before any ledger, `503` | `test_openai_input_billed_outside_the_body_is_refused`, `test_unpriced_tavily_operations_are_refused`, `test_a_payload_passed_by_keyword_is_refused_before_anything` |
| Response reports another service tier | Charged at least the reservation, scope latched | `test_a_priority_billed_response_latches_its_scope` |
| Usage too large to price (tokens above 2,000,000, Tavily credits above 1,000) | Full reservation charged, scope latched | `test_usage_too_large_to_price_is_charged_in_full_and_flagged`, `test_a_tavily_bill_beyond_any_operation_latches_its_scope` |
| Failed response (provider error, lost connection, timeout) | No customer allowance used; expense charged in full | `test_a_failed_response_uses_no_allowance_but_its_expense_stays_charged` |
| Account deleted with reservations | Its buckets are deleted; its reservations stay as anonymous history and still settle | `test_deleting_an_account_removes_its_buckets_and_keeps_the_ledger_consistent` |
| Duplicate client request | A separate request with its own reservations and its own ceiling; there is no client idempotency key | by design |

SQLite tests: `tests/test_financial_pricing.py`, `tests/test_finance_ledger.py`,
`tests/test_finance_budgets.py`, `tests/test_finance_spending_controls.py`,
`tests/test_finance_allowance.py`. PostgreSQL tests: `tests/test_provider_controls_postgres.py`
(run by `.github/workflows/provider-ceilings-postgres.yml`) and
`tests/test_finance_spending_controls_postgres.py` (run with `tools/run_with_disposable_postgres.py`).

## Configuration

Every value is explicit. There are no defaults and no production amounts in source; with the flag
on, a missing, malformed, inconsistent or unrecognised `KALILLAC_PRICE_*` / `KALILLAC_FINANCE_*`
variable stops start-up. Dollar amounts are plain decimals with at most six decimal places.
`KALILLAC_PROVIDER_CEILINGS_ENABLED` must also be on.

**Prices** (`kalillac_finance/pricing.py`): `KALILLAC_PRICE_OPENAI_MODEL` (must equal the configured
model), `KALILLAC_PRICE_OPENAI_{INPUT,CACHED_INPUT,CACHE_WRITE,OUTPUT}_USD_PER_MTOK`,
`KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS` (a threshold or `none`) with its four
`..._LONG_CONTEXT_*_USD_PER_MTOK` rates when a threshold is set,
`KALILLAC_FINANCE_OPENAI_INPUT_OVERHEAD_TOKENS`, `KALILLAC_PRICE_BRAVE_USD_PER_REQUEST`,
`KALILLAC_PRICE_TAVILY_USD_PER_CREDIT`,
`KALILLAC_FINANCE_TAVILY_MAX_CREDITS_{SEARCH,EXTRACT}_{BASIC,ADVANCED}`.

**Budgets** (`kalillac_finance/limits.py`), fifteen variables:

| Variables | Rule |
|---|---|
| `KALILLAC_FINANCE_{DAY,MONTH}_{GLOBAL,FREE,PAID}_LIMIT_USD` | FREE + PAID below GLOBAL by at least the minimum headroom; each day value at most its month value |
| `KALILLAC_FINANCE_MIN_HEADROOM_PERCENT` | Whole percent of GLOBAL, 1 to 90 |
| `KALILLAC_FINANCE_{DAY,MONTH}_{OPENAI,BRAVE,TAVILY}_LIMIT_USD` | At most the period's GLOBAL; day at most month; `0` closes that provider |
| `KALILLAC_FINANCE_MAX_REQUEST_{FREE,PAID}_USD` | At most the scope's day ceiling |
| `KALILLAC_FINANCE_ACCOUNT_{DAY,MONTH}_{FREE,PAID}_LIMIT_USD` | Optional: all four or none; each at most its scope's ceiling for the period; day at most month |
| `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS` | `true` or `false` (default): `true` makes the four account ceilings mandatory, and refuses start-up with Financial Safeguards off |

Signed-in exposure is recorded per account whether or not account ceilings are set; they are
enforced only when set.

Sizing a request ceiling: one model attempt reserves
`(body bytes + overhead tokens) x highest input rate + max_output_tokens x output rate`, and a chat
request may make up to `KALILLAC_REQUEST_MAX_MODEL_ATTEMPTS` model attempts and
`KALILLAC_REQUEST_MAX_SEARCH_ATTEMPTS` searches. A confirmed settlement returns the unused part of
each reservation to the request, so the ceiling binds on what is in flight plus what was actually
charged, not on the sum of worst cases.

## Operator command

`tools/finance_ledger_admin.py`, run from `candidate/`. It prints amounts, dates, scope and
provider names only.

| Command | Database identity | Effect |
|---|---|---|
| `report [--json]` | application | Read-only. Exposure against every ceiling for the current UTC day and month, outstanding reservations, latches, and a recomputation of every bucket from the reservation rows. Exit 3 if any bucket differs. |
| `resolve-stale --older-than-hours N [--apply]` | application | Finalises outstanding reservations older than N hours (at least 1) at their full reserved amount. Exposure does not change. Dry run without `--apply`. One transaction and one `finance_operator_actions` row per reservation. |
| `clear-latch --scope S --expect-reason R --apply` | migration login (assumes the owner role) | Removes one latch only if its reason matches, and records the action. |
| `pause-spending --apply`, `resume-spending --apply` | migration login (assumes the owner role) | Emergency stop: appends one `finance_spending_holds` row. A pause waits for admissions in progress, then every new admission is refused (`503`) until resume. A repeat is a no-op. Clears no latch, reverses no reservation. |
| `compare-provider --provider P --day D` or `--month M`, `--provider-usd X [--tolerance-usd T] [--tolerance-percent N] [--json]` | application | Read-only. The ledger's exposure for that provider and UTC period against the figure the owner reads from the provider's usage page (no network call). Tolerance: the larger of T dollars (0.01) and N% (5). Exit 6: provider above ledger (unseen spend); exit 7: ledger above provider. |

`report` also lists anomalies: latches, ledger drift, stale reservations, the hold, overruns, and
scopes, providers and accounts at 80% or more of a ceiling. The operator administration API reads
the same through `finance_admin.summary`, `anomalies` (both inside `read_snapshot`) and
`account_exposure`.

`finance_operator_actions` is append-only for the application role.

## Schema

Migration `0015_finance_ledger` (in production): `finance_ledger_buckets`, `finance_reservations`,
`finance_unsafe_latches`. Migration `0016_finance_provider_budgets` (not in production):
`finance_provider_buckets`, `finance_operator_actions`. `0016` refuses to run if
`finance_reservations` holds any row, because provider buckets start at zero. Migration
`0031_finance_spending_controls`: `finance_spending_holds` (application role: SELECT only),
`finance_account_buckets` (SELECT, INSERT, UPDATE) and `finance_reservations.account_id`; both
reference `users` (deleting an account deletes its buckets and detaches its reservations). With
the flag on, every admission is refused until `0031` is applied.

## Activation proposal

Nothing below has been done. Each numbered step is an owner approval gate.

**Decisions needed from the owner first**

1. The fifteen budget values above. No amount has been chosen or suggested in source.
2. Confirmation that the configured prices match the providers' current published prices on the
   day of activation, and the OpenAI overhead and Tavily credit maxima.
3. Approval to apply migrations `0016` and `0031` to the production database, and whether to set
   the account ceilings (`KALILLAC_FINANCE_ACCOUNT_*`).
4. Approval of a release-tooling update (below) and an activation window.

**Prerequisite engineering, not yet done**

The reviewed release tooling (`deploy/release`, commit `184ee0a`) assumes Financial Safeguards are
off: `preflight.py` requires no financial configuration, release facts list the flag under
`FLAGS_OFF`, and the database check requires the three ledger tables to be empty. Activating
enforcement needs a reviewed tooling change that (a) carries release facts for the new application
commit with `MIGRATION_HEAD` and `DB_REVISION` at `0016` and five financial tables, (b) lets a
release declare the flag on and verifies the complete financial configuration by name and hash,
never by value, and (c) accepts a non-empty ledger once the flag is on.

**Procedure**

1. Apply migration `0016` with the migration login. The running release (`54e38ecf`, flag off)
   ignores the new tables. Confirm revision `0016_finance_provider_budgets` and five empty tables.
2. Stage and activate the new application release **with the flag still off**, using the release
   tooling. Confirm `ACTIVE_<short>` and an end-to-end Free Chat response.
3. Add one systemd drop-in holding the complete financial configuration and the flag. No secret
   is involved.
4. Restart once through the release tooling. Start-up refuses on any configuration error, which the
   tooling treats as a failed activation and rolls back.
5. Verify: `finance_ledger_admin.py report` exits 0 with ceilings shown; one Free Chat request
   produces settled rows; no `WARN: FINANCE_` line other than expected ceiling refusals.
6. For the first days, run `report` daily and compare the ledger with the providers' own usage
   pages.

**Never enable the flag on release `54e38ecf`.** That release predates provider buckets; with
migration `0016` applied it would write reservations without them.

## Rollback

* **Disable enforcement:** remove the financial drop-in (flag off) and restart once. The
  application returns to exactly the attempt-ceiling behaviour. Ledger rows stay as history.
* **Roll back the release:** `rollback.sh`, as today. Do this only with the flag off.
* **Database:** do not downgrade `0016`. The additional tables are unused while the flag is off,
  and a downgrade would discard financial history.
* Re-enabling later is safe: buckets are only written while the flag is on, so they stay
  consistent with the reservation rows. Run `report` first.

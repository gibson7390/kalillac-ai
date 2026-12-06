# Owner dashboard acceptance (staging, owner-run)

The owner runs this procedure on **staging**, at the release commit that production will run, before the
dashboard is relied on in production. It checks five things against independent sources:
* financial figures;
* customer and subscription status;
* spending controls;
* support requests;
* operational health.

Each step has exact pass criteria and lists the evidence to keep. Nothing here changes code or production. It
uses Stripe **test mode** only.

References:
* `docs/OWNER_DASHBOARD.md`: what the dashboard is;
* `docs/OWNER_ADMIN_API.md`: every route;
* `deploy/admin/README.md`: the service;
* `candidate/FINANCIAL_SAFEGUARDS.md`: the ledger;
* `docs/STRIPE_TEST_MODE_SETUP.md`: Stripe test mode.

## Read this first: actual, projected and estimated money

The dashboard holds **no record of money collected**. The database stores no amounts
(`candidate/kalillac_admin/business.py:3-11`). Every dollar figure it shows falls into one of three kinds:

| Kind | What it is | Where the owner reads it | The dashboard's figure and its source |
| --- | --- | --- | --- |
| **(a) ACTUAL collections** | What Stripe charged, refunded, disputed, its fees, and payouts | **Stripe Dashboard only** (test mode: *Balance → Transactions*, *Payments*, *Invoices*) | **None.** `/revenue` names Stripe as the authority for revenue (`authoritative.revenue = "stripe_dashboard"`, `business.py:60`). |
| **(b) PROJECTED revenue** | Active subscriptions × the configured list price, for one month | `/admin/v1/revenue`, panel *Revenue, provider cost and margin (estimate)* | `estimated_monthly_revenue_usd` = `subscriptions.active` × `KALILLAC_ADMIN_PLAN_PRICE_USD` (`business.py:35-38`). `active` is the count of `account_billing` rows whose mirrored `subscription_status` is `active` (`kalillac_admin/queries.py:64-68`); `trialing` and `past_due` are shown but not counted. The price is this server's setting, not read from Stripe. Unset, the figure is `null`. `basis: "estimate"`, and `excludes` lists Stripe fees, taxes, refunds, discounts, hosting and other costs (`business.py:19,58-63`). |
| **(c) ESTIMATED provider costs** | The Financial Safeguards ledger: reservations and settlements priced with the **configured** prices, conservatively | `/admin/v1/revenue` → `provider_cost`; `/admin/v1/finance` → `summary` | `month_to_date_usd` and `by_provider_month_to_date_usd`: the provider buckets' `settled` amounts for the current UTC month. `in_flight_usd`: their `reserved` amounts, admitted but not yet settled. `projected_month_usd`: month to date × days in month ÷ elapsed time, with a minimum of one hour (`business.py:40-52`; buckets from `kalillac_db/repositories/finance_admin.py:134-162`). `estimated_monthly_margin_usd` = (b) minus `projected_month_usd` (`business.py:54-57`). In `/finance`, `reserved`, `settled`, `overrun` and `limit` are **integers in micro-dollars** (1 USD = 1,000,000). |

Why (c) is an estimate, not the invoice:
* a dispatched attempt whose outcome is unknown is charged its full reservation;
* Tavily is charged its configured maximum credits;
* a wrong configured price makes the ledger wrong;

(`FINANCIAL_SAFEGUARDS.md`, "Limits of the guarantee"). The providers' own invoices and usage pages are the
authority for what was spent. `finance_ledger_admin.py compare-provider` measures the gap.

**Known labelling gaps** (reported to engineering, not changed here). Read the figures as the table says:
* Corrected: `/revenue` reports `authoritative.provider_cost = "provider_invoices"` and
  `estimated_from.provider_cost = "finance_ledger_configured_prices"` (`business.py:60-62`). The dashboard's
  header, `business.py:6-10` and `docs/OWNER_ADMIN_API.md` (`/revenue`) say the same: the ledger is authoritative
  for what the service **admitted and reserved**; for **cost**, the providers' invoices are. It formerly named
  the ledger the authority for provider cost.
* `provider_cost.month_to_date_usd` does not say "estimated" in its name. Only the panel title and
  `basis: "estimate"` do.
* `/finance` amounts carry no unit. They are micro-dollars, while `/revenue` shows dollars.
* (b) multiplies **every** active subscription by the one monthly list price. An annual Price in
  `KALILLAC_STRIPE_ALLOWED_PRICE_IDS`, a coupon or a trial makes it differ from what Stripe will collect.

## Prerequisites

1. Staging runs the release commit under test, following `deploy/staging/README.md` steps 1-9. Its
   `settings.env` comes from the current template, which includes:
   * `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true` and the four account ceilings;
   * `KALILLAC_SUPPORT_ENABLED=true`;
   * Stripe test mode with the test Price.
2. Monitoring is installed on staging (`docs/OPERATIONS_MONITORING.md`, "Activation", steps 1-7):
   * `KALILLAC_OPS_METRICS_ENABLED` and the ops state settings in the application;
   * the `ops-check` timer;
   * the ops API with its own token.
3. The owner administration service is installed and started on staging (`deploy/admin/README.md`, sections
   1-4), with `KALILLAC_ADMIN_PLAN_PRICE_USD` equal to the Stripe test Price's monthly amount,
   `KALILLAC_ADMIN_OPS_URL` set, and the Financial Safeguards lines copied. ADM-1 is off: reconcile, cancel and
   closure requests answer `not_configured`. That is expected and not a failure.
4. The tunnel is open, `ssh -N -L 8070:127.0.0.1:<ADMIN_PORT> <owner>@<staging host>`, and the dashboard shows
   `/health` `ok`.
5. Two command contexts on the staging host, as root, from the staging runbook's names:

```
# The application's database environment (report, compare-provider):
S="systemd-run --wait --collect --pipe -p User=USER -p Group=GROUP -p WorkingDirectory=REL/candidate
   -p EnvironmentFile=DIR/deployment.env -p EnvironmentFile=DIR/settings.env
   -p LoadCredential=kalillac_db_password:DIR/private/kalillac_db_password
   VENV/bin/python3 -B tools/finance_ledger_admin.py"
# The migration login's environment, which assumes the owner role (pause-spending, resume-spending).
# The two /root files are temporary, root 0600, and are deleted at the end.
install -o root -g root -m 0600 /dev/null /root/stg-migration-password
VENV/bin/python3 -I -c 'import json, sys; sys.stdout.write(json.load(open(sys.argv[1]))["password"])' \
  DIR/private/migration-login.json > /root/stg-migration-password
printf 'KALILLAC_DB_USER=kalillac_stg_migrate\n' | install -o root -g root -m 0600 /dev/stdin /root/stg-migration-user.env
M="systemd-run --wait --collect --pipe -p User=USER -p Group=GROUP -p WorkingDirectory=REL/candidate
   -p EnvironmentFile=DIR/deployment.env -p EnvironmentFile=DIR/settings.env -p EnvironmentFile=/root/stg-migration-user.env
   -p LoadCredential=kalillac_db_password:/root/stg-migration-password
   VENV/bin/python3 -B tools/finance_ledger_admin.py"
```

6. On the owner's computer, an evidence folder **outside the repository**, for example
   `kalillac-dashboard-acceptance-<first 8 hex>-<date>/`. For JSON evidence through the tunnel:

```
read -rs ADMIN_TOKEN; read -rs OPS_TOKEN          # pasted, not echoed, not in history
get() { curl -sS -H "Authorization: Bearer $ADMIN_TOKEN" -H "X-Kalillac-Ops-Token: $OPS_TOKEN" \
        "http://127.0.0.1:8070/admin/v1/$1"; }
post() { curl -sS -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
         -d "$2" "http://127.0.0.1:8070/admin/v1/$1"; }
opid() { python3 -c "import uuid; print(uuid.uuid4())"; }
```

The evidence never holds a token, password, API key, reset link or full card number. `/accounts/{id}` and
support details contain e-mail addresses, so keep the folder private.

Test data (Stripe test mode only):
* account **A**, a verified test customer who will subscribe;
* account **B**, who stays Free;
* account **C**, who subscribes and then cancels at period end.

Use card `4242 4242 4242 4242`. Start from a staging database with no other paying accounts, or record the
counts before starting (step 0).

## 0. Baseline

Save `get overview`, `get subscriptions/summary`, `get revenue`, `get finance`, `get spending-hold` and
`sudo $S report --json` as `00-*.json`.

**Pass:** every call answers 200.
* `/finance.configuration` is `on`.
* `/spending-hold.control.state` is `open`, with `protection: "enabled"`, not `unknown`. If it is unknown, the
  ops token, metrics or the 15-minute `ops_check` evidence is missing: fix that before going on.
* `admin_configuration_agrees` is `true`.
* `report` exits 0 (no drift).

## A. Financial accuracy

**A1. Actual collections (Stripe).**
1. A and C each subscribe through the staging site.
2. In the Stripe Dashboard (**test mode**), export *Balance → Transactions* (or *Payments*) for today as CSV,
   and screenshot the two invoices.

**Pass:**
* Stripe shows exactly two successful charges of the Price's amount, plus their fees.
* No dashboard panel or JSON field presents a charged, collected, refunded or net amount.
* `/revenue` still says `basis: "estimate"` and `authoritative.revenue: "stripe_dashboard"`.

**Evidence:** `A1-stripe-balance-transactions.csv`, `A1-invoices.png`.

**A2. Projected revenue.** `get revenue > A2-revenue.json`.

**Pass, all exact:**
* `subscriptions.active` = baseline + 2, and equals the number of *Active* subscriptions on the test Price in
  Stripe (*Subscriptions*, filter Active).
* `price_per_month_usd` equals the Stripe test Price's monthly amount.
* `estimated_monthly_revenue_usd` = `subscriptions.active` × `price_per_month_usd`, to the cent.

The figure is **not** compared with A1 for equality. Write down the difference and its reason (fees, timing,
proration, taxes). A difference is not a failure. A figure presented as collected money would be.

**A3. Estimated provider costs.**
1. As A and as B, send a known number of chats. Record the count and the UTC times, and use at least one
   search.
2. Stop sending traffic. `get revenue > A3-revenue.json`, `get finance > A3-finance.json` and
   `sudo $S report --json > A3-report.json`.
3. The next UTC day, once the providers' usage pages show the closed day, read each provider's figure for that
   UTC day for **staging's own keys**: the OpenAI usage page for the staging project, the Brave dashboard and
   the Tavily dashboard. Run `sudo $S compare-provider --provider <p> --day <YYYY-MM-DD> --provider-usd <figure> --json`
   for `openai`, `brave` and `tavily`.

**Pass:**
* `provider_cost.month_to_date_usd` equals the sum of `by_provider_month_to_date_usd`.
* With no traffic, `in_flight_usd` is `0.00`.
* Each provider's `month_to_date_usd` equals that provider's month `settled` in `A3-finance.json` and in
  `report`, divided by 1,000,000 and rounded to the cent.
* `projected_month_usd` is labelled a projection, and is greater than or equal to month to date.
* Every `compare-provider` exits **0** (within the larger of $0.01 and 5%) or **7** (ledger above the
  provider). Each 7 needs a written explanation: the conservative charges listed above. Exit **6** (the
  provider above the ledger: spend the ledger did not see) **fails** the acceptance until it is explained and
  corrected. A wrong configured price is the usual cause.

**Evidence:** the three JSON files, the `compare-provider` outputs, and screenshots of each provider's usage
for the day.

## B. Customer and subscription status

**B1.** `get overview > B1-overview.json`. **Pass:** `accounts.total` and `accounts.verified` equal the counts
`sudo -u postgres psql -d kalillac_staging_v1 -Atc "SELECT count(*), count(email_verified_at) FROM kalillac.users"`
returns. `plan.paid_now` equals `/subscriptions/summary.paid_entitlements_now`.

**B2.** Find A's id in `get "subscriptions?status=active"`, then `get accounts/<A id> > B2-account-A.json`.
**Pass:**
* `billing.subscription_status` is `active`;
* the entitlement is paid and effective;
* `billing_resolved` is true;
* the Stripe ids and `current_period_end` equal Stripe's subscription for A.

B (Free) has no subscription row and a free entitlement.

**B3.** As C, cancel in the Stripe customer portal (at period end). **Pass:**
* `/subscriptions/summary.cancel_scheduled` = baseline + 1;
* `get "subscriptions?cancel_scheduled=true"` lists C with `cancel_at_period_end: true` and Stripe's period end;
* C's entitlement is still paid until then.

**B4.** Start a Checkout as B and abandon it on Stripe's page. **Pass:** `pending_checkouts` = baseline + 1, and
`get accounts/<B id>` shows the pending Checkout. An hour later, `get "anomalies?checkout_hours=1"` lists
`stale_pending_checkout` for B.

**B5.** `get anomalies > B5-anomalies.json`. **Pass:** no `critical` item. Each other item is explained by a
step above.

**Evidence:** the JSON files and Stripe screenshots of the three customers' subscriptions.

## C. Spending controls

**C1. Pause and resume from the dashboard.**
1. Press *Pause* and confirm. `get spending-hold > C1-paused.json`.
2. Send a chat as A and as an anonymous visitor.
3. Press *Resume*. `get spending-hold > C1-resumed.json`, then chat again.

**Pass:**
* While paused, `paused` is true, the revision is new and higher, and `control.state` is `admissions_blocked` (or
  `admissions_blocked_operations_outstanding` while admitted attempts settle), never `open`.
* Both chats are refused before any provider call (HTTP 503), and `report` shows no new reservation for them.
* `provider_spending_stopped` stays `not_established`.
* After resume, `state` is `open` and chats answer.
* `get "audit-events?action=spending_pause"` and `?action=spending_resume` each show an `intent` and an
  `outcome` row (`paused`, `resumed`) with actor `owner`.

**C2. Pause and resume with `finance_ledger_admin.py`** (the path that works without the dashboard).
1. `sudo $M pause-spending --apply`. **Pass:** the tool reports the pause; `sudo $S report` shows the hold
   paused; after a refresh, the dashboard shows `paused: true` with a new revision; a chat is refused.
2. Without refreshing the dashboard first, press *Resume* on a page that still shows the old revision.
   **Pass:** `hold_revision_changed`, and nothing changes.
3. `sudo $M resume-spending --apply`, then run it again. **Pass:** the second run is a no-op; the dashboard
   shows `open`; chats answer.
4. `rm /root/stg-migration-password /root/stg-migration-user.env`.

**C3. Account and scope ceilings.** `get finance > C3-finance.json`. **Pass:**
* the four account ceilings appear in the configuration;
* `account_exposure` lists A and B with their own exposure, in micro-dollars, matching `report`;
* no latch is set.

(Optional, owner's choice: set `KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD` very low, restart staging,
and see B refused with `429 account_processing_limit_reached` while A still answers. Then restore it.)

**Evidence:** the JSON files, the tool outputs, and the two audit-event lists.

## D. Support requests

1. As A, signed in, send a support request from the site (category `billing`).
2. Signed out, send one with a contact e-mail.
3. Signed out, send three more with the **same** contact e-mail within the hour. That makes five requests from
   this browser in the hour: the per-client limit is 5, and a sixth would get `429`.

**Pass:**
* `get support-requests` lists them newest first, with no e-mail and no message text. A's request is linked to
  A's account; the signed-out ones are linked to none.
* The fourth same-address request still answered `202` to the sender and is listed with
  `throttled: true` (`get "support-requests?throttled=true"`).
* `get support-requests/<A's id>` shows the message and `contact_email`.
* `post support-requests/<id>/notes '{"note":"acceptance note","operation_id":"'$(opid)'"}'` returns `added`.
  The note then appears under `internal_notes`, and A's own list (`GET /api/support/requests` in A's browser)
  shows **no** note.
* `post support-requests/<id>/status '{"status":"resolved","operation_id":"'$(opid)'"}'` returns `updated`.
  A's list shows `resolved`, and `get "audit-events?target_kind=support_request"` has the intent and outcome
  rows, without the note text.

**Evidence:** the list and detail JSON (private: it holds e-mail addresses) and the audit-events JSON.

## E. Operational health

1. In the dashboard, with the ops token: health, incidents, backup, recovery, encryption, release. Save
   `get operations/health` and the others as `E1-*.json`. **Pass:** each is `{"source": "ops", "document":
   ...}`, and `document` equals the ops API's own answer on the host
   (`curl -H "Authorization: Bearer <ops token>" http://127.0.0.1:<OPS_API_PORT>/ops/v1/health`). The release
   document's sha equals staging's `KALILLAC_RELEASE_SHA`. A component staging lacks (for example backups) is
   shown with the status the report states, never as `ok`.
2. **Failure display.**
   * Without the ops token: `ops_token_required` (400).
   * With a wrong one: `ops_token_refused` (502).
   * With the ops API stopped (`systemctl stop <UNIT_NAME>-ops-api`): `ops_unreachable` (503), and the spending
     hold's protection becomes `unknown`, never `enabled`.

   **Pass:** none of these is shown as a status. Start the ops API again.
3. **An incident.** Stop the staging application for at least five minutes (monitoring runs every minute).
   **Pass:** `operations/health` reports the application's component needing attention; `operations/incidents`
   shows an open incident; after the restart it is resolved.

**Evidence:** the JSON files, with times.

## F. Access boundary

**Pass:**
* From another machine, `curl http://<staging host>:<ADMIN_PORT>/` cannot connect.
* Through the tunnel, a request with a wrong token gets `401 not_authenticated`.
* After a page reload the dashboard asks for the tokens again, and no token appears in the URL, local storage or
  cookies (the browser's developer tools: Application).
* `systemd-analyze security <UNIT_NAME>-owner-admin` exposure is recorded.

## Result

The acceptance passes when every **Pass** above holds, with each explained difference written down. Keep a
one-page record in the evidence folder:
* release commit, staging host, date and owner;
* each step marked pass or fail;
* the A2 and A3 differences with their reasons;
* any deviation.

Clean up afterwards:
* delete the test customers in Stripe test mode if wanted;
* request closure of the test accounts through the site;
* `rm` the temporary `/root` files.

The record is the owner's. No tool reads it.

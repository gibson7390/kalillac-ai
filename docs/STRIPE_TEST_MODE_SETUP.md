# Stripe test-mode setup (staging only)

For the owner and an operator preparing the isolated staging environment. It sets up Stripe **test
mode** so the subscription, cancellation, refund and dispute flows can be exercised end to end with
Stripe's test cards. Nothing here uses live keys, creates a real charge or touches production.
Kalillac refuses to start billing if the key's mode and `KALILLAC_STRIPE_MODE` disagree, so a live key
cannot be used by mistake in a test configuration.

Where this sits in the release: production is activated N1 → C1 (commercial service, no billing) → C2
(customer account recovery, verified on staging and attested by the owner) → C3 (Stripe billing, **live**
mode), each by `deploy/release/reconfigure.sh` (`deploy/release/README.md`). Billing is C3, never C2. This
document is the staging rehearsal that C3 requires: the Stripe test-mode verification of the exact commit
(`deploy/release/profiles/C3-billing.env.template`) and the probes of G2/C0.2 (`docs/LAUNCH_INTEGRATION.md`).

**Every run below needs the owner's separate authorization.** Nothing in this repository contacts Stripe
by itself, hosted CI never does, and no CI secret holds a Stripe key.

Decisions this needs from the owner first: the subscription price and interval (no price has been
assumed), and the product name customers will see. Test mode accepts any value; use the intended one
so the Checkout page looks as customers will see it.

## 1. In the Stripe Dashboard, test mode

1. Switch the Dashboard to **Test mode**.
2. **Product catalog > Add product**: the Premium product, one recurring Price (monthly, the owner's
   amount). Copy the Price id (`price_...`). Add an annual Price later the same way if wanted.
3. **Settings > Billing > Customer portal**: allow cancelling subscriptions and updating payment
   methods; set the return link to the staging site.
4. **Developers > API keys**: a test-mode key of staging's own, never one installed anywhere else. Either the
   test secret key (`sk_test_...`), or a new restricted key (`rk_test_...`, **Create restricted key**) with
   exactly these permissions and **None** for every other resource:

   | Permission | Level | Used by |
   |---|---|---|
   | Checkout Sessions | Write | the application (create, expire, list, retrieve); `stripe_probes.py` |
   | Customer portal | Write | the application (portal sessions); `stripe_test_mode_verify.py` (configurations) |
   | Subscriptions | Write | the application (schedule, resume, cancel, list, retrieve); `stripe_test_mode_verify.py --exercise-account`; `stripe_probes.py` (list) |
   | Invoices, PaymentIntents | Read | the application and `stripe_probes.py` (the A3 customer listings) |
   | Charges, Disputes | Read | the application (refund and dispute facts) |
   | Customers, Prices, Products | Read | `stripe_probes.py` and `stripe_test_mode_verify.py` (preconditions), Checkout's line items |
   | Webhook Endpoints | Read | `stripe_test_mode_verify.py` (the endpoint covers every event) |

   Every tool and the application pin test mode by the prefix (`sk_test_` or `rk_test_`) and Stripe's own
   `livemode: false` answer. A missing permission answers 403, which matches no expected answer: the check or
   probe FAILs (or aborts), it never passes. Add the permission to the same key in place and run again. Never
   copy a `sk_live_` or `rk_live_` key for staging.
5. **Developers > Webhooks > Add endpoint**: `https://<staging host>/api/billing/stripe/webhook`, with
   exactly these events:
   `checkout.session.completed`, `checkout.session.expired`, `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `customer.subscription.paused`, `customer.subscription.resumed`,
   `invoice.paid`, `invoice.payment_succeeded`, `invoice.payment_failed`, `charge.refunded`,
   `charge.dispute.created`,
   `charge.dispute.updated`, `charge.dispute.closed`, `charge.dispute.funds_withdrawn`,
   `charge.dispute.funds_reinstated`. Copy its signing secret (`whsec_...`).

## 2. Where the secrets live

Both secrets are systemd credentials: the application reads them from `$CREDENTIALS_DIRECTORY`
(`stripe_secret_key`, `stripe_webhook_secret`). They are never in an environment file, a commit, a
command line or a log. The environment names `KALILLAC_STRIPE_SECRET_KEY` / `KALILLAC_STRIPE_WEBHOOK_SECRET`
are a development and test fallback only. One location per environment:

| Environment | Secret files | Loaded by |
|---|---|---|
| Staging (test mode) | `DIR/private/stripe_secret_key` (the `sk_test_` or `rk_test_` key) and `DIR/private/stripe_webhook_secret` (the `whsec_` secret), each `root:root 0600`, written as in `deploy/staging/README.md` section 5 | the staging unit (`deploy/staging/kalillac-staging.service.template`): `LoadCredential=stripe_secret_key:DIR/private/stripe_secret_key` and `LoadCredential=stripe_webhook_secret:DIR/private/stripe_webhook_secret` |
| Production (C3, live mode) | Two root-only files (mode 600 or 400), for example `/etc/kalillac/private/stripe_secret_key` and `/etc/kalillac/private/stripe_webhook_secret` | the service's drop-in: `LoadCredential=stripe_secret_key:<file>` and `LoadCredential=stripe_webhook_secret:<file>`, then `systemctl daemon-reload` (`deploy/release/profiles/C3-billing.env.template`). Neither environment name may appear in the service's EnvironmentFile: `reconfigure.sh` refuses C3 if it does (`stripe_credentials_ready`) |

Ordinary settings in the staging environment (`deploy/staging/settings.env.template`):

```
KALILLAC_BILLING_ENABLED=true
KALILLAC_STRIPE_MODE=test
KALILLAC_STRIPE_PRICE_ID=price_...                 (the Checkout Price)
KALILLAC_STRIPE_ALLOWED_PRICE_IDS=price_...        (every Price that grants Premium, comma-separated)
KALILLAC_BILLING_SUCCESS_URL=https://<staging host>/account?checkout=success
KALILLAC_BILLING_CANCEL_URL=https://<staging host>/account?checkout=cancelled
KALILLAC_BILLING_PORTAL_RETURN_URL=https://<staging host>/account
```

Billing also requires accounts and the database (`KALILLAC_ACCOUNTS_ENABLED`, `KALILLAC_DB_ENABLED`).
Staging's own database must be migrated to the release's head, `0039_billing_closure_guard`; start-up
verifies its closure guard. Start-up names any missing or invalid setting and refuses.

## 3. Exercising the flows (test cards only)

| Flow | How |
|---|---|
| Subscribe | Sign in on staging, start Checkout, pay with `4242 4242 4242 4242`, any future date, any CVC. Premium appears after the `checkout.session.completed` and subscription webhooks. |
| Payment needing authentication | Card `4000 0025 0000 3155`. |
| Renewal | Advance a test clock past the period end. `invoice.paid` reconciles and the recorded period moves forward. |
| Failed renewal | Card `4000 0000 0000 0341` (attaches, then fails), or advance a test clock in the Dashboard. `invoice.payment_failed` reconciles; the account stays Premium while Stripe reports `past_due`, then follows Stripe's final status. |
| Cancel | Account page Cancel (`POST /api/account/billing/cancel`) or the Customer portal. `GET /api/account/billing` shows `cancellation_scheduled: true` and `access_until`; Resume (`POST /api/account/billing/resume`) undoes it. After the period end Stripe sends `customer.subscription.deleted` and the account returns to Free. |
| Closure with billing unresolved | With a live subscription not set to end, request account deletion: `409 billing_resolution_required`, still signed in. Cancel at period end, then retry: the request succeeds. `python tools/v1_account_support.py billing <account-uuid>` shows the blockers. |
| Refund | Dashboard > the payment > Refund. A billing case appears (`python tools/billing_cases.py list`). Access is unchanged; the operator decides. |
| Dispute | Pay with `4000 0000 0000 0259`; Stripe opens a dispute. A billing case appears and follows the dispute to its outcome. |
| Missed webhook | Disable the endpoint, change a subscription, re-enable, then `python tools/reconcile_billing_account.py <account-uuid> --expect-stripe-mode test --apply`, or for every account needing attention `python tools/billing_reconcile_all.py` (dry run) then `--apply --expect-stripe-mode test`. |

### Scripted checks

`python tools/stripe_test_mode_verify.py --i-am-authorized [--exercise-account <synthetic-account-uuid>]`
(from `candidate/`, in the staging environment) checks the Price, Customer Portal and webhook endpoint
configuration read-only and, with `--exercise-account`, schedules and resumes the cancellation of that
synthetic account's test subscription, comparing Kalillac's record with Stripe's after each step. It
then prints the manual exercises above. It refuses unless the flag is given, `KALILLAC_STRIPE_MODE=test`,
the key starts with `sk_test_` or `rk_test_`, and no CI marker is set; it is never run in CI. Its output names checks and
outcomes only.

The Stripe CLI (`stripe listen --forward-to https://<staging host>/api/billing/stripe/webhook` and
`stripe trigger <event>`) can drive the same events without the Dashboard.

## 4. Acceptance probes and the webhook check (G2, C0.2)

Two tools, both run from `candidate/` with the release's interpreter (`VENV/bin/python3 -B`). Each one
refuses in these cases:
* `--expect-mode test` is missing;
* `--i-am-authorized` is missing (the tool then prints its plan and sends nothing);
* a CI marker is set;
* the secret is not a test-mode secret.

Each run writes one evidence JSON: a new file, mode 0600. The file holds the timestamp, the tool's SHA-256
and, per check, the expected and observed status, error type/code and object status. It never holds a
key, a signature, a full body or an object id. Keep the evidence files with the owner's C0.2 record,
outside the repository. A FAIL is an acceptance blocker: record it; do not retry or work around it.

### 4.1 Stripe API probes: `tools/stripe_probes.py`

What each probe sends and expects is in `ci/commercial/stripe_probes.md`. It needs a test Price and one
**prepared test customer** (P5a, then P6a/c/d on the same customer):

1. In the Dashboard (test mode), create one customer on a **test clock**. Give it subscriptions to the test
   Price that end in each of `active`, `trialing`, `past_due`, `incomplete`, `paused` and `canceled`. The order
   matters, because advancing the clock moves every subscription of the customer:
   * first the clock-driven ones: `past_due` is a renewal that fails (card `4000 0000 0000 0341` as its
     payment method, then advance past the period end); `paused` is a trial that ends with no payment
     method, with the trial's end behaviour "pause";
   * after the last advance, `active` (card `4242 4242 4242 4242`), `trialing` (a trial longer than the run)
     and one that you cancel;
   * last, `incomplete` (card `4000 0000 0000 0341`, first payment fails) within 23 hours of the run: Stripe
     moves an unpaid incomplete subscription to `incomplete_expired` after that.
   The subscriptions leave at least 2 invoices and 2 PaymentIntents on the customer, which P6c/P6d need.
   P6b creates (and then expires) its own 2 open Checkout Sessions.
2. Dry run (no file read, nothing sent): `VENV/bin/python3 -B tools/stripe_probes.py --expect-mode test`.
3. The run, as root on the staging host (the key file is staging's own `sk_test_` or `rk_test_` credential):

   ```
   E=/root/kalillac-c02 && sudo install -d -o root -g root -m 0700 $E
   cd REL/candidate && sudo VENV/bin/python3 -B tools/stripe_probes.py --expect-mode test --i-am-authorized \
       --key-file DIR/private/stripe_secret_key --price price_... --customer cus_... \
       --evidence $E/stripe-probes-$(date -u +%Y%m%dT%H%M%SZ).json
   ```

   Expected: `P1a` … `P6d: PASS`, except `P2c: MANUAL_PENDING` and `P2d: MANUAL_PENDING`; `RESULT: INCOMPLETE`,
   exit 3. The terminal (never the evidence) shows the P1c session id and URL for P2c, and a fresh P2d
   session id and URL.
4. P2c: open the P1c URL in a browser and try to pay with `4242 4242 4242 4242`; Stripe must refuse (the
   session expired in P2a). P2d: open the P2d URL and pay with `4242 4242 4242 4242`. Then:

   ```
   cd REL/candidate && sudo VENV/bin/python3 -B tools/stripe_probes.py --expect-mode test --i-am-authorized \
       --key-file DIR/private/stripe_secret_key --price price_... --only P2c,P2d \
       --p2c-session cs_test_... --p2c-browser-refused --p2d-session cs_test_... \
       --evidence $E/stripe-probes-manual-$(date -u +%Y%m%dT%H%M%SZ).json
   ```

   Expected: `P2c: PASS` (still `expired`, not paid), `P2d: PASS` (`complete`, expire 400, still `complete`),
   `RESULT: PASS`, exit 0.

**Stripe's test-mode confirmation for billing exposure.** Every run records `test_mode_identified` (true once
Stripe's first answer showed `livemode: false`) and the key's fingerprint (a domain-separated SHA-256, never the
key). On the release rehearsal server (`deploy/release/STAGING_REHEARSAL.md`), `reconfigure.sh` exposes C3
billing only with such evidence, made with the very key file the service loads, at
`$ROLLBACK_PARENT/stripe-test-mode.json` (root 600; pass that path as `--evidence`, which must not exist yet).
After the restart and before the edge is opened, `credential_probe.py stripe-process` compares its fingerprint
with the key copy systemd mounted for the restarted process. Evidence for another key, a run that saw a live
object, or one whose first answer identified nothing is refused.

Other outcomes:
* Exit 1: a probe disagrees. That is a blocker.
* Exit 4: an abort. The cause is a returned object without `livemode: false`, a first answer that does not
  identify test mode, or a transport failure. Nothing more is sent.
* Exit 2: a refusal. Nothing was sent.

### 4.2 The deployed webhook endpoint: `tools/stripe_webhook_check.py`

It sends synthetic events of a type Kalillac does not handle (`kalillac.webhook_check`), signed exactly as
Stripe signs (`t=<unix>,v1=<hex HMAC-SHA256("<t>.<body>")>` with the whole `whsec_` secret):

| Check | Sends | Expected answer |
|---|---|---|
| W1 | no `Stripe-Signature` | 400 `{"error": "invalid_signature"}` |
| W2 | a signature made with another secret | 400 `invalid_signature` |
| W3 | a correct signature 600 s old (the library's tolerance is 300 s) | 400 `invalid_signature` |
| W4 | correctly signed, fresh, `livemode: true` | 400 `livemode_mismatch` |
| W5 | correctly signed, fresh, `livemode: false` | 200 `{"received": true, "result": "ignored"}` |
| W6 | as W5 with two `v1` signatures, another secret's first (the rotation overlap; after a rotation, the retired secret's) | 200 `ignored` |
| W8 | only with `--retired-secret-file`: signed with the retired secret alone | 400 `invalid_signature` |

The route answers `ignored` before any database or Stripe access, so no synthetic event changes or records
anything. W4 with W5 identify the endpoint's mode: a live endpoint would ignore W4 and refuse W5.

Staging's edge admits only Stripe's addresses to the webhook path (`deploy/staging/CLOUDFLARE-ACCESS.md`).
From anywhere else every check meets a 403 (reported with a hint), so run it on the staging host against
the application's loopback port. The edge itself is proven by `CLOUDFLARE-ACCESS.md` section 4.

```
cd REL/candidate && sudo VENV/bin/python3 -B tools/stripe_webhook_check.py --expect-mode test --i-am-authorized \
    --url http://127.0.0.1:PORT/api/billing/stripe/webhook --allow-loopback-http \
    --secret-file DIR/private/stripe_webhook_secret --evidence $E/webhook-check-$(date -u +%Y%m%dT%H%M%SZ).json
```

Expected: `W1` … `W6: PASS`, `RESULT: PASS`, exit 0. Without `--allow-loopback-http`, only an
`https://` URL is accepted, for an endpoint whose edge admits the caller. With the flag, plain http is
accepted only to 127.0.0.1 or ::1.

**W7, duplicate delivery and reconciliation, with real test events.** A synthetic subscription event cannot
check this: the service re-reads every subscription from Stripe, and a synthetic event names nothing that
exists there. Instead:

1. Take a real test event that the endpoint already answered 200 (for example `customer.subscription.updated`
   from the staging journey's test Checkout), and the endpoint's id (`we_...`). Both are in Dashboard (test
   mode) > Developers > Webhooks.
2. `stripe events resend <evt_id> --webhook-endpoint <we_id>`, twice. Each answers 200
   `{"received": true, "result": "duplicate"}`; the Dashboard's delivery log shows the body.
3. In the staging service context: `python tools/billing_reconcile_all.py`, a dry run with no Stripe call
   that ends `enumeration: complete …`. Then
   `python tools/reconcile_billing_account.py <account-uuid> --expect-stripe-mode test --apply` for the
   journey's account (the tool refuses without `--apply`). The account ends `reconciled` or `unchanged`,
   matching Stripe.

Record the three outcomes with the evidence files.

## 5. Webhook signing-secret rotation

For a routine change or a suspected leak of `stripe_webhook_secret`. It needs the owner's authorization,
in the Dashboard, for each use. Rehearse it on staging (test mode) before it is ever used on production.
Nothing in this repository contacts Stripe.

**Why there is no gap in deliveries.** When an endpoint's secret is rolled with an expiry for the old one,
Stripe signs each event with both secrets until that expiry: the `Stripe-Signature` header carries one `v1`
per secret. Kalillac verifies through the stripe library (`StripeGateway.parse_webhook` →
`StripeClient.construct_event` → `WebhookSignature.verify_header`, tolerance 300 s). In the pinned
`stripe==16.0.0`, `verify_header` collects every `v1` in the header and accepts the event when **any** of
them matches the configured secret. So during the overlap both the old and the new secret verify.

How this was checked: by reading `stripe/_webhook.py` (16.0.0), and offline in
`candidate/tests/test_stripe_webhook_check.py`. There, a two-signature header passes `verify_header` with
either secret, and check W6 passes against the application's real route mounted in process. On staging,
W6 confirms it on the deployed endpoint.

1. **Roll.** Dashboard > Developers > Webhooks > the endpoint > roll the signing secret.
   * Choose an expiry for the old secret that covers steps 2–4 (hours, not minutes).
   * For a leak, expire the old secret immediately. Deliveries signed only with the new secret then fail
     with 400 `invalid_signature` until step 3. Stripe retries them, and step 5's reconciliation recovers
     anything still missed.
   * Copy the new `whsec_` secret. Never paste it into chat, a commit or a record.
2. **Install, atomically, root 0600.** Keep the previous file for the rollback, outside the credential
   directory:

   ```
   sudo install -o root -g root -m 0600 DIR/private/stripe_webhook_secret /root/stripe_webhook_secret.previous
   sudo python3 -I REL/deploy/staging/digitalocean/install_credential.py stripe-webhook DIR/private/stripe_webhook_secret.new   # hidden prompt
   sudo mv -T DIR/private/stripe_webhook_secret.new DIR/private/stripe_webhook_secret        # atomic rename
   ```

   On production, use the file the drop-in names (`LoadCredential=stripe_webhook_secret:<file>`) in place of
   `DIR/private/...`.
3. **Restart, so the service loads the new credential.** systemd copies a credential at start, so the
   running process keeps the old secret until it restarts.
   * Staging: run `tools/staging_preflight.py` (`deploy/staging/README.md` section 8). Its last line must
     be `PASSED`. Then run `sudo systemctl restart UNIT`. Staging has no release tooling, so this is
     systemd's own restart.
   * Production: the configuration restart in `deploy/release/README.md` is `reconfigure.sh`:
     1. `bash reconfigure.sh check profiles/<C3>.env`, using the C3 profile that is already active. It
        ends `READY_TO_RECONFIGURE`.
     2. `bash reconfigure.sh apply profiles/<C3>.env`. It performs one verified restart behind the traffic
        fence. Before it, `stripe_credentials_ready` checks the credential files and the unit's typed effective
        configuration (`credential_probe.py stripe-unit`: one `LoadCredential=` per secret, no competing source,
        no environment fallback). After it, `credential_probe.py stripe-process` shows the restarted process
        holds copies equal to the files, so the new secret is the one in use.

     Billing is never switched off: a failure after exposure ends `RECONFIGURE_HALTED_BILLING_LIVE`, with
     the service running under C3. The tooling restores drop-ins, not credential files: to roll back the
     secret, use step 6.
4. **Verify.**
   * Staging: run `tools/stripe_webhook_check.py` as in section 4.2, with the new file **and**
     `--retired-secret-file /root/stripe_webhook_secret.previous` (it must differ from the new one). W1–W6 and
     W8 must PASS, and the run prints `ROTATION: VERIFIED`: the replacement secret is accepted (W5, W6) and the
     retired secret alone is refused (W8). The evidence records `rotation.verdict`; `NOT_VERIFIED` (the
     service still holds the retired secret, or accepts both) is a blocker. Neither secret is printed or
     recorded.
   * Both environments: make a real event (staging: `stripe trigger customer.subscription.updated` or a test
     Checkout; production: the next live event). The Dashboard's delivery log must show 200 for it.
   * The webhook check is test-mode only. On production, the live delivery log is the verification.
5. **Let the old secret expire.**
   1. After the expiry, confirm one more delivery is 200.
   2. Run `python tools/billing_reconcile_all.py` (dry run), and reconcile what it lists with
      `--apply --expect-stripe-mode test|live`.
   3. Delete `/root/stripe_webhook_secret.previous`.
6. **Rollback.**
   * Before the old secret expires:
     1. Restore the previous file atomically: install it as `DIR/private/stripe_webhook_secret.new`, then
        `mv -T`.
     2. Restart as in step 3.

     Events still carry both signatures, so deliveries continue.
   * After the expiry, the old secret no longer verifies anything: roll again (step 1) and install the
     newest secret.
   * Stripe retries the deliveries refused in between, and reconciliation recovers the rest (step 5).

## 6. What this does not do

No live keys, no real customers, no real money. Moving to live mode is a separate, explicit owner
decision with its own checklist (live Price, live webhook endpoint and secret, refund and dispute
policy, legal review), and is not part of staging.

# Stripe test-mode probes (acceptance blockers P1, P2, P3, P5, and the A3 listings P6)

The commercial lifecycle design (`docs/COMMERCIAL_LIFECYCLE_DESIGN.md`) relies on five Stripe API facts.
P1, P2, P3 and P5 are confirmed by the probes below; listing consistency (P4) cannot be confirmed and is
bounded instead. The A3 account-wide closure check (`docs/COMMERCIAL_BILLING.md`) also relies on four
customer listings; P6a–P6d confirm how they page. Acceptance (G2, C0.2 in `docs/LAUNCH_INTEGRATION.md`) is
withheld until the probes are recorded.

**Before running any probe:**

- The owner must authorize the run.
- Use a **test-mode** secret key (`sk_test_…`), or a test-mode restricted key (`rk_test_…`) with the
  permissions in `docs/STRIPE_TEST_MODE_SETUP.md` section 1, on a test account with no customers of value.
  Never use live mode.
- Nothing in this repository runs these probes automatically. Hosted CI does not run them, and no CI
  secret holds a Stripe key.
- Record each probe's answer:
  - HTTP status, error `type` and `code`, and the object's `status`;
  - never the key, and never a full response body that contains customer data.

## The tool

`candidate/tools/stripe_probes.py` runs every probe below and writes the evidence file. The exact commands,
the customer preparation and the expected outcomes are in `docs/STRIPE_TEST_MODE_SETUP.md` section 4.

- It refuses before any call (exit 2) without `--expect-mode test`, with a CI marker set, or when the key
  file (`--key-file`, else `$CREDENTIALS_DIRECTORY/stripe_secret_key`) is not a regular, owner-only
  (POSIX) file holding an `sk_test_` or `rk_test_` key. The key is never read from argv or the environment.
- Without `--i-am-authorized` it is a dry run: it prints this plan, reads no file and sends nothing.
- The first call reads the Price (or the Customer) and must answer `livemode: false`. From then on, any
  returned object, or list item, whose `livemode` is not `false` aborts the run at once (exit 4).
- It uses raw HTTPS through an injectable transport, with the API version of the pinned SDK
  (`stripe==16.0.0`, `2026-09-30.endive`). There is no retry and no redirect, and a transport failure aborts.
- Every POST carries an explicit `Idempotency-Key`. Each key is fresh, with two deliberate rules:
  - P3 reuses P1c's key.
  - P2b uses a new key: P2a's key would only replay P2a's saved answer.
- The evidence JSON (`--evidence`, a new file, mode 0600) holds:
  - the timestamp, the tool's SHA-256, the API version and the clock offset taken from Stripe's `Date` header;
  - per probe, the expected and the observed answer and PASS/FAIL.
  It records statuses, error type/code/param, id prefixes (`cs_test_`, `sub_`…), counts and the paging
  shape (items and `has_more` per page). It never records a key, a full body or an id.
- Exit codes:
  - 0: every selected probe passed;
  - 1: a probe failed;
  - 3: the automatic probes passed and P2c/P2d still need their browser step;
  - 4: aborted.

`T` is the probe's current Unix time, corrected by the clock offset.

| Probe | Request | Expected | Confirms |
|---|---|---|---|
| P1a | Create a Checkout Session (`mode=subscription`, a test price) with `expires_at = T + 29*60` | 400 `invalid_request_error` (param `expires_at` when named); no session with this run's P1a metadata appears in a list for that creation window (T ± 600 s) | P1 lower bound: a late dispatch is refused and creates nothing |
| P1b | The same with `expires_at = T + 24*3600 + 60` | 400 `invalid_request_error`; no session created | P1 upper bound |
| P1c | The same with `expires_at = T + 4*3600` | 200, `status=open`, `expires_at` echoed. It is also the control for P1a/P1b: their 400 counts only if this identical request succeeds | The window Kalillac uses |
| P2a | `POST /v1/checkout/sessions/{P1c id}/expire` | 200, `status=expired` | Expiring an open session |
| P2b | Expire the same session again (new `Idempotency-Key`) | 400 | Only open sessions expire |
| P2c | Open P1c's `url` in a browser after P2a (manual, test card `4242…`). Then rerun with `--only P2c --p2c-session <id> --p2c-browser-refused`, which reads the session back | Stripe refuses payment; the session stays `expired`, not `paid` | An expired session cannot be completed |
| P2d | Complete a fresh session with a test card, then expire it. The tool creates the session and prints its URL; after the browser payment, rerun with `--only P2d --p2d-session <id>` | Before: `complete`; expire 400; after: still `complete` | Expiry never undoes a completion |
| P3 | Repeat P1c's create with the same `Idempotency-Key` and identical parameters, then with one parameter changed (`expires_at + 60`) | The first replay returns the same session id; the changed one gets 400 `idempotency_error` | Replay semantics (24-hour retention is documented by Stripe and is not probed) |
| P5a | On one test customer, create subscriptions that end in `active`, `trialing`, `past_due` (test clock), `incomplete` (card `4000 0000 0000 0341`), `paused`, and one `canceled` (operator-prepared, `--customer`). Then `GET /v1/subscriptions?customer=…&limit=100` with no status, and the same with `status=all` as the reference | The customer holds every listed state. The no-status listing is exactly the `status=all` listing minus the canceled ones | P5: the default listing used at closure |
| P5b | The same with `limit=1`, following `starting_after` until `has_more=false` | The union equals P5a's list, with no repeat; every page but the last holds one item with `has_more=true` | Paging is complete |
| P6a | A3 subscriptions: `GET /v1/subscriptions?customer=…` (no status), `limit=100`, at most 5 pages; then `limit=1` paging | At least 2 items, every one this customer's and not `canceled`; `has_more` followed to `false`; the `limit=1` union equals the full listing | The closure's subscription listing |
| P6b | A3 open Checkout Sessions: create 2 sessions for the customer, then `GET /v1/checkout/sessions?customer=…&status=open` (`limit=100`, ≤5 pages, and `limit=1`); expire both; list again | Both listed, every item this customer's and `open`; the union equals the full listing; after expiry neither is listed | The closure's open-session listing and its expiry |
| P6c | A3 invoices: `GET /v1/invoices?customer=…` (every status), `limit=100`, ≤5 pages, and `limit=1` | At least 2 items, each this customer's, with a `status` and an integer `amount_remaining`; the union equals the full listing | The closure's invoice listing |
| P6d | A3 PaymentIntents: `GET /v1/payment_intents?customer=…`, `limit=100`, ≤5 pages, and `limit=1` | At least 2 items, each this customer's, with a `status`; the union equals the full listing | The closure's PaymentIntent listing |

A3 reads each listing in at most 5 pages of 100. A page that says `has_more` with no item, more than
5 pages, a malformed page, or an item of another customer is refused, as the closure refuses it. The probe
customer must hold at least 2 objects of each kind, so `limit=1` paging really crosses a page boundary.

If any probe disagrees with the expected answer, the corresponding design element is not accepted. Record
the disagreement as an acceptance blocker; do not retry it or work around it.

The deployed webhook endpoint is verified separately by `candidate/tools/stripe_webhook_check.py`
(`docs/STRIPE_TEST_MODE_SETUP.md` section 4).

# Stripe test-mode probes (acceptance blockers P1, P2, P3, P5)

The commercial lifecycle design (`docs/COMMERCIAL_LIFECYCLE_DESIGN.md`) relies on five Stripe API facts.
P1, P2, P3 and P5 are confirmed by the probes below; listing consistency (P4) cannot be confirmed and is
bounded instead. Acceptance is withheld until the probes are recorded.

**Before running any probe:**

- The owner must authorize the run.
- Use a **test-mode** secret key (`sk_test_…`) on a test account with no customers of value. Never use
  live mode.
- Nothing in this repository runs these probes automatically. Hosted CI does not run them, and no CI
  secret holds a Stripe key.
- Record each probe's answer:
  - HTTP status, error `type` and `code`, and the object's `status`;
  - never the key, and never a full response body that contains customer data.

Use the pinned SDK (`stripe==16.0.0`) or plain HTTPS. `T` is the probe's current Unix time.

| Probe | Request | Expected | Confirms |
|---|---|---|---|
| P1a | Create a Checkout Session (`mode=subscription`, a test price) with `expires_at = T + 29*60` | 400 `invalid_request_error`; no session appears in a list for that creation window | P1 lower bound: a late dispatch is refused and creates nothing |
| P1b | The same with `expires_at = T + 24*3600 + 60` | 400 `invalid_request_error` | P1 upper bound |
| P1c | The same with `expires_at = T + 4*3600` | 200, `status=open`, `expires_at` echoed | The window Kalillac uses |
| P2a | `POST /v1/checkout/sessions/{P1c id}/expire` | 200, `status=expired` | Expiring an open session |
| P2b | Expire the same session again | 400 | Only open sessions expire |
| P2c | Open P1c's `url` in a browser after P2a (manual, test card `4242…`) | Stripe refuses payment; the session stays `expired` | An expired session cannot be completed |
| P2d | Complete a fresh session with a test card, then expire it | 400; the session stays `complete` | Expiry never undoes a completion |
| P3 | Repeat P1c's create with the same `Idempotency-Key` and identical parameters, then with one parameter changed | The first replay returns the same session id; the changed one gets 400 `idempotency_error` | Replay semantics (24-hour retention is documented by Stripe and is not probed) |
| P5a | On one test customer, create subscriptions that end in `active`, `trialing`, `past_due` (test clock), `incomplete` (card `4000 0000 0000 0341`), `paused`, and one `canceled`. Then `GET /v1/subscriptions?customer=…&limit=100` with no status | Every subscription except the canceled one is listed | P5: the default listing used at closure |
| P5b | The same with `limit=1`, following `starting_after` until `has_more=false` | The union equals P5a's list | Paging is complete |

If any probe disagrees with the expected answer, the corresponding design element is not accepted. Record
the disagreement as an acceptance blocker; do not work around it.

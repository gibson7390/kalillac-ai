# Commercial backend handoff

The commercial branch starts from the accepted S1–S3 checkpoint. Keep account keys, governed Spaces and encrypted uploads disabled for this release. Use the approved launch configuration to decide which customer capabilities to advertise. The frontend owner can integrate against these backend behaviors in the customer-facing worktree.

## Account closure and billing UI

- When the closure API reports `billing_resolution_required`, keep the existing session. Explain that billing must be resolved before the account can close, link to **Manage billing**, and offer an approved support contact if the portal cannot open. A scheduled cancellation can leave paid access active until the configured end. Let the customer retry closure after the server confirms resolution.
- Treat a successful closure as an acknowledged request and session revocation. Say that the request was received and explain the approved follow-up process. Only describe data as erased once the verified process has completed.
- Treat an interruption or unavailable outcome as unconfirmed. Preserve the response category for support and check the operation's recorded state before suggesting another action. Refresh authoritative billing state after the customer returns from Stripe. A return URL or the passage of time cannot confirm cancellation, entitlement, or a refund.
- Avoid putting provider IDs, pending Checkout IDs, internal case IDs, or billing diagnostic details in customer UI or public logs.

## Private operator workflow

Run the existing CLI tools from `candidate` in the authorized private deployment context. Keep operator credentials separate from the serving application.

| Task | Command or action |
| --- | --- |
| Inspect account and locally recorded subscription state | `python tools/v1_account_support.py show <account-uuid>` and `python tools/v1_account_support.py billing <account-uuid>` |
| Review a specific refund or dispute | `python tools/billing_cases.py show <case-uuid>`. Use the Stripe dashboard for provider confirmation and follow the approved refund or dispute policy. Use `acknowledge` and `close` with `--apply` to record the internal review. |
| Resolve a blocked or interrupted closure | Verify the customer's support authority and inspect the account and billing snapshot. Confirm Stripe's state and reconcile before retrying. Use `python tools/v1_account_support.py request-deletion <account-uuid> --reason customer_request --operation-id <request-uuid>` as a dry run, then add `--apply` for authorized execution. Preserve that operation identifier after an interrupted result. |
| Inspect cost anomalies | `python tools/finance_ledger_admin.py report --json` shows committed exposure, drift, outstanding reservations, automatic latches and the manual hold in one snapshot. `resolve-stale --older-than-hours <n>` previews reconciliation. An approved apply charges unresolved attempts at the full reservation. |
| Stop new financial admissions | Use the migration login and run `python tools/finance_ledger_admin.py pause-spending --apply`. Verify the hold in the finance report and verify that financial safeguards are enabled on every serving instance. Admissions committed before the hold may still settle. `resume-spending --apply` lifts the hold after review. Automatic latches are independent. |

Use case identifiers and approved reason codes in routine support. The existing account export is a separate data-subject workflow. Routine billing support requires no access to conversation content.

## Stripe test-mode verification

Execute only after separate authorization, against the isolated test endpoint and database with synthetic accounts. Use the configured **test** Price, test customer portal, and test signing and API credentials described in [Stripe test-mode setup](STRIPE_TEST_MODE_SETUP.md). Apply the exact commercial release's migration head. Confirm the host, commit, and encryption-off configuration before starting.

| Exercise | Verify |
| --- | --- |
| Register and start Checkout twice | One logical attempt. Refresh or return from Checkout without a verified event and confirm Free access. |
| Complete a successful test purchase | The signed event agrees with the provider's subscription. Premium activates once and the next authorized request uses the correct entitlement. |
| Renew, fail a renewal, and expire | Use a Stripe subscription simulation and synthetic payment methods. Compare the provider status, the locally recorded period, and effective access for each transition. |
| Cancel at period end | The existing access follows the approved policy and the same authenticated account can open the portal while cancellation is pending. Confirm terminal state before closure. |
| Request closure while payment remains unresolved | Closure is refused with a billing-resolution outcome. Test continued sign-in and portal access, plus support escalation if the portal is unavailable. After provider-confirmed resolution and reconciliation, retry closure and verify closed sessions. |
| Replay and miss deliveries | Resend the same event and exercise a delayed event after a newer change. Compare both outcomes to Stripe's authoritative state. Dry-run reconciliation first, then apply on the authorized synthetic account. |
| Refund and review a dispute | Confirm one appropriate internal case, no unsupported entitlement change, and a retrievable case after an interrupted operator action. |

Retain sanitized outcomes and release identity. Keep test credentials and customer identifiers out of evidence. [Subscription simulations](https://docs.stripe.com/billing/testing/test-clocks/simulate-subscriptions) · [Webhooks](https://docs.stripe.com/webhooks)

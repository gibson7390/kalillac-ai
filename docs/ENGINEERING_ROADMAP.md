# Engineering roadmap: commercial integrity, core engineering and encryption (Phase E)

Branch `feat/commercial-backend-20261202`, on top of the reviewed checkpoint `b289a56`.

This roadmap orders the work that remains after the Phase A corrections. It draws on three documents:

- `docs/COMMERCIAL_LIFECYCLE_DESIGN.md` (A1–A5);
- `docs/CORE_ENGINEERING_INVENTORY.md` (Phase D; §7 has the detailed package write-ups referenced here
  as L*/P*/D*);
- `docs/ENCRYPTION_ACTIVATION_INVENTORY.md` (Phase C; §20–§21, WP-* and gates G1–G7).

Nothing here is accepted. Implementation is not independent acceptance. The commercial backend,
encryption activation and public deployment all remain withheld.

**Protected boundaries that apply to every package:**

- **AI response behaviour.** No package may change system prompts, model selection, response generation,
  formatting, streaming, retries, context construction, search, website generation or tool selection.
  A package that would have to is marked **Defer (protected)** below.
- **The website redesign workspace** is out of scope. Customer-facing UI belongs to that workstream.
- **No production access, live Stripe operations, pushes, merges or deployments** without the owner.

## Tier 0: close the commercial correction cycle (blocking everything commercial)

| # | Package | Existing | Missing | Owner decision | Claude while Codex audits |
|---|---|---|---|---|---|
| C0.1 | Hosted verification run | The workflow and manifests (`8242206`) and the A1–A7 tests | A run at the exact commit. Any failures found by the first PostgreSQL execution of A4/A7 must be fixed in new commits. | Authorize the push to `verify/commercial-backend/<name>` or the dispatch | Nothing until authorized; then triage failures |
| C0.2 | Stripe test-mode probes P1, P2, P3, P5 | `ci/commercial/stripe_probes.md` | Probe results recorded | Authorize; provide a test-mode key outside the repository | Prepare a probe script only if asked |
| C0.3 | Independent audit of A1–A7 | Commits `a3cd3bb` … `c160f6b`, design documents | Codex's review and verdict | — | Answer findings in new commits; no edits to audited files otherwise |

The C0 gate is met when all of the following hold:

- the hosted run is green against every manifest, with no skip outside the allowlist;
- every probe matches its expected answer;
- Codex reports no open finding.

## Tier 1: commercial residuals (after C0, in order)

| # | Package | Missing work | Architecture | Security constraints | Files and tests | Owner decision |
|---|---|---|---|---|---|---|
| C1.1 | A3 completion | Expire a stored **open** Checkout Session at closure (P2). Extend the closed-account safety net to every subscription of a closed account's customer, not only the linked one. | The closure refresh calls `expire_checkout_session` under the gate. The webhook and reconciliation treat any subscription whose customer equals a closed account's `stripe_customer_id` as the safety net's. | An expiry that fails, or whose outcome is unknown, keeps the attempt. No customer-facing promise. | `service.py` and `closure.py`; tests in `test_billing_closure_account_wide.py` and `test_billing_closure_postgres.py` | Whether closure may expire a customer's in-progress Checkout without asking |
| C1.2 | Post-closure money | A recorded case flow for invoices finalized after closure, refunds, disputes and grace | Billing cases already exist. Add case kinds and an operator view only. | Kalillac decides nothing automatically | `kalillac_billing` cases and the admin queries | **D-4** refund policy, final charges, grace, dispute handling |
| C1.3 | A6 follow-ups | Move the `account_billing` status and closure-pid writes behind a SECURITY DEFINER routine. Restrict entitlements to column grants. Stop caller-supplied `occurred_at`. Have the hold routine write its own audit row. | A new migration after 0034 | Narrows the owner-admin role; it must not widen any grant | Migration 0035; `admin_privileges.py`; `test_owner_admin_privileges_postgres.py` | — |
| C1.4 | A4 follow-ups | Shorten the account-row lock to the final write (Stripe read under the gate alone). Install the per-statement listener in operator tools' engines. | Needs a second connection per operation and re-validation; measure pool pressure first | Unknown outcomes stay unknown | `service.py`; the tools | — |
| C1.5 | Activation blocker: the S4 migration collision | S4's `0030`/`0031` revisions collide with commercial 0030–0034. Renumber S4 above the commercial head. | Rebase `feat/encryption-s4` onto the commercial head; the A7 repair refuses unknown revisions meanwhile | Do not enable encryption anywhere | The S4 branch only | Which branch lands first |

**Avoids protected workstreams:** yes, for all of C1.

## Tier 2: launch-critical core (core inventory §7.1)

Ordered by launch risk. "Claude now?" uses the core inventory's §7.3 rule: no edits to `kalillac_billing/`,
`kalillac_admin/`, `kalillac_finance/`, `kalillac_support/`, the commercial migrations or the preflight
while the audit runs. Use a separate worktree based on the current head.

| # | Package | Existing → missing (summary) | Claude now? | Protected? | Owner decisions |
|---|---|---|---|---|---|
| L2 | Backups, matched database and file recovery, production data path | No backup schedule, restore drill or recovery point → backup and restore tools, templates, a runbook, and a restore test on disposable PostgreSQL | **Yes**: new files, no migration | No | E-8 (location, frequency, retention, custody, RPO and RTO); production data path (upgrade from 0015 or fresh) |
| L3 | Monitoring, alerting, secure logging, incident response | Health endpoints exist; no alerting or log retention → `ops_check`, logging and timer templates, an incident runbook | **Yes** | No | Alert channel, log retention (D-11) |
| L4 | Erasure and retention execution | Closure marks the account; nothing is erased → an erasure function, per-account file removal, tombstones, re-applying erasures after a restore | **Partly**: data-map refresh and design; no irreversible code until decided | No | E-1 to E-8, D-8, D-11 |
| L6 | Account security notifications | None → step A: notify after confirmed outcomes; step B: a durable outbox (migration) | **Yes** (step A) | No | Which events notify |
| L7 | Customer data export | None → a new export module behind a feature flag | **Yes** | No | Scope, format and expiry |
| L5 | Customer-facing commercial UI | Backend routes exist | **No** | **Defer (protected)**: the website redesign workstream | — |

## Tier 3: launch-important and post-launch (core inventory §7.2)

| # | Package | Claude now? | Notes |
|---|---|---|---|
| P1 | Entitlement and billing writes behind a reviewed authority (E1b) | No (design only) | Overlaps C1.3; do after the audit |
| P2 | Owner admin UI, per-operator identities, security-event summary | No (design only) | The admin API uses a single bearer token today; identities before any UI |
| P3 | Support management completion | No (design only) | After the audit |
| P4 | Shared rate limiting, multi-worker posture | Partly | Account limiters only |
| P5 | Session list and single-session revocation | Partly | The list route |
| P6 | Two-factor authentication and recovery codes | Design only | Needs a migration and key management (interacts with WP-2) |
| P7 | Spaces pin, archive and move | Design only | Must not change conversation context construction (**protected**: storage only, never what the model sees) |
| P8 | File rename | Yes | — |
| D1, D2 | Saved conversations outside Spaces; email change | Deferred | — |

## Tier 4: encryption (encryption inventory §20–§21). Do not enable anywhere.

The order and gates are fixed by the inventory's dependency map:

WP-1 (G1) → WP-2 (G2) → WP-9 in staging (G3) → spec decisions → WP-3 and WP-4 (G4) → WP-5 (G5) →
WP-6 and WP-7 → WP-8 (G6) → G7 independent acceptance.

| # | Package | Claude now? | Protected? | Key dependency |
|---|---|---|---|---|
| WP-1 | Finish and integrate S4 (account keys) on the commercial head | After C1.5 | No | Hosted CI; S4 acceptance |
| WP-2 | Production key custody, unlock, escrow | Design only | No | Owner custody model |
| WP-9 | Activation controls; preflight refuses encryption flags until G7 | **Yes** (the refusal only) | No | — |
| WP-3 | Content encryption (Spaces, conversations, messages, profile) | No | **Partly protected**: read paths feed conversation context; the plaintext handed to the model must be byte-identical (regression gate G4) | WP-1, WP-2, spec decisions |
| WP-4 | Encrypted uploads | No | Same caution as WP-3 for file-assistant inputs | WP-1, WP-2 |
| WP-5 to WP-8 | Backfill, rotation, backup and restore with a separate keyring, crypto-shredding | No | No | L2, L4 |

## What Claude can do next while Codex audits (recommended order)

1. **L2** backup and restore tooling and runbook.
2. **L3** operational checks and the incident runbook.
3. **WP-9 (refusal only)**: the commercial preflight refuses any encryption activation flag. This
   touches the preflight, so do it after the audit, or as a new file that the preflight imports later.
4. **L6 step A** and **L7**, behind flags.
5. **L4** data-map refresh.
6. **C1.1 to C1.4** design notes, ready for when the audit closes.

Each runs in its own worktree from the current head. Tests run in hosted CI only; the local machine does
only light static checks.

## Consolidated owner decisions

| Area | Decision |
|---|---|
| Verification | Authorize the hosted CI run (push or dispatch); authorize the Stripe test-mode probes and provide the key outside the repository |
| Billing policy | Refunds, final charges, grace and disputes after closure (D-4). Whether closure may expire an in-progress Checkout. How operators handle a closure refused for an untracked live subscription. |
| Commercial values | Budgets and prices; account ceilings; `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS` |
| Data | Backups (E-8); erasure (E-1 to E-8); retention (D-8, D-9, D-11); the production data path |
| Operations | Alert channel; log retention; session lifetimes |
| Security | Notification events; 2FA optional or required; the admin access path and per-operator identities |
| Encryption | Custody model; which of S4 and commercial lands first (migration numbering); spec amendments |
| Legal | Merge or replace `docs/legal-review-v1` (the D-n decisions refer to it) |

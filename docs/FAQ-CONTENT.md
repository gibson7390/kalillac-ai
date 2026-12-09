# Customer FAQ: content model, accuracy rules and open reconciliation

The FAQ lives at `/faq` (`site/src/faq/`). This document is for whoever edits its answers.

## Files

| File | Holds |
|---|---|
| `site/src/faq/faq-content.ts` | The categories, questions and answers: the only place to edit text |
| `site/src/faq/faq-page.tsx` | Rendering, search, disclosure, stable links (no content) |
| `site/src/faq/faq.css` | FAQ-only styles on top of the Privacy/Terms reading shell |
| `candidate/tests/test_faq.py` | Content rules and browser checks |

The FAQ is loaded lazily, only on `/faq`. `App.tsx` gives it the page shell and the deployment's marks.

## Content model

* **Category:** `{ id, title, summary, entries, unavailable? }`. The `unavailable` text is shown when a deployment offers none of the category's entries.
* **Entry:** `{ id, question, answer, accounts?, files?, when?, keywords? }`.
  * `when: 'accounts' | 'files'`: shown only on a deployment that carries that mark.
  * `accounts` / `files`: the answer that replaces `answer` on such a deployment (`files` wins over `accounts`).
* **Answer:** a list of blocks. A string is a paragraph; a string array is a bulleted list.
  * The only markup is `[label](href)`.
  * Allowed targets: site paths (`/`, `/privacy`, `/terms`, `/premium-terms`, `/app/`, and `/account…` only in account-offered text), `#id` of this page, the support `mailto:`, and the OpenAI policies page.

## Rules

1. **Ids are permanent link targets** (`/faq#id`). Never rename one; retire it instead. Category and entry ids share one namespace.
2. **State only what the accepted source implements,** in the product's own words. Quote the Privacy page, the Terms or the UI copy where they already say it.
3. **Never write a figure the server configures:**
   * prices;
   * account daily responses;
   * reasoning modes per plan;
   * upload size, storage and file formats beyond the four document types.

   Point to the Premium page (`/account/premium`), which reads them from the server. Figures fixed in code and already published may be stated:
   * 4,000 characters;
   * 10 anonymous responses per UTC day;
   * 30-day file availability;
   * 5 searches per 10 minutes;
   * link expiries.
4. **Base answers are seen by every deployment, including production without accounts.** They may not link to `/account`, and may not describe Spaces, files or billing as available.
5. **The marks establish only that accounts or files are offered, never an individual capability.** These vary by server configuration or by account while the marks stay the same, so their answers are worded to be true in every supported configuration ("Where your account's Security section offers…", "If your account's Privacy & data section offers…"):

   | Capability | What decides it | Answers |
   |---|---|---|
   | Registration flow | `legacy-v1` or `email-first-v1` (`/api/account/registration-contract`) | `create-an-account` describes both |
   | Adding files | `KALILLAC_FILES_TIER` `paid` or `any` (`/api/plan` `files.tier`) | `create-documents`, `upload-files`, `documents-plan`, `free-and-premium` say it depends, and point to the Premium page. Never "with Kalillac Premium" or "every account" |
   | Spaces | `KALILLAC_SPACES_ENABLED` and the per-account allowlist, not the plan | Spaces "may not be available to every account" |
   | Email verification, password reset | Server configuration; the account pages say when unavailable | `verify-email`, `forgot-password`, `upgrade` |
   | Billing | Server configuration (Plan & billing says "Billing isn't available here right now") | `paid-plans`, `upgrade` |
   | Deletion request, password change, sessions | V1 account security (`/api/account/security`, session-only) | `delete-account`, `password-rules`, `signed-in-devices` |
   | Saved preferences, default reasoning | Server preferences and reasoning configuration | `default-mode`, `response-length` |
   | Account daily limits | Usage enforcement (`/api/plan` `daily_responses`) | `limits-with-account`, `daily-limit-reached` |

   `test_faq.py` pins the server contracts behind this table and the wording that must not return.
6. **Web search limits have two scopes:** per temporary conversation (session), and per account across all of its Space conversations. Never suggest that another Space conversation brings a new allowance.
7. **File availability is not retention.** A file is available for 30 days; it then can't be downloaded but isn't removed at that moment; the scheduled cleanup removes it later (the configured delay, D-9, plus a one-hour margin). Customer deletion is immediate. Nothing is promised about backups or other copies. Every answer about files (`how-long-files`, `expired-file`, the files variant of `what-is-kept`) must keep these apart.
8. **No claim the product does not make:**
   * end-to-end or at-rest encryption;
   * guarantees;
   * response times;
   * refunds;
   * exports;
   * permanent or immediate erasure.

   `test_faq.py` enforces a list of such phrases.
9. **No storage words** (`localStorage`, `sessionStorage`) in the FAQ's files: the storage contract of `test_homepage_handoff.py`.
10. **Change the review date** (`FAQ_REVIEWED`) when answers change.

## Answers deliberately not published (for later reconciliation)

These are customer questions the FAQ will need, but whose answers depend on unfinished policy or unimplemented features. They are **not** on the page. No placeholder is shown.

| Topic | Why not published | Reconcile when |
|---|---|---|
| **Encryption of stored data** (at rest, per account) | Phase 4C.3B is architecture work only; nothing is implemented. The FAQ says only HTTPS in transit and "no end-to-end encryption" | Encryption is implemented, independently accepted, deployed, and qualified human review is done |
| **What happens to data after an account deletion request** | Answered (2026-12-09) as far as the owner decided: a request closes the account at once and can't be undone; data isn't erased automatically yet, and erasure is asked for by email and handled manually (`delete-account`, the Privacy page's Closing your account). What erasure removes, and when, is not published: it waits on the retention decisions (`docs/DATA-LIFECYCLE.md`) | Account erasure is built and the retention decisions D-n are made |
| **Refunds, proration and invoices** | The owner published billing terms on 2026-12-09 (`/premium-terms`). The FAQ links to that page rather than restating price or refund rules (rule 3 and rule 8 still apply to the FAQ's own text) | The FAQ is asked to answer them itself |
| **Premium price, plan limits and taxes** | Configured in Stripe and the server, never in the application | Stays server-driven: the FAQ keeps pointing to Premium and checkout |
| **Support response times and channels** | Only the contact address exists; no service level is defined | The owner defines support hours and targets (and a support system exists, see the report) |
| **Data export or download of all account data** | Not implemented | An export feature exists |
| **Backups and how long remnants persist** | Encrypted-backup design is unimplemented; no backup policy is published | Backup and retention policy is published |
| **Account emails' sender and provider** | The Privacy page names Resend for account emails since 2026-12-09; `who-processes-messages` names it in its accounts variant. The sender address is not published | The sender address is fixed for the launch configuration |
| **Image uploads** | Deployment-dependent (the Premium page lists them when offered) | Images are offered on the target deployment |
| **Files in Spaces** | Deployment-dependent (`in_spaces` plan fact) and not described in the UI copy reviewed | Its customer-facing behavior is accepted |
| **Definitive account-capability answers** | The marks don't establish them (rule 5). The answers stay conditional rather than reading the server's contracts at page load | The owner fixes the launch configuration (registration flow, files tier, Spaces admission, billing, account security), or the FAQ is given those facts |
| **Visitor allowance when it is off** | `limits-without-account` and `cookies` state the 10-response allowance and its cookie, accepted for production. On a deployment with the visitor allowance off, neither exists | The launch configuration is fixed, or those two answers become conditional |
| **Privacy & data's "for N days each"** | The account page's own list says files are kept "for 30 days each" (`account-pages.tsx`), the wording the FAQ corrected (F5). It is outside the FAQ | A separate account-page correction |

## Deployment variants (what each deployment sees)

| Deployment | Marks | FAQ shows |
|---|---|---|
| Production today | none | Base answers. My Spaces, documents and My Files show their "not offered" sentence. No `/account` links |
| Accounts | `accounts` | Account, Spaces, billing, privacy and security answers, worded conditionally (rule 5); documents and My Files still "not offered" |
| Accounts and files | `accounts`, `files` | Everything; file answers hold for both files tiers |

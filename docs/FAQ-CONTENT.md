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
  * Allowed targets: site paths (`/`, `/privacy`, `/terms`, `/app/`, and `/account…` only in account-offered text), `#id` of this page, the support `mailto:`, and the OpenAI policies page.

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
5. **No claim the product does not make:**
   * end-to-end or at-rest encryption;
   * guarantees;
   * response times;
   * refunds;
   * exports;
   * permanent or immediate erasure.

   `test_faq.py` enforces a list of such phrases.
6. **No storage words** (`localStorage`, `sessionStorage`) in the FAQ's files: the storage contract of `test_homepage_handoff.py`.
7. **Change the review date** (`FAQ_REVIEWED`) when answers change.

## Answers deliberately not published (for later reconciliation)

These are customer questions the FAQ will need, but whose answers depend on unfinished policy or unimplemented features. They are **not** on the page. No placeholder is shown.

| Topic | Why not published | Reconcile when |
|---|---|---|
| **Encryption of stored data** (at rest, per account) | Phase 4C.3B is architecture work only; nothing is implemented. The FAQ says only HTTPS in transit and "no end-to-end encryption" | Encryption is implemented, independently accepted, deployed, and qualified human review is done |
| **What happens to data after an account deletion request** | Today a request closes sign-in and signs out everywhere. Data removal is not built and waits on the owner's retention decisions (`docs/DATA-LIFECYCLE.md`). The FAQ states only what the request does | Account erasure is built and the retention decisions D-n are made |
| **Refunds, proration and invoices** | No refund policy is published; the billing-case tools are internal | The owner publishes billing terms |
| **Premium price, plan limits and taxes** | Configured in Stripe and the server, never in the application | Stays server-driven: the FAQ keeps pointing to Premium and checkout |
| **Support response times and channels** | Only the contact address exists; no service level is defined | The owner defines support hours and targets (and a support system exists, see the report) |
| **Data export or download of all account data** | Not implemented | An export feature exists |
| **Backups and how long remnants persist** | Encrypted-backup design is unimplemented; no backup policy is published | Backup and retention policy is published |
| **Account emails' sender and provider** | The public Privacy page describes the production service without accounts; its accounts-deployment update is pending | The Privacy page is updated for accounts |
| **Image uploads** | Deployment-dependent (the Premium page lists them when offered) | Images are offered on the target deployment |
| **Files in Spaces** | Deployment-dependent (`in_spaces` plan fact) and not described in the UI copy reviewed | Its customer-facing behavior is accepted |

## Deployment variants (what each deployment sees)

| Deployment | Marks | FAQ shows |
|---|---|---|
| Production today | none | Base answers. My Spaces, documents and My Files show their "not offered" sentence. No `/account` links |
| Accounts | `accounts` | Account, Spaces, billing, privacy and security answers; documents and My Files still "not offered" |
| Accounts and files | `accounts`, `files` | Everything |

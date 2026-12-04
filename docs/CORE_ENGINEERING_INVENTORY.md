# Core engineering inventory (Phase D) and roadmap input

Date: 2026-12-03. Readers: the technical supervisor, the independent verifier (Codex) and the owner.

This document continues the established program. It inventories what already exists for every core
capability, how complete, correct and integrated it is, and what evidence of acceptance exists. Only after
that does it propose implementation packages. Nothing here proposes rebuilding something that exists
unless a technical need is shown.

## 0. Method, scope and limits

* **Inspected:** worktree `C:\Kalillac\kalillac-ai\tmp\kalillac-commercial-backend`, branch
  `feat/commercial-backend-20261202`, HEAD `b289a56`.
* **How:** read-only. Source, migrations, tests (read, never run), `docs/`, `deploy/`,
  `.github/workflows/` and Git history. For other branches, `git merge-base --is-ancestor <branch> HEAD`.
* **Not done:** no test was run or collected, and nothing was installed, built, deployed or contacted.
  "Tests that cover it" names test files that exist and target the behaviour. It does not mean the tests
  pass at HEAD.
* **Encryption:** covered by a separate inventory, so it appears here only where another capability
  depends on it.
* **Protected workstreams** are only flagged, never proposed for change:
  * AI response behaviour: prompts, model and reasoning, generation, formatting, rendering, streaming,
    retries, context construction, search that affects answers, website generation and tool selection.
  * The website redesign workspace and its visual implementation.
* **Status words:**
  * **yes:** implemented and wired.
  * **partial:** some of the capability exists.
  * **no:** absent.
* **Acceptance words** (the program's own, never interchangeable): Impl, Dev (development verified),
  Indep (verified by Codex), Staging, Owner, Prod.

## 1. Baseline facts that frame every item

### 1.1 What HEAD contains

* HEAD has 23 commits after the S1–S3 integration checkpoint `6fbbcc3`: 109 files changed and about
  15,460 lines added.
* No remote branch contains any of those commits (`git branch -r --contains d548e0f` is empty), so
  **no hosted CI has run on the commercial backend**.
* `b289a56` adds `.github/workflows/commercial-backend-verification.yml`. It is triggered by
  `workflow_dispatch`, or by a push to `verify/commercial-backend/**`. The trigger is at line 29 of the
  workflow, and `ci/commercial/README.md` explains why a push is needed. It has not run.
* Two commits are marked **"prepared, not run"** in their own messages:
  * `28d31f2`: Checkout attempt resolution, migration 0033 and bounded billing work.
  * `c859985`: the admin privilege check outside schema `kalillac`.
* Migration head is `0033_commercial_closure_terminal` (`deploy/commercial/README.md`). Note that
  `docs/COMMERCIAL_BACKEND_REPORT.md` still says 0032.
* Production is recorded at `54e38ecf` with database revision `0015_finance_ledger` and accounts,
  billing, Spaces and usage all off (`deploy/release/releases/54e38ecf.env`, `FLAGS_OFF`). In practice
  production holds no customer accounts.

### 1.2 Branch merge state, checked against HEAD with `--is-ancestor`

All of the following are merged into HEAD:

* Account security: `feat/account-security-d2*` through `-e1-e3`, D3, D4 and D5.
* `feat/billing-cases-v1` and `feat/data-lifecycle`.
* `fix/premium-audit-corrections`, `integration/premium-corrections-v1` and `release/staging-v1`.
* `feat/local-staging`, `feat/spaces-frontend-s1`, `feat/v1-auth-remaining-a11` and
  `feat/v1-single-authorization-a10`.
* `feat/image-intake-i1`, `fix/file-allowance-accounting`, `feat/staging-provisioning-m9` and
  `feat/phase4c3-customer-integration`.
* `feat/encryption-s1-s2-s3-integration` and every `commercial/*` branch.

These are **not** merged:

| Branch | Ahead | What it holds | Consequence |
|---|---|---|---|
| `docs/e1b-billing-authority-design` | +1 | `docs/E1B-BILLING-AUTHORITY-DESIGN.md` | The E1b design is absent from HEAD. Read it from this branch. |
| `docs/legal-review-v1` | +3 | Legal review and Premium privacy and terms drafts | No legal text in HEAD. The data-lifecycle decisions D-n refer to it. |
| `fix/files-storage-disclosure` | +2 | Disclosure that files outlive a temporary conversation | Customer disclosure gap. It is frontend wording, which is the redesign workstream. |
| `feat/staging-preflight` | +1 | Two CI count corrections | Minor. Check whether superseded. |
| `feat/responsive-account-u2` | +1 | Exact match of the Stripe return query | Check whether superseded by later account work. |
| `feat/phase4c3-customer-dashboard` | +1 | An earlier dashboard commit `0afc4b8` | Superseded by the merged `4e040a5`, which has the same title. |
| `feat/premium-paid-scope-b2` | +1 | A CI timeout | Minor. |
| `wip/f3-account-attempts` | +1 | An early F3 variant | Superseded: F3 is merged as `a12bf14` and migration 0026. |
| `feat/local-premium-upgrade-safe` | +6 | `deploy/local/live_upgrade.py`, `upgrade_support.py`, a verified cold-backup rehearsal and resume-restore | The only backup and restore tooling written so far is **outside HEAD** and local-only. |
| `feat/encryption-foundation` | +2 | Encryption | Encryption inventory. |
| `feat/encryption-s4` | +2 | Encryption | Encryption inventory. |
| `backup/unfinished/s4-recovery-20261202` | +3 | Encryption | Encryption inventory. S4 account keys are not in HEAD. |
| `feat/faq-functional` | +2 | Public FAQ | Redesign workstream. Not inventoried. |
| `feat/docx-viewer-compatibility` | +1 | Document rendering | Protected or out of scope. |
| `origin/frontend/replit-ui` | +1 | Historical | Ignore. |

### 1.3 Acceptance evidence available in the repository

* **Codex verification recorded** for:
  * the D3 login fixes `d0247a4` and `dcc0d44` (`docs/V1-02DE-ACCOUNT-SECURITY-PLAN.md` §4);
  * the document corrections at `78b7a05` (`67c1e25`);
  * the Premium audit corrections F1–F6, F1 finally at `3646373`
    (`docs/CLAUDE-SESSION-HANDOFF.md`, "Premium corrections integrated").
* **Encryption S2 and S3:** "accepted" appears only in the integration commit subject (`6fbbcc3`). No
  record of the acceptance is in the repository.
* **Awaiting Codex at the last written record (2026-11-19):**
  * D3 routes `35f61c8`, D5 `9feb42b`, D4 `f554c2f` and E1a/E2/E3 `dc24d1b`;
  * B2, A9, U1, U2, M9, A10 and A11;
  * I1, the allowance correction `c3a7a20`, `release/staging-v1` and local staging.

  Source: `docs/CODEX-HANDOFF-2026-11-17.md` §§1–21 and `docs/V1-EXECUTION-BLUEPRINT.md`.
* **No written record at all for later work.** This covers Phase 3E, 4A, 4B, 4C.1–4C.3 and the account
  dashboard and preferences, 2026-11-20 to 11-26. Several commit subjects say "acceptance corrections",
  but nothing records who accepted what.
* **Commercial backend:** under Codex audit now. Its report lists owner decisions and launch blockers
  (`docs/COMMERCIAL_BACKEND_REPORT.md` §"Remaining commercial launch blockers").
* **Owner acceptance:** none recorded for any feature. Production is unchanged.
* **The status documents are stale.** `docs/V1-EXECUTION-BLUEPRINT.md` was last reconciled on
  2026-11-18. `docs/DEVELOPMENT_ROADMAP.md` says "Last updated: 2026-11-15", and its milestone table
  still lists Milestone 7 (owner dashboard) as "Not started". Neither covers Phases 3E–4C.3, encryption
  S1–S3 or the commercial backend. `docs/DATA-LIFECYCLE.md` (2026-11-18) predates the tables added by
  migrations 0026–0033 (§2.10 below).

## 2. Customer security and accounts

Common context:
* Account security runs in V1 mode (`KALILLAC_V1_ACCOUNT_SECURITY_ENABLED`).
* Every state change goes through private SECURITY DEFINER authorities, migrations 0013–0025: S is the
  service role, P the operator role and E the executor.
* The runtime role R cannot write account state after the E2 transition (`tools/v1_security_transition.py`).

### 2.1 Two-factor authentication
* **Exists:** no. The repository has no TOTP, WebAuthn, passkey or MFA code, and no commit message
  mentions one (`git log --all --grep`). `candidate/ACCOUNT_RECOVERY.md:4` and
  `ACCOUNT_EMAIL_VERIFICATION.md:4` list MFA as out of scope.
* **Integration gaps:** all of it would be new:
  * a login challenge step between password verification and `v1_issue_session` (migration 0014);
  * secret storage, which depends on the encryption workstream's key management;
  * a UI, which belongs to the redesign workstream.
* **Acceptance:** not applicable.

### 2.2 Recovery codes (second-factor backup codes)
* **Exists:** no. Only password recovery exists (§2.5).

### 2.3 Session visibility
* **Exists:** partial.
  * `GET /api/account/security` (`kalillac_accounts/router.py:1020`) returns only capability flags
    (`sessions`, `password_change`, `deletion_request`).
  * No route lists the account's sessions.
  * The `account_sessions` model (`kalillac_db/models/account_session.py`) holds `id`, `user_id`,
    `token_hash`, `created_at`, `expires_at` and `revoked_at`. There is no device label, last-seen time
    or network information.
* **Completeness:** a customer cannot see how many sessions exist or when they started.
* **Integration gaps:**
  * Listing is possible without a schema change: E1a keeps R's SELECT on `account_sessions`
    (plan §E1 design).
  * A device label needs a column written by `v1_issue_session`. That is a V1 authority change, which
    needs Codex review and an owner privacy decision on storing user-agent or IP data.
* **Tests:** none for listing.

### 2.4 Session revocation and sign-out everywhere
* **Exists:** yes, in V1 mode:
  * `POST /api/account/sessions/revoke-others` and `/revoke-all` (`router.py:1032-1038`), through
    `kalillac.v1_revoke_sessions` (0013);
  * sign-out of the current session through `v1_end_session` (0018, `router.py:896`);
  * the operator can quarantine an account, which revokes every session and advances the epoch
    (`tools/v1_account_support.py suspend`, 0022);
  * a password reset revokes every session (0019);
  * a password change revokes the other sessions (0020).
* **Missing:** revoking one chosen session. That depends on §2.3.
* **Correctness:**
  * revoke-all clears the cookie;
  * a failed sign-out keeps the cookie, so it can be retried (`router.py:917-918`);
  * outcomes are accepted only as exact `str` contract values (the fix from Codex's `dcc0d44` finding).
* **Concern:** sessions last a fixed 14 days (`router.py:104`, `KALILLAC_ACCOUNT_SESSION_DAYS`). There is
  no idle timeout. This is an owner policy choice.
* **Tests:**
  * `test_v1_account_routes.py` and `_postgres.py`;
  * `test_v1_session_end*.py` and `test_v1_issuance*.py`;
  * `test_v1_lifecycle_postgres.py` (the full lifecycle under final grants);
  * `test_account_session_security*.py`.
* **UI:** the account site calls both revoke routes (`site/src/account/account-api.ts`).
* **Acceptance:** Dev (CI `dc24d1b`, `84cc7f1`). Indep only for the D3 login fixes. Evidence missing:
  Codex verification of `35f61c8`/`dc24d1b`, and owner acceptance.

### 2.5 Credential recovery
* **Exists:** yes.
  * `POST /api/account/recovery/request` and `/confirm` (`recovery_router.py:103,125`).
  * In V1 mode the reset token comes from `v1_issue_reset_token` (0024): 30 minutes, single use, open
    tokens consumed. The reset itself is `v1_reset_password` (0019), which revokes every session.
  * Recovery has its own limiter (`recovery_rate_limit.py`).
  * A "password changed" email is sent after a reset (`recovery_router.py:170`).
* **Gaps:**
  * No email-change path. The identity guard refuses any change to `email` (plan §4).
  * A customer who loses access to their mailbox can only use a support request (§4.5).
  * Re-hashing passwords in V1 mode is open (plan §4, "Password rehash"). It matters only if the Argon2
    parameters change.
* **Tests:**
  * `test_account_recovery*.py` and `test_recovery_rate_limit.py`;
  * `test_v1_password_reset*.py` and `test_v1_recovery_credential*.py` (41 PostgreSQL tests per the plan);
  * `tools/verify_recovery_postgres.py`.
* **Acceptance:** Dev. Evidence missing: Codex verification of `9feb42b` (D5).

### 2.6 Account security notifications
* **Exists:** partial.
  * Templates exist: `email_messages.py` has `password_reset`, `password_changed`,
    `email_verification`, `registration_finish` and `registration_notice`.
  * Only the reset path sends `password_changed`.
  * The signed-in password change (`router.py:1040`) sends **nothing**. Plan §4 records this as open
    ("the account router has no email gateway").
  * Nothing is sent for revoke-all, a deletion request, a new sign-in, an operator quarantine or
    reinstatement, or a billing closure refusal.
* **Correctness:** delivery is a best-effort `BackgroundTask` after the response
  (`recovery_router.py:170`), so a failed send is not retried. Migration 0012 created an
  `account_outbox` table, but no runtime module writes it: it is referenced only in `v1_schema.py`, the
  migration and tests.
* **Tests:** `test_account_recovery.py` checks the reset notification (`gateway.changed` at lines 364
  and 382, through `recovery_test_support.py`), and `test_resend_gateway.py` covers delivery. None
  exist for the other events.
* **Acceptance:** not applicable for the missing parts.

### 2.7 Account preferences
* **Exists:** yes (Phase 4C.3, `candidate/ACCOUNT_PREFERENCES.md`).
  * `PUT /api/account/preferences` (`router.py:802`) stores the default reasoning mode and response
    length in `account_profiles` (migration 0029).
  * `PUT /api/account/profile` stores the display name (0028).
  * Appearance stays browser-local, by decision.
* **Correctness:**
  * A mode is accepted only if the account may use it now.
  * Saves are limited to 30 per 10 minutes.
  * Concurrent saves are last-write-wins (an upsert). That is acceptable for preferences.
* **Protected boundary:** `response_length` adds answer-writing guidance, which is AI response
  behaviour. Any new preference that changes answers belongs to the protected workstream.
* **Tests:** `test_account_preferences*.py` and `test_account_profiles*.py`.
* **Acceptance:** evidence missing: any Codex or owner record for Phase 4C.2 and 4C.3.

### 2.8 Customer data export
* **Exists:** partial. It is operator-only, and metadata only.
  * `tools/v1_account_support.py export` (`:93 export_account`, `EXPORT_LIMIT = 500` at `:62`) reads as
    the runtime login. It returns account columns other than credentials, billing references, cases,
    daily usage, Space names and message **counts**.
  * It does **not** include message text, files, preferences, support requests or security events.
* **There is no customer self-service export route.**
* **Gaps:**
  * No portable export of conversations or files.
  * Owner policy says routine administration never reads conversation content (`docs/OWNER_ADMIN_API.md`).
    So a full export must be produced without an operator viewing it.
* **Tests:** `test_v1_account_support*.py` covers the operator export.
* **Acceptance:** Dev (D4). Evidence missing: Codex verification of `f554c2f`.

### 2.9 Account closure and erasure
* **Closure request: yes.**
  * The customer route is `POST /api/account/deletion-request` (`router.py:1067`), proven by the current
    password, through `v1_request_own_deletion` (0023). The operator path is `v1_request_deletion`
    through P.
  * Since the commercial branch, closure is refused while billing is unresolved:
    * by a database trigger, 0030 plus 0033 (SQLSTATE KLB01 and KLB02);
    * after a refresh from Stripe (`run_confirmed_closure`, `router.py:1048`);
    * through the admin API (`POST /admin/v1/accounts/{id}/request-closure`).
* **Erasure: no.** `docs/DATA-LIFECYCLE.md` §3 holds the proposed design: window, tombstone, a P-run
  erasure function and per-account file removal. It waits on owner decisions E-1 to E-8.
  * Today a request only marks the account and ends its sessions.
  * Nothing withdraws a request: no function clears the marker.
  * The account's files stay on disk until retention expires them.
* **Correctness concerns:**
  * The closure trigger guards the deletion event, not the `users` table (report blocker 6).
  * `account_security_events`, `account_security_admission` and `account_outbox` reference `users` with
    no delete action. Deleting an account row is therefore blocked by design, so a tombstone decision
    (E-4) is required.
* **Tests:**
  * `test_v1_deletion_request*.py`;
  * `test_billing_closure*.py`, including `_terminal_postgres`;
  * `test_v1_lifecycle_postgres.py`.
* **Acceptance:** the closure request is Dev, and the commercial closure guard is under Codex audit.
  Evidence missing: owner decisions E-1 to E-8 and D-4/D-8/D-11 (`docs/legal-review-v1`, not merged).

### 2.10 Data retention
* **Exists:** partial.

  | Retention item | State | Evidence |
  |---|---|---|
  | Expired files | Deleted at startup and hourly | `kalillac_files/retention.py:48`, `CLEANUP_INTERVAL` |
  | Pending registration intents | Purged after 24 hours | |
  | Usage records | Cleanup built but **not scheduled** | `kalillac_accounts/usage_retention.py`, `tools/data_lifecycle.py usage` |
  | Expired sessions, used reset and verification tokens | Rows never deleted | |
  | Security events | Never deleted | |
  | Billing references and cases | Never deleted | |
  | `stripe_webhook_events` | Never deleted | |

* **Stale data map.** `docs/DATA-LIFECYCLE.md` §1 says the finance ledger has "no account identity".
  Migration 0031 added `finance_reservations.account_id` (SET NULL) and `finance_account_buckets` (CASCADE).
  These newer tables are not in the map at all:
  * `support_requests`, which holds a contact email and free-text message;
  * `support_request_notes` and `admin_audit_events` (0032);
  * `account_profiles` (0028/0029);
  * `account_provider_attempts` (0026);
  * `space_message_files` and `space_file_operations` (0027).
* **Missing:**
  * retention periods: owner decisions D-9 and D-11;
  * a schedule for usage cleanup;
  * cleanup authorities for session and token rows (through P, design only);
  * retention for support, audit and finance data;
  * a log retention policy.
* **Tests:**
  * `test_file_retention.py` and `test_files_retention_access.py`;
  * `test_data_lifecycle_postgres.py`;
  * `test_file_store.py` (purge).
* **Acceptance:** F2 and F6 (the file-deletion schedule) are Indep (Codex verified F1–F6). The usage
  cleanup is Dev.

## 3. Customer storage

### 3.1 Spaces ownership and isolation
* **Exists:** yes.
  * Every repository query is filtered by `user_id`: `_owned_space` at `kalillac_spaces/repository.py:167`,
    `_conversation_filters` at `:372`, and `history_window` and `message_files` filter by `user_id`.
  * Children reach their parent through composite `(id, user_id)` keys (0010, 0027).
  * In V1 mode every request is authorized, and the save transaction is re-checked under the account's
    V1 lock (A10).
  * Space sends are classified PAID only from the V1-verified entitlement (B2/R1).
* **Encryption:** governed (encrypted) Space execution, S2, is in HEAD but stays disabled for this
  release (`docs/COMMERCIAL_BACKEND_HANDOFF.md`). Message text is stored in plaintext. See the encryption
  inventory.
* **Tests:**
  * `test_spaces_api.py` and `test_spaces_request_isolation.py`;
  * `test_spaces_v1_postgres.py` and `test_governed_spaces_postgres.py`;
  * `test_spaces_anonymous_unchanged.py`;
  * the `spaces-verification.yml` workflow (1,249 SQLite tests per the handoff).
* **Acceptance:** Dev (CI `5ce5750`, `ba03512`). Evidence missing: Codex verification of A10/S1, and any
  record for Phase 3E/4B.

### 3.2 Conversation pinning and archiving
* **Exists:** no. No column, route or schema field exists (search over `kalillac_spaces` and the models).

### 3.3 Moving conversations
* **Exists:** no. No route changes a conversation's `space_id`.
* **Integration note:** the Space's instructions feed the context of later sends. A move does not change
  context-construction code, but it does change which instructions a conversation's future answers see.
  The design must state this, and it touches the protected boundary only by semantics.

### 3.4 Naming and renaming
* **Spaces and conversations: yes.**
  * `PATCH /api/spaces/{id}` and `PATCH .../conversations/{id}`, plus Space instructions
    (`kalillac_spaces/router.py:491,502,568`).
  * Each takes `expected_version` (optimistic, `repository.py:215 _versioned_update`), and a conflict is
    reported, never overwritten.
  * Automatic titles come from the first meaningful message (`repository.py:728`).
* **Files: no rename.**
  * The name is fixed at upload from the `X-Kalillac-Filename` header (`kalillac_files/router.py:407`)
    or at generation.
  * It is validated by `store.py:384`: no `/` or `\`, at most 255 characters.
  * Download writes a safe `Content-Disposition` (`router.py:462`).

### 3.5 File organization
* **Exists:** partial.
  * Each account has a flat file store: list, download and delete (`/api/files`, `router.py:437-471`).
  * The account page shows "Your files".
  * Space messages reference files (0027 `space_message_files`).
* **Missing:** folders, tags, linking a file to a Space, pagination of the file list (bounded by the
  300-file quota), and search.

### 3.6 File deletion
* **Exists:** yes.
  * `DELETE /api/files/{id}` (`router.py:471`) deletes data before the record, under the owner's lock,
    expired files included (F2).
  * Deleting a Space or conversation cascades the message file references. The **files themselves stay**
    in the account store until the customer deletes them or retention expires them (0027 docstring).
  * A deleted file that a Space message still references shows as missing.
* **Concern:** whether the UI explains that a file referenced in a Space is gone (frontend workstream).
* **Tests:** `test_files_router.py`, `test_file_store.py` and `test_files_retention_access.py`.
* **Acceptance:** Indep (F2).

### 3.7 Storage quotas
* **Exists:** yes.
  * Files: 250 MB and 300 files per account, counted from what is physically on disk, expired files
    included (`store.py:155`, F2). The usage report is `GET /api/account/storage` (`router.py:372`).
  * Spaces: 50 Spaces per account, 500 conversations per Space and 400 messages per conversation
    (`kalillac_spaces/config.py:31-33`), with a 16 KiB body.
* **Gaps:**
  * The quotas are code constants, not owner settings.
  * Nothing caps the total text bytes per account beyond these counts.
* **Tests:** `test_files_physical_quota.py`, `test_spaces_quota.py` and `test_account_storage.py`.

### 3.8 Object-level authorization
* **Exists:** yes.
  * Files are always addressed as (owner from the session, file id); the request never names the owner
    (`router.py` docstring at `:360`; `kalillac_files/account_access.py`).
  * Spaces are covered in §3.1.
  * The expected-account contract (`X-Kalillac-Account`) refuses a request made for another account with
    409 `account_changed` (`candidate/ACCOUNT_ACCOUNTING.md`).
  * Every unsafe route requires an exact `Origin` (`request_guard.py`).
* **Tests:**
  * `test_unsafe_request_guard.py` and `test_expected_account_postgres.py`;
  * `test_chat_upload_expected_account_postgres.py`;
  * `test_v1_premium_files_postgres.py`.

### 3.9 Concurrent updates
* **Exists:** yes.
  * Spaces: versioned renames and instructions; send leases with server attempt tokens; client
    idempotency keys and request fingerprints (0027); deleting a conversation or Space cancels in-flight
    sends (`router.py:521,587`).
  * Files: per-owner `flock`, plus an operation lock that does not depend on the database (Phase 3E).
* **Concern (minor):** `DELETE` on a Space or conversation takes no `expected_version`
  (`repository.py:243,456`), so a delete wins over a concurrent rename. This is acceptable, but should
  be stated.
* **Tests:** `test_space_file_lock_lifecycle.py`, `test_spaces_finalize.py`, `test_spaces_precommit.py`
  and `test_spaces_api.py` (version conflicts).

### 3.10 Recovery and persistence
* **Exists:** partial.
  * Within the application: a durable file-send operation (pending, recorded or failed) recovers files
    by operation (`05f374f`, `test_space_file_recovery.py`); file writes are atomic (temporary file then
    rename).
  * Across failures: **no backups exist** (§5.6).
  * Files live on one host's disk and Space rows in PostgreSQL. A restore must capture both at the same
    checkpoint (`deploy/commercial/README.md:29-32`).
  * Conversations outside Spaces are held only in server memory (temporary).
* **Persistent saved conversations outside Spaces (blueprint S2): not built.** Designing them changes
  conversation flow and context construction, which is **protected**. Defer.

## 4. Owner operations

### 4.1 Private owner admin dashboard
* **API: yes.** `candidate/kalillac_admin` is run by `tools/owner_admin_server.py` (`docs/OWNER_ADMIN_API.md`).
  * Endpoints at `kalillac_admin/app.py:384-776`: health, overview, subscriptions and summary, account
    detail, reconcile, Checkout-attempt resolution, cancel subscription, request closure, closures,
    finance, anomalies, spending hold, billing cases, support requests with status and notes, and audit
    events.
  * Loopback only by default (`127.0.0.1:8070`).
  * Responses use `no-store` and `default-src 'none'`.
  * Strict parameters, operation ids and intent and outcome audit rows.
* **UI: no.** There is no admin page in `site/`, `frontend/` or `kalillac_admin`. The nearest thing is
  `tools/owner_report.py --html`, a static, script-free snapshot of counts.
* **Missing from the API:**
  * quarantine or reinstate (CLI only, through P);
  * account lookup by email (lookup is by UUID only);
  * a security-event summary;
  * operational health (database lag, file store, worker);
  * revenue figures (Kalillac stores no amounts; the Stripe dashboard is the source).
* **Tests:** `test_owner_admin.py`, `test_owner_admin_postgres.py`,
  `test_owner_admin_privileges_postgres.py` (prepared, not run per `c859985`) and `test_owner_report*.py`.
* **Acceptance:** under Codex audit. Evidence missing: hosted CI, and the PostgreSQL admin-role path
  exercised (report blocker 3).

**What a dashboard needs, from what the API already provides:**
* views:
  * an overview;
  * an anomaly feed with severity;
  * subscriptions and expiring access;
  * a closure queue;
  * billing cases;
  * a support queue with notes;
  * finance with the hold toggle, which needs `expected_revision`;
  * the audit trail;
  * account detail;
* every action sends a fresh `operation_id` and follows the `retry` field;
* the token is never stored in a cookie, which avoids CSRF exposure.

### 4.2 Financial reporting
* **Exists:** partial.
  * Provider expense and exposure: `tools/finance_ledger_admin.py report` and `GET /admin/v1/finance`
    show committed exposure, drift, stale reservations, latches, per-account exposure and the hold.
  * Counts: `tools/owner_report.py` and `GET /admin/v1/overview`.
* **Missing:**
  * revenue, refunds and margin: Stripe is authoritative, and Kalillac does not store invoice amounts;
  * period reports (monthly provider cost against revenue);
  * export.
* **Tests:** `test_finance_ledger.py`, `test_finance_budgets.py` and `test_owner_report*.py`.

### 4.3 Provider cost reconciliation
* **Exists:** yes, manual. `finance_ledger_admin.py compare-provider --provider --day --provider-usd`
  exits 6 if the bill is above the ledger and 7 if below. `resolve-stale` settles abandoned reservations
  at the full reservation.
* **Missing:**
  * automated import of provider usage, which would need provider APIs and network access;
  * a schedule.
* **Concern:** Tavily is reserved at worst case because usage reporting is not requested (report
  blocker 6).

### 4.4 Spending controls
* **Exists:** yes.
  * Worst-case reservation in µUSD before every OpenAI, Brave or Tavily call, under row locks in a fixed
    order.
  * Global, free, paid, per-provider and per-account day and month buckets (0031).
  * Per-account daily provider attempts (0026).
  * Overrun latches.
  * A database-wide spending hold (CLI or admin API).
  * Fail-closed on unknown pricing.
* **Gaps:**
  * owner budget values: decisions 1 and 2, plus the account ceilings;
  * `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true` in production;
  * activation in production (decisions 3 and 4).
* **Tests:**
  * `test_finance_spending_controls*.py` and `test_provider_controls.py`;
  * `test_provider_controls_postgres.py`, CI-only and **not yet run** for this branch;
  * `test_account_attempts*.py`.
* **Acceptance:** F1 (Financial Safeguards V1) is Dev. The commercial additions are under Codex audit.

### 4.5 Billing cases and customer support management
* **Billing cases: yes.**
  * Refunds and disputes are recorded from webhooks (0017).
  * `closed_account` cases are opened when a live subscription is found on a closed account.
  * Handled through the CLI (`tools/billing_cases.py`) or the admin API (acknowledge, close).
  * Refund decisions stay manual (owner policy, D-4).
* **Support: partial.**
  * `POST` and `GET /api/support/requests` (`kalillac_support/router.py:179,214`), behind
    `KALILLAC_SUPPORT_ENABLED`, default off.
  * Signed-out requests need a contact email (the `billing_after_closure` path).
  * Over-limit requests are stored flagged `throttled`.
  * The admin side has status and internal notes.
* **Missing:**
  * replies to the customer: no outbound email, and no customer-visible reply field;
  * linking a signed-out request to an account (deliberately never done by address);
  * operator lookup by email;
  * support-data retention;
  * attachments.
* **Integration:** the public UI has no support form. No `support/requests` reference exists in `site/`
  or `frontend/` (frontend workstream).
* **Tests:** `test_support_requests.py`, `test_billing_cases.py` and `test_owner_admin*.py`.

### 4.6 Security event monitoring
* **Exists:** partial.
  * The V1 authorities record `account_security_events`: revocation, password change and reset,
    quarantine, deletion request.
  * The audit table has no actor column, so the reason for an operator action lives only in the
    operator's append-only record file (`KALILLAC_V1_OPERATOR_RECORD_FILE`).
* **Missing:**
  * Nobody can read the events through the product. By design only the V1 authorities may, and a static
    guard forbids runtime modules from naming those tables (blueprint O1).
  * No summary through P.
  * No alerting on failed-login spikes. The login limiter is in memory and records nothing durable.
  * No monitoring of admin-token failures. The admin API has no lockout, which is mitigated by loopback
    binding.

### 4.7 Operational health
* **Exists:** minimal.
  * `GET /api/health` returns `{"status":"ok"}` only (`app_fastapi_candidate.py:15499`, liveness).
  * `GET /admin/v1/health` reports the database and capability flags.
  * The release tooling checks health stability (`production.env`: `HEALTH_STABLE_CHECKS=3`).
  * Anomaly detection exists, pull-only: webhook silence, past due, stale Checkout, paying without
    entitlement.
* **Missing:**
  * a readiness check (migration head, file store writable, finance configuration digest);
  * metrics;
  * scheduled checks;
  * alerts to the owner.

### 4.8 Administrative audit trails
* **Exists:** yes, for the admin API: `admin_audit_events`, append-only, with intent and outcome rows
  per attempt and a keyed fingerprint for notes (0032).
* The CLI tools keep separate records:
  * the V1 operator tool writes the append-only operator record file;
  * `finance_ledger_admin.py pause-spending` and `resume-spending` append a row to the hold history
    (`finance_spending_hold.set_paused`, `kalillac_db/repositories/finance_spending_hold.py:61`), not to
    `admin_audit_events`.
* **Gaps:**
  * The trails are not unified. `billing_reconcile_all.py --apply`, `reconcile_billing_account.py` and
    `billing_cases.py` contain no audit write (no `audit` reference in their source). Their actions
    appear only in their console output, never in `/admin/v1/audit-events`.
  * Audit retention is undecided.

### 4.9 Restricted operator identities
* **Exists:** partial, and strong at the database layer.
  * Separate roles: migration login M, owner O, runtime R, registration A, executor E, service S,
    operator P and the admin NOLOGIN role (0032).
  * The admin login must be a member of only the admin role. Startup verifies the exact privileges
    (`c859985`).
  * Conversation, message and file tables are not readable by the admin role.
* **Gaps at the application layer:**
  * the admin API has **one** bearer token (`kalillac_admin/auth.py`, which stores a SHA-256 digest);
  * the audit actor is a configured label (`KALILLAC_ADMIN_ACTOR`, `config.py:69`), not an
    authenticated identity;
  * no scopes (for example read-only, support or billing);
  * no rotation procedure beyond changing the digest;
  * no second factor. The recommendation is Cloudflare Access or an SSH tunnel in front.

## 5. Deployment and operational maturity

### 5.1 Production configuration
* **Exists:** yes, for the current production shape.
  * `deploy/release`: stage, activate and rollback, with exact process argv, bytecode proofs, Git
    provenance and an environment policy (`envcheck.py`). The facts are in `production.env`.
  * The only release facts file is `releases/54e38ecf.env`.
* **Commercial configuration** is templated for isolated environments only:
  * `deploy/commercial/settings.env.template` and `preflight.py`, which check the 0033 head, routines and
    finance digest;
  * `deploy/staging/settings.env.template`, `staging_preflight.py` and `provision_deployment.py`.
* **Gaps:**
  * There is no production environment file or policy for the commercial release.
  * `deploy-tooling-verification` pins head 0015 (roadmap line 324). That is correct for today's
    production, but it must be revised for a commercial release.
  * The production unit is still named `kalillac-ai-fastapi-staging.service` (historical).

### 5.2 Environment isolation
* **Exists:** yes, by design and tooling:
  * separate deployment ids, roles, databases, file roots and ports;
  * a launcher singleton keyed by deployment id (`kalillac_server.py`);
  * Cloudflare Access for staging (`deploy/staging/CLOUDFLARE-ACCESS.md`);
  * test-mode Stripe enforced by the staging preflight.
* **Gaps:**
  * the staging host is undecided (decision 17);
  * no staging run has happened (M9).

### 5.3 Cryptographic secret management
* **Exists:** partial.
  * Protected credential files are loaded strictly (root-owned, mode-checked): S, P and the
    registration keys.
  * In staging, systemd credentials or `DIR/private` hold `0600` Stripe secrets.
  * The admin token is configured as a digest.
  * Database passwords are sent as SCRAM verifiers in the E2 transition.
* **Gaps:**
  * no single secret inventory;
  * no rotation runbooks for Stripe API and webhook keys, provider keys, the Resend key, database
    logins, the admin token, or the S and P credentials;
  * no compromise procedure.
* **Encryption:** key management for content encryption is the encryption workstream.

### 5.4 Database migration procedures
* **Exists:** partial.
  * Every migration has a preflight, a postcondition and downgrade refusals.
  * Upgrade and rollback are rehearsed on disposable PostgreSQL (`test_commercial_recovery_postgres.py`).
  * Fresh provisioning: `tools/provision_deployment.py`, which only creates and refuses anything it did
    not mark.
  * The V1 transition: `v1_security_transition.py check|activate|rollback`.
  * Local upgrade with data: `deploy/local/UPGRADE.md`, to 0026.
* **Gaps:**
  * There is **no procedure for the production path.** The choice is between upgrading the live 0015
    database (anonymous usage and finance data) to 0033 with the E2 transition, or provisioning a fresh
    commercial database and moving production over. This is an owner decision.
  * A migration after activation needs its own preflight that accounts for the active latch (plan §E2,
    "recorded constraint").
  * Migration 0030's entitlement cap cannot be reversed without a backup (`docs/COMMERCIAL_BILLING.md`).

### 5.5 Backup schedules
* **Exists:** no. `docs/DATA-LIFECYCLE.md` §1 says "Backups: **None recorded**".
  * A cold-backup rehearsal exists only on the unmerged `feat/local-premium-upgrade-safe`.
  * `deploy/local/UPGRADE.md` §2 is a manual `cp -a` for the local install.
* **Missing:** a schedule, storage location, encryption, retention (E-8/D-11), monitoring and restore
  testing.

### 5.6 Matched database and file recovery
* **Exists:** partial, as a rehearsal only.
  * `test_commercial_recovery_postgres.py:23` takes `pg_dump` and copies the file root at the same
    checkpoint, restores both into a second target and checks digests.
  * `deploy/commercial/README.md:29-32` states the requirement.
* **Missing:**
  * operational tooling: a quiesce or consistent snapshot, a manifest with both digests, and
    restore-to-isolated verification;
  * the rule that a restore must re-apply completed erasures before reopening (DATA-LIFECYCLE §3.7).

### 5.7 Disaster recovery
* **Exists:** no. There is no RPO or RTO, no rebuild-host runbook and no off-host copy.
* The release rollback covers code and configuration, not data (`deploy/commercial/README.md:31-32`).

### 5.8 Secure logging
* **Exists:** partial.
  * Application logs are `print` lines with fixed codes and exception **type names** only (for example
    `app_fastapi_candidate.py:543,1170`). No user content was seen in the sampled lines.
  * The admin server turns off its access log (`owner_admin_server.py:90`).
  * Provider and billing diagnostics stay out of customer output.
* **Gaps:**
  * The public application's Uvicorn access log is at its default (`kalillac_server.py:445` sets no
    `access_log`). It records the paths of API requests, which include file, Space and conversation ids.
    Static pages are served from the web root by Nginx, whose log policy is not in the repository.
  * No log retention policy (D-11), and no journald or Nginx retention configuration in the repository.
  * No structured format and no request correlation id.

### 5.9 Monitoring and incident response
* **Exists:** components only:
  * the spending hold;
  * provider ceilings and latches;
  * anomaly listings;
  * health endpoints.
* **Missing:**
  * an alerting channel, such as a scheduled check that emails the owner;
  * an uptime probe;
  * an incident runbook covering spend runaway, provider outage, Stripe webhook failure, credential
    compromise, data breach notification, database corruption and file-store loss;
  * a feature kill-switch procedure. Flags need a restart, under the release tooling's environment policy.

### 5.10 Support rate limiting and multi-worker operation
* **Exists:** single-process only, and deliberately so.
  * The launcher forces `workers=1` and refuses `WEB_CONCURRENCY`, `UVICORN_WORKERS` and gunicorn worker
    flags (`kalillac_server.py:55-66,447`). Production argv is `--workers 1` (`production.env`).
  * These limiters are in memory:
    * login (`kalillac_accounts/rate_limit.py:20`);
    * recovery and verification;
    * support (`kalillac_support/rate_limit.py:11`);
    * the password-work permit (`password_work.py:1`).
  * Temporary conversations live in server memory.
* **Already shared across processes:** the anonymous allowance, account quotas, provider ceilings and
  the finance ledger (PostgreSQL), and the file locks (flock).
* **Gaps:**
  * Running more than one worker or host needs shared limiters, such as a PostgreSQL-backed store.
  * Temporary-conversation state would also need to be shared. That touches conversation context
    handling, which is **protected**.
  * Until then, scale is one process and limits are per process. Front-proxy rate limits (Nginx or
    Cloudflare) are not in the repository.

### 5.11 Hosted CI
* **Exists:** yes, as twelve workflows. Recorded green runs exist for earlier lines, for example
  `release/staging-v1`.
* **Gaps for the commercial branch:**
  * nothing has run;
  * the new workflow is ready (`b289a56`) and needs the owner to authorize a push to
    `verify/commercial-backend/<sha>`;
  * many workflows trigger only on `pull_request` or dispatch, and pin exact test counts;
  * `docs/KNOWN-INTERMITTENT-TESTS.md` lists three browser flakes, and the report lists three intermittent
    unit tests.

### 5.12 Release acceptance procedures
* **Exists:** partial.
  * The release tooling has preflight and post-activation checks (`check.sh` reports `ACTIVE_<short>`).
  * The staging runbook §10 ("The journey to accept staging") and the Stripe test-mode exercise table
    (`docs/COMMERCIAL_BACKEND_HANDOFF.md`) are written.
  * The program's status ladder runs from Impl to Prod.
* **Gaps:**
  * No signed acceptance record format. Acceptance is scattered across commit subjects and handoff
    sections.
  * The Free Chat smoke test of `54e38ecf` is still not reported (decision 8).
  * No go/no-go checklist that ties CI run ids, Codex verification, the staging journey and owner
    sign-off to one commit.

## 6. Cross-cutting observations

1. **Status documents lag the code by two weeks.** Before any roadmap is approved, reconcile
   `docs/V1-EXECUTION-BLUEPRINT.md` (and the roadmap milestone table) with Phases 3E–4C.3, S1–S3 and the
   commercial backend. Without that, acceptance claims cannot be checked.
2. **Migration numbering is a coordination point.** The commercial branch owns 0030–0033 and is under
   audit. Any package that needs a migration must take 0034 or later, stacked on the audited head. If the
   audit adds a migration, it must be renumbered. Until the audit closes, the safest packages need no
   migration, or keep theirs on a separate branch.
3. **The frontend is not integrated with the commercial contract.** `site/` and `frontend/` have no
   reference to `billing/cancel`, `billing/resume`, `billing_resolution_required`,
   `closure_outcome_unknown`, `closure_blocked` or `support/requests`, and `git diff 6fbbcc3 HEAD -- site
   frontend` is empty. The backend contract is specified in `docs/COMMERCIAL_BACKEND_REPORT.md`
   §"Frontend integration requirements". The UI belongs to the frontend workstream.
4. **Fail-closed design is consistent across the codebase.** Examples are exact-`str` outcomes, unknown
   outcomes never reported as success, and startup refusal on bad configuration. New packages should
   follow the same contract style.

## 7. Roadmap input: implementation packages

Each package lists:
* existing implementation;
* missing functionality;
* required architecture;
* dependencies;
* security and privacy constraints;
* files and components;
* regression tests;
* independent acceptance;
* owner decisions;
* the protected-boundary verdict.

A final column in §7.3 says whether Claude can take the package while Codex audits the commercial
billing corrections.

### 7.1 Launch-critical (in order)

#### L1. Close commercial release verification
* **Existing:**
  * the hosted workflow (`b289a56`);
  * the disposable-PostgreSQL harness;
  * `stripe_test_mode_verify.py --i-am-authorized`;
  * the staging and local-staging runbooks;
  * the exercise table in the handoff.
* **Missing:**
  * a run of the hosted workflow on the exact release commit;
  * runs of the suites marked "prepared, not run": `28d31f2` and `c859985`
    (`test_owner_admin_privileges_postgres.py`);
  * the admin-role path before 0032 on PostgreSQL;
  * the Stripe test-mode lifecycle: real signatures, test clocks, resume clearing `cancel_at`, and portal
    access after a refused closure;
  * a whole-journey run on an integrated environment.
* **Architecture:** none new. This is execution and evidence.
* **Dependencies:**
  * the owner authorizes a push and Stripe test keys (decision 17);
  * Codex finishes the audit of the commercial billing corrections.
* **Security and privacy:**
  * test mode only, with synthetic accounts;
  * sanitized evidence (`ci/commercial/sanitize.py`);
  * keep `tmp/commercial-verification` logs out of evidence.
* **Files:** none, unless the runs reveal defects.
* **Tests:** the workflow's own summary must account for every pass, failure, error and skip.
* **Acceptance:** Codex verifies the run ids and artifacts against the commit. The owner signs off the
  staging journey.
* **Owner decisions:** 17; 1, 2 and 10 for real values; the refund policy and support contact (report
  blocker 4).
* **Protected:** none.

#### L2. Data protection: backups, matched database and file recovery, production data path
* **Existing:**
  * the recovery rehearsal test (`test_commercial_recovery_postgres.py`);
  * `deploy/commercial/README.md`;
  * the local cold-backup work on unmerged `feat/local-premium-upgrade-safe`, which is reusable after
    review;
  * the provisioning and V1 transition tools.
* **Missing:**
  * a backup tool and runbook that: quiesces or snapshots consistently; runs `pg_dump --format=custom`
    plus a file-root archive under one manifest (commit, migration head, deployment id, both SHA-256
    digests); encrypts before leaving the host; keeps the result off-host;
  * a restore-to-isolated verifier: revision, role boundaries, billing history, file digests, and erasure
    re-application once L4 exists;
  * a schedule (a systemd timer template) and a retention policy;
  * a production data-path runbook, either upgrading 0015 to 0033 with E2 or provisioning fresh;
  * RPO and RTO, and a rebuild-host procedure.
* **Architecture:**
  * operator tools under `candidate/tools/` (for example `backup_checkpoint.py` and
    `verify_restore.py`) and `deploy/backup/` templates;
  * run as a dedicated backup login with read-only rights plus file-root read;
  * never the runtime or admin login.
* **Dependencies:**
  * the encryption workstream for backup encryption keys, or a simpler age or GPG recipient key chosen by
    the owner;
  * L4 for erasure re-application.
* **Security and privacy:**
  * backups contain every conversation, email and file, so they are encrypted at rest with a key not
    stored on the host;
  * owner-only access;
  * retention stated in the privacy policy (E-8);
  * restores only into isolated targets until verified.
* **Files:** new tools and templates, `deploy/commercial/README.md`, and `docs/DATA-LIFECYCLE.md` §1
  ("Backups").
* **Tests on disposable PostgreSQL and a temporary file root:**
  * round trip with digests;
  * a refused restore on a manifest mismatch;
  * a partial-write failure;
  * a concurrent upload during the snapshot;
  * no credentials in output.
* **Acceptance:** Codex reviews the tooling. The owner witnesses one restore drill on staging or local
  staging.
* **Owner decisions:** location and provider, frequency, retention, key custody, RPO and RTO, and the
  production data path.
* **Protected:** none.

#### L3. Monitoring, alerting, secure logging and incident response
* **Existing:**
  * `/api/health` and `/admin/v1/health`;
  * the anomaly and finance reports;
  * the spending hold;
  * fixed-code logs that print only exception type names.
* **Missing:**
  * a scheduled check (`tools/ops_check.py` with a timer template) that runs the anomaly, finance and
    readiness checks and notifies the owner through the existing email gateway, with fixed codes and no
    customer data;
  * an external uptime probe recommendation;
  * a decision on the public access log: turn it off, or keep a redacted format, and set its retention
    (D-11);
  * journald and Nginx retention templates;
  * a short incident-response runbook: spend runaway, provider outage, webhook silence, credential
    compromise with rotation steps per secret (§5.3), suspected data exposure and its notification
    duties, database or file-store loss linking to L2, and feature kill switches.
* **Architecture:**
  * a standalone operator tool reading through the admin login or the runtime read paths;
  * an optional loopback readiness endpoint on the admin server, added later;
  * the public `/api/health` stays minimal.
* **Dependencies:** L2 for the recovery steps. The admin-API readiness extension waits for Codex to
  accept `kalillac_admin`.
* **Security and privacy:**
  * alerts carry counts and codes, never emails or content;
  * the access-log change must not log query strings or bodies.
* **Files:**
  * new `candidate/tools/ops_check.py`, `deploy/*/` timer and logging templates, and
    `docs/INCIDENT_RESPONSE.md`;
  * a small change at `kalillac_server.py:445` (`access_log=` or a log configuration);
  * nothing in the chat code.
* **Tests:** unit tests for the check's exit codes and redaction; the launcher configuration in
  `test_kalillac_server.py`; a test that no customer identifiers appear in alert text.
* **Acceptance:** Codex reviews. The owner receives a test alert in staging.
* **Owner decisions:** the alert channel and recipient, log retention (D-11), and on-call expectations.
* **Protected:** none. Do not change the chat's diagnostic prints.

#### L4. Erasure and retention execution
* **Existing:**
  * the closure request and its billing guard;
  * the expired-file cleanup;
  * the usage-cleanup mechanism;
  * the full design in `docs/DATA-LIFECYCLE.md` §3 and plan §5.
* **Missing:**
  * a refreshed data map that includes 0026–0033 (support requests, notes, audit, finance account ids,
    profiles, Space file tables);
  * an erasure authority function through P (one transaction per account, digested and audited like
    0023);
  * per-account file removal using the retention rules' protections;
  * a tombstone (E-4);
  * the withdrawal path (E-2), if chosen;
  * a confirmation email (E-7), through L6's outbox;
  * retention cleanups for session and token rows, security events (pseudonymous after the tombstone),
    support requests and notes, and admin audit;
  * a schedule for usage cleanup.
* **Architecture:**
  * migration 0034 or later: the erasure and cleanup functions, E-owned and P-executable, with an
    identity-guard extension if the tombstone clears `email`. That is a V1 security design change and
    needs Codex review;
  * an operator command in the style of `v1_account_support.py`: dry run, `--apply`, operation id,
    append-only record;
  * erasure refuses while billing is unresolved, reusing 0030/0033's rule read-only.
* **Dependencies:**
  * owner decisions E-1, E-3 and E-4 at minimum;
  * the counsel decisions D-8 and D-11;
  * the commercial billing audit closed, because erasure relies on the closure guard;
  * L2 for restores that re-apply erasures.
* **Security and privacy:**
  * irreversible, so no code that erases is merged before the decisions are recorded;
  * no operator sees content;
  * the outputs print counts only.
* **Files:**
  * `candidate/migrations/versions/0034_*`;
  * `kalillac_accounts/v1_schema.py` (the classifier);
  * `registration_startup` guard versions;
  * a new tool;
  * `kalillac_files/retention.py` for the per-account variant;
  * `docs/DATA-LIFECYCLE.md`.
* **Tests (PostgreSQL):**
  * effects and audit commit or roll back together;
  * only P can execute;
  * tampering refused;
  * the billing guard is honoured;
  * files of other accounts are untouched, and symlinks are refused;
  * a crash between the database step and the file step resumes;
  * downgrade is refused while erasure events exist;
  * restore plus re-application.
* **Acceptance:** Codex verifies. Counsel reviews the retention table. The owner accepts.
* **Owner decisions:** E-1 to E-8, D-4, D-8 and D-11.
* **Protected:** none.

#### L5. Customer-facing commercial integration (frontend workstream)
* **Existing:** the backend contract (report §"Frontend integration requirements"), including billing
  cancel and resume, closure outcomes and support requests.
* **Missing:**
  * account-page states for 409 `billing_resolution_required` and 503 `closure_outcome_unknown`;
  * cancel and resume controls;
  * a support form, including signed out;
  * refreshing billing state after returning from Stripe;
  * the `fix/files-storage-disclosure` wording;
  * published privacy and terms text (`docs/legal-review-v1`).
* **Protected:** **yes.** The visual implementation belongs to the website redesign workstream. Deliver
  the contract and acceptance tests there; do not implement in this workstream.

#### L6. Account security notifications with durable delivery
* **Existing:**
  * the email gateway and Resend adapter;
  * the `password_changed` template;
  * the reset notification;
  * the unused `account_outbox` table (0012).
* **Missing:**
  * notifications for the signed-in password change (an open item in plan §4), revoke-all, the deletion
    request received, and operator quarantine and reinstatement;
  * optionally a new-sign-in notice, as an owner choice;
  * durable delivery: write an outbox row in the same transaction as the authority's effect, then a
    sender loop with retries and idempotency keys.
* **Architecture:** two steps.
  * **Step A, no migration:** send after a confirmed outcome, as recovery does. Change only
    `kalillac_accounts/router.py` and the gateway wiring.
  * **Step B, migration 0034 or later:** the authorities insert outbox rows, and a sender process drains
    them.
* **Dependencies:** none for step A. Step B needs Codex review of the authority changes.
* **Security and privacy:**
  * no links that sign anyone in;
  * fixed text;
  * the address is the account's own;
  * never reveal whether an account exists.
* **Files:**
  * `kalillac_accounts/router.py` (`v1_proven` success path);
  * `email_gateway.py`, `email_messages.py` and `resend_gateway.py`;
  * for step B, the V1 migrations.
* **Tests:**
  * a notification is sent once per confirmed outcome and never on refusal or an unknown outcome;
  * a gateway failure does not change the HTTP outcome;
  * for step B, outbox atomicity on PostgreSQL.
* **Acceptance:** Codex reviews. The owner approves the wording.
* **Owner decisions:** which events notify, and the new-sign-in notice.
* **Protected:** none.

#### L7. Customer self-service data export
* **Existing:** the operator metadata export (`v1_account_support.py export`).
* **Missing:** a customer-initiated export:
  * contents: account, profile and preferences, Spaces with conversations and full message text, file
    contents, billing summary, and their own support requests;
  * produced asynchronously into a single archive in the account's own storage area (or a dedicated
    export folder);
  * downloadable by the session that asked, then expired.
* **Architecture:**
  * a new `kalillac_accounts/export.py` or `kalillac_export` module;
  * the route `POST/GET /api/account/export` behind V1 authorization, the request guard, a per-account
    rate limit and the expected-account contract;
  * the Spaces repository and FileStore read under the owner's identity;
  * bounded size, counted against or separate from the file quota (owner choice);
  * no operator involvement.
* **Dependencies:** none blocking. The UI belongs to the frontend workstream.
* **Security and privacy:**
  * object-level authorization;
  * the archive is never logged;
  * a cancelled export leaves nothing behind;
  * the archive itself is the decision point for encryption at rest (encryption inventory).
* **Files:** the new module, a router mount (a small, flag-gated edit to `app_fastapi_candidate.py`
  outside the chat code), and tests.
* **Tests:**
  * isolation across accounts;
  * every collection present, with exact counts;
  * file digests;
  * limits;
  * an interrupted export;
  * the PostgreSQL run under final grants.
* **Acceptance:** Codex verifies. Counsel confirms that the scope meets access-request duties.
* **Owner decisions:** launch-critical, or operator-assisted at first; format; expiry.
* **Protected:** none. Message text is exported as stored, with no re-rendering.

### 7.2 Launch-important and post-launch

#### P1. E1b: entitlement and billing writes behind a reviewed authority
* **Existing:** the design on `docs/e1b-billing-authority-design` (not merged).
* **Missing:** the functions, the grant revocation for R on entitlements, billing, cases and webhooks,
  and the classifier.
* **Dependencies:** the commercial billing audit closed. The design's section 8 is answered by that audit.
* **Files:** `kalillac_billing/*`, a migration and the classifier.
* **Tests:** R cannot write billing on PostgreSQL; every webhook path works under the final grants.
* **Protected:** none.
* **Claude now:** no, because it touches audited billing.

#### P2. Owner admin UI, restricted operator identities and a security-event summary
* **Existing:** the full admin API, and the owner report's static HTML.
* **Missing:**
  * a private web UI served by the admin server: strict CSP, no external assets, the token held in
    memory only;
  * per-operator tokens with scopes (read-only, support, billing, owner) and authenticated actor
    identity in the audit;
  * token rotation;
  * access behind Cloudflare Access or an SSH tunnel;
  * quarantine and reinstate through P from the UI;
  * an operator-run security-event summary through P.
* **Dependencies:** Codex accepts `kalillac_admin`.
* **Security and privacy:** no conversation content; email only on the account view.
* **Tests:** per-scope refusals, audit actor binding, CSP headers, no token in storage or cookies.
* **Protected:** none. This is a private tool, not the public site; owner approval of the look is enough.
* **Claude now:** design only.

#### P3. Support management completion
* **Missing:**
  * customer replies (outbound email through L6's outbox, and a customer-visible status message);
  * operator lookup by email (scoped, audited);
  * support-data retention (L4);
  * linking to billing cases.
* **Dependencies:** the audit of `kalillac_admin` and `kalillac_support`, and L6.
* **Claude now:** design only.

#### P4. Shared rate limiting and scaling posture
* **Missing:**
  * a PostgreSQL-backed implementation of the `FailureStore` interface for the login, recovery,
    verification, registration and support limiters;
  * Nginx or Cloudflare rate-limit templates;
  * a capacity measurement of the single worker.
* **Multi-worker is deferred:** temporary conversations in memory are conversation-context state, which
  is **protected**.
* **Tests:** limits across two processes, and a fail-closed store outage.
* **Claude now:** yes for the limiter store and the proxy templates. It touches `kalillac_accounts` and
  `kalillac_support/rate_limit.py`; the latter is in the audited set, so take only the account limiters
  until the audit closes.

#### P5. Session visibility and single-session revocation
* **Missing:**
  * a `GET /api/account/sessions` list (created, expires, current marker) through V1-01's authorized read;
  * a `v1_revoke_session(op, session, token_hash, target)` authority (migration 0034 or later);
  * optionally a device label (an owner privacy decision; an issuance authority change).
* **Tests:** another account's session id is refused uniformly; revoking the current session clears the
  cookie; admission limits.
* **Claude now:** the list route, yes. The authority goes in a migration on a separate branch.

#### P6. Two-factor authentication and recovery codes
* **Missing:**
  * TOTP enrolment, verification and disable;
  * a two-step login (a pending challenge bound to the password proof, then `v1_issue_session` only after
    the second factor);
  * about 10 recovery codes (hashed, single use, regenerated with a proof);
  * admission limits;
  * notifications (L6);
  * an operator reset through P under an identity-verification policy.
* **Architecture:** new V1 authorities and a migration. The secret must be encrypted at rest, which
  **depends on the encryption workstream's key management**.
* **Owner decisions:** optional or required for Premium; operator reset policy.
* **UI:** frontend workstream.
* **Claude now:** the design document only.

#### P7. Spaces organization: pin, archive, move
* **Missing:**
  * `pinned_at` and `archived_at` on conversations (a migration);
  * list filters and sorting;
  * a move route with `expected_version` on both Spaces, a quota check on the target, file references
    following their messages, and in-flight sends cancelled.
* **Semantics flag:** after a move, the target Space's instructions apply to later answers. Document
  this; the context code is unchanged.
* **UI:** the chat workstream.
* **Claude now:** the backend on a separate branch, once migration numbering is settled.

#### P8. File organization: rename, and later folders or Space association
* **Missing:**
  * `PATCH /api/files/{id}`, an atomic metadata rewrite under the owner's lock using the `store.py:384`
    validation;
  * folders, tags or Space association, later.
* **Note:** generated file names in replies are produced by the file assistant, which touches generation.
  A rename must change only the stored display name.
* **Claude now:** yes. There is no migration, and it touches `kalillac_files/store.py` and `router.py`
  outside generation.

#### D1. Deferred: saved conversations outside Spaces (blueprint S2)
* Changes chat flow and context construction, which is **protected**.

#### D2. Deferred: email address change
* Requires an identity-guard change and verification of the new address. Plan it with P6.

### 7.3 What Claude can implement next while Codex audits the commercial billing corrections

Rule: do not touch any of the following until the audit closes:
* `kalillac_billing/`, `kalillac_admin/`, `kalillac_finance/` and `kalillac_support/`;
* `kalillac_routing/provider_controls.py`;
* migrations 0030–0033 and `kalillac_db/admin_privileges.py`;
* the commercial preflight.

Branch from `b289a56` in a separate worktree, and rebase after the audit.

| Package | Claude now? | Scope while the audit runs |
|---|---|---|
| L1 | Prepare only | Needs the owner's push authorization and Stripe keys; Codex owns verification |
| **L2** | **Yes** | Backup and restore tools, templates and runbook. New files; no migration |
| **L3** | **Yes** | `ops_check.py`, logging and timer templates, incident runbook, `kalillac_server.py` access-log setting; the admin readiness endpoint later |
| L4 | Partly | Data-map refresh and an erasure design addendum now; no irreversible code until E-1/E-3/E-4 and the audit close |
| L5 | No | Frontend workstream (protected) |
| **L6** | **Yes (step A)** | Notifications after confirmed outcomes in `kalillac_accounts`; step B (outbox) after migration coordination |
| **L7** | **Yes** | New export module, flag-gated mount |
| P4 | Partly | Account limiters only |
| P5 | Partly | The list route |
| P8 | Yes | File rename |
| P1, P2, P3 | No (design only) | Wait for the audit |
| P6, P7 | Design only | Need migrations and owner decisions; P6 needs encryption key management |

Recommended order for Claude: first L2 and L3, which carry the highest launch risk and have no conflict
with the audit. Then L6 step A and L7. Then the L4 data-map refresh.

## 8. Owner decisions these packages need

| Topic | Decisions |
|---|---|
| Verification | Push authorization for hosted CI; staging host and Stripe test keys (17) |
| Commercial values | Budgets and prices (1, 2); price and refund policy (10, D-4); account ceilings and `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS` |
| Data | Backup location, frequency, retention, key custody, RPO and RTO (E-8); production data path (upgrade 0015 or fresh provisioning); erasure E-1 to E-8; retention D-8, D-9 and D-11 |
| Operations | Alert channel; log retention; session lifetime and idle timeout |
| Security | Which events notify (new sign-in?); 2FA optional or required; device labels in the session list |
| Export | Export scope, format and expiry; launch-critical or operator-assisted at first |
| Support | Support contact shown when the portal fails |
| Administration | Admin access path (Cloudflare Access or tunnel); per-operator identities |

## 9. Evidence missing (summary)

* A hosted CI run of any commercial-backend commit. Local runs of the suites committed as "prepared, not
  run" (`28d31f2`, `c859985`).
* Codex verification records for:
  * D3 `35f61c8`, D5 `9feb42b`, D4 `f554c2f` and E1a/E2/E3 `dc24d1b`;
  * B2, A9 to A11, S1, I1, M9;
  * the allowance correction `c3a7a20`;
  * `release/staging-v1`;
  * Phases 3E to 4C.3;
  * the commercial backend (in progress).
* Any written acceptance record for the encryption S2 and S3 checkpoints. Only a commit subject says
  "accepted".
* Owner acceptance of any feature, and the Free Chat smoke test of `54e38ecf` (decision 8).
* The Stripe test-mode lifecycle run, and the PostgreSQL admin-role path before 0032.
* Owner and counsel retention decisions (E-1 to E-8, D-n). The legal review is on an unmerged branch.
* Any backup, restore drill or disaster-recovery evidence for a real environment.

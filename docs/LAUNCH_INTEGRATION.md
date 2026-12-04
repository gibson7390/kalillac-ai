# Launch release candidate: integration, readiness, verification and the path to production

For the reviewer (Codex), the overseer and the owner. Nothing here has been run on a host, pushed, merged into
`main` or dispatched. Branch `release/launch-0034` exists locally only.

* **Release candidate (code-complete) commit:** `b0c01415a3ddf20775e4ead26ebb9440b0883bf9` (`b0c0141`). Every
  hosted run and the N1 `RELEASE_COMMIT` use exactly this commit. Later commits on the branch change only
  `docs/`: `git diff b0c0141 HEAD -- . ':!docs'` is empty.
* **Launch schema:** 0034 (`0034_commercial_checkout_fence`), migrated from production's 0015 (`54e38ecf`). The
  requirement files are identical to production's: the venv `/opt/kalillac-venv-440924a9` is kept.
* **Not at launch:** MFA (0035/0036) and S4 keys (0037/0038). Their work is preserved untouched in its own
  checkpoints and worktrees.

## 1. What was integrated

| Commit | What | Notes |
| --- | --- | --- |
| `6ed3816` | Merge of the DR checkpoint `0255f64` (`deploy/recovery`) | Clean |
| `9f451d8` | Merge of operational monitoring `645698d` | Clean. Adds the inert `kalillac_ops.integration.install` hook (8 lines) to `app_fastapi_candidate.py` |
| `88853a7` | `docs/launch-patches/ops-645698d-F1-F2-F3.patch` applied | Ops runs as its own user; recovery outcomes need evidence; alert delivery outbox |
| `6524435` | Merge of the customer FAQ `6d1e58e` | Clean against the release. It touches `site/` and a `frontend/index.html` footer link. N1 keeps the live web root (`WEBROOT_POLICY=unchanged`), so the FAQ is served when the website workstream ships. It still conflicts with the redesign head `4769f3b` (`site/src/App.tsx`, `candidate/tests/test_public_identity.py`): the redesign owner resolves that. |
| `1a4812c` | N1 regenerated; configuration profiles C1 and C2 with `reconfigure.sh` | `APP_BLOB 44eda9c6…` |
| `b0c0141` | Owner dashboard; scheduled verified backups; encryption monitoring; rehearsal gate; release-safety fixes | This document, §3–§5 |

**Not integrated: PR #40 `1588d2e`.** It is a local Windows/WSL upgrade and cold-backup tool for the staging
install at schema 0025/0026 (`deploy/local`). It does not touch production, the release tooling or the
application. It is not release-relevant.

**Protected areas.** No change to AI prompts, model selection, reasoning, response generation, formatting,
streaming, retries, context construction, search, tools or website generation. Since the commercial base
`9a29737`, the only runtime changes outside `kalillac_admin`, `kalillac_ops` and tools are:
* the B-1/B-2 billing transaction bounds (`daf9c1c`);
* the monitoring merge (`kalillac_db/engine.py` pool metrics, the inert app hook);
* ops package 6 (`kalillac_server.py`, not used by N1's launcher).

The redesign workspace, port 8060, the recovered preview and every encryption checkpoint are untouched.

**Release contents** (present and behind their flags): accounts and V1 account security, subscriptions and Stripe
billing (`kalillac_billing`), financial safeguards and the spending hold (`kalillac_finance`), usage metering and
enforcement, Spaces, file management, and document, spreadsheet and presentation generation
(`kalillac_files`: docx, xlsx, pptx and decks), support requests, owner administration, monitoring and
disaster recovery. `kalillac_files`, `kalillac_spaces` and `kalillac_accounts` are unchanged since `9a29737`.

**Activation path.** N1 is a dormant migration release (every new flag off). Then C1 turns on accounts, Spaces,
files, usage, support and safeguards, with billing still off. C2 turns on billing after Stripe verification. Both
go through `reconfigure.sh`, which has automatic rollback.

## 2. Integration defects found and fixed in `b0c0141`

1. **`window.sh` could never accept a recovery point.** It ran `recovery.py inspect` as root, and the DR tool
   refuses root (`root_execution_refused`) and any collection not private to its user. It now runs as
   `RECOVERY_OS_USER`, the collection's owner (checked by `recovery_user_ok`).
2. **The operator package was incomplete.** `package.sh` shipped neither `window.sh` nor `reconfigure.sh`, nor the
   helpers they call (`volumecheck.py`, `recoverycheck.py`, `restorecheck.py`, `provision_roles.py`). Now it
   ships every script, every helper they call and the profile templates; a test pins the list.

## 3. Owner dashboard readiness (Package 2)

`docs/OWNER_DASHBOARD.md`, `docs/OWNER_ADMIN_API.md`.
* **Where.** `/admin/dashboard` on the private admin server (`127.0.0.1:8070`, reached through an SSH tunnel).
  The files are static and hold no data. The CSP is strict. Tokens stay in page memory only, and values are
  rendered as text.
* **Panels.** Revenue, provider cost and estimated margin (new `GET /admin/v1/revenue`, labelled an estimate:
  Stripe is authoritative for revenue, the ledger for cost). Customers, subscriptions and usage. Financial
  limits, ledger and latches. The emergency spending hold (pause and resume, confirmed, audited,
  revision-checked). Anomalies, billing cases and support requests. Health, incidents, backups, recovery
  readiness, encryption at rest and release (new `GET /admin/v1/operations/{name}`, through the loopback ops API
  with the ops token the owner types). One-account lookup.
* **Least privilege.** The admin login is unchanged: it cannot read conversations, messages, Spaces, uploads or
  instructions. Tests check the source, the dashboard files and the SQL executed. No password, secret, key or
  token is shown. The admin server stores no ops token.
* **Owner settings:**
  * `KALILLAC_ADMIN_PLAN_PRICE_USD` (the list price for the estimate);
  * `KALILLAC_ADMIN_OPS_URL=http://127.0.0.1:8071`.
* **Ready:** yes, subject to hosted verification. The tests are in `test_owner_admin.py` and
  `test_owner_business.py`; the latter passes 26/26 locally (the former needs FastAPI, which this machine
  lacks).

## 4. Operational automation readiness (Package 3)

| Requirement | Mechanism | State |
| --- | --- | --- |
| Scheduled encrypted backups | `deploy/release/backup-window.sh` with `deploy/ops/kalillac-backup.{service,timer}.template` (daily 04:30 UTC, proposed). Writer fence, read-only FileStore mount, DR point (age-encrypted, signed) as `RECOVERY_OS_USER`, service restored and verified by content | Built. Static tests 26/26 locally. Needs the staging rehearsal under real systemd, and the owner decisions in the table below. |
| Backup verification | `recovery.py inspect --identity --custody` (decrypts every artifact, checks key versions), attested with `BACKUP_ATTESTATION_KEY` | Built |
| No false success | `BACKUP_VERIFIED` is printed only after `ops_record_recovery.py` accepted both outcomes. The recorder itself checks the point's producer signature, its `COMPLETE` marker and the attestation (F-2). Every failure records a failure (an empty one counts as `interrupted`). | Built and tested |
| Backup failure alerts | `backup_failed`, `backup_verified_missing`, `backup_age_excessive`, `recovery_rehearsal_failed`, `recovery_rehearsal_overdue` | Existing; fed by the window |
| Availability monitoring | `ops-check` every minute: `app_unavailable`, `database_unavailable`, `error_rate_elevated`, storage capacity | Existing (ops units) |
| Financial safeguard monitoring | `financial_safeguard_failure`, `spending_hold_active`, `provider_cost_anomaly`, `billing_reconciliation_failure` | Existing |
| Encryption at rest | New `encryption` component (`volumecheck.py` evidence only) and `/ops/v1/encryption`; alerts `storage_not_encrypted` (critical) and `storage_encryption_unverifiable` | Built. `test_ops_encryption_at_rest.py` passes 21/21 locally (plus 1 Linux-only test). |
| Incident alerts | Alert rules into the outbox, then `ops-forward`; `KALILLAC_OPS_DELIVERY=none` | SMTP and webhook are prepared, off; no provider has been selected and nothing has been sent |

**Owner decisions:**
* the backup schedule and its downtime (expect one to three minutes; measure it in the rehearsal);
* enrolling the automated attestation key as `kalillac-recovery-operator`;
* the age identity on the host for automated content verification;
* the alert channel (OPS-1);
* off-host replication.

## 5. Release safety (Package 4)

| Requirement | Mechanism | State |
| --- | --- | --- |
| Verified encrypted storage | `volumecheck.py`. `window.sh`, `reconfigure.sh` and `backup-window.sh` refuse an empty `ENCRYPTED_PATHS` in production; `check.sh` reports it | Enforced. Volumes still to be provisioned (E-1, E-2). |
| Matched DB and FileStore recovery points | One DR point holds both, taken under one fence; the FileStore mount identity is bound in the profile | Enforced |
| Safe 0015→0034 migration | `window.sh`: one Alembic transaction, lock and statement timeouts, a recovery point after the fence, the typed `MIGRATE <point>` | Enforced. Hosted DB half in `launch-schema-rehearsal`. |
| Complete writer fencing | `WRITER_UNITS` and the service stopped. No process left in the release directories. Fenced roles NOLOGIN and their sessions ended. No non-superuser session (shared `lib.sh` helpers) | Enforced |
| No old-worker DB access | Fence; the previous release is never restarted after the migration commits; `rollback.sh` refuses across schemas | Enforced (B-5) |
| Correct DB-role provisioning | `provision_roles.py plan/apply`; the admin role before 0032 | Tool exists; the owner runs `plan` on the production inventory |
| Schema-compatible application rollback | Same schema: `rollback.sh`, and `reconfigure.sh` automatic rollback for C1/C2. Across 0015→0034: never the old binary; recovery is the window's verified point (D-27) | Enforced |
| Rehearsal **before** production migration | New `rehearsalcheck.py`: `window.sh` refuses in preflight, before any fence, without an operator-signed receipt of this exact transition. The receipt covers a real producer-signed point, restored, qualified, migrated to 0034 with N1's migrations and qualified again, within 14 days | Enforced |
| Unqualified restore never serves | The DR tool never starts anything; `restorecheck.py` requires NOLOGIN roles and no live authentication material; the rehearsal environment is discarded | Enforced |
| Explicit owner authorization before cutover | The typed `MIGRATE <point>`, after `READY_FOR_WINDOW` | Enforced |

## 6. Hosted verification (Package 5), all at `b0c01415a3ddf20775e4ead26ebb9440b0883bf9`

**Rules:**
* Nothing is pushed or dispatched without the owner's authorization.
* First attempts only. A failure means a fix, a new commit, and every wave again at that commit.
* Runners are `ubuntu-24.04` (1x minutes).
* *Expected* is a recorded median or an estimate (E). *Maximum* is the sum of `timeout-minutes`.

**Trigger isolation.** Each `verify/<name>/**` branch triggers exactly one workflow. No other workflow listens on
`verify/**`: the `feat/**` co-triggers (S2, S3, encryption foundation, Spaces) and `ops/**` do not match. This
commit adds the `verify/deploy-tooling/**` trigger.

`V=b0c01415a3ddf20775e4ead26ebb9440b0883bf9`

### Wave V1: changed areas, isolated

| Workflow | Command | Expected / max (min) |
| --- | --- | --- |
| `deploy-tooling-verification` | `git push origin $V:refs/heads/verify/deploy-tooling/launch-b0c0141` | 8 (E) / 40 |
| `ops-monitoring-verification` | `git push origin $V:refs/heads/verify/ops-monitoring/launch-b0c0141` | 10 / 60 |
| `disaster-recovery-verification` | `git push origin $V:refs/heads/verify/disaster-recovery/launch-b0c0141` | 6 / 20 |
| `launch-schema-rehearsal` | `git push origin $V:refs/heads/verify/launch-schema/launch-b0c0141` | 8 (E) / 20 |

**V1 total:** 32 / 140.

### Wave V2: the commercial backend

| Workflow | Command | Expected / max (min) |
| --- | --- | --- |
| `commercial-backend-verification` (15 jobs, 4 PostgreSQL shards) | `git push origin $V:refs/heads/verify/commercial-backend/launch-b0c0141` | 150 (E) / 815 |

### Wave V3: previously accepted functionality, regression

One draft pull request `release/launch-0034 → main`, opened and never merged without separate authorization. It
triggers the pull-request workflows once. Expected / max (min):

* `code-structure-frontend-verification` 12 / 90
* `safety-helpfulness-regression` 2 / 30
* `subscription-foundation-verification` 16 / 75
* `file-generation-verification` 10 / 15
* `encryption-s2-governed-verification` 15 / 45
* `encryption-foundation-verification` 1 / 20
* `encryption-s3-verification` 46 / 90
* `spaces-verification` 4 / 30

**V3 total:** 106 / 395.

Opening a PR is outward-facing and needs authorization. Without it, `git push origin $V:refs/heads/feat/launch-b0c0141`
runs S2, S3, encryption foundation and Spaces only (66 / 185).

**Total:** about 288 expected, 1,350 maximum (V1+V2+V3).

### Mandatory coverage (the gates fail closed)

* **commercial:**
  * every suite's JUnit equals its committed manifest (24 suites; commercial-unit has 40 files, 1,109 tests and
    a 2,045-case minimum);
  * manifest digest `5ce71c0b0e756fb97b028bda2dc832d92faf1645f9d98f967f0e9aacc5e3a686`;
  * no skip in no-skip files (`test_owner_admin.py` included) or outside `skip-allowlist.txt`.
* **ops:** at least 322 unit cases (was 300; `test_ops_encryption_at_rest.py` added) and 14 PostgreSQL cases;
  no failure, error or skip.
* **deploy-tooling:**
  * `test_preflight`, `test_verifiers`, `test_window_helpers`, `test_volumecheck`, `test_profiles`, and the new
    `test_rehearsalcheck` (real OpenSSH signatures, including negative controls) and `test_window_scripts`;
  * the package build;
  * git provenance;
  * the disposable systemd activation.
* **DR:** `deploy/recovery/test_recovery.py`.
* **launch-schema:**
  * 0015 → 0034 on the real schema;
  * a lock-timeout abort left at 0015;
  * the fence;
  * a DR backup and restore;
  * `restorecheck.py` qualified with the fence and refused without it.

### Independent acceptance gates

| Gate | Condition | Owner of the verdict |
| --- | --- | --- |
| G1 | Every V1–V3 run green on its first attempt, with `head_sha == $V` | Codex |
| G2 | Commercial C0 (`docs/ENGINEERING_ROADMAP.md`): C0.1 the hosted commercial run green (V2); C0.2 Stripe test-mode probes P1, P2, P3, P5 match; C0.3 Codex reports no open finding on A1–A7 (`a3cd3bb`…`c160f6b`), with every earlier finding answered in a commit and re-reviewed | Codex, owner |
| G3 | Independent review of `bbbe912..b0c0141`: the dashboard privacy boundary, the backup window's failure paths, the rehearsal gate, and the two fixes in §2 | Codex |
| G4 | The staging rehearsal (§8, step 6) under real systemd | Operator, Codex reviews the logs |
| G5 | The owner's typed cutover authorization | Owner |

**The commercial backend is not accepted.** C0.1, C0.2 and C0.3 are all open. Nothing in this branch claims
otherwise.

## 7. Remaining launch blockers

| Id | Blocker | Needs |
| --- | --- | --- |
| B-15 | No hosted run at the candidate | Owner authorization of V1–V3 |
| C0 | Commercial acceptance (G2) | Hosted run, Stripe probes (owner key, outside the repository), Codex verdict |
| E-1, E-2 | No encrypted volumes yet; data still to be moved onto dm-crypt | Operator maintenance window; `ENCRYPTED_PATHS` set |
| E-3, E-4 | Backup custody (signing key, age identity, attestation key) and off-host copy | Owner decisions |
| B-18 | `window.sh` and `backup-window.sh` never ran end to end under systemd | Staging rehearsal (G4) |
| D-8, D-9 | Production inventory values: `WRITER_UNITS`, `DB_FENCE_ROLES`, `MIGRATION_*`, `RECOVERY_*`, `REHEARSAL_*`, `BACKUP_*`, `OPS_*` | Operator, owner |
| B-21 | External alert delivery | OPS-1 channel and OPS-11 outside check (owner) |
| Commercial report §Remaining | Admin role before 0032 on PostgreSQL; refund, grace and dispute policy (D-4); account ceilings with `KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true` | Owner decisions; C1 and C2 only |

Not blockers at 0034: B-3, B-4, B-6 to B-10, B-16, B-17, B-19, B-20 (they apply to 0035+), B-22 (redesign),
PR #40.

## 8. Remaining production preparation (in order)

1. **Owner decisions:** E-1 to E-4, OPS-1, OPS-11, OPS-12, OPS-B1 (backup schedule), D-4, the account ceilings,
   the dashboard price.
2. **Hosted verification:** V1, then V2, then V3 at `$V`. Then Codex gates G1 to G3 and the Stripe probes (C0.2).
3. **Host preparation** (operator; no application change):
   * dm-crypt volumes for the database, file store, state and backup collection, with data moved in its own
     window;
   * `RECOVERY_OS_USER`, owning a mode-700 collection, with the signing key, recipients, custody and identity;
   * `<OPS_USER>` and its state directory;
   * `provision_roles.py plan`, then `apply` if needed;
   * the admin role before 0032;
   * `production.env` completed.
4. **Package:** commit `deploy/release/releases/b0c01415.env` from the N1 template, with
   `RELEASE_COMMIT=$V`. Then run `package.sh b0c01415 <dir>`.
5. **Rehearsal before migration** (required by `window.sh`), on an isolated host:
   * take a point of production at 0015;
   * restore it, run `restorecheck.py` at 0015, migrate with `$V`'s migrations, run `restorecheck.py` at 0034;
   * sign the receipt (`deploy/release/README.md`, "Restoration rehearsal before the migration window");
   * set `REHEARSAL_RECEIPT`.
6. **Staging rehearsal** of the full sequence on a disposable host built from that point:
   * `stage.sh`, `check.sh` (`READY_FOR_WINDOW`), `window.sh` with `MIGRATE`, and
     `KALILLAC_RELEASE_B0C01415_ACTIVATED_MIGRATED`;
   * `ABORT` and a forced failure, each ending `WINDOW_ABORTED_RECOVERED`;
   * `backup-window.sh --check`, then one real run (`BACKUP_VERIFIED`) and one forced failure
     (`BACKUP_FAILED_SERVICE_RESTORED`).
7. **Production cutover:**
   * `stage.sh`, then `check.sh`, which must give `READY_FOR_WINDOW`;
   * the owner authorizes the cutover;
   * `window.sh`, typing `MIGRATE <point>`.
8. **After activation:**
   * enable `ops-check`, `ops-api` and `ops-forward` (still `none` until OPS-1);
   * run `backup-window.sh --live release --check`, then enable `kalillac-backup.timer`;
   * confirm the backup alerts close;
   * start the admin server with the dashboard settings.
9. **Commercial activation:**
   * `reconfigure.sh check|apply` with C1;
   * after the Stripe verification and the owner's authorization to take payments, C2.

Each applies with automatic rollback.

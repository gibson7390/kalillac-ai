# Launch integration, verification waves and the path to production (release/launch-0034)

This document states facts and procedures for the reviewer (Codex) and the owner. Nothing in it has been run on a
host, pushed, merged or dispatched.

* **Branch.** `release/launch-0034` (local only), based on `9a29737`.
* **Code-complete commit.** `8235aded40aa15d672d837f669768a45de0738f8` (`8235ade`). Later commits on this branch are
  documentation only: `git diff 8235ade HEAD -- . ':!docs'` is empty.

## 1. Launch schema: 0034 (`0034_commercial_checkout_fence`)

| Head | Verdict | Why |
| --- | --- | --- |
| 0015 (production today, `54e38ecf`) | Not enough | No commercial integrity, V1 quarantine, catalog fences or checkout fence. |
| **0034** | **Proposed** | It completes the accepted commercial programme (`9a29737`). The requirement files are identical to production (same venv, no dependency installation). Every capability added since 54e38ecf ships behind flags that are off. The DR tool backs it up as is: it refuses only the S4 tables. Restore qualification and the fenced migration window exist for it. |
| 0035/0036 (MFA authority, security journal) | Not at launch | Blocked by B-4, B-6, B-7, B-8 (High) and B-17 (PyOTP, `cryptography`). Needs the 0035+ DR patch. MFA is deferred by the directive. |
| 0037/0038 (S4 keys) | Not at launch | B-9 and B-16 (Critical): no recovery authority, and the DR tool refuses the key schema. B-10: provisional catalog digests. S4 encrypts nothing by itself (docs/LAUNCH_ENCRYPTION_BOUNDARY.md §1). |

## 2. The integration commit L (needs the owner's merge authorization, D-1)

The reserved checkpoints are not merged here. Read-only prediction (`git merge-tree`, scratch index, no ref
written) against `8235ade`:

| Step | Source | Prediction |
| --- | --- | --- |
| 1 | `git merge --no-ff 0255f64` (DR tool, +1695 lines, `deploy/recovery` only) | Clean |
| 2 | `git merge --no-ff 645698d` (operational monitoring) | Clean |
| 3 | `git apply --index docs/launch-patches/ops-645698d-F1-F2-F3.patch`, then commit | Applies cleanly to the result of step 2 |
| 4 | Regenerate `deploy/release/releases/N1-0034.env.template` at L | Needed (see the list below) |

What step 4 changes in the N1 template:

* `APP_BLOB` becomes `git rev-parse L:candidate/app_fastapi_candidate.py`. Step 2 adds 8 lines to that file:
  the `kalillac_ops.integration.install` hook, inert with its flags off.
* `KALILLAC_OPS_METRICS_ENABLED` and `KALILLAC_OPS_READINESS_ENABLED` are added to `FLAGS_OFF`.
* `/api/ready` is added to `INACTIVE_GET`.
* `RELEASE_COMMIT` and `RELEASE_SHORT` are set to the accepted commit.
* The production launcher (`launch-production.py`) is untouched by every step. Step 2's `kalillac_server.py`
  changes affect only the optional controlled launcher (OPS-8, not used by N1).

Fallback if the owner declines step 1 or 2: ship the application from `8235ade` (plus the N1 pin), and run the DR
tool and monitoring from their own verified checkouts. The launch-schema rehearsal then cannot run in-tree until
the merge.

### Integration preparation: FAQ `6d1e58e` and PR #40 `1588d2e` (not merged)

| Item | What it changes | Prediction | Recommendation |
| --- | --- | --- | --- |
| FAQ `6d1e58e` (2 commits) | `site/src/faq/*`, `site/src/App.tsx`, `site/src/public-identity.ts`, a footer link in `frontend/index.html`, `docs/FAQ-CONTENT.md`, tests | Clean against L. **Conflicts with the redesign head `4769f3b`** in `site/src/App.tsx` and `candidate/tests/test_public_identity.py`. | Ship with the website workstream, not N1. N1 keeps the live web root (`WEBROOT_POLICY=unchanged`), so the FAQ would not be served by N1 anyway. The redesign owner resolves the two conflicts when the website is integrated. No AI path is touched. |
| PR #40 `1588d2e` (6 commits) | `deploy/local/*` (local Windows upgrade and cold-backup rehearsal), `test_local_upgrade*.py`, its workflow, a handoff doc | Clean against L. No file under `candidate/` runtime or `deploy/release`. | It is independent of production. Merge after its own acceptance run (`local-upgrade-verification`). It is not a launch blocker. |
| Crypto closure `19f6074` | 0035–0038, MFA, vault, S4 port | Conflicts in `ci/commercial/manifests/closure-wiring.txt` and `commercial-unit.txt`, caused by `daf9c1c`'s added tests | Post-launch. When it is integrated, keep both sides' manifest entries. |

## 3. Hosted verification waves

Nothing has ever run hosted for these commits (B-15).

**Rules for every wave:**

* The owner authorizes each push or dispatch and records the run ids.
* First attempts only.
* Each wave starts only after the previous one is green.
* All runners are `ubuntu-24.04` (1x minutes).

**Expected and maximum minutes:**

* *Expected* means recorded medians where they exist, otherwise estimates (E).
* *Maximum* is the sum of `timeout-minutes` over the jobs.

**Triggering:**

* The push-triggered workflows run the exact pushed commit.
* `workflow_dispatch` needs the workflow file on the default branch. Otherwise, use the push branch shown.

### Wave R1: now, at `8235ade` (no merge needed). It proves the corrections made on this branch.

| Workflow | Trigger (exact commit) | Expected / max |
| --- | --- | --- |
| `deploy-tooling-verification` (window helpers, volumecheck, verifiers, disposable systemd) | `git push origin 8235aded40aa15d672d837f669768a45de0738f8:refs/heads/ops/launch-8235ade` | 8 (E) / 40 |
| `encryption-s2-governed-verification` (governed boundary after B-1/B-2 `daf9c1c`) | `git push origin 8235aded40aa15d672d837f669768a45de0738f8:refs/heads/feat/launch-8235ade` (also triggers `encryption-foundation` 1/20 and `encryption-s3` 46/90 through `feat/**`) | 15 / 45, or 62 / 155 with the two co-triggered |

**R1 total:** 23 / 85, or 70 / 195 with the `feat/**` co-triggers. To avoid the co-triggers, dispatch S2 alone:
`gh workflow run encryption-s2-governed-verification.yml --ref <branch at 8235ade>`.

### Waves at L, the acceptance commit, after steps 1–4

| Wave | Workflows | Expected / max |
| --- | --- | --- |
| L1 (new or changed, cheapest) | `disaster-recovery-verification` (push `verify/disaster-recovery/<L>`) 6 / 20; `ops-monitoring-verification` (push `verify/ops-monitoring/<L>`) 10 / 60; `launch-schema-rehearsal` (push `verify/launch-schema/<L>`) 8 (E) / 20; `deploy-tooling-verification` (push `ops/<L>`) 8 / 40; `encryption-s2-governed-verification` 15 / 45 | 47 / 185 |
| L2 (unchanged areas, quick) | `encryption-foundation-verification` 1 / 20; `spaces-verification` 4 / 30; `file-generation-verification` 10 / 15; `anonymous-allowance-offline` 6 / 40; `safety-helpfulness-regression` 2 / 30; `provider-ceilings-postgres` 2 / 20; `subscription-foundation-verification` 16 / 75 (dispatch each at L) | 41 / 230 |
| L3 (heavy) | `commercial-backend-verification` (push `verify/commercial-backend/<L>`, 15 jobs incl. 4 shards) 150 (E) / 815; `encryption-s3-verification` 46 / 90; `code-structure-frontend-verification` 12 / 90 | 208 / 995 |

**Total at L:** about 296 expected, 1,410 maximum.

**Optional early signal:** run `commercial-backend-verification` at `8235ade` (150 / 815) before the merges. It
costs a second commercial run, because acceptance must still be at L.

**Cost of a failure:** a failed job means a code fix, a new commit, and every wave again at that commit. Partial
re-runs are not acceptance evidence.

**Not covered by any hosted gate:**

* `window.sh` end to end under real systemd (fence, recovery point, migrate, pointer, restart).
  `launch-schema-rehearsal` covers its database half, and `disposable-systemd.sh` covers non-migrating
  activation.
* The ops units running as a separate user.

Both are part of the staging rehearsal (§5, step 6).

## 4. Launch blockers at 0034 (B-ids from the release-preparation register)

| Id | State |
| --- | --- |
| B-1, B-2 governed boundary | Fixed `daf9c1c`. Hosted proof pending (R1). |
| B-5 old workers | Fixed `0c199f8`. The window fences logins, migrates once, and never restarts the previous release after commit. Hosted proof pending (L1 rehearsal, staging). |
| B-11 DR on the real schema | Rehearsal written (`a13bd1b`). Needs merge step 1 and L1. |
| B-12, B-13, B-14 monitoring | Fixed in the patch. Needs merge steps 2–3 and L1. |
| B-15 hosted verification | **Open.** Waves R1, L1–L3. |
| B-18 release plan and rehearsal | Window and rehearsal implemented. **Open:** staging rehearsal of `window.sh` end to end. |
| B-21 external alerts | Forwarder prepared, off. **Owner:** OPS-1 channel, OPS-11 outside check. |
| B-23 MD5, MD7 | Fixed `0c199f8`. MD2 concerns 0038 only (the test is in the 0035+ lineage). |
| B-24 release tooling | Fixed `0c199f8`, `a13bd1b`. Hosted proof pending. |
| B-25 FAQ, PR #40 | Prepared (§2). Neither blocks N1. |
| B-3, B-4, B-6–B-10, B-16, B-17, B-19, B-20 | Apply to 0035+ only. Not at launch. |
| B-22 redesign | Separate workstream. N1 keeps the live web root. |

## 5. Exact remaining steps to production

1. **Owner decisions:** D-1 (merges); E-1 and E-2 (encrypted volumes); E-3 and E-4 (backup custody, off-host
   copy); OPS-1, OPS-11 and OPS-12; the production inventory values for the window keys (D-8 and D-9:
   `WRITER_UNITS`, `DB_FENCE_ROLES`, `MIGRATION_DB_ROLE`, `MIGRATION_OS_USER`, `MIGRATION_ENV_FILE`,
   `RECOVERY_*`, `ENCRYPTED_PATHS`).
2. **Wave R1** at `8235ade`. Fix anything red and repeat at the new commit.
3. **Build L.** Claude, after D-1, does §2 steps 1–4 and commits.
4. **Waves L1, L2 and L3** at L. Codex verifies the evidence. The owner records acceptance of L.
5. **Host preparation** by the operator, with no application change:
   * dm-crypt volumes and data moved onto them (its own maintenance window);
   * the `<OPS_USER>` and `<STATE_DIR>/ops` layout;
   * the DR collection, keys and allowed-signers files;
   * `provision_roles.py plan`, then `apply` if it reports a missing role;
   * `production.env` filled.
6. **Staging rehearsal** on a disposable host restored from a production recovery point:
   * `restorecheck.py` gives `RESTORE_QUALIFIED`;
   * then the full `stage.sh` → `check.sh` (`READY_FOR_WINDOW`) → `window.sh` (`MIGRATE`) →
     `KALILLAC_RELEASE_<SHORT>_ACTIVATED_MIGRATED`;
   * then `ABORT` and a forced failure, each ending `WINDOW_ABORTED_RECOVERED`.
7. **Production:**
   * `package.sh L`, then `stage.sh`, then `check.sh`, which must give `READY_FOR_WINDOW`;
   * the owner authorizes the cutover;
   * `window.sh`, typing `MIGRATE <point>`.
8. **After activation:**
   * enable `ops-check` and `ops-forward`;
   * pipe the first evidenced `create` / `inspect` into `ops_record_recovery.py`, then a restore rehearsal;
   * confirm the backup alerts close;
   * keep `rollback.sh` refused, as designed: after the migration, recovery is the window's recovery point, never
     the old binary.

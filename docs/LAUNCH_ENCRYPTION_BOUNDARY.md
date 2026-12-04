# Encryption at the 0034 launch: what protects data, what is ready, what is not

* **Scope.** This note covers conversations, messages, files, sensitive account information and backups at the
  launch schema `0034_commercial_checkout_fence`.
* **What it reuses.** Only what exists: S1–S4, the DR tool `0255f64`, and the host. It adds no new cryptographic
  architecture.
* **MFA.** MFA is separate from content encryption and deferred (§4).
* **Nothing is activated** by this branch.

## 1. The 0034 dependency, and the smallest safe correction

* **Per-record content encryption cannot run at 0034.**
  * R4/R5/R6 need account content keys (S4, R2).
  * S4 is ported as revisions `0037_s4_service_gate_key_state` and `0038_s4_v1_service_gate`. Both are on top of
    `0035_v1_account_security_mfa` and `0036_v1_security_journal` (checkpoint `19f6074`).
  * 0038 gates the 0035/0036 routines, and the V1 classifier verifies the S4 key schema.
* **Re-chaining S4 directly onto 0034 is not the smallest safe correction.** It would:
  * create a third, unaccepted S4 lineage;
  * reopen the provisional catalog digests (L-2 / VD-1);
  * add a new migration chain to production in exchange for keys only. S4 encrypts no record by itself.
* **R4/R5 do not exist in any lineage.** No ciphertext columns, no sealing write paths, no strict reads.
  Implementing them is new functionality inside the protected AI paths (§5).
* **The smallest safe correction** that protects every stored byte at launch needs no schema change, no new key
  hierarchy and no change to any AI path. It has two layers:
  1. **Volume encryption.** The PostgreSQL cluster, the file store, the application state and the backup
     collection sit on dm-crypt volumes. This branch adds the release-side enforcement:
     * `deploy/release/volumecheck.py` reads `/proc/self/mountinfo` and `/sys/dev/block`. It follows LVM or RAID
       down to a `CRYPT-` device-mapper layer and reports anything else with a reason.
     * `ENCRYPTED_PATHS` in `production.env`: when set, `stage.sh` and `window.sh` refuse, and `check.sh`
       reports, any listed path that is not on such a volume.
     * Tests: `deploy/release/tests/test_volumecheck.py` (12).
  2. **Encrypted backups.** The DR tool's age-encrypted, signed recovery points (§2).
* **What these layers protect against:** a lost or decommissioned disk, provider snapshot or image leaks of the
  volume, and leaked backup files.
* **What they do not protect against:** anyone who can act as the running host. A root compromise or the
  application itself sees plaintext. Per-record encryption (R4/R5) is what narrows that later.

## 2. Ready for verification (implemented; activation needs verification and the owner)

| Item | Where | What remains before use |
| --- | --- | --- |
| Encrypted, signed backups of the 0034 database and file store (`database.age`, `files.age`, `inventory.age`; manifest signed with the `kalillac-backup` principal) | `0255f64` `deploy/recovery` (reserved) | Owner authorizes the merge (D-1). `disaster-recovery-verification` and `launch-schema-rehearsal` green at the integration commit. Custody: the age identity and the signing key held apart and escrowed (OD-3 / E-3). An off-host copy (E-4). |
| Matched DB + files recovery point, verified after the fence, before the migration | `deploy/release/window.sh` + `recoverycheck.py` | As above, plus the window keys in `production.env` |
| Restore never revives authentication authority or serves before qualification | `restorecheck.py` (application roles NOLOGIN; no live sessions, reset or verification tokens, open registrations, active V1 latch or prepared transactions) | Hosted rehearsal (`launch-schema-rehearsal`) |
| Backup monitoring that cannot be forged (F-2) | `docs/launch-patches/ops-645698d-F1-F2-F3.patch` | Merge `645698d` + patch. `ops-monitoring-verification` green. Recovery-operator key (OPS-12). |
| Volume-encryption enforcement | `volumecheck.py`, `ENCRYPTED_PATHS` | Volumes provisioned as dm-crypt by the host operator (E-1). Key unlock policy (E-2). `deploy-tooling-verification` green. |
| Passwords | `kalillac_accounts/passwords.py` (argon2 `PasswordHasher`) | Already in production; unchanged |
| S1–S3 primitives (formats, governed transactions, epoch authority) | Base `9a29737`, byte-identical to the accepted checkpoints | Dormant. They encrypt nothing by themselves. |

## 3. Still requiring implementation (not launch-blocking under the correction above)

| Stage | State | Blocking dependency |
| --- | --- | --- |
| R2 S4 account content keys | `19f6074` lineage (0037/0038), unaccepted. L-2 catalog digests are provisional. | 0035/0036 accepted first; S4 acceptance; custody; single-worker Linux serving decision |
| R4 Spaces, conversations, messages encrypted per record | **Not implemented** in any lineage | R2, R3 (S2 on), and the protected-AI-path authorization (§5) |
| R5 uploaded files (KF2 file store) | Format dormant; the store writes plaintext | R2, spec decisions, AI-path authorization (extracted file text feeds model context) |
| R6 profile, file-operation replies, support text | Purposes partly specified; support text has none | R2, a purpose for support text |
| R7 backups of encrypted records | Backups are already encrypted as files (§2). R7 is about keys inside points. | R2 + DR key-schema support |
| R8 rotation, R9 crypto-shredding | Not implemented | R7, policy decisions |

## 4. MFA is separate

* The authenticator vault (R1) and the MFA authority live in 0035, so they are not in the 0034 launch.
* They protect sign-in, not content. Activating them later changes no content-encryption state, and vice versa.
* Deferred per the directive.

## 5. The protected-AI-path boundary, and the authorization R4/R5 would need

* **The boundary.** Decryption must happen beneath these paths and return the same plaintext they read today:
  * context construction (`candidate/kalillac_spaces/context.py`);
  * Space instructions and message history (`kalillac_spaces/repository.py`, `router.py`);
  * auto-titles (`repository.py:755-768`);
  * search and tool inputs;
  * file text extraction;
  * export.
* **What R4/R5 must not change:** prompts, model selection, reasoning, response generation, formatting, streaming,
  retries, conversation context, search, tools or website generation.
* **What the owner would authorize, as one decision, before any R4/R5 code touches those modules:**
  1. Changes confined to the data-access layer (models, repositories, governed write paths). No edit to prompt
     text, routing, provider calls or streaming code.
  2. A model-input equivalence harness, added first and green on the unchanged code. It captures the exact
     provider request payloads (messages, system text, tool definitions, search inputs) for a fixed fixture set
     and requires them byte-identical with encryption on and off.
  3. The existing safety and helpfulness regression suite green, byte-identical.
  4. Strict reads: an integrity failure is an error, never a plaintext fallback, and never reaches the model as
     altered text.
  5. A supervised staging run before production.

## 6. Owner decisions this note raises

| Id | Decision | Proposal |
| --- | --- | --- |
| E-1 | Provision the production volumes (PostgreSQL data, file store, application state, backup collection) as dm-crypt | Yes, before launch. Migrating existing data onto them is a host operation in its own maintenance window. |
| E-2 | Unlock policy for those volumes (passphrase at boot, network-bound, or provider KMS), and whether provider-side disk encryption alone is acceptable | Passphrase or network-bound unlock with escrow. Provider-only encryption is invisible to `volumecheck.py` and must then be accepted explicitly (leave `ENCRYPTED_PATHS` empty, recorded). |
| E-3 | Custody of the backup age identity and signing key (separate holders, escrow) | Owner and an offline escrow copy |
| E-4 | Off-host replica of recovery points | A storage location chosen by the owner. The DR tool contacts no storage API. |
| E-5 | Whether R2 to R6 follow after launch, and the §5 authorization | After launch, as a separate supervised programme |

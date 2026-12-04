# Encryption implementation and activation inventory (Phase C)

- Date: 2026-12-03
- Worktree: `C:\Kalillac\kalillac-ai\tmp\kalillac-commercial-backend`, branch `feat/commercial-backend-20261202`, HEAD `b289a56`
- Readers: technical supervisor, independent verifier (Codex), owner
- Method: read-only inspection of source at HEAD, of other branches through `git show` / `git log` / `git grep`, and of the repository's docs and deployment files. No test, install, database, container, network call or browser was used. Nothing was enabled or changed except this file.
- Scope: Phase 4C.3B content encryption stages S1 to S4, the separate registration-email encryption, and how they interact with the commercial backend (billing, account closure, owner admin API).

## 0. How to read this document

### 0.1 Status vocabulary

Every status matrix uses seven separate columns. They are never merged:

| Column | Meaning used here |
| --- | --- |
| Source preserved | The code exists in a commit reachable from a named branch (local or `origin`). |
| Implementation complete | The stage's own declared scope is implemented. It does not mean the capability is usable end to end. |
| Independently verified | An independent party (Codex) reviewed or re-ran the work and the repository shows evidence of it, such as a correction commit that cites the independent findings or a recorded hosted CI run. |
| Independently accepted | An explicit acceptance of that exact checkpoint is recorded. |
| Activated in an environment | The feature flag or code path has been turned on in a non-test environment (staging, commercial development, production). Disposable test clusters do not count. |
| Deployed | Present in a recorded release that runs somewhere. |
| Safe for commercial launch | Could be turned on for paying customers without known unresolved blockers. |

Values are `yes`, `no`, `partial` or `unknown — evidence missing: <what>`.

### 0.2 Name collisions to avoid

- **Phase 4C.3B S1–S4** (encryption stages) are unrelated to **V1 blueprint S1/S2** (Spaces in the chat, saved conversations: `docs/V1-EXECUTION-BLUEPRINT.md:55-58`, `docs/CODEX-HANDOFF-2026-11-17.md:20`). In this document S1–S4 always means the encryption stages.
- **"Governed Spaces"** (`KALILLAC_GOVERNED_SPACES`) is **not encryption**. It is the S2 governed database-execution engine for the Space transaction runner. It encrypts nothing (see section 9).
- **"Closure" in S4** means an exclusive take of the S4 service gate by a later maintenance stage (`0030_service_gate_and_key_state.py` docstring at `8d056a7`). It is not **commercial account closure** (`kalillac_billing.closure`, migration `0030_commercial_billing_closure`). The two migrations share the number 0030 on different branches (section 15).

### 0.3 Evidence index

Commit evidence (messages read with `git show -s`):

| ID | Commit / file | What it establishes |
| --- | --- | --- |
| E1 | `3449ef0` (2026-11-27, `feat/encryption-foundation`) | Foundation created "not integrated". Not implemented: epoch and budget authority, key lifecycle, file I/O, the KR3 upload request-digest purpose, the file-store meta field schema. |
| E2 | `0a6ff24` (`feat/encryption-foundation` tip) | CF-ENCODE-01 key-container validation. 618 foundation tests. |
| E3 | `d1dd601` | S1: "Import the independently accepted encryption foundation byte for byte from 0a6ff24…". Also: "Hosted CI has not run; local verification only. Not merged or pushed." |
| E4 | `b7a2933` (`feat/encryption-s1-foundation-ci` tip) | S1 CI bootstrap correction. `6fbbcc3` calls it "the accepted S1 checkpoint". |
| E5 | `c621b61` | S2 governed engine behind `KALILLAC_GOVERNED_SPACES` (default off). "an S2 CI workflow (not yet run)". |
| E6 | `49c4ca4`, `fae9fb2`, `a7fcc68` | Corrections of the findings of "the independent S2 acceptance of c621b61" and "the focused independent acceptance of 49c4ca4". |
| E7 | `b1bbab5`, `cea14e3` (`feat/encryption-s2-governed-database` tip) | Hosted S2 and subscription runs found skips and failures, which were then fixed. Hosted run IDs 46336274348 and 46356470836 are cited as failing. No green run ID is recorded. |
| E8 | `817f831` | S3 epoch and usage-budget authority, "dormant". |
| E9 | `1407680`, `faefbd2`, `7a185bf`, `0965194`, `fce7443`, `15730e8`, `593c1d8`, `de8534f` | Successive corrections of "the independent S3 acceptance" findings. |
| E10 | `51abcca`, `4d16572` (`feat/encryption-s3` tip) | "The complete local campaign of 2b6c528, independently accepted". Hosted run 46563663281 of `51abcca` failed one control, which was corrected "as independently recommended". No green hosted run ID is recorded for `4d16572`. |
| E11 | `6fbbcc3` (`feat/encryption-s1-s2-s3-integration`) | "integration: combine accepted S2 (cea14e3) and S3 (4d16572) on their common S1 foundation (b7a2933)". A conflict-free merge. |
| E12 | `18feff2` (`feat/encryption-s4`) | S4 account keys behind `KALILLAC_ACCOUNT_KEYS`. "88 new tests (6 files), a hosted workflow that has not run". "Not included: content encryption, uploads, erasure and its follow-up (S5, S6, S9). Nothing is activated, deployed or pushed by this commit." |
| E13 | `cb8c0ab` (`feat/encryption-s4` tip, local only) | First-key concurrency fix found by "the first complete verification run of 18feff2". |
| E14 | `8d056a7` (`backup/unfinished/s4-recovery-20261202`, also on `origin`) | "Preserve unfinished S4 correction after recovery incident [skip ci]. Source snapshot only. S4 engineering acceptance is still open." |
| E15 | `dfc28b5` | Reserves migrations 0030–0032 for the commercial backend. |
| E16 | `deploy/release/releases/54e38ecf.env` | The only recorded production release: commit `54e38ecf`, `MIGRATION_HEAD=0015_finance_ledger`, `FLAGS_OFF` includes `KALILLAC_ACCOUNTS_ENABLED` and `KALILLAC_SPACES_ENABLED`. `git merge-base --is-ancestor 3449ef0 54e38ecf` is false. |
| E17 | `origin/main` = `9b43f73` (2026-10-18) | Contains none of `3449ef0`, `c621b61`, `817f831`, `18feff2` (checked with `merge-base --is-ancestor`). |
| E18 | `docs/COMMERCIAL_BACKEND_HANDOFF.md:3`, `:33` | "Keep account keys, governed Spaces and encrypted uploads disabled for this release." "Confirm the host, commit, and encryption-off configuration before starting." |
| E19 | `docs/COMMERCIAL_BACKEND_REPORT.md:9`, `:23` | Base is the "accepted S1–S3 checkpoint `6fbbcc3…`". "Encryption stays disabled." |
| E20 | `deploy/commercial/preflight.py:15-22`, `:81` | The commercial preflight requires nine flags true and billing off. It names no encryption or governed setting. |
| E21 | `docs/DATA-LIFECYCLE.md:42`, `:46`, `:51`, `:84`, `:115` | Spaces, conversations and messages are stored as full text. Files sit in per-account folders on disk. No backups are recorded. A deletion request erases nothing. |
| E22 | `candidate/ACCOUNT_KEYS.md` at `18feff2` (unchanged in `8d056a7`) | S4 operator notes and "Limits of this stage". |
| E23 | `git diff --stat 6fbbcc3 HEAD -- <every S1–S3 path>` | Empty. The commercial branch did not modify any S1–S3 file. |

**Evidence not available to this inventory.** The normative design and acceptance documents that the code cites are **not in the repository**:

- correction `ENCRYPTION_ARCHITECTURE.md`, `RESOLVED_ARCHITECTURE.md`, `KEY_MANAGEMENT.md`, `FILE_STORE_ENCRYPTION.md` and `SUPERSEDED_SECTIONS.md`;
- the recovery-authority acceptance `REPORT.md` and the ND-5F `IMPLEMENTATION_CONTRACT.md`;
- the S1, S2 and S3 acceptance reports, and the S3 readiness CI plan.

`git log --all` finds none of them. The only encryption design doc in git is `candidate/ACCOUNT_KEYS.md` (S4). The foundation docstring points to an external path (`candidate/kalillac_encryption_foundation/__init__.py:22`). Every "accepted" status below therefore rests on commit-message assertions, not on an acceptance record this inventory could read.

## 1. Executive summary

**Nothing that encrypts customer content exists in an integrated, activatable form.** S1 (formats), S2 (governed transactions) and S3 (process key epochs and usage budgets) are accepted per commit messages and preserved unchanged at HEAD (E11, E19, E23). S1 and S3 are dormant: no application module imports them, and the only importers in `candidate/` are their own tests and each other. S2 is integrated but off by default. S4 (account keys) is unfinished, unaccepted and not on this branch (E12–E14). Content encryption, encrypted uploads, production key custody, recovery, rotation tooling, erasure, migration and backup handling have no code anywhere (E1, E12, E22). Conversations, messages, Space names and instructions, profile names, file bodies and file metadata are all stored in plaintext today.

### 1.1 Why each capability is disabled

**Account keys (`KALILLAC_ACCOUNT_KEYS`)**

1. **Missing code on this branch.** `candidate/kalillac_keys/` does not exist at HEAD. The flag is read nowhere in this tree, so setting it has no effect here.
2. **Missing acceptance.** "S4 engineering acceptance is still open" (E14). The S4 hosted workflow "has not run" (E12), and `8d056a7` is `[skip ci]`.
3. **Unfinished correction.** `8d056a7` is a snapshot of an interrupted correction. It changes 39 files, including the accepted S2 file `kalillac_db/governed.py` (+68/−7 lines against `6fbbcc3`). That S2 change would need fresh acceptance.
4. **Migration collision.** S4's `0030_service_gate_key_state` and `0031` both revise `0029_account_preferences`. The commercial branch already owns 0030–0033 (E15, `candidate/migrations/versions/0030_…`–`0033_…`). Both branches also edit 17 shared files, including `v1_authority.py`, `v1_schema.py`, `kalillac_accounts/router.py` and the V1 test suites.
5. **Missing key management.** Only a synthetic development keyring is supported. `provision_content_keys.py register` refuses any other mode ("Only a synthetic keyring is accepted at this stage", docstring at `8d056a7`). Production custody, escrow, custodians and the unlock tool are "later stages" (E22).
6. **Missing recovery.** "The synthetic keyring has no custody, escrow or recovery copy. It must never protect real customer data." (E22)
7. **No content to protect.** S4 encrypts nothing (E12). Turning it on adds only DEK provisioning and risk (Linux-only start-up, single worker, start-up refusals).

**Governed Spaces (`KALILLAC_GOVERNED_SPACES`)**

1. **A configuration gate only, default off.** `candidate/kalillac_db/config.py:31`, `engine.py:119-132`, `app_fastapi_candidate.py:17298-17304`. Nothing refuses it at start-up in the commercial profile, and `deploy/commercial/preflight.py` does not check it (E20). "Disabled" is a default plus an instruction, not an enforced refusal.
2. **Not activated in any environment.** It has run only in disposable test clusters (E5, E7). No staging, commercial-development or production setting turns it on: `deploy/staging/settings.env.template` and `deploy/commercial/settings.env.template` omit it, and production predates it (E16).
3. **No confidentiality benefit on its own.** It changes how Space transactions are committed. It encrypts nothing. Its value is as a prerequisite for S4 and later stages (section 9).
4. **Operational unknowns.** It has a fixed pool of 2 with no overflow (`governed.py:1514`). It requires exact runtime pins (psycopg 3.3.6 binary, SQLAlchemy 2.0.54: `governed.py:60-135`, `PINS_OK`). It also requires component database settings with `KALILLAC_DB_HOSTADDR` and an explicit `KALILLAC_DB_SSLMODE` (`governed.py:1471-1511`). `tools/measure_governed_performance.py` produces local WSL numbers only, and no results are recorded.
5. **Spaces itself is not in the commercial profile.** `KALILLAC_SPACES_ENABLED` is absent from `deploy/commercial/settings.env.template`, and production has Spaces off (E16).
6. **Acceptance at commercial HEAD is unverified.** The full S2 inventory (`.github/encryption-s2/expected-tests.txt`, 570 lines) has not been run at `b289a56`. The commercial report records a 14-test governed subset run locally (`docs/COMMERCIAL_BACKEND_REPORT.md:104`). The hosted commercial workflow that includes the governed suites was only prepared in `b289a56`, and no run is recorded.

**Encrypted uploads**

1. **Missing code.** Only the KF2 envelope format exists (`kalillac_encryption_foundation/kf2.py`) plus an S3 file ticket. The file store (`kalillac_files/store.py`) writes plaintext `.bin` bodies and plaintext `.json` records (`store.py:302`, `:418`). No flag exists.
2. **Missing specification.** The KR3 upload request-digest purpose code is unassigned (`purposes.py:16`). The file-store meta field set is "not settled" (`purposes.py:112-116`). Both are listed as unresolved in E1.
3. **Missing dependencies.** It needs S4 account keys (per-account DEK, then file master), S3 tickets in the serving process, and production key custody, none of which are activatable.
4. **Missing recovery and erasure semantics** for encrypted files (sections 8, 14), and no migration of existing plaintext files (section 15).

### 1.2 Top blockers to commercial activation of encryption

1. There is no content-encryption code (stage "S5" in E12's numbering): no `_enc` columns, no read and write paths, no migration.
2. There is no production key custody, unlock tool, escrow or recovery procedure, and their design documents are not in the repository.
3. S4 is unaccepted and unfinished. It collides with commercial migrations 0030–0033 and with the V1 catalog classifier (section 16).
4. There is no plaintext-to-ciphertext migration or backfill, and no backup and restore policy (none recorded: E21).
5. Independent acceptance is recorded only in commit messages. The acceptance reports and normative specs are external and unavailable here.

## 2. Stage lineage: accepted versus candidate checkpoints

```
3449ef0  foundation (not integrated)                       feat/encryption-foundation
0a6ff24  CF-ENCODE-01                                       feat/encryption-foundation (tip)
   |  imported byte for byte
d1dd601  S1 import + dedicated CI (dormant)
1bfbe53, b7a2933  S1 CI corrections                         feat/encryption-s1-foundation-ci (tip)  [ACCEPTED S1 per E11]
   |                                    \
c621b61 .. cea14e3  S2 governed engine    817f831 .. 4d16572  S3 epochs/budget/broker
   feat/encryption-s2-governed-database     feat/encryption-s3
   [ACCEPTED S2 per E11]                    [ACCEPTED S3 per E11]
                 \                         /
6fbbcc3  S1+S2+S3 integration (merge, conflict-free)        feat/encryption-s1-s2-s3-integration
   |                                    \
   | commercial backend                  18feff2  S4 account keys (candidate)
   | d548e0f .. b289a56 (HEAD)           cb8c0ab  S4 fix (candidate)        feat/encryption-s4 (local only)
   | feat/commercial-backend-20261202    8d056a7  unfinished S4 correction   backup/unfinished/s4-recovery-20261202
   |                                              ("acceptance still open", [skip ci], pushed to origin)
```

| Checkpoint | Branch (remote?) | Status claimed | Evidence | Hosted CI evidence in repo |
| --- | --- | --- | --- | --- |
| `0a6ff24` foundation | `feat/encryption-foundation` (local) | Accepted (per `d1dd601`) | E3 | None |
| `b7a2933` S1 | `feat/encryption-s1-foundation-ci` (origin) | Accepted S1 | E4, E11 | No green run ID recorded |
| `cea14e3` S2 | `feat/encryption-s2-governed-database` (origin) | Accepted S2 | E6, E7, E11 | Failing runs cited, no green run ID |
| `4d16572` S3 | `feat/encryption-s3` (origin) | Accepted S3 | E9, E10, E11 | Failing run 46563663281 of `51abcca` cited, no green run ID for `4d16572` |
| `6fbbcc3` S1+S2+S3 | `feat/encryption-s1-s2-s3-integration` (origin) | "accepted S1–S3 checkpoint" (E19) | E11 | None |
| `18feff2`, `cb8c0ab` S4 | `feat/encryption-s4` (local only) | Candidate | E12, E13 | "hosted workflow that has not run" |
| `8d056a7` S4 correction | `backup/unfinished/s4-recovery-20261202` (origin) | Unfinished, acceptance open | E14 | `[skip ci]` |
| S5 and later | none | Not started | E12 ("S5, S6, S9" named only) | — |

`main` / `origin/main` contain no encryption stage (E17). The commercial branch contains S1–S3 exactly as accepted (E23) and none of S4.

**Documentation inconsistency (low risk).** `candidate/kalillac_encryption_foundation/__init__.py:3-5` still says the package "is not independently accepted" and lives "on `feat/encryption-foundation`". That text predates acceptance and was kept because S1 imported the package byte for byte (E3). Readers should rely on E11, not the docstring.

## 3. Algorithms and authenticated encryption (S1)

Library: pyca/cryptography `AESGCMSIV`, `HKDF` and `hashes` (`primitives.py:24-27`), `cryptography==50.0.2` (`requirements-database.txt:5`, hash-pinned in `requirements-encryption-foundation-ci.txt:19`). The S1 CI asserts OpenSSL 4.0.3 and AES-GCM-SIV support (E3).

| Item | Implementation | Evidence |
| --- | --- | --- |
| AEAD | AES-256-GCM-SIV (RFC 8452), suite code `0x02`, 32-byte keys, 16-byte tags. No fallback: an unsupported cipher raises `AlgorithmUnavailable`. | `primitives.py:1-16`, `:38-48` |
| Nonces | 12 bytes from `os.urandom` for every seal. Public seal functions accept no nonce. An RNG failure raises `RandomnessUnavailable`. Fixed nonces exist only in the `_seal_*_for_vectors` helpers. | `primitives.py:120-129`; `kr3.py:87-94`; `kf2.py:104-113`; `wrap.py:58-61` |
| Nonce-reuse margin | GCM-SIV is misuse-resistant. Per-epoch-key caps of 2^32 encryptions are enforced by S3 (`CAP = 2 ** 32`, `kalillac_epoch_authority/__init__.py:75`), not by S1. | `keys.py:24-29`; S3 docstring EP-3, EP-4 |
| KDF | HKDF-SHA256, 32-byte output, `info = label ‖ 0x00 ‖ fields`, zero salt except the one-time file key (salt = 16-byte generation). | `keys.py:1-22`, `:187-227` |
| KCV | `HMAC-SHA256(check key, "kalillac/v2/kcv")[:16]` | `keys.py:22`, `:200-202` |
| AAD / context binding | KR3: `header[0:6] ‖ u16 purpose ‖ fixed-width context` (≤ 63 bytes; the epoch is bound through the key). KF2: `header(45) ‖ u16 0x0801 ‖ file_id(16)` (63 bytes). DEK wrap: `02 02 00000000 ‖ 0A01 ‖ account_id ‖ u32 dek_version` (28 bytes). | `purposes.py:137-143`; `kf2.py:85-89`; `wrap.py:32-47` |
| Domain separation | Account and deployment are in the record-key and file-master derivation. Conversation, message, seq and role (and so on) are in the AAD per purpose. KF2 binds `file_id` and `generation`. | `keys.py:205-227`; `purposes.py:96-117` |
| Failure behaviour | Authenticate before returning any byte. Content-free error codes raised outside `except` blocks (no exception context, no `UnicodeDecodeError.object`). Strict decoding with bounds after decryption. | `primitives.py:178-199`; `purposes.py:148-160`, `:199-213` |
| Self-test | RFC 8452, 5869 and 4231 vectors plus four Kalillac golden vectors. Running it at process start is not wired in S1–S3. S4 calls it in `startup_checks` (`8d056a7:candidate/kalillac_keys/service.py:142`). | `__init__.py:68-100`; `primitives.py:132-190` |
| Formats | KR3 record (50-byte overhead), KF2 file (61-byte overhead, 1 B–10 MiB), DEK wrap (48 bytes plus a 12-byte nonce plus a 16-byte epoch). | `kr3.py`, `kf2.py`, `wrap.py` |

**Separate subsystem: registration email.** `candidate/kalillac_accounts/registration_crypto.py:99-115` encrypts the pending-registration email with **AES-256-GCM** (not SIV), using a random 12-byte nonce, AAD bound to intent id, generation, key versions and lookup digest (`:117-123`), and HMAC-SHA256 lookup digests (`:91-97`). Its keyring is a protected file (`KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE`, `registration_startup.py:276`, `registration_files.py`). This code is in the production release commit `54e38ecf` (ancestry checked), but `KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED` is in that release's `FLAGS_OFF` (E16). It is unrelated to the 4C.3B hierarchy and is not covered further except in the matrix.

## 4. Key hierarchy and ownership

From `keys.py:12-20` (S1) and the S4 schema and keyring (`8d056a7`):

```
Keyring file (per deployment; S4 format_version 2)
 ├─ deployment_id, database_instance_id
 ├─ KEK kek-vN (32 B each, exactly one active)        -> KCV registered in kalillac.content_key_versions
 │    └─ wrap key (v3) = HKDF(KEK, deployment ‖ LP(kek_version) ‖ wrap_epoch)
 │         └─ wraps DEK (per account, per dek_version) -> kalillac.account_data_keys (wrapped_dek, wrap_nonce, wrap_epoch)
 ├─ telemetry_pepper (32 B)       (purpose not implemented in any inspected code)
 └─ search_cursor_key (32 B)      (purpose not implemented in any inspected code)

DEK (account, dek_version)
 ├─ record key (v3) = HKDF(DEK, deployment ‖ account ‖ u32 dek_version ‖ process_epoch) -> KR3 records
 └─ file master (v2) = HKDF(DEK, deployment ‖ account ‖ u32 dek_version)
      └─ one-time file key = HKDF(master, salt=generation, file_id ‖ u32 dek_version)   -> one KF2 body
```

- **Ownership.** KEKs belong to the deployment and are held by the serving process (S4 launcher). DEKs belong to one account each. Process epochs belong to one process (S3 EP-5) and are never persisted (EP-7).
- **Server-side model.** No key derives from the customer's password. Encryption protects against database-only or storage-only disclosure (dumps, replicas, files at rest without the keyring). It does not protect against compromise of the serving host, which holds the KEK. This conclusion is drawn from the code: the threat-model document is not in the repository.
- **Database ownership (S4).** Key tables and the eight SECURITY DEFINER functions are owned by a NOLOGIN key-maintenance role (`KALILLAC_KEY_MAINTENANCE_ROLE`). The runtime role gets SELECT on the five key tables and EXECUTE on `service_gate_shared` and `ensure_account_key` only (`0030_service_gate_and_key_state.py` docstring at `8d056a7`).

## 5. Account-key provisioning

All of this exists only on `feat/encryption-s4` and `8d056a7`:

- **First key at V1 sign-in** (E12). Failure is logged as `ACCOUNT_KEY_NOT_PROVISIONED code=<code>`. The sign-in still succeeds and the next sign-in retries (E22).
- **Existing accounts** use `tools/provision_account_keys.py [--checkpoint PATH] --apply` (E22).
- **One path to a wrap.** A DEK is wrapped only through an S3 wrap ticket, counted before the seal and never refunded (`8d056a7:candidate/kalillac_keys/service.py:1-10`).
- **The database decides.** `kalillac.ensure_account_key` takes the service gate, then the account row. It refuses `account_not_found`, `deletion_pending`, `account_suspended` and `account_inactive` (`8d056a7:candidate/kalillac_keys/errors.py:4-6`).
- **Concurrency.** First-key convergence was fixed in `cb8c0ab` (`ON CONFLICT DO NOTHING` with no named arbiter).
- **Prerequisite.** It requires the V1 account authority (sign-in through `v1_issue_session`) (E22).

Status: candidate, unaccepted, not on this branch.

## 6. Key storage and access control

| Asset | Storage | Access control | Status |
| --- | --- | --- | --- |
| KEKs, pepper, cursor key | Keyring JSON file at `KALILLAC_CONTENT_KEYRING_FILE`, no default path | Production mode reads through `registration_files.read_protected`: Linux only, not root, root-owned parent directories, no ACLs, root:service group, mode 0440. Synthetic mode (`KALILLAC_CONTENT_KEYRING_SYNTHETIC=1`) reads a private file owned by the service user. (`8d056a7:candidate/kalillac_keys/keyring.py:1-12`, `:106-138`) | Candidate. Production mode is refused by the provisioning tool. |
| KEK identity | `kalillac.content_key_versions` (KCV, state `active` / `decrypt` / `retired`) | At start-up, keyring KCVs must match the stored KCVs and the deployment and instance IDs (`service.py:133-165` at `8d056a7`) | Candidate |
| Wrapped DEKs | `kalillac.account_data_keys` | The runtime role can read but not write. Writes only via fixed-body functions owned by the key-maintenance role. Guard triggers. Nothing is deleted. | Candidate |
| Unwrapped DEKs | In-process cache, at most 512 entries / 1 MiB / 600 s idle, bound to the exact stored wrap. Evicted on deletion request, sign-out, session revocation and password change. | `service.py:24-33`, `:64-70` at `8d056a7` | Candidate |
| Process epochs and counters | Process memory only | S3-L seccomp boundary: no fork or clone after activation. Helpers are created by the broker. | Accepted (S3), dormant |
| Registration keys | Protected file `KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE` | `read_protected` (same loader) | Implemented. In production code, flag off. |

The owner admin API (`candidate/kalillac_admin`) runs as a separate process with its own database login and never loads a keyring (`kalillac_admin/app.py:1-15`). Its role boundary check requires an exact privilege set inside schema `kalillac` (`kalillac_admin/config.py:178-190`, `:305-325`). S4's new tables grant nothing to PUBLIC or to the admin role, which is compatible on paper. **unknown — evidence missing:** no run of `_verify_role_boundary` against a database with S4's 0030/0031 applied.

## 7. Rotation and retirement

| Operation | Database function (S4) | Tool or service path | Status |
| --- | --- | --- | --- |
| Register a new KEK version | `register_key_version` | `provision_content_keys.py register` (synthetic only) | Candidate |
| Rewrap a DEK under a new KEK | `rewrap_account_key` | **None.** `git grep` at `8d056a7` finds it only in `kalillac_keys/schema.py:44` (a digest pin). | DB function only |
| Switch an account's write DEK version | `switch_write_version` | **None** (`schema.py:43` pin only) | DB function only |
| Retire a DEK version | `retire_account_key` | **None** (`schema.py:46` pin only). The migration raises KL052 "while a ciphertext column exists: the reference scan of the later stage is required first". | DB function only |
| Rotate a process epoch | Automatic per process, at start-up, on fork and at the 2^32 cap | S3 `EpochAuthority` | Accepted (S3), dormant |
| Re-encrypt records under a new DEK | — | None | Missing |
| Retire the registration keys | Keyring versions `reg-enc-vN` / `reg-lookup-vN`, up to 8 each (`registration_crypto.py:66-89`) | No re-encryption tool found | Partial |

Retiring a KEK has no tool. Re-encrypting content does not exist, because there is no content ciphertext.

## 8. Recovery of encrypted customer data

- **Customer password loss** does not affect data access. Keys are server-held (section 4), and V1 password reset leaves DEKs untouched. S4 only evicts the cache on password change.
- **Operator key loss** (keyring file lost) would make every DEK, and so every KR3 and KF2 object, unrecoverable. There is no escrow, custodian procedure, split-key or offline copy: "no custody, escrow or recovery copy" (E22), and "Production key provisioning (escrow before use, custodians, the unlock tool) is a later stage" (`provision_content_keys.py` docstring at `8d056a7`).
- **Database loss with keyring intact.** Recovery depends on backups, which do not exist (E21). The keyring binds `database_instance_id`, and start-up refuses on mismatch (`service.py:154-157` at `8d056a7`). A restore onto a fresh cluster therefore needs a defined re-binding procedure. **unknown — evidence missing:** none is written.
- **Process crash or restart.** A new epoch is drawn. Historical ciphertext stays readable because KR3 headers and wraps name their epoch (S3 EP-7).
- The design source for all of this ("recovery-authority acceptance", "storage-recovery resolution") is cited in `__init__.py:6-7` and `purposes.py:16-19`, but it is **not in the repository**.

Status: **no.** Recovery is not implemented for any encrypted customer data.

## 9. Governed Spaces (S2)

**What it is.** `candidate/kalillac_db/governed.py` (1,555 lines) implements the ND-5F contract: a dedicated pool, an absolute RequestBudget deadline and cancellation, owner-only root COMMIT after the final flush, irreversible ineligibility after a failed batch, no automatic retry, import-time version and signature pins, and a static driver-access boundary (`tools/check_governed_boundary.py`) (`governed.py:1-30`; E5, E6).

**Where it is used.** Only `kalillac_spaces.router.run_transaction`, when the factory is a `GovernedSessionFactory` (`kalillac_spaces/router.py:251-253`). It is selected by `get_spaces_session_factory` only when `KALILLAC_GOVERNED_SPACES` is true (`kalillac_db/engine.py:119-132`). It is validated at application start (`app_fastapi_candidate.py:17298-17304`). With the flag off, the module is not imported (`tests/test_governed_default_off.py`).

**Relation to encryption.** It encrypts nothing. Its stated role is Phase 4C.3B stage S2, the transactional authority later stages need. Concretely, S4 runs every key transaction through the governed engine (`8d056a7:candidate/kalillac_keys/owned.py:1-21`, `launcher.py:48-50`), and `8d056a7` extends `governed.py` with owned-engine entry points for that purpose.

**Start-up refusals when on.** It refuses without the pinned runtime (`PINS_OK`), with `KALILLAC_DATABASE_URL` set, without `KALILLAC_DB_ENABLED`, without `KALILLAC_DB_SSLMODE`, or without `KALILLAC_DB_HOSTADDR` for TCP, or with a non-governable endpoint. Each refusal names the setting, never its value (`governed.py:1471-1511`).

**Why it is disabled:** see section 1.1.

## 10. Encrypted uploads

| Piece | Status | Evidence |
| --- | --- | --- |
| KF2 envelope: seal, open, size and header checks before allocation, required `expected_generation` | Implemented (S1), dormant | `kf2.py` |
| One-seal file ticket | Implemented (S3), dormant | S3 docstring EP-3, EP-6 |
| Per-account file master (needs DEK) | Needs S4 (candidate) | Section 5 |
| File-store integration (encrypt on `put`, decrypt on `get`, generations in records, descriptor reads) | **Missing** | `kf2.py:23-26` ("Not implemented here"); `store.py` writes plaintext |
| `file_store.meta` (0x0701) plaintext schema | **Unsettled**: opaque bytes, ≤ 4,096 | `purposes.py:112-116` |
| KR3 upload request-digest purpose | **Unassigned** | `purposes.py:16-19` |
| Upload intake (`kalillac_files/intake.py`) and the worker | Parse plaintext in a child process via pipes, with no temp files (section 13) | `kalillac_files/worker.py:1-24` |
| Flag | **None exists** | `git grep` for `KALILLAC_*ENCRYPT*` finds nothing |

Size limits agree: KF2 allows at most 10 MiB of plaintext (`kf2.py:43`), the same as `store.MAX_FILE_BYTES`. The 22-character file IDs map to 16 bytes (`purposes.py` `file_id` kind), matching `secrets.token_urlsafe(16)` IDs in the store (`store.py:413`).

## 11. Conversation and message encryption coverage

**Nothing below is encrypted at rest today.** The "Purpose" column is what S1 defines for future use.

| Data | Table / location | Today | S1 purpose defined | Remains plaintext even after the planned purposes |
| --- | --- | --- | --- | --- |
| Space name | `spaces.name` | Plaintext | 0x0101 (1–80 chars) | `id`, `user_id`, `version`, timestamps |
| Space instructions | `spaces.instructions` | Plaintext | 0x0102 (0–8,000) | `instructions_updated_at` |
| Conversation title | `conversations.title` | Plaintext | 0x0201 (1–120) | `message_count`, `last_message_at`, `active_request_id`, `space_id` |
| Message content | `messages.content` | Plaintext | 0x0301 (user ≤ 4,000, assistant ≤ 24,000, matching `models/message.py:31-32`) | `role`, `seq`, `conversation_id`, `created_at`, length (ciphertext length = plaintext + 50) |
| Message request digest | `messages.request_sha256` | Plaintext hex | 0x0302 | `client_request_id` |
| Attachment reference metadata | `space_message_files.filename`, `.media_type` | Plaintext | 0x0401 | `size`, `kind`, `position`, `file_id` |
| File-operation reply and file list | `space_file_operations.reply`, `.files` (JSON) | Plaintext | 0x0501, 0x0502 | `state`, `attempt`, timestamps |
| File-operation request digest | `space_file_operations.request_sha256` | Plaintext | 0x0503 | — |
| Profile display name | `account_profiles.display_name` | Plaintext | 0x0601 | `reasoning_mode`, `response_length` |
| File body and file record | Disk `<root>/<sha256(owner)>/<id>.bin` and `.json` | Plaintext | KF2 (0x0801), 0x0701 | Owner folder name is an **unkeyed** SHA-256 of the account ID (`store.py` docstring) |
| Account email, password hash | `users` | Email plaintext (Argon2id hash) | None | Needed for sign-in lookup |
| Pending registration email | `account_registration_intents` | **Encrypted (AES-256-GCM)** | Separate scheme | Lookup digest (HMAC) |
| Support request body and notes | `support_requests.body`, `support_request_notes.note` (`models/support_request.py:66`, `:87`) | Plaintext | **None** | Customer-written text with no planned purpose |
| Billing, Stripe references, cases, admin audit, security events, usage, finance ledger | Various | Plaintext | None | By design, operational |
| Temporary conversations | Server memory | Not stored (E21 row "Temporary conversations") | n/a | n/a |
| Provider copies (OpenAI, search, Stripe, Resend) | Third parties | Outside Kalillac (E21) | n/a | Encryption at rest does not change what providers receive |

**Gap:** support requests (commercial branch `eef5026`) hold customer free text with no encryption purpose assigned. A future spec revision must decide on them.

## 12. File encryption and metadata protection

- **Body.** Specified (KF2) but not integrated. Whole-buffer authentication with a mandatory expected generation guards against rollback or substitution of a file version (`kf2.py:122-142`).
- **Metadata.** The filename and media type in `space_message_files` (0x0401) and the file-store record (0x0701) are specified, but the 0x0701 field set is unsettled. The JSON record on disk today carries the filename, media type, size, origin, parent, operation, invocation and dates in plaintext (`store.py:99-120`, `:418`).
- **Path metadata.** Owner folders are named by an unkeyed SHA-256 of the account ID. Anyone who knows an account ID can locate its folder. The S4 keyring's `telemetry_pepper` may be intended for keyed identifiers, but no code uses it. **unknown — evidence missing:** the spec for pepper and cursor-key use.
- **Sizes.** KF2 reveals the exact plaintext length (`plaintext_length` in the header). No padding is specified.

## 13. Plaintext leakage via logs, temp files and error paths

| Path | Finding | Evidence |
| --- | --- | --- |
| Crypto errors | Content-free codes. No exception chaining. Decode failures never carry the plaintext. | `primitives.py:178-199`; `purposes.py:148-160` |
| Key objects | `repr` redacted (`<redacted>`, `Keyring()`). Wrapped DEK `repr=False`. | `keys.py:91-96`; `wrap.py:37-43`; `keyring.py:42-43` at `8d056a7` |
| S4 start-up lines | Fixed words. "No line ever carries a key, a nonce, an epoch, a digest, an account id or SQL." | E22 |
| Governed tracing | Optional `KALILLAC_GOVERNED_TRACE=1`, redacted. Privacy test `tests/test_governed_trace_privacy.py`. S2 CI keeps raw evidence in `$RUNNER_TEMP`, never uploaded. | `governed.py:137-138`; E5 |
| Application logs | The `print` statements reviewed in `app_fastapi_candidate.py` (provider and route warnings) emit type names and fixed codes, not prompt or reply text. This was a **partial** review of about 80 statements: the developer self-test blocks (`:13200-14574`) print prompts and replies but run only as test commands. Uvicorn access logs (paths with IDs) were not assessed. | Lines 543–17244 |
| Temp files | No `tempfile` use in `kalillac_files`, `kalillac_spaces`, `kalillac_accounts`, `kalillac_billing`, `kalillac_admin` or `kalillac_support`. The FileStore writes **plaintext** `.tmp` files in the owner's folder before an atomic rename, and they are cleaned by `put` and retention. The worker passes data over pipes, the child's stderr goes to DEVNULL, and the child gets a minimal environment. | `store.py:302`; `worker.py:1-24`, `:48`, `:113-114` |
| Process memory | Plaintext and unwrapped DEKs live in the serving process. "Not claimed: protection against hostile code running inside this process." | `kalillac_epoch_authority/__init__.py:58-61`; `governed.py:28-29` |
| Operator export | `tools/v1_account_support.py export` reads conversation titles and Space names directly from the database. After encryption it would get ciphertext unless it becomes a key-holding tool. | `tools/v1_account_support.py:93-154` |

## 14. Backup and restore compatibility

- No backups are recorded for any environment (E21, `docs/DATA-LIFECYCLE.md:51`, `:115`, `:130` decision E-8, `:148`).
- After encryption, a backup holds ciphertext plus wrapped DEKs. The keyring must be backed up **separately**, under different custody, or the backup is useless. If the keyring sits with the backup, the encryption adds nothing. Neither procedure exists.
- Restore interactions: the keyring's `database_instance_id` check (section 8), the S3 epoch semantics (new epoch, old data readable), and erasure re-application after restore (`DATA-LIFECYCLE.md:115`). Crypto-erasure by retiring a DEK would make restored copies unreadable only if the retired DEK's material is gone from every keyring and backup copy too. DEKs live only wrapped in the database, so a restored database brings back the wrapped DEK, and the KEK can still unwrap it. **Crypto-shredding therefore does not survive restore without a further design** (for example, per-account KEK separation or a post-restore re-application of retirements). This is an inference from the hierarchy in section 4; the external spec may address it, but it is not available here.

## 15. Migration from existing unencrypted data

- **No code exists**: no `_enc` columns, no dual-read and dual-write phase, no backfill, no reference scan. S4 itself states that retirement "refuses while any ciphertext column exists: the stage that adds the first one supplies the reference scan" (E22).
- **Existing plaintext:** every table in section 11, every file under `KALILLAC_FILES_ROOT`, and any plaintext in WAL, replicas, dumps and old backups. Encrypting columns in place does not remove historical plaintext from WAL or backups. A decision on purging or rotating those is needed.
- **Migration numbering:** S4 needs renumbering after `0033_commercial_closure_terminal` (current head per `deploy/commercial/preflight.py:15`). Its 0031 rewrites the ten V1 authority function bodies, now also changed by commercial 0030/0033 (closure-guard trigger, `v1_schema.py` catalog changes). Digests pinned on both sides must be re-derived together.
- **Production starting point:** production is at migration head 0015 with accounts and Spaces off (E16). Production holds no saved conversations today, so a migration could start from empty tables if encryption is active before Spaces opens in production. That is the cheapest ordering (section 18 (b)).

## 16. Compatibility with commercial billing, account closure and the owner admin API

| Area | Interaction | Status |
| --- | --- | --- |
| Billing (`kalillac_billing`) | Stripe IDs, subscription states and finance are plaintext by design. No purpose is defined. No conflict with S1–S3. | Compatible |
| Account closure (commercial 0030/0033 guard on `account_security_events` insert, `v1_schema.py` billing-guard catalog check) | S4 0031 inserts `service_gate_shared()` as the first statement of ten V1 functions, including both deletion authorities. S4 also changes the deletion route ("outcome lost at COMMIT is answered as unknown" plus a read-only status), while commercial added `closure_outcome_unknown` (503) on the same route. The V1 catalog classifier (`v1_schema.py` `_catalog`, extended for `GUARD_FUNCTION` and `HOLD_NAME`) requires **exact** function and trigger sets, so S4's eight new functions and changed bodies would be refused until the classifier knows them. | **Conflict.** Re-integration and re-acceptance needed |
| Erasure after closure | Commercial closure revokes sessions and records the request. No data is erased (E21). S4 refuses keys for `deletion_pending` accounts. Crypto-erasure (retire the DEK) depends on the missing reference scan and on the restore issue in section 14. `account_key_state.user_id` is `ON DELETE RESTRICT`, so a row-deleting erasure design must handle key rows first. | Missing (S9 per E12) |
| Owner admin API (`kalillac_admin`) | Reads no saved work (`app.py:8-10`), holds no keyring, uses a separate login, and has an exact privilege boundary. Encryption strengthens this boundary: an admin DB login could not read content. S4 tables must stay outside the admin's reviewed grant set. | Compatible on paper. Unverified with S4 applied |
| Support tools and export | `v1_account_support.py export` and `owner_report.py` read titles and names, or counts. After encryption the export needs decryption inside a key-holding, S3-activated process. That conflicts with "operator credentials separate from the serving application" (`COMMERCIAL_BACKEND_HANDOFF.md`). | Design needed |
| Commercial preflight | Pins head 0033 and its function digests (`preflight.py:15`, `:104-133`). Any encryption migration changes the head and must update the preflight. | Change needed when encryption lands |
| Process topology | Production runs `uvicorn ... --workers 1` directly (`deploy/release/production.env:27`). S4 requires the controlled launcher `kalillac_server.py` (single worker, no reload, singleton, broker, Linux) and refuses otherwise (`8d056a7:candidate/kalillac_keys/runtime.py:1-30`). | Deployment change needed |

## 17. Deployment configuration and activation controls

| Setting | Where read (at HEAD unless noted) | Default | Start-up refusal when on | In a deploy template? |
| --- | --- | --- | --- | --- |
| `KALILLAC_GOVERNED_SPACES` | `kalillac_db/config.py:31-34`; `engine.py:130`; `app_fastapi_candidate.py:17298` | Off | Yes, for misconfiguration (pins, URL, SSL mode, HOSTADDR, endpoint) | **No** (staging, commercial and production omit it). Not refused when on by the commercial preflight. |
| `KALILLAC_GOVERNED_TEST_CONTROLS`, `KALILLAC_GOVERNED_TRACE` | `governed.py:137-138` | Off | Controls are read-only mappings outside tests | CI only (`ci/commercial/README.md:53`) |
| `KALILLAC_TEST_GOVERNED_SPACES`, `KALILLAC_GOVERNED_PGBIN`, `KALILLAC_GOVERNED_EVIDENCE_DIR` | Tests and CI only | — | — | CI only |
| `KALILLAC_ACCOUNT_KEYS` | **Not on this branch**. `8d056a7:candidate/kalillac_keys/__init__.py:26`, `app_fastapi_candidate.py:14946` | Off | Yes: `ACCOUNT_KEYS_START_REFUSED code=…`, non-zero exit; non-Linux refused; readiness guard returns 503 on every request without the launcher | No |
| `KALILLAC_CONTENT_KEYRING_FILE`, `KALILLAC_CONTENT_KEYRING_SYNTHETIC`, `KALILLAC_KEY_MAINTENANCE_ROLE` | `8d056a7` only | No default | Refused if missing or invalid. Migration 0030 (S4) requires the role. | No |
| Encrypted uploads / content encryption flag | **Does not exist** | — | — | — |
| `KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE` | `registration_startup.py:276` | — | Fail-closed protected-file loader | Provisioned by `tools/provision_deployment.py:90`, `:303` |

**Recommendation for the commercial release (not applied; a decision for the owner and supervisor).** If "disabled" is to be launch policy, enforce it. Make `deploy/commercial/preflight.py` refuse `KALILLAC_GOVERNED_SPACES` (and any future `KALILLAC_ACCOUNT_KEYS`) unless explicitly approved, so that encryption-off is a checked fact rather than an instruction (E18 line 33 asks operators to "confirm … encryption-off configuration" by hand).

## 18. Status matrices

### 18.1 Consolidated matrix

| # | Component | Source preserved | Implementation complete | Independently verified | Independently accepted | Activated in an environment | Deployed | Safe for commercial launch |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C1 | S1 foundation: AEAD, KDF, KR3, KF2, wrap, purposes | yes (`b7a2933`, at HEAD unchanged: E23) | yes for its declared scope (formats only, E1). Two purposes unassigned or unsettled. | partial: independent review implied by E3. unknown — evidence missing: acceptance report, green hosted S1 run ID | unknown — evidence missing: acceptance record (asserted in E3, E11, E19) | no (dormant; nothing imports it) | no (E16, E17) | no: dormant, nothing to activate |
| C2 | S2 governed Space transactions (`KALILLAC_GOVERNED_SPACES`) | yes (`cea14e3`, at HEAD unchanged) | yes for its scope (Space runner only) | partial: independent findings corrected (E6), hosted runs attempted (E7). unknown — evidence missing: green hosted S2 run ID; full S2 inventory at `b289a56` | unknown — evidence missing: acceptance record (asserted in E11) | no (disposable test clusters only) | no (E16, E17) | no: not exercised outside tests, no capacity evidence, no encryption benefit by itself, Spaces off in commercial profile |
| C3 | S3 epoch and usage-budget authority, S3-L boundary, process broker | yes (`4d16572`, at HEAD unchanged) | yes for its scope (dormant authority) | partial: many independent rounds (E9), local campaign "independently accepted" (E10). unknown — evidence missing: green hosted run of `4d16572` | unknown — evidence missing: acceptance record (asserted in E10, E11) | no (dormant) | no | no: dormant; needs S4 launcher integration |
| C4 | S4 account keys, service gate, key launcher (`KALILLAC_ACCOUNT_KEYS`) | partial: `18feff2`, `cb8c0ab` local only; `8d056a7` on origin as backup; absent from HEAD | no: "unfinished correction" (E14) | partial: "first complete verification run" was local (E13); hosted workflow never ran (E12, E14) | no: "acceptance is still open" (E14) | no | no | no |
| C5 | Content encryption (Spaces, conversations, messages, profile; "S5") | no (no code) | no | no | no | no | no | no |
| C6 | Encrypted uploads and file store (KF2 integration; "S6"?) | partial: format (C1) and ticket (C3) only | no | no | no | no | no | no |
| C7 | Production key custody, escrow, unlock, protected keyring | partial: protected-file loader exists (registration). Content keyring production mode is refused. | no | no | no | no | no | no |
| C8 | Rotation and retirement | partial: S4 DB functions only, no tools | no | no | no | no | no | no |
| C9 | Recovery of encrypted data | no | no | no | no | no | no | no |
| C10 | Erasure and crypto-shredding after closure ("S9") | no (plan only: `DATA-LIFECYCLE.md` §3) | no | no | no | no | no | no |
| C11 | Migration and backfill of existing plaintext | no | no | no | no | no | no | no |
| C12 | Backup and restore with encryption | no (no backups recorded) | no | no | no | no | no | no |
| C13 | Activation controls (flags, start-up refusals, preflight) | partial: S2 refusals at HEAD, S4 refusals at `8d056a7` | partial: no preflight enforcement of "off" | unknown — evidence missing: review of activation controls as a set | no | n/a | n/a | no: "off" is not enforced |
| C14 | Registration-email encryption (AES-256-GCM, separate) | yes (`fa7ff9a`, at HEAD) | yes | unknown — evidence missing: acceptance record for `fa7ff9a` not reviewed in this inventory | unknown — evidence missing: same | unknown — evidence missing: no staging or production activation record found | partial: code is in release `54e38ecf`, flag off (E16) | unknown — outside Phase 4C.3B. Not assessed for launch. |

### 18.2 Per-stage notes

- **C1 (S1).** 618 test identities, pinned runtime, vector hashes (`.github/workflows/encryption-foundation-verification.yml:19-22`). Self-test exists but is not wired into a process start before S4.
- **C2 (S2).** The 570-line inventory, 11 governed worlds and the static boundary are in `.github/workflows/encryption-s2-governed-verification.yml:1-40`. The commercial branch did not touch S2 paths, but it changed the Space-adjacent and account code those suites exercise. The governed suites must therefore be re-run at the commercial head (the commercial workflow includes them, `.github/workflows/commercial-backend-verification.yml:478-542`, but has not run).
- **C3 (S3).** 207 identities (92 + 99 + 8 + 8) plus negative controls (`.github/workflows/encryption-s3-verification.yml:6-17`). The controls step takes about 72 minutes locally (E10). That is relevant to the owner's laptop thermal limits: S3 verification should run on hosted CI, not locally.
- **C4 (S4).** It modifies accepted S2 (`governed.py` +68/−7, `check_governed_boundary.py`) and the S1 and S3 isolation guards (they admit three S4 files: E12). Each is a "scope transition submitted for review" and needs explicit acceptance.

## 19. Outstanding independent acceptance requirements

1. **Acceptance records.** Commit the S1, S2 and S3 acceptance reports (or their hashes and locations) into the repository, or give the verifier the external paths, so "accepted" stops resting on commit messages alone.
2. **Green hosted runs.** Record green hosted run IDs for `b7a2933` (S1), `cea14e3` (S2), `4d16572` (S3) and, after integration, for `6fbbcc3` and the commercial head.
3. **S2 at commercial HEAD.** Run the full S2 inventory (or the commercial workflow's governed job) at the commit that will ship.
4. **S4.** Finish the `8d056a7` correction. Rebase onto the commercial head with migrations renumbered after 0033. Reconcile the V1 catalog classifier and the closure route. Run the S4 hosted workflow. Then hold an independent acceptance covering the S2 and S1/S3 scope transitions.
5. **Specs.** The KR3 upload request-digest purpose, the `file_store.meta` field set, purposes for support requests, and the pepper and cursor-key uses must be specified and accepted before C5 and C6.
6. **Custody and recovery design** (C7, C9) accepted before any real key protects customer data.
7. **Erasure, backup and restore semantics** (C10, C12) accepted together, because crypto-shredding and restore interact (section 14).

## 20. (a) Missing encryption work as implementation packages

Each package lists: existing implementation, missing functionality, architecture, dependencies, security constraints, files affected, regression tests, independent acceptance requirements and owner decisions. Package numbering is this document's own. It maps loosely to the S5/S6/S9 names in E12, which have no definitions in the repository.

### WP-1: Finish and integrate S4 (account keys) on the commercial head

- **Existing:** `18feff2`, `cb8c0ab`, `8d056a7` (keyring, service, launcher, runtime, owned transactions, migrations 0030/0031, tools, about 157 inventory lines).
- **Missing:** the interrupted correction; renumbering migrations after `0033_commercial_closure_terminal`; reconciling the 17 overlapping files (`app_fastapi_candidate.py`, `kalillac_accounts/router.py`, `v1_authority.py`, `v1_schema.py`, ten V1/account test files, `tools/v1_security_transition.py`); V1 catalog classifier support for the S4 objects; merging the deletion-outcome semantics with the commercial closure route; the admin role-boundary check with S4 applied; preflight head and digest updates.
- **Architecture:** unchanged from S4. The service gate is shared on every admission. Keys come only through `ensure_account_key`. The launcher activates S3 before serving.
- **Dependencies:** S1–S3 (accepted). Commercial head `b289a56` or later.
- **Security constraints:** no change to accepted S1/S3 code beyond the reviewed three-file isolation admission. No widening of the runtime role's grants. Fixed-code logs only. Linux only. Single worker.
- **Files affected:** `candidate/kalillac_keys/*`, `candidate/migrations/versions/00xx_service_gate_*.py`, `candidate/kalillac_accounts/{router,v1_authority,v1_schema,v1_security,registration_startup}.py`, `candidate/kalillac_db/{governed,migration_roles}.py`, `candidate/kalillac_server.py`, `candidate/kalillac_files/worker.py`, `candidate/tools/{provision_account_keys,provision_content_keys,provision_deployment}.py`, `deploy/commercial/preflight.py`, `.github/workflows/encryption-s4-verification.yml`, `.github/encryption-s4/expected-tests.txt`, `.github/scripts/encryption_s4_ci.py`.
- **Regression tests:** the S4 suites at `8d056a7` (`test_account_keys_*`, `test_key_launcher_postgres.py`, `test_account_deletion_outcomes_postgres.py`, `test_encryption_s4_ci.py`); the commercial suites (billing closure, admin privileges, provider controls, V1); S1/S2/S3 inventories unchanged.
- **Independent acceptance:** a full S4 acceptance, plus delta acceptance of the S2 `governed.py` change and the isolation-guard admissions.
- **Owner decisions:** whether S4 ships dormant in the commercial release or waits; Linux-only, single-worker serving as a permanent constraint.

### WP-2: Production key custody, unlock and keyring provisioning

- **Existing:** the protected-file loader (`registration_files.read_protected`); keyring format v2; the synthetic keyring tool.
- **Missing:** production keyring generation; escrow before first use; custodian roles and split knowledge; the unlock tool; rotation of the file's location and permissions; a registered production mode in `provision_content_keys.py`.
- **Architecture:** a deployment KEK set in a root-owned file read by the service group, as S4 specifies, or an external KMS or HSM. The repository commits to neither beyond the file design.
- **Dependencies:** WP-1.
- **Security constraints:** the keyring never sits in the same backup set as the database; no key in logs, environment variables or process arguments; KCV-based start-up verification.
- **Files affected:** `candidate/kalillac_keys/keyring.py`, `candidate/tools/provision_content_keys.py`, new operator documentation, `deploy/*` templates.
- **Regression tests:** keyring parse and refusal tests; protected-file tests (`tools/verify_registration_protected_files.py` pattern); start-up KCV mismatch tests.
- **Independent acceptance:** a custody design review plus a dry-run ceremony on staging.
- **Owner decisions:** file versus KMS/HSM; custodians; escrow location; acceptable recovery time.

### WP-3: Content encryption at rest (Spaces, conversations, messages, profile)

- **Existing:** purposes 0x0101–0x0601 with AAD contexts and bounds (`purposes.py:96-117`); S3 record tickets; S2 governed runner.
- **Missing:** `_enc` bytea columns; write paths that seal via tickets inside governed transactions; read paths with `open_record_with_dek`; strict handling of `IntegrityFailure` (no plaintext fallback); auto-title generation (`repository.py:755-768`) reading decrypted content; context construction reading decrypted Space instructions and messages (read-only for this package: AI behaviour must not change); export tooling.
- **Architecture:** one DEK version per account for writes; historical reads by header version; the epoch from the header.
- **Dependencies:** WP-1, WP-2. The S2 governed engine on in the encrypting deployment.
- **Security constraints:** no plaintext column retained after cut-over; AAD binds IDs, seq and role exactly as specified; errors content-free; no change to prompts, routing, streaming or context construction semantics.
- **Files affected:** `candidate/kalillac_db/models/{space,conversation,message,space_file,account_profile}.py`, `candidate/kalillac_spaces/{repository,router,context}.py`, a new migration, `candidate/kalillac_db/repositories/profiles.py`, `candidate/tools/v1_account_support.py`.
- **Regression tests:** round trips per purpose; tamper, swap and replay tests across conversations and accounts; the Space suites governed and encrypted; the AI-behaviour regression suites unchanged.
- **Independent acceptance:** spec conformance (which needs the external architecture docs) plus a code review.
- **Owner decisions:** whether support requests get a purpose; whether saved-conversation export stays an operator tool.

### WP-4: Encrypted uploads (file store)

- **Existing:** KF2 and file tickets.
- **Missing:** the `put` / `get` / `list` / `delete` integration; generation tracking; the `file_store.meta` schema; the upload request-digest purpose; plaintext `.tmp` elimination or protection; retention and quota over ciphertext sizes (+61 bytes); the worker receiving plaintext only over pipes.
- **Dependencies:** WP-1, WP-2, and the spec decisions in section 19 item 5.
- **Security constraints:** authenticate the whole buffer before returning; size checks before allocation; `O_NOFOLLOW`; no plaintext on disk outside the worker's memory.
- **Files affected:** `candidate/kalillac_files/{store,retention,router,account_access,worker}.py`, `candidate/kalillac_encryption_foundation/purposes.py` (new purpose: an accepted-spec change), the file tests.
- **Regression tests:** `test_file_store.py`, `test_file_retention.py`, quota and isolation tests, KF2 rollback and substitution tests.
- **Independent acceptance:** a spec amendment plus code acceptance.
- **Owner decisions:** whether filenames are encrypted at rest on disk; padding.

### WP-5: Migration and backfill of existing plaintext

- **Existing:** none.
- **Missing:** an additive-column migration; a resumable backfill tool (checkpointed like `provision_account_keys.py`); verification; plaintext column drop; the reference scan S4 needs before retirement; handling of WAL, replicas and old dumps.
- **Dependencies:** WP-3, WP-4.
- **Security constraints:** a bounded window where both forms exist; no plaintext left after the drop; operator output limited to counts.
- **Regression tests:** migration up and down on disposable PostgreSQL; a resumable-backfill crash test.
- **Owner decisions:** whether to activate before Spaces opens in production (no backfill needed there; production is at 0015 with Spaces off), or to accept a staging and commercial-development backfill.

### WP-6: Rotation and retirement tooling

- **Existing:** S4 database functions (`rewrap_account_key`, `switch_write_version`, `retire_account_key`, `register_key_version`).
- **Missing:** operator tools; KEK rotation runbooks; DEK re-encryption jobs; the retirement reference scan; audit.
- **Dependencies:** WP-1, WP-3, WP-5.
- **Regression tests:** rotation under concurrency with the service gate; retirement refusal KL052.
- **Owner decisions:** rotation cadence; incident-driven rotation procedure.

### WP-7: Recovery, backup and restore

- **Existing:** none. `DATA-LIFECYCLE.md` decision E-8 / D-11 is open.
- **Missing:** a backup policy; separate keyring custody; a restore runbook with `database_instance_id` re-binding; re-application of completed erasures after restore; restore tests.
- **Dependencies:** WP-2, and WP-8 for erasure semantics.
- **Owner decisions:** whether backups exist, where, and for how long (D-11 / E-8).

### WP-8: Erasure after account closure (crypto-shredding)

- **Existing:** the erasure plan (`DATA-LIFECYCLE.md` §3), commercial closure, and S4's `deletion_pending` refusal.
- **Missing:** the erasure function; DEK retirement as shredding; per-account file removal; a tombstone decision (E-4); handling of the `ON DELETE RESTRICT` on `account_key_state`; the restore interaction (section 14).
- **Dependencies:** WP-1, WP-3, WP-4, WP-7.
- **Owner decisions:** D-8 window; E-1, E-3, E-4, E-6, E-7, E-8.

### WP-9: Activation controls and deployment

- **Existing:** S2 start-up refusals; S4 launcher refusals (candidate).
- **Missing:** preflight enforcement of approved encryption states; switching production from direct `uvicorn` to `kalillac_server.py`; a staging activation plan; deploy templates; rollback (a downgrade refuses while key rows exist, by design).
- **Files affected:** `deploy/commercial/{preflight.py,settings.env.template,README.md}`, `deploy/release/{production.env,envcheck.py}`, `deploy/staging/*`.
- **Owner decisions:** the approved launch configuration (E18).

## 21. (b) Activation dependency map

```
                     [Owner decisions: custody model, backups D-11/E-8, erasure D-8/E-*, launch config]
                                              |
S1 foundation (accepted, dormant) ─┐          |
                                   ├─> S3 epochs + S3-L + broker (accepted, dormant)
                                   |          |
S2 governed engine (accepted, off) ┴──────────┼─> WP-1  S4 account keys + launcher (candidate)
                                              |        |  gate G1: S4 accepted, migrations renumbered, hosted CI green
                                              |        v
                                              ├─> WP-2  production custody / unlock / escrow
                                              |        |  gate G2: custody accepted; keyring backup separate from DB
                                              |        v
                                              ├─> WP-9  activation controls + launcher in deploy (staging first)
                                              |        |  gate G3: staging boots with ACCOUNT_KEYS_STARTED keyring=protected;
                                              |        |           KCV/instance checks pass; refusals tested
                                              |        v
            spec decisions (0x0701 fields, ───┼─> WP-3  content encryption (Spaces/conversations/messages/profile)
            upload digest purpose, support    |   WP-4  encrypted uploads
            requests, pepper/cursor)          |        |  gate G4: spec amendments accepted; no plaintext fallback;
                                              |        |           AI behaviour regression unchanged
                                              |        v
                                              ├─> WP-5  migration/backfill (or none if activated before Spaces opens)
                                              |        |  gate G5: plaintext columns dropped; reference scan passes
                                              |        v
                                              ├─> WP-6  rotation/retirement tooling
                                              ├─> WP-7  backup/restore with separate keyring custody
                                              └─> WP-8  erasure / crypto-shredding after closure
                                                       |  gate G6: restore re-applies erasures; shredding survives restore
                                                       v
                                         Commercial activation of encryption (gate G7: independent acceptance
                                         of the whole chain at the release commit; preflight enforces state)
```

Order: S1 → S3 → (S2 alongside) → WP-1 → WP-2 → WP-9 (staging) → spec decisions → WP-3 and WP-4 → WP-5 → WP-6, WP-7 → WP-8 → G7.

Governed Spaces (S2) can be activated alone, but brings no confidentiality gain. Its useful activation point is together with WP-1 in the same deployment. Before that, it should be exercised in staging with Spaces on, to gather capacity evidence for the pool of 2.

## 22. (c) Risks

| # | Risk | Likelihood | Impact | Mitigation |
| --- | --- | --- | --- | --- |
| R1 | Marketing or customer copy implies conversations or files are encrypted at rest, when all content is plaintext | Medium | High (misrepresentation) | Advertise only what the approved launch configuration enables (E18). Keep "encrypted" claims to TLS in transit and the registration email. |
| R2 | An operator sets `KALILLAC_GOVERNED_SPACES` in the commercial deployment. It starts if the settings validate, though it has never run outside tests and has a pool of 2. | Low | Medium (Space 503s under load) | Enforce "off" in `deploy/commercial/preflight.py` until approved (section 17). |
| R3 | The S4 merge collides with commercial migrations 0030–0033 and V1 catalog pins | Certain if merged as is | High (migration failure, classifier refusing start-up) | WP-1 renumbering and joint re-derivation of digests. |
| R4 | The S4 snapshot (`8d056a7`) is unfinished, and its intended corrections are not documented beyond the commit | High | Medium | Re-review the diff `cb8c0ab..8d056a7` before continuing. Treat it as untrusted until accepted. |
| R5 | Keyring loss once encryption is active causes permanent loss of all customer content | Low (after WP-2) | Critical | Escrow before first use. Custody separate from the database backup. |
| R6 | Keyring stored with database backups gives no protection | Medium | High | WP-7 policy. |
| R7 | Crypto-shredding is undone by restoring a backup that holds the wrapped DEK | Medium | High (erasure claims false) | WP-7 and WP-8 joint design. |
| R8 | Acceptance claims cannot be audited because the reports and specs are outside the repository | Certain today | Medium | Section 19 item 1. |
| R9 | No green hosted CI run is recorded for the accepted S1–S3 tips | Certain today | Medium | Section 19 item 2. |
| R10 | Plaintext persists after migration in WAL, replicas, old dumps and FileStore `.tmp` files | Medium | High | WP-5 purge plan. WP-4 `.tmp` handling. |
| R11 | Support requests hold customer free text with no encryption purpose | Certain | Medium | A spec decision (section 19 item 5). |
| R12 | The single-worker, Linux-only requirement of S4/S3-L limits scaling and local (Windows) development | Certain when enabled | Medium | An owner decision. Hosted Linux CI for S3/S4. |
| R13 | The stale "not independently accepted" docstring in the S1 package confuses reviewers | Medium | Low | Rely on E11. Fix only through an accepted change, since S1 was imported byte for byte. |
| R14 | Running S3 or S4 verification locally (S3 controls take about 72 min) overheats the owner's laptop | Medium | Medium | Hosted CI only for S3 and S4 campaigns. |
| R15 | The unkeyed SHA-256 owner-folder names link files to account IDs | Medium | Low–Medium | Keyed naming (the pepper), specified in WP-4. |
| R16 | The export tool and future operator tools need decryption, which pushes key material into operator processes | Medium | Medium | WP-3 design: export produced by an activated serving process, or a dedicated activated tool under S3-L. |

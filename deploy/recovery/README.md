# Backup and disaster recovery

## Scope and safety boundary

This package creates encrypted, signed logical recovery points for Kalillac's PostgreSQL 16 application schema and ordinary FileStore. It restores into a fresh isolated rehearsal only. It neither starts services nor promotes a restored environment. PostgreSQL is pre-provisioned by the operator. Existing local preview recovery and commercial migration repair remain separate procedures.

| Existing mechanism | How this package uses it |
| --- | --- |
| PostgreSQL logical dump and recovery in the commercial repair procedure | Uses PostgreSQL's custom dump, an exported database snapshot, and a single-transaction restore. Retains object ownership and ACLs. |
| FileStore's owner directories, atomic data and metadata writes, and operation locks | Checks complete data/record pairs, IDs, size and SHA-256. Preserves file bytes and records. Empty owner directories and idle operation locks are recreated by FileStore as needed. |
| V1 database instance identity and release classifiers | Captures the installed Alembic revision, registration database instance ID when present, schema table inventory, and clean application commit. Uses an exact compatible application checkout for restore. The release classifiers are part of rehearsal acceptance. |
| Preview upgrade, recovery and reset | Keeps the OS ownership marker, offline checks, recovery journal and existing reset boundary in their own tooling. A disaster-recovery receipt cannot authorize in-place preview restoration. |
| Release staging, activation and rollback | Leaves release pointers and application directories to the existing release tooling. Service rollback does not restore PostgreSQL or FileStore data. |

For this release, the supported PostgreSQL scope is the `kalillac` schema with the built-in `plpgsql` extension. Additional schemas, public relations, large objects and added extensions require a separately reviewed backup scope. PostgreSQL roles, passwords, role memberships, tablespaces, database service files, and external configuration or credentials are provisioned separately. This tool does not export shared cluster globals or offer point-in-time recovery.

## Recovery point format

A collection is an operator-selected canonical private directory. Each point has a newly allocated 32-character lowercase hex ID and six entries.

| Entry | Contents |
| --- | --- |
| `database.age` | Encrypted PostgreSQL custom archive, streamed directly from `pg_dump`. |
| `files.age` | Encrypted FileStore archive. Only the ordinary data/metadata layout is accepted. |
| `inventory.age` | Encrypted source commit, schema revision, activation, cluster identity, PostgreSQL major, file-tree digest and counts, role names, configuration names, required key versions and key file fingerprints. |
| `manifest.json` | Format version, point ID, completion timestamp and byte counts and SHA-256 checksums of the three ciphertexts. |
| `manifest.json.sig` | OpenSSH signature for the entire public manifest under the fixed `kalillac-disaster-recovery` namespace and `kalillac-backup` principal. |
| `COMPLETE` | Manifest SHA-256 written only after all artifact writes and signature verification succeed. |

The signing key authenticates the backup producer. The age private identity decrypts artifacts. Application keys and cryptographic peppers serve the recovered application. Keep all three outside the collection and control them separately. A signing verifier uses a locally approved `allowed_signers` file independent of the collection. Public recipients alone cannot prove that a corresponding private identity remains available. Verify decryption through custody after each change in recipients.

An off-host destination can be mounted as an approved private collection, or an independent archival process can replicate complete point directories. Replicate ciphertext, the signed public manifest and the completion marker. Write the completion marker last when publishing to an off-host receiver and independently verify from that receiver before counting the replica. The CLI accepts filesystem paths and does not select or contact a storage API. Custody data and local credential files belong in a separately protected recovery process.

Retention takes an explicitly supplied minimum age and number of latest verified points to preserve. It returns a plan. Incomplete points are reported for investigation and receive no expiry recommendation. Use the owner-approved storage lifecycle or a separately authorized tool for actual expiration. The CLI contains no archive deletion command.

## Operator procedure for backups

1. Provision the non-root recovery service identity and private collection. Install the reviewed PostgreSQL 16 client tools, Python 3.12 with the repository's psycopg dependency, age, OpenSSH tools and Git through the approved provisioning process. PostgreSQL must already be running at the selected local socket. The operator must arrange a local peer-authenticated connection with the catalog and table privileges needed for the snapshot, SHARE locks and logical dump. Supply an absolute PostgreSQL data directory and socket path. The tool compares the server's returned identity with that selection and rejects ambient libpq configuration.
2. Confirm the application release and exact schema. Use a clean checkout of that release and its full Git SHA. Capture the selected database name, system identifier, and registration database instance ID through the deployment's established read-only identity procedure. An unactivated schema may record null activation. Record the current FileStore root directory's device and inode.
3. Establish a maintenance window. Stop and prevent restart of every writer to the selected database and FileStore, including request workers, cleanup timers, billing webhooks and outstanding jobs. Drain or finish pending mutations before capturing the point. Mount the fenced FileStore read-only at a canonical path, or take a filesystem snapshot **after the writer fence is in effect** and mount that snapshot read-only. A bind mount alone does not stop writes via another path. Keep the fence in effect until the backup exits. The CLI checks the read-only mount and its identity, refuses nested mounts and other database client sessions, and holds table SHARE locks through the exported PostgreSQL snapshot and file capture. The maintenance witness is an operational prerequisite because the CLI cannot prove that external processes were stopped or when a preexisting filesystem snapshot was captured.
4. Create a mode-0600 source profile and optional mode-0600 custody index in a private directory outside the collection and captured state. Give `maintenance_id` a fresh 32-character lowercase hex value tied to the maintenance record. Set the exact FileStore mount device and inode used by this backup. Inventory application configuration by name and out-of-band keys by purpose and version. Document how to reprovision non-secret settings and credentials separately. Never copy a credential tree or system service environment into FileStore.

```json
{
  "deployment": "deployment-approved-by-operator",
  "source_sha": "<full application commit>",
  "revision": "<installed Alembic revision>",
  "application": "/srv/releases/<exact-commit>",
  "pg": "/srv/postgres/<source>/data",
  "socket": "/srv/postgres/<source>/socket",
  "port": 5432,
  "database": "<source database>",
  "user": "<peer database role>",
  "system_id": "<decimal cluster identifier>",
  "activation": null,
  "files": "/srv/recovery-mounts/<fenced-files>",
  "files_device": 0,
  "files_inode": 0,
  "maintenance_id": "<32 hex characters>",
  "configuration": ["KALILLAC_DEPLOYMENT_ID", "KALILLAC_DB_NAME", "KALILLAC_FILES_ROOT"],
  "required_keys": ["registration/v1"],
  "features": {"governed_spaces": false, "encrypted_content": false}
}
```

The device and inode values are placeholders. The approved custody index uses a list of entries such as `{"purpose":"registration","version":"v1","path":"/srv/recovery-custody/registration-v1"}`. Point the index at each exact protected key file. The key files remain outside the archive. Inventory every active and retained key that the release needs to recover the captured state. A blank inventory requires an explicit owner determination that the deployment has no such key dependency.

5. Run a dry-run with a new point ID. Review source, collection, maintenance and release identity. Repeat the exact command with `--apply --authorize <token from dry-run>` while the source fence remains in force. Authorization tokens bind inputs and prevent command mix-ups. They are not credentials and do not replace OS access control or the documented owner authorization.

```sh
python -B deploy/recovery/recovery.py create \
  --source "$SOURCE_PROFILE" --destination "$COLLECTION" --point "$POINT" \
  --recipients "$AGE_RECIPIENTS" --signing-key "$SIGNING_KEY" \
  --allowed-signers "$ALLOWED_SIGNERS" --custody "$CUSTODY"
python -B deploy/recovery/recovery.py inspect \
  --collection "$COLLECTION" --point "$POINT" --allowed-signers "$ALLOWED_SIGNERS"
python -B deploy/recovery/recovery.py inspect \
  --collection "$COLLECTION" --point "$POINT" --allowed-signers "$ALLOWED_SIGNERS" \
  --identity "$AGE_IDENTITY" --custody "$CUSTODY"
```

6. Retain the verified point ID, authorized maintenance record and sanitized receipt. The first inspection verifies ciphertext presence, signature and digest. The second additionally checks decryption, key availability and FileStore completeness. A successful inspection is separate from a proven working restoration. Release the source maintenance fence through the established operator procedure after recording the outcome. Replicate and verify an approved off-host copy before relying on it.

## Isolated restoration procedure

1. Read the incident authorization and independently select the approved recovery point. Confirm the source release SHA and schema, trusted signing key, age identity, and the required application key versions. Run both inspections above. Keep the source backup read-only for the duration or provide a private immutable local copy.
2. Provision a **new**, non-root-owned directory with only private `pg/` and `socket/` directories. Use freshly initialized PostgreSQL 16 data beneath `pg/`, a private Unix socket beneath `socket/`, no TCP listener, no production credentials, no real providers, no outbound traffic, and no application or jobs running. The operator chooses a nonreserved port and a target ID that is 32 lowercase hex characters. Create a fresh database named `kalillac_dr_` followed by the first 16 characters of the ID. Create the source's required PostgreSQL role names in the fresh cluster under review, with NOLOGIN wherever possible. Reproduce target grants and runtime memberships later through the accepted provisioning procedure. The archive restores object owners and ACLs, but contains no role credentials.
3. Register the target with `register-target` using the target path, target ID, database role, port, and system identifier. Run dry first, then repeat with the bound authorization. Registration checks the database identity and writes its root device and inode to a private marker. The restore requires that marker, a distinct source/target cluster system identifier and database name, and an empty target database.
4. Run the restore dry-run. It reads the signed point and verifies contents, custody and the exact source application checkout before any target DB connection. Repeat with the exact authorization after reviewing the point and target binding.

```sh
python -B deploy/recovery/recovery.py register-target \
  --target "$TARGET" --target-id "$TARGET_ID" --port "$PORT" \
  --user "$DB_USER" --system-id "$TARGET_SYSTEM_ID"
python -B deploy/recovery/recovery.py restore \
  --collection "$COLLECTION" --point "$POINT" --allowed-signers "$ALLOWED_SIGNERS" \
  --identity "$AGE_IDENTITY" --custody "$CUSTODY" --application "$APPLICATION" \
  --target "$TARGET" --target-id "$TARGET_ID"
```

5. A restore creates `restore/started.json`, checks a private staged ciphertext copy and extracts the file set under `restore/files/`. It restores PostgreSQL in one transaction and verifies the database identity metadata, file-tree digest and original artifact hashes before writing `restore/restored.json`. The receipt records the restored database's exact `identity` (`<cluster system identifier>:<database oid>`, read from the restored database and required to be in the registered cluster); the release handoff requires the live qualified database to match it exactly. A usable receipt always states `restored_isolated_review_required`. The tool does not enable sign-in, traffic, billing, encryption, providers or service health. Any existing restore state blocks reuse of the target. A failed or interrupted operation can leave staged files and a committed database. Preserve the failed target and begin a new rehearsal with a new cluster and target ID.
6. Retain the sanitized receipts. In the isolated lab verify the database role setup and security-definer signatures, file-store access under the intended service UID, representative relationships, dormant queues and migrations, and the application release startup checks. Complete the erasure-replay and credential review before any cutover decision. This release does not automate promotion or production recovery.

### Recovery verification checklist

- [ ] Capture the point ID, signed manifest digest, application SHA, schema revision, recovery reason, operator and approval in the incident record.
- [ ] Confirm the source DB, mount identity, writer fence, artifact integrity and recipient/key versions.
- [ ] Confirm the destination device/inode, new cluster identifier, unique database name, private socket, inactive service and isolated credentials.
- [ ] Confirm PostgreSQL and FileStore evidence describe the same point and compare representative restored records, bytes, ownership, role grants and activation.
- [ ] Independently establish whether key loss, closed accounts, completed erasures, stale sessions, provider state, or post-point writes require repair. Review older encryption versions and pending deletion actions.
- [ ] Validate the target application's exact-version startup and authorize any later write or promotion separately. Preserve failed and superseded evidence according to the approved incident policy.

## Incident runbook

### Backup failure

Keep any incomplete point and the prior verified points. Record the fixed error code and time without database credentials, raw keys, provider IDs or customer content. Check the writer fence, exact source identities, PostgreSQL client/version, disk capacity, FileStore pairing, permissions, destination health and signer. Confirm the last independently restorable point, and notify the owner if the approved RPO is exceeded. Retry with a fresh point ID after resolving the failure. Treat an unavailable verification key or off-host receipt as a failed verification.

### Key loss

Fence writes if key availability or a deletion/rotation operation is uncertain. Confirm which layer is affected. A lost signing key stops new trusted points, while existing points can still be verified through the retained public verifier. A lost age identity may prevent decryption of some points regardless of their signature. Restore the matching private identity from protected custody or use another authorized recipient that was present when the point was created. A lost application key prevents verification for the affected point. Recover the exact version and validate it out of band before retrying. Record incomplete coverage and stop before promotion if any application key is irretrievably lost. Never substitute new material under an old version or rewrap restored content blindly.

### Database deletion or suspected data corruption

Freeze writers and further destructive actions. Preserve the failed system and event timestamps so investigation can establish the last reliable point. Record whether FileStore is still present and collect inventory without modifying it. Select the latest verified matched point before the event. Restore it to an isolated new cluster and file root. Compare actual lost time and reconcile writes or billing that occurred after the point through the established application authorities. Obtain separate authorization for any cutover or retirement of damaged assets.

### Erasure and credential recovery

A historical point can contain records and wrapped keys later erased in the live deployment. Treat completion of database and FileStore restoration as data recovery only. Reconcile approved erasure/tombstone evidence independently and implement the approved replay procedure before any recovered environment serves customer traffic. Review whether session invalidation, credential rotation, outbound queue suppression, and provider reconciliation are needed. The signed backup does not authorize undoing erasure.

## Encryption-aware recovery

| Layer | Recovery decision |
| --- | --- |
| S1 primitives | The pinned foundation has purpose-separated wrapping/record/file derivation and authenticated formats. That code alone does not imply encrypted customer data. Backup artifact encryption uses age independently. |
| S2 governed Spaces and S3 controls | Governed database access constrains application roles and transaction boundaries. Restore ownership and ACLs, independently re-provision memberships and activation, and rerun the appropriate boundary tests. Do not infer cryptographic content encryption from governance. |
| Preserved S4 work | The preserved work has a deployment/database-bound versioned KEK keyring, wrapped per-account versioned data keys, key-state records and role gates. It was on a separate line with colliding revision numbers. This package refuses the known S4 key schema or declared content encryption. It does not activate S4, import its migrations, or bypass a key-state gate. |
| Future encrypted files and databases | Preserve authenticated ciphertext, generation/version metadata, wrapped keys, deployment identity and rotation state together. The wrapping KEKs, master material and peppers stay with custody. Reconcile writable/readable/retired/deleted states against a trustworthy post-point record before service activation. Cryptographic validity and ability to decrypt a sample do not prove complete account coverage. |
| Retired, deleted or partially lost keys | Retain only key versions authorized by policy. Loss of a retired but still-linked key is handled as a coverage failure. Never recover old key material solely to expose data that was intentionally erased. A future S4 recovery authority must handle partial unavailability, executable compatibility, anti-rollback policy and reconciliation before opening a restored dataset. |

## Destructive operation controls

`guard.py` centralizes canonical path and owner checks, untrusted and nested-mount refusals, alias checks, immutable evidence creation and exact operation authorization. Recovery adds database/socket/cluster/name binding and refuses nonempty destinations. Retention is read-only. Use these boundaries and the applicable existing tool-specific authority for future cleanup integrations.

| Operation class reviewed | Required boundary |
| --- | --- |
| Drop a database or delete a cluster | Keep fixture cleanup scoped to fixtures. Require the actual cluster identifier, explicit database, private socket, owned path, independently verified point, dry-run and a separate authorized operator command for any operator-managed deletion. |
| Development reset and file-store removal | Existing preview reset checks the owned root, scope marker and stop status. It remains scoped to that tool. Recovery creates a new file root and never recursively deletes or syncs an existing store. |
| Destructive downgrade or migration | Use the reviewed migration procedure after verifying application compatibility and a recoverable point. Use an isolated trial first. An emergency rollback of an application release does not authorize a data downgrade. |
| Deployment replacement | Use existing staged release activation and rollback controls. Never point a managed deployment at a partial or rehearsal restore root. |
| Backup expiration | Obtain approved retention rules and deletion authority independently. Match exact point IDs against signed metadata, verify required replica availability and respect incident/legal holds. Never infer expiration from incomplete evidence. |

## Owner decisions and independent acceptance

| Decision | Options to evaluate |
| --- | --- |
| Recovery point objective | Compare maintenance-window logical points with more frequent coordinated snapshots or future PostgreSQL WAL/point-in-time recovery. Tighter targets require coordination of matching file-store points. |
| Recovery time objective | Compare a cold rebuild and restore with a pre-provisioned isolated target. Measure decrypt, restore, reconciliation, verification and authorization separately in rehearsal. |
| Retention and off-host custody | Approve duration, minimum retained points, replication location, storage class, immutability, incident holds, privacy erasure policy, costs and retrieval budgets. |
| Key custody | Approve backup recipients, signer/verifier rotation, trusted operators, separation of duties and emergency recovery. Approve the application key retention and erasure rules. |
| Production readiness | Approve source writer fencing, required role/configuration inventory, scheduling, monitoring, erasure replay, pending billing reconciliation and cutover gates. |

Independent verification must review privileges, recipient and signer trust, object and role scope, the actual source fence, interrupted recovery, replications, and key loss. First rehearse the exact engineering commit in hosted CI. Then independently rehearse the approved deployment's real schema and FileStore patterns on an authorized isolated clone. Prove applicable application startup and historical erasure handling, with sanitized evidence. No part of this repository grants approval to activate production backups or restore a live environment.

## Verification inventory

| Coverage | Test or gate |
| --- | --- |
| Artifact corruption, missing files, misleading manifest and cross-point substitutions | Offline unit fixtures inspect exact filenames, hashes, manifest shape, duplicate JSON keys, point ID, and a substituted staged copy. |
| File integrity, mismatched snapshots and archive paths | In-memory FileStore round-trip, both directions of missing/mismatched pairs, inventory digest, traversal and link rejection. |
| Keys and encryption | Missing, wrong and old version fixtures, S4 refusal, and hosted age/signature/key-proof checks. |
| Unsafe operations | Protected target names and ports, wrong target IDs, overlapping paths, wrong authorization and refusing target reuse. |
| Interrupted execution and evidence | Injected backup and restore interruptions, missing completion/restore receipts, retained incomplete output, and unchanged original artifacts. |
| Retention and off-host access | Read-only expiration candidates, incomplete-point exclusion. Owner-selected off-host replication and recovery are independent rehearsal requirements. |
| Real command interoperability and privileges | The hosted PostgreSQL 16 rehearsal uses fresh non-listening source and target clusters, an OS read-only snapshot, synthetic keys, and a DB row/ACL plus FileStore byte comparison. It uploads only fixed receipts from a successful run. This is a synthetic schema, so an independent rehearsal using the approved commercial schema remains required. |

For quick tests run `python -B -m unittest discover -s deploy/recovery -p test_recovery.py -v`. Hosted verification can run by manual dispatch once available on the default branch, or by a separately authorized push to `verify/disaster-recovery/**`. It checks out and records the triggering SHA. It uses no repository secrets. The hosted workflow's dependency installation is confined to its disposable runner.

[Preview recovery](../local/PREVIEW-0027.md) Â· [Commercial migration recovery](../../docs/COMMERCIAL_MIGRATION_RECOVERY.md) Â· [Data lifecycle and erasure](../../docs/DATA-LIFECYCLE.md) Â· [PostgreSQL dump](https://www.postgresql.org/docs/16/app-pgdump.html) Â· [PostgreSQL restore](https://www.postgresql.org/docs/16/app-pgrestore.html) Â· [OpenSSH signature tools](https://man.openbsd.org/ssh-keygen) Â· [age](https://github.com/FiloSottile/age)
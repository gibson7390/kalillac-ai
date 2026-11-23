# Moving the acceptance preview to migration 0027 (files in Spaces)

**For whoever deploys the Phase 3E release to the owner's acceptance preview** (127.0.0.1:8040; application 8041;
PostgreSQL 55437; root `/var/lib/kalillac-local-staging-acceptance`; Linux clone `/home/kalillac/li-clone`). On
2026-11-23 the preview runs Phase 3D code and its database is at `0026_account_provider_attempts`.

**Do not run this until the owner has approved deploying Phase 3E to the preview.** Nothing here has been run
against the preview. The migration itself was verified on disposable PostgreSQL only (upgrade, runtime-role
checks, downgrade, upgrade again, and the 0009 round trip).

What changes:
* the application and the site, which must move together: 0027 code expects 0027 tables, and the site's Space file
  menu expects the 0027 application;
* one database migration, `0027_space_files`. It adds `space_message_files`, `space_file_operations` and
  `messages.request_sha256` (nullable), and a unique index on `messages (id, user_id)`. No existing row is changed;
* file-store records written by 0027 code may carry `operation` and `invocation` tags. Code from before 0027 skips
  such records: those files are hidden from it, not deleted.

## The order matters

The supervisor restarts the application whenever it ends. If the clone held 0027 code while the database was still
at 0026, any restart would run new code against the old schema. So: stop everything first, back up, migrate, and
only then switch the code the supervisor starts.

All commands are run as root in WSL (`wsl -u root --`). `T` is the target release's checkout, prepared beside the
preview's clone; `P` is the preview tool, `cd /home/kalillac/li-clone/candidate && /home/kalillac/kf15/bin/python
-B tools/acceptance_preview.py`.

## Checklist

1. **Prepare the target release and its site build.**
   - Check out the approved commit into a separate directory `T`. Do not change `li-clone` yet.
   - Build the site from `T/frontend` and keep the build next to `T`.
   - Record the commit SHA and the build's checksum. Steps 6 and 7 must use exactly these.

2. **Verify that the preview database is at 0026.**
   - `P status` shows the running state.
   - Read `alembic_version` through the deployment's migration login. Expect `0026_account_provider_attempts`.
   - Anything else: stop here.

3. **Stop the preview's writers, and make sure the supervisor cannot restart them.**
   - `P stop` sends the supervisor SIGTERM. The supervisor stops the application, the front server and the preview's
     PostgreSQL, and records `supervisor: stopped`.
   - `P status`: expect `supervisor: not running` and the application and front server stopped.
   - Never stop only the application process: the supervisor would start it again.

4. **Back up the database and the file storage together.**
   - With PostgreSQL stopped (step 3), a file copy of the whole root is consistent. It holds the database cluster,
     `state/files` and the settings.
   - Example: `cp -a /var/lib/kalillac-local-staging-acceptance /root/kalillac-acceptance-backup-<date>`.
   - The database and the files must come from the same moment. Never back up one while the other is being written.

5. **Verify both backups.**
   - Compare sizes and file counts with the original (`du -sh`, `find ... | wc -l`).
   - Start a copy of the backed-up cluster on a spare port, read `alembic_version` (`0026`) and count rows in the
     main tables. Then stop it.
   - Count the files under the backup's `state/files`.
   - Do not continue until both check out.

6. **Apply 0027 from the prepared target release.**
   - Start only the preview's PostgreSQL. The supervisor stays stopped.
   - From `T/candidate`, run `alembic upgrade head` with the deployment's migration login.
   - Expect `alembic_version` = `0027_space_files`. Stop PostgreSQL again.
   - If it fails, nothing has switched yet: restore from step 4, or leave the preview at 0026 with its old code.

7. **Activate the matching application and site.**
   - Move `li-clone` to the commit recorded in step 1.
   - Install the site build recorded in step 1 into the preview's web root.
   - The application and the site must both come from that one commit.

8. **Restart and smoke-test.**
   - `P start`, then `P status`. Expect the supervisor running and the application healthy.
   - As the Premium test account: in a Space conversation, make one document from the file menu, reopen the
     conversation, and download the document.
   - Send the same request again with the same request ID: expect a replay, with no second document.
   - As the Free test account: expect the Premium notice.
   - Read `state/app.log` for `SPACE_FILE_SEND`, `FILE_REQUEST` and any `WARN` lines.

9. **Keep matching snapshots for rollback.**
   - Keep these three together, labelled with the date and the SHAs: the backup from step 4 (database and files at
     0026); the previous application commit; and the previous site build.
   - Do not delete them until the owner has accepted the new release.

## Rollback

**A downgrade is not lossless.** `alembic downgrade` from 0027 to 0026 drops `space_message_files`,
`space_file_operations` and `messages.request_sha256`. That destroys:
- which files belong to which Space messages;
- any in-progress operation;
- every request fingerprint.

The files themselves stay in the store.

Code from before 0027 also skips file-store records that carry an operation tag. Files made in Spaces would then be
hidden, though not deleted, and would still expire.

The only lossless rollback is restoring the three matching snapshots from step 9 together. Anything written after
the upgrade is lost.

## What the release guarantees, and what it does not

- Every store of a Space document, and every recovery scan, runs under the operation's own lock. The lock is an
  `flock` on a file under the file store's `.operation-locks` folder, and it works across threads and processes.
  It is taken **before** the database. Inside it, one short database transaction locks the conversation and proves
  that this attempt still owns the operation. Only then is the file written, or the scan run.
- If the database session is lost after that proof, the operation lock is still held. No other attempt can scan
  for, or store, that operation's files until the write has finished or been abandoned. A process that dies
  releases the lock automatically.
- A stale worker is refused and stores nothing. A retry with the same request ID recovers an earlier attempt's file
  instead of making a second one.
- A worker that cannot get the lock within 30 seconds fails closed. A store is refused (`operation_unavailable`); a
  recovery returns 503 `operation_recovery_unavailable`.
- **Lock files persist.** Each operation has one empty lock file, `.operation-locks/<sha256>.lock`, in the file
  store's root. It is created the first time the operation is locked. It stays at that path after every request,
  successful or not, so every process locks the same file. A normal request never removes or replaces it.
- **The lock is held by the kernel, not by the file.** A process holds the lock only while its descriptor is open.
  Release unlocks the file and closes the descriptor in an unconditional `finally`, after an error, a timeout or an
  interruption as well. When a process ends, however it ends, the kernel releases its locks.
- **Never delete or replace lock files while any application process is running.** Two processes could then lock
  different files for the same operation. Retention, request cleanup and the application never touch this folder.
  If the folder is ever cleaned up, that must be a separately validated maintenance step, done with every
  application process stopped. Back the folder up with the rest of the root (step 4).
- Recovery generates only after a scan that read every file-store record of the account. If any record cannot be
  read (a read error), the answer is 503 `operation_recovery_unavailable` with `Retry-After`. If a record is
  malformed, incompatible, or expired, the answer is 503 `operation_recovery_blocked`, and an operator must look
  at it. Nothing is deleted or rewritten.
- The database and the filesystem are **not** committed atomically. The file is written before the database
  commit. If the commit then fails, the file stays on disk, tagged, and the next attempt finds it.
- The operation lock is exclusive only among processes that share one file-store root on one machine's local
  filesystem, which is how the preview runs. `flock` is not a reliable lock across machines on a network
  filesystem.
